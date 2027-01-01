# -*- coding: utf-8 -*-
"""本地电脑工作模式：主站只做调度与记录，Agent 循环在本机客户端进程内直接执行。

流程：
1. run_work_agent 发现会话固定的是本地设备（win-loc-*）→ 调本模块。
2. 本模块通过反向 WSS 隧道向客户端 worker 发 /agent/run（立即返回）。
3. 客户端在本机直跑模型循环和工具，把 reasoning/delta/tool_call/tool_result 事件
   POST 回 /api/local/runtime/event；本模块按顺序转给主站原有 emit / LiveRecorder。
4. 客户端发 __finish 后，主站保存助手消息并 emit done，网页与客户端记录保持同步。
"""
import asyncio
import time

import store

_QUEUES = {}


def register(cid):
    q = asyncio.Queue(maxsize=2000)
    _QUEUES[str(cid)] = q
    return q


def unregister(cid):
    _QUEUES.pop(str(cid), None)


def push_event(cid, ev):
    q = _QUEUES.get(str(cid))
    if q is None:
        return False
    try:
        q.put_nowait(ev)
        return True
    except Exception:
        return False


def has_listener(cid):
    return str(cid) in _QUEUES


async def run_local_work_agent(cid, username, device, title, message, message_for_ai,
                               history, skill_line, req_skills, work_thinking, work_effort,
                               selected_model, emit, all_uploads=None, raw_message=""):
    import agent_engine as ae
    import agents_sdk_engine as sdk
    import local_devices as ld

    agent_store = ae.agent_store
    ma_conv = agent_store.get_conversation(cid, username) or {}
    agent_store.update_conversation(
        cid, title=title, message=raw_message or message, kind="work", mode="single",
        stage="building", status="running", device=device)
    agents = agent_store.list_agents(cid)
    orch = next((a for a in agents if a.get("role") == "orchestrator"), None)
    if not orch:
        orch = agent_store.add_agent(cid, "orchestrator", "NewEra Copilot",
                                     "Agents SDK · 本地电脑直跑", ae.ORCH_MODEL,
                                     task="处理中", status="working")
    else:
        agent_store.update_agent(orch["id"], status="working", progress=20, task="处理中")
    agent_store.add_message(cid, orch["id"], "user", raw_message or message)

    uploads = []
    for u in (all_uploads or []):
        try:
            uploads.append({"id": str(u.get("id") or ""), "name": str(u.get("name") or ""),
                            "size": int(u.get("size") or 0)})
        except Exception:
            pass

    run_id = "lr_%d" % int(time.time() * 1000)
    payload = {
        "cid": cid,
        "run_id": run_id,
        "title": title,
        "username": username,
        "model": selected_model or "",
        "thinking": work_thinking or ae.WORK_THINKING,
        "effort": work_effort,
        "message_for_ai": message_for_ai or message,
        "raw_message": raw_message or message,
        "history": [{"role": m.get("role"), "content": m.get("content")}
                    for m in (history or []) if isinstance(m, dict)
                    and m.get("role") in ("user", "assistant") and m.get("content")][-20:],
        "uploads": uploads,
        "verify_llm": True,
    }

    q = register(cid)
    status_text = ("思考模式：本地电脑正在处理…" if (work_thinking or ae.WORK_THINKING) != "disabled"
                   else "快速模式：本地电脑正在处理…")
    await emit({"type": "status", "text": status_text})
    final_ev = None
    try:
        try:
            r = await ld.http_request(device, "POST", "/agent/run", json=payload, timeout=30)
            try:
                rj = r.json()
            except Exception:
                rj = {}
            if r.status_code != 200 or not (rj or {}).get("ok"):
                raise RuntimeError((rj or {}).get("error") or ("本地电脑返回 HTTP %d" % r.status_code))
        except Exception as e:
            content = "本地电脑未能启动任务：%s。请确认客户端在线后重试。" % (str(e)[:120] or "连接失败")
            mid = store.add_message(cid, "assistant", content)
            try:
                agent_store.update_conversation(cid, stage="failed", status="done")
                agent_store.update_agent(orch["id"], status="error", task="启动失败")
            except Exception:
                pass
            await emit({"type": "done", "message_id": mid, "content": content,
                        "reasoning": "", "tools": [], "finished_at": time.time()})
            return

        while True:
            try:
                ev = await asyncio.wait_for(q.get(), timeout=1800)
            except asyncio.TimeoutError:
                raise RuntimeError("等待本地电脑响应超时")
            if not isinstance(ev, dict):
                continue
            t = ev.get("type")
            if t == "__finish":
                final_ev = ev
                break
            # 丢弃客户端本地序号，交给 LiveRecorder 统一编号
            ev.pop("seq", None)
            await emit(ev)

        summary = str((final_ev or {}).get("content") or "").strip()
        summary = ae._strip_emojis(ae._hide_work_text(summary))
        if not summary:
            err = str((final_ev or {}).get("error") or "").strip()
            summary = ("本次回复中断了（%s）。" % err[:120]) if err else "已经处理完成。"
        reasoning = ae._hide_work_text(str((final_ev or {}).get("reasoning") or ""))
        tools_used = (final_ev or {}).get("tools")
        if not isinstance(tools_used, list):
            tools_used = []
        mid = store.add_message(cid, "assistant", summary, reasoning=reasoning, tools=tools_used)
        try:
            agent_store.add_message(cid, orch["id"], "agent", summary[:2000])
            agent_store.update_agent(orch["id"], status="done", progress=100,
                                     task="已完成", result=summary)
            agent_store.update_conversation(cid, stage="delivered", status="done")
        except Exception:
            pass
        await emit({"type": "done", "message_id": mid, "content": summary,
                    "reasoning": reasoning, "tools": tools_used, "finished_at": time.time()})
    except asyncio.CancelledError:
        try:
            await ld.http_request(device, "POST", "/agent/stop", json={"cid": cid},
                                  timeout=10)
        except Exception:
            pass
        try:
            agent_store.update_conversation(cid, stage="cancelled", status="done")
            for a in agent_store.list_agents(cid):
                if a.get("status") in ("working", "waiting"):
                    agent_store.update_agent(a["id"], status="error", task="任务已取消")
        except Exception:
            pass
        try:
            await emit({"type": "stopped", "content": ""})
        except Exception:
            pass
        raise
    except Exception as e:
        print("[local-agent] run failed: %s" % (str(e) or e.__class__.__name__)[:500], flush=True)
        try:
            ae.mark_failure(cid, e)
        except Exception:
            pass
        try:
            err_text = "本次回复中断了（%s）。" % (str(e)[:120] or "连接中断")
            mid = store.add_message(cid, "assistant", err_text)
            await emit({"type": "done", "message_id": mid, "content": err_text,
                        "reasoning": "", "tools": [], "finished_at": time.time()})
        except Exception:
            pass
    finally:
        # 本地任务结束时清掉还没回答的问题登记，避免用户之后点旧的提问面板还写到已结束的任务上
        try:
            _q_end = ae.USER_QUESTIONS.get(cid)
            if isinstance(_q_end, dict) and _q_end.get("local_device"):
                ae.USER_QUESTIONS.pop(cid, None)
        except Exception:
            pass
        unregister(cid)
