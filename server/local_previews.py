# -*- coding: utf-8 -*-
"""本地电脑（Windows 客户端）临时预览中继。

链路：
  浏览器 https://p-xxxxxxxx.preview.newera2625.top/
    → 香港 nginx（TLS 终止）
    → 香港 127.0.0.1:<internal_port>
    → 主站保持的 ssh -R 反向隧道（使用主站已有的香港 SSH 密钥）
    → 主站 127.0.0.1:<relay_port>（本模块的 HTTP 中继）
    → 本地设备反向 WebSocket（local_devices.http_request）
    → 客户端 worker 的 /local_preview_proxy → 本机 127.0.0.1:<local_port>

香港侧端口分配/nginx 配置/到期回收仍然走 port_maps（和云电脑预览同一套），
本模块只负责把香港内部端口的流量中继到本地电脑的端口。
"""
import asyncio
import base64
import time
from http import HTTPStatus

import local_devices
import port_maps

_PREVIEWS = {}
_BODY_LIMIT = 8 * 1024 * 1024


def _log(msg):
    print("[local-preview] %s" % msg, flush=True)


def _reason(status):
    try:
        return HTTPStatus(int(status)).phrase
    except Exception:
        return "OK" if 200 <= int(status) < 300 else "Status"


async def _read_request(reader):
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=20)
    except Exception:
        return None
    text = head.decode("latin-1", "replace")
    lines = text.split("\r\n")
    parts = lines[0].split(" ") if lines else []
    if len(parts) < 3:
        return None
    method, path = parts[0].upper(), parts[1]
    headers = []
    clen = 0
    for ln in lines[1:]:
        if not ln or ":" not in ln:
            continue
        k, v = ln.split(":", 1)
        k, v = k.strip(), v.strip()
        headers.append((k, v))
        if k.lower() == "content-length":
            try:
                clen = int(v)
            except Exception:
                clen = 0
    body = b""
    if clen > _BODY_LIMIT:
        return ("__too_large__", path, headers, b"")
    if clen > 0:
        try:
            body = await asyncio.wait_for(reader.readexactly(clen), timeout=60)
        except Exception:
            return None
    return method, path, headers, body


async def _respond(writer, status, headers, body, method="GET"):
    try:
        status = int(status)
    except Exception:
        status = 502
    status = max(100, min(599, status))
    out = []
    for k, v in (headers or []):
        lk = str(k).lower()
        if lk in ("connection", "keep-alive", "proxy-connection", "transfer-encoding",
                  "content-length", "upgrade"):
            continue
        s = "%s: %s" % (str(k).replace("\r", "").replace("\n", ""),
                        str(v).replace("\r", " ").replace("\n", " "))
        out.append(s)
    out.append("Content-Length: %d" % len(body or b""))
    out.append("Connection: close")
    head = ("HTTP/1.1 %d %s\r\n%s\r\n\r\n" % (status, _reason(status), "\r\n".join(out))).encode("latin-1", "replace")
    try:
        writer.write(head)
        if method != "HEAD" and body:
            writer.write(body)
        await writer.drain()
    except Exception:
        pass


def _make_handler(mid):
    async def handle(reader, writer):
        try:
            req = await _read_request(reader)
            if not req:
                await _respond(writer, 400, [("Content-Type", "text/plain; charset=utf-8")],
                               b"bad request", "GET")
                return
            method, path, headers, body = req
            if method == "__too_large__":
                await _respond(writer, 413, [("Content-Type", "text/plain; charset=utf-8")],
                               "请求内容超过 8MB，预览中继不支持".encode("utf-8"), "GET")
                return
            st = _PREVIEWS.get(mid)
            if not st or st.get("closed"):
                await _respond(writer, 404, [("Content-Type", "text/plain; charset=utf-8")],
                               "预览链接已失效".encode("utf-8"), method)
                return
            fwd = []
            for k, v in headers:
                if k.lower() in ("connection", "keep-alive", "proxy-connection", "transfer-encoding",
                                 "content-length", "accept-encoding", "upgrade", "te", "trailer"):
                    continue
                fwd.append([k, v])
            fwd.append(["Accept-Encoding", "identity"])
            payload = {"port": int(st["local_port"]), "method": method, "path": path,
                       "headers": fwd,
                       "body_b64": base64.b64encode(body).decode("ascii") if body else ""}
            try:
                r = await local_devices.http_request(st["device_id"], "POST", "/local_preview_proxy",
                                                     json=payload, timeout=45)
                data = r.json()
            except Exception as e:
                data = {"ok": False, "status": 502,
                        "error": "本地电脑没有响应预览请求：%s" % (str(e)[:120] or e.__class__.__name__)}
            if not isinstance(data, dict):
                data = {"ok": False, "status": 502, "error": "本地电脑返回异常"}
            if data.get("ok") is False:
                status = int(data.get("status") or 502)
                if status < 400:
                    status = 502
                out_headers = [("Content-Type", "text/plain; charset=utf-8")]
                out_body = ("预览页面打不开：%s" % (data.get("error") or "本地服务没有响应")).encode("utf-8")
            else:
                status = int(data.get("status") or 200)
                out_headers = []
                for pair in (data.get("headers") or []):
                    if isinstance(pair, (list, tuple)) and len(pair) == 2:
                        out_headers.append((str(pair[0]), str(pair[1])))
                try:
                    out_body = base64.b64decode(data.get("body_b64") or "") if data.get("body_b64") else b""
                except Exception:
                    out_body = b""
            await _respond(writer, status, out_headers, out_body, method)
        except Exception as e:
            _log("relay %s error: %s" % (mid, str(e)[:160]))
        finally:
            try:
                writer.close()
            except Exception:
                pass
    return handle


async def start(mid, device_id, internal_port, local_port):
    """建立主站到香港的反向隧道，并把本地端口经反向 WebSocket 中继出去。"""
    await stop(mid)
    try:
        server = await asyncio.start_server(_make_handler(str(mid)), "127.0.0.1", 0)
        relay_port = int(server.sockets[0].getsockname()[1])
    except Exception as e:
        raise RuntimeError("无法分配本地中继端口：%s" % str(e)[:140])
    cmd = ["ssh", "-N", "-i", port_maps.HK_KEY, "-p", str(port_maps.HK_SSH_PORT),
           "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
           "-o", "LogLevel=ERROR", "-o", "ExitOnForwardFailure=yes",
           "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3", "-o", "ConnectTimeout=15",
           "-R", "127.0.0.1:%d:127.0.0.1:%d" % (int(internal_port), int(relay_port)),
           "%s@%s" % (port_maps.HK_USER, port_maps.HK_HOST)]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    except Exception as e:
        server.close()
        try:
            await server.wait_closed()
        except Exception:
            pass
        raise RuntimeError("启动预览隧道失败：%s" % str(e)[:140])
    await asyncio.sleep(1.0)
    if proc.returncode is not None:
        err = ""
        try:
            err = (await proc.stderr.read()).decode("utf-8", "replace")[:200]
        except Exception:
            pass
        server.close()
        try:
            await server.wait_closed()
        except Exception:
            pass
        raise RuntimeError("预览隧道连接失败：%s" % (err.strip() or "ssh 退出"))
    _PREVIEWS[str(mid)] = {
        "server": server, "proc": proc, "device_id": str(device_id),
        "local_port": int(local_port), "internal_port": int(internal_port),
        "relay_port": relay_port, "started": time.time(), "closed": False,
    }
    _log("started %s device=%s local=%s internal=%s relay=%s" % (
        mid, device_id, local_port, internal_port, relay_port))
    return {"ok": True, "relay_port": relay_port}


async def stop(mid, quiet=False):
    st = _PREVIEWS.pop(str(mid or ""), None)
    if not st:
        return {"ok": True, "stopped": False}
    st["closed"] = True
    try:
        st["server"].close()
        await st["server"].wait_closed()
    except Exception:
        pass
    proc = st.get("proc")
    if proc is not None:
        try:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
        except Exception:
            pass
    if not quiet:
        _log("stopped %s" % mid)
    return {"ok": True, "stopped": True}


async def stop_all():
    for mid in list(_PREVIEWS.keys()):
        try:
            await stop(mid, quiet=True)
        except Exception:
            pass


async def sweep():
    """检查预览隧道进程是否还活着；异常退出的标记为 failed 并清理状态。"""
    dead = []
    for mid, st in list(_PREVIEWS.items()):
        proc = st.get("proc")
        if proc is not None and proc.returncode is not None:
            dead.append(mid)
    for mid in dead:
        _log("tunnel exited unexpectedly: %s" % mid)
        await stop(mid, quiet=True)
        try:
            conn = port_maps._conn()
            conn.execute("UPDATE port_maps SET status='failed' WHERE id=? AND status='active'", (mid,))
            conn.commit()
            conn.close()
        except Exception:
            pass


async def restore_active():
    """主站重启后，按数据库里仍有效的本地预览映射重新拉起中继和隧道。"""
    try:
        conn = port_maps._conn()
        rows = conn.execute("SELECT * FROM port_maps WHERE status='active'").fetchall()
        conn.close()
    except Exception:
        return
    now = time.time()
    for r in rows:
        rec = dict(r)
        wid = str(rec.get("worker_id") or "")
        if not local_devices.is_local(wid):
            continue
        try:
            if float(rec.get("expires_at") or 0) <= now or not rec.get("internal_port"):
                continue
            await start(rec["id"], wid, int(rec["internal_port"]), int(rec["local_port"]))
        except Exception as e:
            _log("restore %s failed: %s" % (rec.get("id"), str(e)[:160]))
