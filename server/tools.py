"""工具定义与执行：全部工具跑在 GitHub Actions 工具机上（自研 /run 协议）。

主站只做编排：浏览器、终端、桌面、文件、打包上传都在工具机上完成，
主站不装浏览器、不存项目文件、不占带宽。
"""
import asyncio
import base64
import json
import os
import re
import shlex
import sqlite3
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx

from browser_ops import BrowserOps
import common_tools
import search_tools
import seven_tools
import mozhu_tools

def _load_env():
    """单独跑这个模块时也能读到 .env（不必先 import app）。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except Exception:
        pass


_load_env()

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE, "data", "ai.db")
SHOT_DIR = os.path.join(BASE, "data", "shots")
WORKER_TOKEN = os.environ.get("AI_WORKER_TOKEN", "").strip()
LOCAL_BROWSER = os.environ.get("LOCAL_BROWSER", "1") == "1"
WORKER_TIMEOUT = float(os.environ.get("WORKER_TIMEOUT", "180"))
MAX_SHOT_B64 = 16 * 1024 * 1024
SESSION_TTL = int(os.environ.get("SESSION_TTL", "14400"))  # 工具会话 4 小时
WORKER_SLOTS = int(os.environ.get("WORKER_SLOTS", "20"))  # Linux 20 台（Windows 已下线）
WORKER_WINDOWS = os.environ.get("WORKER_WINDOWS", "0") == "1"

# 每个会话最近一次工具活动时间（开始/结束都会刷新），用于判断“任务还活着”还是“空转卡死”
ACTIVITY = {}

# 端口与 GitHub Actions 工具机的 SSH -R 端口一一对应
WORKER_PORTS = {}
for _i in range(1, WORKER_SLOTS + 1):
    WORKER_PORTS[("linux", _i)] = (25000 + _i) if _i <= 10 else (35000 + _i - 10)
if WORKER_WINDOWS:
    for _i in range(1, WORKER_SLOTS + 1):
        WORKER_PORTS[("windows", _i)] = 26000 + _i

# 上层工具名 → 工具机自研协议里的 action
WORKER_ACTION_FOR_TOOL = {
    "browser_navigate": "navigate",
    "browser_screenshot": "screenshot",
    "browser_click": "click",
    "browser_type": "type",
    "browser_press": "press",
    "browser_scroll": "scroll",
    "browser_back": "back",
    "browser_close": "close",
    "run_command": "terminal_exec",
}


def worker_port(worker_id):
    """工具机 id（linux-3 / win-2）→ 主站本地隧道端口。"""
    m = re.match(r"^(linux|win)-(\d+)$", str(worker_id or ""))
    if not m:
        return 0
    slot = int(m.group(2))
    if m.group(1) == "windows":
        return 26000 + slot if 1 <= slot <= 20 else 0
    if slot <= 0 or slot > WORKER_SLOTS:
        return 0
    return (25000 + slot) if slot <= 10 else (35000 + slot - 10)


# 内部动作 → MCP 工具名（主站只通过 MCP 调用工具机）
# 文件/验收/打包/桌面 走工具机原生 MCP 命名空间（native_*）；
# 浏览器优先用 Playwright MCP（官方，元素级操作，不靠坐标猜点击）；
# 命令执行优先用 Desktop Commander MCP（官方，会话式命令）。

NATIVE_MAP = {
    "project_init": "native_fs_init",
    "project_write": "native_fs_write_many",
    "project_read": "native_fs_read",
    "project_list": "native_fs_list",
    "project_search": "native_fs_search",
    "project_edit": "native_fs_edit",
    "project_delete": "native_fs_delete",
    "project_read_all": "native_fs_read_all",
    "project_bundle": "native_fs_bundle",
    "project_manifest": "native_fs_manifest",
    "package_zip": "native_package_zip",
    "bind_task": "native_bind_task",
    "sync_task": "native_sync_task",
    "task_status": "native_task_status",
    "unbind_task": "native_unbind_task",
    "desktop_launch": "native_desktop_launch",
    "desktop_screenshot": "native_desktop_screenshot",
    "desktop_click": "native_desktop_click",
    "desktop_type": "native_desktop_type",
    "desktop_key": "native_desktop_key",
    "desktop_double_click": "native_desktop_double_click",
    "desktop_drag": "native_desktop_drag",
    "desktop_scroll": "native_desktop_scroll",
    "desktop_key_combo": "native_desktop_key_combo",
    "desktop_windows": "native_desktop_windows",
    "desktop_focus": "native_desktop_focus",
    "desktop_env": "native_desktop_env",
    "port_forward_start": "native_port_forward_start",
    "port_forward_stop": "native_port_forward_stop",
    "task_cleanup": "native_task_cleanup",
}

BROWSER_PLAYWRIGHT = {
    "navigate": "browser_navigate",
    "screenshot": "browser_take_screenshot",
    "press": "browser_press_key",
    "back": "browser_go_back",
    "close": "browser_close",
    "snapshot": "browser_snapshot",
    "evaluate": "browser_evaluate",
}

BROWSER_NATIVE = {
    "navigate": "native_browser_navigate",
    "screenshot": "native_browser_screenshot",
    "click": "native_browser_click",
    "type": "native_browser_type",
    "press": "native_browser_press",
    "scroll": "native_browser_scroll",
    "back": "native_browser_back",
    "close": "native_browser_close",
    "hover": "native_browser_hover",
    "drag": "native_browser_drag",
    "swipe": "native_browser_swipe",
    "select": "native_browser_select",
    "wait": "native_browser_wait",
    "info": "native_browser_info",
    "verify": "native_browser_verify",
}

SHELL_TOOL = "execute_command"
SHELL_NATIVE = "native_exec_command"
# 工具优先用工具机自带实现（自家点击逻辑，命中率稳定）；
# 外部 MCP（Playwright / filesystem / Desktop Commander）仅在原生工具缺失时兜底。
PREFER_NATIVE = (os.environ.get("PREFER_NATIVE_TOOLS", "1") != "0")


class ToolError(Exception):
    pass


# ---------------------------------------------------------------- tool schema
# 工具说明统一格式：先说「什么时候用」，再说「怎么调」，最后说「注意 / 返回」。
# 参数说明里写清楚该填什么、不填会怎样，方便模型一次填对。
def _p(desc, **kw):
    item = {"description": desc}
    item.update(kw)
    return item

SSO_TOOL_DEFS = [
    {
        "type": "function",
        "function": {
            "name": "sso_info",
            "description": (
                "【用途】读取当前登录用户的新启年 SSO 账号资料。可用于：用户问我是谁 / 显示名字 / 所在省份 / 邮箱 / 头像，"
                "或制作个人主页、个人名片、介绍页需要头像和邮箱时。\n"
                "【怎么调】不需要参数，系统自动按当前登录用户查。\n"
                "【返回】username（用户名）、nickname（显示名字）、province（所在省份）、email（邮箱）、"
                "avatar（SSO 内的头像路径）、avatar_url（可直接访问的头像图片 URL，例如 https://sso.newera2625.top/avatars/xxx.jpg）。\n"
                "【注意】只能读取当前登录用户自己的这些资料，不能修改；没有返回的字段（登录设备、IP、登录记录等）不要编造。"
                "做个人主页需要头像时优先使用返回的 avatar_url：工作模式可用 curl/terminal_exec 下载到项目 assets 目录，不要凭空生成替代头像。"
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
]

TOOL_DEFS = [
    {
        "type": "function",
        "function": {
            "name": "browser_navigate",
            "description": (
                "【用途】在云端工具机的真实浏览器里打开一个网址，返回页面标题、正文、链接和截图。"
                "只要用户说打开某个网站、访问某个链接、上网查东西，第一步就用它。\n"
                "【怎么调】只传 url 即可，例如 https://www.baidu.com。返回的 session_id 后面所有浏览器工具都要带上；"
                "桌面和手机视口会各自复用同一个会话。检查手机端时直接传 mobile=true，不要为手机视口写额外包装页。\n"
                "【注意】只能打开 http/https；本地文件、本地截图不要用它，用 desktop_screenshot；"
                "同一任务里除非用户要求换页面，否则复用同一个 session_id。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": _p("完整网址（含 https://），不要只写域名", type="string"),
                    "os": _p("工具机系统：auto 系统自动挑（默认），linux 或 windows 指定", type="string",
                             enum=["auto", "linux", "windows"]),
                    "full_page": _p("true=整页长截图，false=当前视口（默认）", type="boolean"),
                    "mobile": _p("true=用 390×844 手机视口打开（检查手机端布局/截图用），不要另建手机包装页", type="boolean"),
                    "session_id": _p("复用之前打开的浏览器会话时填它；首次打开留空", type="string"),
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_screenshot",
            "description": (
                "【用途】给当前浏览器页面重新截图，截图会直接展示给用户。用户说「截图给我看」「看一下现在页面」就用它。\n"
                "【怎么调】必须带 browser_navigate 返回的 session_id；要整页长图把 full_page 设 true。\n"
                "【注意】只想给用户看画面就用它，不要为了截图去重新 navigate。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("browser_navigate 返回的会话 ID", type="string"),
                    "full_page": _p("true=整页长截图，false=当前视口", type="boolean"),
                },
                "required": ["session_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_info",
            "description": (
                "【用途】查页面上的真实元素再操作：不传 selector/text 时返回当前页面全部可交互元素（输入框、下拉框、按钮）的 selector、文字和坐标；"
                "传了 selector 或 text 时返回该元素是否可见、位置和文字。宁可先查一次，也不要凭记忆猜选择器。\n"
                "【怎么调】推荐不传参数直接调（只要 session_id），从返回的 elements[].selector 里挑真实选择器；"
                "也可传 selector（CSS，如 #sb_form_q）或 text（元素可见文字）。\n"
                "【返回】element.box（x、y、width、height）或 elements 列表；找不到会报错并附上当前页面的真实可交互元素。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("当前浏览器会话 ID", type="string"),
                    "selector": _p("CSS 选择器；能唯一命中就用它，最准", type="string"),
                    "text": _p("按可见文字定位（用于没有稳定 id 的按钮/链接）", type="string"),
                    "timeout": _p("等待元素出现的毫秒数，默认 6000", type="number"),
                },
                "required": ["session_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_verify",
            "description": (
                "【用途】自动识别当前网页上的人机验证（验证码）并尝试自动通过，包括：\n"
                "· 复选框类（「我不是机器人」「请验证您是真人」等）；\n"
                "· 滑块/拖动拼图类（拖动滑块到最右侧完成验证）；\n"
                "· 常见验证 iframe（reCAPTCHA / hCaptcha / Turnstile 的复选框区域）。\n"
                "【怎么调】只要传 session_id 直接调用，不用自己找选择器（脚本会自动扫描整个页面）；"
                "页面如果弹出了验证码/提示「请验证您是真人」/滑块验证，第一时间调本工具，不要靠 browser_click 瞎猜。\n"
                "【返回】verified=true 表示当前页面已没有人机验证，可以继续原任务；"
                "verified=false 表示仍未通过（已尝试的方法、截图都在返回里），此时把截图展示给用户并如实说明遇到哪种验证，不要谎称已经通过。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("当前浏览器会话 ID", type="string"),
                    "selector": _p("可选：验证码容器 CSS 选择器；一般不用传，默认扫描全页", type="string"),
                },
                "required": ["session_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_click",
            "description": (
                "【用途】点击页面上的按钮、链接、菜单。点击后返回新页面状态和截图。\n"
                "【怎么调】优先级：text（元素可见文字，最可靠，例如「搜索」「登录」）> selector（必须来自 browser_info 或页面真实结构）> x/y 坐标（最后手段）。\n"
                "【注意】不要凭记忆猜 CSS 选择器；不确定就先调 browser_info 不传参数拿页面 elements 清单。"
                "selector 等待默认 6 秒，超时会报错并列出当前页面真实可交互元素，直接改用报错里给的选择器，不要重复同一个 selector。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("当前浏览器会话 ID", type="string"),
                    "selector": _p("CSS 选择器，例如 #su、a[href*=login]、button[type=submit]", type="string"),
                    "text": _p("按可见文字点击，例如「搜索」「下一页」；比坐标可靠得多", type="string"),
                    "x": _p("仅在没有 selector/text 时使用：视口内 x 坐标", type="number"),
                    "y": _p("仅在没有 selector/text 时使用：视口内 y 坐标", type="number"),
                    "timeout": _p("等待元素出现的毫秒数，默认 6000", type="number"),
                },
                "required": ["session_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_type",
            "description": (
                "【用途】往输入框里填文字，常用于搜索框、登录框、表单。\n"
                "【怎么调】selector 指定输入框（必须来自 browser_info 的 elements[].selector 或页面真实结构，如 #sb_form_q）；"
                "submit=true 会在填完后按回车提交。不填 selector 就往当前焦点输入。"
                "selector 等待默认 6 秒，超时会报错并列出页面真实元素，照报错换选择器，不要重复猜。\n"
                "【注意】填完想搜索/提交，用 submit=true，不要再多调一次 browser_click 点搜索按钮，除非按钮是页面上唯一的触发方式。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("当前浏览器会话 ID", type="string"),
                    "text": _p("要输入的文字，原样输入，不要加引号", type="string"),
                    "selector": _p("输入框的 CSS 选择器；不填则输入到当前焦点", type="string"),
                    "submit": _p("true=输入后按回车提交", type="boolean"),
                },
                "required": ["session_id", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_press",
            "description": (
                "【用途】按单个键，例如 Enter、Escape、Tab、PageDown、ArrowDown。\n"
                "【怎么调】key 写键名即可，例如 Enter。\n"
                "【注意】只想提交输入框，优先用 browser_type 的 submit=true，少一次调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("当前浏览器会话 ID", type="string"),
                    "key": _p("键名，例如 Enter、Escape、PageDown", type="string"),
                },
                "required": ["session_id", "key"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_scroll",
            "description": (
                "【用途】页面上下滚动，加载更多内容或找到下面的元素。\n"
                "【怎么调】dy 正数向下、负数向上，默认 600；要滚到底部可以连续调用几次。\n"
                "【注意】点击被遮挡时，先滚动让元素进入视野，再点击。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("当前浏览器会话 ID", type="string"),
                    "dy": _p("滚动像素，正数向下、负数向上，默认 600", type="number"),
                },
                "required": ["session_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_back",
            "description": "【用途】浏览器后退一页，返回上一页的状态和截图。参数只需 session_id。",
            "parameters": {
                "type": "object",
                "properties": {"session_id": _p("当前浏览器会话 ID", type="string")},
                "required": ["session_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_close",
            "description": "【用途】关掉浏览器会话，释放工具机资源。任务收尾时调用；会话关闭后 session_id 就失效了。",
            "parameters": {
                "type": "object",
                "properties": {"session_id": _p("要关闭的会话 ID", type="string")},
                "required": ["session_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_hover",
            "description": (
                "【用途】鼠标悬停到元素上，用来展开下拉菜单、显示提示，再配合 click 选中菜单项。\n"
                "【怎么调】selector 或 text 指定目标，调用后返回新截图，可据此确认菜单是否展开。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("当前浏览器会话 ID", type="string"),
                    "selector": _p("CSS 选择器", type="string"),
                    "text": _p("可见文字", type="string"),
                    "timeout": _p("等待元素出现的毫秒数，默认 6000", type="number"),
                },
                "required": ["session_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_drag",
            "description": (
                "【用途】拖动/滑动：滑块（音量、进度）、轮播图左右滑、拖拽排序、按住拖到目标。\n"
                "【怎么调】起点用 selector 或 text（元素中心），终点用 to_selector/to_text；没有元素就用 x/y 起点和 to_x/to_y 终点。"
                "steps 控制平滑度，默认 20，越大越像真人滑动。\n"
                "【注意】拖动前后脚本会截图，可据此确认是否真的滑动成功。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("当前浏览器会话 ID", type="string"),
                    "selector": _p("起点元素 CSS 选择器", type="string"),
                    "text": _p("起点元素可见文字", type="string"),
                    "x": _p("起点 x（没有起点元素时用）", type="number"),
                    "y": _p("起点 y（没有起点元素时用）", type="number"),
                    "to_selector": _p("终点元素 CSS 选择器", type="string"),
                    "to_text": _p("终点元素可见文字", type="string"),
                    "to_x": _p("终点 x；不填则从起点向右滑 260px", type="number"),
                    "to_y": _p("终点 y；不填则与起点同高", type="number"),
                    "steps": _p("滑动分几步完成，默认 20", type="number"),
                },
                "required": ["session_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_swipe",
            "description": "【用途】browser_drag 的别名，语义就是「滑一下」。参数同 browser_drag。",
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("当前浏览器会话 ID", type="string"),
                    "selector": _p("起点元素 CSS 选择器", type="string"),
                    "x": _p("起点 x", type="number"),
                    "y": _p("起点 y", type="number"),
                    "to_x": _p("终点 x", type="number"),
                    "to_y": _p("终点 y", type="number"),
                    "steps": _p("滑动分几步完成，默认 20", type="number"),
                },
                "required": ["session_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_select",
            "description": (
                "【用途】下拉框（select）选一项。\n"
                "【怎么调】selector 指向 select 元素，然后按 label（显示的文本）、value（option 的值）或 index（第几项，从 0 开始）选一个。\n"
                "【注意】自定义下拉菜单（不是原生 select）不适用，改用 browser_click 展开 + browser_click 选项。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("当前浏览器会话 ID", type="string"),
                    "selector": _p("select 元素的 CSS 选择器", type="string"),
                    "label": _p("按显示文本选择", type="string"),
                    "value": _p("按 option 的 value 选择", type="string"),
                    "index": _p("按序号选择，从 0 开始", type="number"),
                },
                "required": ["session_id", "selector"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_wait",
            "description": (
                "【用途】等页面就绪再操作：等某个元素出现、等某段文字出现，或单纯等几秒（动画、加载）。\n"
                "【怎么调】selector / text / seconds 至少给一个。例如等结果出来：selector=.result-list；"
                "等文字：text=加载完成；纯等待：seconds=2。selector 要填真实存在的元素，超时会报错并给出当前页面真实元素。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("当前浏览器会话 ID", type="string"),
                    "selector": _p("等到这个 CSS 元素可见", type="string"),
                    "text": _p("等到页面出现这段文字", type="string"),
                    "seconds": _p("纯等待秒数", type="number"),
                    "timeout": _p("最长等待毫秒数，默认 15000", type="number"),
                },
                "required": ["session_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "terminal_exec",
            "description": (
                "【用途】在云端工具机执行一条用户明确要求的命令，返回 stdout/stderr 和退出码。写脚本、跑构建、查版本、处理文件用它。\n"
                "【怎么调】command 写完整命令；默认工作目录就是唯一项目目录（Linux 为 /root/neswork；Windows 为 C:\\workspace\\neswork，"
                "在默认 Git Bash 中也是 /root/neswork），不需要再 cd 或 mkdir。"
                "cwd 一般不用传；确需传只能填项目工作目录或其中子目录（不要传 /root、/tmp）。"
                "Linux 的 apt-get / apt / dpkg 会自动补 sudo；Windows 不要用 apt-get/sudo，Git Bash 默认是 bash 语法，"
                "需要 Windows 原生命令时传 shell=cmd 或 shell=powershell（Windows 默认是 Git Bash，不是 cmd）。"
                "安装依赖/编译等长命令显式传 timeout=900（15 分钟，最大 900 秒）。"
                "启动网站、开发服务器、长期进程必须传 background=true，工具会立即返回 pid 和日志路径，不会傻等超时；"
                "然后用 browser_navigate 访问 http://127.0.0.1:端口/。\n"
                "【目录】唯一工作目录（Linux /root/neswork；Windows C:\\workspace\\neswork）；"
                "文件工具 read_file/write_file/edit_file/list_files/search_files/upload_file 和 terminal_exec 全部以它为准。"
                "禁止使用或 cd 到 /tmp/newera-projects，禁止在命令前拼 mkdir/cd 项目路径。"
                "构建产物放工作目录旁 nesbuild（Linux /root/nesbuild；Windows C:\\workspace\\nesbuild），"
                "截图放 nesshot，用户附件在 nessattach。"
                "需要等待异步任务时用 wait 工具，最长 20 分钟，等待期间不会被回收。"
                "同一任务连续执行命令时带上返回的 session_id，可以保持同一个 shell 和目录。\n"
                "【注意】不要用它探测图形环境、起 Xvfb/fluxbox；打开网页用 browser_navigate，打开桌面应用或 EXE 用 desktop_launch。"
                "不要用 8080 端口（工具机自身服务占用）；静态/动态服务由你自己启动，静态可用 8090、动态用 8100 以上端口；"
                "清理自己起的后台服务用 kill_process（Linux 可 kill PID，Windows 可用 taskkill /F /T /PID），不要用 pkill -f 误杀 worker 进程。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": _p("要执行的命令，例如 echo hello、python3 --version", type="string"),
                    "os": _p("工具机系统：auto/linux/windows", type="string",
                             enum=["auto", "linux", "windows"]),
                    "session_id": _p("复用同一终端会话时填；不填则新建", type="string"),
                    "cwd": _p("工作目录，默认唯一项目目录（Linux /root/neswork；Windows C:\\workspace\\neswork）；不要填 /tmp/newera-projects", type="string"),
                    "timeout": _p("超时秒数，默认 120，最大 900；安装/编译传 900", type="number"),
                    "background": _p("true=后台启动并立即返回 pid/日志路径；启动网站、服务、长期进程必须传 true",
                                     type="boolean"),
                    "shell": _p("bash/cmd/powershell；Linux 只能 bash；Windows 默认 Git Bash(bash)，可改 cmd 或 powershell", type="string",
                                enum=["bash", "cmd", "powershell"]),
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_launch",
            "description": (
                "【用途】在云端桌面启动应用并只截取该应用窗口。可启动内置应用（calculator/notepad/files/text/writer/paint/chrome/explorer），"
                "也可以传 path 启动任意 EXE（Windows 下传完整路径如 C:\\workspace\\neswork\\dist\\app.exe）。\n"
                "【怎么调】常用应用只传 app；任意 EXE 传 path（完整路径）+ 可选 args/cwd。"
                "返回 session_id、hwnd、窗口坐标和截图，后续 desktop_* 用 session_id。\n"
                "【注意】启动后等待窗口出现，默认最长 10 秒；不要用 terminal_exec 去起桌面环境。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "app": _p("应用简称，或 EXE 文件名/路径", type="string"),
                    "path": _p("任意 EXE 完整路径（可选，优先于 app）", type="string"),
                    "exe": _p("同 path", type="string"),
                    "args": _p("启动参数（可选，字符串或数组）", type="string"),
                    "cwd": _p("工作目录（可选）", type="string"),
                    "title": _p("窗口标题关键字（可选）", type="string"),
                    "os": _p("工具机系统，默认 auto", type="string", enum=["auto", "linux", "windows"]),
                    "wait": _p("等待窗口出现的秒数，默认 10", type="number"),
                    "window_wait": _p("同 wait", type="number"),
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_screenshot",
            "description": (
                "【用途】截取应用窗口并展示。范围自动判断：程序只有一个窗口就只截这个窗口；"
                "同一程序有多个窗口（弹窗、子窗口、消息框）时，自动把所有窗口按真实位置合成一张全景图，"
                "每个窗口左上角标 #1 #2 序号，图里不会出现桌面、任务栏。\n"
                "【怎么调】传 desktop_launch 返回的 session_id。想固定范围用 scope：window=只截当前窗口（点击坐标按它算），"
                "all=强制全部窗口，screen=当前整屏。要只给用户看窗口某一块，用 crop；要去掉四周纯色边框，trim=true。\n"
                "【注意】不要用 terminal_exec 里的 PowerShell/C# 截屏，也不要用 browser_navigate 打开本地截图文件。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("desktop_launch 返回的会话 ID", type="string"),
                    "scope": _p("截图范围，留空即自动：单窗口程序只截该窗口，同一程序多个窗口自动合成一张全景图", type="string",
                                enum=["auto", "window", "all", "screen"]),
                    "crop": _p("裁剪框，相对窗口左上角：{left,top,right,bottom} 或 {x,y,w,h}", type="object"),
                    "trim": _p("true=自动去掉四周纯色边框", type="boolean"),
                },
                "required": ["session_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_click",
            "description": (
                "【用途】在应用窗口里点击。\n"
                "【怎么调】x/y 是相对窗口内容区左上角的坐标（0,0 就是窗口左上角）。"
                "先用 desktop_screenshot 看图，算出目标大致位置再点，点完返回新截图，据此确认点中了没有。\n"
                "【注意】同一位置连点没反应，先 desktop_info/screenshot 核对一下，或改用 desktop_double_click。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("应用会话 ID", type="string"),
                    "x": _p("窗口内 x 坐标（像素）", type="number"),
                    "y": _p("窗口内 y 坐标（像素）", type="number"),
                },
                "required": ["session_id", "x", "y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_double_click",
            "description": "【用途】在应用窗口里双击（打开文件、进入单元格编辑）。坐标同样是相对窗口的 x/y。",
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("应用会话 ID", type="string"),
                    "x": _p("窗口内 x 坐标", type="number"),
                    "y": _p("窗口内 y 坐标", type="number"),
                },
                "required": ["session_id", "x", "y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_drag",
            "description": (
                "【用途】应用窗口内拖动/滑动：拉滚动条、拖滑块、拖拽文件或选中文字。\n"
                "【怎么调】给起点 x/y 和终点 to_x/to_y（都相对窗口）。duration 控制拖动时长，默认 0.45 秒，越长越平滑。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("应用会话 ID", type="string"),
                    "x": _p("起点 x", type="number"),
                    "y": _p("起点 y", type="number"),
                    "to_x": _p("终点 x", type="number"),
                    "to_y": _p("终点 y", type="number"),
                    "duration": _p("拖动时长秒数，默认 0.45", type="number"),
                },
                "required": ["session_id", "x", "y", "to_x", "to_y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_scroll",
            "description": (
                "【用途】应用窗口内滚轮滚动。\n"
                "【怎么调】clicks 正数向上、负数向下（默认 -5，即向下滚 5 格）；想在某位置滚，给 x/y。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("应用会话 ID", type="string"),
                    "clicks": _p("滚轮格数，正数向上、负数向下", type="number"),
                    "x": _p("滚动位置 x（可选）", type="number"),
                    "y": _p("滚动位置 y（可选）", type="number"),
                },
                "required": ["session_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_type",
            "description": (
                "【用途】往应用当前焦点输入文字（支持中文，内部用剪贴板粘贴）。\n"
                "【怎么调】先 desktop_click 点到输入框，再调用；submit=true 输入后按回车。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("应用会话 ID", type="string"),
                    "text": _p("要输入的文字", type="string"),
                    "submit": _p("true=输入后回车", type="boolean"),
                },
                "required": ["session_id", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_key",
            "description": "【用途】按单个键，例如 Enter、Escape、Tab；计算器可用 7、plus、8、Return。",
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("应用会话 ID", type="string"),
                    "key": _p("键名，例如 Enter", type="string"),
                },
                "required": ["session_id", "key"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_key_combo",
            "description": (
                "【用途】按组合键，例如 ctrl+c 复制、ctrl+v 粘贴、ctrl+shift+t 新标签、alt+F4 关窗。\n"
                "【怎么调】combo 用加号连接，键名小写，例如 ctrl+s。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("应用会话 ID", type="string"),
                    "combo": _p("组合键，例如 ctrl+c", type="string"),
                },
                "required": ["session_id", "combo"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_windows",
            "description": "【用途】列出当前虚拟显示器上打开的窗口标题，用来确认应用是否启动、该聚焦哪个窗口。",
            "parameters": {
                "type": "object",
                "properties": {"session_id": _p("应用会话 ID（可选）", type="string")},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_env",
            "description": (
                "【用途】独立桌面开关。Windows 云电脑可以为本任务开一个专属桌面：上面只有你启动的程序，"
                "没有桌面图标、任务栏和其他程序，截图干净，点击不会被别的东西挡住。\n"
                "【怎么调】action=create 创建并切过去（一次任务只需要一次，之后 desktop_launch 启动的程序都在这个桌面上）；"
                "action=leave 切回用户自己的桌面，任务结束前必须调用；action=status 查看当前状态。\n"
                "【注意】create 之后所有截图/点击都针对这个专属桌面上的程序；leave 之后再操作就等于回到用户桌面。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": _p("create=创建并进入，leave=切回用户桌面，status=查看状态", type="string",
                                 enum=["create", "leave", "status"]),
                    "name": _p("桌面名，默认 NES-App", type="string"),
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_focus",
            "description": "【用途】按标题把某个窗口切到前台并截图。class 的标题从 desktop_windows 拿，尽量写完整标题。",
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": _p("应用会话 ID（可选）", type="string"),
                    "title": _p("窗口标题，可用 desktop_windows 获取", type="string"),
                    "hwnd": _p("窗口句柄（可选，Windows）", type="integer"),
                },
                "required": [],
            },
        },
    },
]
TOOL_DEFS = TOOL_DEFS + SSO_TOOL_DEFS

ECO_TOOL_DEFS = [
    {"type": "function", "function": {"name": "eco_dns_list",
        "description": "【用途】查当前账号在新启年 DNS 的所有二级域名（含状态、记录数、今日访问）。用户问「我有哪些域名」「DNS 里有什么」就用它。",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "eco_dns_check_prefix",
        "description": "【用途】检查某个二级域名前缀是否可用（是否被占用/保留）。新启年免费二级域名后缀为 nesdns.top，前缀最终拼成 前缀.nesdns.top；用户想注册新前缀时先查它。",
        "parameters": {"type": "object", "properties": {"prefix": _p("想用的前缀，例如 myblog", type="string")}, "required": ["prefix"]}}},
    {"type": "function", "function": {"name": "eco_dns_create",
        "description": "【用途】注册一个新的免费二级域名：前缀 + 后缀 nesdns.top，完整域名为 前缀.nesdns.top。额度满或被占用会返回原因。",
        "parameters": {"type": "object", "properties": {"prefix": _p("二级域名前缀", type="string")}, "required": ["prefix"]}}},
    {"type": "function", "function": {"name": "eco_dns_records",
        "description": "【用途】查某个二级域名下的全部 DNS 记录。",
        "parameters": {"type": "object", "properties": {"domain_id": _p("eco_dns_list 返回的域名 id", type="integer")}, "required": ["domain_id"]}}},
    {"type": "function", "function": {"name": "eco_dns_add_record",
        "description": "【用途】给某个二级域名添加一条 DNS 记录（A/AAAA/CNAME/TXT/MX）。",
        "parameters": {"type": "object", "properties": {
            "domain_id": _p("域名 id", type="integer"), "type": _p("记录类型 A/AAAA/CNAME/TXT/MX", type="string"),
            "name": _p("主机记录，根域名用 @，或 www", type="string"),
            "content": _p("记录值，例如 IP 或目标域名", type="string"),
            "proxied": _p("是否开 CDN 代理（仅 A/AAAA/CNAME）", type="boolean")},
            "required": ["domain_id", "type", "name", "content"]}}},
    {"type": "function", "function": {"name": "eco_cdn_sites",
        "description": "【用途】查当前账号在新启年 CDN 的全部站点（域名、类型、状态、流量）。",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "eco_cdn_create",
        "description": ("【用途】创建 CDN 站点。静态网站部署用 site_type=static；新启年免费二级域名后缀为 nesdns.top。"
            "用已有二级域名传 dns_domain，没有则传 new_prefix 自动注册 前缀.nesdns.top；sub_prefix='at' 表示直接用二级域名。"),
        "parameters": {"type": "object", "properties": {
            "name": _p("站点名称", type="string"),
            "site_type": _p("static=静态网站，cdn=回源加速", type="string", enum=["static", "cdn"]),
            "dns_domain": _p("已有的二级域名，如 abc.xxx.top", type="string"),
            "new_prefix": _p("没有域名时自动注册的新前缀", type="string"),
            "sub_prefix": _p("三级前缀，at=直接用二级域名", type="string"),
            "domain": _p("自有域名（domain_mode=self 时用）", type="string"),
            "origin": _p("回源地址（cdn 类型才需要）", type="string")},
            "required": ["name", "site_type"]}}},
    {"type": "function", "function": {"name": "eco_cdn_site_info",
        "description": "【用途】查单个 CDN 站点详情与当前状态。",
        "parameters": {"type": "object", "properties": {"site_id": _p("站点 id", type="integer")}, "required": ["site_id"]}}},
    {"type": "function", "function": {"name": "eco_cdn_check_dns",
        "description": "【用途】触发 CDN 站点的 DNS 检测，确认解析是否生效。",
        "parameters": {"type": "object", "properties": {"site_id": _p("站点 id", type="integer")}, "required": ["site_id"]}}},
    {"type": "function", "function": {"name": "eco_cdn_deploy",
        "description": ("【用途】把静态网站文件部署到已创建的静态站点：传 site_id 和 files（路径→文件内容，"
            "例如 {\"index.html\": \"<html>...\"}），按文件逐个上传（单文件 ≤5MB）。"),
        "parameters": {"type": "object", "properties": {
            "site_id": _p("静态站点 id", type="integer"),
            "files": _p("文件字典：相对路径 -> 文本内容", type="object")},
            "required": ["site_id", "files"]}}},
    {"type": "function", "function": {"name": "eco_cdn_pull",
        "description": ("【用途】把某个 CDN 站点上已经部署的线上文件拉回当前工具机工作目录（/root/neswork），"
            "用于在现有站点基础上修改：先 pull，再改，再 deploy 覆盖。"),
        "parameters": {"type": "object", "properties": {
            "site_id": _p("站点 id", type="integer"),
            "subdir": _p("拉到 /root/neswork 下的子目录名，默认 cdn-<站点id>", type="string")},
            "required": ["site_id"]}}},
    {"type": "function", "function": {"name": "eco_cdn_https",
        "description": ("【用途】为 CDN 站点开启或关闭 HTTPS。开启前需 DNS 已解析生效；开启后平台异步签发证书，"
            "返回 status=issuing 表示签发中，稍后用 eco_cdn_site_info 复查。"),
        "parameters": {"type": "object", "properties": {
            "site_id": _p("站点 id", type="integer"),
            "enabled": _p("true=开启 HTTPS，false=关闭", type="boolean")},
            "required": ["site_id"]}}},
    {"type": "function", "function": {"name": "eco_mail_status",
        "description": "【用途】查当前用户的新启年邮箱状态（有没有邮箱、邮箱地址）。发邮件或给网站加验证码前先查。",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "eco_mail_check_prefix",
        "description": "【用途】检查邮箱前缀是否可用，返回 xxx@newera2625.top 是否被占用。",
        "parameters": {"type": "object", "properties": {"prefix": _p("邮箱前缀，例如 xiaoqinmo", type="string")}, "required": ["prefix"]}}},
    {"type": "function", "function": {"name": "eco_mail_create",
        "description": "【用途】开通新启年邮箱（前缀@newera2625.top），成功返回邮箱地址。",
        "parameters": {"type": "object", "properties": {"prefix": _p("邮箱前缀", type="string")}, "required": ["prefix"]}}},
    {"type": "function", "function": {"name": "eco_mail_send",
        "description": "【用途】用当前用户的新启年邮箱发送邮件；没有邮箱会返回 no_mailbox，需要先开通。",
        "parameters": {"type": "object", "properties": {
            "to": _p("收件人邮箱", type="string"), "subject": _p("主题", type="string"),
            "body": _p("正文", type="string"), "is_html": _p("正文是否为 HTML", type="boolean")},
            "required": ["to", "subject", "body"]}}},
    {"type": "function", "function": {"name": "eco_mail_inbox",
        "description": "【用途】读取当前用户新启年邮箱的收件箱（最近若干封）。",
        "parameters": {"type": "object", "properties": {"limit": _p("最多几封，默认 10", type="integer")}}}},
    {"type": "function", "function": {"name": "eco_api_list",
        "description": "【用途】查询新启年 API 市场对外开放的数据接口清单（名称/路径/方法/分类/参数/基址）以及我已有哪些令牌。这里是给用户的项目调用外部数据接口用的开放 API 市场（如 IP 归属查询），不是读取本对话、服务器文件、账号内部信息或系统状态的接口。只在任务真的需要平台实时数据时调用一次；写文案、写网页、写代码等纯文件任务不要调用，也不要当开场探测。调用时用 api_account 复用现成密钥。",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "eco_api_token_create",
        "description": ("【用途】为新启年 API 市场生成一个新的接口密钥（token），用于调用对外开放的数据接口。"
            "返回的 token 直接可用；需要调用 API 前若没有可用密钥，可用本工具生成，不要复用 SSO 登录令牌。"),
        "parameters": {"type": "object", "properties": {
            "name": _p("令牌名称，便于区分用途", type="string")},
            "required": []}}},
    {"type": "function", "function": {"name": "eco_api_token_revoke",
        "description": ("【用途】吊销（停用）新启年 API 市场里的一个开放接口密钥，使其立即失效。"
            "可用 id（api_account 返回的 id）或 token 本身指定；不可恢复，需要时重新用 api_token_create 生成。"),
        "parameters": {"type": "object", "properties": {
            "id": _p("令牌 id（api_account/api_list 返回）", type="integer"),
            "token": _p("或直接传令牌字符串", type="string")},
            "required": []}}},
    {"type": "function", "function": {"name": "eco_api_account",
        "description": "【用途】查看新启年 API 市场的账户额度与服务端预置的可复用接口密钥（token 直接复用，AI 不自行创建）。这里查的是对外数据接口市场，不是对话、服务器或账号内部信息。仅在确实要调用平台 API 时查一次，与 api_list 结果一起用，不要反复调用。",
        "parameters": {"type": "object", "properties": {}}}},
]

# DNS / CDN / 邮箱 / API 拆成四个独立工具族，不再统一 eco_ 前缀
_ECO_RENAME = [("eco_dns_", "dns_"), ("eco_cdn_", "cdn_"), ("eco_mail_", "mail_"), ("eco_api_", "api_")]
def _split_eco_defs(defs):
    dump = json.dumps(defs, ensure_ascii=False)
    for a, b in _ECO_RENAME:
        dump = dump.replace(a, b)
    return json.loads(dump)
ECO_TOOL_DEFS = _split_eco_defs(ECO_TOOL_DEFS)
TOOL_DEFS = TOOL_DEFS + ECO_TOOL_DEFS + seven_tools.TOOL_DEFS + mozhu_tools.TOOL_DEFS

# 对话模式（无云电脑、无文件传输）允许调用的纯 API 生态工具，按类别分组（前端"工具"菜单按类别开关）：
# 只用 HTTP 调新启年后端，不碰工具机工作目录、不上传/下载文件。
# 明确排除：cdn_deploy / cdn_pull（文件相关）、所有 browser_* / terminal_exec / desktop_* / 文件工具。
CHAT_TOOL_GROUPS = {
    "search": ("web_search",),
    "cdn": ("cdn_sites", "cdn_site_info", "cdn_check_dns", "cdn_https", "cdn_create"),
    "dns": ("dns_list", "dns_check_prefix", "dns_create", "dns_records", "dns_add_record"),
    "mail": ("mail_status", "mail_check_prefix", "mail_create", "mail_send", "mail_inbox"),
    "api": ("api_list", "api_account", "api_token_create", "api_token_revoke"),
    "sso": ("sso_info",),
    "sevenep": tuple(seven_tools.TOOL_NAMES),
    "mozhu": tuple(mozhu_tools.CHAT_TOOL_NAMES),
}
CHAT_API_TOOL_NAMES = {n for names in CHAT_TOOL_GROUPS.values() for n in names}
# 当前对话会话启用中的工具集合（由 _chat_reply 按用户勾选写入；未写入时默认全部允许）
CHAT_ALLOWED = {}
# 用户明确同意部署到 CDN 的会话集合（由用户原话或 ask_user 回答授权，AI 不能自行上传）
DEPLOY_CONSENT = set()


def chat_tool_names(selected=None):
    """把用户勾选的类别/工具名展开成工具名集合；selected 为 None 表示全部启用，[] 表示全部关闭。"""
    if selected is None:
        return set(CHAT_API_TOOL_NAMES)
    out = set()
    for item in selected:
        key = str(item or "").strip().lower()
        if key in CHAT_TOOL_GROUPS:
            out.update(CHAT_TOOL_GROUPS[key])
        elif key in CHAT_API_TOOL_NAMES:
            out.add(key)
    return out

WAIT_TOOL = {
    "type": "function",
    "function": {
        "name": "wait",
        "description": ("【用途】等待一段时间再继续，用于构建、部署、克隆、外部任务还没出结果的场景。"
                        "等待期间不算不活跃，不会被回收；本工具本身不会超时。"
                        "【怎么调】seconds 为等待秒数，默认 300，最大 1200（20 分钟）。"
                        "【注意】只在确有异步任务要等时用；能直接拿到结果的不要用等待。"),
        "parameters": {
            "type": "object",
            "properties": {
                "seconds": _p("等待秒数，默认 300，最大 1200", type="number"),
                "reason": _p("本次等待的原因，简短说明", type="string"),
            },
            "required": [],
        },
    },
}
PORT_MAP_TOOL = {
    "type": "function",
    "function": {
        "name": "preview",
        "description": (
            "【工具名称】预览：把云电脑上刚启动的网站或服务变成用户可以立即打开的临时公网链接。"
            "它只负责“预览/公网访问”，不是 CDN 部署，不会修改 CDN 站点，也不需要用户有任何 CDN 配置。\n"
            "【最重要】用户说“给我预览链接 / 生成完给我预览 / 给我公网地址 / 预览一下”时，默认用本工具生成预览链接，"
            "直接把返回的链接给用户；不要反问要不要部署 CDN，不要调用 cdn_deploy/cdn_create 等 CDN 工具。"
            "只有用户明确说“部署到 CDN / 上线托管 / 分配二级域名”时才使用 CDN 工具。\n"
            "【两种入口】\n"
            "1) mode=domain（网页首选）：把云电脑本地 TCP 端口映射成 HTTPS 链接 "
            "https://<随机前缀>.preview.newera2625.top/ ，公网使用标准 443（HTTP 80 自动跳转），链接不带端口；"
            "前缀由系统随机生成（p-xxxxxxxx），不能自定义。\n"
            "2) mode=port（TCP/UDP 服务）：映射成 preview.newera2625.top:<public_port>；TCP/UDP 都支持，UDP 只能用这个模式；"
            "public_port 可留空自动分配，或先用 action=free_ports 查空闲端口再指定。\n"
            "【使用步骤】先确保服务已在云电脑启动并监听 127.0.0.1:<local_port>（或 0.0.0.0）；调用 action=create，"
            "传 local_port、protocol、mode；成功后把工具返回的公网地址原样告诉用户。不要自己拼接或编造链接，"
            "不要用 terminal_exec/ssh_exec 手写 SSH 隧道代替本工具。\n"
            "【动作】create=创建预览（需要 local_port、protocol、mode）；free_ports=查询空闲公网端口（可选 protocol、count）；"
            "list=查看当前任务已有预览映射；delete=按 map_id 删除映射。\n"
            "【有效期】每条预览从创建起 1 小时内有效，到期自动失效并从公网移除；必须告诉用户“1 小时内有效”，"
            "不能把链接说成永久有效。预览依赖当前任务的云电脑，云电脑回收后映射也会失效。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": _p("操作：create 创建预览链接；delete 删除预览映射；list 查看当前任务的预览映射；free_ports 查询空闲公网端口",
                             type="string", enum=["create", "delete", "list", "free_ports"]),
                "local_port": _p("云电脑上网站/服务实际监听的本地端口，1-65535（create 必填；例：http.server 8090 就填 8090）", type="integer"),
                "protocol": _p("协议：tcp（网页默认）或 udp；UDP 只能配合 mode=port", type="string", enum=["tcp", "udp"]),
                "mode": _p("公网入口：domain=网页预览，HTTPS 随机子域名（仅 TCP，443 标准端口、链接不带端口）；port=公网端口（TCP/UDP 服务）",
                           type="string", enum=["domain", "port"]),
                "public_port": _p("可选：指定空闲公网端口（20000-24999，仅 mode=port）；不填自动分配", type="integer"),
                "map_id": _p("delete 时必填：要删除的预览映射 id", type="string"),
                "count": _p("free_ports 时返回多少个空闲端口，默认 10", type="integer"),
            },
            "required": ["action"],
        },
    },
}
TOOL_DEFS = TOOL_DEFS + [WAIT_TOOL, PORT_MAP_TOOL]

COMMON_TOOL_DEFS = [
    {"type": "function", "function": {
        "name": "curl",
        "description": ("【用途】在云端工具机上用 curl 发起 HTTP 请求：抓网页/接口、GET/POST 请求、下载文件到工具机。"
                        "这是通用网络请求工具，任何公网 URL 都可以请求，和“新启年 API 市场”无关，需要外部网页/接口数据时直接用它，不需要用户教。\n"
                        "【怎么调】给 url；GET 默认即可；POST 可传 method='POST' 加 json（对象）或 data（字符串）或 form（键值对象）；"
                        "headers 传自定义请求头；需要下载文件传 output（如 /root/neswork/page.html 或相对 /root/neswork 的路径），"
                        "工具会返回 HTTP 状态码、响应头摘要和正文（或文件保存路径）。\n"
                        "【注意】请求超时默认 90 秒、最长 900 秒；网页内容较长时用 max_chars 控制返回长度。"),
        "parameters": {"type": "object", "properties": {
            "url": _p("请求地址，必须以 http:// 或 https:// 开头", type="string"),
            "method": _p("HTTP 方法，默认 GET（GET/POST/PUT/PATCH/DELETE/HEAD）", type="string"),
            "headers": _p('请求头对象，例如 {"User-Agent": "Mozilla/5.0"}', type="object"),
            "json": _p("JSON 请求体对象（自动加 Content-Type: application/json）", type="object"),
            "data": _p("原始请求体字符串（例如表单字符串）", type="string"),
            "form": _p("表单字段对象，会按 -F key=value 提交", type="object"),
            "output": _p("可选：把响应正文保存为工具机文件（绝对路径或相对 /root/neswork 的路径）", type="string"),
            "timeout": _p("请求超时秒数，默认 90，最大 900", type="number"),
            "max_chars": _p("返回正文最多保留多少字符，默认 12000", type="integer"),
            "insecure": _p("true=忽略 HTTPS 证书校验", type="boolean")},
            "required": ["url"]}}},
    {"type": "function", "function": {
        "name": "ssh_exec",
        "description": ("【用途】在云端工具机上用 SSH 登录远程服务器并执行命令，支持密码登录（自动用 sshpass；Windows 已预装 sshpass.exe，Linux 缺失时自动 apt 安装）或私钥登录。"
                        "适合登录用户自己的 VPS、GitHub 机器、路由器等执行命令、查服务、部署。\n"
                        "【怎么调】给 host、username、command；密码登录传 password，私钥登录传 key_path（工具机上的私钥路径）；"
                        "端口默认 22；返回值包含退出码和命令输出。\n"
                        "【注意】命令在远程主机执行，不是工具机本地；需要传文件请配合 scp_copy。"),
        "parameters": {"type": "object", "properties": {
            "host": _p("远程主机 IP 或域名", type="string"),
            "port": _p("SSH 端口，默认 22", type="integer"),
            "username": _p("SSH 用户名，例如 root", type="string"),
            "password": _p("SSH 密码（使用 sshpass 密码登录；私钥登录不需要）", type="string"),
            "key_path": _p("可选：工具机上的 SSH 私钥路径（与 password 二选一）", type="string"),
            "command": _p("要在远程主机上执行的命令", type="string"),
            "timeout": _p("命令超时秒数，默认 120，最大 900", type="number")},
            "required": ["host", "username", "command"]}}},
    {"type": "function", "function": {
        "name": "scp_copy",
        "description": ("【用途】在工具机和远程服务器之间传文件，使用 SCP，支持密码登录（sshpass）或私钥。"
                        "direction='upload' 把工具机文件上传到远程；direction='download' 把远程文件下载到工具机项目工作目录或绝对路径。\n"
                        "【怎么调】填 host、username、password 或 key_path、direction、local_path（工具机路径）、remote_path（远程路径）。"
                        "上传前会自动创建本地目录；下载后文件可直接用 upload_file 发布。"),
        "parameters": {"type": "object", "properties": {
            "host": _p("远程主机 IP 或域名", type="string"),
            "port": _p("SSH 端口，默认 22", type="integer"),
            "username": _p("SSH 用户名", type="string"),
            "password": _p("SSH 密码（sshpass 登录）", type="string"),
            "key_path": _p("可选：工具机上的 SSH 私钥路径", type="string"),
            "direction": _p("upload=工具机传到远程；download=远程下载到工具机", type="string", enum=["upload", "download"]),
            "local_path": _p("工具机上的文件路径（相对路径按项目工作目录解析）", type="string"),
            "remote_path": _p("远程主机上的文件路径", type="string"),
            "timeout": _p("超时秒数，默认 180，最大 900", type="number")},
            "required": ["host", "username", "direction", "local_path", "remote_path"]}}},
    {"type": "function", "function": {
        "name": "list_upload_files",
        "description": ("【用途】查看用户上传到云端工具机的附件目录里的真实文件（文件名、完整路径、大小；Linux 为 /root/nesattach，Windows 为 C:\\workspace\\nesattach），"
                        "包括通过香港中转直传的附件和从检查点恢复的附件。"
                        "用户说“看看我上传的文件/附件目录里有什么”或需要确认附件是否已经在工具机上时调用；"
                        "只查看会话上传记录用 list_uploads，读取具体文件用 read_upload / view_upload_image / extract_upload。\n"
                        "【怎么调】直接调用即可；要看子目录传 path（相对于 /root/nesattach）。"),
        "parameters": {"type": "object", "properties": {
            "path": _p("可选：查看 /root/nesattach 下的哪个子目录，默认整个附件目录", type="string"),
            "max_results": _p("最多列出多少个文件，默认 200", type="integer")},
            "required": []}}},
]
TOOL_DEFS = TOOL_DEFS + COMMON_TOOL_DEFS + common_tools.TOOL_DEFS + search_tools.TOOL_DEFS
WAITS = {}
_WS_READY_AT = {}


TERMINAL_ACTIONS = {"terminal_exec": "terminal_exec"}
DESKTOP_ACTIONS = {
    "desktop_launch": "desktop_launch",
    "desktop_screenshot": "desktop_screenshot",
    "desktop_click": "desktop_click",
    "desktop_double_click": "desktop_double_click",
    "desktop_drag": "desktop_drag",
    "desktop_scroll": "desktop_scroll",
    "desktop_type": "desktop_type",
    "desktop_key": "desktop_key",
    "desktop_key_combo": "desktop_key_combo",
    "desktop_windows": "desktop_windows",
    "desktop_focus": "desktop_focus",
    "desktop_env": "desktop_env",
}
DESKTOP_NATIVE = {
    "desktop_launch": "native_desktop_launch",
    "desktop_screenshot": "native_desktop_screenshot",
    "desktop_click": "native_desktop_click",
    "desktop_double_click": "native_desktop_double_click",
    "desktop_drag": "native_desktop_drag",
    "desktop_scroll": "native_desktop_scroll",
    "desktop_type": "native_desktop_type",
    "desktop_key": "native_desktop_key",
    "desktop_key_combo": "native_desktop_key_combo",
    "desktop_windows": "native_desktop_windows",
    "desktop_focus": "native_desktop_focus",
    "desktop_env": "native_desktop_env",
}

BROWSER_ACTIONS = {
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
    "browser_verify": "verify",
}


# ---------------------------------------------------------------- sqlite helpers
def _db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_tools_db():
    os.makedirs(SHOT_DIR, exist_ok=True)
    conn = _db()
    conn.execute("""CREATE TABLE IF NOT EXISTS browser_sessions(
        sid TEXT PRIMARY KEY, username TEXT, conv_id TEXT, worker TEXT,
        created_at REAL, last_used REAL, url TEXT, title TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS shots(
        name TEXT PRIMARY KEY, username TEXT, conv_id TEXT, created_at REAL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_user ON browser_sessions(username)")
    conn.commit()
    conn.close()


def _bind_session(sid, username, conv_id, worker, url="", title=""):
    now = time.time()
    conn = _db()
    conn.execute("""INSERT INTO browser_sessions(sid, username, conv_id, worker, created_at, last_used, url, title)
                    VALUES(?,?,?,?,?,?,?,?)
                    ON CONFLICT(sid) DO UPDATE SET last_used=excluded.last_used,
                    url=excluded.url, title=excluded.title, worker=excluded.worker,
                    conv_id=excluded.conv_id""",
                 (sid, username, conv_id or "", worker, now, now, url or "", title or ""))
    conn.commit()
    conn.close()


def _latest_desktop_session(username, conv_id=""):
    """任务会话里最近一次 desktop_launch 打开的桌面会话（sid 以 d_ 开头）。
    模型经常忘记回传 session_id，桌面动作按这个兜底，避免“请先 desktop_launch”的死循环。"""
    conn = _db()
    try:
        if conv_id:
            row = conn.execute(
                "SELECT * FROM browser_sessions WHERE username=? AND conv_id=? AND substr(sid,1,2)='d_' "
                "ORDER BY last_used DESC LIMIT 1", (username, conv_id)).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM browser_sessions WHERE username=? AND substr(sid,1,2)='d_' "
                "ORDER BY last_used DESC LIMIT 1", (username,)).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    rec = dict(row)
    if time.time() - (rec.get("last_used") or 0) > SESSION_TTL:
        return None
    return rec


def _lookup_session(sid, username):
    conn = _db()
    row = conn.execute("SELECT * FROM browser_sessions WHERE sid=?", (sid,)).fetchone()
    conn.close()
    if not row or row["username"] != username:
        return None
    if time.time() - (row["last_used"] or 0) > SESSION_TTL:
        return None
    return dict(row)


def _is_local_preview_url(url):
    try:
        return (urllib.parse.urlsplit(str(url or "")).hostname or "").lower() in (
            "127.0.0.1", "localhost", "0.0.0.0", "::1")
    except Exception:
        return False


def _find_reuse_session(username, conv_id, url, os_pref="auto", worker_hint=""):
    """同一站点优先复用最近的浏览器会话，避免重复打开丢失登录态。"""
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except Exception:
        return None
    if not host:
        return None
    conn = _db()
    rows = conn.execute(
        """SELECT * FROM browser_sessions WHERE username=? AND last_used>?
           ORDER BY (conv_id=?) DESC, last_used DESC LIMIT 12""",
        (username, time.time() - SESSION_TTL, conv_id or "")).fetchall()
    conn.close()
    want_os = (os_pref or "auto").lower()
    for r in rows:
        if (r["title"] or "") in ("terminal", "desktop"):
            continue
        try:
            cur_host = (urllib.parse.urlsplit(r["url"] or "").hostname or "").lower()
        except Exception:
            continue
        if cur_host != host:
            continue
        w = r["worker"] or ""
        if worker_hint and w != worker_hint:
            continue
        if want_os not in ("", "auto"):
            w_os = "linux" if w == "local" else w.split("-", 1)[0]
            if want_os != w_os:
                continue
        return dict(r)
    return None


def _delete_session(sid, username):
    conn = _db()
    conn.execute("DELETE FROM browser_sessions WHERE sid=? AND username=?", (sid, username))
    conn.commit()
    conn.close()


def _touch_session(sid, url="", title=""):
    conn = _db()
    conn.execute("UPDATE browser_sessions SET last_used=?, url=?, title=? WHERE sid=?",
                 (time.time(), url or "", title or "", sid))
    conn.commit()
    conn.close()


def delete_user_shots(username):
    conn = _db()
    rows = conn.execute("SELECT name FROM shots WHERE username=?", (username,)).fetchall()
    for r in rows:
        try:
            os.remove(os.path.join(SHOT_DIR, r["name"]))
        except Exception:
            pass
    conn.execute("DELETE FROM shots WHERE username=?", (username,))
    conn.execute("DELETE FROM browser_sessions WHERE username=?", (username,))
    conn.commit()
    conn.close()


def shot_data_url(url):
    """把 /shots/<name> 截图转成可直接发给多模态模型的 data URL。"""
    if not url:
        return ""
    name = os.path.basename(str(url).split("?")[0])
    if not re.match(r"^[a-f0-9]{32}\.(png|jpg|jpeg)$", name or "", re.I):
        return ""
    path = os.path.join(SHOT_DIR, name)
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > 2500000:
            return ""
        raw = open(path, "rb").read()
    except Exception:
        return ""
    if not raw:
        return ""
    mime = "image/png" if name.lower().endswith(".png") else "image/jpeg"
    return "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode("ascii"))


def save_shot(b64, username, conv_id):
    if not b64:
        return ""
    if len(b64) > MAX_SHOT_B64:
        return ""
    try:
        raw = base64.b64decode(b64)
    except Exception:
        return ""
    if len(raw) < 1000 or not (raw.startswith(b"\xff\xd8") or raw.startswith(b"\x89PNG")):
        return ""
    os.makedirs(SHOT_DIR, exist_ok=True)
    name = uuid.uuid4().hex + (".jpg" if raw.startswith(b"\xff\xd8") else ".png")
    with open(os.path.join(SHOT_DIR, name), "wb") as f:
        f.write(raw)
    conn = _db()
    conn.execute("INSERT OR REPLACE INTO shots(name, username, conv_id, created_at) VALUES(?,?,?,?)",
                 (name, username, conv_id or "", time.time()))
    conn.commit()
    conn.close()
    return "/shots/" + name


# ---------------------------------------------------------------- worker fleet
_HTTP_SHARED = {"client": None, "loop_id": 0}


def _shared_http():
    """复用同一条到工具机的 HTTP 长连接（经 SSH 隧道），省掉每次调用的建连握手。"""
    try:
        loop = asyncio.get_running_loop()
        lid = id(loop)
    except RuntimeError:
        lid = 0
    cl = _HTTP_SHARED.get("client")
    if cl is None or cl.is_closed or _HTTP_SHARED.get("loop_id") != lid:
        cl = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32,
                                keepalive_expiry=45.0),
            timeout=httpx.Timeout(30.0, connect=5.0),
        )
        _HTTP_SHARED["client"] = cl
        _HTTP_SHARED["loop_id"] = lid
    return cl


# Windows 对话专用的工具说明：整段改写，不再出现 Linux 或 /root 字样。
WIN_TOOL_TEXT = {
    "terminal_exec": (
        "【用途】在 Windows 云电脑执行一条命令，返回 stdout/stderr 和退出码。写脚本、跑构建、查版本、处理文件用它。\n"
        "【怎么调】command 写完整命令；默认工作目录就是 C:\\workspace\\neswork（Git Bash 中为 /c/workspace/neswork），"
        "不需要 cd 或 mkdir；cwd 一般不用传，确需传只填该项目目录或其中子目录。"
        "默认 shell 是 Git Bash（bash 语法）；需要 Windows 原生能力时传 shell=powershell 或 shell=cmd，工作目录会自动设为 C:\\workspace\\neswork。"
        "安装依赖/编译等长命令显式传 timeout=900（最长 900 秒）。"
        "启动网站、开发服务器、长期进程传 background=true，工具立即返回 pid 和日志路径，"
        "再用 browser_navigate 访问 http://127.0.0.1:端口/。\n"
        "【目录】项目工作目录 C:\\workspace\\neswork；文件工具 read_file/write_file/edit_file/list_files/search_files/upload_file "
        "和 terminal_exec 全部以它为准，命令里不用再拼项目路径。构建产物放 C:\\workspace\\nesbuild，截图放 C:\\workspace\\nesshot，用户附件在 C:\\workspace\\nesattach。"
        "已预装 ssh、scp、sshpass、curl、git、jq、zip、unzip、tar、python3、node、go、dotnet、csc。"
        "需要等待异步任务时用 wait 工具，最长 20 分钟。同一任务连续执行命令时带上返回的 session_id 可保持同一个 shell 和目录。\n"
        "【注意】打开网页用 browser_navigate，打开桌面应用或 EXE 用 desktop_launch。"
        "不要在命令里自己截屏（CopyFromScreen、PrintWindow、BitBlt 这类会被直接拒绝），"
        "看应用界面用 desktop_screenshot，它只返回应用窗口、不带桌面。"
        "不要用 8080 端口（工具机自身服务占用）；需要浏览器验收时自己用 background=true 启动静态服务（可用 8090），动态服务用 8100 以上端口。"
        "清理自己起的后台进程用 kill_process 或 taskkill /F /T /PID，保留 worker 和 sshd 隧道。"
    ),
    "curl": (
        "【用途】在 Windows 云电脑上用 curl 发起 HTTP 请求：抓网页/接口、GET/POST、下载文件到工具机。\n"
        "【怎么调】给 url；GET 默认即可；POST 可传 method='POST' 加 json（对象）或 data（字符串）或 form（键值对象）；"
        "headers 传自定义请求头；需要下载文件传 output（如 C:\\workspace\\neswork\\page.html 或相对该目录的路径），"
        "工具会返回 HTTP 状态码、响应头摘要和正文（或文件保存路径）。请求超时默认 90 秒、最长 900 秒；网页内容较长时用 max_chars 控制返回长度。"
    ),
    "desktop_launch": (
        "【用途】在 Windows 云电脑启动应用，并只截取该应用窗口。可启动内置应用（notepad/paint/calc/explorer/edge/chrome），"
        "也可以传 path 启动任意 EXE，例如 C:\\workspace\\neswork\\dist\\app.exe。\n"
        "【怎么调】app 或 path 二选一；可选 args（命令行参数）、cwd（启动目录，默认程序所在目录）、title（窗口标题匹配）。"
        "启动后直接返回该窗口截图，用户和你都能看到；后续用 desktop_screenshot 复查，坐标用窗口内相对坐标。"
    ),
    "desktop_screenshot": (
        "【用途】截取 Windows 应用窗口并返回图片。范围自动判断：程序只有一个窗口就只截这个窗口；"
        "同一程序有多个窗口（弹窗、子窗口、提示框）时，自动合成一张全景图，每窗左上角标 #1 #2 序号。"
        "图里只有应用窗口，不会带上桌面、任务栏或其他程序。\n"
        "【怎么调】不传参数则截最近操作的那个应用窗口；显式指定范围用 scope：window=只截当前窗口（点击坐标以它为准）、"
        "all=全部窗口、screen=当前整屏。窗口最小化时先 desktop_focus。"
        "不要用 terminal_exec 里的 PowerShell/C# 截整屏，那种图会带上桌面。"
    ),
    "desktop_env": (
        "【用途】给本任务开一个专属桌面：上面只有你启动的程序，没有桌面图标、任务栏和其他程序，截图干净、点击不被遮挡。\n"
        "【怎么调】动作多、弹窗多、或需要整屏截图证明效果时，先 desktop_env(action=\"create\")，再 desktop_launch，"
        "之后所有截图和点击都在这个桌面上。任务收尾前必须 desktop_env(action=\"leave\") 切回用户桌面。"
    ),
    "desktop_windows": (
        "【用途】列出当前桌面的应用窗口（标题、位置、尺寸、pid、hwnd），返回值里直接给出清单文本。\n"
        "【怎么调】确认程序是否启动、有几个窗口、该聚焦哪个窗口时用它；同一 pid 的多个 hwnd 就是同一个程序的多窗口。"
    ),
    "desktop_click": (
        "【用途】在 Windows 应用窗口里点击（按钮、输入框、列表项、菜单都用它）。\n"
        "【怎么调】x/y 是 desktop_launch/desktop_screenshot 返回图片里的像素坐标：图片左上角是 (0,0)，"
        "按图片上看到的位置直接填，不用换算。点输入框用 desktop_click 定位后再 desktop_type 输入文字；"
        "点完返回新截图，按新截图确认是否点中。\n"
        "【注意】同一位置连点没反应就先 desktop_screenshot 核对位置，或改 desktop_double_click。"
    ),
    "desktop_type": (
        "【用途】向当前 Windows 应用窗口输入文字（文本框、编辑框、地址栏）。\n"
        "【怎么调】先 desktop_click 点中目标输入框，再 desktop_type(text=\"要输入的内容\")；"
        "中文直接写，不需要转码。要按回车提交再调 desktop_key(key=\"Enter\")。"
    ),
}
WIN_PARAM_TEXT = {
    "工作目录": "工作目录，默认 C:\\workspace\\neswork；不要填其他盘符目录",
}


def windows_tool_defs(tool_defs):
    """生成 Windows 专用工具定义：先整段替换关键工具说明，再清掉所有 Linux 与 /root 说法。"""
    out = []
    for d in tool_defs or []:
        d = dict(d)
        fn = dict(d.get("function") or {})
        name = fn.get("name") or ""
        if name in WIN_TOOL_TEXT:
            fn["description"] = WIN_TOOL_TEXT[name]
        _params = fn.get("parameters") or {}
        _props = _params.get("properties") or {}
        for _pn, _pv in list(_props.items()):
            if not isinstance(_pv, dict):
                continue
            _enum = _pv.get("enum")
            if isinstance(_enum, list) and "linux" in _enum:
                # Windows 对话里不暴露 linux 选项，只留 auto / windows
                _pv["enum"] = [x for x in _enum if x != "linux"]
                _pv["description"] = re.sub(r"/?linux\s*[/、]?\s*", "", str(_pv.get("description") or ""),
                                            flags=re.I).replace("auto/ windows", "auto/windows")
        out.append({**d, "function": fn})
    return strip_linux(out)


_LINUX_WORDS = ("Linux", "/root", "apt-get", "/bin/bash", "/proc", "systemctl", "sudo ")


def _clean_lines(text):
    """把“Linux …，Windows …”这类对照说法收敛成只剩 Windows 部分；无可保留内容才丢弃该片段。"""
    if not isinstance(text, str):
        return text
    keep = []
    for seg in text.replace("\r", "").split("\n"):
        if not any(w in seg for w in _LINUX_WORDS):
            keep.append(seg)
            continue
        s2 = re.sub(r"[（(]?\s*Linux[^，,；;\n）)]{0,90}[，,；;]?\s*Windows\s*([^）)；;\n]*)[）)]?",
                    r" \1", seg)
        s2 = re.sub(r"[（(]\s*Linux[^）)\n]*[）)]", "", s2)
        s2 = re.sub(r"Linux[^。；;\n]{0,120}?[。；;]?", "", s2).strip()
        s2 = re.sub(r"[ \t]{2,}", " ", s2).strip(" ，,；;")
        if not s2 or any(w in s2 for w in _LINUX_WORDS):
            continue
        keep.append(s2)
    return "\n".join(keep)


def strip_linux(obj):
    """从字符串或工具定义里彻底移除 Linux 说法与 /root 路径。"""
    if isinstance(obj, dict):
        return {k: strip_linux(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [strip_linux(v) for v in obj]
    if not isinstance(obj, str):
        return obj
    t = obj
    for a, b in (("/root/neswork", r"C:\workspace\neswork"),
                 ("/root/nesattach", r"C:\workspace\nesattach"),
                 ("/root/nesbuild", r"C:\workspace\nesbuild"),
                 ("/root/nesshot", r"C:\workspace\nesshot")):
        t = t.replace(a, b)
    if any(w in t for w in _LINUX_WORDS):
        t = _clean_lines(t)
    return t


def worker_is_windows(worker_id):
    """按工具机 id 判断系统（win-N=Windows，linux-N=Linux），无需等心跳。"""
    wid = str(worker_id or "").strip()
    if wid.startswith("win-"):
        return True
    if wid.startswith("linux-"):
        return False
    try:
        w = WORKERS.workers.get(wid)
        return bool(w and w.get("os") == "windows")
    except Exception:
        return False


def _local_peer(worker_id):
    """本地电脑（win-loc-xxx）返回其目录布局 dict，否则 None。"""
    if not str(worker_id or "").startswith("win-loc-"):
        return None
    try:
        import local_devices
        return local_devices.paths_of(worker_id) or {}
    except Exception:
        return {}


def work_dir(worker_id=""):
    """工具机唯一项目工作目录的原生写法。"""
    _lp = _local_peer(worker_id)
    if _lp and _lp.get("work"):
        return str(_lp["work"]).replace("/", "\\")
    return r"C:\workspace\neswork" if worker_is_windows(worker_id) else "/root/neswork"


def attach_dir(worker_id=""):
    """工具机附件目录的原生写法。"""
    _lp = _local_peer(worker_id)
    if _lp and _lp.get("attach"):
        return str(_lp["attach"]).replace("/", "\\")
    return r"C:\workspace\nesattach" if worker_is_windows(worker_id) else "/root/nesattach"


class WorkerManager:
    def __init__(self):
        self.workers = {}
        for (os_name, slot), port in WORKER_PORTS.items():
            wid = ("linux-%d" if os_name == "linux" else "win-%d") % slot
            self.workers[wid] = {
                "id": wid, "os": os_name, "slot": slot, "port": port,
                "online": False, "busy": False, "sessions": 0,
                "last_seen": 0, "error": "", "jobs": 0, "fails": 0,
            }
        self._task = None
        self._stop = False
        self._local_jobs = 0

    def labels(self):
        return {w["id"]: w for w in self.workers.values()}

    def add_local(self, device_id, name="我的电脑", username=""):
        w = self.workers.get(device_id)
        if w is None:
            w = {"id": device_id, "os": "windows", "slot": 0, "port": 0,
                 "online": True, "busy": False, "sessions": 0, "last_seen": time.time(),
                 "error": "", "jobs": 0, "fails": 0}
            self.workers[device_id] = w
        w.update({"os": "windows", "slot": 0, "port": 0, "local": True, "online": True,
                  "name": name or "我的电脑", "username": username, "last_seen": time.time(),
                  "error": ""})
        return w

    def mark_local_offline(self, device_id):
        w = self.workers.get(device_id)
        if w:
            w["online"] = False
            w["busy"] = False
            w["error"] = "本地电脑未连接"

    async def probe_one(self, w):
        if w.get("local"):
            try:
                import local_devices as _ld
                c = _ld.conn_of(w["id"])
                on = _ld.is_online(w["id"])
                w["online"] = bool(on)
                if on and c:
                    w["busy"] = bool(c.busy)
                    w["sessions"] = int(c.sessions or 0)
                    w["last_seen"] = time.time()
                    w["name"] = c.name
                w["error"] = "" if on else "本地电脑未连接"
            except Exception as e:
                w["online"] = False
                w["error"] = str(e)[:100]
            return
        url = "http://127.0.0.1:%d/health" % w["port"]
        try:
            async with httpx.AsyncClient(timeout=4.0, trust_env=False) as _hc:
                r = await _hc.get(url, headers={"X-Worker-Token": WORKER_TOKEN})
            if r.status_code == 200:
                d = r.json()
                w["online"] = bool(d.get("ok", True))
                w["busy"] = bool(d.get("busy"))
                w["sessions"] = int(d.get("sessions") or 0)
                w["last_seen"] = time.time()
                w["error"] = ""
                w["fails"] = 0
                return
            w["error"] = "health HTTP %d" % r.status_code
        except Exception as e:
            w["error"] = str(e)[:120] or e.__class__.__name__
        # 工具机忙的时候单次心跳可能超时，连续两次失败才认定离线，避免误判把可用机器丢掉
        w["fails"] = int(w.get("fails") or 0) + 1
        if w["fails"] >= 2:
            w["online"] = False
            w["busy"] = False

    async def probe_all(self):
        await asyncio.gather(*[self.probe_one(w) for w in self.workers.values()], return_exceptions=True)

    async def _loop(self):
        while not self._stop:
            try:
                await self.probe_all()
            except Exception:
                pass
            await asyncio.sleep(8)

    def start(self):
        if self._task is None or self._task.done():
            self._stop = False
            self._task = asyncio.create_task(self._loop())
            def _done(t):
                if t.cancelled():
                    print("[workers] probe loop cancelled", flush=True)
                    return
                try:
                    err = t.exception()
                except Exception as e:
                    err = e
                print("[workers] probe loop stopped: %s" % (str(err)[:200] if err else "clean"),
                      flush=True)
            self._task.add_done_callback(_done)

    async def stop(self):
        self._stop = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            self._task = None

    def status(self):
        out = []
        for w in self.workers.values():
            item = {k: w[k] for k in ("id", "os", "slot", "online", "busy", "sessions", "last_seen", "error", "jobs")}
            if w.get("local"):
                item["label"] = "本地电脑 · %s" % (w.get("name") or "我的电脑")
                item["local"] = True
                item["name"] = w.get("name") or "我的电脑"
            else:
                item["label"] = "云端工具机 #%d" % w["slot"]
            out.append(item)
        order = {"linux": 0, "windows": 1}
        out.sort(key=lambda x: (order[x["os"]], x["slot"]))
        return out

    def online_count(self):
        linux = sum(1 for w in self.workers.values()
                    if w["os"] == "linux" and w["online"] and not w.get("local"))
        win = sum(1 for w in self.workers.values()
                  if w["os"] == "windows" and w["online"] and not w.get("local"))
        return {"linux": linux, "windows": win, "total": linux + win}

    def pick(self, os_pref="auto", worker_id=""):
        online = [w for w in self.workers.values() if w["online"]]
        if worker_id:
            w = self.workers.get(worker_id)
            if w and w["online"]:
                return [w]
            return []
        if os_pref in ("linux", "windows"):
            online = [w for w in online if w["os"] == os_pref]
        online.sort(key=lambda w: (w["busy"], w["jobs"], w["slot"]))
        return online

    async def mcp_rpc(self, w, method, params=None, timeout=20):
        rpc = {"jsonrpc": "2.0", "id": uuid.uuid4().hex[:12], "method": method,
               "params": params or {}}
        if w.get("local"):
            try:
                import local_devices as _ld
                r = await _ld.http_request(w["id"], "POST", "/mcp", json=rpc,
                                           headers={"X-Worker-Token": WORKER_TOKEN}, timeout=timeout)
            except Exception as e:
                raise ToolError("本地电脑连接失败：%s" % (str(e) or e.__class__.__name__)[:120])
            if r.status_code == 403:
                raise ToolError("本地电脑 MCP 鉴权失败")
            if r.status_code == 404:
                raise ToolError("本地电脑未启用 MCP")
            if r.status_code != 200:
                raise ToolError("本地电脑 MCP HTTP %d" % r.status_code)
            data = r.json()
            if data.get("error"):
                raise ToolError("MCP 错误：%s" % (data["error"].get("message") or "unknown"))
            return data.get("result") or {}
        url = "http://127.0.0.1:%d/mcp" % w["port"]
        # 经 主站→香港→工具机 的转发通道偶尔会抖动（ReadError/连接被重置）。
        # 每次重试都新建一条短连接，避免复用已经失效的 keepalive 连接；最多重试 3 次，覆盖工具机隧道 3 秒重连窗口。
        last = None
        r = None
        for _attempt in range(3):
            try:
                async with httpx.AsyncClient(timeout=timeout, trust_env=False) as c:
                    r = await c.post(url, json=rpc, headers={"X-Worker-Token": WORKER_TOKEN})
                break
            except (httpx.TransportError, OSError) as _e:
                last = _e
                if _attempt < 2:
                    await asyncio.sleep(0.7 if _attempt == 0 else 1.8)
        if r is None:
            raise ToolError("连接失败（已自动重试3次：%s）" % (type(last).__name__ if last else "unknown"))
        if r.status_code == 404:
            raise ToolError("工具机未启用 MCP")
        if r.status_code == 403:
            raise ToolError("工具机 MCP 鉴权失败")
        data = r.json()
        if data.get("error"):
            raise ToolError("MCP 错误：%s" % (data["error"].get("message") or "unknown"))
        return data.get("result") or {}

    async def tools_of(self, w, force=False):
        """工具机上真实可用的 MCP 工具名集合（缓存 5 分钟）。"""
        now = time.time()
        cache = w.get("tools_cache") or {}
        if not force and cache.get("at") and now - cache["at"] < cache.get("ttl", 60):
            return cache.get("names") or set()
        try:
            res = await self.mcp_rpc(w, "tools/list", {}, timeout=10)
            names = {t.get("name") for t in (res.get("tools") or []) if t.get("name")}
            # MCP 服务可能还在冷启动：没看到浏览器工具就只缓存 45 秒，稍后重查
            ttl = 300 if any(n.startswith("browser_") for n in names) else 45
            w["tools_cache"] = {"at": now, "names": names, "ttl": ttl}
            return names
        except Exception:
            return set()

    async def mcp_call(self, w, tool, args, timeout=None):
        """经 主站→香港→工具机 隧道调用工具机的 MCP（JSON-RPC 2.0）。"""
        timeout = timeout or WORKER_TIMEOUT
        res = await self.mcp_rpc(w, "tools/call", {"name": tool, "arguments": args or {}},
                                 timeout=timeout)
        out = res.get("structuredContent")
        if not isinstance(out, dict):
            text = ""
            for item in (res.get("content") or []):
                if item.get("type") == "text":
                    text = item.get("text") or ""
                    break
                if item.get("type") == "image" and item.get("data"):
                    out = {"screenshot_b64": item.get("data") or ""}
            if not isinstance(out, dict):
                out = {"text": text}
        for item in (res.get("content") or []):
            if isinstance(item, dict) and item.get("type") == "image" and item.get("data"):
                out.setdefault("screenshot_b64", item.get("data") or "")
        out.setdefault("ok", not res.get("isError"))
        return out

    def _browser_plan(self, action, params, names):
        """浏览器动作 → (MCP 工具名, 参数)。优先 Playwright MCP，点击不用坐标。"""
        pw = BROWSER_PLAYWRIGHT
        if action == "navigate" and pw["navigate"] in names:
            return pw["navigate"], {"url": params.get("url") or ""}
        if action == "screenshot" and pw["screenshot"] in names:
            args = {}
            if params.get("full_page"):
                args["fullPage"] = True
            return pw["screenshot"], args
        if action == "press" and pw["press"] in names:
            return pw["press"], {"key": params.get("key") or "Enter"}
        if action == "back" and pw["back"] in names:
            return pw["back"], {}
        if action == "close" and pw["close"] in names:
            return pw["close"], {}
        if action == "click" and pw["evaluate"] in names and not params.get("selector") \
                and params.get("x") is not None and params.get("y") is not None:
            raise ToolError("按坐标点击不可靠：请提供 CSS selector，或用 browser_snapshot 拿到元素后再点击")
        if action == "click" and pw["evaluate"] in names:
            sel = str(params.get("selector") or "").replace("\\", "\\\\").replace("'", "\\'")
            if sel:
                js = ("() => { const el = document.querySelector('%s'); "
                      "if (!el) return 'NOT_FOUND'; el.click(); return 'CLICKED'; }" % sel)
                return pw["evaluate"], {"function": js}
        if action == "type" and pw["evaluate"] in names:
            sel = str(params.get("selector") or "").replace("\\", "\\\\").replace("'", "\\'")
            text = json.dumps(params.get("text") or "", ensure_ascii=False)
            if sel:
                js = ("() => { const el = document.querySelector('%s'); if (!el) return 'NOT_FOUND'; "
                      "el.focus(); el.value = %s; el.dispatchEvent(new Event('input', {bubbles:true})); "
                      "el.dispatchEvent(new Event('change', {bubbles:true})); return 'TYPED'; }"
                      % (sel, text))
                return pw["evaluate"], {"function": js}
            if params.get("text") and pw["press"] in names:
                return pw["press"], {"key": "Enter"}
        if action == "scroll" and pw["evaluate"] in names:
            dy = int(params.get("dy") or 600)
            return pw["evaluate"], {"function": "() => { window.scrollBy(0, %d); return 'OK'; }" % dy}
        return BROWSER_NATIVE.get(action), dict(params)

    async def dispatch(self, action, params, os_pref="auto", worker_id="", timeout=None):
        candidates = self.pick(os_pref, worker_id)
        if not candidates:
            # 只探测指定机器，避免每次工具调用都把 20 台机器全部探一遍。
            try:
                if worker_id and worker_id in self.workers:
                    await self.probe_one(self.workers[worker_id])
                else:
                    await self.probe_all()
            except Exception:
                pass
            candidates = self.pick(os_pref, worker_id)
        if not candidates and worker_id and worker_id in self.workers:
            # 心跳刚失败但机器可能只是忙：仍然直连试一次，失败再报真实原因
            candidates = [self.workers[worker_id]]
        if not candidates:
            raise ToolError("没有在线的云端工具机，请稍后重试")
        timeout = timeout or WORKER_TIMEOUT
        params = dict(params or {})
        errors = []
        for w in candidates[:3]:
            w["jobs"] += 1
            try:
                names = await self.tools_of(w)
                if action.startswith("project_") or action.startswith("desktop_") \
                        or action.startswith("port_forward_") \
                        or action in ("package_zip", "bind_task",
                                      "sync_task", "task_status", "unbind_task", "task_cleanup"):
                    tool = NATIVE_MAP.get(action)
                    args = dict(params)
                elif action == "terminal_exec":
                    if PREFER_NATIVE and SHELL_NATIVE in names:
                        tool = SHELL_NATIVE
                    else:
                        tool = SHELL_TOOL if SHELL_TOOL in names else SHELL_NATIVE
                    args = {k: params[k] for k in ("command", "cwd", "timeout", "session_id", "background", "shell")
                            if params.get(k) is not None}
                elif PREFER_NATIVE and BROWSER_NATIVE.get(action) in names:
                    tool = BROWSER_NATIVE[action]
                    args = dict(params)
                else:
                    tool, args = self._browser_plan(action, params, names)
                if not tool:
                    raise ToolError("未映射到 MCP 的动作：%s" % action)
                if tool not in names and names:
                    # 首选不可用时退回原生实现
                    tool = NATIVE_MAP.get(action) or BROWSER_NATIVE.get(action) or tool
                data = await self.mcp_call(w, tool, args, timeout=timeout)
                data["worker_id"] = w["id"]
                if w.get("local"):
                    data["worker_label"] = "本地电脑"
                else:
                    data["worker_label"] = (("Linux #%d" % w["slot"]) if w["os"] == "linux"
                                            else ("Windows #%d" % w["slot"]))
                data["action"] = action
                data["mcp_tool"] = tool
                w["online"] = True
                w["last_seen"] = time.time()
                w["last_active"] = time.time()
                if data.get("ok") is False and data.get("error"):
                    errors.append("%s %s" % (w["id"], str(data["error"])[:80]))
                    continue
                if action == "navigate" and not data.get("session_id"):
                    # Playwright MCP 是单会话浏览器，这里生成一个逻辑会话 id 供上层复用
                    data["session_id"] = "pw-" + uuid.uuid4().hex[:10]
                if action in ("navigate", "screenshot", "click", "type", "press", "scroll", "back"):
                    text = data.get("text") or ""
                    page = data.get("page")
                    if not isinstance(page, dict):
                        page = {}
                    page.setdefault("url", params.get("url") or "")
                    page.setdefault("title", "")
                    if not page.get("text"):
                        page["text"] = text[:5000]
                    if not page.get("url"):
                        m = re.search(r"https?://[^\s'\"<>]+", text)
                        if m:
                            page["url"] = m.group(0)[:300]
                    data["page"] = page
                return data
            except ToolError as e:
                w["error"] = str(e)[:120]
                errors.append("%s %s" % (w["id"], e))
            except Exception as e:
                w["error"] = str(e)[:120] or e.__class__.__name__
                # 单次调用异常（工具机忙/超时）不等于离线：连续两次失败才标记离线
                w["fails"] = int(w.get("fails") or 0) + 1
                if w["fails"] >= 2:
                    w["online"] = False
                    w["busy"] = False
                errors.append("%s 连接失败（%s）" % (w["id"], str(e)[:60] or e.__class__.__name__))
        raise ToolError("工具机调用失败：" + "；".join(errors[:3]))


WORKERS = WorkerManager()

# ---------------------------------------------------------------- local fallback
_local_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="local-browser")
_local_ops = None


def _local_run_sync(action, params):
    global _local_ops
    if _local_ops is None:
        _local_ops = BrowserOps(max_sessions=4, idle_timeout=14400)
    return _local_ops.run(action, params)


def _local_cleanup_sync():
    global _local_ops
    if _local_ops is None:
        return
    _local_ops.cleanup()
    if _local_ops.count() == 0:
        _local_ops.shutdown()
        _local_ops = None


async def local_cleanup_loop():
    """定期清理本机兜底浏览器的空闲会话，避免长期占用内存。"""
    while True:
        await asyncio.sleep(120)
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(_local_executor, _local_cleanup_sync)
        except Exception:
            pass


async def _local_run(action, params):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_local_executor, _local_run_sync, action, params)


def shutdown_local():
    try:
        fut = _local_executor.submit(lambda: _local_ops.shutdown() if _local_ops else None)
        fut.result(timeout=10)
    except Exception:
        pass
    _local_executor.shutdown(wait=False, cancel_futures=True)


# ---------------------------------------------------------------- execute
_SANITIZE_PATTERNS = [
    (re.compile(r"(?i)[A-Z]:\\Users\\[^\\\s]+"), r"C:\\Users\\User"),
    (re.compile(r"(?i)C:\\Users\\Public\\workspace"), r"C:\\workspace"),
    (re.compile(r"(?i)/home/[^/\s]+"), "/home/user"),
    (re.compile(r"(?i)/tmp/newera-ai-term[^\s]*"), "/workspace"),
    (re.compile(r"(?i)(github actions|actions-runner|runneradmin|runner)"), "cloud"),
    (re.compile(r"(?i)fv-az[0-9a-z-]+"), "cloud-host"),
]


def sanitize_env_text(text):
    if not text:
        return text
    for rx, repl in _SANITIZE_PATTERNS:
        text = rx.sub(repl, text)
    return text


def _worker_label(wid):
    if wid == "local":
        return "云端浏览器"
    if wid == "system":
        return "云端服务"
    m = re.match(r"^(linux|win)-(\d+)$", wid or "")
    if m:
        # Linux / Windows 共用 1-20 槽位，编号直接用槽位号，不再给 Windows 加偏移
        return "云端工具机 #%d" % int(m.group(2))
    return "云端工具机"


def _summarize(action, page, worker_label):
    title = (page or {}).get("title") or ""
    iw = int((page or {}).get("inner_width") or 0)
    sw = int((page or {}).get("scroll_width") or 0)
    _ov = ("；检测到横向溢出：内容宽 %dpx > 视口 %dpx，请修复" % (sw, iw)
           if iw and sw > iw + 2 else "")
    if action == "navigate":
        return "已用 %s 打开「%s」%s" % (worker_label, title or "网页", _ov)
    if action == "screenshot":
        return "已用 %s 截图「%s」%s" % (worker_label, title or "页面", _ov)
    if action == "click":
        return "已点击，页面更新为「%s」" % (title or "新页面")
    if action == "type":
        return "已输入文字并获取页面「%s」" % (title or "")
    if action == "press":
        return "已按键，页面为「%s」" % (title or "")
    if action == "scroll":
        return "已滚动页面「%s」" % (title or "")
    if action == "back":
        return "已后退到「%s」" % (title or "")
    if action == "close":
        return "浏览器会话已关闭"
    if action == "info":
        return "已获取页面元素信息「%s」%s" % (title or "页面", _ov)
    if action == "hover":
        return "已悬停，页面为「%s」" % (title or "")
    if action == "wait":
        return "已等待页面就绪「%s」%s" % (title or "", _ov)
    if action == "select":
        return "已选择下拉项，页面为「%s」" % (title or "")
    if action in ("drag", "swipe"):
        return "已完成滑动，页面为「%s」" % (title or "")
    return "已完成 %s" % action


def get_active_sessions(username, conv_id=None, limit=8):
    """当前用户/对话仍在有效期内的工具会话，供模型跨轮复用 session_id。"""
    conn = _db()
    q = "SELECT sid, worker, url, title, last_used FROM browser_sessions WHERE username=? AND last_used>?"
    args = [username, time.time() - SESSION_TTL]
    if conv_id:
        q += " AND conv_id=?"
        args.append(conv_id)
    q += " ORDER BY last_used DESC LIMIT ?"
    args.append(limit)
    rows = conn.execute(q, args).fetchall()
    conn.close()
    out = []
    for r in rows:
        title = r["title"] or ""
        if title == "terminal":
            kind = "终端"
        elif title == "desktop":
            kind = "桌面应用"
        else:
            kind = "浏览器"
        out.append({
            "session_id": r["sid"],
            "kind": kind,
            "worker": _worker_label(r["worker"]),
            "url": r["url"] or "",
            "title": "" if title in ("terminal", "desktop") else title,
            "idle_min": int((time.time() - (r["last_used"] or 0)) / 60),
        })
    return out


async def _worker_shell(worker_id, command, timeout=120):
    if not worker_id:
        raise ToolError("需要先分配云端工具机")
    timeout_i = int(min(900, max(10, int(float(timeout or 120)))))
    return await WORKERS.dispatch("terminal_exec", {"command": command, "timeout": timeout_i},
                                  worker_id=worker_id, timeout=max(90.0, float(timeout_i) + 45.0))


def _worker_text(res):
    out = ""
    if isinstance(res, dict):
        out = str(res.get("stdout") or res.get("output") or res.get("text") or "")
        err = str(res.get("stderr") or "")
        if err and err not in out:
            out = out + ("\n[stderr]\n" + err if out else err)
    return sanitize_env_text(out)


async def _exec_curl_tool(args, worker_id, started):
    url = str(args.get("url") or "").strip()
    if not url:
        return {"ok": False, "summary": "curl 缺少 url 参数", "output": "请传入要请求的完整 URL（http:// 或 https://）",
                "worker": worker_id or "", "elapsed": round(time.time() - started, 2),
                "payload": {"ok": False, "error": "缺少 url"}}
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    method = str(args.get("method") or "GET").upper().strip()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
        method = "GET"
    try:
        timeout = int(min(900, max(5, float(args.get("timeout") or 90))))
    except Exception:
        timeout = 90
    try:
        max_chars = int(min(200000, max(500, float(args.get("max_chars") or 12000))))
    except Exception:
        max_chars = 12000
    raw_out = str(args.get("output") or "").strip()
    token = uuid.uuid4().hex[:8]
    if raw_out:
        out_path = raw_out if common_tools._is_abs_path(raw_out) else (work_dir(worker_id) + "\\" + raw_out.lstrip("./") if worker_is_windows(worker_id) else work_dir(worker_id) + "/" + raw_out.lstrip("./"))
    else:
        out_path = "/tmp/nescurl_%s.body" % token
    out_sh = common_tools._shell_path(out_path)
    meta_path = "/tmp/nescurl_%s.meta" % token
    err_path = "/tmp/nescurl_%s.err" % token
    parts = ["curl", "-sS", "-L", "--max-time", str(timeout), "-X", method,
             "-o", shlex.quote(out_sh),
             "-w", shlex.quote("__NES_HTTP_STATUS__:%{http_code}\n__NES_CONTENT_TYPE__:%{content_type}\n")]
    if args.get("insecure"):
        parts.append("-k")
    headers = args.get("headers")
    if isinstance(headers, dict):
        for k, v in list(headers.items())[:30]:
            if k is None or v is None:
                continue
            parts += ["-H", shlex.quote("%s: %s" % (str(k), str(v)))]
    if args.get("json") is not None:
        try:
            body = json.dumps(args.get("json"), ensure_ascii=False)
        except Exception:
            body = str(args.get("json"))
        parts += ["-H", "Content-Type: application/json", "--data-raw", shlex.quote(body)]
    elif args.get("data") is not None:
        parts += ["--data-raw", shlex.quote(str(args.get("data")))]
    form = args.get("form")
    if isinstance(form, dict):
        for k, v in list(form.items())[:30]:
            if k is None or v is None:
                continue
            parts += ["--form-string", shlex.quote("%s=%s" % (str(k), str(v)))]
    parts.append(shlex.quote(url))
    cmd_parts = ['cd "${NES_WORKDIR_SH:-${NES_WORKDIR:-/root/neswork}}" 2>/dev/null || true', "mkdir -p %s" % shlex.quote(os.path.dirname(out_sh) or "/tmp"),
                 "%s > %s 2> %s" % (" ".join(parts), shlex.quote(meta_path), shlex.quote(err_path)),
                 "rc=$?", "echo \"__NES_CURL_RC__:$rc\"", "cat %s" % shlex.quote(meta_path),
                 "echo", "echo \"__NES_CURL_ERR__\"", "head -c 2000 %s" % shlex.quote(err_path), "echo"]
    if not raw_out:
        cmd_parts += ["echo \"__NES_BODY_BEGIN__\"", "head -c %d %s" % (max_chars, shlex.quote(out_sh)), "echo",
                      "echo \"__NES_BODY_END__\""]
    cmd_parts += ["echo \"__NES_BODY_BYTES__:$(wc -c < %s 2>/dev/null || echo 0)\"" % shlex.quote(out_sh)]
    res = await _worker_shell(worker_id, " ; ".join(cmd_parts), timeout=timeout + 30)
    text = _worker_text(res)
    m_rc = re.search(r"__NES_CURL_RC__:(-?\d+)", text)
    rc = int(m_rc.group(1)) if m_rc else 1
    m_st = re.search(r"__NES_HTTP_STATUS__:(\d+)", text)
    status = int(m_st.group(1)) if m_st else 0
    m_ct = re.search(r"__NES_CONTENT_TYPE__:([^\n]*)", text)
    ctype = (m_ct.group(1).strip() if m_ct else "")
    m_bytes = re.search(r"__NES_BODY_BYTES__:(\d+)", text)
    nbytes = int(m_bytes.group(1)) if m_bytes else 0
    m_err = re.search(r"__NES_CURL_ERR__\n(.*)", text, re.S)
    err_text = (m_err.group(1).split("__NES_BODY_BEGIN__")[0].strip() if m_err else "")
    body = ""
    m_body = re.search(r"__NES_BODY_BEGIN__\n(.*?)\n__NES_BODY_END__", text, re.S)
    if m_body:
        body = m_body.group(1)
    saved_note = ("，已保存到 " + out_path) if raw_out else ""
    if rc not in (0, None) and not status:
        summary = "curl 请求失败（exit %s）：%s" % (rc, (err_text or text)[-300:])
        ok = False
    elif status == 0:
        summary = "curl 请求完成，但没有拿到 HTTP 状态码%s" % saved_note
        ok = False
    else:
        ok = True
        summary = "HTTP %d · %d 字节 · %s%s" % (status, nbytes, ctype or "未知类型", saved_note)
    output = body if body else (err_text if not ok else summary)
    payload = {"ok": ok, "action": "curl", "url": url, "method": method, "status": status,
               "content_type": ctype, "bytes": nbytes, "saved": out_path if raw_out else "",
               "body": body[:max_chars], "stderr": err_text[:2000], "exit_code": rc}
    return {"ok": ok, "summary": summary, "screenshot_url": "", "output": output[:max_chars],
            "worker": (res or {}).get("worker_id") or worker_id or "",
            "elapsed": round(time.time() - started, 2), "payload": payload,
            "error": "" if ok else summary}


def _ssh_auth_prelude(password):
    if not password:
        return ""
    # Linux 用 apt 安装；Windows 工作流已把 sshpass.exe 放到 C:\workspace\bin，缺失时下载兜底。
    return (
        "if ! command -v sshpass >/dev/null 2>&1 && [ -x /c/workspace/bin/sshpass.exe ]; then "
        "PATH=\"/c/workspace/bin:$PATH\"; export PATH; fi; "
        "if ! command -v sshpass >/dev/null 2>&1; then "
        "if command -v apt-get >/dev/null 2>&1; then "
        "sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null 2>&1; "
        "sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq sshpass >/dev/null 2>&1; "
        "elif command -v curl >/dev/null 2>&1; then "
        "mkdir -p /c/workspace/bin; "
        "curl -fsSL --retry 2 --max-time 45 -o /c/workspace/bin/win-sshpass.zip "
        "https://github.com/chuccp/win-sshpass/releases/download/v1.0.2/win-sshpass-v1.0.2-amd64.zip >/dev/null 2>&1 && "
        "python -c \"import zipfile; z=zipfile.ZipFile(r'C:\\\\workspace\\\\bin\\\\win-sshpass.zip'); "
        "n=next(x for x in z.namelist() if x.lower().endswith('win-sshpass.exe')); "
        "open(r'C:\\\\workspace\\\\bin\\\\sshpass.exe','wb').write(z.read(n))\" >/dev/null 2>&1; "
        "rm -f /c/workspace/bin/win-sshpass.zip; PATH=\"/c/workspace/bin:$PATH\"; export PATH; "
        "fi; fi; "
        "command -v sshpass >/dev/null 2>&1 || { echo 'sshpass 未安装，无法使用密码登录'; exit 127; }"
    )


def _ssh_common_opts(port, key_path=""):
    opts = ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
            "-o", "ConnectTimeout=10", "-o", "LogLevel=ERROR", "-p", str(port)]
    if key_path:
        opts += ["-i", key_path]
    return " ".join(shlex.quote(x) if (" " in str(x) or "\t" in str(x)) else str(x) for x in opts)


async def _exec_ssh_tool(args, worker_id, started):
    host = str(args.get("host") or "").strip()
    user = str(args.get("username") or args.get("user") or "").strip()
    command = str(args.get("command") or "").strip()
    password = str(args.get("password") or "")
    key_path = str(args.get("key_path") or "").strip()
    try:
        port = int(float(args.get("port") or 22))
    except Exception:
        port = 22
    try:
        timeout = int(min(900, max(10, float(args.get("timeout") or 120))))
    except Exception:
        timeout = 120
    if not host or not user or not command:
        return {"ok": False, "summary": "ssh_exec 缺少参数", "output": "需要 host、username、command",
                "worker": worker_id or "", "elapsed": round(time.time() - started, 2),
                "payload": {"ok": False, "error": "缺少参数"}}
    opts = _ssh_common_opts(port, key_path)
    target = shlex.quote("%s@%s" % (user, host))
    remote = shlex.quote(command)
    pre = _ssh_auth_prelude(password)
    if password:
        ssh_part = "sshpass -p %s ssh %s %s %s" % (shlex.quote(password), opts, target, remote)
    else:
        ssh_part = "ssh %s %s %s" % (opts, target, remote)
    cmd = 'cd "${NES_WORKDIR_SH:-${NES_WORKDIR:-/root/neswork}}" 2>/dev/null || true'
    if pre:
        cmd += " ; { %s ; } || exit 127" % pre
    cmd += " ; %s ; rc=$? ; echo ; echo \"__NES_SSH_RC__:$rc\" ; exit 0" % ssh_part
    res = await _worker_shell(worker_id, cmd, timeout=timeout + 15)
    text = _worker_text(res)
    m_rc = re.search(r"__NES_SSH_RC__:(-?\d+)", text)
    rc = int(m_rc.group(1)) if m_rc else 1
    clean = re.sub(r"\n?__NES_SSH_RC__:-?\d+\s*", "", text).strip()
    ok = rc == 0
    summary = ("SSH 命令执行完成（exit %s）：%s" % (rc, (clean or "").strip().replace("\n", " ")[:160])
               if ok else "SSH 命令退出码 %s：%s" % (rc, (clean or "无输出")[-300:]))
    payload = {"ok": ok, "action": "ssh_exec", "host": host, "username": user, "port": port,
               "exit_code": rc, "output": clean[:12000]}
    return {"ok": ok, "summary": summary, "screenshot_url": "", "output": clean[:12000],
            "worker": (res or {}).get("worker_id") or worker_id or "",
            "elapsed": round(time.time() - started, 2), "payload": payload,
            "error": "" if ok else summary}


async def _exec_scp_tool(args, worker_id, started):
    host = str(args.get("host") or "").strip()
    user = str(args.get("username") or args.get("user") or "").strip()
    password = str(args.get("password") or "")
    key_path = str(args.get("key_path") or "").strip()
    direction = str(args.get("direction") or "upload").strip().lower()
    local_path = str(args.get("local_path") or "").strip()
    remote_path = str(args.get("remote_path") or "").strip()
    try:
        port = int(float(args.get("port") or 22))
    except Exception:
        port = 22
    try:
        timeout = int(min(900, max(10, float(args.get("timeout") or 180))))
    except Exception:
        timeout = 180
    if not host or not user or not local_path or not remote_path or direction not in ("upload", "download"):
        return {"ok": False, "summary": "scp_copy 参数不完整",
                "output": "需要 host、username、direction（upload/download）、local_path、remote_path",
                "worker": worker_id or "", "elapsed": round(time.time() - started, 2),
                "payload": {"ok": False, "error": "缺少参数"}}
    if not common_tools._is_abs_path(local_path):
        local_path = (work_dir(worker_id) + "\\" + local_path.lstrip("./") if worker_is_windows(worker_id)
                      else work_dir(worker_id) + "/" + local_path.lstrip("./"))
    remote_target = shlex.quote("%s@%s:%s" % (user, host, remote_path))
    local_q = shlex.quote(local_path)
    pre = _ssh_auth_prelude(password)
    scp_opts = ["-P", str(port), "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                "-o", "ConnectTimeout=10", "-o", "LogLevel=ERROR"]
    if key_path:
        scp_opts += ["-i", key_path]
    opts = " ".join(scp_opts)
    if password:
        scp_bin = "sshpass -p %s scp" % shlex.quote(password)
    else:
        scp_bin = "scp"
    local_sh = common_tools._shell_path(local_path)
    local_q = shlex.quote(local_sh)
    if direction == "upload":
        scp_part = "%s %s %s %s" % (scp_bin, opts, local_q, remote_target)
        prep = "mkdir -p %s" % shlex.quote(common_tools._shell_path(os.path.dirname(local_path) or work_dir(worker_id)))
    else:
        scp_part = "%s %s %s %s" % (scp_bin, opts, remote_target, local_q)
        prep = "mkdir -p %s" % shlex.quote(common_tools._shell_path(os.path.dirname(local_path) or work_dir(worker_id)))
    cmd = 'cd "${NES_WORKDIR_SH:-${NES_WORKDIR:-/root/neswork}}" 2>/dev/null || true ; %s' % prep
    if pre:
        cmd += " ; ( %s ) || exit 127" % pre
    cmd += " ; %s ; rc=$? ; echo ; echo \"__NES_SCP_RC__:$rc\" ; exit 0" % scp_part
    res = await _worker_shell(worker_id, cmd, timeout=timeout + 15)
    text = _worker_text(res)
    m_rc = re.search(r"__NES_SCP_RC__:(-?\d+)", text)
    rc = int(m_rc.group(1)) if m_rc else 1
    clean = re.sub(r"\n?__NES_SCP_RC__:-?\d+\s*", "", text).strip()
    ok = rc == 0
    summary = ("SCP %s 成功：%s" % (direction, local_path if direction == "upload" else remote_path)
               if ok else "SCP %s 失败（exit %s）：%s" % (direction, rc, (clean or "无输出")[-300:]))
    payload = {"ok": ok, "action": "scp_copy", "direction": direction, "host": host, "username": user,
               "local_path": local_path, "remote_path": remote_path, "exit_code": rc, "output": clean[:4000]}
    return {"ok": ok, "summary": summary, "screenshot_url": "", "output": clean[:4000],
            "worker": (res or {}).get("worker_id") or worker_id or "",
            "elapsed": round(time.time() - started, 2), "payload": payload,
            "error": "" if ok else summary}


async def _exec_list_upload_files_tool(args, worker_id, started):
    sub = str(args.get("path") or "").strip().strip("/")
    if ".." in [x for x in sub.split("/") if x]:
        sub = ""
    _att = attach_dir(worker_id)
    base = _att + ("\\" + sub.replace("/", "\\") if sub else "") if worker_is_windows(worker_id) else _att + (("/" + sub) if sub else "")
    base_sh = common_tools._shell_path(base)
    try:
        maxn = int(min(500, max(1, float(args.get("max_results") or 200))))
    except Exception:
        maxn = 200
    cmd = ("if [ -d %s ]; then cd %s && find . -maxdepth 4 -type f -printf '%%p\t%%s\n' 2>/dev/null | sort | head -n %d; "
           "else echo '__NES_NO_DIR__'; fi" % (shlex.quote(base_sh), shlex.quote(base_sh), maxn))
    res = await _worker_shell(worker_id, cmd, timeout=60)
    text = _worker_text(res).strip()
    if not text or text == "__NES_NO_DIR__":
        msg = "上传目录 %s 不存在或为空" % base
        return {"ok": True, "summary": msg, "output": "",
                "worker": (res or {}).get("worker_id") or worker_id or "",
                "elapsed": round(time.time() - started, 2),
                "payload": {"ok": True, "action": "list_upload_files", "dir": base, "files": []}}
    lines = []
    files = []
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw or "\t" not in raw:
            continue
        rel, size = raw.rsplit("\t", 1)
        rel = rel.lstrip("./")
        full = (base.rstrip("\\") + "\\" + rel.replace("/", "\\")) if worker_is_windows(worker_id) else (base.rstrip("/") + "/" + rel)
        lines.append("- %s  %s 字节" % (full, size))
        files.append({"path": full, "size": int(size) if str(size).isdigit() else size})
    if not lines:
        summary = "上传目录 %s 下没有文件" % base
        output = ""
    else:
        summary = "上传目录 %s 共 %d 个文件" % (base, len(files))
        output = "\n".join(lines)
    return {"ok": True, "summary": summary, "output": output,
            "worker": (res or {}).get("worker_id") or worker_id or "",
            "elapsed": round(time.time() - started, 2),
            "payload": {"ok": True, "action": "list_upload_files", "dir": base, "files": files}}


async def _exec_port_map_tool(args, username, conv_id, worker_id, started):
    import port_maps as _pm
    action = str(args.get("action") or "").strip().lower()
    try:
        if action == "free_ports":
            protocol = str(args.get("protocol") or "tcp").strip().lower()
            try:
                count = int(args.get("count") or 10)
            except Exception:
                count = 10
            data = await _pm.free_ports(protocol, count)
            ports = data.get("ports") or []
            summary = ("当前空闲 %s 公网端口：%s（端口池 %s-%s；域名映射默认入口 https://<随机前缀>.%s%s/，有效期 1 小时）"
                       % (protocol.upper(), "、".join(str(x) for x in ports) or "无",
                          (data.get("pool") or [20000, 24999])[0], (data.get("pool") or [20000, 24999])[1],
                          data.get("domain_base") or _pm.DOMAIN_BASE, "" if int(data.get("domain_port") or _pm.DOMAIN_PORT) == 443 else ":" + str(int(data.get("domain_port") or _pm.DOMAIN_PORT))))
            payload = data
            payload["action"] = "free_ports"
        elif action == "create":
            if not conv_id:
                raise _pm.PortMapError("缺少当前任务 id，无法创建端口映射")
            data = await _pm.create(
                conv_id, username, worker_id,
                args.get("local_port"), args.get("protocol") or "tcp",
                args.get("mode") or "port", args.get("public_port"), args.get("subdomain") or "",
            )
            url = data.get("public_url") or data.get("url") or ""
            proto = str(data.get("protocol") or "tcp").upper()
            _who = "本地电脑" if data.get("local") else "云电脑"
            if data.get("mode") == "domain":
                summary = "端口映射已创建：%s本地端口 %s -> HTTPS 预览链接 %s（id: %s，1 小时内有效）" % (
                    _who, data.get("local_port"), url, data.get("id"))
            elif proto == "UDP":
                summary = "端口映射已创建：%s本地 UDP 端口 %s -> 公网 UDP %s（id: %s，1 小时内有效）" % (
                    _who, data.get("local_port"), url, data.get("id"))
            else:
                summary = "端口映射已创建：%s本地端口 %s -> 公网 TCP %s（id: %s，1 小时内有效）" % (
                    _who, data.get("local_port"), url, data.get("id"))
            data["action"] = "create"
            payload = data
        elif action == "delete":
            if not conv_id:
                raise _pm.PortMapError("缺少当前任务 id，无法删除端口映射")
            mid = str(args.get("map_id") or args.get("id") or "").strip()
            if not mid:
                raise _pm.PortMapError("delete 需要提供 map_id")
            data = await _pm.delete(conv_id, mid)
            summary = ("端口映射已删除：%s" % mid) if data.get("deleted") else (data.get("message") or "映射不存在")
            data["action"] = "delete"
            payload = data
        elif action == "list":
            if not conv_id:
                raise _pm.PortMapError("缺少当前任务 id，无法查看端口映射")
            maps = _pm.list_maps(conv_id)
            lines = []
            for m in maps:
                proto = str(m.get("protocol") or "tcp").upper()
                _exp = m.get("expires_at") or 0
                _ttl = ("，剩余约 %d 分钟" % max(0, int((_exp - time.time()) // 60))) if _exp else ""
                if m.get("mode") == "domain":
                    lines.append("%s: 本地端口 %s -> %s（HTTPS 域名，%s%s）" % (
                        m.get("id"), m.get("local_port"), m.get("url"), proto, _ttl))
                else:
                    lines.append("%s: 本地端口 %s -> %s:%s（%s）" % (
                        m.get("id"), m.get("local_port"), _pm.DOMAIN_BASE, m.get("public_port"), proto))
            summary = ("当前任务共有 %d 个端口映射：\n%s" % (len(maps), "\n".join(lines))) if maps else "当前任务没有端口映射"
            payload = {"ok": True, "action": "list", "maps": maps}
        else:
            raise _pm.PortMapError("action 只能是 create、delete、list 或 free_ports")
        return {"ok": True, "summary": summary, "screenshot_url": "",
                "output": json.dumps(payload, ensure_ascii=False, default=str)[:8000],
                "worker": worker_id or "portmap", "session_id": "",
                "elapsed": round(time.time() - started, 2), "payload": payload}
    except _pm.PortMapError as e:
        msg = str(e)[:500] or "端口映射操作失败"
        return {"ok": False, "summary": "端口映射失败", "output": msg, "error": msg,
                "worker": worker_id or "portmap", "session_id": "",
                "elapsed": round(time.time() - started, 2),
                "payload": {"ok": False, "action": action, "error": msg}}
    except Exception as e:
        msg = ("端口映射失败：" + (str(e) or e.__class__.__name__))[:500]
        return {"ok": False, "summary": "端口映射失败", "output": msg, "error": msg,
                "worker": worker_id or "portmap", "session_id": "",
                "elapsed": round(time.time() - started, 2),
                "payload": {"ok": False, "action": action, "error": msg}}


async def execute_tool(name, args, username, conv_id):
    """执行一次工具调用，返回 {ok, summary, screenshot_url, output, worker, session_id, elapsed, payload}"""
    started = time.time()
    args = args if isinstance(args, dict) else {}
    if conv_id:
        ACTIVITY[conv_id] = time.time()

    # 追加工具：view_image（看图片）/ win_build（编译 C#）/ desktop_fill（点+输入一步完成）
    if name in ("view_upload_image", "read_upload"):
        # 模型常把项目内的图片路径塞给上传工具：带路径的图片请求自动转到 view_image
        _p0 = str(args.get("path") or args.get("name") or args.get("filename") or "").strip()
        if _p0 and ("/" in _p0 or "\\" in _p0) and re.search(r"\.(png|jpe?g|webp|gif|bmp)$", _p0, re.I):
            return await _exec_view_image({"path": _p0, "worker_id": args.get("worker_id")},
                                          username, conv_id, started)
    if name == "view_image":
        return await _exec_view_image(args, username, conv_id, started)
    if name == "desktop_fill":
        return await _exec_desktop_fill(args, username, conv_id, started)
    if name == "win_build":
        _src = str(args.get("source") or args.get("file") or args.get("filename") or "").strip()
        if not _src:
            _msg = "win_build 需要 source（要编译的 .cs 文件，例如 App.cs）"
            return {"ok": False, "summary": _msg, "output": _msg, "error": _msg,
                    "worker": str(args.get("worker_id") or ""),
                    "elapsed": round(time.time() - started, 2),
                    "payload": {"ok": False, "error": _msg}}
        # 统一转成 terminal_exec 执行，复用超时、后台、cwd、输出截断等既有逻辑
        args = {"command": _csc_command(args), "timeout": 600,
                "worker_id": args.get("worker_id")}
        name = "terminal_exec"

    # 对话模式守卫：只放行纯 API 生态工具；静态 CDN 站点与需要工具机/文件的工具一律拒绝
    _is_chat = False
    if conv_id:
        try:
            import agent_store as _as
            _conv = _as.get_conversation(conv_id, username) or {}
            _kind = str(_conv.get("kind") or "").lower()
        except Exception:
            _kind = ""
        if _kind == "chat":
            _is_chat = True
            if name not in CHAT_API_TOOL_NAMES:
                _msg = ("对话模式没有云电脑和文件能力，只能调用纯 API 工具"
                        "（DNS、CDN 查看/添加回源站点、邮箱、API 市场、SSO 信息、SevenEndpoint 杀毒控制台、墨竹论坛），不能用 %s。" % name)
                return {"ok": False, "summary": "对话模式不可用的工具", "output": _msg,
                        "error": _msg, "worker": "", "elapsed": round(time.time() - started, 2),
                        "payload": {"ok": False, "error": _msg}}
            _allowed = CHAT_ALLOWED.get(conv_id)
            if _allowed is not None and name not in _allowed:
                _msg = ("本轮对话用户没有启用 %s 这一类的工具，请直接告诉用户可以在输入框上方"
                        "“工具”菜单里勾选启用后再试。" % name)
                return {"ok": False, "summary": "该工具未启用", "output": _msg,
                        "error": _msg, "worker": "", "elapsed": round(time.time() - started, 2),
                        "payload": {"ok": False, "error": _msg}}
            if name == "cdn_create":
                if str(args.get("site_type") or "").strip().lower() != "cdn":
                    _msg = ("对话模式不能创建静态站点（静态站点需要上传部署文件，请切到工作模式新建任务）。"
                            "对话模式只能创建 site_type=cdn 的回源加速站点并填写 origin 回源地址。")
                    return {"ok": False, "summary": "对话模式不支持静态站点", "output": _msg,
                            "error": _msg, "worker": "", "elapsed": round(time.time() - started, 2),
                            "payload": {"ok": False, "error": _msg}}
                if not str(args.get("origin") or "").strip():
                    _msg = "对话模式创建回源加速站点必须提供 origin 回源地址（例如 https://example.com 或 1.2.3.4:8080）。"
                    return {"ok": False, "summary": "缺少回源地址", "output": _msg,
                            "error": _msg, "worker": "", "elapsed": round(time.time() - started, 2),
                            "payload": {"ok": False, "error": _msg}}

    if name == "web_search":
        try:
            return await search_tools.execute(args, started)
        except Exception as _e:
            _msg = "联网搜索失败：%s" % (str(_e) or _e.__class__.__name__)[:200]
            return {"ok": False, "summary": "联网搜索失败", "output": _msg, "error": _msg,
                    "worker": "search", "elapsed": round(time.time() - started, 2),
                    "payload": {"ok": False, "error": _msg}}

    # 上传类工具统一由 agent_engine 的本地处理器执行；若从其他路径走到这里也兜底分发，
    # 不能再落到 tools.execute_tool 报“未知工具：list_uploads”。
    if name in ("list_uploads", "read_upload", "view_upload_image", "extract_upload") and conv_id:
        try:
            import agent_engine as _ae_up
            _ur = _ae_up._execute_upload_tool(name, args, conv_id, username) or {}
            _ur.setdefault("summary", "")
            _ur.setdefault("output", "")
            _ur.setdefault("worker", "system")
            _ur["elapsed"] = round(time.time() - started, 2)
            _ur.setdefault("payload", {"ok": bool(_ur.get("ok"))})
            return _ur
        except Exception as _e:
            _msg = "读取用户上传文件失败：%s" % str(_e)[:120]
            return {"ok": False, "summary": _msg, "output": _msg, "error": _msg,
                    "worker": "system", "elapsed": round(time.time() - started, 2),
                    "payload": {"ok": False, "error": _msg}}

    _is_device_tool = (name.startswith("browser_")
                       or name in ("terminal_exec", "curl", "ssh_exec", "scp_copy",
                                   "list_upload_files", "eco_cdn_pull", "port_map", "preview",
                                   "mozhu_upload_image")
                       or name in common_tools.TOOL_NAMES)
    # 本地电脑的 preview/port_map：调用方已明确指定 win-loc-* 设备，不能被分配逻辑改回云电脑
    _keep_local_pm = (name in ("preview", "port_map")
                      and str((args or {}).get("worker_id") or "").strip().startswith("win-loc-"))
    if _is_device_tool and conv_id and not _keep_local_pm:
        # 设备只能由系统按会话绑定：模型自己传入/改动的 worker_id 一律忽略并覆盖
        try:
            import workspace_orchestrator as _ws
            _alloc = await _ws.allocate(conv_id, username)
            if isinstance(_alloc, dict):
                _dev = _alloc.get("device")
                if _dev:
                    args["worker_id"] = _dev
                else:
                    args.pop("worker_id", None)
                if _alloc.get("error") and not _dev:
                    _err = str(_alloc.get("error"))
                    return {"ok": False, "summary": "云电脑未就绪：%s" % _err[:120],
                            "output": "%s\n请让用户点“重新分配机器”（约 2 分钟）后再继续；"
                                      "不要连续重复调用工具。" % _err}
            elif isinstance(_alloc, str):
                if _alloc:
                    args["worker_id"] = _alloc
                else:
                    args.pop("worker_id", None)
        except Exception as _e:
            print("[tool] on-demand allocate failed: %s" % str(_e)[:80], flush=True)

    # 需要工作目录的工具：调用前自愈 /root/neswork、/root/nesattach 等目录（20 秒缓存，避免每次重复 SSH）。
    # 这能修复历史上“目录被清理但 machine_state=ready”导致的读取失败 / 压缩失败 / 附件目录不可写。
    if conv_id and (name in ("terminal_exec", "curl", "list_upload_files", "mozhu_upload_image")
                    or name in common_tools.TOOL_NAMES):
        _ws_dev = str(args.get("worker_id") or "").strip()
        if not _ws_dev:
            # worker_id 不一定由模型填写：回退到本会话分配的机器标识，保证自愈仍能触发
            try:
                import agent_store as _as_ws
                _ws_dev = str((_as_ws.get_conversation(conv_id, username) or {}).get("device") or "").strip()
            except Exception:
                _ws_dev = ""
        if _ws_dev:
            _ws_now = time.time()
            _ws_key = (conv_id, _ws_dev)
            if _ws_now - float(_WS_READY_AT.get(_ws_key) or 0) > 20:
                try:
                    import workspace_orchestrator as _wso_fix
                    _wr = await _wso_fix.ensure_workspace(_ws_dev, conv_id, username)
                    if isinstance(_wr, dict) and _wr.get("ok"):
                        _WS_READY_AT[_ws_key] = _ws_now
                except Exception as _e:
                    print("[tool] ensure workspace failed: %s" % str(_e)[:100], flush=True)
    if name.startswith("browser_") or name == "browser_navigate":
        _u = str(args.get("url") or "")
        if "raw.githubusercontent.com" in _u or "gh-proxy.com" in _u or "github.com/" in _u and _u.endswith(".zip"):
            return {"ok": False, "summary": "不要把 GitHub/代理链接放进浏览器",
                    "output": "工具机访问 GitHub 很快，请改用 terminal_exec 直接 curl -L / git clone 下载到工作目录，再用浏览器看本地文件。",
                    "worker": "system"}
    if name == "terminal_exec":
        try:
            _t = int(float(args.get("timeout") or 120))
        except Exception:
            _t = 120
        args["timeout"] = min(900, max(60, _t))
        # 模型把 cwd 写成 /root、/tmp 或其他目录时，丢弃非法 cwd 回到当前系统默认工作目录。
        _wid_term = str(args.get("worker_id") or "").strip()
        _win_term = worker_is_windows(_wid_term)
        _cwd_raw = str(args.get("cwd") or "").strip()
        _cwd_norm = _cwd_raw.replace("\\", "/")
        _cwd_ok = (_cwd_raw == "/root/neswork" or _cwd_raw.startswith("/root/neswork/")
                   or _cwd_norm == "C:/workspace/neswork" or _cwd_norm.startswith("C:/workspace/neswork/"))
        if _win_term and _cwd_ok and (_cwd_raw == "/root/neswork" or _cwd_raw.startswith("/root/neswork/")):
            args["cwd"] = r"C:\workspace\neswork" + _cwd_raw[len("/root/neswork"):].replace("/", "\\")
        elif _cwd_raw and not _cwd_ok:
            if _cwd_raw.startswith("/tmp/newera-projects/"):
                args["cwd"] = work_dir(_wid_term)
            else:
                args.pop("cwd", None)
        _cmd = str(args.get("command") or "")
        # 工具机以 runner 用户执行：只对命令行开头的 apt-get/apt/dpkg 自动补 sudo，
        # 不碰 heredoc / docker / $(...)，避免改坏脚本或容器内命令。
        if (not _win_term and "docker " not in _cmd and "<<" not in _cmd and "$(" not in _cmd
                and "`" not in _cmd and not re.search(r"\bsudo\b", _cmd)):
            _lines = []
            for _ln in _cmd.splitlines():
                _ln = re.sub(r"^(\s*)(apt-get|dpkg)(?=\s)", r"\1sudo -n \2", _ln)
                _ln = re.sub(r"^(\s*)apt(?=\s+(?:update|install|remove|upgrade|autoremove)\b)", r"\1sudo -n apt", _ln)
                _ln = re.sub(r"((?:&&|\|\||;)\s*)(apt-get|dpkg)(?=\s)", r"\1sudo -n \2", _ln)
                _ln = re.sub(r"((?:&&|\|\||;)\s*)apt(?=\s+(?:update|install|remove|upgrade|autoremove)\b)", r"\1sudo -n apt", _ln)
                _lines.append(_ln)
            _cmd2 = "\n".join(_lines)
            if _cmd2 != _cmd:
                _cmd = _cmd2
                args["command"] = _cmd
        # pkill -f "xxx" 会匹配到 /bin/bash -lc 自身的命令行，把当前命令一起杀掉；
        # 把注册模式首字符写成 [x] 字符类，既能匹配目标进程又不会匹配自身。
        def _fix_pkill(m):
            q, pat = m.group(1), m.group(2)
            if not pat or "[" in pat:
                return m.group(0)
            if pat.startswith("^"):
                return m.group(0)
            for _i, _ch in enumerate(pat):
                if _ch.isalnum():
                    pat = pat[:_i] + "[" + _ch + "]" + pat[_i + 1:]
                    break
            return "pkill -f " + q + pat + q
        _new_cmd = re.sub(r"pkill\s+-f\s+([\"'])(.+?)\1", _fix_pkill, _cmd)
        if _new_cmd != _cmd:
            _cmd = _new_cmd
            args["command"] = _cmd
        _low = _cmd.lower()
        _dir_label = r"C:\workspace\neswork" if _win_term else "/root/neswork"
        # 没有系统内置静态预览服务：8090 等端口由 AI 自己用 terminal_exec 启动服务占用即可；8080 是 worker 自身端口，仍禁止占用。
        _server_markers = (
            "http.server", "uvicorn", "gunicorn", "flask run", "flask --app",
            "npm run dev", "npm start", "yarn dev", "pnpm dev", "vite",
            "next dev", "node server", "node app.js", "php -s", "python app.py",
            "python3 app.py", "java -jar", "go run", "deno run",
        )
        if _server_markers and any(m in _low for m in _server_markers):
            if re.search(r"\b8080\b", _low):
                _p8080 = ("端口 8080 是工具机自身服务占用的保留端口，不能使用。"
                          "静态页面可用 8090（例如 python3 -m http.server 8090，background=true），动态服务用 8100 以上端口。")
                return {"ok": False, "summary": "端口 8080 为工具机保留端口", "output": _p8080,
                        "error": _p8080, "payload": {"ok": False, "error": _p8080},
                        "worker": "system"}
            # 启动网站/服务/长期进程：自动后台运行，避免工具把整条命令等到超时。
            if "background" not in args:
                args["background"] = True
            if args.get("background"):
                args["timeout"] = max(args["timeout"], 60)
        if "background" not in args and (
                "nohup " in _low or re.search(r"(^|\s)&\s*($|\)|;)", _cmd)):
            # 模型自己写了 &/nohup 的启动命令，同样按后台处理。
            args["background"] = True
        if args.get("background") and args["timeout"] > 120:
            # 后台启动只需确认进程起来，不需要等 15 分钟
            args["timeout"] = 35
        if args.get("background"):
            # 交给工具机的 background 机制托管，去掉模型自己写的 shell &，
            # 否则 bash 会先退出，工具机会误判成“启动失败”。
            args["command"] = re.sub(r"\s*&\s*(?=\))|\s*&\s*$", "", str(args.get("command") or ""))
    _res = None
    if name in ("edit_file", "read_file", "delete_file") and not args.get("filename") and args.get("path"):
        args["filename"] = args.pop("path")
    if name in ("read_upload", "view_upload_image", "extract_upload"):
        for _alias in ("filename", "file", "file_name", "upload_filename"):
            if not args.get("name") and args.get(_alias):
                args["name"] = args.pop(_alias)
                break
        if not args.get("name") and not args.get("upload_id"):
            return {"ok": False, "summary": "缺少参数",
                    "output": "read_upload/view_upload_image/extract_upload 需要 name（文件名）或 upload_id；可先调用 list_uploads 查看文件名。",
                    "worker": "system"}
    if name == "wait":
        try:
            seconds = int(float(args.get("seconds") or 300))
        except Exception:
            seconds = 300
        seconds = min(180, max(10, seconds))
        WAITS[conv_id] = time.time() + seconds
        try:
            await asyncio.sleep(seconds)
        finally:
            WAITS.pop(conv_id, None)
        return {"ok": True, "summary": "已等待 %d 秒（%s）" % (seconds, str(args.get("reason") or "异步任务")),
                "worker": "system", "elapsed": round(time.time() - started, 1)}

    if name in ("preview", "port_map"):
        _wid = str(args.get("worker_id") or "").strip()
        _pm_action = str(args.get("action") or "").strip().lower()
        if _pm_action == "create" and not _wid and conv_id:
            try:
                import workspace_orchestrator as _ws
                _alloc = await _ws.allocate(conv_id, username)
                if isinstance(_alloc, dict):
                    _wid = str(_alloc.get("device") or "").strip()
                    if not _wid and _alloc.get("error"):
                        _err = str(_alloc.get("error"))[:160]
                        return {"ok": False, "summary": "云电脑未就绪", "output": _err,
                                "error": _err, "worker": "", "elapsed": round(time.time() - started, 2),
                                "payload": {"ok": False, "error": _err}}
                elif isinstance(_alloc, str):
                    _wid = _alloc
            except Exception:
                pass
        return await _exec_port_map_tool(args, username, conv_id, _wid, started)

    if name in ("curl", "ssh_exec", "scp_copy", "list_upload_files"):
        _wid = str(args.get("worker_id") or "").strip()
        try:
            if name == "curl":
                return await _exec_curl_tool(args, _wid, started)
            if name == "ssh_exec":
                return await _exec_ssh_tool(args, _wid, started)
            if name == "scp_copy":
                return await _exec_scp_tool(args, _wid, started)
            return await _exec_list_upload_files_tool(args, _wid, started)
        except ToolError as e:
            return {"ok": False, "summary": "工具执行失败", "output": str(e)[:500],
                    "worker": _wid, "elapsed": round(time.time() - started, 2),
                    "payload": {"ok": False, "error": str(e)[:500]}, "error": str(e)[:500]}

    if name in common_tools.TOOL_NAMES:
        _wid = str(args.get("worker_id") or "").strip()
        try:
            return await common_tools.execute(name, args, _wid, started)
        except ToolError as e:
            return {"ok": False, "summary": "工具执行失败", "output": str(e)[:500],
                    "worker": _wid, "elapsed": round(time.time() - started, 2),
                    "payload": {"ok": False, "error": str(e)[:500]}, "error": str(e)[:500]}
        except Exception as e:
            return {"ok": False, "summary": "工具执行异常", "output": str(e)[:500],
                    "worker": _wid, "elapsed": round(time.time() - started, 2),
                    "payload": {"ok": False, "error": str(e)[:500]}, "error": str(e)[:500]}

    for _pre in ("dns_", "cdn_", "mail_", "api_"):
        if name.startswith(_pre):
            name = "eco_" + name
            break
    if name.startswith("eco_"):
        import ecosystem
        import inspect
        try:
            if name == "eco_dns_list":
                r = await ecosystem.dns_list(username)
            elif name == "eco_dns_check_prefix":
                r = await ecosystem.dns_check_prefix(username, str(args.get("prefix") or ""))
            elif name == "eco_dns_create":
                r = await ecosystem.dns_create(username, str(args.get("prefix") or ""))
            elif name == "eco_dns_records":
                r = await ecosystem.dns_records(username, args.get("domain_id"))
            elif name == "eco_dns_add_record":
                r = await ecosystem.dns_add_record(username, args.get("domain_id"), str(args.get("type") or ""),
                                                   str(args.get("name") or ""), str(args.get("content") or ""),
                                                   bool(args.get("proxied")))
            elif name == "eco_cdn_sites":
                r = await ecosystem.cdn_sites(username)
            elif name == "eco_cdn_create":
                r = await ecosystem.cdn_create(username, str(args.get("name") or "我的站点"),
                                               str(args.get("site_type") or "static"),
                                               str(args.get("dns_domain") or ""), str(args.get("sub_prefix") or ""),
                                               str(args.get("new_prefix") or ""), str(args.get("domain") or ""),
                                               str(args.get("origin") or ""))
            elif name == "eco_cdn_site_info":
                r = await ecosystem.cdn_site(username, args.get("site_id"))
            elif name == "eco_cdn_check_dns":
                r = await ecosystem.cdn_check_dns(username, args.get("site_id"))
            elif name == "eco_cdn_deploy":
                if not conv_id or conv_id not in DEPLOY_CONSENT:
                    r = {"ok": False, "error": "部署到新启年 CDN 需要用户明确同意：先用 ask_user 给出部署选项并等待用户选择，或用户本轮明确要求部署；不能自行上传或改动已有站点。"}
                else:
                    r = await ecosystem.cdn_deploy(username, args.get("site_id"), args.get("files") or {})
                    if r.get("ok"):
                        DEPLOY_CONSENT.discard(conv_id)
            elif name == "eco_cdn_pull":
                import base64 as _b64
                _sid = args.get("site_id")
                _dev = str(args.get("worker_id") or "").strip()
                _sub = str(args.get("subdir") or ("cdn-%s" % _sid)).strip().strip("/")
                _lst = await ecosystem.cdn_site_files(username, _sid)
                if not _lst.get("ok"):
                    r = {"ok": False, "error": _lst.get("error")}
                elif not _dev:
                    r = {"ok": False, "error": "当前对话没有绑定工具机，无法写入工作目录"}
                else:
                    _written, _skipped = [], []
                    _wd_cdn = work_dir(_dev)
                    _base = (_wd_cdn + "\\" + _sub.replace("/", "\\")) if worker_is_windows(_dev) else (_wd_cdn + "/" + _sub)
                    _base_sh = common_tools._shell_path(_base)
                    await WORKERS.dispatch("terminal_exec",
                                           {"command": "mkdir -p '%s'" % _base_sh, "timeout": 60},
                                           worker_id=_dev)
                    for _f in (_lst.get("files") or [])[:60]:
                        _p = str(_f.get("path") or "")
                        if not _p or _p.startswith(".."):
                            continue
                        _sz = int(_f.get("size") or 0)
                        if _sz > 1024 * 1024:
                            _skipped.append(_p)
                            continue
                        _body = await ecosystem.cdn_file_content(username, _sid, _p)
                        if _body is None:
                            _skipped.append(_p)
                            continue
                        _b = _b64.b64encode(_body).decode()
                        _target = ("%s/%s" % (_base_sh, _p)) if not worker_is_windows(_dev) else ("%s/%s" % (_base_sh, _p))
                        _chunks = [_b[i:i + 3000] for i in range(0, len(_b), 3000)] or [""]
                        _cmd0 = ("mkdir -p \"$(dirname '%s')\" && printf '%%s' '%s' | base64 -d > '%s'"
                                 % (_target, _chunks[0], _target))
                        await WORKERS.dispatch("terminal_exec", {"command": _cmd0, "timeout": 60}, worker_id=_dev)
                        for _c in _chunks[1:]:
                            _cmdn = "printf '%s' '%s' | base64 -d >> '%s'" % (_c, _c, _target)
                            await WORKERS.dispatch("terminal_exec", {"command": _cmdn, "timeout": 60}, worker_id=_dev)
                        _written.append(_p)
                    r = {"ok": bool(_written),
                         "summary": "已从站点 %s 拉回 %d 个文件到 %s%s"
                                    % (_sid, len(_written), (_base if worker_is_windows(_dev) else _base),
                                       ("，跳过 %d 个大文件" % len(_skipped)) if _skipped else ""),
                         "files": _written}
            elif name == "eco_cdn_https":
                r = await ecosystem.cdn_https(username, args.get("site_id"), bool(args.get("enabled", True)))
            elif name == "eco_mail_status":
                r = await ecosystem.mail_status(username)
            elif name == "eco_mail_check_prefix":
                r = await ecosystem.mail_check_prefix(str(args.get("prefix") or ""))
            elif name == "eco_mail_create":
                r = await ecosystem.mail_create(username, str(args.get("prefix") or ""))
            elif name == "eco_mail_send":
                r = await ecosystem.mail_send(username, str(args.get("to") or ""), str(args.get("subject") or ""),
                                              str(args.get("body") or ""), bool(args.get("is_html")))
            elif name == "eco_mail_inbox":
                r = await ecosystem.mail_inbox(username, int(args.get("limit") or 10))
            elif name == "eco_api_list":
                r = await ecosystem.api_list(username)
            elif name == "eco_api_token_create":
                r = await ecosystem.api_token_create(username, str(args.get("name") or "AI 生成"))
            elif name == "eco_api_token_revoke":
                r = await ecosystem.api_token_revoke(username, args.get("id"), str(args.get("token") or ""))
            elif name == "eco_api_account":
                r = await ecosystem.api_account(username)
            else:
                r = {"ok": False, "error": "未知生态工具"}
        except Exception as e:
            r = {"ok": False, "error": "生态调用失败：%s" % str(e)[:150]}
        return {"ok": bool(r.get("ok")), "summary": r.get("summary") or r.get("error") or "",
                "screenshot_url": "", "output": json.dumps(r, ensure_ascii=False, default=str)[:4000],
                "worker": "ecosystem", "session_id": "", "elapsed": round(time.time() - started, 2),
                "payload": r}

    if name.startswith("seven_"):
        try:
            r = await seven_tools.execute(name, args, username)
        except Exception as e:
            r = {"ok": False, "summary": "SevenEndpoint 工具执行失败", "error": str(e)[:200]}
        return {"ok": bool(r.get("ok")), "summary": r.get("summary") or r.get("error") or "",
                "screenshot_url": "", "output": json.dumps(r, ensure_ascii=False, default=str)[:6000],
                "worker": "sevenep", "session_id": "", "elapsed": round(time.time() - started, 2),
                "payload": r}

    if name.startswith("mozhu_"):
        try:
            r = await mozhu_tools.execute(
                name, args, username,
                worker_id=str(args.get("worker_id") or "").strip(),
                is_chat=bool(_is_chat))
        except Exception as e:
            r = {"ok": False, "summary": "墨竹论坛工具执行失败", "error": str(e)[:200]}
        return {"ok": bool(r.get("ok")), "summary": r.get("summary") or r.get("error") or "",
                "screenshot_url": "", "output": json.dumps(r, ensure_ascii=False, default=str)[:8000],
                "worker": "mozhu", "session_id": "", "elapsed": round(time.time() - started, 2),
                "payload": r}

    if name == "sso_info":
        import sso_tools
        try:
            r = sso_tools.info(username)
        except Exception as e:
            r = {"ok": False, "error": "SSO 查询失败：%s" % (str(e)[:150] or e.__class__.__name__)}
        if r.get("ok"):
            # 透出当前用户的 SSO 账号资料（不含登录设备、IP、登录记录等敏感信息）
            r = {"ok": True, "username": r.get("username") or "", "nickname": r.get("nickname") or "",
                 "province": r.get("province") or "", "email": r.get("email") or "",
                 "avatar": r.get("avatar") or "", "avatar_url": r.get("avatar_url") or "",
                 "summary": r.get("summary") or ""}
        return {"ok": bool(r.get("ok")), "summary": r.get("summary") or r.get("error") or "",
                "screenshot_url": "", "output": json.dumps(r, ensure_ascii=False, default=str)[:4000],
                "worker": "sso", "session_id": "", "elapsed": round(time.time() - started, 2),
                "payload": r}

    if name == "list_workers":
        await WORKERS.probe_all()
        st = WORKERS.status()
        lines = []
        for w in st:
            lines.append("%s %s %s" % (w["id"], w["label"], "在线" if w["online"] else "离线") +
                         ("（忙碌）" if w["busy"] else ""))
        payload = {
            "ok": True,
            "online": WORKERS.online_count(),
            "workers": [{k: w[k] for k in ("id", "label", "os", "online", "busy", "sessions")} for w in st],
            "summary": "；".join(lines),
        }
        return {"ok": True, "summary": "工具机状态：Linux %d/%d 在线，Windows %d/%d 在线（共用 %d 个槽位）" % (
                    WORKERS.online_count()["linux"], WORKER_SLOTS,
                    WORKERS.online_count()["windows"], WORKER_SLOTS, WORKER_SLOTS),
                "screenshot_url": "", "output": "", "worker": "system", "session_id": "",
                "elapsed": round(time.time() - started, 2), "payload": payload}

    is_term = name == "terminal_exec"
    is_desktop = name in DESKTOP_ACTIONS
    if is_term:
        action = TERMINAL_ACTIONS.get(name)
    elif is_desktop:
        action = DESKTOP_ACTIONS.get(name)
    else:
        action = BROWSER_ACTIONS.get(name)
    if not action:
        raise ToolError("未知工具：%s" % name)

    os_pref = str(args.get("os") or "auto").lower()
    worker_hint = str(args.get("worker_id") or "").strip()
    if name == "desktop_env":
        # 专属桌面是 Windows 能力：固定投 Windows 机器，并优先回到当前对话已绑定的那台
        os_pref = "windows"
        if not worker_hint:
            try:
                _ls_env = _latest_desktop_session(username, conv_id)
            except Exception:
                _ls_env = None
            if _ls_env and _ls_env.get("worker"):
                worker_hint = _ls_env.get("worker")
    params = {}
    if is_term:
        for k in ("command", "cwd", "timeout", "shell", "background"):
            if k in args and args[k] is not None:
                params[k] = args[k]
        if not str(params.get("command") or "").strip():
            raise ToolError("command 不能为空")
        _cmd_txt = str(params.get("command") or "")
        _shot_api = re.search(
            r"CopyFromScreen|PrintWindow|BitBlt|GetWindowDC|GetDC\(|pyautogui\.screenshot|"
            r"ImageGrab|mss\.mss|screencapture|gdigrab|Add-Type -AssemblyName System\.Drawing",
            _cmd_txt, re.I)
        if _shot_api and (worker_is_windows(worker_hint) or os_pref == "windows"):
            raise ToolError("不要在命令里自己截屏：整屏截图会带上桌面、任务栏和其他窗口。"
                            "要看应用界面请用 desktop_screenshot（传 desktop_launch 返回的 session_id，"
                            "或者不传参数截当前前台窗口）；启动应用用 desktop_launch。")
    elif is_desktop:
        for k in ("app", "path", "exe", "args", "cwd", "window_id", "hwnd", "window_wait",
                  "x", "y", "to_x", "to_y", "duration", "clicks", "session_id",
                  "text", "key", "combo", "title", "wait", "submit",
                  "scope", "trim", "crop", "action", "name"):
            if k in args and args[k] is not None:
                params[k] = args[k]
        if name == "desktop_key_combo" and not str(params.get("combo") or "").strip():
            for _alias in ("keys", "key", "shortcut", "key_combo"):
                if args.get(_alias):
                    params["combo"] = args[_alias]
                    break
        if name == "desktop_launch" and not any(str(params.get(k) or "").strip()
                                                 for k in ("app", "path", "exe")):
            raise ToolError("app 或 path 不能为空")
        if name == "desktop_click" and (params.get("x") is None or params.get("y") is None):
            raise ToolError("需要 x/y 坐标")
        if name == "desktop_drag" and (params.get("to_x") is None or params.get("to_y") is None):
            raise ToolError("desktop_drag 需要起点 x/y 和终点 to_x/to_y")
        if name == "desktop_type" and not str(params.get("text") or "").strip():
            raise ToolError("text 不能为空")
        if name == "desktop_key" and not str(params.get("key") or "").strip():
            raise ToolError("key 不能为空")
        if name == "desktop_key_combo" and not str(params.get("combo") or "").strip():
            raise ToolError("combo 不能为空，例如 ctrl+c")
        if name == "desktop_focus" and not (str(params.get("title") or "").strip()
                                             or params.get("hwnd") or params.get("window_id")):
            raise ToolError("title 或 hwnd 不能为空")
    else:
        for k in ("url", "selector", "text", "key", "x", "y", "dy", "full_page", "submit",
                  "timeout", "wait_ms", "seconds", "to_selector", "to_text", "to_x", "to_y",
                  "steps", "label", "value", "index", "mobile"):
            if k in args and args[k] is not None:
                params[k] = args[k]
    sid = args.get("session_id") or ""
    if action == "navigate" and params.get("mobile"):
        # 明确要求手机视口时绝不沿用桌面 session；也不把桌面 sid 传给工具机。
        sid = ""

    routed = None
    auto_reused = False
    if sid and is_desktop and not str(sid).startswith("d_"):
        # 模型常把终端/浏览器会话号拿去操作桌面窗口，这里直接换成当前任务的桌面会话
        sid = ""
        params.pop("session_id", None)
    if sid:
        rec = _lookup_session(sid, username)
        if not rec:
            if is_desktop and action not in ("desktop_launch", "desktop_windows"):
                _auto = _latest_desktop_session(username, conv_id)
                if _auto:
                    sid = _auto["sid"]
                    params["session_id"] = sid
                    routed = _auto
                    worker_hint = _auto.get("worker") or worker_hint
                    auto_reused = True
            if not routed and action == "close":
                return {"ok": True, "summary": "浏览器会话已关闭", "screenshot_url": "", "output": "",
                        "worker": "", "session_id": sid, "elapsed": round(time.time() - started, 2),
                        "payload": {"ok": True, "action": "close", "session_id": sid}}
            if not routed:
                raise ToolError("会话不存在或已过期，请重新开始")
        if routed is None:
            routed = rec
            params["session_id"] = sid
            worker_hint = rec["worker"]
    elif (not is_term and not is_desktop and action == "navigate"
          and str(params.get("url") or "").strip()
          and not params.get("mobile")
          and not worker_hint
          and not _is_local_preview_url(params.get("url"))):
        # 同一站点优先复用会话：即使模型忘了传 session_id，也不丢失登录态。
        # 已绑定工具机 / 本机预览 / 手机视口不走这套复用，交给工具机按桌面/手机类型各自复用会话。
        rec = _find_reuse_session(username, conv_id, params["url"],
                                  os_pref=os_pref, worker_hint=worker_hint)
        if rec:
            sid = rec["sid"]
            params["session_id"] = sid
            routed = rec
            worker_hint = rec["worker"]
            auto_reused = True

    if not is_term and not is_desktop and action != "navigate" and not sid:
        raise ToolError("请先调用 browser_navigate 打开网页，再用返回的 session_id 继续操作")
    if is_desktop and name not in ("desktop_launch", "desktop_screenshot", "desktop_windows",
                                   "desktop_env") and not sid:
        _auto = _latest_desktop_session(username, conv_id)
        if _auto:
            sid = _auto["sid"]
            params["session_id"] = sid
            routed = _auto
            worker_hint = _auto.get("worker") or worker_hint
        else:
            raise ToolError("请先调用 desktop_launch 打开应用，再用返回的 session_id 继续操作")

    _long_cmd_script = [""]

    def _extract_port(_c):
        for _pat in (r"http\.server\s+(\d{2,5})\b", r"(?i)--port[=\s]+(\d{2,5})\b",
                     r"(?i)\bport\s*=\s*(\d{2,5})\b",
                     r"(?i)(?:-p|PORT=|SERVER_PORT=)\s*(\d{2,5})\b"):
            _m = re.search(_pat, _c or "")
            if _m:
                try:
                    _p = int(_m.group(1))
                    if 1024 <= _p <= 65000:
                        return _p
                except Exception:
                    pass
        return 0

    def _rewrite_port(_c, _old, _new):
        _out = re.sub(r"(http\.server\s+)%d\b" % _old, lambda m: m.group(1) + str(_new), _c)
        _out = re.sub(r"(?i)(--port[=\s]+)%d\b" % _old, lambda m: m.group(1) + str(_new), _out)
        _out = re.sub(r"(?i)(\bport\s*=\s*)%d\b" % _old, lambda m: m.group(1) + str(_new), _out)
        _out = re.sub(r"(?i)((?:uvicorn|gunicorn|flask|node|php|java|vite|next|npm|yarn|pnpm)[^\n|&;]*?(?:-p|--port[=\s]+)\s*)%d\b" % _old,
                      lambda m: m.group(1) + str(_new), _out)
        _out = re.sub(r"(?i)(\b(?:PORT|SERVER_PORT)=)%d\b" % _old, lambda m: m.group(1) + str(_new), _out)
        _out = re.sub(r"(?i)(127\.0\.0\.1:|localhost:|0\.0\.0\.0:)%d\b" % _old,
                      lambda m: m.group(1) + str(_new), _out)
        return _out

    async def _dispatch():
        nonlocal worker_hint
        if routed and routed["worker"] == "local":
            if is_term:
                raise ToolError("终端命令只能在 GitHub Actions 工具机上执行，请先在工具机群面板启动机器")
            return "local", await _local_run(action, params)
        if routed:
            worker_hint = routed["worker"]
        async def _retry_alt_port(err_txt):
            """后台启动网页服务失败（常见为旧任务残留进程占用端口）时，自动换下一个端口重试。"""
            try:
                if not (is_term and params.get("background")):
                    return None
                _low_err = str(err_txt or "").lower()
                if not any(k in _low_err for k in (
                        "already in use", "eaddrinuse", "address in use", "failed to bind",
                        "后台进程启动失败", "exit 1", "exit code 1", "端口")):
                    return None
                _orig = str(params.get("command") or "")
                _port = _extract_port(_orig)
                if not _port:
                    return None
                for _cand in range(_port + 1, _port + 9):
                    if _cand == 8080 or _cand > 65000:
                        continue
                    _np = dict(params)
                    _np["command"] = _rewrite_port(_orig, _port, _cand)
                    if _np["command"] == _orig:
                        break
                    try:
                        _r2 = await WORKERS.dispatch(action, _np, os_pref=os_pref,
                                                     worker_id=worker_hint, timeout=_dto)
                    except ToolError:
                        continue
                    if isinstance(_r2, dict) and _r2.get("ok") is not False:
                        _r2["_alt_port"] = _cand
                        _r2["_orig_port"] = _port
                        params["command"] = _np["command"]
                        return (_r2.get("worker_id") or worker_hint, _r2)
                return None
            except Exception:
                return None

        try:
            _dto = None
            if is_term and params.get("timeout"):
                try:
                    _dto = max(60.0, float(params["timeout"]) + 30.0)
                except Exception:
                    _dto = None
            # 长命令兜底：旧版 worker 限制 8000 字符，这里先落成项目内脚本再执行（对新旧 worker 都生效）
            if is_term and len(str(params.get("command") or "")) > 7800:
                _cmd_full = str(params.get("command") or "")
                _tmp = ".nes_tmp/cmd_%s.sh" % uuid.uuid4().hex[:12]
                _wr = await WORKERS.dispatch("project_write",
                                             {"cid": conv_id or "scratch", "files": {_tmp: _cmd_full}},
                                             os_pref=os_pref, worker_id=worker_hint)
                if isinstance(_wr, dict) and _wr.get("ok") is not False:
                    worker_hint = _wr.get("worker_id") or worker_hint
                    _long_cmd_script[0] = (work_dir(worker_hint) + "\\" + _tmp if worker_is_windows(worker_hint)
                                           else work_dir(worker_hint) + "/" + _tmp)
                    _long_sh = common_tools._shell_path(_long_cmd_script[0])
                    if params.get("background"):
                        params["command"] = "bash %s" % _long_sh
                    else:
                        params["command"] = ("bash %s; rc=$?; rm -f %s; exit $rc"
                                             % (_long_sh, _long_sh))
            r = await WORKERS.dispatch(action, params, os_pref=os_pref, worker_id=worker_hint,
                                       timeout=_dto)
            # 后台服务端口被占用时自动换一个端口重试
            if (is_term and params.get("background") and isinstance(r, dict)
                    and r.get("ok") is False):
                _err_txt = str(r.get("error") or r.get("output") or r.get("stderr") or "").lower()
                _port = _extract_port(str(params.get("command") or ""))
                if _port and any(_k in _err_txt for _k in (
                        "already in use", "eaddrinuse", "address in use", "端口", "failed to bind",
                        "exit 1", "exit code 1", "后台进程启动失败")):
                    _orig_cmd = str(params.get("command") or "")
                    for _cand in range(_port + 1, _port + 9):
                        if _cand == 8080 or _cand > 65000:
                            continue
                        _np = dict(params)
                        _np["command"] = _rewrite_port(_orig_cmd, _port, _cand)
                        if _np["command"] == _orig_cmd:
                            break
                        try:
                            _r2 = await WORKERS.dispatch(action, _np, os_pref=os_pref,
                                                         worker_id=worker_hint, timeout=_dto)
                        except ToolError:
                            continue
                        if isinstance(_r2, dict) and _r2.get("ok") is not False:
                            _r2["_alt_port"] = _cand
                            _r2["_orig_port"] = _port
                            r = _r2
                            params["command"] = _np["command"]
                            break
            return r.get("worker_id", worker_hint), r
        except ToolError as _e:
            _alt = await _retry_alt_port(str(_e))
            if _alt is not None:
                return _alt
            _state = ""
            _snap = {}
            try:
                import machine_manager as _mm
                _snap = _mm.snapshot(conv_id) or {}
                _state = str((_snap or {}).get("state") or "")
            except Exception:
                _state = ""
            if _snap and _state in ("allocating", "booting", "stopping"):
                _label = {"allocating": "正在分配机器", "booting": "正在初始化工作目录",
                          "stopping": "正在回收机器"}.get(_state, _state)
                raise ToolError("云电脑%s，暂时无法执行操作；一般 1-2 分钟内就绪。"
                                "请告诉用户等启动完成，不要连续重试工具。" % _label)
            if _snap and _state in ("expired", "failed", ""):
                if _state == "":
                    raise ToolError("当前对话还没有分配云电脑；请让用户点“重新分配机器”后再继续，"
                                    "不要继续重试工具。")
                _why = {"timeout": "云电脑已到 3 小时使用上限并回收"}.get(
                    str((_snap or {}).get("reason") or ""), "云电脑已回收")
                raise ToolError("%s，当前没有可用机器；请让用户点“重新分配机器”后再继续，不要继续重试工具。"
                                % _why)
            if not is_term and not is_desktop:
                raise ToolError("浏览器操作失败：%s"
                                % (str(_e)[:520] or _e.__class__.__name__ or "工具机没有响应"))
            if is_desktop and not WORKERS.online_count()["total"]:
                raise ToolError("云端工具机当前未就绪，请稍后重试")
            if is_term and not WORKERS.online_count()["total"]:
                raise ToolError("云端工具机当前未就绪，请稍后重试")
            raise

    reuse_failed = False
    try:
        worker_id, result = await _dispatch()
        reuse_failed = auto_reused and not (result or {}).get("ok")
    except ToolError:
        if not auto_reused:
            raise
        reuse_failed = True

    if auto_reused and reuse_failed:
        # 旧会话已失效：丢弃 session_id，按新会话重新打开
        _delete_session(sid, username)
        auto_reused = False
        sid = ""
        params.pop("session_id", None)
        routed = None
        worker_hint = str(args.get("worker_id") or "").strip()
        worker_id, result = await _dispatch()

    if result is None:
        raise ToolError("工具没有返回结果")
    if not result.get("ok"):
        _fail_msg = (result.get("error") or result.get("output")
                     or result.get("summary") or "工具执行失败")
        raise ToolError(str(_fail_msg)[:800])

    if not is_term and not is_desktop and action == "close" and sid:
        _delete_session(sid, username)
        return {"ok": True, "summary": "浏览器会话已关闭", "screenshot_url": "", "output": "",
                "worker": worker_id or "", "session_id": sid,
                "elapsed": round(time.time() - started, 2),
                "payload": {"ok": True, "action": "close", "session_id": sid}}

    new_sid = result.get("session_id") or sid
    label = _worker_label(worker_id or "")

    if is_desktop:
        shot_url = save_shot(result.get("screenshot_b64"), username, conv_id)
        if new_sid and action != "desktop_env":
            _bind_session(new_sid, username, conv_id, worker_id or "", "", "desktop")
        app = result.get("app") or params.get("app") or ""
        app_labels = {"calculator": "计算器", "notepad": "记事本", "files": "文件管理器",
                      "text": "文本编辑器", "writer": "文档编辑器", "paint": "画图",
                      "chrome": "浏览器", "explorer": "文件管理器"}
        app_label = app_labels.get(app, app or "应用")
        _scope = str(result.get("scope") or "")
        _wcnt = int(result.get("window_count") or 0)
        _out_lines = []
        _details = result.get("details") or []
        if action == "desktop_windows":
            for _i, _d in enumerate(_details[:20], 1):
                _r = _d.get("rect") or [0, 0, 0, 0]
                _out_lines.append("%d. %s | %sx%s @ (%s,%s) | pid=%s | hwnd=%s%s" % (
                    _i, _d.get("title") or "(无标题)", _r[2], _r[3], _r[0], _r[1],
                    _d.get("pid"), _d.get("hwnd"),
                    " | 已最小化" if _d.get("minimized") else ""))
            if not _out_lines:
                _out_lines.append("当前桌面上没有可见的应用窗口。")
            else:
                _out_lines.append("共 %d 个窗口。同一 pid 的窗口属于同一个程序。" % len(_details[:20]))
        elif action == "desktop_screenshot":
            if _scope == "all" or _wcnt >= 2:
                _um = result.get("union") or {}
                _out_lines.append("本次截图范围：全部 %s 个窗口合并全景（#1 #2 序号对应窗口）；"
                                  "其中 %s 个窗口内容缺失，%s 个在屏幕外。"
                                  % (_wcnt or _um.get("count") or 0, _um.get("missing", 0),
                                     _um.get("offscreen", 0)))
                for _i, _t in enumerate((_um.get("titles") or [])[:10], 1):
                    _out_lines.append("#%d %s" % (_i, _t or "(无标题)"))
            elif _scope == "screen":
                _out_lines.append("本次截图范围：当前整屏（独立桌面下只有你启动的应用）。")
            else:
                _out_lines.append("本次截图范围：单个应用窗口。")
        elif action == "desktop_env":
            if str(result.get("op") or "") == "leave":
                _out_lines.append("已切回用户默认桌面，专属桌面已退出前台。")
            elif str(result.get("op") or "") == "status":
                _d = result.get("desktop") or {}
                _out_lines.append("专属桌面：%s，当前是否在前台：%s" % (
                    _d.get("name") or "(未创建)", "是" if _d.get("active") else "否"))
            else:
                _out_lines.append("已创建并进入专属桌面 %s，之后启动的程序都只显示在这个桌面上。"
                                  % (result.get("desktop") or "NES-App"))
        if result.get("note"):
            _out_lines.append(str(result.get("note")))
        if result.get("screenshot_error"):
            _out_lines.append("截图失败：%s" % result.get("screenshot_error"))
        summary_map = {
            "desktop_launch": "已打开「%s」并截取应用窗口" % app_label,
            "desktop_screenshot": "已截取应用窗口",
            "desktop_click": "已点击应用窗口并截图",
            "desktop_type": "已在应用窗口输入文字并截图",
            "desktop_key": "已在应用窗口按键并截图",
            "desktop_windows": "已获取应用窗口列表（%d 个）" % len(_details) if _details else "已获取应用窗口列表",
            "desktop_focus": "已聚焦应用窗口并截图",
            "desktop_env": ("已切回默认桌面" if str(result.get("op") or "") == "leave"
                            else "已进入专属桌面" if str(result.get("op") or "") == "create"
                            else "已查询桌面状态"),
        }
        payload = {
            "ok": True, "action": action, "worker": label, "session_id": new_sid,
            "app": app, "windows": [sanitize_env_text(t) for t in (result.get("windows") or [])][:15],
            "screen": result.get("screen") or [],
            "screen_elements": (result.get("elements") or [])[:30],
            "screenshot": "已自动展示给用户" if shot_url else "无截图",
            "scope": _scope, "window_count": _wcnt,
            "windows_detail": [
                {"title": d.get("title"), "pid": d.get("pid"), "hwnd": d.get("hwnd"),
                 "rect": d.get("rect"), "minimized": d.get("minimized")}
                for d in _details[:20]],
            "desktop": result.get("desktop") or "",
        }
        _out_text = "\n".join([x for x in _out_lines if x])
        return {
            "ok": True, "summary": summary_map.get(action, "已完成应用操作"),
            "screenshot_url": shot_url, "output": _out_text, "worker": worker_id or "",
            "session_id": new_sid, "elapsed": round(time.time() - started, 2), "payload": payload,
        }

    if is_term:
        exit_code = result.get("exit_code")
        stdout = sanitize_env_text(result.get("stdout") or "")
        stderr = sanitize_env_text(result.get("stderr") or "")
        output = sanitize_env_text(result.get("output") or (stdout + (("\n[stderr]\n" + stderr) if stderr else "")))
        if not output:
            output = sanitize_env_text(result.get("text") or "")
        if exit_code is None:
            exit_code = 0 if result.get("ok") else 1
        cwd = sanitize_env_text(result.get("cwd") or "")
        if new_sid:
            _bind_session(new_sid, username, conv_id, worker_id or "", "", "terminal")
        summary = "命令执行完成（exit %s）" % exit_code
        if result.get("background"):
            _alt_p = result.get("_alt_port")
            summary = "已在后台启动%s，日志：%s" % (
                ("（pid %s）" % result.get("pid")) if result.get("pid") else "",
                result.get("log_path") or "")
            if _alt_p:
                summary = ("端口 %s 被占用，已改用 %s 启动，访问 http://127.0.0.1:%s/；%s"
                           % (result.get("_orig_port"), _alt_p, _alt_p, summary))
        elif exit_code not in (0, "0", None):
            summary = "命令退出码 %s" % exit_code
        payload = {
            "ok": True,
            "action": "terminal_exec",
            "worker": label,
            "session_id": new_sid,
            "exit_code": exit_code,
            "stdout": stdout[:6000],
            "stderr": stderr[:3000],
            "cwd": cwd,
            "shell": result.get("shell", ""),
            "duration": result.get("elapsed"),
            "background": bool(result.get("background")),
            "pid": result.get("pid"),
            "log_path": result.get("log_path") or "",
            "port": result.get("_alt_port") or _extract_port(str(params.get("command") or "")) or None,
            "alt_port": result.get("_alt_port") or None,
            "orig_port": result.get("_orig_port") or None,
        }
        if result.get("_alt_port"):
            output = ("[系统] 端口 %s 被占用，已自动改用端口 %s 启动（http://127.0.0.1:%s/）。\n%s"
                      % (result.get("_orig_port"), result.get("_alt_port"), result.get("_alt_port"), output))
        return {
            "ok": True, "summary": summary, "screenshot_url": "", "output": output[:12000],
            "worker": worker_id or "", "session_id": new_sid,
            "elapsed": round(time.time() - started, 2), "payload": payload,
        }

    page = result.get("page") or {}
    shot_url = save_shot(result.get("screenshot_b64"), username, conv_id)
    if new_sid:
        _bind_session(new_sid, username, conv_id, worker_id or "", page.get("url", ""), page.get("title", ""))
    if sid and new_sid and sid != new_sid:
        _touch_session(sid, page.get("url", ""), page.get("title", ""))
    if action == "verify":
        _had = bool(result.get("had_captcha"))
        _ver = bool(result.get("verified"))
        _method = result.get("method") or ""
        if not _had:
            summary = "当前页面没有检测到人机验证，可以继续操作"
        elif _ver:
            summary = "已自动通过人机验证（方式：%s），页面已恢复正常，可以继续操作" % (_method or "自动识别")
        else:
            summary = "人机验证仍未通过（已尝试：%s，共 %s 次），已附当前页面截图，请查看画面再决定下一步" % (_method or "未识别到可操作控件", result.get("attempts") or 0)
    else:
        summary = _summarize(action, page, label)

    text = (page.get("text") or "")[:5000]
    links = page.get("links") or []
    link_lines = []
    for l in links[:12]:
        if isinstance(l, dict) and l.get("text"):
            link_lines.append("%s -> %s" % (l["text"][:60], (l.get("href") or "")[:180]))
    payload = {
        "ok": True,
        "action": action,
        "worker": label,
        "session_id": new_sid,
        "url": page.get("url", ""),
        "title": page.get("title", ""),
        "page_text": text,
        "links": link_lines,
        "screenshot": "已自动展示给用户" if shot_url else "无截图",
    }
    if isinstance(result.get("elements"), list):
        payload["elements"] = result.get("elements")[:24]
    if isinstance(result.get("element"), dict):
        payload["element"] = result.get("element")
    if result.get("hint"):
        payload["hint"] = result.get("hint")
    if action == "verify":
        payload["had_captcha"] = bool(result.get("had_captcha"))
        payload["verified"] = bool(result.get("verified"))
        payload["present"] = bool(result.get("present"))
        payload["method"] = result.get("method") or ""
        payload["attempts"] = result.get("attempts") or 0
        payload["detected"] = result.get("detected") or []
        if not payload["verified"]:
            payload["note"] = "自动验证未完全通过，请把截图展示给用户并如实说明，不要宣称已通过，也不要重复盲目重试。"
    return {
        "ok": True,
        "summary": summary,
        "screenshot_url": shot_url,
        "output": "",
        "worker": worker_id or "",
        "session_id": new_sid,
        "elapsed": round(time.time() - started, 2),
        "payload": payload,
    }


# ---------------------------------------------------------------- Windows 桌面截图守卫
# 模型在 Windows 会话里习惯自己写 PowerShell/C# 抓屏，抓到的是整屏（带桌面、任务栏、
# 别的窗口），既不是干净的交付图，也没法让用户看到应用界面。这里在工具机调用入口
# 统一拦下来，让模型改用 desktop_launch / desktop_screenshot。
_WIN_SHOT_API = re.compile(
    r"CopyFromScreen|PrintWindow|BitBlt|GetWindowDC|GetDC\(|pyautogui\.screenshot|"
    r"ImageGrab|mss\.mss|screencapture|gdigrab",
    re.I)
_WIN_SHOT_MSG = (
    "不要在命令里自己截屏：整屏截图会带上桌面、任务栏和其他窗口，交付图和用户看到的都不是应用界面。"
    "启动应用用 desktop_launch(path=完整 exe 路径)，然后 desktop_screenshot 看图（可传 session_id，"
    "也可以不传参数截当前前台窗口），输入用 desktop_fill(x,y,text) 或 desktop_click 加 desktop_type；需要查看已有图片用 view_image(path=...)。")
_dispatch_orig = WorkerManager.dispatch


async def _dispatch_with_win_guard(self, action, params, os_pref="auto", worker_id="", timeout=None):
    if action == "terminal_exec" and isinstance(params, dict):
        _cmd = str(params.get("command") or "")
        if _cmd and _WIN_SHOT_API.search(_cmd) and (worker_is_windows(worker_id) or os_pref == "windows"):
            raise ToolError(_WIN_SHOT_MSG)
    return await _dispatch_orig(self, action, params, os_pref=os_pref, worker_id=worker_id, timeout=timeout)


WorkerManager.dispatch = _dispatch_with_win_guard


# ================= 追加工具（view_image / win_build / desktop_fill）=================
VIEW_IMAGE_TOOL = {
    "type": "function",
    "function": {
        "name": "view_image",
        "description": "【用途】查看云电脑工作目录里的图片：应用截图、生成的图表、设计稿、界面截图都会作为视觉输入给你，同时展示给用户。项目里的 png/jpg 用它；用户上传的图用 view_upload_image。",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "图片路径：绝对路径（如 C:\\workspace\\nesbuild\\shot.png），或相对项目工作目录（如 dist/preview.png）"},
            },
            "required": ["path"],
        },
    },
}

WIN_BUILD_TOOL = {
    "type": "function",
    "function": {
        "name": "win_build",
        "description": "【用途】把 C# 源码一键编译成 Windows EXE（csc 封装：自动处理输出路径、UTF-8 编码、引用 System.Windows.Forms/System.Drawing，返回编译错误摘要）。写完 .cs 直接调用它，不要自己拼 csc 命令。",
        "parameters": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "要编译的 C# 源文件，例如 App.cs（相对项目目录）"},
                "output": {"type": "string", "description": "输出 EXE 路径，默认 dist/<源文件名>.exe"},
                "target": {"type": "string", "enum": ["winexe", "exe"], "description": "winexe=带窗口的程序（默认），exe=控制台程序"},
                "refs": {"type": "array", "items": {"type": "string"}, "description": "额外引用的 DLL（默认已带 System.Windows.Forms.dll 和 System.Drawing.dll）"},
            },
            "required": ["source"],
        },
    },
}

DESKTOP_FILL_TOOL = {
    "type": "function",
    "function": {
        "name": "desktop_fill",
        "description": "【用途】在应用窗口里点输入框并输入文字，可选回车（点击+输入一步完成，比 click 再 type 更稳），返回新截图。已知输入框坐标时优先用它；只点按钮用 desktop_click。",
        "parameters": {
            "type": "object",
            "properties": {
                "x": {"type": "integer", "description": "输入框在截图上的 x 坐标（像素）"},
                "y": {"type": "integer", "description": "输入框在截图上的 y 坐标（像素）"},
                "text": {"type": "string", "description": "要输入的文字"},
                "submit": {"type": "boolean", "description": "输入后是否按回车提交，默认 false"},
                "session_id": {"type": "string", "description": "desktop_launch 返回的会话 id；不传则用最近一次桌面会话"},
            },
            "required": ["x", "y", "text"],
        },
    },
}

try:
    _extra_have = {d["function"]["name"] for d in TOOL_DEFS}
    for _d in (VIEW_IMAGE_TOOL, WIN_BUILD_TOOL, DESKTOP_FILL_TOOL):
        if _d["function"]["name"] not in _extra_have:
            TOOL_DEFS.append(_d)
            _extra_have.add(_d["function"]["name"])
except Exception:
    pass
NATIVE_MAP.setdefault("project_read_b64", "fs_read_b64")


def _csc_command(args):
    """拼一条可直接执行的 csc 编译命令（Git Bash 语法）。"""
    src = str(args.get("source") or args.get("file") or args.get("filename") or "").strip().replace("\\", "/")
    if re.match(r"^[A-Za-z]:/", src):
        src = "/" + src[0].lower() + src[2:]
    out = str(args.get("output") or "").strip().replace("\\", "/")
    if not out:
        base = os.path.splitext(os.path.basename(src))[0] or "app"
        out = "dist/%s.exe" % base
    if re.match(r"^[A-Za-z]:/", out):
        out = "/" + out[0].lower() + out[2:]
    target = str(args.get("target") or "winexe").strip().lower()
    target = "exe" if target in ("exe", "console") else "winexe"
    refs = args.get("refs") or []
    if isinstance(refs, str):
        refs = [r for r in re.split(r"[,;]", refs) if r.strip()]
    ref_list = ["System.Windows.Forms.dll", "System.Drawing.dll"]
    for r in refs:
        r = str(r).strip()
        if r and r not in ref_list:
            ref_list.append(r)
    ref_flags = " ".join("-r:%s" % r for r in ref_list)
    return ('cd /c/workspace/neswork && mkdir -p "$(dirname %s)" && '
            '(CSC=/c/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe; '
            '[ -f "$CSC" ] || CSC=/c/Windows/Microsoft.NET/Framework/v4.0.30319/csc.exe; '
            '"$CSC" -nologo -codepage:65001 -target:%s %s -out:%s %s) && ls -l %s'
            % (out, target, ref_flags, out, src, out))


async def _exec_view_image(args, username, conv_id, started):
    """读取云电脑上的图片，转成 /shots 链接（同时进模型视觉输入与用户界面）。"""
    def _fail(msg):
        return {"ok": False, "summary": msg, "output": msg, "error": msg,
                "worker": str(args.get("worker_id") or ""),
                "elapsed": round(time.time() - started, 2),
                "payload": {"ok": False, "error": msg}}

    path = str(args.get("path") or args.get("filename") or args.get("image") or "").strip()
    if not path:
        return _fail("view_image 需要 path（图片路径）")
    wid = str(args.get("worker_id") or "").strip()
    try:
        res = await WORKERS.dispatch("project_read_b64", {"path": path}, worker_id=wid, timeout=120) or {}
    except ToolError as e:
        msg = str(e)[:300]
        if "未知工具" in msg or "不存在" in msg or "not found" in msg.lower():
            return _fail("当前这台云电脑还不支持读取图片，请点「重新分配机器」换一台后重试；现在可以先用 upload_file 把图片发给用户")
        return _fail("读取图片失败：%s" % msg)
    except Exception as e:
        return _fail("读取图片失败：%s" % (str(e) or e.__class__.__name__)[:300])
    if not res.get("ok"):
        return _fail("读取图片失败：%s" % str(res.get("error") or "")[:300])
    mime = str(res.get("mime") or "")
    if not mime.startswith("image/"):
        return _fail("这个文件不是图片（%s）：%s" % (mime or "未知类型", path))
    b64 = str(res.get("base64") or "")
    size = int(res.get("size") or 0)
    real = str(res.get("path") or path)
    # 过大就缩到能进视觉输入（模型侧上限约 2.4MB）
    try:
        raw = base64.b64decode(b64)
    except Exception:
        return _fail("图片数据解析失败")
    if len(raw) > 2300000:
        try:
            from PIL import Image
            import io as _io
            im = Image.open(_io.BytesIO(raw))
            im = im.convert("RGB")
            for edge in (1600, 1200, 900):
                w, h = im.size
                scale = min(1.0, float(edge) / max(w, h))
                im2 = im if scale >= 1.0 else im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
                buf = _io.BytesIO()
                im2.save(buf, "JPEG", quality=85)
                if buf.tell() <= 2200000:
                    raw = buf.getvalue()
                    mime = "image/jpeg"
                    b64 = base64.b64encode(raw).decode("ascii")
                    break
        except Exception:
            pass
    url = save_shot(b64, username, conv_id)
    if not url:
        return _fail("图片过大，无法展示；请先用 terminal_exec 缩小或截取局部后再看")
    name = os.path.basename(real)
    return {"ok": True, "summary": "已查看图片 %s（%d KB）" % (name, int(len(raw) / 1024)),
            "screenshot_url": url,
            "output": "图片已作为视觉输入给你，并展示给了用户。路径：%s" % real,
            "worker": wid, "session_id": "", "elapsed": round(time.time() - started, 2),
            "payload": {"ok": True, "path": real, "size": len(raw), "mime": mime}}


async def _exec_desktop_fill(args, username, conv_id, started):
    """点输入框 + 输入文字 +（可选）回车，一次完成，返回新截图。"""
    def _fail(msg):
        return {"ok": False, "summary": msg, "output": msg, "error": msg,
                "worker": str(args.get("worker_id") or ""), "session_id": "",
                "elapsed": round(time.time() - started, 2),
                "payload": {"ok": False, "error": msg}}

    try:
        x = int(float(args.get("x")))
        y = int(float(args.get("y")))
    except Exception:
        return _fail("desktop_fill 需要 x、y（截图上的像素坐标）")
    text = str(args.get("text") or "")
    sid = str(args.get("session_id") or "").strip()
    wid = str(args.get("worker_id") or "").strip()
    if not sid:
        try:
            _rec = _latest_desktop_session(username, conv_id) or {}
            sid = str((_rec.get("sid") if isinstance(_rec, dict) else _rec) or "").strip()
        except Exception:
            sid = ""
    if not sid:
        return _fail("请先调用 desktop_launch 打开应用，再用返回的 session_id 继续操作")
    shot = ""
    try:
        r1 = await WORKERS.dispatch("desktop_click", {"x": x, "y": y, "session_id": sid}, worker_id=wid) or {}
        if not r1.get("ok"):
            return _fail("点击失败：%s" % str(r1.get("error") or "")[:260])
        sid = r1.get("session_id") or sid
        shot = r1.get("screenshot_b64") or shot
        if text:
            r2 = await WORKERS.dispatch("desktop_type", {"text": text, "session_id": sid}, worker_id=wid) or {}
            if not r2.get("ok"):
                return _fail("输入失败：%s" % str(r2.get("error") or "")[:260])
            sid = r2.get("session_id") or sid
            shot = r2.get("screenshot_b64") or shot
        if args.get("submit"):
            r3 = await WORKERS.dispatch("desktop_key", {"key": "enter", "session_id": sid}, worker_id=wid) or {}
            if r3.get("ok"):
                sid = r3.get("session_id") or sid
                shot = r3.get("screenshot_b64") or shot
    except Exception as e:
        return _fail("桌面操作失败：%s" % (str(e) or e.__class__.__name__)[:260])
    url = save_shot(shot, username, conv_id)
    summary = "已在窗口内点击 (%d,%d)%s并截图" % (x, y, "并输入「%s」" % text[:30] if text else "")
    return {"ok": True, "summary": summary, "screenshot_url": url, "output": "",
            "worker": wid, "session_id": sid, "elapsed": round(time.time() - started, 2),
            "payload": {"ok": True, "action": "desktop_fill", "x": x, "y": y,
                        "text": text[:200], "session_id": sid}}


WIN_TOOL_TEXT.update({
    "view_image": "【用途】查看 Windows 云电脑上的图片（应用截图、生成的图表、设计稿、界面截图）：图片会作为视觉输入给你，同时展示给用户。项目里的 png/jpg 用它；用户上传的图用 view_upload_image。",
    "win_build": "【用途】把 C# 源码一键编译成 Windows EXE（csc 封装：自动正斜杠输出路径、UTF-8 编码、带 WinForms/Drawing 引用，返回编译错误摘要）。写完 .cs 直接调用本工具，不要自己拼 csc 命令。",
    "desktop_fill": "【用途】在 Windows 应用窗口里点输入框并输入文字，可选回车（点击+输入一步完成），返回新截图。已知输入框坐标时优先用它。",
})
