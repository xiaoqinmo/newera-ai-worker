#!/usr/bin/env python3
"""工具机上的 MCP 服务（Model Context Protocol，JSON-RPC 2.0 over HTTP）。

- 工具机（GitHub Actions）在 127.0.0.1:8080/mcp 暴露 MCP
- 通过 ssh -R 映射到香港 VPS 的 25xxx/26xxx 端口
- 主站再 ssh -L 到本机端口，调用 MCP（主站→香港→工具机）
- 能力覆盖：文件操作、命令执行、浏览器、桌面应用、页面验收、打包交付
"""
import copy
import os
import platform
import time

VERSION = "2.0.0"
PROTOCOL = "2024-11-05"

# MCP 工具名 -> 工具机内部动作
_ACTION = {
    # 文件操作
    "fs_init": "project_init",
    "fs_write_many": "project_write",
    "fs_list": "project_list",
    "fs_read": "project_read",
    "fs_write": "project_write",
    "fs_edit": "project_edit",
    "fs_delete": "project_delete",
    "fs_search": "project_search",
    "fs_read_all": "project_read_all",
    "fs_manifest": "project_manifest",
    "fs_read_b64": "fs_read_b64",
    # 命令执行
    "exec_command": "terminal_exec",
    # 浏览器
    "browser_navigate": "navigate",
    "browser_screenshot": "screenshot",
    "browser_click": "click",
    "browser_type": "type",
    "browser_press": "press",
    "browser_scroll": "scroll",
    "browser_back": "back",
    "browser_close": "close",
    "browser_hover": "hover",
    "browser_drag": "drag",
    "browser_swipe": "swipe",
    "browser_select": "select",
    "browser_wait": "wait",
    "browser_info": "info",
    # 桌面应用
    "desktop_launch": "desktop_launch",
    "desktop_screenshot": "desktop_screenshot",
    "desktop_click": "desktop_click",
    "desktop_type": "desktop_type",
    "desktop_key": "desktop_key",
    "desktop_windows": "desktop_windows",
    "desktop_focus": "desktop_focus",
    "desktop_env": "desktop_env",
    "desktop_drag": "desktop_drag",
    "desktop_scroll": "desktop_scroll",
    "desktop_double_click": "desktop_double_click",
    "desktop_key_combo": "desktop_key_combo",
    # 验收与交付
    "validate_page": "validate_preview",
    "package_zip": "package_zip",
    "bind_task": "bind_task",
    "sync_task": "sync_task",
    "task_status": "task_status",
    "unbind_task": "unbind_task",
    "env_info": "env_info",
    # AI 端口映射（公网暴露工具机端口）
    "port_forward_start": "port_forward_start",
    "port_forward_stop": "port_forward_stop",
    # 任务回收（主站释放/空闲回收时调用）
    "task_cleanup": "task_cleanup",
}

_OBJ = {"type": "object", "properties": {}, "additionalProperties": True}


def _schema(name, desc, props=None, required=None):
    return {
        "name": name,
        "description": desc,
        "inputSchema": {
            "type": "object",
            "properties": props or {},
            "required": required or [],
        },
    }


_CID = {"type": "string", "description": "任务/对话 id（工具机上的工作目录标识）"}

TOOLS = [
    # ---------------- 文件操作 ----------------
    _schema("fs_init", "初始化任务目录（清空后用 files 写入完整项目）。",
            {"cid": _CID, "files": {"type": "object", "additionalProperties": {"type": "string"}}},
            ["cid"]),
    _schema("fs_write_many", "批量写入/更新多个文件，不删除其它已有文件。",
            {"cid": _CID, "files": {"type": "object", "additionalProperties": {"type": "string"}}},
            ["cid"]),
    _schema("fs_list", "列出任务目录里的文件（路径、行数、字符数）。",
            {"cid": _CID}, ["cid"]),
    _schema("fs_read", "读取任务目录里的文件内容，可按行号范围读取。",
            {"cid": _CID, "path": {"type": "string", "description": "文件相对路径"},
             "start_line": {"type": "integer"}, "end_line": {"type": "integer"}},
            ["cid", "path"]),
    _schema("fs_write", "写入文件（新建或整文件覆盖），路径相对任务目录。",
            {"cid": _CID, "path": {"type": "string"},
             "content": {"type": "string", "description": "完整文件内容"}},
            ["cid", "path", "content"]),
    _schema("fs_edit", "对已有文件做字符串局部替换，old_string 必须唯一（或用 replace_all）。",
            {"cid": _CID, "path": {"type": "string"},
             "old_string": {"type": "string"}, "new_string": {"type": "string"},
             "replace_all": {"type": "boolean"}},
            ["cid", "path", "old_string", "new_string"]),
    _schema("fs_delete", "删除任务目录里的文件。",
            {"cid": _CID, "path": {"type": "string"}}, ["cid", "path"]),
    _schema("fs_search", "在任务目录所有文件里搜索文本，返回 文件:行号:内容。",
            {"cid": _CID, "query": {"type": "string"}, "max_results": {"type": "integer"}},
            ["cid", "query"]),
    _schema("fs_read_b64", "读取工作区内的图片或二进制文件（截图、生成的图、任意文件），返回 base64 内容，供模型查看。",
            {"path": {"type": "string", "description": "图片文件路径，绝对路径或在任务目录内的相对路径"},
             "cid": _CID}, ["path"]),
    _schema("fs_read_all", "一次读取任务目录全部文件（受 max_chars 限制）。",
            {"cid": _CID, "max_chars": {"type": "integer"}}, ["cid"]),
    _schema("fs_manifest", "返回任务目录文件清单与体量。", {"cid": _CID}, ["cid"]),
    # ---------------- 命令执行 ----------------
    _schema("exec_command", "在云电脑唯一项目工作目录执行命令并返回退出码、stdout、stderr。",
            {"command": {"type": "string"},
             "cwd": {"type": "string", "description": "默认是唯一项目工作目录，不要用 /tmp/newera-projects；可传工作目录的子目录"},
             "timeout": {"type": "integer", "description": "秒，默认 120，最大 900；安装/编译传 900"},
             "background": {"type": "boolean", "description": "启动网站/长期进程传 true，立即返回 pid 和日志路径"},
             "session_id": {"type": "string"},
             "shell": {"type": "string", "enum": ["bash", "cmd", "powershell"],
                       "description": "默认 bash（Linux 为 /bin/bash；Windows 为 Git Bash）；Windows 还可传 cmd 或 powershell"}},
            ["command"]),
    # ---------------- 浏览器 ----------------
    _schema("browser_navigate", "在工具机真实浏览器打开 http/https 网址，返回页面内容与截图。",
            {"url": {"type": "string"}, "session_id": {"type": "string"},
             "full_page": {"type": "boolean"}, "wait_ms": {"type": "integer"},
             "mobile": {"type": "boolean", "description": "true=用 390×844 手机视口打开（检查手机端页面用）"}},
            ["url"]),
    _schema("browser_screenshot", "对当前浏览器页面截图。",
            {"session_id": {"type": "string"}, "full_page": {"type": "boolean"}}, ["session_id"]),
    _schema("browser_click", "点击页面元素（selector 或 x/y 坐标）。",
            {"session_id": {"type": "string"}, "selector": {"type": "string"},
             "x": {"type": "integer"}, "y": {"type": "integer"}}, ["session_id"]),
    _schema("browser_type", "在页面输入框输入文字。",
            {"session_id": {"type": "string"}, "selector": {"type": "string"},
             "text": {"type": "string"}, "submit": {"type": "boolean"}}, ["session_id", "text"]),
    _schema("browser_press", "在页面按键，例如 Enter、Escape。",
            {"session_id": {"type": "string"}, "key": {"type": "string"}}, ["session_id", "key"]),
    _schema("browser_scroll", "滚动页面。",
            {"session_id": {"type": "string"}, "dy": {"type": "integer"}}, ["session_id"]),
    _schema("browser_back", "浏览器返回上一页。", {"session_id": {"type": "string"}}, ["session_id"]),
    _schema("browser_close", "关闭浏览器会话。", {"session_id": {"type": "string"}}, ["session_id"]),
    _schema("browser_hover", "悬停到元素上（展开菜单/提示）。selector 或 text 二选一。",
            {"session_id": {"type": "string"}, "selector": {"type": "string"},
             "text": {"type": "string"}, "timeout": {"type": "number"}}, ["session_id"]),
    _schema("browser_drag", "拖动/滑动：元素到元素、元素到坐标、坐标到坐标（滑块/轮播/拖拽排序）。",
            {"session_id": {"type": "string"}, "selector": {"type": "string"},
             "text": {"type": "string"}, "x": {"type": "number"}, "y": {"type": "number"},
             "to_selector": {"type": "string"}, "to_text": {"type": "string"},
             "to_x": {"type": "number"}, "to_y": {"type": "number"},
             "steps": {"type": "number"}}, ["session_id"]),
    _schema("browser_swipe", "browser_drag 的别名（滑动）。",
            {"session_id": {"type": "string"}, "selector": {"type": "string"},
             "x": {"type": "number"}, "y": {"type": "number"},
             "to_x": {"type": "number"}, "to_y": {"type": "number"},
             "steps": {"type": "number"}}, ["session_id"]),
    _schema("browser_select", "下拉框按 label/value/index 选项。",
            {"session_id": {"type": "string"}, "selector": {"type": "string"},
             "label": {"type": "string"}, "value": {"type": "string"},
             "index": {"type": "number"}}, ["session_id", "selector"]),
    _schema("browser_wait", "等待元素/文字出现，或等待若干秒。",
            {"session_id": {"type": "string"}, "selector": {"type": "string"},
             "text": {"type": "string"}, "seconds": {"type": "number"},
             "timeout": {"type": "number"}}, ["session_id"]),
    _schema("browser_info", "查元素文字/尺寸/坐标，点击前核对目标。",
            {"session_id": {"type": "string"}, "selector": {"type": "string"},
             "text": {"type": "string"}, "timeout": {"type": "number"}}, ["session_id"]),
    # ---------------- 桌面应用 ----------------
    _schema("desktop_launch", "在云电脑桌面启动应用（内置简称或程序完整路径，Windows 可直接启动任意 EXE）并只截取该应用窗口。",
            {"app": {"type": "string", "description": "应用简称或 EXE 路径"},
             "path": {"type": "string", "description": "任意 EXE 完整路径（可选，优先于 app）"},
             "exe": {"type": "string", "description": "同 path"},
             "args": {"type": "string", "description": "启动参数（可选）"},
             "cwd": {"type": "string", "description": "工作目录（可选）"},
             "title": {"type": "string", "description": "可按窗口标题关键字筛选（可选）"},
             "wait": {"type": "number", "description": "等待窗口出现秒数，默认 10"},
             "window_wait": {"type": "number"}}, []),
    _schema("desktop_screenshot", "截取应用窗口。scope 留空=自动：程序只有一个窗口就只截该窗口，同一程序多个窗口就合成一张全景图；"
            "window=只要当前窗口，all=全部窗口，screen=当前整屏（独立桌面下只有应用）。",
            {"session_id": {"type": "string"}, "scope": {"type": "string"},
             "crop": {"type": "object"}, "trim": {"type": "boolean"}}, []),
    _schema("desktop_click", "在桌面坐标点击。",
            {"session_id": {"type": "string"}, "x": {"type": "integer"}, "y": {"type": "integer"}},
            ["x", "y"]),
    _schema("desktop_type", "向桌面窗口输入文字。",
            {"session_id": {"type": "string"}, "text": {"type": "string"}}, ["text"]),
    _schema("desktop_key", "向桌面窗口按键。",
            {"session_id": {"type": "string"}, "key": {"type": "string"}}, ["key"]),
    _schema("desktop_windows", "列出当前桌面窗口。", {"session_id": {"type": "string"}}, []),
    _schema("desktop_drag", "在应用窗口内拖动/滑动（滚动条、滑块、拖拽排序）。坐标为窗口相对坐标。",
            {"session_id": {"type": "string"}, "x": {"type": "number"}, "y": {"type": "number"},
             "to_x": {"type": "number"}, "to_y": {"type": "number"},
             "duration": {"type": "number"}}, ["session_id", "x", "y", "to_x", "to_y"]),
    _schema("desktop_scroll", "在应用窗口内滚动滚轮（正数向上，负数向下）。",
            {"session_id": {"type": "string"}, "clicks": {"type": "number"},
             "x": {"type": "number"}, "y": {"type": "number"}}, ["session_id"]),
    _schema("desktop_double_click", "在应用窗口内双击（打开文件/进入编辑）。",
            {"session_id": {"type": "string"}, "x": {"type": "number"}, "y": {"type": "number"}},
            ["session_id", "x", "y"]),
    _schema("desktop_key_combo", "在应用窗口内按组合键，如 ctrl+c、ctrl+shift+t、alt+F4。",
            {"session_id": {"type": "string"}, "combo": {"type": "string"}}, ["session_id", "combo"]),
    _schema("desktop_env", "独立桌面开关：create=建一个只有本任务程序的干净桌面并切过去（之后 desktop_launch 都启动在该桌面），"
            "leave=切回默认桌面（收尾必须调用），status=查询当前状态。",
            {"action": {"type": "string"}, "name": {"type": "string"}}, ["action"]),
    _schema("desktop_focus", "聚焦指定窗口（标题或 hwnd）。",
            {"title": {"type": "string"}, "hwnd": {"type": "integer"}, "window_id": {"type": "string"},
             "session_id": {"type": "string"}}, []),
    # ---------------- 验收与交付 ----------------
    _schema("validate_page", "在工具机浏览器打开任务页面做验收：桌面端+手机端截图、控制台错误、资源 404、横向滚动。",
            {"cid": _CID, "manifest": {"type": "array", "items": {"type": "string"}}}, ["cid"]),
    _schema("package_zip", "把任务目录打包成 zip 并推送到用户唯一仓库，返回下载地址。",
            {"cid": _CID,
             "owner": {"type": "string"}, "repo": {"type": "string"},
             "branch": {"type": "string"}, "prefix": {"type": "string"},
             "token": {"type": "string"}, "proxy": {"type": "string"}}, ["cid"]),
    _schema("bind_task", "把任务目录绑定到 GitHub 仓库，之后每 6 分钟自动上传一次。",
            {"cid": _CID, "owner": {"type": "string"}, "repo": {"type": "string"},
             "branch": {"type": "string"}, "prefix": {"type": "string"},
             "token": {"type": "string"}}, ["cid", "owner", "repo", "branch"]),
    _schema("sync_task", "立即同步一次任务目录到 GitHub。", {"cid": _CID}, ["cid"]),
    _schema("task_status", "查询任务的 GitHub 同步状态。", {"cid": _CID}, ["cid"]),
    _schema("unbind_task", "解绑任务并删除工具机本地仓库目录（空闲释放时用）。", {"cid": _CID}, ["cid"]),
    _schema("env_info", "返回工具机系统、架构、磁盘与运行时间等环境信息。", {}, []),
    # ---------------- AI 端口映射 ----------------
    _schema("port_forward_start", "在工具机上启动到香港的公网反向隧道：TCP 用 ssh -R，UDP 用本地 UDP-TCP 桥接。由主站 port_map 工具调用。",
            {"id": {"type": "string", "description": "端口映射 id"},
             "protocol": {"type": "string", "enum": ["tcp", "udp"]},
             "local_port": {"type": "integer", "description": "工具机本地服务端口"},
             "hk_internal_port": {"type": "integer", "description": "香港内部隧道端口（28000-28999）"}},
            ["id", "protocol", "local_port", "hk_internal_port"]),
    _schema("port_forward_stop", "停止并清理指定端口映射在工具机上的反向隧道与 UDP 桥接进程。",
            {"id": {"type": "string", "description": "端口映射 id"}}, ["id"]),
    _schema("task_cleanup", "回收当前任务在工具机上占用的浏览器、桌面应用、后台进程与端口映射（主站释放云电脑或空闲回收时调用）。",
            {}, []),
]


def get_tools():
    """按当前系统返回工具列表；Windows 下把路径、终端与桌面说明改成 Windows 版本。"""
    if os.name != "nt":
        return copy.deepcopy(TOOLS)
    out = copy.deepcopy(TOOLS)
    win_work = r"C:\workspace\neswork"
    for t in out:
        name = t.get("name")
        props = (t.get("inputSchema") or {}).get("properties") or {}
        if name == "exec_command":
            t["description"] = (
                "在 Windows 云电脑的唯一项目工作目录 C:\\workspace\\neswork 执行命令并返回退出码、stdout、stderr。"
                "默认使用 Git Bash（bash 语法，也可以写 C:/workspace/neswork）；传 shell=cmd 或 shell=powershell 可执行 Windows 原生命令。")
            if "cwd" in props:
                props["cwd"]["description"] = "默认 C:\\workspace\\neswork，可填该目录下的子目录"
            if "shell" in props:
                props["shell"]["description"] = "默认 bash=Git Bash；Windows 可改用 cmd 或 powershell；不要使用 apt-get/sudo/systemctl"
        elif name == "desktop_launch":
            t["description"] = (
                "在 Windows 云电脑桌面启动应用：可传内置简称（notepad/paint/calc/explorer/edge/chrome），"
                "也可传 path 启动任意 .exe（例 C:\\workspace\\neswork\\dist\\app.exe）；只截取该应用窗口，不含桌面。")
            if "path" in props:
                props["path"]["description"] = "任意 EXE 的 Windows 完整路径，例如 C:\\workspace\\neswork\\dist\\app.exe"
            if "cwd" in props:
                props["cwd"]["description"] = "启动工作目录，默认 C:\\workspace\\neswork"
        elif name == "desktop_screenshot":
            t["description"] = "截取当前 Windows 应用窗口（只包含应用窗口，不包含桌面）。"
        elif name == "desktop_click":
            t["description"] = "在 Windows 应用窗口内点击，x/y 是窗口内相对截图坐标。"
        elif name.startswith("desktop_"):
            t["description"] = (t.get("description") or "") + "（Windows 窗口内相对坐标）"
        elif name.startswith("fs_"):
            t["description"] = (t.get("description") or "") + "（Windows 下任务目录为 C:\\workspace\\neswork）"
        elif name == "env_info":
            t["description"] = "返回 Windows 云电脑的系统、架构、磁盘与运行时间等环境信息。"
    # 任何工具/参数里残留的 Linux 路径在 Windows 下一律换成原生目录
    repl = {"/root/neswork": "C:\\workspace\\neswork",
            "/root/nesattach": "C:\\workspace\\nesattach",
            "/root/nesbuild": "C:\\workspace\\nesbuild",
            "/root/nesshot": "C:\\workspace\\nesshot"}
    def _fix(obj):
        if isinstance(obj, dict):
            return {k: _fix(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [_fix(v) for v in obj]
        if isinstance(obj, str):
            for a, b in repl.items():
                obj = obj.replace(a, b)
            return obj
        return obj
    out = _fix(out)
    return out


def _to_action(name, args):
    args = dict(args or {})
    if name == "fs_write":
        return "project_write", {"cid": args.get("cid") or "", "files": {
            args.get("path") or "artifact.txt": args.get("content") or ""}}
    if name == "fs_edit":
        return "project_edit", {
            "cid": args.get("cid") or "", "path": args.get("path") or "",
            "old_string": args.get("old_string") or "",
            "new_string": args.get("new_string") or "",
            "replace_all": bool(args.get("replace_all")),
        }
    if name == "validate_page":
        return "validate_preview", {"cid": args.get("cid") or "",
                                    "manifest": args.get("manifest") or []}
    if name == "package_zip":
        return "package_zip", args
    if name == "bind_task":
        return "bind_task", args
    if name == "sync_task":
        return "sync_task", args
    if name == "task_status":
        return "task_status", args
    if name == "unbind_task":
        return "unbind_task", args
    if name in ("fs_list", "fs_read", "fs_delete", "fs_search", "fs_read_all", "fs_manifest"):
        return {"fs_list": "project_list", "fs_read": "project_read",
                "fs_delete": "project_delete", "fs_search": "project_search",
                "fs_read_all": "project_read_all", "fs_manifest": "project_manifest"}[name], args
    return _ACTION.get(name), args


def env_info():
    try:
        total, used, free = 0, 0, 0
        import shutil as _sh
        total, used, free = _sh.disk_usage("/")
    except Exception:
        pass
    return {
        "ok": True,
        "os": "windows" if os.name == "nt" else "linux",
        "platform": platform.platform(),
        "python": platform.python_version(),
        "cwd": os.getcwd(),
        "disk_free_mb": int(free / 1024 / 1024) if free else 0,
        "time": time.time(),
        "worker_id": os.environ.get("AI_WORKER_ID", ""),
    }


def call_tool(name, args, submit):
    """submit(action, params) -> dict；由 agent.py 注入。"""
    if name == "env_info":
        return env_info()
    if name not in _ACTION:
        return {"ok": False, "error": "未知 MCP 工具：%s" % name}
    action, params = _to_action(name, args)
    if not action:
        return {"ok": False, "error": "未知 MCP 工具：%s" % name}
    return submit(action, params)


def _result(obj, is_error=False):
    text = ""
    if isinstance(obj, dict):
        import json
        text = json.dumps(obj, ensure_ascii=False)
        for key in ("content", "stdout", "output", "summary", "error"):
            if obj.get(key):
                text = str(obj[key])
                break
    else:
        text = str(obj)
    return {
        "content": [{"type": "text", "text": text[:200000]}],
        "isError": bool(is_error),
        "structuredContent": obj if isinstance(obj, dict) else {"value": text},
    }


def handle_rpc(msg, submit):
    """处理一条 JSON-RPC 消息，返回响应 dict；通知类消息返回 None。"""
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "Invalid Request"}}
    rid = msg.get("id")
    method = msg.get("method") or ""
    params = msg.get("params") or {}
    if rid is None and method.startswith("notifications/"):
        return None
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": PROTOCOL,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "newera-ai-worker", "version": VERSION},
        }}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": get_tools()}}
    if method == "tools/call":
        name = params.get("name") or ""
        args = params.get("arguments") or {}
        try:
            out = call_tool(name, args, submit)
        except Exception as e:
            out = {"ok": False, "error": ("MCP 工具异常：" + str(e))[:400]}
        ok = bool((out or {}).get("ok", True))
        return {"jsonrpc": "2.0", "id": rid,
                "result": _result(out, is_error=not ok)}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"resources": []}}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"prompts": []}}
    return {"jsonrpc": "2.0", "id": rid,
            "error": {"code": -32601, "message": "Method not found: %s" % method}}
