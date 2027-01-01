# -*- coding: utf-8 -*-
"""本地电脑（Windows 客户端）设备绑定与反向隧道。

- 客户端通过设备码流程绑定到 SSO 账号，拿到长期 device_token
- 客户端主动出站 WSS 连接到 /api/local/agent/ws，主站把原本对
  http://127.0.0.1:{port} 的 HTTP 调用反向发到客户端，客户端转发到本机 worker
- 设备在工具机池里的 id 形如 win-loc-<8位hex>，沿用 win- 前缀以复用 Windows 路径逻辑
"""
import asyncio
import base64
import hashlib
import json
import os
import secrets
import time
import uuid

import store

LOCAL_PREFIX = "win-loc-"
CODE_TTL = 600
_READY = False


def is_local(device_id):
    return str(device_id or "").startswith(LOCAL_PREFIX)


def _hash(token):
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def _conn_db():
    return store._conn()


def init_db():
    global _READY
    if _READY:
        return
    conn = _conn_db()
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS local_devices(
            id TEXT PRIMARY KEY, username TEXT NOT NULL, name TEXT NOT NULL DEFAULT '',
            os TEXT NOT NULL DEFAULT 'windows', token_hash TEXT NOT NULL,
            created_at REAL NOT NULL, last_seen REAL NOT NULL DEFAULT 0,
            revoked INTEGER NOT NULL DEFAULT 0)""")
        conn.commit()
    finally:
        conn.close()
    _READY = True


# ---------------------------------------------------------------- device rows
def _row_to_dict(row):
    if not row:
        return None
    return {k: row[k] for k in row.keys()}


def get_device(device_id):
    init_db()
    conn = _conn_db()
    try:
        r = conn.execute("SELECT * FROM local_devices WHERE id=?", (str(device_id or ""),)).fetchone()
        return _row_to_dict(r)
    finally:
        conn.close()


def get_user_device(username, device_id=""):
    init_db()
    conn = _conn_db()
    try:
        if device_id:
            r = conn.execute("SELECT * FROM local_devices WHERE id=? AND username=? AND revoked=0",
                             (str(device_id), username)).fetchone()
        else:
            r = conn.execute("SELECT * FROM local_devices WHERE username=? AND revoked=0 "
                             "ORDER BY last_seen DESC LIMIT 1", (username,)).fetchone()
        return _row_to_dict(r)
    finally:
        conn.close()


def list_user_devices(username):
    init_db()
    conn = _conn_db()
    try:
        rows = conn.execute("SELECT * FROM local_devices WHERE username=? AND revoked=0 "
                            "ORDER BY created_at DESC", (username,)).fetchall()
    finally:
        conn.close()
    out = []
    for row in rows:
        d = _row_to_dict(row)
        c = _CONNS.get(d["id"])
        out.append({
            "id": d["id"], "name": d["name"] or "我的电脑", "os": d["os"] or "windows",
            "online": bool(c and not c.closed), "busy": bool(c and c.busy),
            "sessions": int(c.sessions if c else 0),
            "last_seen": float(c.last_seen if c else d["last_seen"] or 0),
            "created_at": float(d["created_at"] or 0),
        })
    return out


def _create_device(username, name, os_name="windows"):
    init_db()
    token = "ld_" + secrets.token_urlsafe(32)
    now = time.time()
    # 同一账号同一台机器重新登录时复用原设备（刷新令牌），避免设备列表出现重复条目
    conn0 = _conn_db()
    try:
        row = conn0.execute("SELECT id FROM local_devices WHERE username=? AND name=? AND revoked=0 "
                            "ORDER BY created_at ASC", (username, (name or "我的电脑")[:64])).fetchone()
    finally:
        conn0.close()
    if row:
        conn = _conn_db()
        try:
            conn.execute("UPDATE local_devices SET token_hash=?, last_seen=? WHERE id=?",
                         (_hash(token), now, row["id"]))
            conn.commit()
        finally:
            conn.close()
        return row["id"], token
    device_id = LOCAL_PREFIX + secrets.token_hex(4)
    conn = _conn_db()
    try:
        conn.execute("INSERT INTO local_devices(id, username, name, os, token_hash, created_at, last_seen, revoked) "
                     "VALUES(?,?,?,?,?,?,?,0)",
                     (device_id, username, (name or "我的电脑")[:64], os_name or "windows",
                      _hash(token), now, 0))
        conn.commit()
    finally:
        conn.close()
    return device_id, token


def revoke_device(username, device_id):
    init_db()
    conn = _conn_db()
    try:
        cur = conn.execute("UPDATE local_devices SET revoked=1 WHERE id=? AND username=?",
                           (str(device_id or ""), username))
        conn.commit()
        n = cur.rowcount
    finally:
        conn.close()
    if n:
        c = _CONNS.get(device_id)
        if c:
            try:
                c.closed = True
                asyncio.get_event_loop().create_task(c.ws.close(code=4401))
            except Exception:
                pass
    return bool(n)


def auth_token(token):
    init_db()
    if not token:
        return None
    conn = _conn_db()
    try:
        r = conn.execute("SELECT * FROM local_devices WHERE token_hash=? AND revoked=0",
                         (_hash(token),)).fetchone()
        return _row_to_dict(r)
    finally:
        conn.close()


def touch_device(device_id):
    try:
        conn = _conn_db()
        conn.execute("UPDATE local_devices SET last_seen=? WHERE id=?", (time.time(), device_id))
        conn.commit()
        conn.close()
    except Exception:
        pass


# ---------------------------------------------------------------- device code flow
_CODES = {}


def _sweep_codes():
    now = time.time()
    for k in [k for k, v in _CODES.items() if now - float(v.get("created") or 0) > CODE_TTL]:
        _CODES.pop(k, None)


def new_code(name="", port=0, state="", os_name="windows"):
    init_db()
    _sweep_codes()
    code = "%06d" % secrets.randbelow(1000000)
    while code in _CODES:
        code = "%06d" % secrets.randbelow(1000000)
    device_code = secrets.token_urlsafe(24)
    _CODES[code] = {"code": code, "device_code": device_code,
                    "name": (str(name or "") or "我的电脑")[:64], "os": os_name or "windows",
                    "port": int(port or 0), "state": str(state or "")[:64],
                    "created": time.time(), "username": "", "device_id": "", "token": ""}
    return {"code": code, "device_code": device_code, "expires_in": CODE_TTL}


def peek_code(code):
    _sweep_codes()
    return _CODES.get(str(code or ""))


def peek_code_by_device_code(device_code):
    """按 device_code 找到绑定记录（用于把登录票据一并交回客户端）。"""
    _sweep_codes()
    for rec in _CODES.values():
        if rec.get("device_code") == str(device_code or ""):
            return rec
    return None


def approve_code(code, username):
    rec = _CODES.get(str(code or ""))
    if not rec:
        return None
    if rec.get("username"):
        return rec
    device_id, token = _create_device(username, rec.get("name") or "我的电脑", rec.get("os") or "windows")
    rec["username"] = username
    rec["device_id"] = device_id
    rec["token"] = token
    return rec


def code_token(device_code):
    """按 device_code 查询已批准结果（客户端轮询兜底用）。"""
    for rec in _CODES.values():
        if rec.get("device_code") == device_code and rec.get("username"):
            return {"device_id": rec["device_id"], "token": rec["token"],
                    "name": rec["name"], "state": rec.get("state") or ""}
    return None


# ---------------------------------------------------------------- reverse tunnel
class LocalResp:
    def __init__(self, status=200, obj=None, body=None):
        self.status_code = int(status or 200)
        self._obj = obj
        self.content = body if body is not None else json.dumps(obj or {}, ensure_ascii=False).encode("utf-8")

    def json(self):
        if self._obj is not None:
            return self._obj
        return json.loads(self.content.decode("utf-8") or "{}")

    @property
    def text(self):
        return self.content.decode("utf-8", "replace")


class LocalConn:
    def __init__(self, row, ws):
        self.id = row["id"]
        self.username = row["username"]
        self.name = row["name"] or "我的电脑"
        self.ws = ws
        self.pending = {}
        self.closed = False
        self.busy = False
        self.sessions = 0
        self.paths = {}
        self.last_seen = time.time()
        self.connected_at = time.time()

    async def _send(self, obj):
        await self.ws.send_text(json.dumps(obj, ensure_ascii=False))

    async def call(self, method, path, json_body=None, body_b64=None, headers=None, timeout=30):
        if self.closed:
            raise ConnectionError("本地电脑未连接")
        rid = uuid.uuid4().hex[:12]
        fut = asyncio.get_event_loop().create_future()
        self.pending[rid] = fut
        frame = {"type": "req", "id": rid, "method": str(method or "POST").upper(),
                 "path": str(path or "/"), "headers": headers or {}}
        if json_body is not None:
            frame["json"] = json_body
        if body_b64 is not None:
            frame["body_b64"] = body_b64
        try:
            await self._send(frame)
            resp = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self.pending.pop(rid, None)
            raise TimeoutError("本地电脑响应超时")
        except Exception:
            self.pending.pop(rid, None)
            raise
        if not isinstance(resp, dict):
            raise ConnectionError("本地电脑返回异常")
        if resp.get("error"):
            raise ConnectionError(str(resp.get("error"))[:200])
        obj = resp.get("json")
        body = None
        if obj is None and resp.get("body_b64"):
            try:
                body = base64.b64decode(resp.get("body_b64") or "")
            except Exception:
                body = b""
        return LocalResp(resp.get("status") or 200, obj, body)


_CONNS = {}


def register_conn(row, ws):
    conn = LocalConn(row, ws)
    old = _CONNS.get(conn.id)
    if old and old is not conn:
        old.closed = True
    _CONNS[conn.id] = conn
    try:
        import tools
        tools.WORKERS.add_local(conn.id, conn.name, conn.username)
    except Exception:
        pass
    touch_device(conn.id)
    return conn


def unregister_conn(conn):
    if _CONNS.get(conn.id) is conn:
        _CONNS.pop(conn.id, None)
    conn.closed = True
    for fut in list(conn.pending.values()):
        if not fut.done():
            fut.set_exception(ConnectionError("本地电脑已断开"))
    conn.pending.clear()
    try:
        import tools
        tools.WORKERS.mark_local_offline(conn.id)
    except Exception:
        pass


def handle_message(conn, msg):
    """处理客户端上行帧。"""
    if not isinstance(msg, dict):
        return
    typ = msg.get("type")
    if typ == "resp":
        rid = str(msg.get("id") or "")
        fut = conn.pending.pop(rid, None)
        if fut and not fut.done():
            fut.set_result(msg)
        return
    if typ in ("status", "hello"):
        conn.last_seen = time.time()
        if "busy" in msg:
            conn.busy = bool(msg.get("busy"))
        if "sessions" in msg:
            try:
                conn.sessions = int(msg.get("sessions") or 0)
            except Exception:
                conn.sessions = 0
        paths = msg.get("paths")
        if isinstance(paths, dict) and paths:
            conn.paths = {k: str(v) for k, v in paths.items() if isinstance(v, (str, int, float))}
        if msg.get("name"):
            conn.name = str(msg.get("name"))[:64]
        return
    if typ == "ping":
        conn.last_seen = time.time()


def is_online(device_id):
    c = _CONNS.get(str(device_id or ""))
    if not c or c.closed:
        return False
    if time.time() - c.last_seen > 90:
        return False
    return True


def conn_of(device_id):
    return _CONNS.get(str(device_id or ""))


def paths_of(device_id):
    """本地电脑的目录布局（工作/构建/截图/附件），由客户端上报的 root 推导。"""
    c = _CONNS.get(str(device_id or ""))
    root = ""
    if c and isinstance(c.paths, dict):
        root = str(c.paths.get("root") or "")
    if not root:
        return {}
    root = root.replace("\\", "/").rstrip("/")
    return {
        "win": True,
        "root": root,
        "work": root + "/work", "work_disp": (root + "/work").replace("/", "\\"),
        "build": root + "/build", "shot": root + "/shot",
        "attach": root + "/attach", "attach_github": root + "/attach/github",
        "attach_persist": root + "/work/.newera_attachments",
    }


def display_name(device_id):
    c = _CONNS.get(str(device_id or ""))
    if c and c.name:
        return c.name
    d = get_device(device_id) or {}
    return d.get("name") or "我的电脑"


async def http_request(device_id, method, path, json=None, body=None, headers=None, timeout=30):
    conn = _CONNS.get(str(device_id or ""))
    if not conn or conn.closed:
        raise ConnectionError("本地电脑未连接")
    body_b64 = base64.b64encode(body).decode("ascii") if isinstance(body, (bytes, bytearray)) else None
    return await conn.call(method, path, json_body=json, body_b64=body_b64, headers=headers, timeout=timeout)
