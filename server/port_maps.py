"""AI 自主端口映射：把云电脑（GitHub Actions 工具机）上的端口暴露到香港公网。

架构：
  工具机本地端口
    --(worker ssh -R 127.0.0.1:<hk内部端口> / UDP TCP 桥)--> 香港 127.0.0.1:<hk内部端口>
    --(香港 socat / nginx / UDP 中继)--> 香港公网 preview.newera2625.top:<端口> 或 <随机前缀>.preview.newera2625.top（80/443，链接不带端口）

主站只做编排与状态记录：调用香港管理脚本分配/释放端口，调用工具机启动/停止反向隧道。
域名映射默认走香港的 80/443 标准端口（HTTPS 链接不带端口），每条映射有效期为 1 小时，到期后香港侧自动清理、链接失效。
"""
import asyncio
import base64
import json
import os
import re
import secrets
import sqlite3
import time

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE, "data", "ai.db")

HK_HOST = os.environ.get("PORTMAP_HK_HOST", "45.136.15.27").strip()
HK_SSH_PORT = int(os.environ.get("PORTMAP_HK_SSH_PORT", "46318") or 46318)
HK_KEY = os.environ.get("PORTMAP_HK_KEY", "/root/.ssh/newera-tunnel_ed25519").strip()
HK_USER = os.environ.get("PORTMAP_HK_USER", "root").strip()
HK_SCRIPT = "/usr/local/bin/newera-portmap-hk.py"
DOMAIN_BASE = os.environ.get("PREVIEW_BASE", "preview.newera2625.top").strip().strip(".") or "preview.newera2625.top"
DOMAIN_PORT = int(os.environ.get("PREVIEW_PORT", "443") or 443)
TTL_SECONDS = int(os.environ.get("PORTMAP_TTL_SECONDS", "3600") or 3600)


class PortMapError(RuntimeError):
    pass


def _conn():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = _conn()
    conn.execute("""CREATE TABLE IF NOT EXISTS port_maps(
        id TEXT PRIMARY KEY,
        cid TEXT NOT NULL,
        username TEXT NOT NULL,
        worker_id TEXT,
        protocol TEXT NOT NULL,
        mode TEXT NOT NULL,
        local_port INTEGER NOT NULL,
        public_port INTEGER,
        internal_port INTEGER,
        subdomain TEXT,
        host TEXT,
        url TEXT,
        status TEXT NOT NULL DEFAULT 'active',
        created_at REAL NOT NULL,
        expires_at REAL
    )""")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(port_maps)").fetchall()}
    if "expires_at" not in cols:
        conn.execute("ALTER TABLE port_maps ADD COLUMN expires_at REAL")
    # 旧数据补齐 expires_at：按 created_at + 1 小时
    rows = conn.execute("SELECT id, created_at FROM port_maps WHERE expires_at IS NULL").fetchall()
    for r in rows:
        try:
            exp = float(r["created_at"] or time.time()) + TTL_SECONDS
        except Exception:
            exp = time.time() + TTL_SECONDS
        conn.execute("UPDATE port_maps SET expires_at=? WHERE id=?", (exp, r["id"]))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_port_maps_cid ON port_maps(cid)")
    conn.commit()
    conn.close()


def _row_dict(row):
    return dict(row) if row else None


def _b64json(payload):
    return base64.urlsafe_b64encode(json.dumps(payload, ensure_ascii=False).encode("utf-8")).decode("ascii").rstrip("=")


async def _hk_call(action, payload=None, timeout=45):
    """调用香港端口映射管理脚本，返回 JSON 结果。"""
    args = [
        "ssh", "-i", HK_KEY, "-p", str(HK_SSH_PORT),
        "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
        "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15",
        "%s@%s" % (HK_USER, HK_HOST),
        "python3", HK_SCRIPT, action, _b64json(payload or {}),
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except Exception as e:
        raise PortMapError("无法连接香港映射服务：%s" % str(e)[:160])
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        raise PortMapError("香港映射服务响应超时")
    out = (out_b or b"").decode("utf-8", "replace").strip()
    err = (err_b or b"").decode("utf-8", "replace").strip()
    data = None
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                data = json.loads(line)
                break
            except Exception:
                pass
    if not isinstance(data, dict):
        raise PortMapError("香港映射服务返回异常：%s" % (err or out or "无输出")[:260])
    if not data.get("ok"):
        raise PortMapError(str(data.get("error") or "香港映射操作失败")[:300])
    return data


def _valid_port(p):
    try:
        p = int(p)
    except Exception:
        return 0
    return p if 1 <= p <= 65535 else 0


def _expires_at_of(rec):
    try:
        exp = float(rec.get("expires_at"))
        if exp > 0:
            return exp
    except Exception:
        pass
    try:
        return float(rec.get("created_at") or 0) + TTL_SECONDS
    except Exception:
        return time.time() + TTL_SECONDS


def _preview_from_row(rec, now=None):
    now = time.time() if now is None else float(now)
    exp = _expires_at_of(rec)
    status = str(rec.get("status") or "")
    if status == "active" and exp <= now:
        status = "expired"
    active = status == "active" and exp > now
    url = rec.get("url") or ""
    if not url and rec.get("mode") == "domain" and rec.get("subdomain"):
        url = "https://%s.%s%s/" % (rec.get("subdomain"), DOMAIN_BASE,
                                     "" if DOMAIN_PORT == 443 else ":%d" % DOMAIN_PORT)
    elif not url and rec.get("public_port"):
        url = "%s:%s" % (DOMAIN_BASE, rec.get("public_port"))
    return {
        "id": rec.get("id") or "",
        "url": url,
        "mode": rec.get("mode") or "",
        "protocol": rec.get("protocol") or "tcp",
        "status": status,
        "active": bool(active),
        "expires_at": exp,
        "remaining_seconds": max(0, int(exp - now)),
    }


async def free_ports(protocol="tcp", count=10):
    data = await _hk_call("free_ports", {"protocol": protocol, "count": count})
    return {
        "ok": True,
        "protocol": data.get("protocol") or protocol,
        "ports": data.get("ports") or [],
        "pool": data.get("pool") or [],
        "domain_base": data.get("domain_base") or DOMAIN_BASE,
        "domain_port": int(data.get("domain_port") or DOMAIN_PORT),
        "ttl_seconds": int(data.get("ttl_seconds") or TTL_SECONDS),
    }


def _random_subdomain():
    # 预览域名前缀一律随机生成，不再采用调用方自定义前缀
    return "p-" + secrets.token_hex(4)


async def create(cid, username, worker_id, local_port, protocol="tcp", mode="port",
                 public_port=None, subdomain=""):
    """分配公网入口并在指定云电脑 / 本地电脑上建立反向隧道。默认有效期 1 小时。

    worker_id 是本地电脑（win-loc-*）时，不走工具机 dispatch，而是由主站 local_previews
    保持一条到香港的 ssh -R 隧道，并把请求经本地设备反向 WebSocket 中继到本机端口。
    """
    import local_devices as _ld
    _is_local = _ld.is_local(worker_id)
    protocol = str(protocol or "tcp").strip().lower()
    mode = str(mode or "port").strip().lower()
    if protocol not in ("tcp", "udp"):
        raise PortMapError("protocol 只能是 tcp 或 udp")
    if mode not in ("domain", "port"):
        raise PortMapError("mode 只能是 domain 或 port")
    if mode == "domain" and protocol != "tcp":
        raise PortMapError("域名映射（HTTPS 443）只支持 TCP 服务；UDP 请用 mode=port")
    if _is_local and protocol == "udp":
        raise PortMapError("本地电脑的预览暂不支持 UDP，仅支持网页/HTTP 类 TCP 服务")
    lp = _valid_port(local_port)
    if not lp:
        raise PortMapError("local_port 必须是 1-65535 的端口号")
    if not worker_id:
        raise PortMapError("当前任务还没有绑定云电脑：请先在任务模式启动云电脑，再让 AI 映射端口")
    mid = "pm" + secrets.token_hex(9)
    pp = None
    if public_port not in (None, ""):
        pp = _valid_port(public_port)
        if not pp:
            raise PortMapError("public_port 必须是 1-65535 的端口号")

    now = time.time()
    expires_at = now + TTL_SECONDS
    alloc = await _hk_call("allocate", {
        "id": mid, "protocol": protocol, "mode": mode,
        "public_port": pp, "expires_at": expires_at,
    })
    m = alloc.get("mapping") or {}
    if not m.get("id"):
        raise PortMapError("香港映射服务没有返回映射信息")
    sub = str(m.get("subdomain") or "") if mode == "domain" else ""
    expires_at = float(m.get("expires_at") or expires_at)
    row = {
        "id": mid, "cid": cid, "username": username or "", "worker_id": worker_id,
        "protocol": protocol, "mode": mode, "local_port": lp,
        "public_port": int(m.get("public_port") or 0),
        "internal_port": int(m.get("internal_port") or 0),
        "subdomain": sub,
        "host": m.get("host") or "",
        "url": m.get("url") or "",
        "status": "pending", "created_at": now, "expires_at": expires_at,
    }
    conn = _conn()
    try:
        conn.execute("""INSERT INTO port_maps(id, cid, username, worker_id, protocol, mode,
                        local_port, public_port, internal_port, subdomain, host, url, status,
                        created_at, expires_at)
                        VALUES(:id,:cid,:username,:worker_id,:protocol,:mode,:local_port,
                        :public_port,:internal_port,:subdomain,:host,:url,:status,
                        :created_at,:expires_at)""", row)
        conn.commit()
    finally:
        conn.close()

    if _is_local:
        try:
            import local_previews as _lp
            res = await _lp.start(mid, worker_id, row["internal_port"], lp)
        except Exception as e:
            res = {"ok": False, "error": str(e)}
    else:
        import tools
        try:
            res = await tools.WORKERS.dispatch("port_forward_start", {
                "id": mid, "protocol": protocol, "local_port": lp,
                "hk_internal_port": row["internal_port"],
            }, worker_id=worker_id, timeout=90)
        except Exception as e:
            res = {"ok": False, "error": str(e)}
    if not isinstance(res, dict) or res.get("ok") is False:
        err = (res or {}).get("error") if isinstance(res, dict) else "工具机没有响应"
        try:
            await _hk_call("release", {"id": mid})
        except Exception:
            pass
        conn = _conn()
        try:
            conn.execute("UPDATE port_maps SET status='failed' WHERE id=?", (mid,))
            conn.commit()
        finally:
            conn.close()
        if _is_local:
            raise PortMapError("本地电脑建立预览隧道失败：%s" % (str(err or "未知错误")[:220]))
        raise PortMapError("工具机建立反向隧道失败：%s" % (str(err or "未知错误")[:220]))

    conn = _conn()
    try:
        conn.execute("UPDATE port_maps SET status='active' WHERE id=?", (mid,))
        conn.commit()
        got = conn.execute("SELECT * FROM port_maps WHERE id=?", (mid,)).fetchone()
    finally:
        conn.close()
    out = _row_dict(got) or row
    out["ok"] = True
    out["worker"] = worker_id
    if _is_local:
        out["local"] = True
    out["expires_at"] = expires_at
    out["expires_in"] = max(0, int(expires_at - time.time()))
    out["valid_seconds"] = TTL_SECONDS
    if mode == "domain":
        out["public_url"] = out.get("url") or (
            "https://%s.%s%s/" % (sub, DOMAIN_BASE,
                                  "" if DOMAIN_PORT == 443 else ":%d" % DOMAIN_PORT) if sub else "")
    elif protocol == "udp":
        out["public_url"] = "%s:%d (UDP)" % (DOMAIN_BASE, row["public_port"])
    else:
        out["public_url"] = "%s:%d" % (DOMAIN_BASE, row["public_port"])
    out["preview"] = _preview_from_row(out)
    return out


async def delete(cid, map_id):
    conn = _conn()
    try:
        row = conn.execute("SELECT * FROM port_maps WHERE id=? AND cid=?", (map_id, cid)).fetchone()
    finally:
        conn.close()
    if not row:
        return {"ok": True, "deleted": False, "message": "没有找到这个映射（可能已删除）"}
    rec = _row_dict(row)
    if rec.get("worker_id"):
        try:
            import local_devices as _ld
            if _ld.is_local(rec["worker_id"]):
                import local_previews
                await local_previews.stop(map_id)
            else:
                import tools
                await tools.WORKERS.dispatch("port_forward_stop", {"id": map_id},
                                             worker_id=rec["worker_id"], timeout=35)
        except Exception:
            pass
    hk_ok = True
    hk_err = ""
    try:
        await _hk_call("release", {"id": map_id})
    except Exception as e:
        hk_ok = False
        hk_err = str(e)[:200]
    conn = _conn()
    try:
        conn.execute("UPDATE port_maps SET status='deleted' WHERE id=?", (map_id,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": hk_ok, "deleted": True, "map_id": map_id, "warning": hk_err}


def _expire_row_if_needed(rec, now=None):
    now = time.time() if now is None else float(now)
    if rec.get("status") == "active" and _expires_at_of(rec) <= now:
        rec["status"] = "expired"
        try:
            conn = _conn()
            conn.execute("UPDATE port_maps SET status='expired' WHERE id=? AND status='active'",
                         (rec["id"],))
            conn.commit()
            conn.close()
        except Exception:
            pass
    return rec


def list_maps(cid, include_all=False):
    conn = _conn()
    try:
        if include_all:
            rows = conn.execute("SELECT * FROM port_maps WHERE cid=? ORDER BY created_at DESC", (cid,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM port_maps WHERE cid=? AND status='active' ORDER BY created_at DESC", (cid,)).fetchall()
    finally:
        conn.close()
    now = time.time()
    out = []
    for r in rows:
        rec = _expire_row_if_needed(_row_dict(r), now)
        if not include_all and rec.get("status") != "active":
            continue
        pv = _preview_from_row(rec, now)
        rec["active"] = pv["active"]
        rec["expires_at"] = pv["expires_at"]
        rec["expires_in"] = pv["remaining_seconds"]
        out.append(rec)
    return out


def latest_preview(cid):
    """返回该任务最近一条域名映射的预览状态（不自动创建链接）。"""
    try:
        conn = _conn()
        row = conn.execute("SELECT * FROM port_maps WHERE cid=? AND mode='domain' "
                           "ORDER BY created_at DESC LIMIT 1", (cid,)).fetchone()
        conn.close()
        if not row:
            return {"url": "", "active": False, "status": "none", "expires_at": 0,
                    "remaining_seconds": 0, "id": ""}
        rec = _expire_row_if_needed(_row_dict(row))
        return _preview_from_row(rec)
    except Exception:
        return {"url": "", "active": False, "status": "error", "expires_at": 0,
                "remaining_seconds": 0, "id": ""}


def latest_domain_url(cid):
    """仅返回仍有效的域名映射 URL；已过期或未创建返回空串。"""
    pv = latest_preview(cid)
    return pv.get("url") if pv.get("active") else ""


def _extract_port_map_id(tool):
    """从 port_map 工具卡片里提取映射 id 与 URL（兼容旧历史数据）。"""
    if not isinstance(tool, dict) or tool.get("name") not in ("port_map", "preview"):
        return "", ""
    if tool.get("ok") is False:
        return "", ""
    payload = tool.get("payload")
    if not isinstance(payload, dict):
        try:
            payload = json.loads(tool.get("output") or "{}")
        except Exception:
            payload = {}
    mid = str((payload or {}).get("id") or (payload or {}).get("map_id") or "")
    url = str((payload or {}).get("url") or (payload or {}).get("public_url") or "")
    if not mid:
        m = re.search(r"id:\s*(pm[a-z0-9]+)", str(tool.get("summary") or "") + " " + str(tool.get("output") or ""))
        if m:
            mid = m.group(1)
    if not url:
        m = re.search(r"https://[a-z0-9.-]+\.preview\.newera2625\.top(?::\d+)?/?", 
                      str(tool.get("summary") or "") + "\n" + str(tool.get("output") or ""))
        if m:
            url = m.group(0)
    return mid, url


def _decorate_tool_entry(tool, rows_by_id, cid_latest, now):
    if not isinstance(tool, dict) or tool.get("name") not in ("port_map", "preview"):
        return
    if tool.get("ok") is False:
        return
    mid, url = _extract_port_map_id(tool)
    rec = None
    if mid and mid in rows_by_id:
        rec = rows_by_id[mid]
    elif not mid and cid_latest:
        rec = cid_latest
    if rec:
        pv = _preview_from_row(_expire_row_if_needed(dict(rec), now), now)
        if mid:
            pv["id"] = mid
        tool["preview"] = pv
    elif url:
        # DB 里找不到时至少按 1 小时规则回退（兼容极旧历史）
        try:
            payload = json.loads(tool.get("output") or "{}")
        except Exception:
            payload = {}
        created = float((payload or {}).get("created_at") or 0)
        exp = float((payload or {}).get("expires_at") or (created + TTL_SECONDS if created else 0))
        active = bool(exp and exp > now and tool.get("ok") is not False)
        tool["preview"] = {
            "id": mid, "url": url, "mode": "domain", "protocol": "tcp",
            "status": "active" if active else ("expired" if exp else "unknown"),
            "active": active, "expires_at": exp,
            "remaining_seconds": max(0, int(exp - now)) if exp else 0,
        }


def decorate_messages(cid, msgs):
    """给历史消息里的 port_map 工具卡片补上当前预览状态（有效/无效/到期时间）。"""
    if not msgs:
        return msgs
    try:
        conn = _conn()
        rows = conn.execute("SELECT * FROM port_maps WHERE cid=?", (cid,)).fetchall()
        conn.close()
    except Exception:
        return msgs
    now = time.time()
    rows_by_id = {}
    latest = None
    for r in rows:
        d = dict(r)
        rows_by_id[d["id"]] = d
        if d.get("mode") == "domain":
            if latest is None or float(d.get("created_at") or 0) > float(latest.get("created_at") or 0):
                latest = d
    for m in msgs:
        if not isinstance(m, dict):
            continue
        for t in (m.get("tools") or []):
            _decorate_tool_entry(t, rows_by_id, latest, now)
        for b in (m.get("blocks") or []):
            if isinstance(b, dict) and b.get("type") == "tool":
                _decorate_tool_entry(b, rows_by_id, latest, now)
    return msgs


async def reap_expired():
    """清理已到期映射：香港侧清理 nginx/socat/中继，并同步主站数据库状态。"""
    try:
        import local_previews
        await local_previews.sweep()
    except Exception:
        pass
    hk_expired = []
    try:
        data = await _hk_call("reap", {}, timeout=30)
        hk_expired = list(data.get("expired") or [])
    except Exception:
        pass
    now = time.time()
    expired_ids = []
    conn = _conn()
    try:
        rows = conn.execute("SELECT * FROM port_maps WHERE status='active'").fetchall()
        for r in rows:
            rec = dict(r)
            exp = _expires_at_of(rec)
            if rec["id"] in hk_expired or exp <= now:
                if rec["id"] not in hk_expired:
                    try:
                        await _hk_call("release", {"id": rec["id"]}, timeout=20)
                    except Exception:
                        pass
                conn.execute("UPDATE port_maps SET status='expired' WHERE id=? AND status='active'",
                             (rec["id"],))
                expired_ids.append(rec["id"])
        conn.commit()
    finally:
        conn.close()
    for mid in expired_ids:
        try:
            import local_previews
            await local_previews.stop(mid, quiet=True)
        except Exception:
            pass
    return hk_expired


async def reap_loop(interval=60):
    while True:
        try:
            await reap_expired()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        await asyncio.sleep(interval)


async def cleanup_cid(cid, worker_id=""):
    """任务结束/云电脑回收时释放该会话的所有端口映射（best effort）。"""
    if not cid:
        return
    rows = list_maps(cid, include_all=False)
    if not rows:
        return
    import tools
    for rec in rows:
        mid = rec["id"]
        try:
            wid = rec.get("worker_id") or worker_id
            if wid:
                try:
                    import local_devices as _ld
                    if _ld.is_local(wid):
                        import local_previews
                        await local_previews.stop(mid, quiet=True)
                    else:
                        await tools.WORKERS.dispatch("port_forward_stop", {"id": mid},
                                                     worker_id=wid, timeout=20)
                except Exception:
                    pass
            try:
                await _hk_call("release", {"id": mid}, timeout=30)
            except Exception:
                pass
        except Exception:
            pass
        conn = _conn()
        try:
            conn.execute("UPDATE port_maps SET status='closed' WHERE id=?", (mid,))
            conn.commit()
        finally:
            conn.close()
