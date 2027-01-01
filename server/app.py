"""新启年 AI —— ai.newera2625.top

FastAPI 单体：SSO 登录、会话存储、AI 模型流式对话、浏览器工具机调度。
"""
import asyncio
import base64
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import shlex
import sqlite3
import time
import urllib.parse
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse, Response
from fastapi.staticfiles import StaticFiles
import httpx

BASE = Path(__file__).resolve().parent


def _load_env():
    p = BASE / ".env"
    if not p.exists():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env()

import store          # noqa: E402
import tools          # noqa: E402
import fleet          # noqa: E402
import fleet_state    # noqa: E402
import chat_agent     # noqa: E402
import runs           # noqa: E402
import llm            # noqa: E402
import agent_store    # noqa: E402
import agent_api      # noqa: E402
import agent_engine   # noqa: E402
import machine_manager  # noqa: E402
import live_recorder  # noqa: E402
import preview_links  # noqa: E402
import port_maps  # noqa: E402
import local_devices  # noqa: E402 本地电脑（Windows 客户端反向隧道）

SSO_BASE = os.environ.get("SSO_BASE", "http://127.0.0.1:12058").rstrip("/")
SSO_PUBLIC = os.environ.get("SSO_PUBLIC", "https://sso.newera2625.top").rstrip("/")
SITE_URL = os.environ.get("SITE_URL", "https://ai.newera2625.top").rstrip("/")
APP_TITLE = os.environ.get("APP_TITLE", "NewEra Copilot")
SHOT_NAME_RE = re.compile(r"^[a-f0-9]{32}\.(jpg|png)$")
TTS_UPSTREAM = os.environ.get("TTS_UPSTREAM_URL", "https://tts.wangwangit.com/v1/audio/speech").strip()
TTS_PROXY_URL = os.environ.get("TTS_PROXY_URL", "http://127.0.0.1:7890").strip()
TTS_ORIGIN = "https://tts.wangwangit.com"
TTS_VOICE_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")


@asynccontextmanager
async def lifespan(app):
    store.init_db()
    _wb_term_init()
    try:
        _n_stale = live_recorder.finalize_stale_lives()
        if _n_stale:
            print("[live] finalized %d stale stream(s) on startup" % _n_stale, flush=True)
    except Exception as _e:
        print("[live] startup sweep failed: %s" % str(_e)[:140], flush=True)
    tools.init_tools_db()
    agent_store.init_db()
    tools.WORKERS.start()
    # 任务模式：不再自动续期机群，只有新建任务时才按槽位拉起工具机
    cleanup_task = asyncio.create_task(tools.local_cleanup_loop())
    preview_links.init_db()
    try:
        _deliver_init()
    except Exception as e:
        print("[deliver] init failed: %s" % str(e)[:120], flush=True)
    port_maps.init_db()
    try:
        import local_previews as _lpv
        await _lpv.restore_active()
    except Exception as _e:
        print("[local-preview] restore failed: %s" % str(_e)[:140], flush=True)
    portmap_reap_task = asyncio.create_task(port_maps.reap_loop())
    import workspace_orchestrator
    workspace_orchestrator.start()
    machine_manager.start_scheduler()
    health_task = asyncio.create_task(_realm_health_start())
    yield
    try:
        health_task.cancel()
        await health_task
    except asyncio.CancelledError:
        pass
    except Exception:
        pass
    portmap_reap_task.cancel()
    try:
        await portmap_reap_task
    except asyncio.CancelledError:
        pass
    except Exception:
        pass
    try:
        import local_previews as _lpv
        await _lpv.stop_all()
    except Exception:
        pass
    cleanup_task.cancel()
    try:
        await cleanup_task
    except asyncio.CancelledError:
        pass
    except Exception:
        pass
    await fleet_state.SCHEDULER.stop()
    await tools.WORKERS.stop()
    tools.shutdown_local()


async def _realm_health_start():
    """服务启动先探一次，之后按间隔轮询国内/国际出口。"""
    try:
        await llm.probe_all()
    except Exception as e:
        print("[health] initial probe failed: %s" % str(e)[:120], flush=True)
    await llm.health_loop()


app = FastAPI(title=APP_TITLE, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


# ------------------------------------------------------------------ 大文件交付
# publish_file 走 GitHub，超过 100MB 会被拒；大文件改由工具机直传主站，
# 生成 https://ai.newera2625.top/dl/<token>/<文件名> 这样的正式下载链接。
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DELIVER_DIR = os.path.join(BASE_DIR, "data", "deliver")
DELIVER_MAX = int(os.environ.get("DELIVER_MAX_BYTES", str(3 * 1024 * 1024 * 1024)))


def _deliver_init():
    os.makedirs(DELIVER_DIR, exist_ok=True)
    conn = store._conn()
    conn.execute("""CREATE TABLE IF NOT EXISTS deliveries(
        token TEXT PRIMARY KEY, cid TEXT, username TEXT, name TEXT, size INTEGER DEFAULT 0,
        created_at REAL, used INTEGER DEFAULT 0)""")
    conn.commit()


def deliver_new_token(cid, username, name, size=0):
    """给待上传的大文件开一个下载位（token 不可猜测）。"""
    import secrets
    token = secrets.token_hex(16)
    conn = store._conn()
    conn.execute("INSERT INTO deliveries(token, cid, username, name, size, created_at, used) "
                 "VALUES(?,?,?,?,?,?,0)", (token, cid, username, name, int(size or 0), time.time()))
    conn.commit()
    return token


@app.post("/api/deliver/upload")
async def api_deliver_upload(token: str, request: Request, file: UploadFile = File(...)):
    conn = store._conn()
    row = conn.execute("SELECT * FROM deliveries WHERE token=?", (token,)).fetchone()
    if not row:
        raise HTTPException(404, "上传位不存在")
    name = os.path.basename(file.filename or row["name"] or "file")
    safe = "".join(ch for ch in name if ch not in '\\/:*?"<>|').strip() or "file"
    d = os.path.join(DELIVER_DIR, token)
    os.makedirs(d, exist_ok=True)
    target = os.path.join(d, safe)
    size = 0
    with open(target, "wb") as f:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > DELIVER_MAX:
                f.close()
                try:
                    os.unlink(target)
                except Exception:
                    pass
                raise HTTPException(413, "文件超过交付上限")
            f.write(chunk)
    conn.execute("UPDATE deliveries SET used=1, size=?, name=? WHERE token=?", (size, safe, token))
    conn.commit()
    base = (os.environ.get("PUBLIC_BASE") or "https://ai.newera2625.top").rstrip("/")
    return {"ok": True, "size": size, "url": base + "/dl/" + token + "/" + urllib.parse.quote(safe)}


@app.get("/dl/{token}/{name}")
async def api_deliver_download(token: str, name: str):
    conn = store._conn()
    row = conn.execute("SELECT * FROM deliveries WHERE token=?", (token,)).fetchone()
    if not row or not row["used"]:
        raise HTTPException(404, "文件不存在或已过期")
    d = os.path.join(DELIVER_DIR, token)
    path = os.path.join(d, os.path.basename(name))
    if not os.path.isfile(path):
        raise HTTPException(404, "文件不存在")
    headers = {"Content-Disposition": "attachment; filename*=UTF-8''%s"
               % urllib.parse.quote(os.path.basename(name))}
    return FileResponse(path, media_type="application/octet-stream", headers=headers)


@app.get("/api/models")
async def api_models():
    """当前可选模型 + 两条出口健康度（前端据此动态生成模型菜单）。"""
    models = llm.available_models()
    health = llm.health_snapshot()
    return {"models": models, "health": health,
            "default": (models[0]["id"] if models else "")}


@app.get("/api/office-preview")
async def api_office_preview(request: Request, url: str = "", name: str = ""):
    """Office 文件在线预览（docx/pptx/xlsx）：服务端解析成 HTML，下载卡片点“预览”打开。"""
    await require_user(request)
    try:
        import office_preview
    except Exception as e:
        return HTMLResponse("<html><body><p>预览模块不可用：%s</p></body></html>" % str(e), status_code=500)
    try:
        html = await office_preview.render_url(url, name)
    except ValueError as e:
        return HTMLResponse(office_preview.error_html(str(e), name=name, url=url), status_code=400)
    except Exception as e:
        return HTMLResponse(office_preview.error_html("预览生成失败：%s" % str(e)[:160], name=name, url=url),
                            status_code=500)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")




@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return resp


# ------------------------------------------------------------------ SSO
async def sso_user(request: Request):
    cookie = request.headers.get("cookie", "") or ""
    if "auth_token" not in cookie:
        return None
    try:
        async with httpx.AsyncClient(timeout=5.0) as c:
            r = await c.get(SSO_BASE + "/api/status", headers={"Cookie": cookie})
        d = r.json()
        if d.get("code") == 200:
            u = (d.get("data") or {}).get("user") or {}
            if u.get("username"):
                return {
                    "id": u.get("id"),
                    "username": u.get("username"),
                    "nickname": u.get("nickname") or u.get("username"),
                    "avatar": u.get("avatar") or "",
                    "is_admin": bool(u.get("is_admin", 0)),
                }
    except Exception:
        pass
    return None


async def require_user(request: Request):
    u = await sso_user(request)
    if not u:
        raise HTTPException(401, "未登录，请先使用新启年 SSO 登录")
    return u


async def require_admin(request: Request):
    u = await require_user(request)
    if not u.get("is_admin"):
        raise HTTPException(403, "需要管理员权限")
    return u


app.include_router(agent_api.build_router(require_user))

import mcp_gateway  # 标准 MCP 网关：任何 MCP 客户端都能驱动工具机工作目录与交付
app.include_router(mcp_gateway.build_router())


@app.get("/api/sso/check")
async def sso_check(request: Request):
    u = await sso_user(request)
    return {"logged_in": bool(u), "user": u,
            "login_url": SSO_PUBLIC + "/login?redirect=" + urllib.parse.quote(SITE_URL + "/chat", safe="")}


@app.get("/api/me")
async def api_me(request: Request):
    u = await require_user(request)
    return {"user": u, "conversation_count": store.count_conversations(u["username"]),
            "site": SITE_URL, "sso": SSO_PUBLIC}


# ------------------------------------------------------------------ conversations
@app.get("/api/conversations")
async def api_conversations(request: Request):
    u = await require_user(request)
    convs = _decorate_conversations(store.list_conversations(u["username"]))
    return {"conversations": convs}


@app.post("/api/conversations")
async def api_new_conversation(request: Request):
    u = await require_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    title = (body.get("title") or "新对话").strip()[:60]
    kind = (body.get("kind") or body.get("work_mode") or "work").strip().lower()
    return {"conversation": store.create_conversation(u["username"], title, kind=kind)}


@app.get("/api/conversations/search")
async def api_search_conversations(request: Request, q: str = ""):
    u = await require_user(request)
    q = (q or "").strip()
    if not q:
        return {"conversations": [], "query": ""}
    return {"conversations": _decorate_conversations(store.search_conversations(u["username"], q)), "query": q}


@app.get("/api/conversations/{cid}")
async def api_get_conversation(cid: str, request: Request):
    u = await require_user(request)
    conv = store.get_conversation(cid, u["username"])
    if not conv:
        raise HTTPException(404, "会话不存在")
    msgs = store.get_messages(cid)
    try:
        port_maps.decorate_messages(cid, msgs)
    except Exception:
        pass
    live = store.live_get(cid)
    if live:
        # 如果最后一条助手消息已经晚于本轮开始，说明这轮已经收尾，快照可以丢弃
        last = next((m for m in reversed(msgs) if m.get("role") == "assistant"), None)
        if last and (last.get("created_at") or 0) >= (live.get("started_at") or 0) + 0.05:
            live = None
        else:
            run = runs.MANAGER.get(cid)
            live["active"] = bool(run and not run.done and run.username == u["username"])
            if not live["active"] and time.time() - (live.get("updated_at") or 0) > 12 * 3600:
                live = None
            elif not live["active"]:
                live["status"] = "interrupted"
    if live:
        conv["live"] = True
    return {"conversation": _decorate_conversations([conv])[0], "messages": msgs, "live": live}


@app.patch("/api/conversations/{cid}")
async def api_rename_conversation(cid: str, request: Request):
    u = await require_user(request)
    if not store.get_conversation(cid, u["username"]):
        raise HTTPException(404, "会话不存在")
    try:
        body = await request.json()
    except Exception:
        body = {}
    kind = str(body.get("kind") or "").strip().lower()
    if kind in ("chat", "work"):
        store.set_conversation_kind(cid, u["username"], kind)
        try:
            agent_store.update_conversation(cid, kind=kind)
        except Exception:
            pass
    title = (body.get("title") or "").strip()
    if title:
        store.rename_conversation(cid, u["username"], title)
    if "pinned" in body:
        pval = body.get("pinned")
        pinned = pval if isinstance(pval, bool) else str(pval).strip().lower() in ("1", "true", "yes", "on")
        store.set_conversation_pinned(cid, u["username"], pinned)
    conv = store.get_conversation(cid, u["username"]) or {}
    return {"ok": True, "pinned": bool(conv.get("pinned"))}


@app.delete("/api/conversations/{cid}")
async def api_delete_conversation(cid: str, request: Request):
    u = await require_user(request)
    try:
        conv = agent_store.get_conversation(cid, u["username"]) or {}
        if (conv.get("machine_state") or "") in ("allocating", "booting", "ready", "stopping"):
            import machine_manager
            await machine_manager.pause(cid, u["username"])
    except Exception as e:
        print("[delete] pause machine failed: %s" % (str(e) or e.__class__.__name__)[:150], flush=True)
    ok = store.delete_conversation(cid, u["username"])
    if not ok:
        raise HTTPException(404, "会话不存在")
    return {"ok": True}


# ------------------------------------------------------------------ chat (SSE, background)
def _run_stream(run, request):
    """订阅一个后台任务；断开连接只取消订阅，不取消任务。"""

    async def gen():
        q = run.subscribe()
        try:
            yield "retry: 3000\n\n"
            while True:
                try:
                    item = await asyncio.wait_for(q.get(), timeout=15)
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        break
                    yield ": keepalive\n\n"
                    continue
                if item is None:
                    break
                yield "data: " + json.dumps(item, ensure_ascii=False) + "\n\n"
        finally:
            run.unsubscribe(q)

    return StreamingResponse(
        gen(), media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


def _get_run(request, u, cid):
    if not cid or not store.get_conversation(cid, u["username"]):
        raise HTTPException(404, "会话不存在")
    run = runs.MANAGER.get(cid)
    if run and run.username != u["username"]:
        return None
    return run


@app.post("/api/chat")
async def api_chat(request: Request):
    u = await require_user(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "请求格式错误")
    message = (body.get("message") or "").strip()
    upload_ids = body.get("upload_ids")
    if not isinstance(upload_ids, list):
        upload_ids = []
    upload_ids = [str(x).strip() for x in upload_ids if str(x).strip()][:store.MAX_UPLOAD_FILES]
    thinking_level = str(body.get("thinking_level") or "auto").strip().lower()
    chat_thinking = bool(body.get("chat_thinking"))
    if not message and not upload_ids:
        raise HTTPException(400, "消息和文件不能同时为空")
    if len(message) > 100000:
        raise HTTPException(400, "消息过长（最多 100000 字）")
    work_mode = (body.get("work_mode") or "work").strip().lower()
    if work_mode not in ("chat", "work"):
        work_mode = "work"
    skills = body.get("skills")
    if not isinstance(skills, list):
        skills = None
    chat_tools = body.get("chat_tools")
    if not isinstance(chat_tools, list):
        chat_tools = None
    else:
        chat_tools = [str(x).strip().lower() for x in chat_tools if str(x).strip()][:20]
    model = llm.normalize_model(body.get("model"))
    cid = (body.get("conversation_id") or "").strip()
    if cid:
        conv = store.get_conversation(cid, u["username"])
        if not conv:
            raise HTTPException(404, "会话不存在")
        work_mode = conv["kind"]
    else:
        cid = store.create_conversation(u["username"], kind=work_mode)["id"]
    if upload_ids:
        owned = {row["id"] for row in store.list_uploads(cid, u["username"], limit=500)}
        if any(uid not in owned for uid in upload_ids):
            raise HTTPException(400, "有文件不存在或不属于当前会话")

    existing = runs.MANAGER.get(cid)
    if (existing and not existing.done) or agent_engine.is_active(cid):
        return JSONResponse(status_code=409, content={
            "error": "当前任务仍在执行中", "active": True, "conversation_id": cid})

    if work_mode == "work" and (message or upload_ids):
        snap = await machine_manager.checked_snapshot(cid)
        if snap.get("state") != "ready":
            return JSONResponse(status_code=409, content={
                "error": "云电脑尚未就绪", "conversation_id": cid, "machine": snap})
        machine_manager.touch(cid)

    async def runner(emit):
        try:
            await agent_engine.run_chat(cid, u, message, emit,
                                        model=(model or None),
                                        work_mode=work_mode, skills=skills,
                                        upload_ids=upload_ids,
                                        thinking_level=thinking_level,
                                        chat_thinking=chat_thinking,
                                        chat_tools=chat_tools)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            agent_engine.mark_failure(cid, e)
            raise

    run = runs.MANAGER.start(cid, u["username"], runner,
                             on_event_factory=lambda r: live_recorder.LiveRecorder(
                                 cid, u["username"], r))
    if run is None:
        return JSONResponse(status_code=409, content={
            "error": "当前任务仍在执行中", "active": True, "conversation_id": cid})
    return _run_stream(run, request)


@app.get("/api/chat/active")
async def api_chat_active(request: Request):
    u = await require_user(request)
    cid = (request.query_params.get("conversation_id") or "").strip()
    run = _get_run(request, u, cid)
    if not run or run.done:
        return {"active": False}
    return {"active": True, "run_id": run.id, "started_at": run.started_at,
            "conversation_id": cid}


@app.get("/api/chat/stream")
async def api_chat_stream(request: Request):
    u = await require_user(request)
    cid = (request.query_params.get("conversation_id") or "").strip()
    run = _get_run(request, u, cid)
    if not run:
        raise HTTPException(404, "没有正在执行的任务")
    return _run_stream(run, request)


@app.post("/api/chat/stop")
async def api_chat_stop(request: Request):
    u = await require_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    cid = (body.get("conversation_id") or "").strip()
    run = _get_run(request, u, cid)
    if not run:
        return {"ok": False}
    ok = await runs.MANAGER.stop(cid)
    # 只中断本轮输出，不清理 /root/neswork，也不释放云电脑：
    # 机器和文件仍然保留，用户可以继续在这个对话里发消息；真正回收走“暂停会话”/超时回收。
    return {"ok": ok}



# ------------------------------------------------------------------ tasks / machine
@app.post("/api/tasks")
async def api_new_task(request: Request):
    u = await require_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    env = str(body.get("env") or "linux").strip().lower()
    device_id = str(body.get("device_id") or body.get("device") or "").strip()
    if local_devices.is_local(device_id) or env in ("client", "local"):
        env = "client"
    elif env not in ("linux", "cloud_pc"):
        env = "linux"
    task_system = str(body.get("system") or "linux").strip().lower() or "linux"
    if task_system not in ("linux", "windows"):
        task_system = "linux"
    if env == "client":
        task_system = "windows"
    title = (body.get("title") or "新任务").strip()[:40] or "新任务"
    is_admin = bool(u.get("is_admin"))
    if env == "client":
        row = local_devices.get_user_device(u["username"], device_id) if device_id else local_devices.get_user_device(u["username"])
        if not row:
            raise HTTPException(409, "还没有绑定本地电脑，请先在客户端登录并绑定")
        if not local_devices.is_online(row["id"]):
            raise HTTPException(409, "本地电脑未连接，请先打开客户端并保持在线")
        device_id = row["id"]
    else:
        cap = machine_manager.capacity()
        if not is_admin and int(cap.get("free") or 0) <= 0:
            raise HTTPException(409, "云电脑繁忙，请稍后再试（%d/%d）" % (cap.get("used", 0), cap.get("total", 0)))
    if not is_admin and machine_manager.user_busy(u["username"]):
        raise HTTPException(409, "你有一个正在运行的任务，请先结束后再试")
    conv = store.create_conversation(u["username"], title, kind="work")
    cid = conv["id"]
    agent_store.ensure_conversation(cid, u["username"], title, "", kind="work")
    agent_store.update_conversation(cid, env=env, exec_mode="single", system=task_system,
                                    device=device_id if env == "client" else "")
    ok, err = await machine_manager.start(cid, u["username"], env, is_admin=is_admin, system=task_system,
                                          device_id=device_id if env == "client" else "")
    if not ok:
        if ("繁忙" in err) or ("已满" in err) or ("正在运行" in err) or ("已经在启动" in err) or ("本地电脑" in err):
            try:
                store.delete_conversation(cid, u["username"])
            except Exception:
                pass
            raise HTTPException(409, err)
        return {"conversation": _decorate_conversations([store.get_conversation(cid, u["username"])])[0],
                "machine": machine_manager.snapshot(cid), "error": err}
    return {"conversation": _decorate_conversations([store.get_conversation(cid, u["username"])])[0],
            "machine": machine_manager.snapshot(cid)}


# ---------------- 工作台：工作机文件 / 预览链接 / 香港直传下载 ----------------
def _wb_clean_rel(path, allow_empty=False):
    raw = str(path or '').replace('\\', '/').strip().lstrip('/')
    parts = []
    for seg in raw.split('/'):
        seg = seg.strip()
        if not seg or seg == '.':
            continue
        if seg == '..' or any(ord(ch) < 32 for ch in seg):
            return '' if allow_empty else None
        parts.append(seg)
    if not parts:
        return '' if allow_empty else None
    return '/'.join(parts)


def _wb_paths_for(cid, conv):
    import workspace_orchestrator as _wso
    snap = machine_manager.snapshot(cid) or {}
    dev = str(conv.get('device') or '')
    if not dev and snap.get('slot'):
        dev = machine_manager.device_of(snap.get('slot'), snap.get('system') or conv.get('system') or 'linux')
    st = str(snap.get('state') or conv.get('machine_state') or '')
    if not dev or (st and st != 'ready'):
        raise HTTPException(409, '工具机未在线')
    # 工作台文件查看 / 终端操作都算工具机活跃，空闲 1 小时计时会往后顺延
    try:
        machine_manager.touch(cid)
    except Exception:
        pass
    return dev, snap, _wso._paths(dev)


def _wb_slot_port(cid, conv, snap):
    slot = snap.get('slot') or conv.get('slot')
    sys_name = snap.get('system') or conv.get('system') or machine_manager.system_of_row(conv)
    port = machine_manager.slot_port(slot, sys_name)
    if not port:
        raise HTTPException(409, '云电脑端口未就绪')
    return port


_WB_LIST_SCRIPT = r"""
import os, json, sys
base, rel = sys.argv[1], sys.argv[2]
if rel == "-":
    rel = ""
root = os.path.realpath(base)
parts = [x for x in rel.split("/") if x]
cur = os.path.realpath(os.path.join(root, *parts)) if parts else root
if not (cur == root or cur.startswith(root + os.sep)):
    print(json.dumps({"ok": False, "error": "路径超出工作目录"}))
    sys.exit(0)
if not os.path.isdir(cur):
    print(json.dumps({"ok": False, "error": "目录不存在"}))
    sys.exit(0)
items = []
for name in os.listdir(cur):
    if name in (".git", "node_modules", "__pycache__", ".venv", "venv"):
        continue
    full = os.path.join(cur, name)
    try:
        isdir = os.path.isdir(full)
        size = 0 if isdir else os.path.getsize(full)
    except Exception:
        continue
    items.append({"name": name, "type": "dir" if isdir else "file", "size": size})
items.sort(key=lambda x: (0 if x["type"] == "dir" else 1, x["name"].lower()))
print(json.dumps({"ok": True, "dir": rel, "entries": items[:1000]}, ensure_ascii=True))
"""


@app.get("/api/tasks/{cid}/files")
async def api_task_files(cid: str, request: Request, dir: str = ""):
    u = await require_user(request)
    conv = store.get_conversation(cid, u["username"])
    if not conv:
        raise HTTPException(404, "任务不存在")
    rel = _wb_clean_rel(dir, allow_empty=True)
    if rel is None:
        raise HTTPException(400, "目录路径不合法")
    dev, snap, paths = _wb_paths_for(cid, conv)
    py = "python" if paths.get("win") else "python3"
    b64 = base64.b64encode(_WB_LIST_SCRIPT.encode("utf-8")).decode("ascii")
    cmd = '%s -c "import base64;exec(base64.b64decode(\'%s\'))" %s %s' % (
        py, b64, shlex.quote(paths["work"]), shlex.quote(rel or "-"))
    import workspace_orchestrator as _wso
    res = await _wso._sh(dev, cid, cmd, timeout=45)
    if not res.get("ok"):
        raise HTTPException(502, "读取目录失败：%s" % str(res.get("error") or "工具机未响应")[:160])
    out = str(res.get("output") or res.get("stdout") or "").strip()
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if not lines:
        raise HTTPException(502, "工具机没有返回目录内容")
    try:
        payload = json.loads(lines[-1])
    except Exception:
        raise HTTPException(502, "目录列表解析失败")
    if not payload.get("ok"):
        msg = str(payload.get("error") or "读取目录失败")
        raise HTTPException(404 if "不存在" in msg else 400, msg[:160])
    return {"ok": True, "dir": rel, "entries": payload.get("entries") or []}


@app.get("/api/tasks/{cid}/file")
async def api_task_file(cid: str, request: Request, path: str = ""):
    u = await require_user(request)
    conv = store.get_conversation(cid, u["username"])
    if not conv:
        raise HTTPException(404, "任务不存在")
    rel = _wb_clean_rel(path)
    if not rel:
        raise HTTPException(400, "文件路径不合法")
    dev, snap, paths = _wb_paths_for(cid, conv)
    try:
        r = await tools.WORKERS.dispatch("project_read_b64", {"cid": cid, "path": rel},
                                         worker_id=dev, timeout=90)
    except Exception as e:
        raise HTTPException(502, "读取文件失败：%s" % str(e)[:140])
    if not (r or {}).get("ok"):
        err = str((r or {}).get("error") or "读取文件失败")
        if "过大" in err:
            return {"path": rel, "binary": True, "size": int((r or {}).get("size") or 0),
                    "content": "", "truncated": False, "lines": 0,
                    "message": "文件较大，请使用下载按钮查看"}
        raise HTTPException(404 if "不存在" in err else 400, err[:160])
    try:
        data = base64.b64decode(str(r.get("base64") or ""))
    except Exception:
        raise HTTPException(502, "工具机返回的文件数据异常")
    binary = b"\x00" in data[:8192]
    text = ""
    if not binary:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            binary = True
    if binary:
        return {"path": rel, "binary": True, "size": len(data), "content": "",
                "truncated": False, "lines": 0,
                "message": "该文件为二进制文件，请使用下载按钮查看"}
    truncated = len(text) > 400000
    if truncated:
        text = text[:400000]
    return {"path": rel, "binary": False, "size": len(data), "content": text,
            "truncated": truncated, "lines": text.count("\n") + (1 if text else 0)}


@app.get("/api/tasks/{cid}/office-preview")
async def api_task_office_preview(cid: str, request: Request, path: str = "", name: str = ""):
    """工作机工作目录中的 Office 文件在线预览，供工作台标签页内嵌显示。"""
    u = await require_user(request)
    conv = store.get_conversation(cid, u["username"])
    if not conv:
        raise HTTPException(404, "任务不存在")
    rel = _wb_clean_rel(path)
    if not rel:
        raise HTTPException(400, "文件路径不合法")
    ext = rel.rsplit(".", 1)[-1].lower() if "." in rel else ""
    if ext not in ("docx", "pptx", "xlsx"):
        raise HTTPException(400, "仅支持预览 .docx / .pptx / .xlsx 文件")
    try:
        import office_preview
    except Exception as e:
        return HTMLResponse("<html><body><p>预览模块不可用：%s</p></body></html>" % str(e), status_code=500)
    dev, snap, paths = _wb_paths_for(cid, conv)
    try:
        r = await tools.WORKERS.dispatch("project_read_b64", {"cid": cid, "path": rel},
                                         worker_id=dev, timeout=90)
    except Exception as e:
        raise HTTPException(502, "读取文件失败：%s" % str(e)[:140])
    if not (r or {}).get("ok"):
        err = str((r or {}).get("error") or "读取文件失败")
        raise HTTPException(404 if "不存在" in err else 400, err[:160])
    try:
        data = base64.b64decode(str(r.get("base64") or ""))
    except Exception:
        raise HTTPException(502, "工具机返回的文件数据异常")
    filename = (name or rel.rsplit("/", 1)[-1] or "文件").strip()
    encoded = "/".join(urllib.parse.quote(seg) for seg in rel.split("/"))
    dl = "/api/tasks/%s/raw/%s?download=1" % (urllib.parse.quote(cid), encoded)
    try:
        html = office_preview.render_bytes(data, filename, ext, dl)
    except ValueError as e:
        return HTMLResponse(office_preview.error_html(str(e), name=filename, url=dl), status_code=400)
    except Exception as e:
        return HTMLResponse(office_preview.error_html("预览生成失败：%s" % str(e)[:160], name=filename, url=dl),
                            status_code=500)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.get("/api/tasks/{cid}/raw/{path:path}")
async def api_task_raw(cid: str, path: str, request: Request, download: int = 0):
    """工作机工作目录原始文件，用于 HTML 预览加载相对 CSS/JS/图片。"""
    u = await require_user(request)
    conv = store.get_conversation(cid, u["username"])
    if not conv:
        raise HTTPException(404, "任务不存在")
    rel = _wb_clean_rel(path)
    if not rel:
        raise HTTPException(404, "文件不存在")
    dev, snap, paths = _wb_paths_for(cid, conv)
    try:
        r = await tools.WORKERS.dispatch("project_read_b64", {"cid": cid, "path": rel},
                                         worker_id=dev, timeout=90)
    except Exception as e:
        raise HTTPException(502, "读取文件失败：%s" % str(e)[:140])
    if not (r or {}).get("ok"):
        raise HTTPException(404, "文件不存在")
    try:
        data = base64.b64decode(str(r.get("base64") or ""))
    except Exception:
        raise HTTPException(502, "文件数据异常")
    ctype = mimetypes.guess_type(rel)[0] or (r.get("mime") if r.get("mime") != "application/octet-stream" else "") or "application/octet-stream"
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    if ctype.startswith("text/") or "html" in ctype or "javascript" in ctype or "json" in ctype or "svg" in ctype:
        headers["Content-Security-Policy"] = "sandbox allow-scripts allow-forms allow-modals allow-popups allow-downloads"
    if download:
        fn = rel.rsplit("/", 1)[-1] or "download"
        headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + urllib.parse.quote(fn)
    return Response(content=data, media_type=ctype, headers=headers)


@app.post("/api/tasks/{cid}/download/ticket")
async def api_task_download_ticket(cid: str, request: Request):
    """签发香港直传下载票据：浏览器直连香港中转，文件字节不经过主站。"""
    u = await require_user(request)
    conv = store.get_conversation(cid, u["username"])
    if not conv:
        raise HTTPException(404, "任务不存在")
    try:
        body = await request.json()
    except Exception:
        body = {}
    rel = _wb_clean_rel(body.get("path"))
    if not rel:
        raise HTTPException(400, "文件路径不合法")
    dev, snap, paths = _wb_paths_for(cid, conv)
    port = _wb_slot_port(cid, conv, snap)
    secret = os.environ.get("AI_UPLOAD_SECRET", "")
    if not secret:
        raise HTTPException(500, "下载密钥未配置")
    name = rel.rsplit("/", 1)[-1] or "download"
    exp = int(time.time()) + 600
    payload = base64.urlsafe_b64encode(json.dumps({
        "cid": cid, "user": u["username"], "path": rel, "name": name,
        "dl": True, "exp": exp}, ensure_ascii=False).encode("utf-8")).decode("ascii").rstrip("=")
    token = payload + "." + hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return {"url": "https://up.newera2625.top/%d/download?token=%s" % (port, urllib.parse.quote(token)),
            "name": name, "expires_at": exp}


@app.get("/api/tasks/{cid}/previews")
async def api_task_previews(cid: str, request: Request):
    """当前对话所有域名预览链接（含已过期，标注状态）。"""
    u = await require_user(request)
    if not store.get_conversation(cid, u["username"]):
        raise HTTPException(404, "任务不存在")
    now = time.time()
    rows = []
    try:
        rows = port_maps.list_maps(cid, include_all=True)
    except Exception:
        rows = []
    items = []
    for rec in rows:
        if str(rec.get("status") or "") == "deleted":
            continue
        pv = port_maps._preview_from_row(rec, now)
        url = pv.get("url") or rec.get("url") or ""
        if not url:
            continue
        if not re.match(r"^https?://", url, re.I):
            url = ("https://" + url) if ":" in url else url
        items.append({
            "id": pv.get("id") or rec.get("id") or "",
            "url": url,
            "active": bool(pv.get("active")),
            "status": pv.get("status") or "",
            "mode": pv.get("mode") or rec.get("mode") or "",
            "expires_at": pv.get("expires_at") or 0,
            "remaining_seconds": pv.get("remaining_seconds") or 0,
            "created_at": rec.get("created_at") or 0,
        })
    items.sort(key=lambda x: (0 if x.get("active") else 1, -float(x.get("created_at") or 0)))
    seen = set()
    uniq = []
    for it in items:
        if it["url"] in seen:
            continue
        seen.add(it["url"])
        uniq.append(it)
    return {"items": uniq, "count": len(uniq)}


# ---------------- 工作台：终端会话（工具机执行） ----------------
def _wb_term_db():
    conn = sqlite3.connect(store.DB_PATH, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS wb_terminals(
        id TEXT PRIMARY KEY, cid TEXT NOT NULL, username TEXT NOT NULL,
        title TEXT NOT NULL, cwd TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL, updated_at REAL NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_wb_term_cid ON wb_terminals(cid, created_at)")
    return conn


def _wb_term_init():
    try:
        conn = _wb_term_db()
        conn.commit()
        conn.close()
    except Exception as e:
        print("[wb_term] init failed: %s" % str(e)[:160], flush=True)


def _wb_term_dict(row):
    return {
        "id": row["id"],
        "title": row["title"],
        "cwd": row["cwd"] or "",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


@app.get("/api/tasks/{cid}/terminals")
async def api_task_terminals(cid: str, request: Request):
    u = await require_user(request)
    if not store.get_conversation(cid, u["username"]):
        raise HTTPException(404, "任务不存在")
    conn = _wb_term_db()
    try:
        rows = conn.execute(
            "SELECT id,title,cwd,created_at,updated_at FROM wb_terminals WHERE cid=? AND username=? ORDER BY created_at ASC",
            (cid, u["username"])).fetchall()
    finally:
        conn.close()
    return {"items": [_wb_term_dict(r) for r in rows], "count": len(rows)}


@app.post("/api/tasks/{cid}/terminals")
async def api_task_terminal_create(cid: str, request: Request):
    u = await require_user(request)
    conv = store.get_conversation(cid, u["username"])
    if not conv:
        raise HTTPException(404, "任务不存在")
    dev, snap, paths = _wb_paths_for(cid, conv)
    conn = _wb_term_db()
    try:
        rows = conn.execute(
            "SELECT title FROM wb_terminals WHERE cid=? AND username=? ORDER BY created_at ASC",
            (cid, u["username"])).fetchall()
        title = "终端 %d" % (len(rows) + 1)
        tid = "term_" + uuid.uuid4().hex[:14]
        now = time.time()
        cwd = paths.get("work") or ""
        conn.execute(
            "INSERT INTO wb_terminals(id,cid,username,title,cwd,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (tid, cid, u["username"], title, cwd, now, now))
        conn.commit()
        item = {"id": tid, "title": title, "cwd": cwd, "created_at": now, "updated_at": now}
    finally:
        conn.close()
    return {"ok": True, "terminal": item}


@app.post("/api/tasks/{cid}/terminals/{tid}/relay-ticket")
async def api_task_terminal_relay_ticket(cid: str, tid: str, request: Request):
    """签发香港 WSS 终端中转短时票据，浏览器终端流量走香港直连工具机。"""
    u = await require_user(request)
    conv = store.get_conversation(cid, u["username"])
    if not conv:
        raise HTTPException(404, "任务不存在")
    row = _wb_term_row(cid, u["username"], tid)
    if not row:
        raise HTTPException(404, "终端不存在，请返回首页重新打开")
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        cols = max(20, min(400, int((body or {}).get("cols") or 100)))
        rows = max(5, min(200, int((body or {}).get("rows") or 30)))
    except Exception:
        cols, rows = 100, 30
    try:
        dev, snap, paths = _wb_paths_for(cid, conv)
    except HTTPException as e:
        raise HTTPException(e.status_code, str(e.detail or "工具机未在线"))
    w = tools.WORKERS.workers.get(dev)
    if not w:
        raise HTTPException(409, "工具机未注册，请重新分配机器")
    if not w.get("online"):
        try:
            await tools.WORKERS.probe_one(w)
        except Exception:
            pass
    if not w.get("online"):
        raise HTTPException(409, "工具机不在线，请稍后重试或重新分配机器")
    if w.get("local") or local_devices.is_local(dev):
        proto = "wss" if (request.headers.get("x-forwarded-proto") == "https" or request.url.scheme == "https"
                          or (request.headers.get("host") or "").startswith("ai.newera2625.top")) else "ws"
        host = request.headers.get("host") or request.url.netloc or "ai.newera2625.top"
        exp = int(time.time()) + 180
        return {"url": "%s://%s/api/tasks/%s/terminals/%s/ws" % (
                    proto, host, urllib.parse.quote(cid, safe=""), urllib.parse.quote(tid, safe="")),
                "expires_at": exp, "port": 0, "direct": True}
    port = int(w.get("port") or tools.worker_port(dev) or 0)
    if not port:
        raise HTTPException(409, "工具机端口未就绪")
    cwd = (row["cwd"] or paths.get("work") or "").strip() or (paths.get("work") or "")
    if paths.get("win"):
        cwd = cwd.replace("\\", "/")
    secret = os.environ.get("AI_TERM_RELAY_SECRET", "").strip()
    if not secret:
        raise HTTPException(500, "终端中转密钥未配置")
    exp = int(time.time()) + 180
    raw_payload = base64.urlsafe_b64encode(json.dumps({
        "cid": cid, "tid": tid, "user": u["username"], "port": port,
        "cwd": cwd, "cols": cols, "rows": rows, "exp": exp,
    }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")
    sig = base64.urlsafe_b64encode(
        hmac.new(secret.encode("utf-8"), raw_payload.encode("ascii"), hashlib.sha256).digest()
    ).decode("ascii").rstrip("=")
    token = raw_payload + "." + sig
    base_url = (os.environ.get("AI_TERM_RELAY_BASE", "") or "wss://wss.newera2625.top/relay/ai-term").strip()
    return {"url": base_url + "?token=" + urllib.parse.quote(token), "expires_at": exp, "port": port}


@app.post("/api/tasks/{cid}/terminals/{tid}/exec")
async def api_task_terminal_exec(cid: str, tid: str, request: Request):
    u = await require_user(request)
    conv = store.get_conversation(cid, u["username"])
    if not conv:
        raise HTTPException(404, "任务不存在")
    try:
        body = await request.json()
    except Exception:
        body = {}
    command = str((body or {}).get("command") or "").rstrip()
    if not command.strip():
        raise HTTPException(400, "命令不能为空")
    if len(command) > 50000:
        raise HTTPException(400, "命令过长")
    try:
        timeout_i = int(float((body or {}).get("timeout") or 60))
    except Exception:
        timeout_i = 60
    timeout_i = max(10, min(300, timeout_i))
    conn = _wb_term_db()
    try:
        row = conn.execute(
            "SELECT id,title,cwd,created_at,updated_at FROM wb_terminals WHERE id=? AND cid=? AND username=?",
            (tid, cid, u["username"])).fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(404, "终端不存在")
    dev, snap, paths = _wb_paths_for(cid, conv)
    cwd = (row["cwd"] or paths.get("work") or "").strip()
    if not cwd:
        cwd = paths.get("work") or ""
    is_win = bool(paths.get("win"))
    if is_win:
        cwd = cwd.replace("\\", "/")
    marker = "__WBV_CWD__"
    wrapped = "cd %s\n%s\n__wbv_ec=$?\nprintf '\\n%s%%s\\n' \"$PWD\"\nexit $__wbv_ec" % (
        shlex.quote(cwd), command, marker)
    started = time.time()
    try:
        res = await tools.WORKERS.dispatch(
            "terminal_exec", {"command": wrapped, "timeout": timeout_i},
            worker_id=dev, timeout=max(45.0, float(timeout_i) + 35.0))
    except Exception as e:
        raise HTTPException(502, "终端执行失败：%s" % str(e)[:160])
    if not isinstance(res, dict):
        raise HTTPException(502, "工具机没有返回执行结果")
    raw = str(res.get("stdout") or res.get("output") or res.get("text") or "")
    err = str(res.get("stderr") or "")
    if err and err not in raw:
        raw = raw + ("\n[stderr]\n" + err if raw else err)
    new_cwd = cwd
    m = re.search(r"(?:\r?\n)?" + re.escape(marker) + r"(.+)$", raw)
    if m:
        cand = m.group(1).strip().splitlines()[0].strip() if m.group(1).strip() else ""
        if cand:
            new_cwd = cand
        raw = raw[:m.start()].rstrip("\n")
    out = raw.rstrip("\n")
    if len(out) > 120000:
        out = out[:120000] + "\n...[输出过长，已截断]"
    ec = res.get("exit_code")
    if ec is None:
        ec = 0 if res.get("ok") is not False else 1
    try:
        ec = int(ec)
    except Exception:
        ec = 1
    err_msg = str(res.get("error") or "").strip()
    if not out and err_msg:
        out = err_msg
    if not out and ec == 0:
        out = ""
    now = time.time()
    conn = _wb_term_db()
    try:
        conn.execute("UPDATE wb_terminals SET cwd=?, updated_at=? WHERE id=?",
                     (new_cwd, now, tid))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "exit_code": ec, "output": out, "cwd": new_cwd,
            "elapsed": round(now - started, 2), "worker": res.get("worker_id") or dev}



# ---------------- 工具机 HTTP 适配（云电脑直连 127.0.0.1:port，本地电脑走反向隧道） ----------------
class _WorkerClient:
    """统一访问工具机：云电脑用本机 HTTP 客户端；本地电脑把请求经 WebSocket 反隧道发到客户端。"""

    def __init__(self, w):
        self.w = w or {}
        self.local = bool(self.w.get("local")) or local_devices.is_local(self.w.get("id"))
        self._hc = None

    async def __aenter__(self):
        if not self.local:
            timeout = httpx.Timeout(connect=5.0, read=35.0, write=15.0, pool=10.0)
            limits = httpx.Limits(max_connections=12, max_keepalive_connections=4)
            self._hc = httpx.AsyncClient(timeout=timeout, limits=limits, trust_env=False)
        return self

    async def __aexit__(self, *exc):
        if self._hc is not None:
            try:
                await self._hc.aclose()
            except Exception:
                pass
            self._hc = None

    @staticmethod
    def _with_qs(path, params):
        if not params:
            return path
        return path + ("&" if "?" in path else "?") + urllib.parse.urlencode(params)

    async def post(self, path, headers=None, json=None, timeout=35):
        if self.local:
            return await local_devices.http_request(self.w.get("id"), "POST", path, json=json,
                                                    headers=headers or {}, timeout=timeout or 35)
        return await self._hc.post("http://127.0.0.1:%d%s" % (int(self.w["port"]), path),
                                   headers=headers, json=json)

    async def get(self, path, headers=None, params=None, timeout=35):
        path = self._with_qs(path, params)
        if self.local:
            return await local_devices.http_request(self.w.get("id"), "GET", path, headers=headers or {},
                                                    timeout=timeout or 35)
        return await self._hc.get("http://127.0.0.1:%d%s" % (int(self.w["port"]), path), headers=headers)


# ---------------- 工作台：真实交互式终端（WebSocket -> 工具机 PTY） ----------------
async def _ws_sso_user(ws):
    cookie = ws.headers.get("cookie", "") or ""
    if "auth_token" not in cookie:
        return None
    try:
        async with httpx.AsyncClient(timeout=5.0) as c:
            r = await c.get(SSO_BASE + "/api/status", headers={"Cookie": cookie})
        d = r.json()
        if d.get("code") == 200:
            u = (d.get("data") or {}).get("user") or {}
            if u.get("username"):
                return {
                    "id": u.get("id"),
                    "username": u.get("username"),
                    "nickname": u.get("nickname") or u.get("username"),
                    "is_admin": bool(u.get("is_admin", 0)),
                }
    except Exception:
        pass
    return None


async def _ws_send(ws, obj):
    try:
        await ws.send_json(obj)
        return True
    except Exception:
        return False


async def _ws_fatal(ws, message, code=4400):
    await _ws_send(ws, {"type": "fatal", "message": message})
    try:
        await ws.close(code=code)
    except Exception:
        pass


def _wb_term_row(cid, username, tid):
    conn = _wb_term_db()
    try:
        return conn.execute(
            "SELECT id,title,cwd,created_at,updated_at FROM wb_terminals WHERE id=? AND cid=? AND username=?",
            (tid, cid, username)).fetchone()
    finally:
        conn.close()


@app.websocket("/api/tasks/{cid}/terminals/{tid}/ws")
async def api_task_terminal_ws(websocket: WebSocket, cid: str, tid: str):
    await websocket.accept()
    user = await _ws_sso_user(websocket)
    if not user:
        await _ws_fatal(websocket, "登录已过期，请刷新页面重新登录", 4401)
        return
    conv = store.get_conversation(cid, user["username"])
    if not conv:
        await _ws_fatal(websocket, "任务不存在或无权访问", 4404)
        return
    row = _wb_term_row(cid, user["username"], tid)
    if not row:
        await _ws_fatal(websocket, "终端不存在，请返回首页重新打开", 4404)
        return
    try:
        dev, snap, paths = _wb_paths_for(cid, conv)
    except HTTPException as e:
        await _ws_fatal(websocket, str(e.detail or "工具机未在线"), 4409)
        return
    w = tools.WORKERS.workers.get(dev)
    if not w:
        await _ws_fatal(websocket, "工具机未注册，请重新分配机器", 4409)
        return
    if not w.get("online"):
        try:
            await tools.WORKERS.probe_one(w)
        except Exception:
            pass
    if not w.get("online"):
        await _ws_fatal(websocket, "工具机不在线，请稍后重试或重新分配机器", 4409)
        return
    try:
        cols = max(20, min(400, int(websocket.query_params.get("cols") or 100)))
        rows = max(5, min(200, int(websocket.query_params.get("rows") or 30)))
        since = max(0, int(websocket.query_params.get("since") or 0))
    except Exception:
        cols, rows, since = 100, 30, 0
    cwd = (row["cwd"] or paths.get("work") or "").strip() or (paths.get("work") or "")
    if paths.get("win"):
        cwd = cwd.replace("\\", "/")
    headers = {"X-Worker-Token": tools.WORKER_TOKEN}
    async with _WorkerClient(w) as client:
        # 1. 在工具机启动/附着真实 PTY
        try:
            r = await client.post("/pty/open", headers=headers,
                                  json={"id": tid, "cols": cols, "rows": rows, "cwd": cwd})
        except Exception as e:
            await _ws_fatal(websocket, "连接工具机失败：%s" % str(e)[:100], 4502)
            return
        if r.status_code == 404:
            await _ws_fatal(websocket, "当前工具机还是旧版终端组件，请重新分配机器后再打开终端", 4503)
            return
        if r.status_code in (401, 403):
            await _ws_fatal(websocket, "工具机认证失败，请稍后重试", 4503)
            return
        try:
            op = r.json()
        except Exception:
            op = {}
        if not isinstance(op, dict) or not op.get("ok"):
            msg = (op or {}).get("error") or ("工具机返回 HTTP %d" % r.status_code)
            await _ws_fatal(websocket, "终端启动失败：%s" % str(msg)[:160], 4502)
            return
        cwd_actual = str(op.get("cwd") or cwd)
        if not await _ws_send(websocket, {"type": "ready", "cols": op.get("cols") or cols,
                                          "rows": op.get("rows") or rows, "cwd": cwd_actual}):
            return

        state = {"seq": since}
        write_lock = asyncio.Lock()

        async def _reader():
            while True:
                try:
                    rr = await client.get("/pty/read", headers=headers,
                                          params={"id": tid, "since": state["seq"], "timeout": 12})
                except asyncio.CancelledError:
                    raise
                except Exception:
                    await _ws_send(websocket, {"type": "error", "retryable": True, "message": "终端连接中断，正在重连…"})
                    return "retry"
                if rr.status_code == 404:
                    await _ws_send(websocket, {"type": "fatal", "message": "当前工具机终端组件不可用，请重新分配机器"})
                    return "fatal"
                try:
                    d = rr.json()
                except Exception:
                    await _ws_send(websocket, {"type": "error", "retryable": True, "message": "终端返回数据异常"})
                    return "retry"
                if not isinstance(d, dict) or not d.get("ok"):
                    msg = str((d or {}).get("error") or "终端读取失败")
                    if "不存在" in msg:
                        # 工具机重启/PTY 丢失：重新启动 shell，清屏回放新会话
                        try:
                            async with write_lock:
                                r2 = await client.post("/pty/open", headers=headers,
                                                       json={"id": tid, "cols": cols, "rows": rows, "cwd": cwd_actual})
                            op2 = r2.json() if r2.status_code == 200 else {}
                        except Exception:
                            op2 = {}
                        if isinstance(op2, dict) and op2.get("ok"):
                            state["seq"] = 0
                            await _ws_send(websocket, {"type": "output", "data": "", "seq": 0, "reset": True, "alive": True})
                            continue
                    await _ws_send(websocket, {"type": "fatal", "message": "终端会话异常：%s" % msg[:120]})
                    return "fatal"
                seq = int(d.get("seq") if d.get("seq") is not None else state["seq"])
                alive = bool(d.get("alive"))
                ok = await _ws_send(websocket, {
                    "type": "output",
                    "data": d.get("data_b64") or "",
                    "seq": seq,
                    "reset": bool(d.get("reset")),
                    "alive": alive,
                })
                if not ok:
                    return "closed"
                state["seq"] = seq
                if not alive:
                    await _ws_send(websocket, {"type": "exit", "code": d.get("exit_code")})
                    return "exit"

        async def _writer():
            while True:
                try:
                    raw = await websocket.receive_text()
                except WebSocketDisconnect:
                    return "closed"
                except Exception:
                    return "closed"
                try:
                    m = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(m, dict):
                    continue
                typ = m.get("type")
                if typ == "input":
                    data = str(m.get("data") or "")
                    if not data:
                        continue
                    if len(data) > 200000:
                        data = data[:200000]
                    payload = {"id": tid, "data_b64": base64.b64encode(data.encode("utf-8")).decode("ascii")}
                    try:
                        async with write_lock:
                            rw = await client.post("/pty/write", headers=headers, json=payload)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        await _ws_send(websocket, {"type": "error", "retryable": True, "message": "终端连接中断，正在重连…"})
                        return "retry"
                    if rw.status_code == 404:
                        await _ws_send(websocket, {"type": "fatal", "message": "当前工具机终端组件不可用，请重新分配机器"})
                        return "fatal"
                elif typ == "resize":
                    try:
                        cols_i = max(20, min(400, int(m.get("cols") or cols)))
                        rows_i = max(5, min(200, int(m.get("rows") or rows)))
                    except Exception:
                        continue
                    try:
                        async with write_lock:
                            await client.post("/pty/resize", headers=headers,
                                              json={"id": tid, "cols": cols_i, "rows": rows_i})
                    except Exception:
                        pass
                elif typ == "close":
                    return "closed"

        tr = asyncio.create_task(_reader())
        tw = asyncio.create_task(_writer())
        try:
            done, pending = await asyncio.wait({tr, tw}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in pending:
                try:
                    await task
                except BaseException:
                    pass
            for task in done:
                try:
                    task.result()
                except BaseException:
                    pass
        finally:
            for task in (tr, tw):
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except BaseException:
                        pass
    try:
        await websocket.close()
    except Exception:
        pass


@app.get("/api/tasks/capacity")
async def api_task_capacity(request: Request):
    await require_user(request)
    return machine_manager.capacity()


@app.post("/api/tasks/{cid}/touch")
async def api_task_touch(cid: str, request: Request):
    """工作台/终端活跃心跳：只刷新空闲回收计时，不触发探测。"""
    u = await require_user(request)
    if not store.get_conversation(cid, u["username"]):
        raise HTTPException(404, "任务不存在")
    snap = machine_manager.snapshot(cid)
    if snap.get("state") == "ready":
        machine_manager.touch(cid, force=True)
    return {"ok": True}


@app.get("/api/tasks/{cid}/machine")
async def api_task_machine(cid: str, request: Request, probe: int = 0):
    """默认只读快照（不阻塞做健康探测）；需要真实探测时传 ?probe=1。"""
    u = await require_user(request)
    if not store.get_conversation(cid, u["username"]):
        raise HTTPException(404, "任务不存在")
    if probe:
        return {"machine": await machine_manager.checked_snapshot(cid)}
    return {"machine": machine_manager.snapshot(cid)}


@app.get("/api/preview/verify")
async def api_preview_verify(token: str = ""):
    """香港 nginx auth_request 回调：校验预览 token，并通过响应头给出上游端口。"""
    info = preview_links.resolve(token)
    if not info:
        # 403：nginx auth_request 只接受 2xx/401/403，404 会被当成异常返回 500
        raise HTTPException(403, "预览不存在或已失效")
    return JSONResponse({"ok": True}, headers={
        "X-Preview-Port": str(info["port"]),
        "X-Preview-Cid": str(info["cid"]),
    })


@app.get("/api/tasks/{cid}/preview")
async def api_task_preview(cid: str, request: Request):
    """只返回 AI 已通过 port_map 创建的域名映射，不再自动生成预览 token。"""
    u = await require_user(request)
    if not store.get_conversation(cid, u["username"]):
        raise HTTPException(404, "任务不存在")
    pv = port_maps.latest_preview(cid)
    return {"url": pv.get("url") or "", "active": bool(pv.get("active")),
            "expires_at": pv.get("expires_at") or 0,
            "remaining_seconds": pv.get("remaining_seconds") or 0,
            "status": pv.get("status") or "none",
            "map_id": pv.get("id") or ""}


@app.post("/api/tasks/{cid}/retry")
async def api_task_retry(cid: str, request: Request):
    u = await require_user(request)
    if not store.get_conversation(cid, u["username"]):
        raise HTTPException(404, "任务不存在")
    ok, err = await machine_manager.retry(cid, u["username"], is_admin=bool(u.get("is_admin")))
    if not ok:
        raise HTTPException(409, err)
    return {"ok": True, "machine": machine_manager.snapshot(cid)}


@app.post("/api/tasks/{cid}/reallocate")
async def api_task_reallocate(cid: str, request: Request):
    u = await require_user(request)
    if not store.get_conversation(cid, u["username"]):
        raise HTTPException(404, "任务不存在")
    ok, err = await machine_manager.reallocate(cid, u["username"], is_admin=bool(u.get("is_admin")))
    if not ok:
        raise HTTPException(409, err)
    return {"ok": True, "machine": machine_manager.snapshot(cid)}


@app.post("/api/tasks/{cid}/stop")
async def api_task_stop(cid: str, request: Request):
    u = await require_user(request)
    if not store.get_conversation(cid, u["username"]):
        raise HTTPException(404, "任务不存在")
    ok, err = await machine_manager.stop(cid, u["username"], "manual")
    if not ok:
        raise HTTPException(409, err)
    return {"ok": True, "machine": await machine_manager.checked_snapshot(cid)}


@app.post("/api/tasks/{cid}/pause")
async def api_task_pause(cid: str, request: Request):
    u = await require_user(request)
    if not store.get_conversation(cid, u["username"]):
        raise HTTPException(404, "任务不存在")
    ok, err = await machine_manager.pause(cid, u["username"])
    if not ok:
        raise HTTPException(409, err)
    return {"ok": True, "machine": await machine_manager.checked_snapshot(cid)}


@app.post("/api/upload/ticket")
async def api_upload_ticket(request: Request):
    """任务附件直传：主站只签一个短时效令牌，字节走香港到工具机。"""
    u = await require_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    cid = str(body.get("conversation_id") or "").strip()
    name = str(body.get("name") or "file").strip()
    try:
        size = int(body.get("size") or 0)
    except Exception:
        size = 0
    if not cid or not store.get_conversation(cid, u["username"]):
        raise HTTPException(404, "任务不存在")
    snap = await machine_manager.checked_snapshot(cid)
    if snap.get("state") != "ready":
        raise HTTPException(409, "云电脑尚未就绪")
    try:
        machine_manager.touch(cid)
    except Exception:
        pass
    # 每次上传出票前先自愈工具机工作区和 /root/nesattach，避免目录被清理后 worker 建目录无权限
    try:
        import workspace_orchestrator as _wso
        _snap_sys = snap.get("system") or "linux"
        _dev = (agent_store.get_conversation(cid) or {}).get("device") or \
               machine_manager.device_of(snap.get("slot"), _snap_sys)
        if _dev:
            _ens = await _wso.ensure_workspace(_dev, cid, u["username"])
            if not (_ens or {}).get("ok"):
                raise HTTPException(409, "云电脑附件目录初始化失败：%s" % str((_ens or {}).get("error") or "未知错误")[:120])
    except HTTPException:
        raise
    except Exception as _e:
        raise HTTPException(409, "云电脑附件目录初始化异常：%s" % str(_e)[:120])
    if size <= 0 or size > 100 * 1024 * 1024:
        raise HTTPException(400, "单个文件不能超过 100MB")
    secret = os.environ.get("AI_UPLOAD_SECRET", "")
    if not secret:
        raise HTTPException(500, "上传密钥未配置")
    import base64 as _b64
    import hashlib as _hl
    import hmac as _hmac
    exp = int(time.time()) + 900
    payload = _b64.urlsafe_b64encode(json.dumps({
        "cid": cid, "user": u["username"], "name": name, "size": size, "exp": exp},
        ensure_ascii=False).encode()).decode().rstrip("=")
    token = payload + "." + _hmac.new(secret.encode(), payload.encode(), _hl.sha256).hexdigest()
    port = machine_manager.slot_port(snap.get("slot"), snap.get("system") or "linux")
    if not port:
        raise HTTPException(409, "云电脑端口未就绪")
    return {"url": "https://up.newera2625.top/%d/upload?token=%s" % (port, urllib.parse.quote(token)),
            "expires_at": exp, "name": name}


@app.post("/api/uploads/direct")
async def api_upload_direct(request: Request):
    """登记已经直传到工具机的附件（只存元数据，不存字节）。"""
    u = await require_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    cid = str(body.get("conversation_id") or "").strip()
    if not cid or not store.get_conversation(cid, u["username"]):
        raise HTTPException(404, "任务不存在")
    name = str(body.get("name") or "file")[:120]
    try:
        size = int(body.get("size") or 0)
    except Exception:
        size = 0
    sha = str(body.get("sha256") or "")[:64]
    store.add_direct_upload(cid, u["username"], name, size, sha)
    return {"ok": True}


def _decorate_conversations(convs):
    try:
        conn = sqlite3.connect(store.DB_PATH, timeout=5)
        rows = conn.execute("SELECT id,env,machine_state,machine_reason,machine_error,slot,"
                            "machine_expire_at,last_active_at,stage,status,exec_mode,model,system"
                            " FROM ma_conversations").fetchall()
        conn.close()
        m = {r[0]: r for r in rows}
    except Exception:
        m = {}
    for c in convs or []:
        r = m.get(c.get("id"))
        if not r:
            continue
        c.update({"env": r[1] or "linux", "machine_state": r[2] or "",
                  "machine_reason": r[3] or "", "machine_error": r[4] or "",
                  "slot": r[5] or 0, "machine_expire_at": r[6] or 0,
                  "last_active_at": r[7] or 0,
                  "stage": r[8] or "", "status": r[9] or "",
                  "exec_mode": r[10] or "single", "model": r[11] or "", "system": r[12] or "linux"})
    return convs

# ------------------------------------------------------------------ workers / fleet
@app.get("/api/workers")
async def api_workers(request: Request):
    await require_admin(request)
    await tools.WORKERS.probe_all()
    return {"online": tools.WORKERS.online_count(), "workers": tools.WORKERS.status(),
            "local_browser": tools.LOCAL_BROWSER}


@app.get("/api/admin/fleet")
async def api_admin_fleet(request: Request):
    await require_admin(request)
    await tools.WORKERS.probe_all()
    runs = []
    run_error = ""
    try:
        runs = await fleet.list_runs()
    except fleet.FleetError as e:
        run_error = str(e)
    return {
        "online": tools.WORKERS.online_count(),
        "workers": tools.WORKERS.status(),
        "runs": runs,
        "run_error": run_error,
        "repo": fleet.GITHUB_REPO,
        "workflow": fleet.GITHUB_WORKFLOW,
        "local_browser": tools.LOCAL_BROWSER,
        "model": llm.MODEL,
        "provider": llm.PROVIDER,
        "fleet": fleet_state.SCHEDULER.snapshot(),
    }


@app.post("/api/admin/fleet/start")
async def api_admin_fleet_start(request: Request):
    await require_admin(request)
    raise HTTPException(409, "已切换为任务模式：请从侧栏“启动新任务”按需分配云电脑")
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        duration = int(body.get("duration") or 330)
        auto = body.get("auto", True)
        res = await fleet_state.SCHEDULER.start_fleet(duration, auto=auto)
    except fleet.FleetError as e:
        raise HTTPException(500, str(e))
    asyncio.create_task(tools.WORKERS.probe_all())
    return res


@app.post("/api/admin/fleet/stop")
async def api_admin_fleet_stop(request: Request):
    await require_admin(request)
    try:
        res = await fleet_state.SCHEDULER.stop_fleet()
    except fleet.FleetError as e:
        raise HTTPException(500, str(e))
    asyncio.create_task(tools.WORKERS.probe_all())
    return res


@app.post("/api/admin/fleet/auto")
async def api_admin_fleet_auto(request: Request):
    await require_admin(request)
    raise HTTPException(409, "已切换为任务模式：不再开启机群自动续期")
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        res = await fleet_state.SCHEDULER.set_auto(bool(body.get("enabled")))
    except fleet.FleetError as e:
        raise HTTPException(500, str(e))
    asyncio.create_task(tools.WORKERS.probe_all())
    return res


@app.post("/api/admin/selftest")
async def api_admin_selftest(request: Request):
    """管理员工具自检：在 Linux / Windows 工具机上各跑一次浏览器和终端。"""
    await require_admin(request)
    await tools.WORKERS.probe_all()
    results = []
    all_ok = True
    for os_name in ("linux", "windows"):
        online = [w for w in tools.WORKERS.status() if w["os"] == os_name and w["online"]]
        if not online:
            results.append({"os": os_name, "kind": "machine", "ok": False,
                            "message": "没有在线的 %s 工具机" % os_name})
            all_ok = False
            continue
        try:
            r = await tools.WORKERS.dispatch("navigate", {"url": "https://example.com"}, os_pref=os_name)
            ok = bool(r.get("ok"))
            results.append({"os": os_name, "kind": "browser", "ok": ok,
                            "worker": r.get("worker_id"),
                            "detail": (r.get("page") or {}).get("title", ""),
                            "error": "" if ok else str(r.get("error"))[:200]})
            all_ok = all_ok and ok
        except Exception as e:
            results.append({"os": os_name, "kind": "browser", "ok": False, "error": str(e)[:200]})
            all_ok = False
        try:
            r = await tools.WORKERS.dispatch("terminal_exec",
                                             {"command": "echo selftest-ok"}, os_pref=os_name)
            ok = bool(r.get("ok")) and str(r.get("exit_code")) == "0" and "selftest-ok" in (r.get("output") or "")
            results.append({"os": os_name, "kind": "terminal", "ok": ok,
                            "worker": r.get("worker_id"),
                            "output": (r.get("output") or "").strip()[:160],
                            "error": "" if ok else str(r.get("error"))[:200]})
            all_ok = all_ok and ok
        except Exception as e:
            results.append({"os": os_name, "kind": "terminal", "ok": False, "error": str(e)[:200]})
            all_ok = False
    return {"ok": all_ok, "results": results}


# ------------------------------------------------------------------ shots
@app.get("/shots/{name}")
async def get_shot(name: str, request: Request):
    u = await require_user(request)
    if not SHOT_NAME_RE.match(name):
        raise HTTPException(404, "图片不存在")
    conn = sqlite3.connect(tools.DB_PATH, timeout=5)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT username FROM shots WHERE name=?", (name,)).fetchone()
    conn.close()
    if not row or row["username"] != u["username"]:
        raise HTTPException(404, "图片不存在")
    path = os.path.join(tools.SHOT_DIR, name)
    if not os.path.isfile(path):
        raise HTTPException(404, "图片不存在")
    return FileResponse(path, headers={"Cache-Control": "private, max-age=3600"})


# ------------------------------------------------------------------ uploads
@app.post("/api/upload")
async def api_upload(request: Request,
                     u: dict = Depends(require_user),
                     files: list[UploadFile] = File(...),
                     conversation_id: str = Form(""),
                     mode: str = Form("")):
    cid = (conversation_id or "").strip()
    if cid:
        conv = store.get_conversation(cid, u["username"])
        if not conv:
            raise HTTPException(404, "会话不存在")
        kind = conv["kind"]
    else:
        kind = "chat" if (mode or "").strip().lower() == "chat" else "work"
        conv = store.create_conversation(u["username"], kind=kind)
        cid = conv["id"]
    if not files:
        raise HTTPException(400, "没有选择文件")
    if len(files) > store.MAX_UPLOAD_FILES:
        raise HTTPException(400, "一次最多上传 %d 个文件" % store.MAX_UPLOAD_FILES)
    saved = []
    raw_rows = []
    total = 0
    try:
        for item in files:
            name = os.path.basename(item.filename or "file")
            mime = (item.content_type or "").split(";", 1)[0].strip()
            if kind == "chat" and not store.chat_upload_allowed(name, mime):
                raise HTTPException(400, "对话模式不支持该文件类型：%s（仅支持图片、文本、代码）" % name)
            chunks = []
            size = 0
            while True:
                chunk = await item.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > store.MAX_UPLOAD_BYTES:
                    raise HTTPException(413, "单个文件不能超过 10MB：%s" % name)
                chunks.append(chunk)
            total += size
            if total > store.MAX_UPLOAD_TOTAL:
                raise HTTPException(413, "单次上传总量不能超过 10MB")
            row = store.save_upload(u["username"], cid, name, b"".join(chunks), mime, kind)
            raw_rows.append(dict(row))
            saved.append(store.upload_meta(row))
    except HTTPException:
        for meta in saved:
            store.delete_upload(meta["id"], u["username"])
        raise
    except Exception as e:
        for meta in saved:
            store.delete_upload(meta["id"], u["username"])
        raise HTTPException(500, "上传失败：%s" % str(e)[:200])
    # 本地电脑任务：附件已存到主站，立刻在后台经隧道送到本地电脑，发任务时就不用再等传输。
    try:
        if kind == "work" and raw_rows:
            _conv = agent_store.get_conversation(cid, u["username"]) or {}
            _dev = str(_conv.get("device") or "")
            if _dev and local_devices.is_local(_dev) and local_devices.is_online(_dev):
                import workspace_orchestrator as _wso
                asyncio.create_task(_wso.predeliver_local(_dev, cid, u["username"], raw_rows))
    except Exception as _e:
        print("[upload-local-pre] schedule failed: %s" % str(_e)[:140], flush=True)
    return {"ok": True, "conversation": store.get_conversation(cid, u["username"]),
            "uploads": saved, "mode": kind}


@app.post("/api/local/upload")
async def api_local_upload(request: Request):
    """本地电脑大文件直传：浏览器只上传一次，主站边收边经隧道分片写到本地电脑附件目录（最高 100MB）。"""
    u = await require_user(request)
    q = request.query_params
    cid = str(q.get("conversation_id") or "").strip()
    conv = store.get_conversation(cid, u["username"]) if cid else None
    if not conv:
        raise HTTPException(404, "任务不存在")
    _conv = agent_store.get_conversation(cid, u["username"]) or {}
    dev = str(_conv.get("device") or "")
    if not dev or not local_devices.is_local(dev):
        raise HTTPException(409, "当前任务不是本地电脑任务")
    if not local_devices.is_online(dev):
        raise HTTPException(409, "本地电脑未连接，请打开客户端后再试")
    raw_name = os.path.basename(str(q.get("name") or "file").replace("\\", "/"))
    name = "".join(ch for ch in raw_name if ch.isalnum() or ch in "._-")[:80] or "file"
    try:
        total = int(request.headers.get("content-length") or 0)
    except Exception:
        total = 0
    if total <= 0 or total > 100 * 1024 * 1024:
        raise HTTPException(400, "单个文件大小需在 100MB 以内")
    chunk_size = 8 * 1024 * 1024

    async def _push(part: bytes, off: int):
        r = await local_devices.http_request(
            dev, "POST", "/upload?name=%s&offset=%d" % (urllib.parse.quote(name), off),
            body=part,
            headers={"X-Worker-Token": tools.WORKER_TOKEN,
                     "Content-Type": "application/octet-stream",
                     "X-Upload-Offset": str(off),
                     "X-Upload-Total": str(total)},
            timeout=300)
        try:
            rj = r.json()
        except Exception:
            rj = {}
        if r.status_code != 200 or not (rj or {}).get("ok"):
            raise RuntimeError((rj or {}).get("error") or ("HTTP %d" % r.status_code))

    buf = bytearray()
    sent = 0
    try:
        async for piece in request.stream():
            if not piece:
                continue
            buf.extend(piece)
            while len(buf) >= chunk_size or (sent + len(buf) >= total):
                n = len(buf) if len(buf) < chunk_size else chunk_size
                part = bytes(buf[:n])
                del buf[:n]
                await _push(part, sent)
                sent += n
                if sent >= total:
                    break
        if buf:
            await _push(bytes(buf), sent)
            sent += len(buf)
        if sent != total:
            raise HTTPException(400, "上传未完成，请重试")
    except HTTPException:
        raise
    except Exception as e:
        print("[local-upload] %s: %s" % (name, str(e)[:160]), flush=True)
        raise HTTPException(502, "传到本地电脑失败：%s" % str(e)[:140])
    try:
        store.add_direct_upload(cid, u["username"], name, total, "")
    except Exception:
        pass
    return {"ok": True, "name": name, "size": total, "direct": True}


@app.get("/api/uploads/{uid}")
async def api_upload_meta(uid: str, request: Request):
    u = await require_user(request)
    row = store.get_upload(uid, u["username"])
    if not row:
        raise HTTPException(404, "文件不存在")
    meta = store.upload_meta(row)
    meta["text_previewable"] = store.is_text_upload(row)
    return meta


# ------------------------------------------------------------------ 图片文字识别
def _ocr_image_text(path: str) -> str:
    """用 tesseract 识别图片文字（中英混排）；识别不出就返回空串。"""
    import subprocess
    import tempfile
    if not path or not os.path.isfile(path):
        return ""
    work = path
    tmp = None
    try:
        from PIL import Image
        img = Image.open(path)
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        w, h = img.size
        # 截图/小图放大后识别率明显更好，最长边不足 1600 时放大
        if max(w, h) < 1600:
            scale = 1600.0 / max(w, h, 1)
            img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
        tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        img.save(tmp.name, format="PNG")
        tmp.close()
        work = tmp.name
    except Exception:
        work = path
    try:
        out = subprocess.run(
            ["tesseract", work, "stdout", "-l", "chi_sim+eng", "--psm", "3"],
            capture_output=True, timeout=45)
        text = (out.stdout or b"").decode("utf-8", "ignore")
    except Exception as e:
        print("[ocr] failed: %s" % str(e)[:160], flush=True)
        return ""
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp.name)
            except Exception:
                pass
    lines = [ln.strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    text = "\n".join(lines)
    # 只有标点/符号的识别结果视为没提取到文本
    if not any(ch.isalnum() or "\u4e00" <= ch <= "\u9fff" for ch in text):
        return ""
    return text[:6000]


@app.post("/api/ocr")
async def api_ocr(request: Request, u: dict = Depends(require_user)):
    """把用户上传的图片转成文字（给不支持视觉的模型用）。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    uid = str(body.get("uid") or "").strip()
    if not uid:
        raise HTTPException(400, "缺少 uid")
    row = store.get_upload(uid, u["username"])
    if not row:
        raise HTTPException(404, "文件不存在")
    if row["kind"] != "image":
        raise HTTPException(400, "只有图片需要识别文字")
    path = store.upload_file_path(row)
    text = await asyncio.get_event_loop().run_in_executor(None, _ocr_image_text, path)
    return {"ok": True, "uid": uid, "text": text, "chars": len(text),
            "empty": not bool(text.strip())}


@app.get("/api/uploads/{uid}/content")
async def api_upload_content(uid: str, request: Request):
    u = await require_user(request)
    row = store.get_upload(uid, u["username"])
    if not row:
        raise HTTPException(404, "文件不存在")
    path = store.upload_file_path(row)
    if not path:
        raise HTTPException(404, "文件不存在")
    media = row["mime"] or mimetypes.guess_type(row["name"])[0] or "application/octet-stream"
    headers = {"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"}
    if media == "image/svg+xml":
        headers["Content-Security-Policy"] = "sandbox"
    inline = row["kind"] == "image"
    filename = urllib.parse.quote(row["name"] or "file")
    headers["Content-Disposition"] = "%s; filename*=UTF-8''%s" % (
        "inline" if inline else "attachment", filename)
    return FileResponse(path, media_type=media, headers=headers)


@app.delete("/api/uploads/{uid}")
async def api_delete_upload(uid: str, request: Request):
    u = await require_user(request)
    if not store.delete_upload(uid, u["username"]):
        raise HTTPException(404, "文件不存在")
    return {"ok": True}


# ------------------------------------------------------------------ misc
@app.get("/api/health")
async def health():
    return {"ok": True, "service": "newera-ai", "ts": time.time()}


def _tts_voice(value):
    """朗读只保留中文音色；旧缓存或旧记录里的外语音色回退到默认中文声音。"""
    voice = str(value or store.TTS_DEFAULT_VOICE).strip()
    if not TTS_VOICE_RE.match(voice) or not voice.lower().startswith("zh-"):
        return store.TTS_DEFAULT_VOICE
    return voice


def _tts_pitch(value):
    try:
        pitch = float(value)
    except Exception:
        pitch = store.TTS_DEFAULT_PITCH
    return max(-50.0, min(50.0, round(pitch)))


@app.get("/api/config")
async def api_config():
    return {"title": APP_TITLE, "site": SITE_URL, "sso": SSO_PUBLIC,
            "tts": {"default_voice": store.TTS_DEFAULT_VOICE, "default_speed": store.TTS_DEFAULT_SPEED,
                    "default_pitch": store.TTS_DEFAULT_PITCH}}


# ------------------------------------------------------------------ 朗读（TTS）
@app.get("/api/tts/settings")
async def api_tts_settings_get(request: Request, conversation_id: str = ""):
    u = await require_user(request)
    cid = (conversation_id or "").strip()
    if not cid or not store.get_conversation(cid, u["username"]):
        return {"settings": {"enabled": True, "voice": store.TTS_DEFAULT_VOICE,
                             "speed": store.TTS_DEFAULT_SPEED, "pitch": store.TTS_DEFAULT_PITCH}, "saved": False}
    cfg = store.get_tts_settings(u["username"], cid)
    saved = bool(cfg.get("saved"))
    settings = {"enabled": cfg["enabled"], "voice": cfg["voice"], "speed": cfg["speed"], "pitch": cfg.get("pitch", store.TTS_DEFAULT_PITCH)}
    return {"settings": settings, "saved": saved}


@app.put("/api/tts/settings")
async def api_tts_settings_put(request: Request):
    u = await require_user(request)
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, "请求格式错误")
    cid = str(data.get("conversation_id") or "").strip()
    if not cid or not store.get_conversation(cid, u["username"]):
        raise HTTPException(404, "对话不存在")
    voice = _tts_voice(data.get("voice"))
    try:
        speed = float(data.get("speed", store.TTS_DEFAULT_SPEED))
    except Exception:
        speed = store.TTS_DEFAULT_SPEED
    speed = max(0.5, min(2.0, round(speed, 2)))
    pitch = _tts_pitch(data.get("pitch", store.TTS_DEFAULT_PITCH))
    cfg = store.set_tts_settings(u["username"], cid, bool(data.get("enabled", True)), voice, speed, pitch)
    return {"settings": {"enabled": cfg["enabled"], "voice": cfg["voice"], "speed": cfg["speed"],
                         "pitch": cfg.get("pitch", 0.0)}, "saved": True}


async def _tts_upstream_request(payload, use_proxy):
    headers = {
        "Content-Type": "application/json",
        "Accept": "audio/mpeg",
        "Origin": TTS_ORIGIN,
        "User-Agent": "Mozilla/5.0 (compatible; NewEraCopilot/1.0)",
    }
    timeout = httpx.Timeout(30.0, connect=6.0)
    kwargs = {"timeout": timeout, "trust_env": False}
    if use_proxy and TTS_PROXY_URL:
        kwargs["proxy"] = TTS_PROXY_URL
    async with httpx.AsyncClient(**kwargs) as c:
        return await c.post(TTS_UPSTREAM, json=payload, headers=headers)


@app.post("/api/tts/speech")
async def api_tts_speech(request: Request):
    await require_user(request)
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, "请求格式错误")
    text = str(data.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "朗读文本为空")
    if len(text) > 3000:
        text = text[:3000]
    voice = _tts_voice(data.get("voice"))
    try:
        speed = float(data.get("speed", store.TTS_DEFAULT_SPEED))
    except Exception:
        speed = store.TTS_DEFAULT_SPEED
    speed = max(0.5, min(2.0, round(speed, 2)))
    pitch = _tts_pitch(data.get("pitch", store.TTS_DEFAULT_PITCH))
    payload = {"input": text, "voice": voice, "speed": speed, "pitch": str(int(pitch)), "style": "general"}
    r = None
    try:
        r = await _tts_upstream_request(payload, True)
    except Exception:
        r = None
    if r is None or r.status_code != 200:
        try:
            r = await _tts_upstream_request(payload, False)
        except Exception:
            raise HTTPException(502, "朗读服务暂时不可用")
    if r.status_code != 200 or not r.content:
        raise HTTPException(502, "朗读服务暂时不可用")
    return Response(content=r.content, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/model/status")
async def api_model_status(request: Request):
    await require_admin(request)
    return await llm.key_status()


# ------------------------------------------------------------------ profile
@app.get("/api/profile")
async def api_profile(request: Request):
    u = await require_user(request)
    email = ""
    mailbox = ""
    sso_created = ""
    try:
        cookie = request.headers.get("cookie", "") or ""
        async with httpx.AsyncClient(timeout=5.0) as c:
            r = await c.get(SSO_BASE + "/api/profile", headers={"Cookie": cookie})
        d = r.json()
        pd = d.get("data") or {}
        usr = pd.get("user") if isinstance(pd.get("user"), dict) else pd
        email = usr.get("email") or ""
        mailbox = usr.get("mailbox") or ""
        sso_created = usr.get("created_at") or ""
    except Exception:
        pass
    prof = store.get_profile(u["username"])
    stats = store.profile_stats(u["username"])
    recent = store.list_conversations(u["username"], 8)
    return {"user": {**u, "email": email, "mailbox": mailbox, "sso_created_at": sso_created},
            "profile": prof, "stats": stats, "recent": recent}


@app.put("/api/profile")
async def api_profile_update(request: Request):
    u = await require_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    display = (body.get("display_name") or "").strip()[:30]
    bio = (body.get("bio") or "").strip()[:200]
    prof = store.upsert_profile(u["username"], display, bio)
    return {"ok": True, "profile": prof}


@app.get("/api/profile/export")
async def api_profile_export(request: Request):
    u = await require_user(request)
    data = store.export_user_data(u["username"])
    return Response(json.dumps(data, ensure_ascii=False), media_type="application/json",
                    headers={"Content-Disposition": 'attachment; filename="newera-ai-export.json"'})


@app.post("/api/profile/clear")
async def api_profile_clear(request: Request):
    u = await require_user(request)
    tools.delete_user_shots(u["username"])
    store.clear_user_conversations(u["username"])
    return {"ok": True}


@app.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)
async def favicon():
    return FileResponse(str(BASE / "static" / "favicon.ico"), media_type="image/x-icon",
                        headers={"Cache-Control": "public, max-age=604800"})


@app.get("/")
async def landing():
    # 首页为站点介绍页（与 CDN / DNS / 邮箱一致的落地页结构）
    return FileResponse(str(BASE / "static" / "landing.html"),
                        headers={"Cache-Control": "no-cache"})


@app.get("/chat")
async def chat_page():
    # 聊天界面（原 index.html）
    return FileResponse(str(BASE / "static" / "index.html"),
                        headers={"Cache-Control": "no-cache", "X-Robots-Tag": "noindex, nofollow"})


@app.get("/docs.html")
async def docs_page():
    return FileResponse(str(BASE / "static" / "docs.html"),
                        headers={"Cache-Control": "public, max-age=600"})


@app.get("/BingSiteAuth.xml")
async def bing_auth():
    # Bing XML 站点验证文件
    return FileResponse(str(BASE / "static" / "BingSiteAuth.xml"),
                        media_type="application/xml")


@app.get("/5823092450dc4499a9e98080076fdf53.txt")
async def indexnow_key_file():
    # IndexNow 密钥文件
    return FileResponse(str(BASE / "static" / "5823092450dc4499a9e98080076fdf53.txt"),
                        media_type="text/plain")


@app.get("/sitemap.xml")
async def sitemap_page():
    return FileResponse(str(BASE / "static" / "sitemap.xml"),
                        media_type="application/xml")


@app.get("/robots.txt")
async def robots_page():
    return FileResponse(str(BASE / "static" / "robots.txt"),
                        media_type="text/plain")


@app.exception_handler(HTTPException)
async def http_exc(request: Request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={"ok": False, "error": exc.detail})


# ==== HEAD 兼容（避免 bingbot HEAD 得到 405）====
@app.head("/")
async def _head_root():
    return Response(status_code=200, media_type="text/html")

@app.head("/docs.html")
async def _head_docs():
    return Response(status_code=200, media_type="text/html")

@app.head("/robots.txt")
async def _head_robots():
    return Response(status_code=200, media_type="text/plain")

@app.head("/sitemap.xml")
async def _head_sitemap():
    return Response(status_code=200, media_type="application/xml")




# ---------------- 本地电脑（Windows 客户端） ----------------
@app.post("/api/local/code")
async def api_local_code(request: Request):
    """客户端申请一次性设备码（无需登录；登录发生在浏览器 SSO）。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body if isinstance(body, dict) else {}
    try:
        port = int(body.get("port") or 0)
    except Exception:
        port = 0
    info = local_devices.new_code(name=str(body.get("name") or "")[:64], port=port,
                                  state=str(body.get("state") or "")[:64], os_name="windows")
    url = SITE_URL + "/device?code=" + urllib.parse.quote(info["code"], safe="")
    return {"ok": True, "code": info["code"], "device_code": info["device_code"],
            "expires_in": info["expires_in"], "url": url}


@app.get("/device")
async def page_device(request: Request, code: str = ""):
    """浏览器绑定页：未登录先跳 SSO，登录后回到本页自动完成绑定。"""
    u = await sso_user(request)
    if not u:
        back = SITE_URL + "/device" + (("?code=" + urllib.parse.quote(code, safe="")) if code else "")
        return RedirectResponse(SSO_PUBLIC + "/login?redirect=" + urllib.parse.quote(back, safe=""),
                                status_code=302)
    return FileResponse(str(BASE / "static" / "device.html"),
                        headers={"Cache-Control": "no-store"},
                        media_type="text/html; charset=utf-8")


@app.get("/api/local/approve")
async def api_local_approve_info(request: Request, code: str = ""):
    u = await require_user(request)
    rec = local_devices.peek_code(code)
    if not rec:
        return {"ok": False, "error": "设备码不存在或已过期"}
    if rec.get("username") and rec.get("username") != u["username"]:
        return {"ok": False, "error": "该设备码已被其他账号使用"}
    return {"ok": True, "name": rec.get("name") or "我的电脑", "expires_in": max(0, int(local_devices.CODE_TTL - (time.time() - rec["created"])))}


@app.post("/api/local/approve")
async def api_local_approve(request: Request):
    u = await require_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    code = str((body or {}).get("code") or "").strip()
    rec = local_devices.peek_code(code)
    if not rec:
        raise HTTPException(404, "设备码不存在或已过期，请回到客户端重新点击登录")
    if rec.get("username") and rec.get("username") != u["username"]:
        raise HTTPException(403, "该设备码已被其他账号使用，请回到客户端重新登录")
    rec = local_devices.approve_code(code, u["username"])
    if not rec:
        raise HTTPException(404, "设备码不存在或已过期，请回到客户端重新点击登录")
    redirect = ""
    ticket = _new_login_ticket(u["username"], _cookie_auth_token(request))
    if ticket:
        rec["ticket"] = ticket
    port = int(rec.get("port") or 0)
    if 1024 <= port <= 65535:
        qs = {"device_id": rec["device_id"], "token": rec["token"], "name": rec["name"]}
        if ticket:
            qs["ticket"] = ticket
        redirect = "http://127.0.0.1:%d/cb?%s" % (port, urllib.parse.urlencode(qs))
    return {"ok": True, "device_id": rec["device_id"], "name": rec["name"],
            "redirect": redirect, "ticket": ticket, "username": u["username"]}


@app.get("/api/local/code/{device_code}")
async def api_local_code_status(device_code: str):
    """客户端轮询兜底（浏览器未回调时也能拿到长期令牌）。"""
    r = local_devices.code_token(device_code)
    if not r:
        return {"ok": True, "approved": False}
    rec = local_devices.peek_code_by_device_code(device_code) or {}
    return {"ok": True, "approved": True, "device_id": r["device_id"], "token": r["token"],
            "name": r["name"], "ticket": rec.get("ticket") or ""}


@app.get("/api/local/devices")
async def api_local_devices(request: Request):
    u = await require_user(request)
    return {"ok": True, "devices": local_devices.list_user_devices(u["username"])}


@app.delete("/api/local/devices/{device_id}")
async def api_local_device_delete(device_id: str, request: Request):
    u = await require_user(request)
    if not local_devices.is_local(device_id):
        raise HTTPException(400, "设备不存在")
    ok = local_devices.revoke_device(u["username"], device_id)
    if not ok:
        raise HTTPException(404, "设备不存在")
    return {"ok": True}


# ---------------- 本地电脑登录交接：浏览器登录后把登录态交给客户端 ----------------
_LOCAL_LOGIN_TICKETS = {}
LOCAL_TICKET_TTL = 180


def _cookie_auth_token(request):
    raw = request.headers.get("cookie", "") or ""
    for item in raw.split(";"):
        item = item.strip()
        if item.startswith("auth_token="):
            return item[len("auth_token="):]
    return ""


def _new_login_ticket(username, auth_token):
    if not username or not auth_token:
        return ""
    now = time.time()
    for k in [k for k, v in list(_LOCAL_LOGIN_TICKETS.items()) if now - v.get("created", 0) > LOCAL_TICKET_TTL]:
        _LOCAL_LOGIN_TICKETS.pop(k, None)
    tk = secrets.token_urlsafe(32)
    _LOCAL_LOGIN_TICKETS[tk] = {"username": str(username), "token": auth_token, "created": now}
    return tk


# ---------------- 本地电脑运行引擎：模型代理 / 事件回传 / 文件交付 ----------------
def _local_device_from_request(request: Request):
    token = (request.headers.get("x-local-token") or "").strip()
    if not token:
        token = (request.headers.get("authorization") or "").replace("Bearer ", "").strip()
    try:
        row = local_devices.auth_token(token)
    except Exception:
        row = None
    if not row:
        raise HTTPException(401, "本地设备令牌无效")
    return row


@app.post("/api/local/runtime/llm")
async def api_local_runtime_llm(request: Request):
    row = _local_device_from_request(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "请求格式错误")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise HTTPException(400, "缺少 messages")
    tools_list = body.get("tools") if isinstance(body.get("tools"), list) else []
    model = llm.normalize_model(body.get("model") or "") or agent_engine.ORCH_MODEL
    thinking = str(body.get("thinking") or "adaptive")
    if thinking not in ("adaptive", "disabled", "enabled"):
        thinking = "adaptive"
    effort = body.get("effort") or None
    try:
        max_tokens = int(body.get("max_tokens") or agent_engine.SINGLE_MAX_TOKENS)
    except Exception:
        max_tokens = agent_engine.SINGLE_MAX_TOKENS
    max_tokens = max(512, min(max_tokens, 32768))

    async def _discard(ev):
        return None

    try:
        res = await agent_engine._stream_llm(
            messages, tools_list, _discard, model=model, max_tokens=max_tokens,
            thinking=thinking, reasoning_effort=effort, tool_choice="auto",
            show_reasoning=(thinking != "disabled"))
        _fr = str(res.get("finish_reason") or "")
        if _fr == "length" or (not (res.get("content") or "") and not (res.get("tool_calls") or [])):
            # 记录异常结束（只出了思考/被长度截断），方便排查“明明没做完”的对话
            print("[local-llm] cid=%s model=%s finish=%s content=%d reasoning=%d tools=%d" % (
                str(body.get("cid") or "")[:12], model, _fr or "-",
                len(res.get("content") or ""), len(res.get("reasoning") or ""),
                len(res.get("tool_calls") or [])), flush=True)
        return {"ok": True, "content": res.get("content") or "",
                "reasoning": res.get("reasoning") or "",
                "tool_calls": res.get("tool_calls") or [],
                "finish_reason": _fr,
                "model": model}
    except asyncio.CancelledError:
        raise
    except Exception as e:
        return {"ok": False, "error": (str(e) or e.__class__.__name__)[:400], "model": model}


@app.post("/api/local/runtime/event")
async def api_local_runtime_event(request: Request):
    row = _local_device_from_request(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "请求格式错误")
    cid = str(body.get("cid") or "")
    conv = store.get_conversation(cid, row["username"]) if cid else None
    if not conv:
        raise HTTPException(404, "会话不存在")
    ev = body.get("event")
    if not isinstance(ev, dict):
        raise HTTPException(400, "事件格式错误")
    _register_local_question(cid, ev)
    import local_runtime_server as _lrs
    ok = _lrs.push_event(cid, ev)
    return {"ok": ok}


# 本地电脑等待用户回答：客户端 emit 的 ask_user 工具调用 / question 事件在这里登记成待回答的问题，
# 前端提交的回答走现有的 /api/agents/conversations/{cid}/answer 写进同一条记录，本地客户端再轮询取走。
def _register_local_question(cid, ev):
    if not cid or not isinstance(ev, dict):
        return
    et = str(ev.get("type") or "")
    question, options, kind, tool, allow_all = "", [], "", "", False
    if et == "tool_call" and str(ev.get("name") or "") == "ask_user":
        a = ev.get("args") if isinstance(ev.get("args"), dict) else {}
        question = str(a.get("question") or "").strip()
        options = [str(o) for o in (a.get("options") or [])][:5]
        tool = "ask_user"
    elif et == "question":
        question = str(ev.get("question") or "").strip()
        options = [str(o) for o in (ev.get("options") or [])][:5]
        kind = str(ev.get("kind") or "")
        tool = str(ev.get("tool") or "")
        allow_all = bool(ev.get("allow_all"))
    if not question:
        return
    if kind == "permission":
        # 本地电脑不走云端的权限门，这种确认面板只给用户点选项用
        kind = ""
        allow_all = False
    try:
        agent_engine.USER_QUESTIONS[cid] = {
            "question": question, "options": options, "answered": False, "answer": "",
            "event": asyncio.Event(), "kind": kind, "tool": tool,
            "allow_all": allow_all, "local_device": True,
        }
    except Exception as e:
        print("[local-question] register failed: %s" % str(e)[:120], flush=True)


# ---------------- 本地电脑调用主站工具：联网搜索 / SSO 资料 / 新启年生态工具 ----------------
_LOCAL_SERVER_TOOL_PREFIXES = ("dns_", "cdn_", "mail_", "api_", "seven_", "mozhu_")
_LOCAL_SERVER_TOOL_SKIP = {"cdn_pull", "mozhu_upload_image"}


def _local_preview_tool_def():
    """本地电脑版 preview 工具定义：沿用云端定义，把“云电脑”改成“本地电脑”，并说明本地限制。"""
    for d in (getattr(tools, "TOOL_DEFS", None) or []):
        fn = d.get("function") if isinstance(d, dict) else None
        if (fn or {}).get("name") != "preview":
            continue
        try:
            dd = json.loads(json.dumps(d, ensure_ascii=False))
        except Exception:
            dd = d
        f2 = dd.get("function") or {}
        desc = str(f2.get("description") or "").replace("云电脑", "本地电脑")
        desc += ("\n【本地电脑说明】预览由主站中继临时暴露到公网：先在本机启动服务并监听 127.0.0.1:<local_port>，"
                 "再调用 action=create（mode=domain 得到 https://<随机前缀>.preview.newera2625.top/ 的 HTTPS 链接，"
                 "1 小时内有效）。本地电脑预览支持网页/HTTP 类 TCP 服务（如 python -m http.server、Flask、Vite 等），"
                 "不支持 UDP，也不保证 WebSocket 长连接；返回的链接原样告诉用户并说明 1 小时内有效。")
        f2["description"] = desc
        dd["function"] = f2
        return dd
    return None


def _local_server_tool_defs():
    out = []
    for d in (getattr(tools, "TOOL_DEFS", None) or []):
        fn = d.get("function") if isinstance(d, dict) else None
        n = str((fn or {}).get("name") or "")
        if n in ("web_search", "sso_info"):
            out.append(d)
        elif n == "preview":
            pd = _local_preview_tool_def()
            if pd:
                out.append(pd)
        elif n.startswith(_LOCAL_SERVER_TOOL_PREFIXES) and n not in _LOCAL_SERVER_TOOL_SKIP:
            out.append(d)
    return out


def _local_ui_sources(payload, limit=8):
    out = []
    if not isinstance(payload, dict):
        return out
    srcs = payload.get("sources")
    if not isinstance(srcs, list) or not srcs:
        srcs = payload.get("results") or []
    for x in srcs[:limit]:
        if not isinstance(x, dict) or not x.get("url"):
            continue
        item = {k: x.get(k) for k in ("platform", "title", "url", "name", "logo", "content", "fetched")
                if x.get(k) not in (None, "")}
        out.append(item)
    return out


@app.get("/api/local/runtime/tool_defs")
async def api_local_runtime_tool_defs(request: Request):
    _local_device_from_request(request)
    return {"ok": True, "tools": _local_server_tool_defs()}


@app.post("/api/local/runtime/tool")
async def api_local_runtime_tool(request: Request):
    """本地电脑调用主站工具：web_search / sso_info / design_guide / 新启年生态工具（DNS、CDN、邮箱、API、SevenEndpoint、墨竹）。"""
    row = _local_device_from_request(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "请求格式错误")
    body = body if isinstance(body, dict) else {}
    name = str(body.get("name") or "").strip()
    args = body.get("args") if isinstance(body.get("args"), dict) else {}
    if name == "design_guide":
        text = (str(getattr(agent_engine, "CODE_UI_RULES", "")) + "\n\n"
                + str(getattr(agent_engine, "ENGINEERING_RULES", ""))).strip()
        return {"ok": True, "summary": "已读取页面设计规范", "output": text}
    allowed = {d["function"]["name"] for d in _local_server_tool_defs()}
    if name not in allowed:
        raise HTTPException(400, "该工具不支持本地电脑调用")
    cid = str(body.get("cid") or "")
    if cid and not store.get_conversation(cid, row["username"]):
        cid = ""
    if name == "cdn_deploy":
        # 部署到用户 CDN 站点前必须拿到用户确认：客户端先弹确认面板，用户点允许后带 confirmed=true 再调用
        if not bool(body.get("confirmed")) or not cid:
            return {"ok": False, "summary": "部署到新启年 CDN 需要用户确认",
                    "output": "还没有得到用户确认，没有执行部署。", "error": "需要用户确认"}
        try:
            tools.DEPLOY_CONSENT.add(cid)
        except Exception:
            pass
    if name == "preview":
        # 本地电脑的预览：固定把 worker_id 指向当前本地设备（避免走云端分配），默认 mode=domain 给出 HTTPS 链接
        args = dict(args or {})
        args["worker_id"] = row["id"]
        if not args.get("mode"):
            args["mode"] = "domain"
        if not args.get("protocol"):
            args["protocol"] = "tcp"
    try:
        res = await tools.execute_tool(name, args, row["username"], cid)
    except Exception as e:
        return {"ok": False, "summary": "%s 调用失败" % name, "output": "",
                "error": (str(e) or e.__class__.__name__)[:300]}
    res = res if isinstance(res, dict) else {}
    out = str(res.get("output") or "")
    if len(out) > 30000:
        out = out[:30000] + "\n…（输出已截断）"
    rr = {"ok": bool(res.get("ok")), "summary": str(res.get("summary") or "")[:300], "output": out}
    if not rr["ok"]:
        rr["error"] = str(res.get("error") or rr["summary"] or "调用失败")[:400]
    if name == "web_search":
        srcs = _local_ui_sources(res.get("payload"))
        if srcs:
            rr["sources"] = srcs
    return rr


@app.get("/api/local/runtime/answer")
async def api_local_runtime_answer(request: Request):
    """本地电脑轮询：用户在网页/客户端回答完 ask_user / 确认面板的问题后，把回答取走。"""
    _local_device_from_request(request)
    cid = str(request.query_params.get("cid") or "")
    if not cid:
        raise HTTPException(400, "缺少 cid")
    q = agent_engine.USER_QUESTIONS.get(cid)
    if not q or not q.get("local_device"):
        return {"ok": True, "answered": False, "gone": True}
    if not q.get("answered"):
        return {"ok": True, "answered": False, "gone": False}
    agent_engine.USER_QUESTIONS.pop(cid, None)
    answer = str(q.get("answer") or "").strip()
    try:
        if answer and not answer.startswith("（用户未回答"):
            store.add_qa(cid, str(q.get("question") or ""), answer)
    except Exception:
        pass
    return {"ok": True, "answered": True, "answer": answer, "gone": False}


@app.post("/api/local/runtime/shot")
async def api_local_runtime_shot(request: Request):
    row = _local_device_from_request(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "请求格式错误")
    cid = str(body.get("cid") or "")
    b64 = str(body.get("data_b64") or "")
    if b64.startswith("data:"):
        b64 = b64.split(",", 1)[-1]
    url = tools.save_shot(b64, row["username"], cid)
    return {"ok": bool(url), "url": url}


@app.post("/api/local/runtime/deliver")
async def api_local_runtime_deliver(request: Request):
    row = _local_device_from_request(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "请求格式错误")
    cid = str(body.get("cid") or "")
    conv = store.get_conversation(cid, row["username"]) if cid else None
    if not conv:
        raise HTTPException(404, "会话不存在")
    name = str(body.get("name") or "file")
    b64 = str(body.get("data_b64") or "")
    try:
        raw = base64.b64decode(b64)
    except Exception:
        raise HTTPException(400, "文件内容无效")
    if not raw or len(raw) > 80 * 1024 * 1024:
        raise HTTPException(400, "文件为空或超过 80MB")
    mime = str(body.get("mime") or "")
    try:
        saved = store.save_upload(row["username"], cid, name, raw, mime=mime, mode="work")
        meta = store.upload_meta(saved)
    except Exception as e:
        raise HTTPException(400, "保存交付文件失败：%s" % str(e)[:120])
    rel = meta.get("url") or ""
    meta["url_abs"] = (SITE_URL.rstrip("/") + rel) if rel.startswith("/") else rel
    meta["url"] = meta["url_abs"]
    return {"ok": True, "upload": meta}


@app.post("/api/local/session")
async def api_local_session(request: Request):
    """浏览器登录完成后，用一次性票据把登录态交给已绑定的本地客户端。"""
    row = _local_device_from_request(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    ticket = str((body or {}).get("ticket") or "").strip()
    rec = _LOCAL_LOGIN_TICKETS.pop(ticket, None) if ticket else None
    if not rec:
        raise HTTPException(410, "登录票据无效或已过期，请重新点击登录")
    if time.time() - rec.get("created", 0) > LOCAL_TICKET_TTL:
        raise HTTPException(410, "登录票据已过期，请重新点击登录")
    if rec.get("username") != row["username"]:
        raise HTTPException(403, "登录票据与设备账号不一致，请重新登录")
    return {"ok": True, "cookie_name": "auth_token", "cookie_value": rec["token"],
            "domain": ".newera2625.top", "username": rec["username"]}


@app.websocket("/api/local/agent/ws")
async def ws_local_agent(websocket: WebSocket):
    """本地电脑反向隧道：客户端主动出站长连接，工具机全部 HTTP 请求经此转发。"""
    token = websocket.query_params.get("token") or ""
    row = local_devices.auth_token(token)
    if not row:
        await websocket.close(code=4401)
        return
    await websocket.accept()
    conn = local_devices.register_conn(row, websocket)
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            try:
                local_devices.handle_message(conn, msg)
            except Exception as e:
                print("[local-ws] handle err: %s" % str(e)[:120], flush=True)
            if isinstance(msg, dict) and msg.get("type") == "ping":
                try:
                    await websocket.send_text(json.dumps({"type": "pong", "ts": time.time()}))
                except Exception:
                    pass
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        local_devices.unregister_conn(conn)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", "12501")))
