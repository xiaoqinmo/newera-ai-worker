"""新启年 AI 工作模式：OpenAI Agents SDK 编排内核。

界面、SSE 事件、工具机、文件工具、Office、上传预览仍沿用现有实现；
这里只替换「模型 → 工具 → 模型 → 最终回答」的总循环，不再有强制规划、
强制文件清单、强制验收和「续聊等于修改项目」的固定流程。
"""
import asyncio
import json
import time
import uuid

from agents import Agent, FunctionTool, Model, ModelSettings, RunConfig, Runner, set_tracing_disabled
from agents.items import ModelResponse, TResponseInputItem
from agents.usage import Usage
from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
    ResponseReasoningItem,
    ResponseUsage,
)
from openai.types.responses.response_usage import InputTokensDetails, OutputTokensDetails

import llm
import store
import tools

set_tracing_disabled(True)

DESIGN_GUIDE_TOOL = {
    "type": "function",
    "function": {
        "name": "design_guide",
        "description": "准备制作或重做网页、前端界面、H5 页面时调用，获取页面设计规范与工程规范。",
        "parameters": {"type": "object", "properties": {}},
    },
}


def _ae():
    import agent_engine
    return agent_engine


def _d(obj):
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "model_dump"):
        try:
            return obj.model_dump()
        except Exception:
            pass
    return {}


def _content_to_text(content):
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            d = _d(p)
            if not d and isinstance(p, str):
                parts.append(p)
            elif d.get("type") in ("input_text", "output_text", "text", "reasoning_text"):
                parts.append(str(d.get("text") or ""))
            elif d.get("type") == "refusal":
                parts.append(str(d.get("refusal") or ""))
            elif d.get("type") == "input_image":
                url = d.get("image_url")
                if isinstance(url, dict):
                    url = url.get("url")
                if url:
                    parts.append("[图片]")
        return "".join(parts)
    return str(content)


def _content_to_chat(content):
    """把 Responses 输入内容转成 Chat Completions 的 content。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        texts = []
        for p in content:
            d = _d(p)
            if isinstance(p, str):
                texts.append(p)
                continue
            typ = d.get("type")
            if typ in ("input_text", "output_text", "text"):
                texts.append(str(d.get("text") or ""))
            elif typ == "input_image":
                url = d.get("image_url")
                if isinstance(url, dict):
                    url = url.get("url")
                if url:
                    parts.append({"type": "image_url", "image_url": {"url": url}})
            elif typ == "refusal":
                texts.append(str(d.get("refusal") or ""))
        if parts:
            out = []
            if texts:
                out.append({"type": "text", "text": "".join(texts)})
            out.extend(parts)
            return out
        return "".join(texts)
    return str(content)


def _convert_input(input_items, reasoning_by_call):
    """Responses 输入 → OpenAI Chat Completions messages。"""
    msgs = []
    pending_calls = []
    pending_reasoning = ""

    def flush_calls():
        nonlocal pending_calls, pending_reasoning
        if not pending_calls:
            return
        if msgs and msgs[-1].get("role") == "assistant" and "tool_calls" not in msgs[-1]:
            msgs[-1]["tool_calls"] = pending_calls
            if pending_reasoning:
                msgs[-1]["reasoning_content"] = pending_reasoning
        else:
            m = {"role": "assistant", "content": "", "tool_calls": pending_calls}
            if pending_reasoning:
                m["reasoning_content"] = pending_reasoning
            msgs.append(m)
        pending_calls = []
        pending_reasoning = ""

    if isinstance(input_items, str):
        return [{"role": "user", "content": input_items}]

    for raw in input_items or []:
        if isinstance(raw, str):
            flush_calls()
            msgs.append({"role": "user", "content": raw})
            continue
        d = _d(raw)
        if not d:
            continue
        typ = d.get("type")
        role = d.get("role")
        if typ == "function_call" or (typ is None and d.get("call_id") and d.get("name")):
            call_id = str(d.get("call_id") or d.get("id") or "")
            fn = d.get("function") if isinstance(d.get("function"), dict) else {}
            name = str(d.get("name") or fn.get("name") or "")
            args = d.get("arguments")
            if args is None:
                args = fn.get("arguments")
            if not isinstance(args, str):
                args = json.dumps(args or {}, ensure_ascii=False)
            pending_calls.append({
                "id": call_id or ("call_" + uuid.uuid4().hex[:12]),
                "type": "function",
                "function": {"name": name, "arguments": args or "{}"},
            })
            if call_id and call_id in reasoning_by_call:
                pending_reasoning = reasoning_by_call[call_id]
            continue
        if typ == "function_call_output":
            flush_calls()
            msgs.append({
                "role": "tool",
                "tool_call_id": str(d.get("call_id") or d.get("id") or ""),
                "content": _content_to_text(d.get("output")),
            })
            continue
        if typ == "reasoning":
            # 推理内容由 reasoning_by_call 在对应 function_call 上恢复，避免重复注入
            continue
        if role in ("user", "assistant", "system", "developer"):
            flush_calls()
            content = d.get("content")
            if typ == "message" and role == "assistant":
                content = _content_to_text(content)
            else:
                content = _content_to_chat(content)
            msgs.append({"role": role, "content": content})
            continue
        # 其他未知条目跳过，不让编排层崩溃
    flush_calls()
    return msgs


def _convert_tools(tools_list):
    out = []
    for t in (tools_list or []):
        name = getattr(t, "name", None)
        if not name:
            name = _d(t).get("name")
        if not name:
            continue
        desc = getattr(t, "description", None)
        if desc is None:
            desc = _d(t).get("description") or ""
        schema = getattr(t, "params_json_schema", None)
        if schema is None:
            d = _d(t)
            schema = d.get("params_json_schema") or d.get("parameters") or {"type": "object", "properties": {}}
        if not isinstance(schema, dict):
            schema = {"type": "object", "properties": {}}
        out.append({
            "type": "function",
            "function": {"name": str(name), "description": str(desc or ""), "parameters": schema},
        })
    return out


class NewEraResponsesModel(Model):
    """用现有 llm.stream_completion 驱动 OpenAI Agents SDK 的 Model 接口。

    这样保留多线路重试、思考档位、reasoning 透传和事件格式；
    SDK 只负责工具循环、工具结果回填与最终回答的结束判断。
    """

    def __init__(self, model_name, thinking, effort, state, max_tokens=16384):
        self.model_name = model_name or "MiniMax-M3"
        self.thinking = thinking or "adaptive"
        self.effort = effort
        self.state = state
        self.max_tokens = int(max_tokens or 16384)
        self._reasoning_by_call = {}

    async def _call(self, system_instructions, input_items, tools_list):
        ae = _ae()
        messages = []
        if system_instructions:
            messages.append({"role": "system", "content": system_instructions})
        messages.extend(_convert_input(input_items, self._reasoning_by_call))
        if self.state.pending_images:
            imgs = self.state.pending_images[:2]
            self.state.pending_images.clear()
            parts = [{"type": "text", "text": "（系统内部消息，不是用户的新要求）以下是刚才工具调用返回的截图或图片，请查看图片内容并继续。"}]
            for data_url in imgs:
                if data_url:
                    parts.append({"type": "image_url", "image_url": {"url": data_url}})
            messages.append({"role": "user", "content": parts})
        tool_defs = _convert_tools(tools_list)
        text_buf = []
        reasoning_buf = []

        async def emit_llm(ev):
            t = ev.get("type")
            if t == "delta":
                text_buf.append(ev.get("text") or "")
            elif t == "reasoning":
                piece = ev.get("text") or ""
                if piece:
                    reasoning_buf.append(piece)
                    await self.state.emit({"type": "reasoning",
                                           "text": ae._hide_work_text(piece)})
            elif t == "thinking":
                await self.state.emit({"type": "thinking", "text": ev.get("text") or "正在思考"})
            elif t == "status":
                await self.state.emit({"type": "status", "text": ev.get("text") or ""})

        res = await ae._stream_llm(
            messages, tool_defs, emit_llm,
            model=self.model_name, max_tokens=self.max_tokens,
            thinking=self.thinking, reasoning_effort=self.effort,
            tool_choice="auto", show_reasoning=(self.thinking != "disabled"),
        )
        content = res.get("content") or "".join(text_buf)
        reasoning = res.get("reasoning") or "".join(reasoning_buf)
        tool_calls = res.get("tool_calls") or []
        self.state.reasoning_parts.append(reasoning or "")

        if not tool_calls:
            if not (content or "").strip() and not self.state.empty_retried:
                self.state.empty_retried = True
                await self.state.emit({"type": "status", "text": "模型没有返回内容，正在重试…"})
                retry_messages = list(messages) + [{
                    "role": "user",
                    "content": "（系统提示）你上一轮没有输出任何文字回复。请直接回答用户，不要再调用工具，也不要留空。",
                }]
                text_buf.clear()
                reasoning_buf.clear()
                res2 = await ae._stream_llm(
                    retry_messages, tool_defs, emit_llm,
                    model=self.model_name, max_tokens=self.max_tokens,
                    thinking=self.thinking, reasoning_effort=self.effort,
                    tool_choice="auto", show_reasoning=(self.thinking != "disabled"),
                )
                content = res2.get("content") or "".join(text_buf)
                reasoning = res2.get("reasoning") or "".join(reasoning_buf)
                tool_calls = res2.get("tool_calls") or []
                self.state.reasoning_parts.append(reasoning or "")
                res = res2
        if tool_calls:
            for tc in tool_calls:
                cid = tc.get("id") or ("call_" + uuid.uuid4().hex[:12])
                tc.setdefault("id", cid)
                if reasoning:
                    self._reasoning_by_call[cid] = reasoning
        else:
            # 只有最终无工具调用的回复才流式展示给用户，避免中间轮次独白污染对话。
            final = (content or "").strip()
            if not final:
                final = "模型这次没有返回内容，请再发一次或换一个模型重试。"
            self.state.final_text = final
            for i in range(0, len(final), 8):
                await self.state.emit({"type": "delta", "text": final[i:i + 8]})
                await asyncio.sleep(0.01)
        return res

    def _build_output(self, res):
        content = res.get("content") or ""
        reasoning = res.get("reasoning") or ""
        tool_calls = res.get("tool_calls") or []
        outputs = []
        if content.strip():
            outputs.append(ResponseOutputMessage(
                id="msg_" + uuid.uuid4().hex[:16],
                content=[ResponseOutputText(annotations=[], text=content, type="output_text")],
                role="assistant", status="completed", type="message",
            ))
        for tc in tool_calls:
            fn = tc.get("function") or {}
            outputs.append(ResponseFunctionToolCall(
                arguments=str(fn.get("arguments") or "{}"),
                call_id=str(tc.get("id") or ("call_" + uuid.uuid4().hex[:12])),
                name=str(fn.get("name") or ""),
                type="function_call",
                id="fc_" + uuid.uuid4().hex[:16],
                status="completed",
            ))
        if not outputs:
            # Runner 需要至少一个输出项；纯空响应时给一个空文本消息避免异常
            outputs.append(ResponseOutputMessage(
                id="msg_" + uuid.uuid4().hex[:16],
                content=[ResponseOutputText(annotations=[], text="", type="output_text")],
                role="assistant", status="completed", type="message",
            ))
        return outputs

    @staticmethod
    def _usage_obj(res):
        u = res.get("usage") if isinstance(res, dict) else None
        if not isinstance(u, dict):
            return ResponseUsage(input_tokens=0, input_tokens_details=InputTokensDetails(cache_write_tokens=0, cached_tokens=0),
                                 output_tokens=0, output_tokens_details=OutputTokensDetails(reasoning_tokens=0),
                                 total_tokens=0)
        prompt = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
        comp = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
        total = int(u.get("total_tokens") or (prompt + comp))
        details = u.get("completion_tokens_details") if isinstance(u.get("completion_tokens_details"), dict) else {}
        reason = int(details.get("reasoning_tokens") or 0)
        return ResponseUsage(
            input_tokens=prompt,
            input_tokens_details=InputTokensDetails(cache_write_tokens=0, cached_tokens=0),
            output_tokens=comp,
            output_tokens_details=OutputTokensDetails(reasoning_tokens=reason),
            total_tokens=total,
        )

    def _response_obj(self, res, outputs):
        return Response(
            id="resp_" + uuid.uuid4().hex[:20],
            created_at=int(time.time()),
            model=str(res.get("model") or self.model_name),
            object="response",
            output=outputs,
            parallel_tool_calls=False,
            tool_choice="auto",
            tools=[],
            status="completed",
            usage=self._usage_obj(res),
        )

    async def get_response(self, system_instructions, input, model_settings, tools, output_schema,
                           handoffs, tracing, *, previous_response_id=None, conversation_id=None,
                           prompt=None):
        res = await self._call(system_instructions, input, tools)
        outputs = self._build_output(res)
        u = self._usage_obj(res)
        usage = Usage(requests=1, input_tokens=u.input_tokens,
                      input_tokens_details={"cached_tokens": 0},
                      output_tokens=u.output_tokens,
                      output_tokens_details={"reasoning_tokens": u.output_tokens_details.reasoning_tokens},
                      total_tokens=u.total_tokens)
        return ModelResponse(output=outputs, usage=usage, response_id="resp_" + uuid.uuid4().hex[:20])

    async def stream_response(self, system_instructions, input, model_settings, tools, output_schema,
                              handoffs, tracing, *, previous_response_id=None, conversation_id=None,
                              prompt=None):
        res = await self._call(system_instructions, input, tools)
        outputs = self._build_output(res)
        resp = self._response_obj(res, outputs)
        yield ResponseCompletedEvent(response=resp, type="response.completed", sequence_number=1)


class WorkAgentState:
    def __init__(self, cid, username, title, device, emit, model_name, thinking, effort,
                 workspace, all_uploads, is_win):
        self.cid = cid
        self.username = username
        self.title = title
        self.device = device
        self.emit = emit
        self.model_name = model_name
        self.thinking = thinking
        self.effort = effort
        self.workspace = dict(workspace or {})
        self.all_uploads = all_uploads or []
        self.is_win = is_win
        self.tools_used = []
        self.reasoning_parts = []
        self.final_text = ""
        self.pending_images = []
        self.empty_retried = False
        self._tool_lock = asyncio.Lock()
        self.orch_id = ""

    def add_workspace(self, path, chars):
        self.workspace[path] = int(chars or 0)

    def remove_workspace(self, path):
        self.workspace.pop(path, None)


def _tool_defs_for(cid, username, device, req_skills, is_win):
    ae = _ae()
    active = list(ae.WORK_ALL_TOOLS)
    merged = {}
    for d in active + list(ae.ECO_SSO_TOOL_DEFS):
        merged.setdefault(d["function"]["name"], d)
    active = list(merged.values())
    if is_win:
        have = {d["function"]["name"] for d in active}
        for d in ae.DESKTOP_TOOL_DEFS:
            if d["function"]["name"] not in have:
                active.append(d)
                have.add(d["function"]["name"])
        for n in ("desktop_fill", "view_image", "win_build"):
            if n not in have:
                for d in tools.TOOL_DEFS:
                    if d["function"]["name"] == n:
                        active.append(d)
                        have.add(n)
                        break
    conv_skills = ae._normalize_skills(req_skills)
    active = ae._filter_tools(active, conv_skills)
    have = {d["function"]["name"] for d in active}
    if "design_guide" not in have:
        active.append(DESIGN_GUIDE_TOOL)
    active = ae._localize_tools(active, is_win)
    return active


def _build_system_prompt(cid, username, device, is_win, all_uploads):
    ae = _ae()
    work_dir = "C:\\workspace\\neswork" if is_win else "/root/neswork"
    att_dir = "C:\\workspace\\nesattach" if is_win else "/root/nesattach"
    p = []
    p.append("你是新启年AI（NewEra Copilot）的工作模式助手。你可以直接回答用户，也可以使用云电脑上的工具完成任务。")
    p.append("【工作方式】\n"
             "- 先按用户真正的要求行事：能直接回答就直接回答，不必调用工具；需要查看上传文件、执行命令、查资料、制作或修改文件时，再调用对应工具。\n"
             "- 是否创建文件、是否交付文件由用户需求和你的判断决定；只在需要文件、程序、页面或其他产物时创建文件，单纯回答问题时直接回复即可。\n"
             "- 不需要套用固定流程，不必为了展示结果额外制作页面或报告；确实需要页面设计规范时调用 design_guide。\n"
             "- 最终回复用简洁自然的中文，只讲结果，不用 emoji，不暴露本地路径、端口、127.0.0.1 等内部信息。")
    p.append("【环境】\n"
             "- 云电脑项目工作目录：%s（文件工具自动映射到这里；构建/截图/附件目录分别在 %s 附近）。\n"
             "- 工具机附件目录：%s；用户上传的文件优先用 list_uploads/read_upload/extract_upload 等工具查看真实内容。\n"
             "- terminal_exec 在项目目录执行命令；安装/编译 timeout 可设 900；起长期服务用 background=true 并使用 8100 以上端口（静态验收服务可用 8090，由你自己用 terminal_exec 启动）。"
             % (work_dir, work_dir.rsplit("/", 1)[0] if "/" in work_dir else work_dir, att_dir))
    p.append("【工具使用】\n"
             "- 文件：新建/整体重写用 write_file，局部修改用 edit_file，查看用 read_file/list_files/read_all_files/search_files；写入路径是相对项目目录的路径。\n"
             "- 上传与交付：用户上传的附件用 list_uploads/read_upload/view_upload_image/extract_upload；要交给用户下载的成品用 upload_file（交哪些、交几个由你决定，系统不自动打包、不自动上传）。\n"
             "- 办公文件：需要 Word/PPT/Excel 时用 create_docx / create_pptx / create_xlsx 生成到云电脑工作目录，用户需要下载时再用 upload_file 上传。\n"
             "- 网页/静态站：没有系统内置预览服务；需要 browser_* 打开或验收时，自己在项目目录用 terminal_exec（background=true）启动静态服务（如 python3 -m http.server 8090，Windows 用 python），再访问 http://127.0.0.1:8090/；用户需要预览或交付网页/服务时用 preview 生成公网映射（local_port 填实际端口，mode=domain 首选），并把服务保留到任务结束；不要擅自部署 CDN。\n"
             "- 浏览器与终端：使用 browser_* 和 terminal_exec；工具失败先看报错换方式，仍失败就如实说明。\n"
             "- 风险操作会弹确认，被拒绝立即停止；不要绕过权限。\n")
    p.append(ae.IDENTITY_RULES)
    p.append(ae._identity_line(username))
    if is_win:
        p.append(ae.WINDOWS_ENV_HEADER + ae.WINDOWS_RULES)
    note = ae._upload_note(all_uploads)
    if note:
        p.append(note)
    sys_text = "\n\n".join([x for x in p if x])
    sys_text = ae._windows_system(sys_text, is_win) if is_win else sys_text
    return sys_text


async def _resolve_args(raw, tool_name):
    if isinstance(raw, dict):
        return raw, False
    try:
        v = json.loads(raw or "{}")
        if isinstance(v, dict):
            return v, False
        return {}, True
    except Exception:
        return {}, True


async def _execute_one(state, name, args):
    """执行一个工具：文件、Office、上传、问用户走本地处理器，其余交给现有 tools.execute_tool。"""
    ae = _ae()
    cid, username, device, is_win = state.cid, state.username, state.device, state.is_win
    started = time.time()
    ok = True
    summary = ""
    output = ""
    llm_output = ""
    shot_url = ""
    worker = "system"
    error = ""
    payload = None
    upload_payload = None
    upload_image = ""
    tool_id = "call_" + uuid.uuid4().hex[:12]
    args = dict(args or {})
    display_args = args
    args_text = ""
    if name in ("write_file", "read_file", "edit_file", "delete_file"):
        args_text = str(args.get("filename") or "")
    elif name == "search_files":
        args_text = str(args.get("query") or "")
    if name == "write_file":
        display_args = {k: v for k, v in args.items() if k != "content"}
    if name == "design_guide":
        return {
            "ok": True, "summary": "已读取页面设计规范",
            "output": ae.CODE_UI_RULES + "\n\n" + ae.ENGINEERING_RULES,
            "worker": "system", "elapsed": 0.0, "_skip_event": True,
        }

    await state.emit({"type": "tool_call", "id": tool_id, "name": name,
                      "args": display_args, "args_text": args_text[:400]})
    active_names = {d["function"]["name"] for d in _tool_defs_for(cid, username, device,
                                                                   _conv_skills_for(state), is_win)}
    if name not in active_names:
        ok = False
        error = "本次任务未提供该工具：%s。请使用本次可用工具继续。" % name
        summary = error
    else:
        # 权限门与现有工具保持一致
        try:
            perm_ok, perm_err = await ae._permission_gate(
                cid, username, name, args, emit=state.emit, stage="work", allow_desktop=is_win)
        except asyncio.CancelledError:
            raise
        except Exception:
            perm_ok, perm_err = True, ""
        if not perm_ok:
            ok = False
            summary = perm_err
            error = perm_err
            output = perm_err
        elif name == "write_file":
            raw_name = str(args.get("filename") or "").strip()
            filename = ae._clean_project_path(raw_name) if raw_name else ""
            body = ae._strip_emojis(args.get("content") or "")
            if not raw_name:
                ok = False
                summary = "write_file 缺少 filename 参数，本次未写入任何文件。"
                error = summary
            elif ae._is_scratch_name(filename):
                ok = False
                summary = "不允许把调试/探测文件（%s）写进项目。" % filename
                error = summary
            elif not body.strip():
                ok = False
                summary = "文件内容为空，请重新写入完整内容"
                error = summary
            else:
                old_body = None
                rr = await ae._disk_read(device, cid, filename)
                if (rr or {}).get("ok"):
                    old_body = rr.get("content") or ""
                if old_body and len(old_body) > 800 and len(body) < max(200, int(len(old_body) * 0.35)):
                    ok = False
                    summary = ("检测到 write_file 会把 %s 从 %d 字符覆盖成 %d 字符，疑似误删内容。"
                               "请改用 edit_file 做局部修改；如果确实整份重写，先用 delete_file 删除再 write_file。"
                               % (filename, len(old_body), len(body)))
                    error = summary
                else:
                    wr = await ae._disk_write(device, cid, filename, body)
                    if not (wr or {}).get("ok"):
                        ok = False
                        summary = "工具机写入失败：%s" % str((wr or {}).get("error") or "未知错误")[:300]
                        error = summary
                    else:
                        state.add_workspace(filename, len(body))
                        summary = "已写入 %s" % filename
                        output = "已写入 %d 字符" % len(body)
                        llm_output = output
                        await state.emit({"type": "file", "action": "write", "path": filename,
                                          "size": len(body)})
        elif name == "edit_file":
            raw_name = str(args.get("filename") or "").strip()
            filename = ae._clean_project_path(raw_name) if raw_name else ""
            old_string = args.get("old_string") or ""
            new_string = args.get("new_string") or ""
            replace_all = bool(args.get("replace_all"))
            rr = await ae._disk_read(device, cid, filename) if filename else {"ok": False, "error": "缺少文件名"}
            if not filename:
                ok = False; summary = "edit_file 缺少 filename"; error = summary
            elif not (rr or {}).get("ok"):
                err = str((rr or {}).get("error") or "读取失败")
                ok = False; summary = ("文件不存在：%s。新建文件请用 write_file。" % filename) if "不存在" in err else ("读取工具机文件失败：%s" % err[:300]); error = summary
            elif not old_string:
                ok = False; summary = "edit_file 缺少 old_string"; error = summary
            elif old_string not in (rr.get("content") or ""):
                ok = False; summary = "没有在 %s 中找到 old_string。请先用 read_file 查看准确内容。" % filename; error = summary
            else:
                old_body = rr.get("content") or ""
                count = old_body.count(old_string)
                if count > 1 and not replace_all:
                    ok = False; summary = "old_string 在 %s 中出现 %d 处，不唯一；请提供更长上下文或设置 replace_all=true。" % (filename, count); error = summary
                else:
                    body = old_body.replace(old_string, new_string, -1 if replace_all else 1)
                    wr = await ae._disk_write(device, cid, filename, body)
                    if not (wr or {}).get("ok"):
                        ok = False; summary = "工具机写入失败：%s" % str((wr or {}).get("error") or "未知错误")[:300]; error = summary
                    else:
                        state.add_workspace(filename, len(body))
                        summary = "已修改 %s" % filename
                        output = "替换 %d 处，文件现在 %d 字符" % (count if replace_all else 1, len(body))
                        llm_output = output
                        await state.emit({"type": "file", "action": "write", "path": filename, "size": len(body)})
        elif name == "delete_file":
            raw_name = str(args.get("filename") or "").strip()
            filename = ae._clean_project_path(raw_name) if raw_name else ""
            if not filename:
                ok = False; summary = "delete_file 缺少 filename"; error = summary
            else:
                dr = await ae._disk_delete(device, cid, filename)
                if not (dr or {}).get("ok"):
                    ok = False; summary = "文件不存在或删除失败：%s" % str((dr or {}).get("error") or "未知错误")[:300]; error = summary
                else:
                    state.remove_workspace(filename)
                    summary = "已删除 %s" % filename
                    output = "文件已删除"; llm_output = output
                    await state.emit({"type": "file", "action": "delete", "path": filename, "size": 0})
        elif name == "read_file":
            raw_name = str(args.get("filename") or "").strip()
            filename = ae._clean_project_path(raw_name) if raw_name else ""
            if not raw_name:
                ok = False; summary = "read_file 缺少 filename。当前项目文件：%s" % ("、".join(sorted(state.workspace)[:20]) or "（空）"); error = summary
            else:
                try: start = max(1, int(args.get("start_line") or 1))
                except Exception: start = 1
                try: end = int(args.get("end_line") or 0)
                except Exception: end = 0
                rr = await ae._disk_read(device, cid, filename, start, end if end >= start else 0)
                if not (rr or {}).get("ok"):
                    err = str((rr or {}).get("error") or "读取失败")
                    ok = False
                    summary = ("文件不存在：%s。当前项目文件：%s" % (filename, "、".join(sorted(state.workspace)[:20]) or "（空）")) if "不存在" in err else ("读取工具机文件失败：%s" % err[:300])
                    error = summary
                else:
                    chunk = rr.get("content") or ""
                    total_lines = int(rr.get("total_lines") or 0)
                    as_, ae_ = int(rr.get("start_line") or start), int(rr.get("end_line") or start)
                    if total_lines == 0:
                        summary = "文件为空：%s" % filename; output = ""; llm_output = ""
                    elif start > total_lines:
                        ok = False; summary = "起始行 %d 超出文件范围（共 %d 行）" % (start, total_lines); error = summary
                    else:
                        summary = "已读取 %s 第 %d-%d 行（共 %d 行 / %d 字符）" % (filename, as_, ae_, total_lines, len(chunk))
                        llm_output = chunk[:60000] + ("\n…（内容过长已截断）" if len(chunk) > 60000 else "")
                        output = chunk[:4000] + ("\n…（界面预览已截断）" if len(chunk) > 4000 else "")
                        if ae_ < total_lines:
                            more = "…（还有 %d 行，继续读取请用 start_line=%d）" % (total_lines - ae_, ae_ + 1)
                            summary += "；" + more
                            llm_output += "\n\n" + more
        elif name == "read_all_files":
            files_map = await ae._disk_bundle(device, cid)
            if files_map is None:
                ok = False; summary = "读取工具机项目失败：没有拿到文件内容"; error = summary
            else:
                try: cap = max(1000, min(int(args.get("max_chars") or 400000), 4000000))
                except Exception: cap = 400000
                chunks = []
                total = 0
                for path in sorted(files_map):
                    body = files_map[path]
                    piece = "\n===== %s =====\n%s" % (path, body)
                    if total + len(piece) > cap:
                        remain = max(0, cap - total)
                        if remain > 0:
                            chunks.append(piece[:remain])
                        chunks.append("\n…（已达到 max_chars 上限）")
                        break
                    chunks.append(piece); total += len(piece)
                llm_output = "".join(chunks)
                output = llm_output[:4000] + ("\n…（界面预览已截断）" if len(llm_output) > 4000 else "")
                summary = "已读取 %d 个文件（共 %d 字符）" % (len(files_map), len(llm_output))
                state.workspace = {p: len(b) for p, b in files_map.items()}
        elif name == "list_files":
            cat = await ae._disk_list(device, cid)
            if cat is None:
                ok = False; summary = "读取工具机文件列表失败"; error = summary
            else:
                state.workspace = {p: int((m or {}).get("chars") or 0) for p, m in cat.items()}
                lines = ["%s（%d 行，%d 字符）" % (p, int((m or {}).get("lines") or 0), int((m or {}).get("chars") or 0))
                         for p, m in sorted(cat.items())]
                output = "\n".join(lines)
                llm_output = output
                summary = "当前共 %d 个文件" % len(cat)
        elif name == "search_files":
            q = str(args.get("query") or "")
            if not q:
                ok = False; summary = "search_files 缺少 query"; error = summary
            else:
                rr = await ae._disk_search(device, cid, q, int(args.get("max_results") or 50))
                ok = bool((rr or {}).get("ok", True))
                output = str((rr or {}).get("output") or "")
                llm_output = output
                summary = str((rr or {}).get("summary") or ("找到匹配内容" if ok else "搜索失败"))
                if not ok:
                    error = str((rr or {}).get("error") or summary)
        elif name == "upload_file" or name == "publish_file":
            raw_list = (args.get("files") or args.get("paths") or args.get("path") or args.get("filename") or [])
            if isinstance(raw_list, str):
                raw_list = [raw_list]
            picked = []
            for item in raw_list[:40]:
                p = str(item or "").strip()
                if p and p not in picked:
                    picked.append(p)
            if not picked:
                ok = False
                summary = "upload_file 需要填写工具机文件路径（绝对路径或相对项目目录的路径）"
                error = summary
            else:
                try:
                    import workspace_orchestrator as _wso
                    info = await _wso.publish_files(cid, username, picked, device=device,
                                                     note=str(args.get("note") or ""))
                    if not (info or {}).get("ok"):
                        raise RuntimeError((info or {}).get("error") or "文件上传失败")
                    urls = info.get("urls") or {}
                    lines = ["已上传 %d 个文件给用户：" % len(picked)]
                    for p in picked[:8]:
                        lines.append("- %s → %s" % (p, urls.get(p, "")))
                    if len(picked) > 8:
                        lines.append("- 其余 %d 个文件已一起上传给用户" % (len(picked) - 8))
                    summary = "\n".join(lines)
                    output = summary
                    dl = [{"name": p, "url": str(urls.get(p) or "")} for p in picked if urls.get(p)]
                    if info.get("zip"):
                        dl.append({"name": "打包下载 (zip)", "url": str(info.get("zip"))})
                    payload = {"published": picked, "urls": urls, "zip": info.get("zip") or "", "downloads": dl}
                except Exception as e:
                    ok = False
                    summary = "上传失败：%s" % (str(e) or e.__class__.__name__)[:500]
                    error = summary
        elif name in ae._OFFICE_TOOL_NAMES:
            kind = name.split("_", 1)[1]
            rel = ae._clean_office_filename(args.get("filename"), kind)
            try:
                import office_docs as _odocs
                import workspace_orchestrator as _wso
                data = _odocs.build(kind, args or {})
                if not data:
                    raise RuntimeError("生成结果为空")
                wr = await _wso.write_worker_file(device, cid, rel, data)
                if not (wr or {}).get("ok"):
                    raise RuntimeError((wr or {}).get("error") or "写入云电脑失败")
                size = int((wr or {}).get("size") or len(data))
                summary = "已生成 %s（%s，%s）" % (rel, kind.upper(), ae._fmt_size(size))
                output = "文件已保存到云电脑工作目录：%s。需要发给用户下载时可用 upload_file 上传 %s。" % (rel, rel)
                llm_output = output
                state.add_workspace(rel, size)
                payload = {"path": rel, "filename": rel, "size": size}
                await state.emit({"type": "file", "action": "write", "path": rel, "size": size})
            except Exception as e:
                ok = False
                summary = "生成 %s 失败：%s" % (rel, (str(e) or e.__class__.__name__)[:300])
                error = summary
        elif name == "ask_user":
            question = str(args.get("question") or "").strip()
            options = [str(o) for o in (args.get("options") or [])][:5]
            if not question:
                ok = False; summary = "ask_user 缺少 question 参数"; error = summary
            else:
                ev = asyncio.Event()
                ae.USER_QUESTIONS[cid] = {"question": question, "options": options,
                                          "answer": "", "event": ev, "answered": False}
                summary = "已向用户提问，等待回答"
                await state.emit({"type": "question", "question": question, "options": options})
                await ev.wait()
                answer = (ae.USER_QUESTIONS.pop(cid, {}) or {}).get("answer") or ""
                summary = "用户回答：" + answer[:200]
                output = answer[:2000]
                llm_output = output
        else:
            # 通用 / 设备 / 生态 / 上传工具交给现有 tools.execute_tool
            if (name in ae.GENERAL_TOOL_NAMES or str(name).startswith("desktop_")) \
                    and device and not name.startswith(("sso_", "eco_", "dns_", "cdn_", "mail_", "api_")):
                args["worker_id"] = device
            if name == "web_search":
                try:
                    args = ae._normalize_search_args(args, state.title or "")
                except Exception:
                    pass
            if name == "terminal_exec":
                try:
                    t = int(float(args.get("timeout") or 0))
                except Exception:
                    t = 0
                low = str(args.get("command") or "").lower()
                if any(k in low for k in ("git clone", "unzip", "zip ", "make", "build", "install",
                                          "playwright", "docker", "compile", "cargo", "go build")) and t < 900:
                    args["timeout"] = 900
            try:
                result = await tools.execute_tool(name, args, username, cid)
            except Exception as e:
                result = {"ok": False, "summary": "工具执行失败：" + (str(e) or e.__class__.__name__)[:120],
                          "output": (str(e) or "")[:500], "error": str(e)[:500], "worker": ""}
            ok = bool(result.get("ok", True))
            summary = result.get("summary") or ""
            output = result.get("output") or ""
            shot_url = result.get("screenshot_url") or ""
            worker = result.get("worker") or "system"
            payload = result.get("payload")
            error = result.get("error") or ("" if ok else summary)
            if name in ae.UPLOAD_TOOL_NAMES:
                upload_image = result.get("image_data_url") or ""
                upload_payload = payload if isinstance(payload, dict) else {"ok": ok, "summary": summary}
                if ok and name in ("view_upload_image", "read_upload") and device:
                    pass
                llm_output = str(upload_payload)
            elif name in ae.GENERAL_TOOL_NAMES or str(name).startswith("desktop_"):
                tr = payload if isinstance(payload, dict) else {"ok": ok, "summary": summary}
                llm_output = json.dumps(tr, ensure_ascii=False)
            else:
                llm_output = output
            if name == "terminal_exec":
                ec = result.get("exit_code")
                if ec is None and isinstance(payload, dict):
                    ec = payload.get("exit_code")
                if ec not in (0, None):
                    if not summary:
                        summary = "命令执行完成（exit %s）" % ec
            if name == "terminal_exec" and ok:
                low = str(args.get("command") or "").lower()
                if any(k in low for k in (">", "tee", "touch", "cp ", "mv ", "rm ", "mkdir", "unzip", "zip ", "cat >")):
                    cat = await ae._disk_list(device, cid)
                    if cat is not None:
                        state.workspace = {p: int((m or {}).get("chars") or 0) for p, m in cat.items()}

    elapsed = round(time.time() - started, 2)
    if ok and shot_url and llm.vision_ok():
        data_url = tools.shot_data_url(shot_url)
        if data_url:
            state.pending_images.append(data_url)
    if ok and upload_image:
        state.pending_images.append(upload_image)
    evt = {"type": "tool_result", "id": tool_id, "ok": ok, "summary": summary,
           "screenshot_url": shot_url, "output": output, "worker": worker, "elapsed": elapsed}
    if error:
        evt["error"] = error
    if payload and name == "web_search":
        try:
            srcs = ae._search_sources_for_ui(payload)
            if srcs:
                evt["sources"] = srcs
        except Exception:
            pass
    if name in ("port_map", "preview") and ok and isinstance(payload, dict) and isinstance(payload.get("preview"), dict):
        evt["preview"] = dict(payload.get("preview"))
    dl = payload.get("downloads") if isinstance(payload, dict) and isinstance(payload.get("downloads"), list) else []
    if dl:
        evt["downloads"] = dl
    await state.emit(evt)
    entry = {"id": tool_id, "name": name, "args": display_args, "ok": ok, "summary": summary,
             "screenshot_url": shot_url, "output": output, "worker": worker, "elapsed": elapsed,
             "error": error}
    if payload and name in ae._OFFICE_TOOL_NAMES and payload.get("path"):
        entry["outputs"] = [payload.get("path")]
    if dl:
        entry["downloads"] = dl
    if evt.get("sources"):
        entry["sources"] = evt["sources"]
    if evt.get("preview"):
        entry["preview"] = evt["preview"]
    state.tools_used.append(entry)
    if state.orch_id:
        try:
            ae.agent_store.update_agent(state.orch_id, progress=45,
                                        task="正在执行 %s" % (display_args.get("filename") or name))
            ae.agent_store.add_message(cid, state.orch_id, "tool", json.dumps(entry, ensure_ascii=False))
        except Exception:
            pass

    if name in ae.UPLOAD_TOOL_NAMES:
        result_content = upload_payload if isinstance(upload_payload, dict) else {"ok": ok, "summary": summary}
        s = json.dumps(result_content, ensure_ascii=False)
        return {"ok": ok, "summary": summary, "output": s[:32000] + ("…（内容过长已截断）" if len(s) > 32000 else ""),
                "_llm_result": s[:32000] + ("…（内容过长已截断）" if len(s) > 32000 else "")}
    if name in ae.GENERAL_TOOL_NAMES or str(name).startswith("desktop_"):
        s = llm_output or json.dumps({"ok": ok, "summary": summary}, ensure_ascii=False)
        s = s[:7000] + ("…（内容过长已截断）" if len(s) > 7000 else "")
        return {"ok": ok, "summary": summary, "output": output, "_llm_result": s}
    result_content = {"ok": ok, "summary": summary, "files": sorted(state.workspace)}
    if name in ae._OFFICE_TOOL_NAMES and isinstance(payload, dict) and payload.get("path"):
        result_content["path"] = payload.get("path")
        result_content["filename"] = payload.get("path")
    content_out = llm_output or output
    if content_out:
        if name in ("read_file", "read_all_files", "write_file", "edit_file", "delete_file", "search_files"):
            result_content["output"] = content_out
        else:
            result_content["output"] = content_out[:24000]
    s = json.dumps(result_content, ensure_ascii=False)
    return {"ok": ok, "summary": summary, "output": output, "_llm_result": s}


def _conv_skills_for(state):
    return getattr(state, "req_skills", None) or []


async def _tool_invoke(state, name, raw_args):
    args, parse_error = await _resolve_args(raw_args, name)
    if name == "design_guide":
        return _ae().CODE_UI_RULES + "\n\n" + _ae().ENGINEERING_RULES
    if parse_error:
        return json.dumps({"ok": False, "summary": "工具参数不是合法 JSON，请重新完整调用"}, ensure_ascii=False)
    async with state._tool_lock:
        res = await _execute_one(state, name, args)
    if res.get("_llm_result") is not None:
        return res.get("_llm_result")
    return json.dumps({"ok": res.get("ok"), "summary": res.get("summary"),
                       "output": res.get("output")}, ensure_ascii=False)


def _make_function_tool(state, d):
    fn = d.get("function") or {}
    name = fn.get("name") or ""
    desc = fn.get("description") or ""
    schema = fn.get("parameters") or {"type": "object", "properties": {}}

    async def _invoke(ctx, raw_args):
        return await _tool_invoke(state, name, raw_args)

    return FunctionTool(
        name=name, description=desc, params_json_schema=schema,
        on_invoke_tool=_invoke, strict_json_schema=False,
    )


async def run_work_agent(cid, username, title, message, message_for_ai, history, skill_line,
                         req_skills, work_thinking, work_effort, selected_model, emit,
                         all_uploads=None, raw_message=""):
    """工作模式统一入口：OpenAI Agents SDK 负责循环，现有工具和工具机负责执行。"""
    ae = _ae()
    agent_store = ae.agent_store
    ma_conv = agent_store.get_conversation(cid, username) or {}
    device = ae._pin_device(cid, ma_conv.get("device") or "")
    if not device:
        content = "云电脑还没有就绪，请重新分配机器后再发消息。"
        mid = store.add_message(cid, "assistant", content)
        await emit({"type": "done", "message_id": mid, "content": content,
                    "reasoning": "", "tools": [], "finished_at": time.time()})
        return
    if str(device or "").startswith("win-loc-"):
        # 本地电脑：Agent 循环与工具全部在客户端本机直接执行，主站只负责调度与记录同步
        import local_runtime_server as _lrs
        await _lrs.run_local_work_agent(
            cid=cid, username=username, device=device, title=title, message=message,
            message_for_ai=message_for_ai, history=history, skill_line=skill_line,
            req_skills=req_skills, work_thinking=work_thinking, work_effort=work_effort,
            selected_model=selected_model, emit=emit, all_uploads=all_uploads,
            raw_message=raw_message)
        return
    await ae._ensure_task_workspace(device, cid, username)
    disk = await ae._disk_list(device, cid)
    if disk is None:
        content = "读取工具机工作目录失败，请稍后重试；如果仍失败，请重新分配机器。"
        mid = store.add_message(cid, "assistant", content)
        await emit({"type": "done", "message_id": mid, "content": content,
                    "reasoning": "", "tools": [], "finished_at": time.time()})
        return
    if not disk:
        try:
            agent_store.reset_task(cid)
        except Exception:
            pass
    try:
        agent_store.clear_files(cid)
    except Exception:
        pass
    agent_store.update_conversation(
        cid, title=title, message=raw_message or message, kind="work", mode="single",
        stage="building", status="running", device=device)
    agents = agent_store.list_agents(cid)
    orch = next((a for a in agents if a.get("role") == "orchestrator"), None)
    if not orch:
        orch = agent_store.add_agent(cid, "orchestrator", "NewEra Copilot",
                                     "Agents SDK · 单 AI 模式", ae.ORCH_MODEL,
                                     task="处理中", status="working")
    else:
        agent_store.update_agent(orch["id"], status="working", progress=20, task="处理中")
    agent_store.add_message(cid, orch["id"], "user", raw_message or message)

    is_win = ae._conv_system(cid, username, device) == "windows"
    workspace = {p: int((m or {}).get("chars") or 0) for p, m in (disk or {}).items()}
    model_name = selected_model or ae.ORCH_MODEL
    state = WorkAgentState(cid, username, title, device, emit, model_name,
                           work_thinking or ae.WORK_THINKING, work_effort,
                           workspace, all_uploads or [], is_win)
    state.orch_id = orch["id"]
    state.req_skills = req_skills

    status_text = ("思考模式：正在处理…" if (work_thinking or ae.WORK_THINKING) != "disabled"
                   else "快速模式：正在处理…")
    await emit({"type": "status", "text": status_text})
    result = None
    try:
        tool_defs = _tool_defs_for(cid, username, device, req_skills, is_win)
        func_tools = [_make_function_tool(state, d) for d in tool_defs]
        sys_prompt = _build_system_prompt(cid, username, device, is_win, all_uploads or [])
        adapter = NewEraResponsesModel(model_name, state.thinking, state.effort, state,
                                       max_tokens=ae.SINGLE_MAX_TOKENS)
        agent = Agent(name="NewEra Copilot", instructions=sys_prompt, model=adapter, tools=func_tools)
        input_items = []
        for m in (history or []):
            role = m.get("role")
            content = m.get("content")
            if role in ("user", "assistant") and content:
                input_items.append({"role": role, "content": content})
        input_items.append({"role": "user", "content": message_for_ai or message})
        run_config = RunConfig(tracing_disabled=True,
                               model_settings=ModelSettings(parallel_tool_calls=False))
        result = Runner.run_streamed(agent, input=input_items, max_turns=120, run_config=run_config)
        async for _ev in result.stream_events():
            pass
        # 如果 Runner 最终没有触发文本（极少见），从 final_output 兜底取一次
        final_text = (state.final_text or "").strip()
        if not final_text:
            try:
                fo = result.final_output
                if isinstance(fo, str):
                    final_text = fo.strip()
            except Exception:
                pass
        if not final_text:
            final_text = "已经处理完成。"
        summary = ae._strip_emojis(ae._hide_work_text(final_text))
        summary = ae._sanitize_local_urls(summary, ae._latest_preview_url(cid))
        reasoning = ae._hide_work_text("".join(state.reasoning_parts))
        if ae._conv_system(cid, username, device) == "windows":
            pass
        tools_used = state.tools_used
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
            if result is not None:
                result.cancel()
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
            await emit({"type": "stopped", "content": state.final_text or ""})
        except Exception:
            pass
        raise
    except Exception as e:
        print("[agents-sdk] run failed: %s" % (str(e) or e.__class__.__name__)[:500], flush=True)
        ae.mark_failure(cid, e)
        try:
            await emit({"type": "done", "message_id": 0,
                        "content": "本次回复中断了（%s）。" % (str(e)[:120] or "连接中断"),
                        "reasoning": "", "tools": state.tools_used, "finished_at": time.time()})
        except Exception:
            pass
