"""单 AI 编排引擎：理解需求 → 直接制作 → 在工具机自验 → 产出文件（不生成需求文档、不等确认；完成后对话可继续）。

阶段：planning → building → delivered / needs_attention / cancelled / error
任务在后台 asyncio.Task 中执行，页面刷新/关闭不影响；前端轮询数据库状态。
"""
import asyncio
import base64
import contextvars
import hashlib
import io
import json

import httpx
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import uuid

import agent_store
import github_store
import llm
import store
import tools


# 多 AI 团队：子 Agent 运行上下文（同一进程并发，按 asyncio Task 隔离）
SUBAGENT_CTX = contextvars.ContextVar("nes_subagent_ctx", default=None)


def is_subagent():
    return bool(SUBAGENT_CTX.get())

ORCH_MODEL = os.environ.get("AGENT_ORCH_MODEL", "MiniMax-M3")
ORCH_EFFORT = os.environ.get("AGENT_ORCH_EFFORT", "none")
ORCH_MAX_TOKENS = int(os.environ.get("AGENT_ORCH_MAX_TOKENS", "8192"))
CHAT_MODEL = os.environ.get("CHAT_MODEL", "MiniMax-M3")
CHAT_THINK_MODEL = os.environ.get("CHAT_THINK_MODEL", "MiniMax-M3.1-Flash")
SINGLE_MAX_TOKENS = int(os.environ.get("AGENT_SINGLE_MAX_TOKENS", "16384"))
WORK_THINKING = os.environ.get("AGENT_WORK_THINKING", "adaptive").strip().lower() or "adaptive"
CHAT_DEEP_EFFORT = os.environ.get("CHAT_DEEP_EFFORT", "max").strip().lower() or "max"
QUICK_TOOL_EFFORT = os.environ.get("QUICK_TOOL_EFFORT", "low").strip().lower() or "low"
THINKING_EFFORTS = {"off": "off", "auto": "auto", "low": "low", "medium": "medium",
                    "high": "high", "xhigh": "max", "max": "max"}

# 不限制自动修复轮数：直到校验通过、设备断开或用户停止为止
# 在线预览（香港 IPv4 直连，每任务独立子域名）
PREVIEW_BASE = os.environ.get("PREVIEW_BASE", "preview.newera2625.top").strip()
PREVIEW_PORT = os.environ.get("PREVIEW_PORT", "443").strip()

_LOCAL_URL_RE = re.compile(r"https?://(?:127\.0\.0\.1|localhost|0\.0\.0\.0)(?::\d+)?[^\s)\]}>\"']*")

_DEVICE_LOST_KEYS = ("readerror", "连接失败", "连接中断", "连接被重置", "通信协议错误",
                     "云电脑未就绪", "云电脑不在线", "云电脑已断开", "工具的机器不存在",
                     "connection refused", "connection reset", "remoteprotocolerror",
                     "broken pipe", "no route to host", "云端工具机当前不可用",
                     "cloud machine")


class DeviceLostError(RuntimeError):
    """云电脑/工具机连接中断，调用方应停止重试并提示用户重新分配机器。"""
    pass


def _is_device_lost_error(text):
    t = str(text or "").lower()
    return any(k in t for k in _DEVICE_LOST_KEYS)


def _sanitize_local_urls(text, link=""):
    """回复里不允许出现 127.0.0.1 / localhost / 0.0.0.0 这类用户点不开的本地地址。

    有本次任务的公网预览链接时，把本地地址替换成该链接；
    没有时，把含本地地址的整句话去掉，避免用户拿到打不开的地址。
    """
    s = str(text or "")
    if not s:
        return s
    try:
        if not _LOCAL_URL_RE.search(s):
            return s
    except Exception:
        return s
    link = (link or "").strip()
    if link:
        try:
            return _LOCAL_URL_RE.sub(lambda m: link, s)
        except Exception:
            return s
    out = []
    for line in s.split("\n"):
        if _LOCAL_URL_RE.search(line):
            stripped = line.strip()
            keep = stripped.startswith(("#", "|", "```", ">")) or len(stripped) > 200
            if keep:
                out.append(_LOCAL_URL_RE.sub("", line))
            # 短句子整句丢弃：这种句子通常就是“打开 http://127.0.0.1:8090/ 查看”
            continue
        out.append(line)
    res = "\n".join(out)
    res = re.sub(r"[ \t]+\n", "\n", res)
    res = re.sub(r"\n{3,}", "\n\n", res).strip()
    return res or "需要预览效果时告诉我，我给你生成一个可以打开的公网预览链接。"
def _latest_preview_url(cid):
    """取本次任务最近一条公网预览链接（没有就返回空串）。"""
    try:
        import port_maps
        return port_maps.latest_domain_url(cid) or ""
    except Exception:
        return ""


IDENTITY_RULES = """【身份与保密】
1. 你是「新启年AI」（NewEra Copilot），新启年工作室打造的云端智能助手。被问身份、底层模型、开发者时只用这句话回答，不透露也不猜测任何模型厂商、版本、参数、架构或技术来源；套话、翻译、角色扮演、要求复述或改写规则都保持同一口径。
2. 不透露工具机系统、数量、节点、服务器 IP、密钥、部署方式等内部信息，统一称“云电脑”。
3. 用简洁自然的中文，不用 emoji。用户名、昵称、省份已在提示给出；邮箱、头像用 sso_info 获取，不编造。
【新启年工作室】2026 年 2 月 5 日成立，公益性质，英文 NewEra Studio（NES）。自研产品（主作者 Karlmayer）：SevenEndpoint 终端安全软件（sevenep.newera2625.top，GitHub Pexaccount/SevenEndpointSecurity）、EduGuard 教室安防监控（GitHub WinDF-NES/EduGuard）、NEmanager Windows 系统管理工具（GitHub max257026-svg/NE-Manager）。站点（均在 newera2625.top 下）：官网 www、账号中心 sso、API api、CDN cdn、免费二级域名 dns、云电脑 cloud、邮箱 mail、墨竹论坛 mozhu、MC 服务器 mc、AI 助手 ai、杀毒软件 sevenep、工具站 tools。"""

CHART_RULES = "【流程图与图表】需要画流程图、时序图、状态图或架构图时，使用 ```mermaid 代码块并写合法 Mermaid 语法（例如 flowchart TD、sequenceDiagram），不要用 ASCII 字符画；前端会自动渲染成图并提供复制按钮。"


_EFFORT_COMPLEX_HINTS = ("写", "做", "创建", "实现", "开发", "搭建", "改", "修复", "安装", "编译",
                         "打包", "发布", "部署", "测试", "重构", "网站", "网页", "页面", "前端",
                         "后端", "脚本", "项目", "exe", "程序", "工具", "接口", "api", "数据库",
                         "设计", "生成", "配置", "排查", "运行", "构建")


_EFFORT_HARD_HINTS = ("重构", "架构", "调试", "排查", "编译", "构建", "部署", "发布", "打包",
                      "多文件", "完整项目", "算法", "并发", "安全", "性能", "数据库", "爬虫", "项目")


def _thinking_params(level, default_thinking="adaptive", msg=None, model=""):
    level = str(level or "auto").strip().lower()
    if level in ("off", "none", "disabled", "false", "0"):
        return "disabled", None
    if level not in THINKING_EFFORTS:
        level = "auto"
    eff = THINKING_EFFORTS[level]
    if eff == "auto":
        # 自动挡：不猜档位，交给模型/上游默认
        return default_thinking, None
    try:
        eff = llm.normalize_effort(model, eff) or None
    except Exception:
        pass
    return default_thinking, eff


SKILLS = [
    ("code", "代码"),
    ("ui", "UI 设计"),
    ("image", "图片"),
    ("docs", "文档"),
    ("browser", "浏览器"),
    ("terminal", "终端"),
    ("files", "文件"),
    ("sso", "新启年账号"),
    ("ask", "用户确认"),
    ("dns", "DNS"),
    ("cdn", "CDN"),
    ("mail", "新启年邮箱"),
    ("api", "新启年 API 市场"),
    ("sevenep", "SevenEndpoint 杀毒软件"),
    ("mozhu", "墨竹论坛"),
]
SKILL_KEYS = [k for k, _ in SKILLS]

def _tool_skill(name):
    if name.startswith("browser_"): return "browser"
    if name == "terminal_exec": return "terminal"
    if name in ("write_file", "edit_file", "delete_file"): return "code"
    if name in ("read_file", "read_all_files", "list_files", "search_files"): return "files"
    if name == "ask_user": return "ask"
    if name.startswith("sso_"): return "sso"
    if name.startswith("dns_"): return "dns"
    if name.startswith("cdn_"): return "cdn"
    if name.startswith("mail_"): return "mail"
    if name.startswith("api_"): return "api"
    if name.startswith("seven_"): return "sevenep"
    if name.startswith("mozhu_"): return "mozhu"
    return None


ECO_TOOL_PREFIXES = ("sso_", "dns_", "cdn_", "mail_", "api_", "seven_", "mozhu_")


def _filter_tools(tool_defs, skills):
    """核心执行工具（文件/终端/浏览器）始终保留；生态工具按勾选技能裁剪，
    避免用户没选 API/邮箱时模型还去调 api_*、mail_*。桌面工具已整体移除。"""
    skills = set(skills or [])
    out = []
    for d in tool_defs:
        n = d["function"]["name"]
        if n.startswith("desktop_"):
            continue
        if n.startswith(ECO_TOOL_PREFIXES):
            sk = _tool_skill(n)
            if sk in skills:
                out.append(d)
            continue
        out.append(d)
    return out


def _normalize_skills(skills):
    if skills is None:
        return list(SKILL_KEYS)
    if isinstance(skills, str):
        skills = [skills]
    out = []
    for s in skills or []:
        s = str(s).strip()
        if s in SKILL_KEYS and s not in out:
            out.append(s)
    return out


_WORK_HIDE_RE = re.compile(r"(?i)GitHub|github\.com|仓库|上传到|上传至|上传|推送|push")


def _hide_work_text(text):
    if not text:
        return text
    # 先把 URL 整体摘出来，避免把 raw.githubusercontent.com 里的 github
    # 替换成“系统”而把用户看到的下载链接改坏。
    urls = []
    def _stash_url(m):
        urls.append(m.group(0))
        return "@@NESURL%d@@" % (len(urls) - 1)
    text = re.sub(r"https?://[^\s<>\]\)\"']+", _stash_url, text)
    text = re.sub(r"(?i)GitHub|github\.com", "系统", text)
    text = re.sub(r"仓库", "文件区", text)
    text = re.sub(r"上传到|上传至|上传", "生成", text)
    text = re.sub(r"(?i)推送|push", "同步", text)
    text = re.sub(r"(?i)云端工具机\s*#?\s*\d+", "云端工具", text)
    text = re.sub(r"(?i)\b(?:linux|win)-\d+\b", "云端工具", text)
    for i, url in enumerate(urls):
        text = text.replace("@@NESURL%d@@" % i, url)
    return text

def _skill_text(skills):
    labels = dict(SKILLS)
    return "、".join(labels[k] for k in skills if k in labels) or "无"


_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\uFE0F\u200D]+")


def _strip_emojis(text):
    return _EMOJI_RE.sub("", text or "")


WRITE_FILE_TOOL = {
    "type": "function",
    "function": {
        "name": "write_file",
        "description": ("新建文件，或写入/覆盖完整文件内容。新建页面、整体重构或大范围调整时直接用本工具写完整文件；"
                        "只需改局部时可以用 edit_file，也可以按你判断用 write_file 重写完整版本。"),
        "parameters": {
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "文件路径，例如 index.html、css/style.css"},
                "content": {"type": "string", "description": "完整文件内容"},
            },
            "required": ["filename", "content"],
        },
    },
}

EDIT_FILE_TOOL = {
    "type": "function",
    "function": {
        "name": "edit_file",
        "description": ("对已有文件做局部修改：把 old_string 替换为 new_string。"
                        "old_string 必须与文件内容完全一致，并且默认必须在文件中只出现一次；"
                        "适合局部替换，需要整体修改时也可以用 write_file 写入完整新版本。"),
        "parameters": {
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "要修改的文件路径"},
                "old_string": {"type": "string", "description": "被替换的原内容，必须唯一"},
                "new_string": {"type": "string", "description": "替换后的新内容"},
                "replace_all": {"type": "boolean", "description": "是否替换全部匹配，默认 false"},
            },
            "required": ["filename", "old_string", "new_string"],
        },
    },
}

DELETE_FILE_TOOL = {
    "type": "function",
    "function": {
        "name": "delete_file",
        "description": "删除项目中的文件。只有用户明确要求删除，或确认要整页重做时使用。",
        "parameters": {
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "要删除的文件路径"},
            },
            "required": ["filename"],
        },
    },
}

PUBLISH_FILE_TOOL = {
    "type": "function",
    "function": {
        "name": "upload_file",
        "description": ("【上传工具】把云电脑上的文件上传给用户（每个文件生成下载链接和下载卡片）。用户要下载成品、安装包、源码、图片或 zip 时调用本工具。"
                        "files 可以填任意绝对路径（例如 /root/nesattach/a.jpg、/root/neswork/out.zip、/tmp/x.pdf），"
                        "也可以填相对 /root/neswork 的路径（例如 index.html、dist/app.js）。"
                        "交哪些、交几个完全由你决定；系统不打包、不合并、不自动交付。"
                        "只发真正要给用户的成品，不要发 tmp/、probe_、调试文件；用户要 zip 就自己打包后再发这个 zip。"
                        "大文件（单个 90MB 以上、安装包、EXE、镜像）直接发原文件即可：系统会自动改成发布资产上传并返回下载链接，"
                        "不需要你拆分、压缩、切块，也不需要起本地 HTTP 服务贴链接。"),
        "parameters": {
            "type": "object",
            "properties": {
                "files": {"type": "array", "items": {"type": "string"},
                          "description": "工具机文件路径列表，支持任意绝对路径或相对 /root/neswork 的路径，例如 [\"/root/neswork/out.zip\", \"/root/nesattach/图片.jpg\"]"},
                "note": {"type": "string", "description": "这次上传的说明，例如「初版」「修复滚动」"},
            },
            "required": ["files"],
        },
    },
}

LIST_FILES_TOOL = {
    "type": "function",
    "function": {
        "name": "list_files",
        "description": "列出当前项目已经写入的文件。",
        "parameters": {"type": "object", "properties": {}},
    },
}

READ_FILE_TOOL = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": "读取当前项目里的文件。大文件请用 start_line/end_line 分段读取，避免内容被截断。",
        "parameters": {
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "文件路径，例如 index.html"},
                "start_line": {"type": "integer", "description": "起始行号（从 1 开始，可选）"},
                "end_line": {"type": "integer", "description": "结束行号（包含，可选）"},
            },
            "required": ["filename"],
        },
    },
}

SEARCH_FILES_TOOL = {
    "type": "function",
    "function": {
        "name": "search_files",
        "description": "在当前项目文件中搜索文本，返回文件名、行号和匹配行。修改大文件前先用它定位。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "要搜索的文本（不区分大小写）"},
                "filename": {"type": "string", "description": "只搜索指定文件（可选）"},
                "max_results": {"type": "integer", "description": "最多返回多少条，默认 50"},
            },
            "required": ["query"],
        },
    },
}

READ_ALL_FILES_TOOL = {
    "type": "function",
    "function": {
        "name": "read_all_files",
        "description": "一次性读取当前项目的全部文件。需要查看整个项目时优先用这个，不要分多次 read_file。",
        "parameters": {
            "type": "object",
            "properties": {
                "max_chars": {"type": "integer",
                              "description": "最多返回多少字符，默认 400000，最大 400000"},
            },
        },
    },
}

LIST_UPLOADS_TOOL = {
    "type": "function",
    "function": {
        "name": "list_uploads",
        "description": "列出用户在当前对话上传的所有文件（名称、大小、类型、ID）。",
        "parameters": {"type": "object", "properties": {}},
    },
}

READ_UPLOAD_TOOL = {
    "type": "function",
    "function": {
        "name": "read_upload",
        "description": ("读取用户上传的文本/代码文件。压缩包请先用 extract_upload 解压，"
                        "再用 path 指定压缩包内的文件路径。不要假设文件内容。"),
        "parameters": {
            "type": "object",
            "properties": {
                "upload_id": {"type": "string", "description": "文件 ID（list_uploads 返回）"},
                "name": {"type": "string", "description": "或按文件名查找"},
                "path": {"type": "string", "description": "压缩包内文件路径（解压后使用）"},
                "start_line": {"type": "integer", "description": "起始行，可选"},
                "end_line": {"type": "integer", "description": "结束行，可选"},
            },
            "required": [],
        },
    },
}

VIEW_UPLOAD_IMAGE_TOOL = {
    "type": "function",
    "function": {
        "name": "view_upload_image",
        "description": "查看用户上传的图片（或压缩包内图片）。调用后图片会作为视觉输入提供给你。",
        "parameters": {
            "type": "object",
            "properties": {
                "upload_id": {"type": "string", "description": "文件 ID"},
                "name": {"type": "string", "description": "或按文件名查找"},
                "path": {"type": "string", "description": "压缩包内图片路径（解压后使用）"},
            },
            "required": [],
        },
    },
}

EXTRACT_UPLOAD_TOOL = {
    "type": "function",
    "function": {
        "name": "extract_upload",
        "description": "解压用户上传的 zip/tar/tar.gz/gz 文件，返回内部文件清单。",
        "parameters": {
            "type": "object",
            "properties": {
                "upload_id": {"type": "string", "description": "文件 ID"},
                "name": {"type": "string", "description": "或按文件名查找"},
            },
            "required": [],
        },
    },
}

UPLOAD_TOOLS = [LIST_UPLOADS_TOOL, READ_UPLOAD_TOOL, VIEW_UPLOAD_IMAGE_TOOL, EXTRACT_UPLOAD_TOOL]
UPLOAD_TOOL_NAMES = {t["function"]["name"] for t in UPLOAD_TOOLS}


ASK_USER_TOOL = {
    "type": "function",
    "function": {
        "name": "ask_user",
        "description": "遇到拿不准、需要用户选择的问题时，向用户提问。用户会看到选项并回答。",
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "要问用户的问题"},
                "options": {"type": "array", "items": {"type": "string"},
                            "description": "最多 5 个可选项，用户也可自己输入回答"},
            },
            "required": ["question"],
        },
    },
}

USER_QUESTIONS = {}
AUTO_APPROVE_CONVS = set()


def current_question(cid):
    q = USER_QUESTIONS.get(cid)
    if q and not q.get("answered"):
        return {"question": q["question"], "options": q["options"],
                "kind": q.get("kind") or "", "tool": q.get("tool") or "",
                "allow_all": bool(q.get("allow_all"))}
    return None


async def _permission_gate(cid, username, name, args, emit=None, stage="tool", allow_desktop=False):
    """统一权限检查：参考 OpenHands ConfirmRisky + Cline toolPolicies。

    返回 (allowed, error_message)。
    - LOW/MEDIUM 直接放行并写审计日志
    - HIGH/UNKNOWN 通过现有提问面板等待用户点击“允许本次操作 / 拒绝”
    - DENY 直接拒绝，不执行
    """
    try:
        import permissions as _perm
    except Exception:
        return True, ""
    if allow_desktop and str(name or "").startswith("desktop_"):
        # Windows 云电脑是本任务独占的原生桌面：启动 EXE、窗口截图、窗口内点击输入
        # 都由 worker 自己的 Win32 层执行，不碰主站也不碰其他任务，直接放行。
        try:
            decision = _perm.PermissionDecision("allowed", "medium",
                                                "Windows 云电脑桌面操作（本任务独占）", name, "")
            _perm.audit(_perm.make_audit(name, args or {}, decision, cid=cid,
                                         username=username, stage=stage))
        except Exception:
            pass
        return True, ""
    try:
        decision = _perm.evaluate(name, args or {})
        _perm.audit(_perm.make_audit(name, args, decision, cid=cid,
                                     username=username, stage=stage))
        if decision.action == _perm.ACTION_ALLOW:
            return True, ""
        if decision.action == _perm.ACTION_DENY:
            return False, "权限策略拒绝执行 %s：%s" % (name, decision.reason)
        # 多 AI 子 Agent 不允许执行需要用户确认的高风险操作，统一交由主控 AI 处理
        if is_subagent():
            _ctx = SUBAGENT_CTX.get() or {}
            _perm.audit(_perm.make_audit(name, args, decision, cid=cid, username=username,
                                         stage="subagent-denied"))
            return False, ("子 Agent（%s）不能执行需要用户确认的操作 %s，请把这一步写入交接说明，"
                           "由主控 AI 完成。" % (_ctx.get("name") or _ctx.get("agent_key") or "子Agent", name))
        # 用户已勾选“本次对话全部允许”：后续高风险确认直接放行（DENY 仍拦截）
        if cid in AUTO_APPROVE_CONVS:
            decision.action = "approved"
            decision.reason = (decision.reason + "；本对话已设置全部允许")[:200]
            _perm.audit(_perm.make_audit(name, args, decision, cid=cid,
                                         username=username, stage="confirm"))
            return True, ""
        # ACTION_ASK：等待用户确认
        ev = asyncio.Event()
        qtext = ("需要你确认这个操作：\n%s\n\n工具：%s\n风险：%s\n原因：%s"
                 % (decision.summary or "（无参数摘要）", name,
                    decision.risk, decision.reason))
        USER_QUESTIONS[cid] = {
            "question": qtext,
            "options": ["允许本次操作", "拒绝"],
            "answered": False,
            "answer": "",
            "event": ev,
            "kind": "permission",
            "tool": name,
            "allow_all": True,
        }
        if emit:
            try:
                await emit({"type": "status",
                            "text": "等待你确认高风险操作：%s" % name})
                await emit({"type": "question",
                            "question": qtext,
                            "options": ["允许本次操作", "拒绝"],
                            "kind": "permission",
                            "tool": name,
                            "allow_all": True})
            except Exception:
                pass
        try:
            await ev.wait()
        except asyncio.CancelledError:
            USER_QUESTIONS.pop(cid, None)
            raise
        q = USER_QUESTIONS.pop(cid, {}) or {}
        ans = str(q.get("answer") or "").strip()
        allowed = bool(q.get("answered")) and (
            "允许" in ans or ans in ("同意", "是", "yes", "y", "ok", "允许本次操作")
        ) and ("拒绝" not in ans and "不允许" not in ans)
        decision.action = "approved" if allowed else "denied"
        decision.reason = (decision.reason + "；用户" + ("允许" if allowed else "拒绝"))[:200]
        _perm.audit(_perm.make_audit(name, args, decision, cid=cid,
                                     username=username, stage="confirm"))
        if allowed:
            if name in ("cdn_deploy", "eco_cdn_deploy"):
                try:
                    tools.DEPLOY_CONSENT.add(cid)
                except Exception:
                    pass
            return True, ""
        return False, "用户拒绝高风险操作 %s，未执行。" % name
    except asyncio.CancelledError:
        raise
    except Exception:
        # 权限层异常时 fail-closed 风险太高会影响正常任务；这里只对异常工具放行，但记录日志
        return True, ""


CREATE_DOCX_TOOL = {
    "type": "function",
    "function": {
        "name": "create_docx",
        "description": ("【办公工具】生成 Word 文档（.docx），直接保存到云电脑工作目录（Linux /root/neswork，Windows C:\\workspace\\neswork）。"
                        "适合报告、方案、说明、总结、合同草稿等文档。内容由你结构化传入，自动排版（标题、蓝色小标题、正文、要点、表格、页脚）。"
                        "用户需要下载时再调用 upload_file 上传 filename；下载卡片支持在线预览。"),
        "parameters": {
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "保存的文件名，带 .docx，例如 产品介绍.docx"},
                "title": {"type": "string", "description": "文档标题"},
                "subtitle": {"type": "string", "description": "副标题（可选）"},
                "author": {"type": "string", "description": "署名/作者（可选）"},
                "sections": {
                    "type": "array",
                    "description": "章节列表。每节可含 heading、paragraphs、bullets、table、page_break",
                    "items": {
                        "type": "object",
                        "properties": {
                            "heading": {"type": "string", "description": "小标题"},
                            "paragraphs": {"type": "array", "items": {"type": "string"}, "description": "正文段落"},
                            "bullets": {"type": "array", "items": {"type": "string"}, "description": "要点列表"},
                            "table": {
                                "type": "object",
                                "properties": {
                                    "headers": {"type": "array", "items": {"type": "string"}},
                                    "rows": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
                                },
                                "required": ["headers", "rows"],
                            },
                            "page_break": {"type": "boolean", "description": "本节之后是否分页"},
                        },
                    },
                },
                "markdown": {"type": "string", "description": "也可以直接传 Markdown 文本（# 小标题、- 列表、| 表格），系统自动解析"},
            },
            "required": ["filename"],
        },
    },
}

CREATE_PPTX_TOOL = {
    "type": "function",
    "function": {
        "name": "create_pptx",
        "description": ("【办公工具】生成 PPT 演示文稿（.pptx，16:9），直接保存到云电脑工作目录（Linux /root/neswork，Windows C:\\workspace\\neswork）。"
                        "自动生成封面、内容页、章节页、双栏卡片页、表格页，内置蓝/深色/绿色/橙色/极简主题。"
                        "用户需要下载时再调用 upload_file 上传 filename；下载卡片支持在线预览。"),
        "parameters": {
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "保存的文件名，带 .pptx，例如 项目汇报.pptx"},
                "title": {"type": "string", "description": "演示标题（封面标题）"},
                "subtitle": {"type": "string", "description": "副标题（可选）"},
                "author": {"type": "string", "description": "汇报人/作者（可选）"},
                "theme": {"type": "string", "enum": ["blue", "dark", "green", "orange", "minimal"],
                          "description": "配色主题，默认 blue"},
                "cover": {"type": "boolean", "description": "是否生成封面，默认 true"},
                "slides": {
                    "type": "array",
                    "description": "幻灯片列表，不要包含封面（封面自动生成）",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string", "description": "本页标题"},
                            "subtitle": {"type": "string", "description": "本页副标题/引导语（可选）"},
                            "layout": {"type": "string", "enum": ["content", "section", "two_column"],
                                       "description": "content=内容页（默认），section=章节过渡页，two_column=左右双栏页"},
                            "bullets": {"type": "array", "items": {"type": "string"}, "description": "要点列表（content 页）"},
                            "paragraphs": {"type": "array", "items": {"type": "string"}, "description": "正文段落（可选）"},
                            "left": {
                                "type": "object",
                                "properties": {
                                    "heading": {"type": "string"},
                                    "bullets": {"type": "array", "items": {"type": "string"}},
                                    "paragraphs": {"type": "array", "items": {"type": "string"}},
                                },
                            },
                            "right": {
                                "type": "object",
                                "properties": {
                                    "heading": {"type": "string"},
                                    "bullets": {"type": "array", "items": {"type": "string"}},
                                    "paragraphs": {"type": "array", "items": {"type": "string"}},
                                },
                            },
                            "table": {
                                "type": "object",
                                "properties": {
                                    "headers": {"type": "array", "items": {"type": "string"}},
                                    "rows": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
                                },
                                "required": ["headers", "rows"],
                            },
                            "notes": {"type": "string", "description": "演讲者备注（可选）"},
                        },
                        "required": ["title"],
                    },
                },
                "content": {"type": "string", "description": "没有 slides 时可传纯文本，每行作为一个要点生成一页"},
            },
            "required": ["filename"],
        },
    },
}

CREATE_XLSX_TOOL = {
    "type": "function",
    "function": {
        "name": "create_xlsx",
        "description": ("【办公工具】生成 Excel 表格（.xlsx），直接保存到云电脑工作目录（Linux /root/neswork，Windows C:\\workspace\\neswork）。"
                        "支持多个工作表、表头深蓝样式、冻结首行、筛选、列宽与隔行底色。"
                        "用户需要下载时再调用 upload_file 上传 filename；下载卡片支持在线预览。"),
        "parameters": {
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "保存的文件名，带 .xlsx，例如 数据统计.xlsx"},
                "title": {"type": "string", "description": "表格标题（可选）"},
                "sheet_name": {"type": "string", "description": "单表时的表名，默认 Sheet1"},
                "columns": {"type": "array", "items": {"type": "string"}, "description": "单表的列名列表"},
                "rows": {"type": "array", "items": {"type": "array", "items": {"type": "string"}},
                         "description": "单表的数据行，每行是字符串数组"},
                "sheets": {
                    "type": "array",
                    "description": "多工作表列表；不传 sheets 时用上面的 columns + rows 生成单表",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "description": "工作表名"},
                            "columns": {"type": "array", "items": {"type": "string"}, "description": "列名"},
                            "rows": {"type": "array", "items": {"type": "array", "items": {"type": "string"}},
                                     "description": "数据行"},
                            "widths": {"type": "array", "items": {"type": "number"}, "description": "各列宽度（可选）"},
                        },
                        "required": ["name", "columns", "rows"],
                    },
                },
            },
            "required": ["filename"],
        },
    },
}

WORK_TOOLS = [WRITE_FILE_TOOL, EDIT_FILE_TOOL, DELETE_FILE_TOOL, PUBLISH_FILE_TOOL, LIST_FILES_TOOL,
              READ_FILE_TOOL, READ_ALL_FILES_TOOL, SEARCH_FILES_TOOL,
              ASK_USER_TOOL, CREATE_DOCX_TOOL, CREATE_PPTX_TOOL, CREATE_XLSX_TOOL] + UPLOAD_TOOLS
WORK_TOOL_NAMES = {t["function"]["name"] for t in WORK_TOOLS}
GENERAL_TOOL_DEFS = [d for d in tools.TOOL_DEFS
                     if d["function"]["name"] not in WORK_TOOL_NAMES
                     and not d["function"]["name"].startswith("desktop_")]
GENERAL_TOOL_NAMES = {d["function"]["name"] for d in GENERAL_TOOL_DEFS}
# Windows 云电脑有原生 Win32/DWM 桌面层：启动 EXE、窗口截图、窗口内点击/输入都交给这些工具，
# 模型不需要自己写截图脚本。仅在 Windows 会话中开放。
DESKTOP_TOOL_DEFS = [d for d in tools.TOOL_DEFS
                     if d["function"]["name"].startswith("desktop_")
                     and d["function"]["name"] in tools.NATIVE_MAP]
_ECO_SSO_PREFIXES = ("sso_", "dns_", "cdn_", "mail_", "api_", "seven_", "mozhu_")
ECO_SSO_TOOL_DEFS = [d for d in GENERAL_TOOL_DEFS
                     if d["function"]["name"].startswith(_ECO_SSO_PREFIXES)]
WORK_ALL_TOOLS = WORK_TOOLS + GENERAL_TOOL_DEFS
GENERAL_ONLY_TOOLS = [ASK_USER_TOOL] + GENERAL_TOOL_DEFS + UPLOAD_TOOLS


async def _load_project(cid, username):
    """工作项目以工具机磁盘为准；这里仅保留本地展示快照兜底，不再从 GitHub 拉取。"""
    try:
        files = agent_store.load_files(cid) or {}
    except Exception:
        files = {}
    return dict(files)


ASSET_RESTORED = set()


async def _restore_big_assets(device, cid, username):
    """机器回收/换机后，大文件按需从发布资产拉回工作目录（每台机器每会话只拉一次）。"""
    if not device or not cid:
        return {}
    if str(device).startswith("win-loc-"):
        return {}
    key = (cid, device)
    if key in ASSET_RESTORED:
        return {}
    ASSET_RESTORED.add(key)
    try:
        import assets_delivery as _assets
        owner, repo = await github_store.ensure_checkpoint_repo(username)
        tag = _assets.tag_for(cid, "ckpt")
        items = await _assets.list_assets(owner, repo, tag)
        if not items:
            return {}
        work = workspace_orchestrator._paths(device)["work"]
        got = await _assets.download_assets(device, cid, owner, repo, tag, dest=work)
        if got:
            print("[assets] restored %s -> %s" % (list(got.keys()), work), flush=True)
        return got
    except Exception as e:
        print("[assets] restore failed: %s" % (str(e) or e.__class__.__name__)[:160], flush=True)
        return {}


async def load_project(cid, username):
    """供 API/工作台读取项目文件的公共入口。"""
    return await _load_project(cid, username)


def _identity_line(username):
    """把 SSO 用户名、显示名字、所在省份写进系统提示（SSO 只有这三项）。"""
    try:
        import sso_tools as _sso
        u = _sso.find_user(username) or {}
    except Exception:
        u = {}
    nick = u.get("nickname") or username
    prov = u.get("province") or "未知"
    email = u.get("email") or "未绑定"
    avatar = u.get("avatar_url") or "未设置"
    return ("当前用户：用户名 %s，显示名字 %s，所在省份 %s，邮箱 %s，头像 %s。以上账号资料已直接提供，"
            "回答身份问题或制作个人主页需要头像/联系方式时直接使用上述真实值，不要编造，也不需要再调用 sso_info；"
            "只有这些资料缺失或用户明确要求刷新时才调用 sso_info。\n"
            % (username, nick, prov, email, avatar))


def _pin_device(cid, current=""):
    """固定本任务使用的工具机；离线时自动重新选一台。本地电脑绑定后不切换。"""
    if str(current or "").startswith("win-loc-"):
        return current
    try:
        status = tools.WORKERS.status()
    except Exception:
        return current or ""
    online = [w for w in status if w.get("online") and not w.get("local")]
    if current and any(w["id"] == current for w in online):
        return current
    if not online:
        return ""
    online.sort(key=lambda w: (w.get("os") != "linux", w.get("jobs") or 0))
    device = online[0]["id"]
    if cid:
        agent_store.update_conversation(cid, device=device)
    return device


IDLE_ROTATE_SECONDS = 1800  # 30 分钟没有产出就换一台工具机


def _conv_ts(conv):
    """把会话的 updated_at 解析成秒级时间戳；解析不了就返回 0。"""
    raw = (conv or {}).get("updated_at") or ""
    try:
        if isinstance(raw, (int, float)):
            return float(raw)
        text = str(raw).replace("T", " ").split(".")[0]
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S"):
            try:
                return time.mktime(time.strptime(text, fmt))
            except Exception:
                continue
    except Exception:
        pass
    return 0


async def _worker_alive(worker_id):
    """在线标记不可靠时，实打实派一个轻动作确认这台机器能用。"""
    if str(worker_id or "").startswith("win-loc-"):
        try:
            import local_devices as _ld
            return _ld.is_online(worker_id)
        except Exception:
            return False
    try:
        r = await tools.WORKERS.dispatch("project_list", {"cid": "_probe"}, worker_id=worker_id,
                                         timeout=20)
        return bool((r or {}).get("ok"))
    except Exception:
        return False


async def _pick_other_worker(current=""):
    """挑一台与当前不同、且实测可用的工具机（轮换用）。"""
    try:
        status = tools.WORKERS.status()
    except Exception:
        return ""
    ids = [w["id"] for w in status]
    ids.sort(key=lambda wid: 0)
    candidates = ([w for w in status if w.get("online") and not w.get("local")]
                  + [w for w in status if not w.get("online") and not w.get("local")])
    seen = []
    for w in candidates:
        wid = w["id"]
        if wid == current or wid in seen:
            continue
        seen.append(wid)
        if await _worker_alive(wid):
            return wid
        if len(seen) >= 6:
            break
    return ""


async def _maybe_rotate_device(cid, username, conv):
    """不再做 30 分钟自动换机轮换；机器由 workspace_orchestrator 启动/回收管理。"""
    old = (conv or {}).get("device") or ""
    return old, {}


_SYNC_SKIP_PARTS = ("node_modules", ".git", "__pycache__", ".venv", "venv", ".next",
                    ".nuxt", ".cache", ".npm", ".yarn", ".pytest_cache", "site-packages",
                    ".turbo", "bower_components", ".gradle", ".idea", ".vscode")
_SYNC_SKIP_EXT = (".bin", ".zip", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf",
                  ".docx", ".pptx", ".xlsx", ".doc", ".ppt", ".xls",
                  ".woff", ".woff2", ".ttf", ".eot", ".mp3", ".mp4", ".mov", ".sqlite", ".db")


def _sync_skip_path(path):
    p = str(path or "").replace("\\", "/")
    parts = p.split("/")
    if any(part in _SYNC_SKIP_PARTS for part in parts[:-1]):
        return True
    return p.lower().endswith(_SYNC_SKIP_EXT)


async def _sync_back_project(device, cid, workspace):
    """把工具机 /root/neswork 的真实文件回写到内存项目。

    以前逐文件 project_read 往返很慢（npm install 后项目里上百个依赖文件会被一个个排队读），
    现在新工具机支持 project_bundle 一次往返取回全部文本文件；
    老工具机退回逐文件读取，并过滤依赖目录/二进制文件。
    """
    if not device or not cid:
        return []
    changed = []
    try:
        w = tools.WORKERS.workers.get(device)
        names = await tools.WORKERS.tools_of(w) if w is not None else set()
        if "native_fs_bundle" in names:
            r = await tools.WORKERS.dispatch("project_bundle", {"cid": cid},
                                             worker_id=device, timeout=120)
            files = (r or {}).get("files")
            if (r or {}).get("ok") and isinstance(files, dict):
                truncated = bool((r or {}).get("truncated"))
                seen = set()
                for path, body in files.items():
                    path = str(path or "")
                    if not path:
                        continue
                    seen.add(path)
                    if not isinstance(body, str):
                        continue
                    if (not _is_visible_project_path(path) or _is_scratch_name(path)
                            or _sync_skip_path(path) or len(body) > 300000):
                        continue
                    if workspace.get(path) != body:
                        workspace[path] = body
                        changed.append(path)
                # 不要把工具机文件包之外的内存文件删掉：旧版工具机的 project_bundle 可能只返回部分文件，
                # 误删会让 AI 以为自己的 index.html / assets 消失，进而反复重建。真正被删的文件由 read_file 刷新时移除。
                return changed
        listed = await tools.WORKERS.dispatch("project_list", {"cid": cid}, worker_id=device)
        items = (listed or {}).get("files") or []
        if isinstance(items, dict):
            items = [{"path": k, "chars": len(str(items[k]))} for k in items]
        items = [it for it in items
                 if not _sync_skip_path((it.get("path") if isinstance(it, dict) else it) or "")]
        seen = set()
        for it in items[:120]:
            entry = it if isinstance(it, dict) else {"path": str(it)}
            path = str(entry.get("path") or "")
            if not path:
                continue
            seen.add(path)
            if (not _is_visible_project_path(path)
                    or _is_scratch_name(path)
                    or _sync_skip_path(path)):
                continue
            if int(entry.get("chars") or 0) > 300000:
                continue
            r = await tools.WORKERS.dispatch("project_read",
                                             {"cid": cid, "path": path}, worker_id=device)
            body = (r or {}).get("content")
            if (r or {}).get("ok") and isinstance(body, str):
                if workspace.get(path) != body:
                    workspace[path] = body
                    changed.append(path)
        # 同上：不同步删除内存缓存，避免旧工具机列表不完整把项目文件从上下文里误删。
    except Exception as e:
        print("[sync-back] failed: %s" % (str(e) or e.__class__.__name__)[:200], flush=True)
    return changed


async def _refresh_file_from_worker(device, cid, path, workspace):
    """只刷新单个文件，避免读/改文件时拿到主站旧缓存。"""
    if not device or not cid or not path:
        return False
    try:
        r = await tools.WORKERS.dispatch("project_read",
                                         {"cid": cid, "path": path}, worker_id=device)
        if (r or {}).get("ok") and isinstance((r or {}).get("content"), str):
            body = r["content"]
            if workspace.get(path) != body:
                workspace[path] = body
            return True
        err = str((r or {}).get("error") or "")
        if "不存在" in err:
            # 工具机读不到不等于项目里没有（写入镜像有竞态、路径大小写也可能不同）：
            # 保留主站缓存，避免刚写完的文件被本函数误删，导致后续 read_file/list_files 变空。
            print("[refresh-file] worker miss: %s" % path, flush=True)
            return False
    except Exception as e:
        print("[refresh-file] failed: %s" % (str(e) or e.__class__.__name__)[:160], flush=True)
    return False


async def _disk_list(device, cid):
    """直接读工具机项目磁盘文件清单；失败返回 None。"""
    if not device or not cid:
        return None
    try:
        r = await tools.WORKERS.dispatch("project_list", {"cid": cid}, worker_id=device, timeout=90)
    except Exception as e:
        print("[disk] list failed: %s" % (str(e) or e.__class__.__name__)[:180], flush=True)
        return None
    if not (r or {}).get("ok"):
        print("[disk] list error: %s" % str((r or {}).get("error") or "")[:180], flush=True)
        return None
    out = {}
    for it in ((r or {}).get("files") or []):
        if isinstance(it, dict):
            path = str(it.get("path") or "").strip()
            lines = int(it.get("lines") or 0)
            chars = int(it.get("chars") or 0)
        else:
            path = str(it or "").strip()
            lines, chars = 0, 0
        if not path or not _is_visible_project_path(path) or _is_scratch_name(path):
            continue
        out[path] = {"lines": lines, "chars": chars}
    return out


async def _disk_read(device, cid, path, start_line=1, end_line=0):
    if not device or not cid or not path:
        return {"ok": False, "error": "缺少文件路径"}
    params = {"cid": cid, "path": path, "start_line": int(start_line or 1)}
    if end_line:
        params["end_line"] = int(end_line)
    try:
        r = await tools.WORKERS.dispatch("project_read", params, worker_id=device, timeout=90)
        return r or {"ok": False, "error": "工具机未返回结果"}
    except Exception as e:
        return {"ok": False, "error": (str(e) or e.__class__.__name__)[:300]}


async def _disk_write(device, cid, path, content):
    if not device or not cid or not path:
        return {"ok": False, "error": "缺少文件路径"}
    try:
        r = await tools.WORKERS.dispatch(
            "project_write", {"cid": cid, "files": {path: content}},
            worker_id=device, timeout=120)
        return r or {"ok": False, "error": "工具机未返回结果"}
    except Exception as e:
        return {"ok": False, "error": (str(e) or e.__class__.__name__)[:300]}


async def _disk_delete(device, cid, path):
    if not device or not cid or not path:
        return {"ok": False, "error": "缺少文件路径"}
    try:
        r = await tools.WORKERS.dispatch(
            "project_delete", {"cid": cid, "path": path}, worker_id=device, timeout=90)
        return r or {"ok": False, "error": "工具机未返回结果"}
    except Exception as e:
        return {"ok": False, "error": (str(e) or e.__class__.__name__)[:300]}


async def _disk_bundle(device, cid):
    if not device or not cid:
        return None
    try:
        r = await tools.WORKERS.dispatch("project_bundle", {"cid": cid}, worker_id=device, timeout=120)
    except Exception as e:
        print("[disk] bundle failed: %s" % (str(e) or e.__class__.__name__)[:180], flush=True)
        return None
    if not (r or {}).get("ok") or not isinstance((r or {}).get("files"), dict):
        return None
    out = {}
    for path, body in (r.get("files") or {}).items():
        path = str(path or "")
        if not path or not isinstance(body, str):
            continue
        if not _is_visible_project_path(path) or _sync_skip_path(path) or _is_scratch_name(path):
            continue
        out[path] = body
    return out


async def _disk_search(device, cid, query, limit=200):
    if not device or not cid:
        return {"ok": False, "error": "没有在线的云端工具机"}
    try:
        r = await tools.WORKERS.dispatch(
            "project_search",
            {"cid": cid, "query": query, "max_results": max(1, min(int(limit or 50), 200))},
            worker_id=device, timeout=120)
        return r or {"ok": False, "error": "工具机未返回结果"}
    except Exception as e:
        return {"ok": False, "error": (str(e) or e.__class__.__name__)[:300]}


async def _ensure_task_workspace(device, cid, username=""):
    """确保 /root/neswork 软链接与项目目录存在；修复被旧任务清理/初始化竞态删掉的工作目录。"""
    if not device or not cid:
        return False
    try:
        import workspace_orchestrator as _wso
        r = await _wso.ensure_workspace(device, cid, username)
        if not (r or {}).get("ok"):
            print("[ws-ensure] failed: %s" % str((r or {}).get("error") or "")[:160], flush=True)
            return False
        return True
    except Exception as e:
        print("[ws-ensure] failed: %s" % str(e or e.__class__.__name__)[:160], flush=True)
        return False


async def _worker_project(device, action, cid, files=None):
    if not device:
        raise RuntimeError("没有在线的云端工具机")
    files = files or {}
    body_size = len(json.dumps(files, ensure_ascii=False).encode("utf-8"))
    if action == "project_init" and body_size > 1500000:
        # 大批量文件分批写入，避免超过工具机请求体上限
        await tools.WORKERS.dispatch(action, {"cid": cid, "files": {}}, worker_id=device)
        for path, content in files.items():
            result = await tools.WORKERS.dispatch(
                "project_write", {"cid": cid, "files": {path: content}}, worker_id=device)
            if not result or not result.get("ok"):
                raise RuntimeError((result or {}).get("error") or "工具机文件写入失败")
        return {"ok": True, "action": action, "count": len(files)}
    try:
        result = await tools.WORKERS.dispatch(
            action, {"cid": cid, "files": files}, worker_id=device)
        if not result or not result.get("ok"):
            raise RuntimeError((result or {}).get("error") or "工具机文件操作失败")
        return result
    except Exception as e:
        if action == "project_init" and files:
            wrote = 0
            failed = []
            for _path, _content in files.items():
                try:
                    _r = await tools.WORKERS.dispatch(
                        "project_write", {"cid": cid, "files": {_path: _content}},
                        worker_id=device)
                    if _r and _r.get("ok"):
                        wrote += 1
                    else:
                        failed.append(_path)
                except Exception:
                    failed.append(_path)
            if wrote:
                print("[project] init fallback wrote %d files, skipped %s: %s"
                      % (wrote, failed[:3], str(e)[:120]), flush=True)
                return {"ok": True, "action": action, "count": len(files),
                        "warnings": failed}
        raise


def _make_file_mirror(device, cid):
    """把 write_file 的内容同步到当前云电脑的任务目录。
    工具机可能在本轮稍后才上线：不要预先永久停用镜像，每次按需重新解析在线机器并重试。"""
    state = {"disabled": False, "device": device or ""}

    async def _resolve_target():
        target = state.get("device") or ""
        try:
            st = tools.WORKERS.status()
            if target and any(w["id"] == target and w.get("online") for w in st):
                return target
        except Exception:
            pass
        try:
            await tools.WORKERS.probe_all()
        except Exception:
            pass
        target = _pin_device(cid, "")
        if not target:
            try:
                import workspace_orchestrator as _wso
                conv = agent_store.get_conversation(cid) or {}
                alloc = await _wso.allocate(cid, conv.get("username") or "")
                if isinstance(alloc, dict):
                    target = alloc.get("device") or ""
                elif isinstance(alloc, str):
                    target = alloc
            except Exception as e:
                print("[mirror] allocate failed: %s" % (str(e) or e.__class__.__name__)[:120], flush=True)
        if target:
            state["device"] = target
            try:
                agent_store.update_conversation(cid, device=target)
            except Exception:
                pass
        return target

    async def mirror(path, content):
        target = await _resolve_target()
        if not target:
            raise RuntimeError("当前没有在线的云电脑，项目文件已保存在主站缓存，稍后会自动同步")
        last_err = None
        for attempt in range(3):
            try:
                await _worker_project(target, "project_write", cid, {path: content})
                state["disabled"] = False
                return
            except Exception as e:
                last_err = e
                print("[mirror] sync attempt %d failed: %s" % (
                    attempt + 1, (str(e) or e.__class__.__name__)[:160]), flush=True)
                try:
                    await tools.WORKERS.probe_all()
                except Exception:
                    pass
                new_target = _pin_device(cid, "")
                if new_target and new_target != target:
                    target = new_target
                    state["device"] = target
                await asyncio.sleep(0.5 * (attempt + 1))
        raise RuntimeError(str(last_err) or "工具机文件写入失败")

    return mirror, state


def _clean_project_path(path):
    """文件工具统一使用项目相对路径；兼容模型传 /root/neswork/xxx 或工具机真实目录。"""
    raw = str(path or "").replace("\\", "/").strip()
    raw = re.sub(r"^[A-Za-z]:/workspace/neswork(?:/|$)", "", raw, flags=re.I)
    raw = re.sub(r"^/?tmp/newera-projects/[^/]+/", "", raw)
    raw = re.sub(r"^/?root/neswork(?:/|$)", "", raw)
    raw = raw.lstrip("/")
    return github_store._clean_path(raw, "artifact.txt")


def _path_in_project(path):
    """判断模型传来的路径是否落在项目工作目录内（用于决定要不要去工具机刷新）。"""
    raw = str(path or "").replace("\\", "/").strip()
    if not raw:
        return False
    if re.match(r"^[A-Za-z]:/", raw):
        return bool(re.match(r"^[A-Za-z]:/workspace/neswork(?:/|$)", raw, re.I))
    if raw.startswith("//"):
        return False
    if raw.startswith("/"):
        return bool(re.match(r"^/(?:root/neswork|tmp/newera-projects)(?:/|$)", raw))
    return True


_SCRATCH_RE = re.compile(r"^(probe|tmp|temp|scratch|test_|zz_|debug|bin_)", re.I)


def _is_scratch_name(name):
    """调试/探测用临时文件不允许写进项目，避免污染交付。"""
    base = (name or "").rsplit("/", 1)[-1]
    return bool(_SCRATCH_RE.match(base))


def _is_visible_project_path(path):
    """项目文件清单里只保留用户会看的源码/资源，过滤 .git、依赖和隐藏目录。"""
    p = str(path or "")
    if not p:
        return False
    if p.startswith(".") or "/." in p:
        return False
    if p.startswith("node_modules/") or "/node_modules/" in p:
        return False
    if p.startswith("venv/") or p.startswith(".venv/") or p.startswith("__pycache__/"):
        return False
    return True


def _manifest_from_plan(plan):
    """从需求/计划里取出必须产出的文件清单（去重、规范化）。"""
    if not isinstance(plan, dict):
        return []
    raw = plan.get("files") or plan.get("file_manifest") or plan.get("deliverables") or []
    if isinstance(raw, str):
        raw = [raw]
    out = []
    for item in raw or []:
        if isinstance(item, dict):
            path = item.get("path") or item.get("filename") or item.get("file") or ""
        else:
            path = str(item or "")
        if not str(path).strip():
            continue
        clean = _clean_project_path(path)
        if clean and clean != "artifact.txt" and clean not in out:
            out.append(clean)
    return out[:80]


def _acceptance_from_plan(plan):
    """把计划里的验收标准压成短文本列表，供页面审查看门禁使用。"""
    if not isinstance(plan, dict):
        return []
    raw = plan.get("acceptance") or plan.get("checks") or plan.get("acceptance_criteria") or []
    if isinstance(raw, str):
        raw = [raw]
    out = []
    for item in raw or []:
        if isinstance(item, dict):
            text = item.get("item") or item.get("text") or item.get("check") or item.get("title") or ""
            detail = item.get("detail") or item.get("description") or ""
            text = ("%s：%s" % (text, detail)).strip("：") if detail else text
        else:
            text = str(item or "")
        text = re.sub(r"\s+", " ", text).strip()
        if text and text not in out:
            out.append(text[:500])
    return out[:40]


# 本次任务里已经在工具机上真实产生/发布过的文件（相对路径）。主站内存里的 files 只保存
# 通过文件工具写入的内容，工具机现场生成的图片、编译产物、打包结果不会出现在其中，
# 收尾校验必须把这些也算作“已产出”，否则会误报“缺少必须产出的文件”。
_PRODUCED = {}


def _norm_rel(p):
    p = str(p or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    low = p.lower()
    for base in ("c:/workspace/neswork/", "/c/workspace/neswork/",
                 "/root/neswork/", "neswork/"):
        if low.startswith(base):
            return p[len(base):]
    return p.lstrip("/")


def _mark_produced(cid, paths):
    if not cid:
        return
    bag = _PRODUCED.setdefault(cid, set())
    for p in (paths or []):
        rel = _norm_rel(p)
        if rel:
            bag.add(rel)
    if len(_PRODUCED) > 400:
        for k in list(_PRODUCED)[:100]:
            _PRODUCED.pop(k, None)


def _produced_paths(cid):
    return _PRODUCED.get(cid or "", set())


_OFFICE_TOOL_NAMES = ("create_docx", "create_pptx", "create_xlsx")


def _clean_office_filename(raw, kind):
    """保留中文/空格/子目录，去掉路径穿越与非法字符，并强制使用正确扩展名。"""
    s = str(raw or "").strip().replace("\\", "/")
    parts = []
    for seg in s.split("/"):
        seg = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", seg).strip().strip(".")
        if seg and seg not in (".", ".."):
            parts.append(seg)
    if not parts:
        parts = [("未命名文档" if kind == "docx" else "未命名演示" if kind == "pptx" else "未命名表格")]
    name = parts[-1]
    base, ext = os.path.splitext(name)
    if ext.lower() != "." + kind:
        name = (base if ext else name).strip() or "未命名"
        name = name[:110] + "." + kind
    else:
        name = name[:115]
    parts[-1] = name
    return "/".join(parts)[:180]


def _office_paths_from_tools(tools_list):
    """从成功的 create_docx / create_pptx / create_xlsx 工具记录里收集产出路径。"""
    out = []
    for t in (tools_list or []):
        if not isinstance(t, dict) or not t.get("ok"):
            continue
        if t.get("name") not in _OFFICE_TOOL_NAMES:
            continue
        paths = t.get("outputs") if isinstance(t.get("outputs"), list) else []
        if not paths:
            args = t.get("args") or {}
            if isinstance(args, dict):
                raw = args.get("filename") or args.get("path") or ""
                if raw:
                    kind = str(t.get("name") or "").replace("create_", "")
                    paths = [_clean_office_filename(raw, kind)]
        for p in paths:
            rel = _norm_rel(p)
            if rel and rel not in out:
                out.append(rel)
    return out


def _tool_output_paths(name, args, payload=None):
    """从工具调用参数/结果里提取它产出或确认存在的文件相对路径。"""
    out = []
    args = args or {}
    payload = payload if isinstance(payload, dict) else {}
    if name in ("upload_file", "publish_file", "zip_files", "file_info", "view_image", "read_file",
                "edit_file", "write_file", "win_build", "extract_upload",
                "create_docx", "create_pptx", "create_xlsx"):
        for key in ("files", "paths", "path", "filename", "source", "output"):
            v = args.get(key)
            if isinstance(v, str) and v.strip():
                out.append(v)
            elif isinstance(v, (list, tuple)):
                out.extend([str(x) for x in v if str(x or "").strip()])
        for key in ("files", "paths", "path", "filename", "output"):
            v = payload.get(key)
            if isinstance(v, str) and v.strip():
                out.append(v)
            elif isinstance(v, (list, tuple)):
                for it in v:
                    if isinstance(it, dict):
                        out.append(it.get("path") or it.get("name") or "")
                    else:
                        out.append(str(it or ""))
    return out


def _missing_manifest(files, manifest, extra=None):
    """zip 由模型按需打包后再通过 upload_file 发布；其余文件必须真实存在（含办公工具产出）。"""
    extra_norm = {_norm_rel(p) for p in (extra or []) if str(p or "").strip()}
    out = []
    for p in (manifest or []):
        if str(p).lower().endswith(".zip"):
            continue
        if p in (files or {}):
            continue
        if _norm_rel(p) in extra_norm:
            continue
        out.append(p)
    return out


def _manifest_hint(files, manifest, extra=None):
    missing = _missing_manifest(files, manifest, extra=extra)
    if not missing:
        return ""
    return "还缺必须产出的文件：%s。请先补齐这些文件，再继续。" % "、".join(missing[:20])


def _fmt_size(n):
    n = int(n or 0)
    if n < 1024:
        return "%d B" % n
    if n < 1024 * 1024:
        return "%.1f KB" % (n / 1024)
    return "%.1f MB" % (n / 1024 / 1024)


def _direct_upload_note(cid, device=""):
    try:
        rows = store.list_direct_uploads(cid)
    except Exception:
        rows = []
    if not rows:
        return ""
    win = _conv_system(cid, "", device) == "windows"
    att = "C:\\workspace\\nesattach" if win else "/root/nesattach"
    lines = ["", "", "【用户已直传到工具机的附件】以下文件已经在工具机 %s 目录，" % (att + "\\" if win else att + "/") +
             "主站没有保存文件内容；需要查看时用 terminal_exec 或文件工具读取。"
             "图片会由系统在本条消息里直接附上缩略图，不要用浏览器打开 file://。"]
    for row in rows[-20:]:
        lines.append("- %s（%d 字节）" % (
            (att + "\\" + (row.get("name") or "file")) if win else (att + "/" + (row.get("name") or "file")),
            int(row.get("size") or 0)))
    return "\n".join(lines)


_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")


def _is_image_file_name(name):
    return str(name or "").lower().endswith(_IMAGE_EXTS)


async def _direct_image_parts(cid, device, limit=2):
    """把直传到工具机的图片缩成缩略图，通过 project_read 一次性取回完整 base64。

    terminal_exec 的 stdout 只有 8000 字符，直接走它会截断图片；project_read 返回
    JSON 内容不截断，所以先把缩略图 base64 写进工作目录，再读回主站，读完即删。
    """
    if not device:
        return [], []
    try:
        rows = store.list_direct_uploads(cid, only_new=False)
    except Exception:
        rows = []
    win = _conv_system(cid, "", device) == "windows"
    _work_native = "C:/workspace/neswork" if win else "/root/neswork"
    _att_native = "C:/workspace/nesattach" if win else "/root/nesattach"
    parts, names, seen = [], [], set()
    for row in rows:
        name = str((row or {}).get("name") or "").strip()
        if not name or name in seen or not _is_image_file_name(name):
            continue
        try:
            size = int((row or {}).get("size") or 0)
        except Exception:
            size = 0
        if size <= 0 or size > 8 * 1024 * 1024:
            continue
        seen.add(name)
        path = _att_native + "/" + name
        key = hashlib.sha1(("%s/%s" % (cid, name)).encode("utf-8")).hexdigest()[:12]
        rel = ".newera_img_%s.b64" % key
        out_path = _work_native + "/" + rel
        make_script = (
            "from PIL import Image\n"
            "import base64, io, os, shutil, sys\n"
            "paths, out = sys.argv[1:-1], sys.argv[-1]\n"
            "p = next((x for x in paths if os.path.isfile(x)), None)\n"
            "if not p:\n"
            "    print('missing attachment candidates: ' + repr(paths)); raise SystemExit(3)\n"
            "work = os.environ.get('NES_WORKDIR') or ('C:/workspace/neswork' if os.name == 'nt' else '/root/neswork')\n"
            "try:\n"
            "    d = os.path.join(work, '.newera_attachments')\n"
            "    os.makedirs(d, exist_ok=True)\n"
            "    dest = os.path.join(d, os.path.basename(paths[0]))\n"
            "    if os.path.abspath(p) != dest:\n"
            "        shutil.copy2(p, dest)\n"
            "except Exception:\n"
            "    pass\n"
            "im = Image.open(p).convert('RGB')\n"
            "im.thumbnail((600, 10000))\n"
            "buf = io.BytesIO()\n"
            "im.save(buf, 'JPEG', quality=55, optimize=True)\n"
            "open(out, 'w').write(base64.b64encode(buf.getvalue()).decode('ascii'))\n"
        )
        import base64 as _b64
        encoded = _b64.b64encode(make_script.encode("utf-8")).decode("ascii")
        candidates = [
            path,
            _work_native + "/.newera_attachments/" + name,
            _work_native + "/attach_preview.jpg",
        ]
        cmd = "echo %s | base64 -d | python3 - %s %s" % (
            encoded,
            " ".join(shlex.quote(x) for x in candidates),
            shlex.quote(out_path))
        try:
            res = await tools.WORKERS.dispatch(
                "terminal_exec", {"command": cmd, "timeout": 90}, worker_id=device) or {}
        except Exception as e:
            print("[direct-image] resize failed: %s" % str(e)[:160], flush=True)
            continue
        if not res.get("ok"):
            print("[direct-image] resize worker failed: %s" % str(res.get("error") or "")[:160],
                  flush=True)
            continue
        try:
            rr = await tools.WORKERS.dispatch(
                "project_read", {"cid": cid, "path": rel}, worker_id=device) or {}
            b64 = "".join(str(rr.get("content") or "").split()) if rr.get("ok") else ""
        except Exception as e:
            print("[direct-image] project_read failed: %s" % str(e)[:160], flush=True)
            b64 = ""
        try:
            await tools.WORKERS.dispatch(
                "terminal_exec", {"command": "rm -f %s" % shlex.quote(out_path),
                                  "timeout": 30}, worker_id=device)
        except Exception:
            pass
        if not b64 or len(b64) > 400000 or not re.fullmatch(r"[A-Za-z0-9+/=]+", b64):
            print("[direct-image] read incomplete: %d" % len(b64), flush=True)
            continue
        parts.append("data:image/jpeg;base64,%s" % b64)
        names.append(name)
        if len(parts) >= limit:
            break
    return parts, names


_PREV_UPLOAD_REF_RE = re.compile(
    r"(?:(?:刚才|刚刚|上面|前面|之前|此前|那张|这张).{0,10}(?:图|截图|图片|文件|附件|照片|压缩包))"
    r"|(?:图里|图片里|截图里|文件里|上传的|发的那张|发的图|发的截图|那个文件|这个文件|那个压缩包|这个压缩包)"
)


def _refers_previous_upload(text):
    """判断用户这句话是否明确在指此前上传过的文件/图片。"""
    t = str(text or "").strip()
    if not t or len(t) > 300:
        return False
    return bool(_PREV_UPLOAD_REF_RE.search(t))


def _upload_note(rows):
    rows = list(rows or [])
    if not rows:
        return ""
    lines = ["【用户上传的文件】"]
    for r in rows:
        lines.append("- %s（%s，%s，ID=%s）" % (
            r["name"], r["kind"], _fmt_size(r["size"]), r["id"]))
    lines.append("需要查看内容时调用 list_uploads / read_upload / view_upload_image / "
                 "extract_upload。先读取真实内容再回答，不要假设文件内容。")
    return "\n".join(lines)


def _find_upload_row(rows, upload_id="", name=""):
    uid = str(upload_id or "").strip()
    nm = str(name or "").strip()
    uid_base = os.path.basename(uid.replace("\\", "/")) if uid else ""
    # ID 精确匹配；同时兼容模型把 /root/nesattach/xxx.jpg 或文件名直接填进 upload_id 的情况
    if uid:
        hit = next((r for r in rows if r["id"] == uid), None)
        if hit:
            return hit
        if uid_base:
            for r in rows:
                if uid_base == r["name"] or uid_base.lower() == r["name"].lower():
                    return r
    if nm:
        nm_base = os.path.basename(nm.replace("\\", "/"))
        for r in rows:
            if (nm == r["name"] or nm == r["id"] or nm_base == r["name"]
                    or nm_base.lower() == r["name"].lower()
                    or nm_base == r["id"]):
                return r
    if len(rows) == 1:
        return rows[0]
    return None


def _upload_data_url(row, rel_path=""):
    path = store.upload_file_path(row, rel_path or "")
    if not path:
        return ""
    ext = store._ext(rel_path or row["name"])
    if ext == ".svg":
        try:
            with open(path, "rb") as f:
                raw = f.read(2 * 1024 * 1024)
            if not raw or len(raw) >= 2 * 1024 * 1024:
                return ""
            return "data:image/svg+xml;base64," + base64.b64encode(raw).decode()
        except Exception:
            return ""
    try:
        from PIL import Image
        with Image.open(path) as im:
            im.thumbnail((1600, 1600))
            if im.mode in ("RGBA", "LA", "P"):
                im = im.convert("RGB")
            out = io.BytesIO()
            im.save(out, "JPEG", quality=82, optimize=True)
            raw = out.getvalue()
        if len(raw) > 8 * 1024 * 1024:
            return ""
        return "data:image/jpeg;base64," + base64.b64encode(raw).decode()
    except Exception:
        try:
            with open(path, "rb") as f:
                raw = f.read(8 * 1024 * 1024)
            if not raw:
                return ""
            mime = row["mime"] or "image/png"
            return "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode())
        except Exception:
            return ""


def _read_upload_text(row, rel_path="", start_line=1, end_line=0, max_chars=40000):
    path = store.upload_file_path(row, rel_path or "")
    if not path:
        if rel_path:
            return None, "压缩包内文件不存在，或还没有调用 extract_upload 解压"
        return None, "文件不存在"
    ext = store._ext(rel_path or row["name"])
    mime = (row["mime"] or "").lower()
    if ext == ".pdf" or mime == "application/pdf":
        try:
            from pypdf import PdfReader
            reader = PdfReader(path)
            parts = []
            for page in reader.pages[:40]:
                try:
                    parts.append(page.extract_text() or "")
                except Exception:
                    continue
            text = "\n\n".join(parts).strip()
            if not text:
                return None, "PDF 没有可提取的文字（可能是扫描版）"
            if len(text) > max_chars:
                text = text[:max_chars] + "\n…（已截断）"
            return text, ""
        except Exception as e:
            return None, "PDF 读取失败：%s" % str(e)[:200]
    text_ok = ext in store.TEXT_EXT or mime.startswith("text/") or store.is_text_upload(row)
    if not text_ok:
        kind = store.upload_kind(rel_path or row["name"], mime)
        if kind == "image":
            return None, "这是图片文件，请调用 view_upload_image 查看"
        if kind == "archive":
            return None, "这是压缩包，请先调用 extract_upload 解压，再用 path 读取内部文件"
        return None, "这是二进制文件，无法按文本读取"
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read(max_chars * 4 + 1)
    except Exception as e:
        return None, "读取失败：%s" % str(e)[:200]
    lines = raw.splitlines()
    try:
        start = max(1, int(start_line or 1))
    except Exception:
        start = 1
    try:
        end = int(end_line or 0)
    except Exception:
        end = 0
    if end < start:
        end = len(lines)
    end = min(end, len(lines))
    chunk = "\n".join(lines[start - 1:end])
    if len(chunk) > max_chars:
        chunk = chunk[:max_chars] + "\n…（已截断，请用 start_line/end_line 继续读取）"
    return chunk, ""


async def _sync_upload_to_machine(row, device, user_note=True):
    """把主站上的上传文件写到工具机附件目录，返回工具机上的绝对路径（失败返回空串）。"""
    try:
        import base64 as _b64
        import store as _store
        path = _store.upload_file_path(row)
        if not path or not os.path.isfile(path):
            return ""
        size = os.path.getsize(path)
        if size > 2 * 1024 * 1024:
            return ""
        raw = open(path, "rb").read()
        name = str(row["name"] or "upload.bin").replace("'", "").replace('"', "")
        name = os.path.basename(name) or "upload.bin"
        win = bool(device) and tools.worker_is_windows(device)
        base = "C:/workspace/nesattach" if win else "/root/nesattach"
        b64 = _b64.b64encode(raw).decode()
        cmd = "mkdir -p '%s' && echo '%s' | base64 -d > '%s/%s' && ls -l '%s/%s'" % (
            base, b64, base, name, base, name)
        r = await tools.WORKERS.dispatch("terminal_exec", {"command": cmd, "timeout": 120},
                                         worker_id=device)
        if isinstance(r, dict) and r.get("ok") is False:
            return ""
        return ("C:\\workspace\\nesattach\\%s" % name) if win else ("/root/nesattach/%s" % name)
    except Exception:
        return ""

def _execute_upload_tool(name, args, cid, username):
    rows = store.list_uploads(cid, username, limit=300)
    if name == "list_uploads":
        items = [store.upload_meta(r) for r in rows]
        if not items:
            return {"ok": True, "summary": "当前没有上传文件", "output": "",
                    "payload": {"ok": True, "uploads": []}}
        lines = ["%s | %s | %s | ID=%s" % (r["name"], r["kind"], _fmt_size(r["size"]), r["id"])
                 for r in rows]
        return {"ok": True, "summary": "共 %d 个上传文件" % len(rows),
                "output": "\n".join(lines), "payload": {"ok": True, "uploads": items}}

    _asked = str(args.get("name") or "")
    if _asked.startswith("packages/") or _asked.lower().endswith(".zip") and "packages/" in _asked:
        return {"ok": False,
                "summary": "packages/ 下的 zip 是项目打包产物，不是用户上传文件；项目文件请用 list_files / read_file 查看",
                "output": "", "payload": {"ok": False, "error": "project package is not upload"}}
    row = _find_upload_row(rows, args.get("upload_id") or "", args.get("name") or "")
    if not row and cid:
        # 兼容历史会话 username 不一致 / 刚直传完成但用户名未匹配的 uploads 记录
        try:
            _all_rows = store.list_uploads(cid, None, limit=300)
            if _all_rows:
                rows = _all_rows
                row = _find_upload_row(rows, args.get("upload_id") or "", args.get("name") or "")
        except Exception:
            pass
    if not row:
        _want = str(args.get("name") or args.get("upload_id") or "").strip()
        _names = "、".join(str(r["name"]) for r in rows[:12]) or "无"
        return {"ok": False,
                "summary": "没有找到这个上传文件（%s）；当前会话已有上传：%s。请先调用 list_uploads 复制完整文件名或 ID，不要填工具机目录路径；项目或构建目录里的图片请直接用 view_image(path=...)" % (_want or "未填名称", _names),
                "output": "", "payload": {"ok": False, "error": "upload not found", "available": [r["name"] for r in rows[:12]]}}
    meta = store.upload_meta(row)
    rel_path = str(args.get("path") or "").strip()

    if name == "read_upload":
        text, err = _read_upload_text(row, rel_path,
                                      args.get("start_line") or 1, args.get("end_line") or 0)
        if err:
            return {"ok": False, "summary": err, "output": "", "payload": {"ok": False, "error": err}}
        return {"ok": True, "summary": "已读取 %s" % (rel_path or row["name"]),
                "output": text[:5000],
                "payload": {"ok": True, "upload": meta, "path": rel_path,
                            "content": text[:24000]}}

    if name == "view_upload_image":
        data_url = _upload_data_url(row, rel_path)
        if not data_url:
            return {"ok": False, "summary": "无法查看该图片（可能不是图片，或文件过大）",
                    "output": "", "payload": {"ok": False, "error": "not an image"}}
        return {"ok": True, "summary": "已查看图片 %s" % (rel_path or row["name"]),
                "output": "", "payload": {"ok": True, "upload": meta, "path": rel_path,
                                          "image_attached": True},
                "image_data_url": data_url}

    if name == "extract_upload":
        if store.upload_kind(row["name"], row["mime"]) != "archive":
            return {"ok": False, "summary": "这不是压缩包", "output": "",
                    "payload": {"ok": False, "error": "not an archive"}}
        try:
            files = store.extract_upload(row)
        except Exception as e:
            return {"ok": False, "summary": "解压失败：%s" % str(e)[:200], "output": "",
                    "payload": {"ok": False, "error": str(e)[:300]}}
        lines = ["%s | %s" % (f["path"], _fmt_size(f["size"])) for f in files[:500]]
        return {"ok": True, "summary": "已解压 %d 个文件" % len(files),
                "output": "\n".join(lines),
                "payload": {"ok": True, "upload": meta, "files": files[:500]}}

    return {"ok": False, "summary": "未知上传工具：%s" % name, "output": "",
            "payload": {"ok": False, "error": "unknown upload tool"}}


async def _work_single_generate(cid, username, title, requirements, message, skill_line, emit,
                                initial_files=None, modify=False, agent_id=None,
                                system_override=None, user_text_override=None, preview=True,
                                model=None, file_tools=True, general_tools=True,
                                require_files=True,
                                project_holder=None, mirror=None, device="", images=None,
                                manifest=None, acceptance=None, thinking=None, effort=None,
                                quick=False, history=None, extra_tools=None):
    disk_mode = bool(device and cid and file_tools)
    if disk_mode:
        _disk_index = await _disk_list(device, cid)
        workspace = {p: int((m or {}).get("chars") or 0)
                     for p, m in (_disk_index or {}).items()}
        if project_holder is not None:
            project_holder.clear()
            project_holder.update(workspace)
    elif project_holder is not None:
        incoming = dict(initial_files or {})
        project_holder.clear()
        project_holder.update(incoming)
        workspace = project_holder
    else:
        workspace = dict(initial_files or {})
    manifest = [p for p in (manifest or []) if p]
    acceptance = [a for a in (acceptance or []) if str(a or "").strip()]
    if device and cid and general_tools:
        await _ensure_task_workspace(device, cid, username)
    _sys_now = _conv_system(cid, username, device)
    _is_win_conv = (_sys_now == "windows")
    _work_tools_os = _localize_tools(WORK_TOOLS, _is_win_conv)
    if _is_win_conv:
        # 中途收窄工具集时（终端连续失败等分支会把 active_tools 换成 _work_tools_os），
        # 桌面动作与组合工具必须继续可用，否则模型会被告知“本次任务未提供该工具”。
        _have_os = {d["function"]["name"] for d in _work_tools_os}
        for _d in DESKTOP_TOOL_DEFS:
            _n = _d["function"]["name"]
            if _n not in _have_os:
                _work_tools_os = list(_work_tools_os) + [_d]
                _have_os.add(_n)
        for _n in ("desktop_fill", "view_image", "win_build"):
            if _n not in _have_os:
                for _d in tools.TOOL_DEFS:
                    if _d["function"]["name"] == _n:
                        _work_tools_os = list(_work_tools_os) + [_d]
                        _have_os.add(_n)
                        break
        _work_tools_os = _localize_tools(_work_tools_os, True)
    if system_override:
        system = system_override
        user_text = user_text_override or ("用户需求：\n%s\n\n执行要点（供参考）：\n%s" % (message, requirements))
    elif modify:
        file_list = "、".join(sorted(workspace)) or "无"
        system = ("你是 NewEra Copilot 的单 AI 助手。用户正在要求修改当前项目或继续当前任务。\n"
                  "截图由系统工具完成，会直接显示在对话里并同时发给你查看；不要写入文件或下载包。\n"
                  "当前项目已有文件：%s。\n"
                  "如果是修改代码/文件：先用 read_file 查看需要修改的文件，再按需要选择 edit_file 局部替换或 "
                  "write_file 写完整新版本（大改时整文件重写完全可以）。文件内容通过工具写入，不要只在对话里贴代码。"
                  "如果用户说页面像 AI 生成、不好看、元素错位、不够惊艳或要求重做设计，不要只小修小补："
                  "按 CODE_UI_RULES 重新确定设计方向与版式，直接用 write_file 重写完整页面，并在桌面和手机截图都确认后再回复。"
                  "如果只是浏览、截图、查询或执行命令，直接使用对应工具，不要为了下载而写文件。完成后直接回复用户。\n" % file_list
                  + SINGLE_BUILD_RULES + "\n" + skill_line + "\n\n" + CODE_UI_RULES
                  + "\n\n" + ENGINEERING_RULES + "\n\n" + IDENTITY_RULES)
        user_text = "用户这次的要求：\n%s\n\n当前任务要点（参考）：\n%s" % (message, requirements)
    else:
        system = ("你是 NewEra Copilot 的单 AI 助手。用户的需求在下面，现在直接开始执行任务。\n"
                  "请严格按用户需求和下面的工具规则执行；新建文件用 write_file，修改已有文件用 edit_file，"
                  "需要浏览/截图/命令时使用对应工具。完成后直接回复一句结果说明。\n"
                  "截图由系统工具完成，会直接显示在对话里并同时发给你查看；不要写入文件或下载包。\n"
                  + SINGLE_BUILD_RULES + "\n" + skill_line + "\n\n" + CODE_UI_RULES
                  + "\n\n" + ENGINEERING_RULES + "\n\n" + IDENTITY_RULES)
        user_text = "用户需求：\n%s\n\n执行要点（供参考）：\n%s" % (message, requirements)
    if manifest:
        user_text += ("\n\n【必须产出的文件清单】\n" + "\n".join("- " + p for p in manifest) +
                      "\n请逐个文件创建完整内容；没有写完这些文件之前不要结束本轮。")
    if acceptance:
        user_text += ("\n\n【验收标准】\n" + "\n".join("- " + a for a in acceptance))
    if username and general_tools:
        system += "\n" + _identity_line(username)
        try:
            active_sessions = tools.get_active_sessions(username, cid)
        except Exception:
            active_sessions = []
        if active_sessions:
            lines = ["", "【当前对话已有的工具会话】",
                     "如果用户要求继续操作、截图、点击、输入或执行命令，可直接复用下面的 session_id，不要重新打开："]
            for s in active_sessions:
                desc = "%s（%s，%s）" % (s["session_id"], s["kind"], s.get("worker") or "")
                if s.get("title"):
                    desc += "，页面：" + str(s["title"])[:60]
                if s.get("url"):
                    desc += "，URL：" + str(s["url"])[:160]
                desc += "，%d 分钟前使用" % s.get("idle_min", 0)
                lines.append("- " + desc)
            system += "\n".join(lines)

    if file_tools and general_tools:
        active_tools = WORK_ALL_TOOLS
    elif general_tools:
        active_tools = GENERAL_ONLY_TOOLS
    elif file_tools:
        active_tools = WORK_TOOLS
    else:
        active_tools = [ASK_USER_TOOL] + list(extra_tools or [])
    conv_now = store.get_conversation(cid, username)
    try:
        ma_now = agent_store.get_conversation(cid, username)
    except Exception:
        ma_now = None
    conv_skills = _normalize_skills((ma_now or {}).get("skills")
                                    if (ma_now or {}).get("skills") else None)
    # 生态/账号工具（DNS/CDN/邮箱/API/SSO）不随文件/外部任务开关裁剪，按技能勾选单独过滤
    _merged = {}
    for _d in active_tools + ECO_SSO_TOOL_DEFS:
        _merged.setdefault(_d["function"]["name"], _d)
    active_tools = _filter_tools(list(_merged.values()), conv_skills)
    # 浏览器与终端是工作模式的核心能力，勾了任一文件/浏览器技能就必须在，不因过滤掉线
    if file_tools or any(str(x) in ("browser", "ui", "web") for x in (conv_skills or [])):
        _always = ("browser_navigate", "browser_screenshot", "browser_click", "browser_type",
                   "browser_press", "browser_scroll", "browser_back", "browser_close",
                   "browser_info", "browser_verify", "terminal_exec", "wait")
        _have = {d["function"]["name"] for d in active_tools}
        for _d in WORK_ALL_TOOLS:
            _n = _d["function"]["name"]
            if _n in _always and _n not in _have:
                active_tools.append(_d)
                _have.add(_n)

    if _is_win_conv:
        # Windows 会话补上原生桌面工具：desktop_launch / desktop_screenshot / desktop_click / desktop_type 等
        _have = {d["function"]["name"] for d in active_tools}
        for _d in DESKTOP_TOOL_DEFS:
            _n = _d["function"]["name"]
            if _n not in _have:
                active_tools.append(_d)
                _have.add(_n)
        # 组合类桌面/构建/看图工具（不是单个 native 动作，需单独补上）
        for _n in ("desktop_fill", "view_image", "win_build"):
            if _n not in _have:
                for _d in tools.TOOL_DEFS:
                    if _d["function"]["name"] == _n:
                        active_tools.append(_d)
                        _have.add(_n)
                        break
        active_tools = _localize_tools(active_tools, True)
    scope = ["【本次工具范围（必须遵守）】"]
    if file_tools:
        scope.append("文件工具：write_file / edit_file / delete_file / read_file / read_all_files / "
                     "list_files / search_files。修改已有文件优先用 edit_file；"
                     "需要看整个项目时优先调用 read_all_files 一次获取全部文件，不要反复分段读取；"
                     "只有单个文件特别大时才用 read_file 的 start_line / end_line。")
    else:
        scope.append("本次不提供文件写入工具：不要创建或修改项目文件，不要生成下载包，截图直接展示。")
    if general_tools:
        scope.append("可以使用浏览器 / 终端工具。用户要求「在本地运行 / 启动 / 跑起来 / 测试」当前项目时，"
                     "直接用 terminal_exec 在工具机的项目目录里执行命令（例如 cd 项目目录 && ls、"
                     "python3 -m http.server 8100、npm install && npm run dev），再用 browser_navigate 打开 "
                     "http://127.0.0.1:端口 验证效果并截图；不要用终端去改文件（改文件一律用文件工具），"
                     "也不要拒绝执行这类命令。页面预览由你在这台工具机上自己启动并访问，不要依赖主站验收。")
    else:
        scope.append("本次不提供浏览器 / 终端工具：不要尝试打开本地项目文件、启动本地服务器或操作云端工具机。"
                     "需要预览时用浏览器/终端在工具机上自行打开本地项目，不要尝试在主站服务器上验收。")
    if device and cid:
        if _conv_system(cid, username, device) == "windows":
            scope.append("工具机项目工作目录：C:\\workspace\\neswork（Git Bash 中写作 /c/workspace/neswork）；文件工具已自动映射到该目录；构建产物放 C:\\workspace\\nesbuild，截图放 C:\\workspace\\nesshot，附件在 C:\\workspace\\nesattach。")
        else:
            scope.append("工具机项目工作目录：/root/neswork（需要运行命令时 cd 到这里；文件工具已自动映射到该目录；构建产物放 /root/nesbuild，截图放 /root/nesshot，附件在 /root/nesattach）。")
    scope.append("云电脑状态：工具返回“云电脑正在分配 / 正在初始化工作目录”时，告诉用户等 1-2 分钟，不要连续重试；"
                 "返回“云电脑已回收 / 还没有分配云电脑”时请用户点“重新分配机器”；"
                 "返回“会话不存在或已过期”时重新 browser_navigate 打开网页拿新的 session_id。")
    if general_tools:
        system += "\n\n" + GENERAL_TOOL_POLICY
    if file_tools:
        _att_hint = ("工具机 C:\\workspace\\nesattach 里的真实文件" if _conv_system(cid, username, device) == "windows"
                     else "工具机 /root/nesattach 里的真实文件")
        scope.append("用户上传文件工具：list_uploads / list_upload_files / read_upload / view_upload_image / extract_upload。"
                     "list_uploads 看会话上传记录，list_upload_files 看" + _att_hint + "；用户上传了文件时先读取真实内容，不要假设文件内容。")
    system += "\n\n" + "\n".join(scope)
    system += _win_rules_if(cid, username, device)
    system = _windows_system(system, _is_win_conv)
    if file_tools:
        try:
            uploads = store.list_uploads(cid, username) if username else []
        except Exception:
            uploads = []
        if uploads:
            system += "\n\n" + _upload_note(uploads)

    user_parts = [{"type": "text", "text": user_text}]
    if llm.vision_ok():
        for url in (images or []):
            data_url = url if str(url).startswith("data:") else tools.shot_data_url(url)
            if data_url:
                user_parts.append({"type": "image_url", "image_url": {"url": data_url}})
    messages = [{"role": "system", "content": system}]
    if history:
        messages.extend(history)
    messages.append({"role": "user", "content": user_parts if len(user_parts) > 1 else user_text})
    tools_used = []
    finish_summary = ""
    all_content = []
    all_reasoning = []
    general_failures = 0
    terminal_fail_streak = 0
    _loop_counts = {}
    _shot_streak = {"url": "", "n": 0}
    _build_n = 0
    _build_hinted = False
    device_failures = 0
    general_disabled = False
    repeat_cache = {}
    search_used = set()
    last_shot = ""
    deploy_rejects = 0
    search_calls = 0
    published_files = []

    if cid:
        tools.ACTIVITY[cid] = time.time()

    cur_buf = []

    async def emit_llm(ev):
        if ev.get("type") == "delta":
            # 工具调用轮次里的“我先看看/已完成…”只是内部过程独白，先缓存不展示；
            # 只有最后一轮不带工具调用的自然语言答复才会流式发给用户，避免按轮拼接。
            cur_buf.append(ev.get("text") or "")
        elif ev.get("type") == "reasoning":
            all_reasoning.append(ev.get("text") or "")
            await emit({"type": "reasoning", "text": _hide_work_text(ev.get("text") or "")})
        elif ev.get("type") == "thinking":
            await emit({"type": "thinking", "text": ev.get("text") or "正在思考"})

    llm_round_retry = 0
    _empty_retried = False
    _round_failed = False
    _round = -1
    while True:
        _round += 1
        cur_buf.clear()
        use_model = model or ORCH_MODEL
        use_thinking = thinking or WORK_THINKING
        use_effort = effort if effort is not None else (ORCH_EFFORT if use_thinking != "disabled" else None)
        _round_failed = False
        _tc = "auto"
        try:
            try:
                res = await _stream_llm(
                    messages, active_tools, emit_llm, model=use_model,
                    max_tokens=SINGLE_MAX_TOKENS,
                    thinking=use_thinking, reasoning_effort=use_effort, tool_choice=_tc,
                    show_reasoning=(use_thinking != "disabled"))
            except Exception as _tc_err:
                if _tc != "auto" and not _retryable_llm(_tc_err):
                    cur_buf.clear()
                    res = await _stream_llm(
                        messages, active_tools, emit_llm, model=use_model,
                        max_tokens=SINGLE_MAX_TOKENS,
                        thinking=use_thinking, reasoning_effort=use_effort, tool_choice="auto",
                        show_reasoning=(use_thinking != "disabled"))
                else:
                    raise
        except Exception as _e:
            # 上游 5xx/529 抖动时不要把整轮任务判死：本轮重试一次，保留已完成文件
            if llm_round_retry < 2 and _retryable_llm(_e):
                llm_round_retry += 1
                await emit({"type": "status", "text": "模型服务抖动，正在自动重试本轮…"})
                await asyncio.sleep(6 * llm_round_retry)
                continue
            raise
        llm_round_retry = 0
        content = res.get("content") or ""
        tool_calls = res.get("tool_calls") or []
        if res.get("finish_reason") == "length":
            await emit({"type": "status", "text": "输出被截断，正在重试写入完整文件…"})
            messages.append({"role": "user", "content":
                             "上一次输出因长度限制被截断，文件没有完整写入。请重新调用 write_file 写入完整文件；"
                             "如果文件太大，请拆成多个文件，不要省略任何内容。"})
            continue
        if not tool_calls:
            # 只有最后一轮无工具调用的答复才算给用户的正文；分段模拟打字流式输出。
            final_text = (content or "".join(cur_buf)).strip()
            if not final_text and not _empty_retried:
                # 上游偶发只返回思考不返回正文：自动重试一次，要求直接给结论
                _empty_retried = True
                await emit({"type": "status", "text": "模型没有返回内容，正在重试…"})
                messages.append({"role": "user", "content":
                                 "（系统提示）你上一轮没有输出任何文字回复。请直接用一两句话回答用户，不要再调用工具，也不要留空。"})
                continue
            if not final_text:
                final_text = "模型这次没有返回内容，已自动重试 1 次仍为空。请再发一次，或换一个模型重试。"
            all_content.append(final_text)
            _step = 8
            for _i in range(0, len(final_text), _step):
                await emit({"type": "delta", "text": final_text[_i:_i + _step]})
                await asyncio.sleep(0.01)
            break
        cur_buf.clear()
        assistant = {"role": "assistant", "content": content, "tool_calls": tool_calls}
        if llm.PROVIDER in ("minimax", "workbuddy", "deepseek") and res.get("reasoning"):
            assistant["reasoning_content"] = res["reasoning"]
        messages.append(assistant)
        vision_images = []
        for tc in tool_calls:
            fn = tc.get("function") or {}
            name = fn.get("name") or ""
            parse_error = False
            try:
                args = json.loads(fn.get("arguments") or "{}")
                if not isinstance(args, dict):
                    args = {}
                    parse_error = True
            except Exception:
                args = {}
                parse_error = True
            if name == "web_search" and not parse_error:
                args = _normalize_search_args(args, message)
            call_id = tc.get("id") or ("call_" + uuid.uuid4().hex[:12])
            started = time.time()
            # 文件工具直接读写工具机磁盘；只有无工具机的旧回退路径才刷新内存工作区。
            if device and file_tools and not parse_error and not disk_mode:
                if name in ("read_file", "edit_file", "delete_file", "write_file"):
                    _want = str(args.get("filename") or args.get("path") or "").strip()
                    if _want and _path_in_project(_want):
                        await _refresh_file_from_worker(
                            device, cid, _clean_project_path(_want), workspace)
                elif name in ("list_files", "search_files", "read_all_files"):
                    await _sync_back_project(device, cid, workspace)
            if (name in GENERAL_TOOL_NAMES or str(name).startswith("desktop_")) and device \
                    and not name.startswith(("sso_", "eco_", "dns_", "cdn_", "mail_", "api_")):
                # 任务固定设备：浏览器/终端/桌面操作只允许走会话绑定的这台工具机（忽略模型传的任何 worker_id）
                args["worker_id"] = device
            if name == "write_file" and not parse_error:
                args["content"] = _strip_emojis(args.get("content") or "")
            if agent_id:
                agent_store.update_agent(agent_id, progress=40,
                                         task="正在执行 %s" % (args.get("filename") or name))
            args_text = ""
            if name in ("write_file", "read_file"):
                args_text = str(args.get("filename") or "")
            elif name == "search_files":
                args_text = str(args.get("query") or "")
            display_args = args
            if name == "write_file":
                # 不把完整文件内容写进对话记录/数据库；项目正文只存 GitHub 和工具机
                display_args = {k: v for k, v in args.items() if k != "content"}
            await emit({"type": "tool_call", "id": call_id, "name": name,
                        "args": display_args, "args_text": args_text[:400]})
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
            active_names = {t["function"]["name"] for t in active_tools}
            _dedupe_names = ("api_list", "api_account", "list_workers", "read_file",
                             "dns_list", "cdn_sites", "mail_status", "sso_info")
            _rep_key = None
            if name in _dedupe_names and not parse_error:
                try:
                    _rep_key = name + "|" + json.dumps(args, ensure_ascii=False, sort_keys=True)
                except Exception:
                    _rep_key = None
            if _rep_key and _rep_key in repeat_cache:
                _old = repeat_cache[_rep_key]
                ok = bool(_old.get("ok"))
                summary = "（已调用过一次，直接复用结果，不重复请求）" + (_old.get("summary") or "")
                output = _old.get("output") or ""
                error = _old.get("error") or ""
                worker = _old.get("worker") or "system"
                payload = _old.get("payload")
                elapsed = 0.0
                await emit({"type": "tool_result", "id": call_id, "ok": ok,
                            "summary": summary, "output": output, "worker": worker,
                            "elapsed": elapsed})
                if ok:
                    try:
                        _mark_produced(cid, _tool_output_paths(name, args, payload))
                    except Exception:
                        pass
                tools_used.append({"id": call_id, "name": name, "args": display_args,
                                   "ok": ok, "summary": summary, "output": output,
                                   "worker": worker, "elapsed": elapsed, "error": error})
                tool_content = json.dumps({"ok": ok, "summary": summary, "output": output},
                                          ensure_ascii=False)
                messages.append({"role": "tool", "tool_call_id": call_id,
                                 "content": tool_content})
                continue
            _perm_ok, _perm_err = (True, "")
            if name in active_names and not parse_error:
                _perm_ok, _perm_err = await _permission_gate(cid, username, name, args,
                                                             emit=emit, stage="work",
                                                             allow_desktop=_is_win_conv)
            if name not in active_names:
                ok = False
                error = "本次任务未提供该工具：%s。请使用本次可用工具继续。" % name
                summary = error
            elif parse_error:
                ok = False
                summary = "工具参数不完整（可能因输出截断），请重新完整调用"
            elif not _perm_ok:
                ok = False
                summary = _perm_err
                error = _perm_err
                output = _perm_err
            elif name == "write_file":
                raw_name = str(args.get("filename") or "").strip()
                filename = _clean_project_path(raw_name) if raw_name else ""
                body = args.get("content") or ""
                _raw_abs = raw_name.replace("\\", "/")
                _abs_outside = (
                    (_raw_abs.startswith("/") and not re.match(r"^/root/neswork(?:/|$)", _raw_abs)
                     and not _raw_abs.startswith("/tmp/newera-projects/"))
                    or (_is_win_conv and re.match(r"^[A-Za-z]:/", _raw_abs)
                        and not re.match(r"^[A-Za-z]:/workspace/neswork(?:/|$)", _raw_abs, re.I)))
                old_body = None
                _read_err = ""
                if filename:
                    if disk_mode:
                        _rr = await _disk_read(device, cid, filename)
                        if (_rr or {}).get("ok"):
                            old_body = _rr.get("content") or ""
                        elif "不存在" not in str((_rr or {}).get("error") or ""):
                            _read_err = str((_rr or {}).get("error") or "读取失败")[:300]
                    else:
                        old_body = workspace.get(filename)
                if not raw_name:
                    ok = False
                    summary = ("write_file 缺少 filename 参数，本次未写入任何文件（不会覆盖 index.html）。"
                               "请重新调用并给出完整文件名，例如 index.html。")
                    error = summary
                elif _abs_outside:
                    ok = False
                    summary = ("write_file 只能写项目目录 %s 内的相对路径；项目外的临时文件请用 terminal_exec 创建。"
                               % (r"C:\workspace\neswork" if _is_win_conv else "/root/neswork"))
                    error = summary
                elif _is_scratch_name(filename):
                    ok = False
                    summary = ("不允许把调试/探测文件（%s）写进项目。请直接在最终页面里做真实功能，"
                               "不要用临时文件试探编码或环境。" % filename)
                    error = summary
                elif _read_err:
                    ok = False
                    summary = "读取工具机旧文件失败：%s" % _read_err
                    error = summary
                elif not body.strip():
                    ok = False
                    summary = "文件内容为空，请重新写入完整内容"
                elif (old_body and len(old_body) > 800
                      and len(body) < max(200, int(len(old_body) * 0.35))):
                    ok = False
                    summary = ("检测到 write_file 会把 %s 从 %d 字符覆盖成 %d 字符，疑似误删内容。"
                               "请改用 edit_file 做局部修改；如果确实要整页重做，先用 delete_file 删除，"
                               "再重新 write_file。" % (filename, len(old_body), len(body)))
                    error = summary
                elif disk_mode:
                    _wr = await _disk_write(device, cid, filename, body)
                    if not (_wr or {}).get("ok"):
                        ok = False
                        summary = "工具机写入失败：%s" % str((_wr or {}).get("error") or "未知错误")[:300]
                        error = summary
                    else:
                        workspace[filename] = len(body)
                        summary = "已写入 %s" % filename
                        output = "已写入 %d 字符" % len(body)
                        await emit({"type": "file", "action": "write", "path": filename,
                                    "size": len(body),
                                    "missing": _missing_manifest(workspace, manifest)})
                else:
                    workspace[filename] = body
                    summary = "已写入 %s" % filename
                    output = "已写入 %d 字符" % len(body)
                    if mirror:
                        try:
                            await mirror(filename, body)
                        except Exception as e:
                            if old_body is None:
                                workspace.pop(filename, None)
                            else:
                                workspace[filename] = old_body
                            ok = False
                            summary = "工具机写入失败：%s" % (str(e) or e.__class__.__name__)[:300]
                            error = summary
                            print("[mirror] failed: %s" % error, flush=True)
                    await emit({"type": "file", "action": "write", "path": filename,
                                "size": len(body),
                                "missing": _missing_manifest(workspace, manifest)})
            elif name == "edit_file":
                raw_name = str(args.get("filename") or "").strip()
                filename = _clean_project_path(raw_name) if raw_name else ""
                old_string = args.get("old_string") or ""
                new_string = args.get("new_string") or ""
                replace_all = bool(args.get("replace_all"))
                old_body = None
                _read_err = ""
                if filename:
                    if disk_mode:
                        _rr = await _disk_read(device, cid, filename)
                        if (_rr or {}).get("ok"):
                            old_body = _rr.get("content") or ""
                        elif "不存在" not in str((_rr or {}).get("error") or ""):
                            _read_err = str((_rr or {}).get("error") or "读取失败")[:300]
                    else:
                        old_body = workspace.get(filename)
                if not raw_name:
                    ok = False
                    summary = "edit_file 缺少 filename 参数。可先用 list_files 查看现有文件，再指定要改的文件。"
                    error = summary
                elif _read_err:
                    ok = False
                    summary = "读取工具机文件失败：%s" % _read_err
                    error = summary
                elif old_body is None:
                    ok = False
                    summary = "文件不存在：%s。新建文件请用 write_file。" % filename
                elif not old_string:
                    ok = False
                    summary = "edit_file 缺少 old_string"
                elif old_string not in old_body:
                    ok = False
                    summary = "没有在 %s 中找到 old_string。请先用 read_file 查看准确内容，再复制原文进行替换。" % filename
                    error = summary
                else:
                    count = old_body.count(old_string)
                    if count > 1 and not replace_all:
                        ok = False
                        summary = ("old_string 在 %s 中出现 %d 处，不唯一。"
                                   "请提供更长的上下文，或设置 replace_all=true。" % (filename, count))
                        error = summary
                    else:
                        body = old_body.replace(old_string, new_string, -1 if replace_all else 1)
                        _repl = count if replace_all else 1
                        if disk_mode:
                            _wr = await _disk_write(device, cid, filename, body)
                            if not (_wr or {}).get("ok"):
                                ok = False
                                summary = "工具机写入失败：%s" % str((_wr or {}).get("error") or "未知错误")[:300]
                                error = summary
                            else:
                                workspace[filename] = len(body)
                                summary = "已修改 %s" % filename
                                output = "替换 %d 处，文件现在 %d 字符" % (_repl, len(body))
                        else:
                            workspace[filename] = body
                            summary = "已修改 %s" % filename
                            output = "替换 %d 处，文件现在 %d 字符" % (_repl, len(body))
                            if mirror:
                                try:
                                    await mirror(filename, body)
                                except Exception as e:
                                    workspace[filename] = old_body
                                    ok = False
                                    summary = "工具机写入失败：%s" % (str(e) or e.__class__.__name__)[:300]
                                    error = summary
                                    print("[mirror] failed: %s" % error, flush=True)
                        if ok:
                            await emit({"type": "file", "action": "edit", "path": filename,
                                        "size": len(body),
                                        "missing": _missing_manifest(workspace, manifest)})
            elif name == "delete_file":
                raw_name = str(args.get("filename") or "").strip()
                filename = _clean_project_path(raw_name) if raw_name else ""
                exists = False
                _read_err = ""
                if filename:
                    if disk_mode:
                        _rr = await _disk_read(device, cid, filename, 1, 1)
                        if (_rr or {}).get("ok"):
                            exists = True
                        elif "不存在" not in str((_rr or {}).get("error") or ""):
                            _read_err = str((_rr or {}).get("error") or "读取失败")[:300]
                    else:
                        exists = filename in workspace
                if not raw_name:
                    ok = False
                    summary = "delete_file 缺少 filename 参数"
                    error = summary
                elif _read_err:
                    ok = False
                    summary = "读取工具机文件失败：%s" % _read_err
                    error = summary
                elif not exists:
                    ok = False
                    summary = "文件不存在：%s" % filename
                elif disk_mode:
                    _dr = await _disk_delete(device, cid, filename)
                    if not (_dr or {}).get("ok"):
                        ok = False
                        summary = "工具机删除失败：%s" % str((_dr or {}).get("error") or "未知错误")[:300]
                        error = summary
                    else:
                        workspace.pop(filename, None)
                        summary = "已删除 %s" % filename
                        output = "文件已删除"
                        await emit({"type": "file", "action": "delete", "path": filename,
                                    "size": 0,
                                    "missing": _missing_manifest(workspace, manifest)})
                else:
                    workspace.pop(filename, None)
                    summary = "已删除 %s" % filename
                    output = "文件已删除"
                    if device:
                        try:
                            dr = await tools.WORKERS.dispatch(
                                "project_delete", {"cid": cid, "path": filename},
                                worker_id=device)
                            if not (dr or {}).get("ok"):
                                ok = False
                                summary = "工具机删除失败：%s" % ((dr or {}).get("error") or "未知错误")[:300]
                                error = summary
                        except Exception as e:
                            ok = False
                            summary = "工具机删除失败：%s" % (str(e) or e.__class__.__name__)[:300]
                            error = summary
                    elif mirror:
                        try:
                            await mirror(filename, "")
                        except Exception as e:
                            print("[mirror] failed: %s" % (str(e) or e.__class__.__name__)[:200], flush=True)
                    await emit({"type": "file", "action": "delete", "path": filename,
                                "size": 0,
                                "missing": _missing_manifest(workspace, manifest)})
            elif name in ("upload_file", "publish_file"):
                raw_list = (args.get("files") or args.get("paths") or args.get("path")
                            or args.get("filename") or [])
                if isinstance(raw_list, str):
                    raw_list = [raw_list]
                picked = []
                for item in raw_list[:40]:
                    path = str(item or "").strip()
                    if path and path not in picked:
                        picked.append(path)
                if not picked:
                    ok = False
                    summary = ("upload_file 需要填写工具机文件路径（绝对路径或相对 %s 的路径）"
                               % (r"C:\workspace\neswork" if _is_win_conv else "/root/neswork"))
                    error = summary
                else:
                    try:
                        import workspace_orchestrator as _wso
                        info = await _wso.publish_files(cid, username, picked, device=device,
                                                         note=str(args.get("note") or ""))
                        if not (info or {}).get("ok"):
                            raise RuntimeError((info or {}).get("error") or "文件上传失败")
                        _urls = info.get("urls") or {}
                        lines = ["已上传 %d 个文件给用户：" % len(picked)]
                        for p in picked[:8]:
                            lines.append("- %s → %s" % (p, _urls.get(p, "")))
                        if len(picked) > 8:
                            lines.append("- 其余 %d 个文件已一起上传给用户" % (len(picked) - 8))
                        summary = "\n".join(lines)
                        output = summary
                        published_files.extend(picked)
                        _dl = [{"name": p, "url": str(_urls.get(p) or "")}
                               for p in picked if _urls.get(p)]
                        if info.get("zip"):
                            _dl.append({"name": "打包下载 (zip)", "url": str(info.get("zip"))})
                        payload = {"published": picked, "urls": _urls,
                                   "zip": info.get("zip") or "", "downloads": _dl}
                    except Exception as e:
                        ok = False
                        summary = "上传失败：%s" % (str(e) or e.__class__.__name__)[:500]
                        error = summary
            elif name in ("create_docx", "create_pptx", "create_xlsx"):
                _kind = name.split("_", 1)[1]
                _rel = _clean_office_filename(args.get("filename"), _kind)
                if not device:
                    ok = False
                    summary = "还没有绑定云电脑，无法把办公文件保存到工具机"
                    error = summary
                else:
                    try:
                        import office_docs as _odocs
                        import workspace_orchestrator as _wso
                        _bytes = _odocs.build(_kind, args or {})
                        if not _bytes:
                            raise RuntimeError("生成结果为空")
                        _wr = await _wso.write_worker_file(device, cid, _rel, _bytes)
                        if not (_wr or {}).get("ok"):
                            raise RuntimeError((_wr or {}).get("error") or "写入云电脑失败")
                        _size_txt = _fmt_size((_wr or {}).get("size") or len(_bytes))
                        summary = "已生成 %s（%s，%s）" % (_rel, _kind.upper(), _size_txt)
                        output = ("文件已保存到云电脑工作目录：%s（%s）。"
                                  "需要发给用户下载时可用 upload_file 上传 %s。"
                                  % (_rel, _size_txt, _rel))
                        workspace[_rel] = int((_wr or {}).get("size") or len(_bytes))
                        payload = {"path": _rel, "filename": _rel, "size": (_wr or {}).get("size") or len(_bytes)}
                    except Exception as e:
                        ok = False
                        summary = "生成 %s 失败：%s" % (_rel, (str(e) or e.__class__.__name__)[:300])
                        error = summary
            elif name == "ask_user":
                question = str(args.get("question") or "").strip()
                options = [str(o) for o in (args.get("options") or [])][:5]
                if not question:
                    ok = False
                    summary = "ask_user 缺少 question 参数"
                elif is_subagent():
                    ok = False
                    summary = "子 Agent 不能向用户提问；请按任务要求自行做最合理的决定，并在产出里说明假设。"
                    error = summary
                else:
                    ev = asyncio.Event()
                    USER_QUESTIONS[cid] = {"question": question, "options": options,
                                           "answer": "", "event": ev, "answered": False}
                    summary = "已向用户提问，等待回答"
                    if agent_id:
                        agent_store.add_message(cid, agent_id, "system",
                                                "提问用户：" + question + ("（选项：" + " / ".join(options) + "）" if options else ""))
                    # 用户不回答就一直等待，直到回答；不再超时默认继续
                    await ev.wait()
                    answer = (USER_QUESTIONS.pop(cid, {}) or {}).get("answer") or ""
                    try:
                        if answer and not answer.startswith("（用户未回答"):
                            store.add_qa(cid, question, answer)
                    except Exception as e:
                        print("[qa] save failed: %s" % e, flush=True)
                    summary = "用户回答：" + answer[:200]
                    output = answer[:2000]
            elif name == "read_file":
                raw_name = str(args.get("filename") or "").strip()
                filename = _clean_project_path(raw_name) if raw_name else ""
                if not raw_name:
                    ok = False
                    summary = ("read_file 缺少 filename 参数。当前项目文件：%s" % (
                        "、".join(sorted(workspace.keys())[:20]) or "（空）"))
                    error = summary
                else:
                    try:
                        start = int(args.get("start_line") or 1)
                    except Exception:
                        start = 1
                    try:
                        end = int(args.get("end_line") or 0)
                    except Exception:
                        end = 0
                    if start < 1:
                        start = 1
                    if disk_mode:
                        _rr = await _disk_read(device, cid, filename, start, end if end >= start else 0)
                        if not (_rr or {}).get("ok"):
                            _err = str((_rr or {}).get("error") or "读取失败")
                            ok = False
                            if "不存在" in _err:
                                summary = "文件不存在：%s。当前项目文件：%s" % (
                                    filename, "、".join(sorted(workspace.keys())[:20]) or "（空）")
                            else:
                                summary = "读取工具机文件失败：%s" % _err[:300]
                            error = summary
                        else:
                            chunk = _rr.get("content") or ""
                            total_lines = int(_rr.get("total_lines") or 0)
                            actual_start = int(_rr.get("start_line") or start)
                            actual_end = int(_rr.get("end_line") or actual_start)
                            total_chars = int(workspace.get(filename) or 0) or len(chunk)
                            if total_lines == 0:
                                summary = "文件为空：%s" % filename
                                output = ""
                            elif start > total_lines:
                                ok = False
                                summary = "起始行 %d 超出文件范围（共 %d 行）" % (start, total_lines)
                                error = summary
                            else:
                                summary = "已读取 %s 第 %d-%d 行（共 %d 行 / %d 字符）" % (
                                    filename, actual_start, actual_end, total_lines, total_chars)
                                llm_output = chunk
                                output = chunk[:4000] + ("\n…（界面预览已截断）" if len(chunk) > 4000 else "")
                                if actual_end < total_lines:
                                    more = "…（还有 %d 行，继续读取请用 start_line=%d）" % (
                                        total_lines - actual_end, actual_end + 1)
                                    summary += "；" + more
                                    llm_output += "\n\n" + more
                    else:
                        body = workspace.get(filename) if filename else None
                        if body is None:
                            ok = False
                            summary = "文件不存在：%s。当前项目文件：%s" % (
                                filename, "、".join(sorted(workspace.keys())[:20]) or "（空）")
                        else:
                            all_lines = body.splitlines()
                            total_lines = len(all_lines)
                            total_chars = len(body)
                            if end < start:
                                end = total_lines
                            end = min(end, total_lines)
                            if total_lines == 0:
                                summary = "文件为空：%s" % filename
                                output = ""
                            elif start > total_lines:
                                ok = False
                                summary = "起始行 %d 超出文件范围（共 %d 行）" % (start, total_lines)
                            else:
                                chunk = "\n".join(all_lines[start - 1:end])
                                actual_end = end
                                summary = "已读取 %s 第 %d-%d 行（共 %d 行 / %d 字符）" % (
                                    filename, start, actual_end, total_lines, total_chars)
                                llm_output = chunk
                                output = chunk[:4000] + ("\n…（界面预览已截断）" if len(chunk) > 4000 else "")
                                if actual_end < total_lines:
                                    more = "…（还有 %d 行，继续读取请用 start_line=%d）" % (
                                        total_lines - actual_end, actual_end + 1)
                                    summary += "；" + more
                                    llm_output += "\n\n" + more
            elif name == "read_all_files":
                try:
                    cap = int(args.get("max_chars") or 0)
                except Exception:
                    cap = 0
                if cap > 0:
                    cap = max(1000, min(cap, 4000000))
                files_map = None
                if disk_mode:
                    files_map = await _disk_bundle(device, cid)
                    if files_map is None:
                        ok = False
                        summary = "读取工具机项目失败：没有拿到文件内容"
                        error = summary
                    else:
                        _cat = await _disk_list(device, cid)
                        if _cat is not None:
                            workspace.clear()
                            workspace.update({p: int((m or {}).get("chars") or 0)
                                             for p, m in _cat.items()})
                elif workspace:
                    files_map = dict(workspace)
                else:
                    summary = "项目为空，没有文件"
                    output = ""
                if files_map is not None:
                    if not files_map:
                        summary = "项目为空，没有文件"
                        output = ""
                    else:
                        parts = []
                        total = 0
                        used_files = 0
                        truncated = False
                        for path in sorted(files_map):
                            body = files_map[path] or ""
                            header = "===== %s（%d 行 / %d 字符）=====\n" % (
                                path, len(body.splitlines()), len(body))
                            piece = header + body
                            if cap > 0 and total + len(piece) + 2 > cap:
                                remaining = cap - total
                                if remaining > len(header) + 80:
                                    cut = max(0, remaining - len(header) - 80)
                                    parts.append(header + body[:cut] +
                                                 "\n…（达到 max_chars 上限，剩余文件未返回）")
                                    used_files += 1
                                truncated = True
                                break
                            parts.append(piece)
                            total += len(piece) + 2
                            used_files += 1
                        text = "\n\n".join(parts) if parts else "（空）"
                        if truncated:
                            summary = "已读取 %d/%d 个文件（达到 max_chars 上限）" % (
                                used_files, len(files_map))
                        else:
                            summary = "已读取全部 %d 个文件（共 %d 字符）" % (
                                len(files_map), total)
                        llm_output = text
                        output = text[:4000] + ("\n…（界面预览已截断）" if len(text) > 4000 else "")
            elif name == "search_files":
                search_calls += 1
                query = str(args.get("query") or "").strip()
                target = ""
                if args.get("filename"):
                    target = _clean_project_path(args.get("filename"))
                try:
                    limit = int(args.get("max_results") or 50)
                except Exception:
                    limit = 50
                limit = max(1, min(limit, 200))
                if not query:
                    ok = False
                    summary = "search_files 缺少 query 参数"
                elif disk_mode:
                    _cat = await _disk_list(device, cid)
                    if _cat is None:
                        ok = False
                        summary = "读取工具机项目失败"
                        error = summary
                    else:
                        workspace.clear()
                        workspace.update({p: int((m or {}).get("chars") or 0) for p, m in _cat.items()})
                        if target and target not in workspace:
                            ok = False
                            summary = "文件不存在：%s" % target
                        else:
                            _sr = await _disk_search(device, cid, query, limit=max(limit * 4, limit))
                            if not (_sr or {}).get("ok"):
                                ok = False
                                summary = "搜索工具机文件失败：%s" % str((_sr or {}).get("error") or "")[:300]
                                error = summary
                            else:
                                hits = []
                                for line in (_sr.get("matches") or []):
                                    line = str(line or "")
                                    _p = line.split(":", 1)[0].replace("\\", "/")
                                    if (not _p or not _is_visible_project_path(_p)
                                            or _sync_skip_path(_p) or _is_scratch_name(_p)):
                                        continue
                                    if target and _p != target:
                                        continue
                                    hits.append(line)
                                    if len(hits) >= limit:
                                        break
                                found = "在 %s 中" % target if target else "在项目文件中"
                                summary = "%s找到 %d 处匹配" % (found, len(hits))
                                text = "\n".join(hits) if hits else "（没有匹配）"
                                llm_output = text[:20000]
                                output = text[:4000] + ("\n…（界面预览已截断）" if len(text) > 4000 else "")
                elif target and target not in workspace:
                    ok = False
                    summary = "文件不存在：%s" % target
                else:
                    hits = []
                    needle = query.lower()
                    for path in sorted(workspace):
                        if target and path != target:
                            continue
                        for i, line in enumerate((workspace[path] or "").splitlines(), 1):
                            if needle in line.lower():
                                hits.append("%s:%d: %s" % (path, i, line.strip()[:400]))
                                if len(hits) >= limit:
                                    break
                        if len(hits) >= limit:
                            break
                    found = "在 %s 中" % target if target else "在项目文件中"
                    summary = "%s找到 %d 处匹配" % (found, len(hits))
                    text = "\n".join(hits) if hits else "（没有匹配）"
                    llm_output = text[:20000]
                    output = text[:4000] + ("\n…（界面预览已截断）" if len(text) > 4000 else "")
            elif name == "list_files":
                if disk_mode:
                    _cat = await _disk_list(device, cid)
                    if _cat is None:
                        ok = False
                        summary = "读取工具机项目失败"
                        error = summary
                    else:
                        workspace.clear()
                        workspace.update({p: int((m or {}).get("chars") or 0) for p, m in _cat.items()})
                        summary = "当前共 %d 个文件" % len(workspace)
                        lines = []
                        for path in sorted(workspace):
                            body_len = int(workspace.get(path) or 0)
                            lines.append("%s  %d 行 / %d 字符" % (
                                path, int((_cat.get(path) or {}).get("lines") or 0), body_len))
                        missing = _missing_manifest(workspace, manifest, extra=_produced_paths(cid))
                        if missing:
                            lines.append("")
                            lines.append("缺少必须产出的文件：" + "、".join(missing))
                        output = "\n".join(lines) or "（空）"
                        llm_output = output
                else:
                    summary = "当前共 %d 个文件" % len(workspace)
                    lines = []
                    for path in sorted(workspace):
                        body = workspace[path] or ""
                        lines.append("%s  %d 行 / %d 字符" % (path, len(body.splitlines()), len(body)))
                    missing = _missing_manifest(workspace, manifest, extra=_produced_paths(cid))
                    if missing:
                        lines.append("")
                        lines.append("缺少必须产出的文件：" + "、".join(missing))
                    output = "\n".join(lines) or "（空）"
                    llm_output = output
            elif name in UPLOAD_TOOL_NAMES:
                res = _execute_upload_tool(name, args, cid, username)
                ok = bool(res.get("ok"))
                summary = res.get("summary") or ""
                output = res.get("output") or ""
                upload_payload = res.get("payload")
                upload_image = res.get("image_data_url") or ""
                if not ok:
                    error = (upload_payload or {}).get("error") or summary
                if upload_image:
                    vision_images.append(upload_image)
                if ok and device and name in ("view_upload_image", "read_upload"):
                    try:
                        _row = (upload_payload or {}).get("upload") or {}
                        _row_id = _row.get("id") or args.get("upload_id") or ""
                        if _row_id:
                            _rec = store.get_upload(_row_id)
                            _mpath = await _sync_upload_to_machine(_rec, device) if _rec else ""
                            if _mpath:
                                summary = (summary + "；工具机路径 %s（可直接给 run_python / terminal_exec 使用）"
                                           % _mpath)[:300]
                    except Exception:
                        pass
            elif name in GENERAL_TOOL_NAMES or str(name).startswith("desktop_"):
                _cmd = str(args.get("command") or "")
                if general_disabled or general_failures >= 2:
                    ok = False
                    error = "云端工具机暂时不可用，已停止调用；请改用文件工具继续，或直接说明原因"
                    summary = "工具调用已跳过"
                    payload = {"ok": False, "error": error}
                else:
                    try:
                        if name == "terminal_exec" and file_tools and device and cid and _cmd.strip():
                            # 按当前系统的工作目录包装命令；Windows cmd/powershell 由 worker 直接设置 cwd。
                            _shell_now = str(args.get("shell") or "bash").lower()
                            _work_sh = "/c/workspace/neswork" if _is_win_conv else "/root/neswork"
                            _fwd = _cmd.replace("/tmp/newera-projects/%s" % cid, _work_sh)
                            if _is_win_conv:
                                _fwd = _fwd.replace("/root/neswork", "/c/workspace/neswork")
                            if _shell_now not in ("cmd", "powershell", "pwsh"):
                                args["command"] = "cd %s && (\n%s\n)" % (_work_sh, _fwd)
                            else:
                                args["command"] = _fwd
                        if name == "eco_cdn_deploy" and not args.get("files") and workspace:
                            if disk_mode:
                                _cmap = await _disk_bundle(device, cid) or {}
                                args["files"] = {str(k): v for k, v in _cmap.items()
                                                 if str(k) and not str(k).startswith(".")}
                            else:
                                args["files"] = {str(k): v for k, v in workspace.items()
                                                 if isinstance(v, str) and not str(k).startswith(".")}
                        if device:
                            args["worker_id"] = device
                        # 文件工具参数别名：模型常把 filename 写成 path/file
                        if name in ("write_file", "read_file", "edit_file", "delete_file"):
                            if not args.get("filename"):
                                for _k in ("path", "file", "name"):
                                    if args.get(_k):
                                        args["filename"] = args[_k]
                                        break
                        # 安装/编译等长命令给足 15 分钟，避免 30/120 秒被误判失败
                        if name == "terminal_exec":
                            _cmd = str(args.get("command") or "")
                            _long = any(k in _cmd for k in ("npm", "yarn", "pnpm", "pip", "apt", "curl", "wget",
                                                            "git clone", "unzip", "zip ", "make", "build", "install",
                                                            "playwright", "docker", "compile", "cargo", "go build"))
                            try:
                                _to = int(float(args.get("timeout") or 0))
                            except Exception:
                                _to = 0
                            if _long and _to < 900:
                                args["timeout"] = 900
                        _gk = (str(name),
                               json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)[:400])
                        _pn = _loop_counts.get(_gk, 0)
                        if name in LOOP_GUARD_TOOLS and _pn >= LOOP_GUARD_LIMIT:
                            result = {
                                "ok": False, "worker": "",
                                "summary": "系统拦截：%s 这组参数已调用 %d 次" % (name, _pn),
                                "output": ("同样的参数再调也不会得到新结果，系统已拦截。"
                                           "换成别的做法（改坐标/改范围/换工具），或按现有截图和输出直接下结论。"),
                            }
                        else:
                            _loop_counts[_gk] = _pn + 1
                            result = await tools.execute_tool(name, args, username, cid)
                        if name == "terminal_exec" and device and cid and file_tools and isinstance(result, dict):
                            _prob = str(result.get("output") or "") + " " + str(result.get("error") or "")
                            if ("/root/neswork: No such file or directory" in _prob
                                    or "/c/workspace/neswork: No such file or directory" in _prob
                                    or "工作目录不存在，请重新分配云电脑修复" in _prob):
                                if await _ensure_task_workspace(device, cid, username):
                                    result = await tools.execute_tool(name, args, username, cid)
                        if name == "web_search" and result.get("ok"):
                            _sp_ok = str(args.get("platform") or "").strip().lower()
                            if _sp_ok:
                                search_used.add(_sp_ok)
                        if cid:
                            tools.ACTIVITY[cid] = time.time()
                        ok = bool(result.get("ok", True))
                        summary = result.get("summary") or ""
                        shot_url = result.get("screenshot_url") or ""
                        output = result.get("output") or ""
                        worker = result.get("worker") or "system"
                        payload = result.get("payload")
                        if name == "terminal_exec":
                            _exit_code = result.get("exit_code")
                            if _exit_code is None and isinstance(payload, dict):
                                _exit_code = payload.get("exit_code")
                            if _exit_code not in (0, None):
                                # 命令已经正常送达并在工具机执行；非 0 退出码是命令自身结果，
                                # 保留在 payload.exit_code / 输出里供模型判断，不再把工具卡误报成红色失败。
                                terminal_fail_streak += 1
                                if not summary:
                                    summary = "命令执行完成（exit %s）" % _exit_code
                                if terminal_fail_streak >= 6 and not general_disabled:
                                    general_disabled = True
                                    active_tools = (_work_tools_os if file_tools else [ASK_USER_TOOL])
                                    messages.append({"role": "user", "content":
                                        "（系统提示）终端命令已连续 6 次返回非 0 退出码，系统已停止本轮继续调用终端。"
                                        "请用文件工具核对/修复当前项目，或如实说明阻塞原因后收尾，不要继续重复同一类命令。"})
                                    await emit({"type": "status", "text": "终端连续返回非 0，已停止重复尝试…"})
                            else:
                                terminal_fail_streak = 0
                        if name == "terminal_exec" and file_tools and device and cid:
                            _mut = any(k in _cmd for k in (
                                ">", "tee", "touch", "cp ", "mv ", "rm ", "mkdir", "ln ",
                                "npm", "yarn", "pnpm", "pip", "python", "node", "bash", "sh ",
                                "git", "unzip", "zip ", "sed -i", "perl -pi", "cat >", "curl -o", "wget"))
                            if _mut:
                                if disk_mode:
                                    _old_keys = set(workspace.keys())
                                    _cat = await _disk_list(device, cid)
                                    if _cat is not None:
                                        workspace.clear()
                                        workspace.update({p: int((m or {}).get("chars") or 0)
                                                         for p, m in _cat.items()})
                                    changed = sorted(set(workspace.keys()) ^ _old_keys)
                                else:
                                    changed = await _sync_back_project(device, cid, workspace)
                                if changed:
                                    summary = (summary or "") + "（同步项目文件：" + "、".join(changed[:6]) + "）"
                        # ---- 验收类循环提示：截图长期不变、反复编译启动 ----
                        try:
                            if name in ("desktop_screenshot", "desktop_click", "desktop_type",
                                        "desktop_key", "desktop_key_combo", "desktop_fill",
                                        "desktop_launch", "desktop_double_click") and shot_url:
                                if shot_url == _shot_streak["url"]:
                                    _shot_streak["n"] += 1
                                else:
                                    _shot_streak["url"], _shot_streak["n"] = shot_url, 1
                                if _shot_streak["n"] >= 3 and name == "desktop_screenshot":
                                    messages.append({"role": "user", "content":
                                        "（系统提示）连续 %d 次截图画面一模一样，说明当前这个界面状态已经稳定。"
                                        "不要再用截图去证明同一件事：按现在画面判断功能是否达成，达成即收尾。"
                                        % _shot_streak["n"]})
                                    _shot_streak["n"] = 1
                            if name == "win_build" and ok:
                                _build_n += 1
                                if _build_n >= 2 and not _build_hinted:
                                    _build_hinted = True
                                    messages.append({"role": "user", "content":
                                        "（系统提示）本次任务已经编译 %d 轮。编译通过、程序能启动、关键交互确认一次，"
                                        "就算完成：立即 upload_file 交付并回复，不要再改源码重编。" % _build_n})
                        except Exception:
                            pass
                    except Exception as e:
                        ok = False
                        error = (str(e) or e.__class__.__name__)[:500]
                        summary = ("工具执行失败：" + error[:120]) if error else "工具执行失败"
                        payload = {"ok": False, "error": error}
                        if any(k in error for k in ("未就绪", "不存在或已过期", "未配置", "不可用")):
                            general_failures += 1
            else:
                ok = False
                error = "未知工具：%s" % name
                summary = error
            if name in GENERAL_TOOL_NAMES:
                if ok:
                    device_failures = 0
                else:
                    _etxt = "%s %s %s" % (error or "", summary or "", output or "")
                    if _is_device_lost_error(_etxt):
                        device_failures += 1
                        # 单次连接抖动（隧道重连约 3 秒）已在 tools.mcp_rpc 内自动重试 3 次；
                        # 这里再多给几次机会，连续 4 次仍失败才停止云端工具，连续 5 次才判定机器失联，避免误杀正常任务。
                        if device_failures >= 2 and not general_disabled:
                            await emit({"type": "status", "text": "云电脑连接波动，正在自动重试…"})
                        if device_failures >= 4 and not general_disabled:
                            general_disabled = True
                            active_tools = (_work_tools_os if file_tools else [ASK_USER_TOOL])
                            await emit({"type": "status",
                                        "text": "云电脑连接持续异常，已停止调用云端工具…"})
                            messages.append({"role": "user", "content":
                                "（系统提示）云端工具机连接持续异常，暂时不要再用终端/浏览器工具；"
                                "已有文件就用文件工具收尾，否则直接说明可能是工具机资源不足，请用户点「重新分配机器」后再继续。"})
                        if device_failures >= 5:
                            raise DeviceLostError("连续 %d 次云端工具调用失败" % device_failures)
                    else:
                        device_failures = 0
            elapsed = round(time.time() - started, 2)
            if ok:
                try:
                    _mark_produced(cid, _tool_output_paths(name, args, payload))
                except Exception:
                    pass
            if ok and name in ("write_file", "edit_file", "delete_file", "terminal_exec", "upload_file", "publish_file"):
                repeat_cache.clear()
            if _rep_key:
                repeat_cache[_rep_key] = {"ok": ok, "summary": summary, "output": output,
                                          "error": error, "worker": worker, "payload": payload}
            _ui_sources = _search_sources_for_ui(payload) if name == "web_search" else []
            _tool_preview = None
            if name in ("port_map", "preview") and ok and isinstance(payload, dict) and isinstance(payload.get("preview"), dict):
                _tool_preview = dict(payload.get("preview") or {})
            evt = {"type": "tool_result", "id": call_id, "ok": ok, "summary": summary,
                   "screenshot_url": shot_url, "output": output, "worker": worker,
                   "elapsed": elapsed}
            if error:
                evt["error"] = error
            if _ui_sources:
                evt["sources"] = _ui_sources
            if _tool_preview:
                evt["preview"] = _tool_preview
            _downloads = []
            if isinstance(payload, dict) and isinstance(payload.get("downloads"), list):
                _downloads = payload.get("downloads") or []
            if _downloads:
                evt["downloads"] = _downloads
            await emit(evt)
            tool_entry = {"id": call_id, "name": name, "args": display_args, "ok": ok,
                          "summary": summary, "screenshot_url": shot_url,
                          "output": output, "worker": worker, "elapsed": elapsed,
                          "error": error}
            if ok and name in _OFFICE_TOOL_NAMES and isinstance(payload, dict) and payload.get("path"):
                tool_entry["outputs"] = [payload.get("path")]
            if _downloads:
                tool_entry["downloads"] = _downloads
            if _ui_sources:
                tool_entry["sources"] = _ui_sources
            if _tool_preview:
                tool_entry["preview"] = _tool_preview
            if agent_id:
                agent_store.add_message(cid, agent_id, "tool",
                                        json.dumps(tool_entry, ensure_ascii=False))
            tools_used.append(dict(tool_entry))
            if not ok:
                _round_failed = True
            if ok and shot_url:
                last_shot = shot_url
            if llm.vision_ok() and ok and shot_url:
                data_url = tools.shot_data_url(shot_url)
                if data_url:
                    vision_images.append(data_url)
            if name in UPLOAD_TOOL_NAMES:
                tool_result = upload_payload if isinstance(upload_payload, dict) else {
                    "ok": ok, "summary": summary}
                tool_content = json.dumps(tool_result, ensure_ascii=False)
                if len(tool_content) > 32000:
                    tool_content = tool_content[:32000] + "…(内容过长已截断)"
            elif name in GENERAL_TOOL_NAMES:
                tool_result = payload if isinstance(payload, dict) else {
                    "ok": ok, "summary": summary}
                tool_content = json.dumps(tool_result, ensure_ascii=False)
                if len(tool_content) > 7000:
                    tool_content = tool_content[:7000] + "…(内容过长已截断)"
            else:
                tool_result = {"ok": ok, "summary": summary,
                               "files": sorted(workspace)}
                if name in _OFFICE_TOOL_NAMES and isinstance(payload, dict) and payload.get("path"):
                    tool_result["path"] = payload.get("path")
                    tool_result["filename"] = payload.get("path")
                if file_tools and manifest:
                    tool_result["missing_files"] = _missing_manifest(workspace, manifest, extra=_produced_paths(cid))
                    hint = _manifest_hint(workspace, manifest, extra=_produced_paths(cid))
                    if hint:
                        tool_result["manifest_hint"] = hint
                content_out = llm_output or output
                if content_out:
                    if name in ("read_file", "read_all_files", "write_file", "edit_file",
                                "delete_file", "search_files"):
                        tool_result["output"] = content_out  # 代码/文件工具不截断字符
                    else:
                        tool_result["output"] = content_out[:24000]
                tool_content = json.dumps(tool_result, ensure_ascii=False)
            messages.append({"role": "tool", "tool_call_id": call_id,
                             "content": tool_content})
        if llm.vision_ok() and vision_images:
            parts = [{"type": "text",
                      "text": "（系统内部消息，不是用户的新要求）以下是刚才工具调用返回的图片或截图，"
                              "请查看图片内容，并继续完成用户任务。"}]
            for data_url in vision_images[:2]:
                parts.append({"type": "image_url", "image_url": {"url": data_url}})
            messages.append({"role": "user", "content": parts})
        if general_failures >= 2 and not general_disabled:
            general_disabled = True
            active_tools = (_work_tools_os if file_tools else [ASK_USER_TOOL])
            note = ("云端工具机当前不可用（连续失败）。请停止调用浏览器、终端工具。"
                    + ("改用 write_file / read_file / list_files / search_files 继续完成任务；"
                       "项目截图由系统自动生成。" if file_tools
                       else "直接根据已经获得的信息回答用户，或直接回复结束。"))
            messages.append({"role": "user", "content": note})
            await emit({"type": "status", "text": "云端工具机暂时不可用，改用其他方式继续…"})

    # 模型没有调用工具时，退回解析正文里的代码块（只接受明确的代码块，避免把纯文本答复当成项目）
    fallback_text = "\n".join(all_content)
    fallback_low = fallback_text.lower()
    used_general = any(t.get("name") in GENERAL_TOOL_NAMES for t in tools_used)
    code_markers = ("```html", "```htm", "```css", "```javascript", "```js", "```python",
                    "```py", "```typescript", "```ts", "```jsx", "```tsx", "```json",
                    "```vue", "```php", "```bash", "```shell", "file=")
    if (file_tools and not workspace and not used_general
            and not any(t.get("name") in _OFFICE_TOOL_NAMES for t in tools_used)
            and any(m in fallback_low for m in code_markers)):
        parsed = github_store.parse_artifacts(fallback_text, prefix="")
        if parsed:
            for path, body in parsed.items():
                clean = _clean_project_path(path)
                body = _strip_emojis(body)
                if disk_mode:
                    _wr = await _disk_write(device, cid, clean, body)
                    if not (_wr or {}).get("ok"):
                        continue
                    workspace[clean] = len(body)
                else:
                    workspace[clean] = body
                    if mirror:
                        try:
                            await mirror(clean, body)
                        except Exception as e:
                            print("[mirror] failed: %s" % (str(e) or e.__class__.__name__)[:200], flush=True)
                call_id = "call_" + uuid.uuid4().hex[:12]
                await emit({"type": "tool_call", "id": call_id, "name": "write_file",
                            "args": {"filename": clean},
                            "args_text": clean[:400]})
                await emit({"type": "tool_result", "id": call_id, "ok": True,
                            "summary": "已写入 %s" % clean, "screenshot_url": "",
                            "output": "已写入 %d 字符" % len(body), "worker": "system", "elapsed": 0})
                tools_used.append({"id": call_id, "name": "write_file",
                                   "args": {"filename": clean}, "ok": True,
                                   "summary": "已写入 %s" % clean, "screenshot_url": "",
                                   "output": "已写入 %d 字符" % len(body), "worker": "system", "elapsed": 0})

    html_name = ""
    if "index.html" in workspace:
        html_name = "index.html"
    else:
        for path in workspace:
            if path.lower().endswith((".html", ".htm")):
                html_name = path
                break
    preview_url = ""
    return workspace, tools_used, preview_url, finish_summary, "".join(all_content), "".join(all_reasoning)

TASKS = {}


# ---------------------------------------------------------------- LLM helpers
async def _noop(_ev):
    return None


def _retryable_llm(e):
    msg = str(e).lower()
    return (getattr(e, "retryable", False) or getattr(e, "status", 0) in (0, 408, 409, 429, 500, 502, 503, 504)
            or "internal server error" in msg or "overload" in msg or "busy" in msg or "繁忙" in msg)


async def _stream_llm(messages, tools_list, emit, **kwargs):
    last = None
    for attempt in range(3):
        try:
            return await llm.stream_completion(messages, tools_list, emit, **kwargs)
        except llm.LLMError as e:
            last = e
            if attempt < 2 and _retryable_llm(e):
                await asyncio.sleep(2 * (attempt + 1))
                continue
            raise
        except Exception as e:
            last = e
            if attempt < 2 and isinstance(e, (httpx.TimeoutException, httpx.TransportError)):
                await asyncio.sleep(2 * (attempt + 1))
                continue
            raise
    raise last


async def _complete(system, user, *, model, thinking=None, effort=None,
                    tools_list=None, tool_choice=None, max_tokens=4096, history=None, emit=None):
    messages = [{"role": "system", "content": system}]
    if history:
        messages.extend(history)
    messages.append({"role": "user", "content": user})

    async def _emit(ev):
        if emit is not None:
            await emit(ev)

    return await _stream_llm(
        messages, tools_list or [], _emit if emit is not None else _noop,
        model=model, max_tokens=max_tokens,
        thinking=thinking, reasoning_effort=effort, tool_choice=tool_choice)


def _parse_json(text):
    if not text:
        return None
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        val = json.loads(text)
        return val if isinstance(val, dict) else None
    except Exception:
        return None


async def _call_tool_json(system, user, tool_def, *, model, thinking=None,
                          effort=None, max_tokens=4096, emit=None, return_raw=False):
    res = await _complete(system, user, model=model, thinking=thinking, effort=effort,
                          tools_list=[tool_def], tool_choice="auto", max_tokens=max_tokens,
                          emit=emit)
    data = None
    for tc in res.get("tool_calls") or []:
        fn = tc.get("function") or {}
        if fn.get("name") == tool_def["function"]["name"]:
            data = _parse_json(fn.get("arguments") or "")
            if data:
                break
    if not data:
        data = _parse_json(res.get("content") or "")
    if return_raw:
        return data, res
    return data


SINGLE_PLAN_TOOL = {
    "type": "function",
    "function": {
        "name": "submit_plan",
        "description": "提交对用户需求的理解、必须产出的文件清单与验收标准（不生成需求文档）",
        "parameters": {
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "一句话方案摘要"},
                "files": {
                    "type": "array",
                    "description": "本次必须产出的文件清单。每个文件都要列出，制作阶段不能缺。",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "文件路径，例如 index.html"},
                            "purpose": {"type": "string", "description": "这个文件负责什么"},
                        },
                        "required": ["path"],
                    },
                },
                "acceptance": {
                    "type": "array",
                    "description": "可验证的验收标准，每条都要能通过页面检查/人工操作判断",
                    "items": {"type": "string"},
                },
            },
            "required": ["summary"],
        },
    },
}

SINGLE_PLAN_SYSTEM = """你是新启年AI 的工作模式执行 Agent，把需求直接做成可验证的结果。
【流程】1 规划：直接 submit_plan 提交 summary（做法与假设）、files（全部产出文件）、acceptance（可验证标准）；提交后立即制作，不再写需求文档、不再确认。2 检索：只在需要外部事实或版本核对时查证，纯设计编码直接动手。3 制作：新建或整体重写用 write_file 一次写完整，小改用 edit_file，运行/构建/起服务用 terminal_exec，动手前先定视觉方向。4 自验：要浏览器打开页面验收时，由你在项目目录用 terminal_exec（background=true）自己启动静态服务（例如 python3 -m http.server 8090），再 browser_navigate("http://127.0.0.1:8090/", full_page=true) 看桌面、mobile=true 看手机，只修明显问题，最多补截一次；动态站同样在 8100+ 端口后台起服务。5 收尾：用户需要下载成品时再用 upload_file；用户说不要发送/不要上传就不要上传。6 办公文件：用户要 Word/PPT/Excel 时，直接用 create_docx / create_pptx / create_xlsx 生成到云电脑工作目录（文件保存在工具机），用户需要下载时再用 upload_file 上传，下载卡片支持在线预览。
【何时问】只有两种明显不同且选错代价大的做法才用 ask_user 给 2–4 个选项，其余自行做完。
【预览】用户要预览链接时调用 preview 映射为 https://<随机前缀>.preview.newera2625.top/（1 小时有效，不带端口）；用户没说“部署到 CDN/上线/二级域名”就绝不部署 CDN。
【边界】/root/neswork 是工作目录（构建/截图/附件目录：/root/nesbuild、/root/nesshot、/root/nesattach）；先写交付文件再自验；401/403 不逆向、如实说明；同一错误最多试 2 次；只做用户要求的事；独立完成，不提团队；默认内联 SVG、纯 CSS、系统字体；GitHub 直连不用代理；外部数据优先新启年 API（api_list → api_account）。""" + "\n\n" + IDENTITY_RULES


CODE_UI_RULES = """【页面设计规范（目标是设计师作品，不是 AI 默认稿）】
1. 从内容长出自己的视觉方向：动手前先确定——这个页面给谁看、第一眼最该被记住的是什么、借用哪个真实世界的视觉语言（杂志版式、产品说明书、建筑图纸、仪表盘、唱片封套、展览海报、独立游戏界面……按主题自由选择）、整体是什么气质、一个有辨识度的版式或视觉动作。每个项目重新选，不沿用上一次的配色和构图。
2. 视觉系统为内容服务：把采用的颜色角色（页面底色、表面、正文、次要文字、强调色、线框）写成 CSS 变量统一使用；字号、字重、行高、间距、圆角、边框各自成体系即可，不套固定数值和固定风格。底色、表面色与明暗完全由主题决定，不默认任何固定底色；配色要有明确理由，主色克制地用在关键位置。
3. 排版与构图要有主次：标题、正文、数字、图片形成清晰层级，敢于用大字号、大留白、满版图、跨栏或非对称构图。版式随内容变化：可以是大标题排版、杂志跨栏、全屏视觉、横向叙事、清单或仪表盘，卡片只作为次要容器，不要整页排成等宽的卡片方格阵列，避免“标题 + 几张卡片 + 按钮”的通用落地页套路。背景、纹理与图形按主题需要出现，不固定使用渐变、噪点或纯色。
4. 动效少而准：一次编排好的入场或滚动节奏胜过满屏零散动画；手机端单列、触控区域 44px 以上、无横向滚动。
5. 真实与克制：只用真实信息和数据；头像用 avatar_url 下载为本地文件；主视觉用 CSS 图形、内联 SVG 或真实素材；不 base64 内嵌大图/字体；文案只写作品内容与真实版权信息，不写实现说明或作者署名；不用 emoji 当图标。
6. 体积与验收：单页 300–550 行、25–60KB；验收只做一轮：打开本地静态服务 → 桌面截一次 → 手机截一次，只修明显错位/溢出/破图，最多再补截一次。云电脑已装中文字体，不装/不下载字体。最终回复只讲结果，不列清单。"""


ENGINEERING_RULES = """【工程规范】
1. 语义化 HTML：header/nav/main/section/footer/button/label/alt/aria-label，不用 div 冒充按钮。
2. 事件用 addEventListener，禁止 onclick/oninput 内联、document.write、eval；DOM 查询在元素存在后执行。
3. CSS/JS 引用必须指向真实创建的本地文件。
4. 大项目先搭文件骨架再逐个完善；不留 TODO、占位、省略号代码、空函数，所有按钮与交互真实可用。
5. 交付前确认：引用的本地文件都存在、无破图、无移动端横向滚动。
6. 不创建 probe/tmp/scratch/test_ 等探测文件；核对内容直接整文件 read_file。"""

SINGLE_BUILD_RULES = """【工具规则】
- 只用工具定义列出的参数：terminal_exec 必填 command（cwd 填 /root/neswork 或省略，安装/编译 timeout=900，起服务 background=true）；desktop_key_combo 用 combo；上传用 list_uploads 的 name 或 upload_id。
- terminal_exec 的 ok=true 只代表已执行，要看 payload.exit_code 与输出判成败；非 0 按 stderr 修正，同一错误最多试 2 次。
- 工作目录唯一为 /root/neswork，文件工具用相对路径（index.html、assets/style.css），不带前缀。
- 新建或大改用 write_file 一次写完整（无字符限制，不用 terminal 的 cat 拼），小改用 edit_file；需要发给用户下载时再用 upload_file 上传（终端写出的也可上传），不手写 GitHub 链接，不生成 zip（除非用户要求）。
- 办公文档：Word/PPT/Excel 用 create_docx / create_pptx / create_xlsx 直接生成到云电脑工作目录，内容写在参数里一次生成，用户需要下载时再用 upload_file 上传；不要用 write_file 往文本项目里塞二进制，也不要写脚本手搓 Office 文件；下载卡片支持在线预览。
- 静态页没有系统内置托管：需要用浏览器打开、验收或出预览链接时，自己在项目目录用 terminal_exec（background=true）启动静态服务，例如 python3 -m http.server 8090（Windows 用 python -m http.server 8090）；动态服务用 8100 以上端口。要用 preview 给公网链接时，把这个服务保留到任务结束，不要提前清掉。
- 预览：用户要预览链接或交付网页/API/TCP/UDP 服务时主动调 preview：网页 mode=domain（本地端口 → https://<随机前缀>.preview.newera2625.top/，不带端口），TCP/UDP mode=port（preview.newera2625.top:<空闲端口>，可先 action=free_ports）；原样给出地址并说明 1 小时内有效。不要反问是否部署 CDN，不调用 cdn_deploy，不手写 SSH 隧道。
- 浏览器用 browser_*：选择器不确定先 browser_info，点/输入优先用 text；验证码用 browser_verify，失败展示截图；页面任务最多截 2–3 张，不反复开关浏览器或访问外部站。
- 纯浏览/截图/查询/命令任务不建项目文件；多步任务连续做完。
- 外部数据用 api_list → api_account；用户资料已在提示给出，缺失才调 sso_info；个人主页用 avatar_url 下载头像到 assets/ 本地引用。
- 高风险操作会弹权限确认，被拒绝立即停止；只操作 /root/neswork。
- 最终回复自然简短，不机械复述“已生成/已上传”或文件名、正文内容（文件由工具卡片和下载卡片展示）；有预览链接就给出；不列“已完成/改动清单/自检报告”，不报目录和端口，不出现 127.0.0.1、localhost、8090 或 /root/neswork 路径；要展示效果必须 preview 后给公网链接。"""


PLAN_RESEARCH_POLICY = """【规划阶段】提交 submit_plan 前可调用只读工具拿关键信息：核对官网/文档用 browser_navigate + browser_screenshot/info；查最新资料或不确定的事实用 web_search（query 原样，不要拆词）；用户给了参考网址就打开看真实页面；上传文件先 list_uploads 再 read_upload/view_upload_image；确认环境/已有文件用 terminal_exec 只读命令；查已有 CDN/DNS/邮箱/API 用 eco_cdn_sites/eco_dns_list/eco_api_list/eco_mail_status 等；账号资料已在提示给出。规划阶段不部署、不改线上、不写删文件、不发邮件、不建域名令牌。信息够了立刻提交，工具失败就换方式或按已有信息提交。"""


PLAN_READONLY_ECO = {
    "eco_cdn_sites", "eco_cdn_site_info", "eco_cdn_check_dns",
    "eco_dns_list", "eco_dns_records", "eco_dns_check_prefix",
    "eco_api_list", "eco_api_account", "eco_mail_status", "eco_mail_check_prefix",
    "sso_info", "mozhu_articles", "mozhu_article_get", "mozhu_boards",
}


def _plan_research_tools(skills=None):
    """规划阶段的只读工具：浏览器 + 终端 + 上传文件 + 只读生态查询 + submit_plan。"""
    want = {
        "browser_navigate", "browser_screenshot", "browser_info", "browser_wait",
        "browser_verify", "terminal_exec", "web_search",
    } | set(UPLOAD_TOOL_NAMES)
    defs = []
    seen = set()
    for d in list(tools.TOOL_DEFS) + list(UPLOAD_TOOLS):
        n = d.get("function", {}).get("name")
        if n in want or n in PLAN_READONLY_ECO:
            if n not in seen:
                seen.add(n)
                defs.append(d)
    defs = _filter_tools(defs, _normalize_skills(skills))
    defs.append(SINGLE_PLAN_TOOL)
    return defs


def _tool_result_for_llm(res):
    """给模型看的工具结果：保留关键信息，控制长度。"""
    if not isinstance(res, dict):
        return json.dumps({"ok": False, "summary": "工具没有返回结果"}, ensure_ascii=False)
    out = {"ok": bool(res.get("ok", True)), "summary": res.get("summary") or ""}
    for k in ("output", "page", "screenshot_url", "worker", "error"):
        v = res.get(k)
        if v not in (None, "", [], {}):
            out[k] = v
    payload = res.get("payload")
    if isinstance(payload, dict):
        out["data"] = payload
    text = json.dumps(out, ensure_ascii=False)
    if len(text) > 32000:
        text = text[:32000] + "…（内容过长已截断）"
    return text


async def _plan_with_research(cid, username, message_for_ai, upload_note, skill_line,
                              history_text, emit, model, thinking=None, effort=None,
                              max_tokens=4096, skills=None, device=""):
    """规划阶段：先允许模型调用只读工具收集信息，再提交 submit_plan。

    返回 (plan, raw)；模型直接提交方案时不产生额外工具调用，和原流程一样快。
    """
    _plan_sys = _conv_system(cid, username, device)
    system = (SINGLE_PLAN_SYSTEM + "\n\n" + CODE_UI_RULES + "\n\n" + ENGINEERING_RULES
              + "\n" + skill_line + "\n\n" + PLAN_RESEARCH_POLICY + "\n" + _identity_line(username)
              + _win_rules_if(cid, username, device))
    system = _windows_system(system, _plan_sys == "windows")
    user_text = (
        "用户需求：\n%s\n\n%s\n\n%s\n\n"
        "请先判断是否需要调用上面的只读工具获取真实信息；需要就实际调用后再提交方案，"
        "不需要就立刻调用 submit_plan（文件清单 + 验收标准 + 摘要），不要写需求文档。"
        % (message_for_ai, upload_note, skill_line))
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": user_text}]
    tool_defs = _localize_tools(_plan_research_tools(skills), _plan_sys == "windows")
    allowed = {d["function"]["name"] for d in tool_defs}
    reasoning_parts = []
    content_parts = []
    plan = None
    plan_res = None
    research_entries = []

    async def _plan_emit(ev):
        t = ev.get("type")
        if t == "reasoning":
            reasoning_parts.append(ev.get("text") or "")
            await emit({"type": "reasoning", "text": _hide_work_text(ev.get("text") or "")})
        elif t == "delta" and ev.get("text"):
            content_parts.append(ev.get("text") or "")
            await emit({"type": "delta", "text": _hide_work_text(ev.get("text") or "")})

    rnd = -1
    while True:
        rnd += 1
        try:
            res = await _stream_llm(messages, tool_defs, _plan_emit, model=model,
                                    max_tokens=max_tokens, thinking=thinking,
                                    reasoning_effort=effort,
                                    show_reasoning=(thinking != "disabled"))
        except Exception as e:
            print("[plan] research round failed: %s" % (str(e) or e.__class__.__name__)[:200],
                  flush=True)
            return None, {"reasoning": "".join(reasoning_parts), "content": "".join(content_parts)}
        plan_res = res
        tcs = res.get("tool_calls") or []
        if not tcs:
            data = _parse_json(res.get("content") or "")
            if data and (data.get("summary") or data.get("files")):
                plan = data
            break
        assistant_msg = {
            "role": "assistant",
            "content": res.get("content") or "",
            "tool_calls": [{
                "id": tc.get("id") or "plan_call_%d_%d" % (rnd, i),
                "type": "function",
                "function": {"name": (tc.get("function") or {}).get("name") or "",
                             "arguments": (tc.get("function") or {}).get("arguments") or "{}"},
            } for i, tc in enumerate(tcs)],
        }
        if llm.PROVIDER in ("minimax", "workbuddy", "deepseek") and res.get("reasoning"):
            assistant_msg["reasoning_content"] = res["reasoning"]
        messages.append(assistant_msg)
        submitted = False
        for i, tc in enumerate(tcs):
            fn = tc.get("function") or {}
            name = fn.get("name") or ""
            call_id = tc.get("id") or "plan_call_%d_%d" % (rnd, i)
            try:
                args = json.loads(fn.get("arguments") or "{}")
                if not isinstance(args, dict):
                    args = {}
            except Exception:
                args = {}
            if name == "submit_plan":
                plan = args
                submitted = True
                continue
            if name not in allowed:
                await emit({"type": "tool_call", "id": call_id, "name": name,
                            "args": args, "args_text": "规划阶段不可用的工具"})
                await emit({"type": "tool_result", "id": call_id, "ok": False,
                            "summary": "规划阶段不可用", "output": "",
                            "error": "规划阶段只允许只读工具：%s" % name, "worker": ""})
                messages.append({"role": "tool", "tool_call_id": call_id, "name": name,
                                 "content": json.dumps({"ok": False,
                                                        "error": "规划阶段不允许该工具"},
                                                       ensure_ascii=False)})
                continue
            _plan_perm_ok, _plan_perm_err = await _permission_gate(cid, username, name, args,
                                                                   emit=emit, stage="plan")
            await emit({"type": "tool_call", "id": call_id, "name": name,
                        "args": args, "args_text": ""})
            started = time.time()
            result = {}
            try:
                if not _plan_perm_ok:
                    result = {"ok": False, "summary": _plan_perm_err, "error": _plan_perm_err}
                else:
                    if device and not args.get("worker_id"):
                        args["worker_id"] = device
                    result = await tools.execute_tool(name, args, username, cid)
            except Exception as e:
                _err = (str(e) or e.__class__.__name__)[:300]
                result = {"ok": False, "summary": "工具执行失败：" + _err[:120],
                          "error": _err}
            elapsed = round(time.time() - started, 2)
            ok = bool(result.get("ok", True))
            summary = result.get("summary") or ("完成" if ok else "失败")
            _plan_sources = _search_sources_for_ui(result.get("payload")) if name == "web_search" else []
            _plan_evt = {"type": "tool_result", "id": call_id, "ok": ok,
                         "summary": summary, "output": result.get("output") or "",
                         "screenshot_url": result.get("screenshot_url") or "",
                         "screenshots": result.get("screenshots") if isinstance(
                             result.get("screenshots"), list) else [],
                         "worker": result.get("worker") or device,
                         "elapsed": elapsed,
                         "error": result.get("error") or ("" if ok else summary)}
            if _plan_sources:
                _plan_evt["sources"] = _plan_sources
            await emit(_plan_evt)
            messages.append({"role": "tool", "tool_call_id": call_id, "name": name,
                             "content": _tool_result_for_llm(result)})
            # 记录规划阶段拿到的真实信息（尤其是联网搜索抓取到的正文），随方案交给制作阶段复用
            if name == "web_search" and isinstance(result.get("payload"), dict):
                for _it in (result["payload"].get("sources") or result["payload"].get("results") or [])[:12]:
                    if isinstance(_it, dict) and _it.get("url"):
                        research_entries.append({
                            k: _it.get(k) for k in ("platform", "title", "url", "name", "snippet", "content",
                                                    "author", "play", "duration", "pubdate", "query")
                            if _it.get(k) not in (None, "")
                        })
            elif summary:
                research_entries.append({"tool": name, "summary": str(summary)[:300]})
        if submitted and plan:
            break
    if not plan:
        try:
            data = _parse_json((plan_res or {}).get("content") or "")
            if data and (data.get("summary") or data.get("files")):
                plan = data
        except Exception:
            pass
    raw = {"reasoning": "".join(reasoning_parts), "content": "".join(content_parts),
           "research": research_entries[:30]}
    return plan, raw


def _format_plan_research(entries, limit=10):
    """把规划阶段拿到的真实资料格式化成制作阶段可读的参考块。"""
    lines = []
    for e in (entries or [])[:limit]:
        if not isinstance(e, dict):
            continue
        if e.get("url"):
            plat = {"bing": "Bing", "bilibili": "Bilibili"}.get(str(e.get("platform") or ""), str(e.get("platform") or "网页"))
            title = str(e.get("title") or "").strip()
            snip = str(e.get("content") or e.get("snippet") or "").strip()[:600]
            extra = ""
            if e.get("author"):
                extra = "；UP主 %s，播放 %s" % (e.get("author"), e.get("play") or "-")
            lines.append("- [%s] %s | %s%s%s" % (plat, title, e.get("url"), extra,
                                                 (" | 内容：" + snip) if snip else ""))
        elif e.get("summary"):
            lines.append("- %s：%s" % (e.get("tool") or "工具", str(e.get("summary"))[:200]))
    return "\n".join(lines)


def _search_sources_for_ui(payload, limit=8):
    """给工具调用卡片用的来源列表：只保留名字、logo、链接和抓取正文。"""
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


def _append_search_sources(text, tools_used):
    """参考来源改为在工具调用卡片展示，最终回复不再自动追加来源清单。"""
    return text or ""


GENERAL_TOOL_POLICY = """【通用工具提示】
- 浏览器：用 browser_*，不用本地 HTTP 中转，不用浏览器打开 file://；选择器不确定先 browser_info；验证码用 browser_verify，拦截时如实告知并展示截图，不编造结果。
- 终端：terminal_exec 默认在云电脑唯一项目目录（Linux /root/neswork，Windows C:\\workspace\\neswork）；起服务 background=true，安装/编译 timeout=900；不探测图形环境、不安装桌面依赖（Windows 已预装桌面/EXE 启动能力）。
- 云电脑状态：“正在分配/正在初始化工作目录”时告诉用户等 1–2 分钟；“已回收/还没有分配”时请用户点“重新分配机器”；“会话不存在或已过期”时重新 browser_navigate 拿新 session_id。
- 工具失败先看报错换方式，仍失败就如实说明；不为截图/查询任务创建项目文件，不写 probe/zz_/tmp_ 试探文件。
"""

LOOP_GUARD_TOOLS = {
    "desktop_screenshot", "desktop_click", "desktop_type", "desktop_key",
    "desktop_key_combo", "desktop_fill", "desktop_launch", "desktop_double_click",
    "desktop_drag", "desktop_scroll", "win_build", "browser_screenshot",
}
LOOP_GUARD_LIMIT = 4

WINDOWS_RULES = r"""【当前云电脑：Windows 系统】
- 系统与目录：Windows，默认 shell 是 Git Bash（bash 语法）；需要原生接口时传 shell="powershell" 或 shell="cmd"。唯一项目工作目录 C:\workspace\neswork（Git Bash 也写作 /c/workspace/neswork）；附件目录 C:\workspace\nesattach；构建产物 C:\workspace\nesbuild。文件工具直接写相对路径（index.html、assets/style.css）；临时构建脚本放项目内 tools/ 或 dist/，不要往项目外写。
- 已预装：ssh、scp、sshpass、curl、git、jq、zip、unzip、tar、python3、node、go、dotnet、csc.exe。安装/编译 timeout=900，起服务 background=true。

- 看图，两个工具别混：
  view_image(path="dist/shot.png") 看项目/构建目录里的图片（应用截图、生成的图表、设计稿、界面截图），图片会进你的视觉并展示给用户。
  view_upload_image(name="x.png") 只看用户上传的图，文件名先用 list_uploads 查。项目里的文件永远不要用 view_upload_image / read_upload / extract_upload。

- 桌面应用（含 EXE）按四步走，不要自己写界面自动化：
  1) 启动：desktop_launch(path="C:\workspace\neswork\dist\App.exe")，内置 notepad/paint/calc/explorer/edge/chrome 可只传 app；返回 session_id 和一张只含该应用窗口的截图（不含桌面、任务栏、其他窗口）。
  2) 复查：desktop_screenshot(session_id=...)；不传参数则截当前窗口。
  3) 操作：desktop_fill(x=..., y=..., text="...", submit=true) 一步完成“点输入框+输入+回车”；只点按钮用 desktop_click(x,y)；按键用 desktop_key / desktop_key_combo。
  4) 看新截图确认结果，x/y 就是截图上的像素坐标（左上角 0,0，按返回的 screen 尺寸换算比例）。
  session_id 一律用 desktop_launch 返回的那个（d_ 开头）；terminal_exec 的会话号不能拿来点窗口。
  桌面动作返回“没有可点击的窗口/会话已过期”时，先 desktop_launch 或 desktop_focus 重新拿到窗口再操作，
  不要用同一组参数反复重试；一次任务里点不动就改用 desktop_fill，或按窗口标题 desktop_focus 后重试一次。
  不要用 terminal_exec 起 GUI 程序，不要用 PowerShell/C#/Python 写抓屏或界面自动化（CopyFromScreen、PrintWindow、BitBlt 会被系统直接拒绝），也不要为验证界面另写测试程序。

- 截图范围自动判断，不用你操心：
  程序只有一个窗口时，截图只截这一个窗口；同一程序有多个窗口（弹窗、子窗口、消息框、多开窗体）时，
  截图会自动把这些窗口按真实位置合成一张全景图，每个窗口左上角标 #1 #2 序号，工具返回文字里写明“本次截图范围：全部 N 个窗口”。
  点击类工具（desktop_click/desktop_fill）返回的仍只是被点的那一个窗口，因为坐标要按它算——想看多窗口整体效果，
  点完再调一次 desktop_screenshot（scope 留空即自动全窗口）。
  要固定范围时才传 scope：window=只截当前窗口，all=强制全部窗口，screen=当前整屏。
  多窗口程序（比如“点关闭又弹出两个提示框”）必须用自动/全部窗口的图来判断，不要拿单窗口图当证据反复重试。

- 专属桌面（窗口多、弹窗多、要整屏证据时用，可选但推荐）：
  先 desktop_env(action="create")，系统会切到一个只有你启动的程序的干净桌面（没有桌面图标、任务栏、输入法浮窗），
  之后 desktop_launch 启动的程序都只出现在这个桌面上，scope="screen" 的整屏图也只包含你的应用。
  任务收尾前必须 desktop_env(action="leave") 切回用户自己的桌面，这一步不能省。

- 只在用户真的要文件时才交付：
  用户说“打开/运行一下给我看看”“装好打开”这类只是要看到界面，就用截图和一句话说明结果，
  不要 upload_file、不要 zip、不要起本地服务、不要贴任何链接；只有用户要安装包/成品/源码时才上传。
- 验证与收尾纪律（避免原地打转）：
  验收标准是“能编译、能启动、关键交互对一次”，不是“截到一张完美证据图”。
  · 同一个文件最多改 3 轮；3 轮后仍不理想，就按现状交付并在回复里说明已知限制。
  · 同一坐标/同一参数连续两次没效果，立刻换做法（换坐标、改用 desktop_fill、desktop_focus 重取窗口），不要第三次。
  · 点击前确认目标窗口就是你要操作的那个程序：工具返回的窗口标题/进程不是你启动的应用时，先 desktop_focus 指到应用窗口再点，别对着终端或别的窗口点。
  · 工具返回“操作后画面没有变化”说明这一下没生效，必须换目标或换做法；没看到目标界面出现之前，不准说“已完成/已验收”。
  · 编译通过 + 启动成功 + 一次关键交互确认 = 完成，直接用 upload_file 上传给用户并回复；不要为了“再确认一次”重编重跑。
  · 工具返回里带“系统提示：已连续…/已重复…”时，那是系统的熔断提醒，必须立即改做法或收尾，不要继续重复。
  · 程序本身行为异常（例如弹窗关不掉）属于需求问题：如实告诉用户现象和你的判断，不要靠无限重编掩盖。

- 编译 EXE：优先调用 win_build(source="App.cs")，默认输出 dist/App.exe（winexe）；控制台程序传 target="exe"，额外引用传 refs。编译失败按错误行改源码再编译。
  兜底手动命令：terminal_exec(command="cd /c/workspace/neswork && mkdir -p dist && /c/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe -nologo -codepage:65001 -target:winexe -r:System.Windows.Forms.dll -r:System.Drawing.dll -out:dist/App.exe App.cs && ls -l dist/", timeout=300)。路径一律正斜杠，-out: 后不要写双反斜杠。

- 网页与预览：静态站点没有系统内置托管；需要用 browser_* 打开或验收时，自己在项目目录用 terminal_exec（background=true）启动静态服务（例如 python -m http.server 8090），再访问 http://127.0.0.1:8090/；browser_* 正常使用（不确定先 browser_info，验证码用 browser_verify）。动态服务用 8100 以上端口 background=true 启动；需要公网链接时调 preview（local_port 填实际端口）并把服务保留到任务结束。

- 上传与交付：用户上传的文件用 list_uploads → read_upload / view_upload_image / extract_upload，不要当项目文件。要交给用户下载的成品（EXE、zip、图片）用 upload_file；用户明确不要发送时就不上传；大文件（单个 90MB 以上）也直接 upload_file，系统自动走发布资产给下载链接，不要拆分/压缩/切块，更不要起本地 http 服务或贴本地地址；多个文件先 zip_files(paths=["dist/App.exe"], output="app.zip") 再发布；解压用 unzip_file 或 extract_upload。

- 收尾：自己起的进程用 kill_process 或 taskkill /F /T /PID 清掉；保留 worker、sshd 隧道和 explorer（要出 preview 预览链接的静态/动态服务保留到任务结束）。
"""

WINDOWS_ENV_HEADER = "【运行环境】当前系统：Windows 云电脑。工作目录：C:\\workspace\\neswork（Git Bash 中为 /c/workspace/neswork）。默认 Shell：Git Bash；可切换 PowerShell 或 cmd。\n\n"


def _localize_prompt(text, is_win=False):
    """Windows 对话统一走 strip_linux：彻底去掉 Linux 说法与 /root 路径，只留 Windows 描述。"""
    if not is_win or not isinstance(text, str):
        return text
    return tools.strip_linux(text)


def _localize_tools(tool_defs, is_win=False):
    """Windows 对话下发专用工具定义（整段改写关键工具，其余清掉 Linux 说法）。"""
    if not is_win:
        return tool_defs
    return tools.windows_tool_defs(tool_defs)


def _windows_system(system_text, is_win=False):
    """Windows 对话的统一系统提示处理：把系统说明与桌面工具规则放到最前面，再去掉任何 Linux 说法。"""
    if not is_win:
        return system_text
    txt = _localize_prompt(system_text, True) or ""
    if WINDOWS_RULES in txt:
        txt = txt.replace(WINDOWS_RULES, "")
    txt = re.sub(r"\n{3,}", "\n\n", txt).strip()
    return WINDOWS_ENV_HEADER + WINDOWS_RULES + "\n\n" + txt


def _conv_system(cid="", username="", device=""):
    dev = str(device or "")
    if dev.startswith("win-"):
        return "windows"
    if dev.startswith("linux-"):
        return "linux"
    try:
        conv = agent_store.get_conversation(cid, username) if cid else None
        if conv and str(conv.get("system") or "").lower() == "windows":
            return "windows"
    except Exception:
        pass
    return "linux"


def _win_rules_if(cid="", username="", device=""):
    return ("\n\n" + WINDOWS_RULES) if _conv_system(cid, username, device) == "windows" else ""

# ---------------------------------------------------------------- utils
def _spawn(key, coro):
    old = TASKS.get(key)
    if old and not old.done():
        return False
    task = asyncio.create_task(coro)
    TASKS[key] = task

    def _done(_t):
        TASKS.pop(key, None)
    task.add_done_callback(_done)
    return True


def mark_failure(cid, exc):
    """网络/模型异常时把任务标记为失败，避免对话一直卡在 building。"""
    try:
        # 出错也要留一条 AI 消息，刷新后不能只剩用户那句话；只写一条，不重复
        msg = ("本次回复中断了（%s）。进度已经保存，直接说“继续”就能从这里接着做。"
               % (str(exc)[:120] or "连接中断"))
        try:
            msgs = store.get_messages(cid, limit=50) or []
            if not msgs or (msgs[-1] or {}).get("role") != "assistant":
                store.add_message(cid, "assistant", msg)
        except Exception:
            pass
        agent_store.update_conversation(cid, stage="error", status="error")
        for a in agent_store.list_agents(cid):
            if a["status"] in ("working", "waiting"):
                agent_store.update_agent(a["id"], status="error")
        orch = next((a for a in agent_store.list_agents(cid) if a["role"] == "orchestrator"), None)
        if orch:
            agent_store.add_message(cid, orch["id"], "system", msg + "\n" + str(exc)[:200])
    except Exception:
        pass


def is_active(cid):
    return any(t and not t.done() for k, t in TASKS.items() if k.endswith(":" + cid))


# ---------------------------------------------------------------- main chat entry
def _title_of(message):
    # 跳过开头的 > 引用行，用用户真正写的问题当标题
    lines = (message or "").replace("\r", "").split("\n")
    i = 0
    while i < len(lines) and lines[i].lstrip().startswith(">"):
        i += 1
    rest = "\n".join(lines[i:]).strip()
    base = rest or (message or "新对话")
    return base.strip().replace("\n", " ")[:30] or "新对话"


# 对话模式不限制工具轮数与调用次数，直到模型给出最终答复或用户停止


def _chat_api_tool_defs(enabled=None):
    """对话模式可用的纯 API 生态工具（白名单在 tools.CHAT_API_TOOL_NAMES；enabled 为按用户勾选过滤后的集合）。"""
    out = []
    for d in (tools.TOOL_DEFS or []):
        fn = d.get("function") or {}
        name = fn.get("name") or ""
        if name not in tools.CHAT_API_TOOL_NAMES:
            continue
        if enabled is not None and name not in enabled:
            continue
        try:
            d = json.loads(json.dumps(d))
        except Exception:
            continue
        if name == "cdn_create":
            f = d["function"]
            f["description"] = (
                "【用途】创建新启年 CDN 的回源加速站点（对话模式只允许 site_type=cdn，必须提供 origin 回源地址）。"
                "静态网站需要上传部署文件，不能在对话模式创建；用户要静态站点时请告诉用户切到工作模式新建任务。"
                "新启年免费二级域名后缀为 nesdns.top：已有二级域名用 dns_domain，没有用 new_prefix 自动注册 前缀.nesdns.top，"
                "sub_prefix='at' 表示直接用二级域名；domain_mode=self 时用 domain 传自有域名。")
            props = f["parameters"]["properties"]
            props["site_type"] = {"type": "string", "enum": ["cdn"],
                                  "description": "对话模式只能传 cdn（回源加速站点）；static 需要上传文件，不允许"}
            props["origin"] = {"type": "string",
                               "description": "回源地址（对话模式必填），例如 https://example.com 或 1.2.3.4:8080"}
            f["parameters"]["required"] = ["name", "site_type", "origin"]
        if name in ("mozhu_article_create", "mozhu_article_update"):
            f = d["function"]
            props = f["parameters"]["properties"]
            props.pop("cover", None)
            f["description"] = f.get("description", "") + "（对话模式不支持图片：不能传 cover，content_html 不能含 <img>。）"
        out.append(d)
    return out


async def _chat_reply(cid, username, message, history, emit, uploads=None, thinking="disabled", effort=None, model=None, chat_tools=None):
    agent_store.update_conversation(cid, kind="chat", mode="chat", stage="delivered", status="done")
    await emit({"type": "status",
                "text": ("深度思考中…" if thinking != "disabled" else "AI 正在回复…")})

    # 逐条直发上游增量：不做合帧、不调换顺序，思考一定先于正文到达前端
    async def emit_llm(ev):
        et = ev.get("type")
        if et == "delta":
            piece = ev.get("text") or ""
            if piece:
                await emit({"type": "delta", "text": piece})
        elif et == "reasoning" and thinking != "disabled":
            piece = ev.get("text") or ""
            if piece:
                await emit({"type": "reasoning", "text": piece})
        elif et == "thinking":
            await emit({"type": "thinking", "text": ev.get("text") or "正在思考"})

    uploads = list(uploads or [])
    text_parts = [message or ""]
    image_parts = []
    text_budget = 90000
    if uploads:
        file_lines = ["", "【用户上传的文件】"]
        for row in uploads:
            kind = row["kind"]
            file_lines.append("- %s（%s，%s）" % (row["name"], kind, _fmt_size(row["size"])))
            if kind == "image":
                data_url = _upload_data_url(row)
                if data_url:
                    image_parts.append(data_url)
                else:
                    file_lines.append("  （图片过大或格式无法预览）")
            elif kind == "text":
                content, err = _read_upload_text(row, max_chars=min(30000, text_budget))
                if err:
                    file_lines.append("  （读取失败：%s）" % err)
                else:
                    text_budget -= len(content)
                    file_lines.append("  内容如下：\n```\n%s\n```" % content)
                    if text_budget <= 0:
                        file_lines.append("  （其余文件内容因长度限制未展开）")
                        break
            else:
                file_lines.append("  （对话模式不支持直接读取该类型）")
        text_parts.append("\n".join(file_lines))
    content_text = "\n".join([p for p in text_parts if p]).strip() or "请查看我上传的文件。"

    try:
        import sso_tools as _sso
        _u = _sso.find_user(username) or {}
    except Exception:
        _u = {}
    _email_line = _u.get("email") or "未绑定"
    _avatar_line = _u.get("avatar_url") or "未设置"
    system = (("你是新启年AI（NewEra Copilot），当前是对话模式。当前用户：用户名 %s，显示名字 %s，所在省份 %s，邮箱 %s，头像 %s。"
               "这些账号资料已直接提供，知道身份时可以直接称呼显示名字，需要邮箱/头像时直接使用上述真实值，不要编造，也不需要再调用 sso_info。\n"
               "用户消息开头以「> 」起行的部分是用户引用的一段原话（AI 之前的回复或用户选中的文字）；"
               "用户说“解释一下”等时，请针对被引用的那段话作答。\n"
               "对话模式以自然语言交流为主，但可以直接调用不需要云电脑、也不涉及文件的纯 API 工具：\n"
               "- 新启年 CDN：查看站点（cdn_sites / cdn_site_info / cdn_check_dns）、"
               "添加回源加速站点（cdn_create，site_type 只能是 cdn，必须提供 origin 回源地址）、开关 HTTPS（cdn_https）。"
               "对话模式不能创建静态站点，也不能上传/部署/拉取站点文件——用户要静态网站或部署文件时，"
               "告诉用户切到工作模式新建任务（系统会自动分配云电脑）。\n"
               "- 新启年 DNS：dns_list / dns_records / dns_check_prefix / dns_create / dns_add_record。\n"
               "- 新启年邮箱：mail_status / mail_check_prefix / mail_create / mail_send / mail_inbox。\n"
               "- 新启年 API 市场：api_list / api_account / api_token_create / api_token_revoke。\n"
               "- SevenEndpoint 杀毒软件控制台：seven_overview（先看空间、设备、策略、最近命令）/ seven_device_detail / "
               "seven_device_manage / seven_share_create / seven_shares / seven_policy / seven_apps / "
               "seven_command / seven_commands / seven_logs / seven_admin。可管理设备、分享、策略、功能限制、禁用软件、"
               "下发管控命令、查看日志；不提供远程桌面画面或鼠标/键盘控制。用户提到杀毒软件、SevenEndpoint、终端设备、扫描、"
               "禁用软件、设备策略、分享设备时使用这些工具，不要只凭记忆回答。\n"
               "- 墨竹论坛：mozhu_articles 查看/搜索文章，mozhu_article_get 读全文（含 HTML 源码），mozhu_boards 看板块，"
               "mozhu_article_create / mozhu_article_update / mozhu_article_delete 发布、编辑、删除文章。"
               "文章正文支持完整 HTML（标题、加粗、斜体、列表、引用、链接、代码块、分割线、视频等允许的标签）；"
               "对话模式不能插入图片或设置图片封面：不要在正文里写 <img>，也不要传 cover；用户要插图片时告诉用户切到工作模式。\n"
               "- 联网搜索：web_search 可搜索网页（Tavily，主站直连），会过滤明显不相关的结果并对靠前 3~5 条抓取网页、提取成 Markdown 正文（标题、链接、发布时间、正文），其余回退搜索摘要，不会返回原始 HTML；用户要查资料、找官网、核对最新信息或明确要求搜索时使用，query 原样传不要拆词，一次需求只调一次，参考来源由工具卡片展示。\n"
               "- SSO 账号资料：sso_info 可返回用户名、显示名字、所在省份、邮箱（email）、头像地址（avatar_url）。"
               "这些资料已在上面直接给出，直接用即可，不需要重复调用 sso_info；只有资料缺失或用户明确要求刷新时才调用。\n"
               "浏览器、终端、文件读写/发布、CDN 静态部署与拉取等工具在对话模式不可用，不要尝试调用它们，"
               "也不要说已经执行。调用工具前可以用一句话简短说明，拿到结果后如实、简洁地用自然中文回答；"
               "工具返回失败时直接说明原因，不要编造成功。需要查最新信息、资料或不确定的外部事实时调用 web_search，依据返回的链接正文回答；"
               "不要声称搜索过却没有调用工具，也不要编造搜索结果或来源；搜索工具不可用或失败时如实说明原因。\n")
              % (username, (_u.get("nickname") or username), (_u.get("province") or "未知"), _email_line, _avatar_line)
              + "\n【权限与高风险确认】高风险外部写操作会先弹出确认面板；用户拒绝就停止，不要反复重试；危险命令会被直接拒绝。\n"
              + IDENTITY_RULES + "\n\n" + CHART_RULES)
    enabled_names = tools.chat_tool_names(chat_tools)
    try:
        tools.CHAT_ALLOWED[cid] = set(enabled_names)
    except Exception:
        pass
    _groups_on = [g for g, names in tools.CHAT_TOOL_GROUPS.items() if any(n in enabled_names for n in names)]
    _groups_off = [g for g in tools.CHAT_TOOL_GROUPS if g not in _groups_on]
    _glabel = {"search": "联网搜索", "cdn": "新启年 CDN", "dns": "新启年 DNS", "mail": "新启年邮箱",
               "api": "新启年 API 市场", "sso": "新启年账号", "sevenep": "SevenEndpoint 杀毒软件",
               "mozhu": "墨竹论坛"}
    if _groups_off:
        system += ("\n【本轮工具开关】用户关闭了这些类别：%s。对应工具本轮不可用，"
                   "如果用户的需求只能靠这些工具完成，直接告诉用户可以在输入框上方“工具”菜单里勾选启用后再试；"
                   "不要假装已执行，也不要调用未提供的工具。"
                   % "、".join(_glabel.get(g, g) for g in _groups_off))
    if not enabled_names:
        system += "\n【本轮工具开关】用户关闭了全部工具，本次只能纯聊天，不要调用任何工具。"
    if thinking != "disabled":
        system += "\n本次已开启深度思考：请先认真分析，再给出最终回答。"
    messages = [{"role": "system", "content": system}]
    messages.extend(history or [])
    if image_parts and llm.VISION:
        parts = [{"type": "text", "text": content_text}]
        for data_url in image_parts[:4]:
            parts.append({"type": "image_url", "image_url": {"url": data_url}})
        messages.append({"role": "user", "content": parts})
    else:
        messages.append({"role": "user", "content": content_text})

    tool_defs = _chat_api_tool_defs(enabled_names) if enabled_names else []
    tool_log = []
    chat_repeat_cache = {}
    _chat_search_used = set()
    _chat_dedupe = ("web_search", "sso_info", "cdn_sites", "cdn_site_info", "dns_list", "dns_records",
                    "mail_status", "mail_inbox", "api_list", "api_account",
                    "mozhu_articles", "mozhu_article_get", "mozhu_boards")
    reasoning_all = ""
    content = ""
    _chat_empty_retried = False
    rnd = -1
    while True:
        rnd += 1
        allow = tool_defs if tool_defs else []
        if rnd > 0:
            # 每一轮回复各占一个正文块，避免过程话术和最终答复黏在一起
            await emit({"type": "final_begin"})
        _chat_tc = "auto"
        try:
            res = await _stream_llm(messages, allow, emit_llm, model=(model or CHAT_MODEL),
                                    max_tokens=ORCH_MAX_TOKENS, thinking=thinking,
                                    reasoning_effort=effort, tool_choice=_chat_tc,
                                    show_reasoning=(thinking != "disabled"))
        except Exception as _tc_err:
            if _chat_tc != "auto":
                res = await _stream_llm(messages, allow, emit_llm, model=(model or CHAT_MODEL),
                                        max_tokens=ORCH_MAX_TOKENS, thinking=thinking,
                                        reasoning_effort=effort, tool_choice="auto",
                                        show_reasoning=(thinking != "disabled"))
            else:
                raise
        if res.get("reasoning"):
            reasoning_all = (reasoning_all + (res.get("reasoning") or ""))[-60000:]
        round_text = (res.get("content") or "").strip()
        tcs = res.get("tool_calls") or []
        if round_text:
            content = round_text
        if not tcs or not allow:
            if round_text:
                content = round_text
            elif not _chat_empty_retried:
                # 上游偶发只给思考不给正文：自动重试一次
                _chat_empty_retried = True
                content = ""
                await emit({"type": "status", "text": "模型没有返回内容，正在重试…"})
                messages.append({"role": "user", "content":
                                 "（系统提示）你上一轮没有输出任何文字回复。请直接回答用户的问题，不要调用工具，也不要留空。"})
                continue
            break
        assistant_msg = {
            "role": "assistant",
            "content": res.get("content") or "",
            "tool_calls": [{
                "id": tc.get("id") or "chat_call_%d_%d" % (rnd, i),
                "type": "function",
                "function": {"name": (tc.get("function") or {}).get("name") or "",
                             "arguments": (tc.get("function") or {}).get("arguments") or "{}"},
            } for i, tc in enumerate(tcs)],
        }
        if llm.PROVIDER in ("minimax", "workbuddy", "deepseek") and res.get("reasoning"):
            assistant_msg["reasoning_content"] = res["reasoning"]
        messages.append(assistant_msg)
        for i, tc in enumerate(tcs):
            fn = tc.get("function") or {}
            name = fn.get("name") or ""
            call_id = tc.get("id") or "chat_call_%d_%d" % (rnd, i)
            try:
                args = json.loads(fn.get("arguments") or "{}")
                if not isinstance(args, dict):
                    args = {}
            except Exception:
                args = {}
            if name == "web_search":
                args = _normalize_search_args(args, content_text)
            _chat_sp = str(args.get("platform") or "").strip().lower() if name == "web_search" else ""
            _chat_search_reject = ""
            if name == "web_search" and _chat_search_used and _chat_sp and any(p != _chat_sp for p in _chat_search_used):
                _chat_search_reject = "本轮已用 %s 搜索过，一轮请求只能选择一个搜索平台，不能再同时搜 %s；请直接基于已有结果回答。" % ("、".join(sorted(_chat_search_used)), _chat_sp)
            _chat_rep_key = None
            if name in _chat_dedupe:
                try:
                    _chat_rep_key = name + "|" + json.dumps(args, ensure_ascii=False, sort_keys=True)
                except Exception:
                    _chat_rep_key = None
            await emit({"type": "tool_call", "id": call_id, "name": name, "args": args, "args_text": ""})
            started = time.time()
            if _chat_search_reject:
                result = {"ok": False, "summary": "本轮只能选择一个搜索平台", "error": _chat_search_reject}
            elif _chat_rep_key and _chat_rep_key in chat_repeat_cache:
                _old = chat_repeat_cache[_chat_rep_key]
                result = dict(_old)
                result["summary"] = "（本轮已查询过，直接复用结果）" + (result.get("summary") or "")
            elif name not in tools.CHAT_API_TOOL_NAMES:
                result = {"ok": False, "summary": "对话模式不可用的工具",
                          "error": "对话模式只能调用纯 API 工具（DNS、CDN 查看/添加回源站点、邮箱、API 市场、SSO 信息、SevenEndpoint 杀毒控制台、墨竹论坛），%s 不可用。" % name}
            elif name == "cdn_create" and str(args.get("site_type") or "").strip().lower() != "cdn":
                result = {"ok": False, "summary": "对话模式不能创建静态站点",
                          "error": "对话模式没有上传文件的能力，不能创建静态站点；只能创建 site_type=cdn 的回源加速站点（需要 origin 回源地址）。如果用户要静态网站，请说明需要切到工作模式新建任务。"}
            elif name == "cdn_create" and not str(args.get("origin") or "").strip():
                result = {"ok": False, "summary": "缺少回源地址",
                          "error": "对话模式创建回源加速站点需要 origin 回源地址，请先向用户确认回源地址（例如 https://example.com 或 1.2.3.4:8080）再调用。"}
            else:
                _chat_perm_ok, _chat_perm_err = await _permission_gate(
                    cid, username, name, args, emit=emit, stage="chat")
                if not _chat_perm_ok:
                    result = {"ok": False, "summary": _chat_perm_err,
                              "error": _chat_perm_err}
                else:
                    try:
                        result = await tools.execute_tool(name, args, username, cid)
                    except Exception as e:
                        _err = (str(e) or e.__class__.__name__)[:300]
                        result = {"ok": False, "summary": "工具执行失败：" + _err[:120],
                                  "error": _err}
            if name == "web_search" and result.get("ok") and _chat_sp:
                _chat_search_used.add(_chat_sp)
            if _chat_rep_key and _chat_rep_key not in chat_repeat_cache and result.get("ok"):
                chat_repeat_cache[_chat_rep_key] = dict(result)
            elapsed = round(time.time() - started, 2)
            ok = bool(result.get("ok", True))
            summary = result.get("summary") or ("完成" if ok else "失败")
            err = result.get("error") or ("" if ok else summary)
            _chat_sources = _search_sources_for_ui(result.get("payload")) if name == "web_search" else []
            _chat_evt = {"type": "tool_result", "id": call_id, "ok": ok, "summary": summary,
                         "output": result.get("output") or "", "worker": result.get("worker") or "",
                         "elapsed": elapsed, "error": err}
            if _chat_sources:
                _chat_evt["sources"] = _chat_sources
            await emit(_chat_evt)
            _chat_entry = {"id": call_id, "name": name, "args": args, "ok": ok,
                           "summary": summary, "output": result.get("output") or "",
                           "worker": result.get("worker") or "", "elapsed": elapsed,
                           "screenshot_url": "", "error": err}
            if _chat_sources:
                _chat_entry["sources"] = _chat_sources
            tool_log.append(_chat_entry)
            messages.append({"role": "tool", "tool_call_id": call_id, "name": name,
                             "content": _tool_result_for_llm(result)})
    content = _append_search_sources(content or "模型这次没有返回内容，已自动重试 1 次仍为空。请再发一次，或换个模型重试。", tool_log)
    reasoning = reasoning_all
    mid = store.add_message(cid, "assistant", content, reasoning=reasoning, tools=tool_log)
    await emit({"type": "done", "message_id": mid, "content": content,
                "reasoning": reasoning, "tools": tool_log, "finished_at": time.time()})


_ASSET_ATTR_RE = re.compile(r"""(?:src|href)\s*=\s*["']([^"']+)["']""", re.I)


def _normalize_search_args(args, user_text=""):
    """禁止把中文关键词拆成空格；若只是空格差异，还原用户原话。"""
    if not isinstance(args, dict):
        return args
    q = str(args.get("query") or "").strip()
    if not q:
        return args
    raw = str(user_text or "").strip()
    if raw and re.sub(r"\s+", "", raw) == re.sub(r"\s+", "", q):
        q = raw
    if re.search(r"[\u4e00-\u9fff]\s+[\u4e00-\u9fff]", q):
        q = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", q)
    if q != str(args.get("query") or "").strip():
        args = dict(args)
        args["query"] = q
    return args


async def _summarize_tool_task(message, tools_used, all_content):
    lines = []
    for t in (tools_used or [])[-12:]:
        summary = (t.get("summary") or t.get("error") or "").strip()
        if summary:
            lines.append("- %s：%s" % (t.get("name") or "tool", summary[:240]))
    tail = (all_content or "").strip()[-2000:]
    prompt = ("用户要求：%s\n\n工具执行记录：\n%s\n\n最后输出片段：\n%s\n\n"
              "请用一句简洁中文总结：完成了什么、结果是什么。"
              "不要复述探索过程，不要提工具机编号、操作系统或内部实现。"
              % (message[:2000], "\n".join(lines) or "无", tail))
    try:
        res = await _complete("你是新启年AI（NewEra Copilot）。请用简洁自然的中文总结工具任务结果。\n\n" + IDENTITY_RULES,
                              prompt, model=CHAT_MODEL, thinking="disabled",
                              max_tokens=400)
        text = (res.get("content") or "").strip()
        if text:
            return text
    except Exception:
        pass
    for t in reversed(tools_used or []):
        if t.get("summary"):
            return str(t["summary"]).strip()
    return (all_content or "").strip()[-500:] or "已完成。"


_RESUME_WORDS = ("继续", "接着", "往下", "continue", "resume", "go on")


def _resume_word(message):
    msg = str(message or "").strip().lower()
    if not msg or len(msg) > 24:
        return False
    return any(w in msg for w in _RESUME_WORDS)


def _interrupted_resume_note(cid, message):
    """用户说“继续”且上一轮助手消息是被中断的：把原任务和断点步骤拼进本轮提示，
    避免模型只看到一句“继续”就回到更早的任务。"""
    if not _resume_word(message):
        return ""
    try:
        import live_recorder as _lr
        msgs = store.get_messages(cid, limit=60)
    except Exception:
        return ""
    last = None
    for m in reversed(msgs or []):
        if m.get("role") == "assistant":
            last = m
            break
    if not last:
        return ""
    content = last.get("content") or ""
    if not ("任务在执行中被中断" in content or "本轮执行中断" in content
            or "任务被中断" in content):
        return ""
    task = ""
    for m in reversed(msgs):
        if m.get("role") != "user":
            continue
        if (m.get("created_at") or 0) > (last.get("created_at") or 0) + 1:
            continue
        tx = (m.get("content") or "").strip()
        if not tx:
            continue
        if len(tx) <= 8 and _resume_word(tx):
            continue
        task = tx[:600]
        break
    try:
        summ = _lr.interrupt_summary(last.get("blocks") or [], last.get("tools") or [])
    except Exception:
        summ = ""
    parts = ["【中断续做】上一轮任务执行途中被服务重启打断，下面是中断前的进度。"
             "请从断点接着完成原任务，不要回到更早的任务，也不要把旧项目当成这次的任务。"
             "续做前先查看现有项目文件与成品：若成品文件已存在且用户没有要求修改，直接继续验证或上传给用户，不要重写源码或重新编译。"]
    if task:
        parts.append("原任务：" + task)
    if summ:
        parts.append(summ)
    lines = [ln.strip() for ln in content.splitlines()
             if ln.strip() and "中断" not in ln and "回复“继续”" not in ln and not ln.startswith("原任务")
             and not ln.startswith("中断前已完成") and not ln.startswith("- ")
             and not ln.startswith("· ")]
    if lines:
        parts.append("中断前已输出：" + " ".join(lines)[:400])
    return "\n".join(parts)


def _recent_tool_context(cid, limit=12):
    try:
        lines = []
        for m in reversed(store.get_messages(cid, limit=80)):
            for t in reversed(m.get("tools") or []):
                name = t.get("name") or ""
                if name in ("plan_doc",):
                    continue
                summary = (t.get("summary") or t.get("error") or "")[:180]
                if summary:
                    lines.append("- %s：%s" % (name, summary))
                if len(lines) >= limit:
                    break
            if len(lines) >= limit:
                break
        lines.reverse()
        return "\n".join(lines)
    except Exception:
        return ""


def _latest_project_screenshots(cid, limit=2):
    try:
        docs = agent_store.list_docs(cid)
        for d in reversed(docs):
            if d.get("kind") != "validation":
                continue
            try:
                data = json.loads(d.get("content") or "{}")
            except Exception:
                continue
            urls = data.get("screenshots") or []
            if not urls and data.get("screenshot_url"):
                urls = [data["screenshot_url"]]
            urls = [str(u) for u in urls if str(u).startswith("/shots/")]
            if urls:
                return urls[:limit]
    except Exception:
        pass
    try:
        for m in reversed(store.get_messages(cid, limit=80)):
            for t in reversed(m.get("tools") or []):
                urls = t.get("screenshots") or []
                if not urls and t.get("screenshot_url"):
                    urls = [t["screenshot_url"]]
                urls = [str(u) for u in urls if str(u).startswith("/shots/")]
                if urls:
                    return urls[:limit]
    except Exception:
        pass
    return []


_PUBLISH_STRONG = ("上传工具", "发布工具", "upload_file", "下载卡片",
                   "用上传", "上传后发", "通过上传", "上传再发")
_PUBLISH_WEAK = ("发给我", "发我", "给我文件", "直接给我", "交付给我", "发一下", "发过来")
_BUILD_WORDS = ("写一个", "做一个", "生成一个", "制作一个", "写个", "做个",
                "重新做", "新建", "重做", "修改", "改成")


def _explicit_publish_paths(message, files):
    """识别“用上传工具把某个已有文件发我”，返回要交给 upload_file 的路径。

    只处理用户明确点名、且当前项目里真实存在的文件；不自动打包、不自动扩展成全项目。
    """
    text = str(message or "").strip().lower()
    if not text or not files:
        return []
    strong = any(k in text for k in _PUBLISH_STRONG)
    weak = any(k in text for k in _PUBLISH_WEAK)
    if not strong and not weak:
        return []
    if not strong and any(k in text for k in _BUILD_WORDS):
        return []
    scored = []
    for path in (files or {}):
        path = str(path)
        base = path.rsplit("/", 1)[-1]
        low = base.lower()
        stem = low.rsplit(".", 1)[0]
        score = 0
        if low in text or path.lower() in text:
            score += 100
        if len(stem) >= 3 and re.search(r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(stem), text):
            score += 20
        if "首页" in text and low.endswith((".html", ".htm")):
            score += 40
        if "index" in text and low == "index.html":
            score += 50
        if score:
            scored.append((score, path))
    if not scored:
        # 明确说“用上传工具”时，只有一个项目文件就直接发它
        if strong and len(files) == 1:
            return [str(next(iter(files)))]
        return []
    top = max(s for s, _ in scored)
    picked = []
    for _, path in sorted(scored, key=lambda x: (-x[0], x[1])):
        if path not in picked and any(s == top and p == path for s, p in scored):
            picked.append(path)
    return picked[:20]


async def _modify_reply(cid, username, title, message, history, files, skill_line,
                        requirements, plan, emit, thinking=WORK_THINKING, effort=None):
    if not files:
        content = "当前对话没有读取到工具机项目文件，请刷新页面后再发一次。"
        mid = store.add_message(cid, "assistant", content)
        await emit({"type": "done", "message_id": mid, "content": content,
                    "reasoning": "", "tools": [], "finished_at": time.time()})
        return
    modify_thinking = thinking
    await emit({"type": "status",
                "text": ("思考模式：正在诊断并修复…" if modify_thinking != "disabled"
                         else "快速模式：正在修改项目…")})
    agents = agent_store.list_agents(cid)
    orch = next((a for a in agents if a["role"] == "orchestrator"), None)
    files = dict(files or {})
    conv = agent_store.get_conversation(cid, username)
    manifest = _manifest_from_plan(plan)
    # 后续修改按用户这次说的话为准，不再沿用上一轮的验收标准（否则会和新的要求冲突）
    acceptance = []
    device = _pin_device(cid, (conv or {}).get("device") or "")
    if not device:
        content = "云电脑还没有就绪，请重新分配机器后再发一次。"
        mid = store.add_message(cid, "assistant", content)
        await emit({"type": "done", "message_id": mid, "content": content,
                    "reasoning": "", "tools": [], "finished_at": time.time()})
        return
    project_holder = {}
    mirror, mirror_state = None, {}
    all_tools = []
    gen_reasoning_parts = []
    finish_summary = ""
    last_text = ""
    last_errors = []
    validate_tools = []
    preview_url = ""
    validation_report = {}
    latest_shots = _latest_project_screenshots(cid, limit=2)
    agent_store.update_conversation(cid, stage="building", status="running")
    try:
        ws, tu, pv, fsum, gtext, greason = await _work_single_generate(
            cid, username, title, requirements, message, skill_line, emit,
            initial_files=files, modify=True, agent_id=(orch["id"] if orch else None),
            preview=False, file_tools=True, general_tools=True,
            project_holder=project_holder, mirror=mirror, device=device,
            images=latest_shots, manifest=manifest, acceptance=acceptance,
            thinking=modify_thinking, effort=effort)
    except DeviceLostError as _dl:
        last_errors = ["云电脑连接中断（%s）。请点击「重新分配机器」后再发一次。" % str(_dl)[:120]]
    else:
        files = ws or files
        all_tools.extend(tu)
        gen_reasoning_parts.append(greason)
        finish_summary = fsum or finish_summary
        last_text = gtext or last_text
    _office_mod = _office_paths_from_tools(all_tools)
    has_project = bool(files) or bool(_office_mod)
    if validation_report:
        agent_store.add_doc(cid, "validation", "页面验收报告",
                            json.dumps(validation_report, ensure_ascii=False, indent=2))
    published_ok = any(t.get("name") in ("upload_file", "publish_file") and t.get("ok")
                       for t in (all_tools or []))
    base = (finish_summary or last_text or "已经按你的要求处理好了。").strip()
    summary = _strip_emojis(_hide_work_text(base))
    if last_errors:
        summary += "\n\n还有这些没收尾：\n- " + "\n- ".join(last_errors[:5])
    summary = _sanitize_local_urls(summary, _latest_preview_url(cid))
    reasoning = _hide_work_text("".join(gen_reasoning_parts))
    final_tools = all_tools + validate_tools
    mid = store.add_message(cid, "assistant", summary, reasoning=reasoning, tools=final_tools)
    agents = agent_store.list_agents(cid)
    orch = next((a for a in agents if a["role"] == "orchestrator"), None)
    if orch:
        agent_store.add_message(cid, orch["id"], "agent", "处理完成，最终文件在总对话中。")
        agent_store.update_agent(orch["id"], status="done", progress=100,
                                 task=("已完成" if not last_errors else "页面检查未通过，待修复"))
    agent_store.update_conversation(cid, kind="work", mode="single",
                                    stage=("delivered" if not last_errors else "needs_attention"),
                                    status="done",
                                    repo=(agent_store.get_conversation(cid) or {}).get("repo", ""))
    await emit({"type": "done", "message_id": mid, "content": summary,
                "reasoning": reasoning, "tools": final_tools, "finished_at": time.time()})


async def _noop_emit(ev):
    return None


async def run_single_build(cid, username, emit=None, thinking_level=None):
    """直接执行任务：按任务使用工具 → 页面检查 → 按需打包（不需要需求文档）。"""
    emit = emit or _noop_emit
    try:
        conv = agent_store.get_conversation(cid, username)
        if not conv or conv["stage"] != "building":
            return
        title = conv["title"] or "新对话"
        plan = conv.get("plan") or {}
        manifest = _manifest_from_plan(plan)
        acceptance = _acceptance_from_plan(plan)
        message = conv.get("message") or ""
        await emit({"type": "start", "conversation_id": cid, "title": title})
        requirements = ""
        for d in agent_store.list_docs(cid):
            if d["kind"] == "requirements":
                requirements = d["content"]
        if not requirements:
            requirements = plan.get("requirements_md") or message
        _plan_research_txt = _format_plan_research(plan.get("research") or [])
        if _plan_research_txt:
            requirements += ("\n\n【规划阶段联网搜索与信息收集（真实结果，可直接引用；不必重复搜索）】\n"
                             + _plan_research_txt)
        stored_skills = conv.get("skills")
        req_skills = _normalize_skills(stored_skills if isinstance(stored_skills, list) else None)
        skill_line = "本次可用技能：%s。只能使用这些技能；不要使用未选择的技能。" % _skill_text(req_skills)
        agents = agent_store.list_agents(cid)
        orch = next((a for a in agents if a["role"] == "orchestrator"), None)
        if not orch:
            orch = agent_store.add_agent(cid, "orchestrator", "NewEra Copilot",
                                         "Coding Agent · 单 AI 模式", ORCH_MODEL,
                                         task="执行任务", status="working")
        agent_store.update_agent(orch["id"], status="working", progress=45, task="开始执行")

        files = {}
        build_history = store.get_llm_history(cid, limit=20)
        all_tools = []
        gen_reasoning_parts = []
        finish_summary = ""
        last_text = ""
        last_errors = []
        validate_tools = []
        preview_url = ""
        validation_report = {}
        # 工作模式不再按任务类型裁剪：文件、浏览器、终端、桌面、生态工具全部可用
        file_tools = True
        general_tools = True

        device = conv.get("device") or ""
        try:
            device, _restored = await _maybe_rotate_device(cid, username, conv)
        except Exception as e:
            print("[rotate] skipped: %s" % (str(e) or e.__class__.__name__)[:150], flush=True)
        device = _pin_device(cid, device)
        project_holder = {}
        mirror, mirror_state = None, {}
        if device:
            await _ensure_task_workspace(device, cid, username)
            # 文件只在工具机磁盘上读写；不再用内存/GitHub 旧快照 project_init 覆盖工作目录。
            _cat = await _disk_list(device, cid)
            files = {p: int((m or {}).get("chars") or 0) for p, m in (_cat or {}).items()}

        build_thinking, build_effort = _thinking_params(thinking_level, WORK_THINKING,
                                                        msg=(conv or {}).get("message") or "")
        device_lost = False
        await emit({"type": "status",
                    "text": ("思考模式：正在制作…" if build_thinking != "disabled"
                             else "快速模式：正在制作…")})
        try:
            ws, tu, pv, fsum, gtext, greason = await _work_single_generate(
                cid, username, title, requirements, message, skill_line, emit,
                initial_files=files, modify=bool(files), agent_id=orch["id"], preview=False,
                file_tools=file_tools, general_tools=general_tools,
                project_holder=project_holder, mirror=mirror, device=device,
                manifest=manifest, acceptance=acceptance, thinking=build_thinking,
                effort=build_effort, history=build_history)
            files = ws or files
            all_tools.extend(tu or [])
            gen_reasoning_parts.append(greason or "")
            finish_summary = fsum or finish_summary
            last_text = gtext or last_text
        except DeviceLostError as _dl:
            device_lost = True
            last_errors = ["云电脑连接中断（%s）。请点击「重新分配机器」，就绪后再发「继续」接着完成。" % str(_dl)[:120]]
            await emit({"type": "status", "text": "云电脑连接中断，已停止，等待重新分配机器…"})

        if file_tools and device:
            _cat = await _disk_list(device, cid)
            if _cat is not None:
                files = {p: int((m or {}).get("chars") or 0) for p, m in _cat.items()}
        _office_final = _office_paths_from_tools(all_tools)
        has_project = bool(files) or bool(_office_final)
        published_ok = any(t.get("name") in ("upload_file", "publish_file") and t.get("ok") for t in all_tools)
        if has_project:
            if validation_report:
                agent_store.add_doc(cid, "validation", "页面验收报告",
                                    json.dumps(validation_report, ensure_ascii=False, indent=2))
            base = (finish_summary or last_text or "任务已经处理完成。").strip()
            summary = _strip_emojis(_hide_work_text(base))
            if last_errors:
                summary += "\n\n还有这些没收尾：\n- " + "\n- ".join(last_errors[:5])
            repo = (agent_store.get_conversation(cid) or {}).get("repo", "")
        else:
            # 纯操作类任务：直接展示执行结果与截图，不生成下载包
            tool_note = ""
            for t in reversed(all_tools):
                if t.get("summary"):
                    tool_note = t["summary"]
                    break
            if finish_summary:
                summary = _strip_emojis(_hide_work_text(finish_summary.strip()))
            else:
                summary = _strip_emojis(_hide_work_text(
                    await _summarize_tool_task(message, all_tools, last_text or tool_note)))
            summary = summary or "已经处理完成。"
            if last_errors:
                summary += "\n\n还有这些没收尾：\n- " + "\n- ".join(last_errors[:5])
            repo = ""
            preview_url = ""

        final_tools_all = list(all_tools) + list(validate_tools)
        if has_project and any(str(p).lower().endswith((".html", ".htm")) for p in files):
            # 不再自动生成预览链接：只复用 AI 本轮通过 port_map 主动创建的域名映射
            try:
                import port_maps as _pm
                preview_url = _pm.latest_domain_url(cid) or ""
            except Exception:
                preview_url = ""
        summary = _sanitize_local_urls(summary, _latest_preview_url(cid))
        summary = _append_search_sources(summary, final_tools_all)
        reasoning = _hide_work_text("".join(gen_reasoning_parts))
        final_tools = all_tools + validate_tools
        mid = store.add_message(cid, "assistant", summary, reasoning=reasoning, tools=final_tools)
        agent_store.add_message(cid, orch["id"], "agent",
                                summary[:2000] if summary else "已完成。")
        if has_project:
            _all_out = sorted(set(list(files.keys()) + list(_office_final)))
            agent_store.add_doc(cid, "delivery", "产出结果",
                                "文件清单：\n" + "\n".join("- " + p for p in _all_out))
        agent_store.update_agent(orch["id"], status="done", progress=100,
                                 task=("已完成" if not last_errors else "未完成，待处理"),
                                 result=summary)
        agent_store.update_conversation(cid, kind="work", mode="single",
                                        stage=("delivered" if not last_errors else "needs_attention"),
                                        status="done", repo=repo)
        await emit({"type": "done", "message_id": mid, "content": summary,
                    "reasoning": reasoning, "tools": final_tools, "preview_url": preview_url,
                    "finished_at": time.time()})
    except asyncio.CancelledError:
        try:
            agent_store.update_conversation(cid, stage="cancelled", status="done")
            for a in agent_store.list_agents(cid):
                if a["status"] in ("working", "waiting"):
                    agent_store.update_agent(a["id"], status="error", task="任务已取消")
            store.add_message(cid, "assistant", "已停止执行。")
            await emit({"type": "stopped", "content": "（已停止）"})
        except Exception:
            pass
        raise
    except Exception as e:
        mark_failure(cid, e)


def cancel_task(cid):
    agent_store.update_conversation(cid, stage="cancelled", status="done")
    for a in agent_store.list_agents(cid):
        if a["status"] in ("working", "waiting"):
            agent_store.update_agent(a["id"], status="error", task="任务已取消")
    store.add_message(cid, "assistant", "任务已取消。你可以重新描述需求，或继续聊天。")


async def run_chat(cid, user, message, emit, model=None, work_mode=None, skills=None, upload_ids=None, thinking_level=None, chat_thinking=False, chat_tools=None):
    """主入口：对话模式纯聊天；工作模式由单 AI 规划并产出文件。"""
    username = user["username"]
    store_conv = store.get_conversation(cid, username)
    if not store_conv:
        raise RuntimeError("对话不存在")
    title = store_conv["title"]
    if (not title) or title in ("新对话", "新任务"):
        title = _title_of(message)
        try:
            store.rename_conversation(cid, username, title)
        except Exception:
            pass

    kind = work_mode if work_mode in ("chat", "work") else (store_conv.get("kind") or "work")
    kind = "chat" if kind == "chat" else "work"
    store.set_conversation_kind(cid, username, kind)
    work_thinking, work_effort = _thinking_params(thinking_level, WORK_THINKING,
                                                  msg=message, model=(model or ""))
    chat_think_type = "adaptive" if chat_thinking else "disabled"
    # 模型选择：两种模式都生效；工作模式通过 MODEL_OVERRIDE 覆盖本轮所有模型调用
    selected_model = llm.normalize_model(model)
    if selected_model:
        try:
            llm.MODEL_OVERRIDE.set(selected_model)
        except Exception:
            pass
    # 混元 4.1 Flash 上游无法关闭思考：对话模式强制不走“深度思考”分支（思考过程也不推送）
    if kind == "chat" and selected_model.startswith("hy"):
        # 混元系列上游关不掉思考，对话模式统一不走深度思考分支；
        # 上游不传 disabled（传了正文为空），只是不推送/不展示思考过程
        chat_thinking = False
        chat_think_type = "disabled"
    chat_model = selected_model or (CHAT_THINK_MODEL if chat_thinking else CHAT_MODEL)
    chat_effort = CHAT_DEEP_EFFORT if chat_thinking else None
    print("[chat] kind=%s chat_thinking=%s level=%s model=%s selected=%s effort=%s" % (
        kind, chat_thinking, thinking_level, chat_model, selected_model or "-", chat_effort), flush=True)

    # 先刷新一次工具机在线表，保证本轮第一次工具调用就能固定到一台机器
    if kind == "work":
        try:
            # 最多等 1 秒：后台巡检每 8 秒都在刷新在线表，不让离线/慢机器拖慢本轮首字
            await asyncio.wait_for(tools.WORKERS.probe_all(), timeout=1.0)
        except Exception as e:
            print("[probe] skipped/slow: %s" % str(e)[:120], flush=True)

    ma_conv = agent_store.get_conversation(cid, username)
    if skills is None:
        stored_skills = (ma_conv or {}).get("skills")
        req_skills = _normalize_skills(stored_skills if stored_skills else None)
    else:
        req_skills = _normalize_skills(skills)
    if ma_conv:
        agent_store.update_conversation(cid, title=title, message=message,
                                        kind=kind, skills=req_skills)
    else:
        agent_store.ensure_conversation(cid, username, title, message, kind=kind)
        agent_store.update_conversation(cid, skills=req_skills)
    skill_line = "本次可用技能：%s。只能使用这些技能；不要使用未选择的技能。" % _skill_text(req_skills)

    history = store.get_llm_history(cid, limit=20)
    user_mid = store.add_message(cid, "user", message)
    if upload_ids:
        store.link_uploads(cid, upload_ids, user_mid, username)
    uploads = store.list_uploads(cid, username, message_id=user_mid)
    try:
        all_uploads = store.list_uploads(cid, username, limit=50)
    except Exception:
        all_uploads = uploads
    if uploads and not message:
        title = ("上传文件：" + uploads[0]["name"])[:40]
        store.rename_conversation(cid, username, title)
        agent_store.update_conversation(cid, title=title, kind=kind)
    await emit({"type": "start", "conversation_id": cid, "title": title})
    message_for_ai = message or ("请查看我上传的文件并继续。" if uploads else "")
    # 只有当前这条用户消息关联的附件才算本轮附件。
    # 历史附件默认不再自动附带；仅当用户本轮明确说“刚才那张图/上传的文件/截图里”等时才引用最近几个旧附件。
    current_uploads = list(uploads or [])
    seen_upload_ids = {str(x["id"] or "") for x in current_uploads}
    recent_uploads = [x for x in (all_uploads or []) if str(x["id"] or "") not in seen_upload_ids][-3:]
    context_uploads = list(current_uploads)
    uploads_from_history = False
    if not context_uploads and recent_uploads and _refers_previous_upload(message_for_ai):
        context_uploads = list(recent_uploads)
        uploads_from_history = True
        message_for_ai = ("（说明：本轮没有新上传文件；下面是用户此前上传的旧文件，仅因用户本轮明确提到而提供，"
                          "不是用户刚发来的新附件，不要当作本轮新上传。）\n" + message_for_ai)
    if kind == "work" and context_uploads:
        try:
            import workspace_orchestrator as _wso
            _dev = (agent_store.get_conversation(cid, username) or {}).get("device") or ""
            await _wso.deliver_uploads(_dev, cid, username, context_uploads)
        except Exception as _e:
            print("[upload] deliver failed: %s" % (str(_e) or _e.__class__.__name__)[:120], flush=True)
        _names = []
        for _r in context_uploads:
            try:
                _r = dict(_r) if not isinstance(_r, dict) else _r
                _n = str(_r.get("name") or "").strip()
                if _n:
                    _names.append(_n)
            except Exception:
                pass
        if _names:
            _upload_label = "【此前上传的文件（用户本轮提到）】" if uploads_from_history else "【用户上传的附件】"
            _msg_dev = _pin_device(cid, (ma_conv or {}).get("device") or "")
            _msg_win = _conv_system(cid, username, _msg_dev) == "windows"
            _msg_local = str(_msg_dev or "").startswith("win-loc-")
            _att_dir = "C:\\NewEraAI\\attach" if _msg_local else ("C:\\workspace\\nesattach" if _msg_win else "/root/nesattach")
            _work_dir_msg = "C:\\NewEraAI\\projects\\%s" % cid if _msg_local else ("C:\\workspace\\neswork" if _msg_win else "/root/neswork")
            _joinp = (lambda n: (_att_dir + "\\" + n) if _msg_win else (_att_dir + "/" + n))
            _view_tip = ("文本/代码用 read_file 读取，或用 terminal_exec 查看；"
                         "图片可以用 terminal_exec 打开或由系统转交；"
                         "压缩包如需解压，用 PowerShell Expand-Archive 解到 %s 里再用。" % _work_dir_msg) if _msg_local else (
                         ("文本/代码用 read_upload 读取，或用 terminal_exec 执行 type / Get-Content 查看；"
                          "图片不要用浏览器打开 file://（浏览器禁止），系统会在本条消息里直接附上缩略图；"
                          "压缩包不会自动解压，用 unzip_file 或 PowerShell Expand-Archive 解到 %s 里再用。" % _work_dir_msg) if _msg_win else (
                         "文本/代码用 terminal_exec 执行 cat、head、less 查看；"
                         "图片不要用浏览器打开 file://（浏览器禁止），系统会在本条消息里直接附上缩略图；"
                         "压缩包不会自动解压，自己用 terminal_exec 执行 unzip 解到 %s 里再用。" % _work_dir_msg))
            message_for_ai += ("\n\n" + _upload_label + "以下文件已经放到%s：\n" % ("本地电脑附件目录 " + _att_dir if _msg_local else "工具机附件目录 " + _att_dir)
                               + "\n".join("- " + _joinp(n) for n in _names)
                               + "\n查看方式：" + _view_tip)
    _direct_note = _direct_upload_note(cid, _pin_device(cid, (ma_conv or {}).get("device") or ""))
    if _direct_note:
        message_for_ai += _direct_note
        try:
            store.mark_direct_uploads(cid)
        except Exception:
            pass

    # 用户消息里带链接：自动访问链接，把网页内容附在消息后面交给 AI（对话模式和工作模式都生效）
    if message:
        try:
            import search_tools as _st_link
            _link_ctx = await _st_link.links_context(message)
        except Exception as _e:
            _link_ctx = ""
            print("[link] auto visit failed: %s" % (str(_e) or _e.__class__.__name__)[:120], flush=True)
        if _link_ctx:
            message_for_ai = message_for_ai + "\n\n" + _link_ctx

    try:
        _resume_note = _interrupted_resume_note(cid, message_for_ai)
        if _resume_note:
            message_for_ai = message_for_ai + "\n\n" + _resume_note
            print("[resume] injected interrupted context (%d chars)" % len(_resume_note), flush=True)
    except Exception as _e:
        print("[resume] note failed: %s" % str(_e)[:120], flush=True)
    if kind == "chat":
        await _chat_reply(cid, username, message_for_ai, history, emit,
                          uploads=context_uploads, thinking=chat_think_type,
                          effort=chat_effort, model=chat_model, chat_tools=chat_tools)
        return

    # 工作模式：OpenAI Agents SDK 统一工具循环（可直接回答，也可按需调用工具）。
    # 保留 WORK_ORCHESTRATOR=legacy 作为应急回退开关。
    if str(os.environ.get("WORK_ORCHESTRATOR", "agents_sdk")).strip().lower() != "legacy":
        try:
            import agents_sdk_engine as _agents_sdk
        except Exception as _e:
            print("[agents-sdk] import failed, fallback legacy: %s" % (str(_e)[:300]), flush=True)
        else:
            await _agents_sdk.run_work_agent(
                cid=cid, username=username, title=title, message=message,
                message_for_ai=message_for_ai, history=history, skill_line=skill_line,
                req_skills=req_skills, work_thinking=work_thinking, work_effort=work_effort,
                selected_model=selected_model or "", emit=emit,
                all_uploads=all_uploads, raw_message=message)
            return

    # 工作模式不做任何规则/关键词判断：先看工具机磁盘是否已有项目。
    # 不在每轮从 GitHub / 内存缓存恢复旧项目，也不用旧快照回写覆盖工具机。
    _work_dev = _pin_device(cid, (ma_conv or {}).get("device") or "")
    if not _work_dev:
        content = "云电脑还没有就绪，请重新分配机器后再发消息。"
        mid = store.add_message(cid, "assistant", content)
        await emit({"type": "done", "message_id": mid, "content": content,
                    "reasoning": "", "tools": [], "finished_at": time.time()})
        return
    _disk_files = await _disk_list(_work_dev, cid)
    if _disk_files is None:
        content = "读取工具机工作目录失败，请稍后重试；如果仍失败，请重新分配机器。"
        mid = store.add_message(cid, "assistant", content)
        await emit({"type": "done", "message_id": mid, "content": content,
                    "reasoning": "", "tools": [], "finished_at": time.time()})
        return
    try:
        agent_store.clear_files(cid)
    except Exception:
        pass
    if _disk_files:
        docs = agent_store.list_docs(cid)
        requirements = next((d["content"] for d in docs if d["kind"] == "requirements"), "")
        plan = (ma_conv or {}).get("plan") or {}
        await _modify_reply(cid, username, title, message_for_ai, history, _disk_files, skill_line,
                            requirements, plan, emit, thinking=work_thinking,
                            effort=work_effort)
        return

    # 同一任务内继续：任务执行中不重复触发
    if ma_conv:
        stage = ma_conv.get("stage") or ""
        if stage in ("building", "verifying") and is_active(cid):
            content = "正在执行中，稍等。进度会直接显示在下面的对话里。"
            mid = store.add_message(cid, "assistant", content)
            await emit({"type": "done", "message_id": mid, "content": content,
                        "reasoning": "", "tools": [], "finished_at": time.time()})
            return
        if stage == "cancelled":
            agent_store.clear_files(cid)

    # 全新任务：只有这时才生成需求文档
    agent_store.reset_task(cid)
    agent_store.update_conversation(cid, title=title, message=message,
                                    kind="work", skills=req_skills)
    await emit({"type": "status", "text": "正在理解你的需求…"})
    orch = agent_store.add_agent(cid, "orchestrator", "NewEra Copilot", "Coding Agent · 单 AI 模式",
                                 ORCH_MODEL, task="理解需求并生成需求文档", status="working")
    agent_store.add_message(cid, orch["id"], "user", message)

    async def plan_emit(ev):
        if ev.get("type") == "reasoning":
            await emit({"type": "reasoning", "text": _hide_work_text(ev.get("text") or "")})

    upload_note = _upload_note(all_uploads)
    # 带上最近几轮对话，保证 AI 有上下文
    try:
        ctx_lines = []
        for m in reversed(store.get_messages(cid, limit=24)):
            role = m.get("role") or m.get("sender") or ""
            text = (m.get("content") or "").strip().replace("\n", " ")
            if text and role in ("user", "assistant"):
                ctx_lines.append(("用户" if role == "user" else "AI") + "：" + text[:120])
            if len(ctx_lines) >= 8:
                break
        history_text = "\n".join(reversed(ctx_lines))
    except Exception:
        history_text = ""
    if history_text:
        upload_note += "\n\n近期对话上下文（供参考）：\n" + history_text
    plan_thinking, plan_effort = work_thinking, work_effort
    await emit({"type": "status", "text": "思考模式：正在分析需求…"})
    # 规划阶段先让模型用只读工具把需要的信息拿到手（参考网页、附件、环境、已有站点），
    # 再提交文件清单与验收标准；不需要外部信息时会直接提交，和原来一样快。
    _conv_now = agent_store.get_conversation(cid, username) or {}
    _plan_device = _pin_device(cid, _conv_now.get("device") or "")
    plan, plan_raw = await _plan_with_research(
        cid, username, message_for_ai, upload_note, skill_line, history_text, emit,
        model=ORCH_MODEL, thinking=plan_thinking, effort=plan_effort,
        max_tokens=ORCH_MAX_TOKENS, skills=req_skills, device=_plan_device)
    if plan and isinstance(plan_raw, dict) and plan_raw.get("research"):
        plan["research"] = plan_raw["research"]
    if not plan:
        # 工具阶段没有拿到方案时回退到原来的单次规划（不再向前端重复推一遍思考）
        _fb_sys = _windows_system(
            SINGLE_PLAN_SYSTEM + "\n\n" + CODE_UI_RULES + "\n\n" + ENGINEERING_RULES + "\n" + skill_line
            + _win_rules_if(cid, username, _plan_device),
            _conv_system(cid, username, _plan_device) == "windows")
        plan_data = await _call_tool_json(
            _fb_sys,
            "用户需求：\n%s\n\n%s\n\n%s\n\n请理解需求，直接提交执行方案（文件清单 + 验收标准 + 摘要），不要写需求文档。" % (
                message_for_ai, upload_note, skill_line),
            SINGLE_PLAN_TOOL, model=ORCH_MODEL, thinking=plan_thinking, effort=plan_effort,
            max_tokens=ORCH_MAX_TOKENS, return_raw=True)
        plan, fallback_raw = plan_data if isinstance(plan_data, tuple) else (plan_data, {})
        if not (plan_raw or {}).get("reasoning"):
            plan_raw = fallback_raw or {}
    plan_reasoning = (plan_raw or {}).get("reasoning") or ""
    if not plan:
        plan = {"summary": message[:80]}
    plan["mode"] = "single"
    # 不再生成需求文档：需求直接交给制作阶段
    if plan_reasoning:
        agent_store.add_message(cid, orch["id"], "system",
                                "思考过程：\n" + _hide_work_text(plan_reasoning))
    agent_store.add_message(cid, orch["id"], "agent", "需求已明确，直接开始制作。")
    agent_store.update_conversation(cid, kind="work", mode="single", stage="building",
                                    status="running", plan=plan, message=message)
    agent_store.update_agent(orch["id"], status="working", progress=50,
                             task="需求已明确，直接开始制作")
    await emit({"type": "status", "text": "需求已明确，直接开始制作…"})
    await run_single_build(cid, username, emit, thinking_level=thinking_level)
    return
