#!/usr/bin/env python3
"""新启年 AI 工具机代理（GitHub Actions Runner）。

- 在本机 127.0.0.1:8080 提供 /health 与 /run
- 通过 SSH -R 把 8080 映射到香港 VPS 的指定端口
- 主站经本机 SSH -L 转发到香港，再进入本 Agent，形成 主站→香港→工具机 的链路
- 支持浏览器操作与临时终端命令；到期自动退出
"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import queue
import re
import shutil
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from functools import partial
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from browser_ops import BrowserOps  # noqa: E402
from task_sync import TaskSync  # noqa: E402
from validate_ops import ValidateOps  # noqa: E402
import mcp_server  # noqa: E402
import mcp_aggregate  # noqa: E402

# MCP 聚合网关：Playwright MCP + Filesystem MCP + Desktop Commander MCP + 原生工具
MCP_WORKDIR = os.path.abspath(os.path.join(tempfile.gettempdir(), "newera-projects"))

VERSION = "1.4.2"
STOP = threading.Event()
JOBS = queue.Queue(maxsize=8)
SERVICES = {"ops": None}
PORTMAP_CFG = {}
STATE = {
    "busy": False, "job": "", "sessions": 0,
    "os": "", "slot": 0, "worker_id": "", "started": time.time(),
    "last_error": "", "done": 0,
    "run_id": os.environ.get("GITHUB_RUN_ID", ""),
}

# ---------------------------------------------------------------- 实时日志缓冲
_LOG_LOCK = threading.Lock()
_LOG_LINES = []
_LOG_SEQ = [0]
_LOG_MAX = 1500
_SKIP_LOG_RE = re.compile(r'"\s*(GET|POST|PUT|HEAD|OPTIONS|DELETE)\s+/')


def _capture_log(text):
    line = str(text).rstrip("\n")
    if not line.strip() or _SKIP_LOG_RE.search(line):
        return
    with _LOG_LOCK:
        _LOG_SEQ[0] += 1
        _LOG_LINES.append([_LOG_SEQ[0], time.strftime("%H:%M:%S"), line[:500]])
        if len(_LOG_LINES) > _LOG_MAX:
            del _LOG_LINES[:300]


class _LogTee:
    """把 stdout/stderr 同时写进内存环形缓冲，供主站 /log 实时拉取。"""

    def __init__(self, stream):
        self._stream = stream

    def write(self, data):
        try:
            self._stream.write(data)
        except Exception:
            pass
        try:
            for part in str(data).splitlines():
                _capture_log(part)
        except Exception:
            pass
        return len(data)

    def flush(self):
        try:
            self._stream.flush()
        except Exception:
            pass

    def __getattr__(self, name):
        return getattr(self._stream, name)


sys.stdout = _LogTee(sys.stdout)
sys.stderr = _LogTee(sys.stderr)


# ---------------------------------------------------------------- direct upload
ATTACH_DIR = os.environ.get("NES_ATTACH_DIR", "/root/nesattach")
UPLOAD_MAX = 210 * 1024 * 1024


def _b64d(value):
    value = str(value or "")
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def verify_upload_token(token):
    """校验主站签发的上传令牌：base64url(payload).hexsig"""
    secret = os.environ.get("AI_UPLOAD_SECRET", "")
    if not secret or not token or "." not in token:
        return None
    payload_b64, sig = token.split(".", 1)
    want = hmac.new(secret.encode(), payload_b64.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, sig):
        return None
    try:
        data = json.loads(_b64d(payload_b64).decode("utf-8"))
    except Exception:
        return None
    if int(data.get("exp") or 0) < int(time.time()):
        return None
    return data


# ---------------------------------------------------------------- terminal
BLOCK_PATTERNS = []  # 按用户要求：不再拦截任何命令，可执行全部指令
BLOCK_RE = re.compile("|".join("(?:%s)" % p for p in BLOCK_PATTERNS), re.I) if BLOCK_PATTERNS else None
SECRET_KEY_RE = re.compile(r"(TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|ACTIONS|GITHUB|SSH|RUNNER_|NPM_TOKEN)", re.I)


class TerminalOps:
    def __init__(self, os_name, max_sessions=8, idle_timeout=1800):
        self.os_name = os_name
        self.max_sessions = max_sessions
        self.idle_timeout = idle_timeout
        candidates = ([r"C:\workspace", r"C:\Users\Public\workspace"]
                      if os_name == "windows" else ["/tmp/workspace"])
        self.root = None
        for base in candidates:
            try:
                os.makedirs(base, exist_ok=True)
                probe = tempfile.mkdtemp(prefix=".probe_", dir=base)
                os.rmdir(probe)
                self.root = os.path.abspath(base)
                break
            except Exception:
                continue
        if not self.root:
            self.root = os.path.abspath(os.path.join(tempfile.gettempdir(), "workspace"))
            os.makedirs(self.root, exist_ok=True)
        self.sessions = {}
        self.lock = threading.RLock()

    def count(self):
        with self.lock:
            return len(self.sessions)

    def _cleanup(self):
        now = time.time()
        for sid in [s for s, v in self.sessions.items() if now - v["last"] > self.idle_timeout]:
            self._drop(sid)
        if len(self.sessions) > self.max_sessions:
            for sid, _ in sorted(self.sessions.items(), key=lambda kv: kv[1]["last"])[:len(self.sessions) - self.max_sessions]:
                self._drop(sid)

    def _drop(self, sid):
        s = self.sessions.pop(sid, None)
        if s:
            try:
                shutil.rmtree(s["dir"], ignore_errors=True)
            except Exception:
                pass

    def _new(self):
        self._cleanup()
        sid = "t_" + uuid.uuid4().hex[:12]
        d = tempfile.mkdtemp(prefix="s_", dir=self.root)
        # 唯一项目工作目录是 /root/neswork；终端默认就在项目里，
        # 不再让模型每次自己 cd，也不把 /tmp/newera-projects 暴露给模型。
        work = "/root/neswork" if self.os_name != "windows" and os.path.isdir("/root/neswork") else d
        self.sessions[sid] = {"dir": d, "cwd": work, "created": time.time(), "last": time.time()}
        return sid, self.sessions[sid]

    def _resolve_cwd(self, s, cwd):
        if not cwd:
            return s["cwd"]
        cwd = str(cwd)
        if not os.path.isabs(cwd):
            cwd = os.path.join(s["cwd"], cwd)
        real = os.path.realpath(cwd)
        root = os.path.realpath(self.root)
        allowed = [root]
        for extra in ("/root/neswork", "/root/nesbuild", "/root/nesshot", "/root/nesattach"):
            allowed.append(os.path.realpath(extra))
        if not any(real == base or real.startswith(base + os.sep) for base in allowed):
            raise ValueError("cwd 必须位于工具机会话目录或 /root/neswork 内")
        if not os.path.isdir(real):
            os.makedirs(real, exist_ok=True)
        # 保留 /root/neswork 这个逻辑路径，不要把软链接解析成 /tmp/newera-projects，
        # 否则模型和用户会看到两个目录，误以为工具跑错地方。
        return os.path.abspath(cwd)

    def _env(self, s):
        env = {}
        for k, v in os.environ.items():
            if SECRET_KEY_RE.search(k):
                continue
            env[k] = v
        env["HOME"] = s["dir"]
        env["TMPDIR"] = s["dir"]
        env["TEMP"] = s["dir"]
        env["TMP"] = s["dir"]
        env["LANG"] = "C.UTF-8"
        env["LC_ALL"] = "C.UTF-8"
        env["TERM"] = "dumb"
        env["NEWERA_AI_TERM"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        return env

    def run(self, params):
        cmd = str(params.get("command") or "").strip()
        if not cmd:
            return {"ok": False, "error": "command 不能为空"}
        if len(cmd) > 1000000:
            return {"ok": False, "error": "命令过长（最多 1000000 字符）"}
        if BLOCK_RE and BLOCK_RE.search(cmd):
            return {"ok": False, "error": "命令包含被禁止的敏感/危险操作（密钥、SSH、磁盘、关机等）"}
        sid = str(params.get("session_id") or "")
        with self.lock:
            if sid:
                s = self.sessions.get(sid)
                if not s:
                    return {"ok": False, "error": "终端会话不存在或已过期，请重新执行（不传 session_id）"}
            else:
                sid, s = self._new()
            try:
                cwd = self._resolve_cwd(s, params.get("cwd"))
            except Exception as e:
                return {"ok": False, "error": str(e), "session_id": sid}
            s["last"] = time.time()

        shell = str(params.get("shell") or "").lower()
        timeout = int(min(max(float(params.get("timeout") or 30), 3), 900))
        background = bool(params.get("background")) and self.os_name != "windows"
        if self.os_name == "windows":
            if shell == "powershell":
                argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; " + cmd]
                shell_name = "powershell"
            else:
                argv = ["cmd.exe", "/d", "/s", "/c", "chcp 65001 >nul & " + cmd]
                shell_name = "cmd"
        else:
            if shell in ("cmd", "powershell"):
                return {"ok": False, "error": "Linux 工具机不支持 %s，请使用 bash" % shell, "session_id": sid}
            argv = ["/bin/bash", "-lc", cmd]
            shell_name = "bash"

        env = self._env(s)
        env["PWD"] = cwd
        env["OLDPWD"] = cwd
        started = time.time()
        if background:
            # 启动网站/服务/长期进程：立刻 detach，工具只等 1 秒确认进程没崩。
            log_dir = "/root/nesbuild" if os.path.isdir("/root/nesbuild") else s["dir"]
            try:
                os.makedirs(log_dir, exist_ok=True)
            except Exception:
                log_dir = s["dir"]
            log_path = os.path.join(log_dir, "nesbg-%s.log" % sid)
            try:
                log_f = open(log_path, "ab", buffering=0)
                p = subprocess.Popen(argv, cwd=cwd, env=env,
                                     stdin=subprocess.DEVNULL, stdout=log_f,
                                     stderr=subprocess.STDOUT, start_new_session=True,
                                     close_fds=True)
                log_f.close()
            except Exception as e:
                return {"ok": False, "error": "后台启动失败：%s" % str(e)[:300], "session_id": sid}
            s["cwd"] = cwd
            s["last"] = time.time()
            time.sleep(1.2)
            rc = p.poll()
            if rc is not None and rc != 0:
                try:
                    tail = open(log_path, encoding="utf-8", errors="replace").read()[-3000:]
                except Exception:
                    tail = ""
                return {"ok": False, "action": "terminal_exec", "session_id": sid,
                        "exit_code": rc, "stdout": tail, "stderr": "",
                        "output": "后台进程启动失败（exit %s）\n%s" % (rc, tail),
                        "cwd": cwd, "shell": shell_name, "background": True,
                        "log_path": log_path, "elapsed": round(time.time() - started, 2)}
            if rc == 0:
                # 命令自己带了 & / nohup：bash 已退出，但后台子进程可能还在，按成功返回。
                try:
                    tail = open(log_path, encoding="utf-8", errors="replace").read()[-1500:]
                except Exception:
                    tail = ""
                return {"ok": True, "action": "terminal_exec", "session_id": sid,
                        "exit_code": 0, "stdout": tail, "stderr": "",
                        "output": "后台命令已提交（shell 已退出），日志：%s" % log_path,
                        "cwd": cwd, "shell": shell_name, "background": True,
                        "log_path": log_path, "elapsed": round(time.time() - started, 2)}
            return {"ok": True, "action": "terminal_exec", "session_id": sid,
                    "exit_code": 0, "stdout": "", "stderr": "",
                    "output": "已在后台启动（pid %s），日志：%s" % (p.pid, log_path),
                    "cwd": cwd, "shell": shell_name, "background": True,
                    "pid": p.pid, "log_path": log_path,
                    "elapsed": round(time.time() - started, 2)}
        try:
            p = subprocess.run(argv, cwd=cwd, env=env, capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=timeout)
            exit_code = p.returncode
            stdout = p.stdout or ""
            stderr = p.stderr or ""
        except subprocess.TimeoutExpired as e:
            exit_code = -1
            stdout = (e.stdout or "") if isinstance(e.stdout, str) else ""
            stderr = "命令执行超时（%d 秒）" % timeout
        except Exception as e:
            return {"ok": False, "error": "命令启动失败：%s" % str(e)[:300], "session_id": sid}

        elapsed = round(time.time() - started, 2)
        s["cwd"] = cwd
        s["last"] = time.time()
        truncated = False
        if len(stdout) > 200000:
            stdout = stdout[:200000] + "\n…(stdout 已截断)"
            truncated = True
        if len(stderr) > 4000:
            stderr = stderr[:4000] + "\n…(stderr 已截断)"
            truncated = True
        output = stdout
        if stderr.strip():
            output += ("\n[stderr]\n" if output else "") + stderr
        if not output.strip():
            output = "（无输出）"
        return {
            "ok": True, "action": "terminal_exec", "session_id": sid,
            "exit_code": exit_code, "stdout": stdout, "stderr": stderr,
            "output": output, "cwd": cwd, "shell": shell_name,
            "elapsed": elapsed, "truncated": truncated, "sessions": self.count(),
        }


# ---------------------------------------------------------------- desktop apps
def _trim_uniform_border(img, tol=12, max_ratio=0.25):
    """自动裁掉四周纯色边框（如虚拟显示器的黑边/白边）。"""
    try:
        w, h = img.size
        px = img.load()
        corners = [px[0, 0], px[w - 1, 0], px[0, h - 1], px[w - 1, h - 1]]
        bg = corners[0]
        if any(abs(c[0] - bg[0]) + abs(c[1] - bg[1]) + abs(c[2] - bg[2]) > tol * 3 for c in corners):
            return img

        def row_bg(y):
            step = max(1, w // 60)
            for x in range(0, w, step):
                c = px[x, y]
                if abs(c[0] - bg[0]) + abs(c[1] - bg[1]) + abs(c[2] - bg[2]) > tol * 3:
                    return False
            return True

        def col_bg(x):
            step = max(1, h // 60)
            for y in range(0, h, step):
                c = px[x, y]
                if abs(c[0] - bg[0]) + abs(c[1] - bg[1]) + abs(c[2] - bg[2]) > tol * 3:
                    return False
            return True

        top = 0
        while top < h * max_ratio and row_bg(top):
            top += 1
        bottom = h - 1
        while bottom > h * (1 - max_ratio) and row_bg(bottom):
            bottom -= 1
        left = 0
        while left < w * max_ratio and col_bg(left):
            left += 1
        right = w - 1
        while right > w * (1 - max_ratio) and col_bg(right):
            right -= 1
        if right - left < 40 or bottom - top < 40:
            return img
        return img.crop((left, top, right + 1, bottom + 1))
    except Exception:
        return img


class DesktopOps:
    """在虚拟显示器上启动桌面应用，截图并做简单鼠标/键盘操作。"""
    def __init__(self, os_name):
        self.os_name = os_name
        self.sessions = {}
        self.lock = threading.RLock()
        self._pg = None
        self._clip = None
        self._solo = None
        try:
            self._enable_dpi()
        except Exception:
            pass

    def count(self):
        with self.lock:
            return len(self.sessions)

    def _load(self):
        if self._pg is None:
            if self.os_name != "windows":
                auth = os.path.expanduser("~/.Xauthority")
                try:
                    if not os.path.exists(auth):
                        open(auth, "a").close()
                    os.environ.setdefault("XAUTHORITY", auth)
                except Exception:
                    pass
            import pyautogui
            pyautogui.FAILSAFE = False
            self._pg = pyautogui
        return self._pg

    def _clipboard(self):
        if self._clip is None:
            import pyperclip
            self._clip = pyperclip
        return self._clip

    def _hide_agent_windows(self):
        if self.os_name != "windows":
            return
        try:
            import pygetwindow as gw
            for w in gw.getAllWindows():
                try:
                    t = (w.title or "").lower()
                    if any(x in t for x in ("hosted-compute-agent", "hostedcomputeagent", "github")):
                        w.minimize()
                except Exception:
                    pass
        except Exception:
            pass

    def _env_display(self):
        env = dict(os.environ)
        if self.os_name != "windows":
            env.setdefault("DISPLAY", ":99")
            auth = os.path.expanduser("~/.Xauthority")
            try:
                if not os.path.exists(auth):
                    open(auth, "a").close()
            except Exception:
                pass
            env.setdefault("XAUTHORITY", auth)
        return env

    def _active_window(self):
        if self.os_name == "windows":
            try:
                import pygetwindow as gw
                w = gw.getActiveWindow()
                if w and w.title and w.width > 20 and w.height > 20:
                    return {"title": w.title, "x": int(w.left), "y": int(w.top),
                            "w": int(w.width), "h": int(w.height)}
            except Exception:
                pass
            return None
        try:
            env = self._env_display()
            wid = subprocess.run(["xdotool", "getactivewindow"], capture_output=True, text=True,
                                 timeout=5, env=env).stdout.strip()
            if not wid:
                return None
            name = subprocess.run(["xdotool", "getwindowname", wid], capture_output=True, text=True,
                                  timeout=5, env=env).stdout.strip()
            geom = subprocess.run(["xdotool", "getwindowgeometry", "--shell", wid],
                                  capture_output=True, text=True, timeout=5, env=env).stdout
            vals = {}
            for line in geom.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    vals[k.strip()] = v.strip()
            x, y = int(vals.get("X", 0)), int(vals.get("Y", 0))
            w, h = int(vals.get("WIDTH", 0)), int(vals.get("HEIGHT", 0))
            if w > 20 and h > 20:
                return {"id": wid, "title": name, "x": x, "y": y, "w": w, "h": h}
        except Exception:
            pass
        return None

    @staticmethod
    def _png_size(data):
        if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
            return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        return 0, 0

    def _capture_file(self, cmd_factory, win):
        path = os.path.join(tempfile.gettempdir(), "desk_%s.png" % uuid.uuid4().hex[:8])
        try:
            subprocess.run(cmd_factory(path), check=True, timeout=15, env=self._env_display(),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if not os.path.exists(path):
                return None
            data = open(path, "rb").read()
            try:
                os.remove(path)
            except Exception:
                pass
            w, h = self._png_size(data)
            if data:
                return base64.b64encode(data).decode("ascii"), (w or (win["w"] if win else 1920),
                                                               h or (win["h"] if win else 1080))
        except Exception:
            pass
        return None

    def _shot(self, win=None, crop=None, trim=False):
        try:
            shot = self._shot_raw(win)
        except Exception:
            shot = None
        if not shot and self.os_name == "windows" and win and win.get("hwnd"):
            shot = self._print_window(win["hwnd"])
        try:
            data, size = shot if isinstance(shot, tuple) else (shot, None)
            if not data:
                return shot
            if isinstance(crop, dict) or trim:
                from io import BytesIO
                from PIL import Image
                img = Image.open(BytesIO(base64.b64decode(data))).convert("RGB")
                if isinstance(crop, dict):
                    l = int(float(crop.get("left") or crop.get("x") or 0))
                    t = int(float(crop.get("top") or crop.get("y") or 0))
                    r = int(float(crop.get("right") or 0))
                    b = int(float(crop.get("bottom") or 0))
                    w = int(float(crop.get("w") or crop.get("width") or 0))
                    h = int(float(crop.get("h") or crop.get("height") or 0))
                    box = (max(0, l), max(0, t),
                           img.width - max(0, r) if r else (l + w if w else img.width),
                           img.height - max(0, b) if b else (t + h if h else img.height))
                    if box[2] > box[0] and box[3] > box[1]:
                        img = img.crop(box)
                if trim:
                    img = _trim_uniform_border(img)
                buf = BytesIO()
                img.save(buf, format="PNG")
                return base64.b64encode(buf.getvalue()).decode("ascii"), img.size
        except Exception as e:
            print("[shot-crop] %s" % str(e)[:120], flush=True)
        return shot

    def _shot_raw(self, win=None):
        if self.os_name != "windows":
            self._load()
            if win and win.get("id"):
                out = self._capture_file(lambda p: ["import", "-window", win["id"], p], win)
                if out:
                    return out
                out = self._capture_file(lambda p: ["scrot", "-u", "-o", p], win)
                if out:
                    return out
            out = self._capture_file(lambda p: ["scrot", "-o", p], None)
            if out:
                return out
        if win and win.get("hwnd"):
            shot = self._print_window(win["hwnd"])
            if shot:
                return shot
        self._hide_agent_windows()
        pg = self._load()
        from io import BytesIO
        if win:
            try:
                img = pg.screenshot(region=(win["x"], win["y"], win["w"], win["h"]))
                buf = BytesIO()
                img.save(buf, format="PNG")
                return base64.b64encode(buf.getvalue()).decode("ascii"), img.size
            except Exception:
                pass
        img = pg.screenshot()
        buf = BytesIO()
        img.save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode("ascii"), img.size

    def _get_window(self, sid):
        with self.lock:
            s = self.sessions.get(sid or "")
            return (s or {}).get("window")

    def _title_matches(self, app, title):
        low = (title or "").lower()
        return (app in low
                or (app in ("notepad", "text") and ("notepad" in low or "mousepad" in low or "gedit" in low or "text editor" in low))
                or (app in ("calculator", "calc") and ("calc" in low or "galculator" in low))
                or (app in ("files", "explorer") and ("file" in low or "explorer" in low or "pcmanfm" in low or "nautilus" in low))
                or (app == "writer" and ("writer" in low or "word" in low))
                or (app == "paint" and "paint" in low)
                or (app == "chrome" and ("chrome" in low or "chromium" in low)))

    def _windows(self):
        bad = ("hosted-compute-agent", "hostedcomputeagent", "github", "system properties", "program manager")
        if self.os_name == "windows":
            titles = []
            try:
                import pygetwindow as gw
                titles = [w.title for w in gw.getAllWindows() if w.title and not any(b in (w.title or "").lower() for b in bad)]
            except Exception:
                titles = []
            if titles:
                return titles
            # pygetwindow 在某些会话里枚举不到窗口，退回 Win32 EnumWindows
            try:
                return [w["title"] for w in self._enum_windows()
                        if w.get("title") and not any(b in w["title"].lower() for b in bad)]
            except Exception:
                return []
        try:
            out = subprocess.run(["wmctrl", "-l"], capture_output=True, text=True, timeout=5).stdout
            titles = []
            for line in out.splitlines():
                parts = line.split(None, 3)
                if len(parts) >= 4:
                    titles.append(parts[3])
            return [t for t in titles if not any(b in t.lower() for b in bad)]
        except Exception:
            return []

    def _focus(self, title):
        if not title:
            return
        if self.os_name == "windows":
            try:
                import pygetwindow as gw
                for w in gw.getWindowsWithTitle(title):
                    try:
                        w.activate()
                        time.sleep(0.4)
                        break
                    except Exception:
                        pass
            except Exception:
                pass
        else:
            try:
                subprocess.run(["xdotool", "search", "--onlyvisible", "--name", title, "windowactivate"],
                               capture_output=True, timeout=5)
            except Exception:
                pass

    def _ocr_elements(self, b64):
        if not b64:
            return []
        tesseract = shutil.which("tesseract")
        if not tesseract and os.name == "nt":
            for p in (r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                      r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"):
                if os.path.exists(p):
                    tesseract = p
                    break
        if not tesseract:
            return []
        path = os.path.join(tempfile.gettempdir(), "ocr_%s.png" % uuid.uuid4().hex[:8])
        scale = 1
        try:
            raw = base64.b64decode(b64)
            try:
                from PIL import Image
                import io
                img = Image.open(io.BytesIO(raw))
                scale = 3
                img = img.resize((max(1, img.width * scale), max(1, img.height * scale)), Image.LANCZOS)
                if img.mode not in ("RGB", "L"):
                    img = img.convert("L")
                img.save(path, format="PNG")
            except Exception:
                with open(path, "wb") as f:
                    f.write(raw)
                scale = 1
            out = subprocess.run([tesseract, path, "stdout", "--psm", "6", "tsv"],
                                 capture_output=True, text=True, timeout=25).stdout
            els = []
            for line in out.splitlines()[1:]:
                parts = line.split("\t")
                if len(parts) < 12:
                    continue
                try:
                    conf = float(parts[10])
                    left = int(float(parts[6])) // scale
                    top = int(float(parts[7])) // scale
                    w = max(1, int(float(parts[8])) // scale)
                    h = max(1, int(float(parts[9])) // scale)
                except Exception:
                    continue
                text = (parts[11] or "").strip()
                if conf < 25 or not text or len(text) > 40:
                    continue
                els.append({"text": text, "x": left, "y": top, "w": w, "h": h,
                            "cx": left + w // 2, "cy": top + h // 2, "conf": int(conf)})
            seen = set()
            outels = []
            for e in sorted(els, key=lambda e: (e["y"], e["x"])):
                key = (e["text"], e["cx"] // 10, e["cy"] // 10)
                if key in seen:
                    continue
                seen.add(key)
                outels.append(e)
            return outels[:40]
        except Exception:
            return []
        finally:
            try:
                os.remove(path)
            except Exception:
                pass

    def _result(self, action, sid, shot, extra=None, win=None):
        if not shot or not isinstance(shot, tuple) or not shot[0]:
            shot = ("", (0, 0))
        out = {"ok": True, "action": action, "session_id": sid,
               "screenshot_b64": shot[0], "screen": [shot[1][0], shot[1][1]],
               "windows": self._windows()[:20], "sessions": self.count()}
        if win:
            out["window_title"] = win.get("title", "")
        try:
            elements = self._ocr_elements(shot[0])
            if elements:
                out["elements"] = elements
        except Exception:
            pass
        if not shot[0]:
            out["screenshot_error"] = "这一屏没抓到图（远程桌面断开、锁屏或窗口最小化时会这样）"
        if extra:
            out.update(extra)
        return out

    # ---------------------------------------------------------------- 原生窗口能力
    def _enable_dpi(self):
        """让进程按物理像素工作，截图坐标与鼠标坐标一致（高分屏下不点偏）。"""
        if self.os_name != "windows" or getattr(self, "_dpi_ok", False):
            return
        self._dpi_ok = True
        try:
            import ctypes
            try:
                ctypes.windll.user32.SetProcessDpiAwarenessContext(-4)        # PER_MONITOR_AWARE_V2
            except Exception:
                try:
                    ctypes.windll.shcore.SetProcessDpiAwareness(2)
                except Exception:
                    ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

    def _w32(self):
        """声明 Win32 句柄类型（64 位下不写 restype 会把句柄截断，导致点击/截图全失败）。"""
        import ctypes
        from ctypes import wintypes
        if getattr(self, "_w32_ok", False):
            return ctypes.windll.user32, ctypes.windll.gdi32
        U = ctypes.windll.user32
        G = ctypes.windll.gdi32
        V = ctypes.c_void_p
        U.GetForegroundWindow.restype = V
        U.FindWindowW.restype = V
        U.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        U.GetWindowDC.restype = V
        U.GetWindowDC.argtypes = [V]
        U.ReleaseDC.argtypes = [V, V]
        U.PrintWindow.argtypes = [V, V, wintypes.UINT]
        U.PrintWindow.restype = wintypes.BOOL
        U.SetForegroundWindow.argtypes = [V]
        U.SetForegroundWindow.restype = wintypes.BOOL
        U.BringWindowToTop.argtypes = [V]
        U.ShowWindow.argtypes = [V, ctypes.c_int]
        U.IsIconic.argtypes = [V]
        U.IsWindowVisible.argtypes = [V]
        U.GetWindowRect.argtypes = [V, ctypes.POINTER(wintypes.RECT)]
        U.GetWindowTextW.argtypes = [V, wintypes.LPWSTR, ctypes.c_int]
        U.GetClassNameW.argtypes = [V, wintypes.LPWSTR, ctypes.c_int]
        U.GetWindowThreadProcessId.argtypes = [V, ctypes.POINTER(wintypes.DWORD)]
        U.GetWindowThreadProcessId.restype = wintypes.DWORD
        U.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        U.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        U.mouse_event.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
        G.CreateCompatibleDC.restype = V
        G.CreateCompatibleDC.argtypes = [V]
        G.CreateCompatibleBitmap.restype = V
        G.CreateCompatibleBitmap.argtypes = [V, ctypes.c_int, ctypes.c_int]
        G.SelectObject.restype = V
        G.SelectObject.argtypes = [V, V]
        G.GetDIBits.argtypes = [V, V, wintypes.UINT, wintypes.UINT, V, ctypes.c_void_p, wintypes.UINT]
        G.DeleteObject.argtypes = [V]
        G.DeleteDC.argtypes = [V]
        self._w32_ok = True
        return U, G

    def _enum_windows(self):
        """枚举可见顶层窗口：[{hwnd, title, cls, x, y, w, h, min}]"""
        import ctypes
        from ctypes import wintypes
        U, _ = self._w32()
        out = []
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, ctypes.c_void_p, ctypes.c_void_p)

        def _cb(hwnd, _lparam):
            try:
                h = int(hwnd or 0)
                if not h or not U.IsWindowVisible(h):
                    return True
                buf = ctypes.create_unicode_buffer(512)
                U.GetWindowTextW(h, buf, 512)
                title = buf.value or ""
                cbuf = ctypes.create_unicode_buffer(256)
                U.GetClassNameW(h, cbuf, 256)
                cls = cbuf.value or ""
                if not title or cls in ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
                    return True
                rect = wintypes.RECT()
                U.GetWindowRect(h, ctypes.byref(rect))
                w = rect.right - rect.left
                hh = rect.bottom - rect.top
                if w < 40 or hh < 30:
                    return True
                out.append({"hwnd": h, "title": title, "cls": cls,
                            "x": rect.left, "y": rect.top, "w": w, "h": hh,
                            "min": bool(U.IsIconic(h))})
            except Exception:
                pass
            return True

        try:
            U.EnumWindows(WNDENUMPROC(_cb), 0)
        except Exception:
            pass
        return out

    def _find_hwnd(self, title=None, hwnd=None):
        try:
            if hwnd:
                return int(hwnd)
        except Exception:
            pass
        t = (str(title or "")).strip().lower()
        if not t or self.os_name != "windows":
            return 0
        wins = self._enum_windows()
        for w in wins:
            if t == (w["title"] or "").strip().lower():
                return w["hwnd"]
        for w in wins:
            if t in (w["title"] or "").lower():
                return w["hwnd"]
        return 0

    def _win_rect(self, hwnd):
        import ctypes
        from ctypes import wintypes
        try:
            h = int(hwnd or 0)
        except Exception:
            return None
        if not h:
            return None
        U, _ = self._w32()
        try:
            rect = wintypes.RECT()
            U.GetWindowRect(h, ctypes.byref(rect))
            buf = ctypes.create_unicode_buffer(512)
            U.GetWindowTextW(h, buf, 512)
            return {"hwnd": h, "title": buf.value or "",
                    "x": rect.left, "y": rect.top,
                    "w": max(1, rect.right - rect.left), "h": max(1, rect.bottom - rect.top)}
        except Exception:
            return None

    def _front(self, hwnd):
        """把窗口真正切到前台（含最小化恢复）。"""
        import ctypes
        try:
            h = int(hwnd or 0)
        except Exception:
            return False
        if not h:
            return False
        U, _ = self._w32()
        try:
            self._enable_dpi()
            if U.IsIconic(h):
                U.ShowWindow(h, 9)      # SW_RESTORE
                time.sleep(0.25)
            if int(U.GetForegroundWindow() or 0) == h:
                return True
            ok = False
            try:
                fg = int(U.GetForegroundWindow() or 0)
                tid_fg = U.GetWindowThreadProcessId(fg, None)
                tid_me = ctypes.windll.kernel32.GetCurrentThreadId()
                U.AttachThreadInput(tid_me, tid_fg, True)
                U.BringWindowToTop(h)
                ok = bool(U.SetForegroundWindow(h))
                U.AttachThreadInput(tid_me, tid_fg, False)
            except Exception:
                ok = bool(U.SetForegroundWindow(h))
            time.sleep(0.25)
            return bool(ok) or int(U.GetForegroundWindow() or 0) == h
        except Exception:
            return False

    def _print_window(self, hwnd):
        """只截这一个窗口（PrintWindow，被遮挡也能截到），返回 (b64, (w,h))。"""
        import ctypes
        from ctypes import wintypes
        from io import BytesIO
        try:
            from PIL import Image
        except Exception:
            return None
        try:
            h = int(hwnd or 0)
        except Exception:
            return None
        if not h:
            return None
        self._enable_dpi()
        U, G = self._w32()
        hdc = mdc = bmp = None
        try:
            rect = wintypes.RECT()
            U.GetWindowRect(h, ctypes.byref(rect))
            w = max(1, rect.right - rect.left)
            hh = max(1, rect.bottom - rect.top)
            if w > 8000 or hh > 8000:
                return None

            class BITMAPINFOHEADER(ctypes.Structure):
                _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                            ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                            ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                            ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                            ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                            ("biClrImportant", wintypes.DWORD)]

            class BITMAPINFO(ctypes.Structure):
                _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]

            hdc = U.GetWindowDC(h)
            mdc = G.CreateCompatibleDC(hdc)
            bmp = G.CreateCompatibleBitmap(hdc, w, hh)
            if not hdc or not mdc or not bmp:
                return None
            G.SelectObject(mdc, bmp)
            printed = U.PrintWindow(h, mdc, 2)   # PW_RENDERFULLCONTENT
            bi = BITMAPINFO()
            bi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bi.bmiHeader.biWidth = w
            bi.bmiHeader.biHeight = -hh
            bi.bmiHeader.biPlanes = 1
            bi.bmiHeader.biBitCount = 32
            bi.bmiHeader.biCompression = 0
            buf = ctypes.create_string_buffer(w * hh * 4)
            got = G.GetDIBits(mdc, bmp, 0, hh, ctypes.cast(buf, ctypes.c_void_p),
                              ctypes.byref(bi), 0)
            if not printed or not got:
                return None
            img = Image.frombuffer("RGB", (w, hh), buf, "raw", "BGRX", 0, 1)
            if not img.getbbox():
                return None
            b = BytesIO()
            img.save(b, format="PNG")
            return base64.b64encode(b.getvalue()).decode("ascii"), img.size
        except Exception:
            return None
        finally:
            try:
                if bmp:
                    G.DeleteObject(bmp)
                if mdc:
                    G.DeleteDC(mdc)
                if hdc:
                    U.ReleaseDC(h, hdc)
            except Exception:
                pass

    def _click_abs(self, x, y, double=False, button="left"):
        U, _ = self._w32()
        try:
            U.SetCursorPos(int(x), int(y))
            time.sleep(0.12)
            down = 0x0002 if button == "left" else 0x0008
            up = 0x0004 if button == "left" else 0x0010
            U.mouse_event(down, 0, 0, 0, None)
            U.mouse_event(up, 0, 0, 0, None)
            if double:
                time.sleep(0.09)
                U.mouse_event(down, 0, 0, 0, None)
                U.mouse_event(up, 0, 0, 0, None)
            return True
        except Exception:
            return False

    def _uia(self):
        if getattr(self, "_uia_tried", False):
            return getattr(self, "_uia_obj", None)
        self._uia_tried = True
        self._uia_obj = None
        if self.os_name != "windows":
            return None
        try:
            import comtypes.client
            comtypes.client.GetModule("UIAutomationCore.dll")
            from comtypes.gen.UIAutomationClient import CUIAutomation, IUIAutomation
            self._uia_obj = comtypes.client.CreateObject(CUIAutomation, interface=IUIAutomation)
        except Exception:
            self._uia_obj = None
        return self._uia_obj

    def _uia_scan(self, hwnd, limit=80):
        """用 UI Automation 读出窗口里可点的控件（名称+位置），不依赖 OCR 和脚本。"""
        uia = self._uia()
        try:
            h = int(hwnd or 0)
        except Exception:
            return []
        if not uia or not h:
            return []
        try:
            from comtypes.gen import UIAutomationClient as UIA
            root = uia.ElementFromHandle(h)
            if not root:
                return []
            nodes = root.FindAll(UIA.TreeScope_Descendants, uia.CreateTrueCondition())
            if not nodes:
                return []
            out = []
            n = min(int(nodes.Length or 0), 500)
            for i in range(n):
                try:
                    el = nodes.GetElement(i)
                    if not el:
                        continue
                    name = (el.CurrentName or "").strip()
                    if not name or len(name) > 60:
                        continue
                    r = el.CurrentBoundingRectangle
                    w = int(r.right - r.left)
                    hh = int(r.bottom - r.top)
                    if w < 6 or hh < 6:
                        continue
                    out.append({"text": name, "type": int(el.CurrentControlType),
                                "x": int(r.left), "y": int(r.top), "w": w, "h": hh,
                                "cx": int(r.left + w / 2), "cy": int(r.top + hh / 2)})
                    if len(out) >= limit:
                        break
                except Exception:
                    continue
            return out
        except Exception:
            return []

    def _uia_click(self, hwnd, text):
        uia = self._uia()
        try:
            h = int(hwnd or 0)
        except Exception:
            return False
        want = (text or "").strip().lower()
        if not uia or not h or not want:
            return False
        try:
            from comtypes.gen import UIAutomationClient as UIA
            root = uia.ElementFromHandle(h)
            if not root:
                return False
            nodes = root.FindAll(UIA.TreeScope_Descendants, uia.CreateTrueCondition())
            best = None
            n = min(int(nodes.Length or 0), 800)
            for i in range(n):
                try:
                    el = nodes.GetElement(i)
                    name = (el.CurrentName or "").strip()
                    if not name:
                        continue
                    low = name.lower()
                    if want == low:
                        score = 0
                    elif want in low:
                        score = 1
                    elif low in want:
                        score = 2
                    else:
                        continue
                    r = el.CurrentBoundingRectangle
                    w = int(r.right - r.left)
                    hh = int(r.bottom - r.top)
                    if w < 4 or hh < 4:
                        continue
                    cand = (score, len(name), int(r.left + w / 2), int(r.top + hh / 2), name)
                    if best is None or cand[:3] < best[:3]:
                        best = cand
                except Exception:
                    continue
            if not best:
                return False
            self._click_abs(best[2], best[3])
            return True
        except Exception:
            return False

    def _solo_hide_others(self, hwnd):
        """沉浸显示：最小化其它窗口，藏掉任务栏。"""
        if self.os_name != "windows":
            return {}
        U, _ = self._w32()
        try:
            keep = int(hwnd or 0)
        except Exception:
            keep = 0
        hidden = []
        for w in self._enum_windows():
            if w["hwnd"] == keep:
                continue
            low = w["title"].lower()
            if any(x in low for x in ("hosted-compute-agent", "hostedcomputeagent")):
                continue
            try:
                if not w["min"]:
                    U.ShowWindow(w["hwnd"], 6)   # SW_MINIMIZE
                    hidden.append(w["hwnd"])
            except Exception:
                pass
        tray = []
        for cls in ("Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
            try:
                th = U.FindWindowW(cls, None)
                if th:
                    U.ShowWindow(int(th), 0)     # SW_HIDE
                    tray.append(int(th))
            except Exception:
                pass
        self._solo = {"hidden": hidden, "tray": tray}
        return {"minimized": len(hidden), "taskbar_hidden": len(tray)}

    def _solo_restore(self):
        if self.os_name != "windows":
            return {}
        st = getattr(self, "_solo", None)
        if not st:
            return {"restored": 0}
        U, _ = self._w32()
        n = 0
        for h in st.get("hidden", []):
            try:
                U.ShowWindow(h, 4)   # SW_SHOWNOACTIVATE
                n += 1
            except Exception:
                pass
        for h in st.get("tray", []):
            try:
                U.ShowWindow(h, 5)   # SW_SHOW
            except Exception:
                pass
        self._solo = None
        return {"restored": n}

    def _target_win(self, params):
        """把 session_id / hwnd / title 统一解析成一个窗口，并把它切到前台。"""
        sid = params.get("session_id")
        win = self._get_window(sid)
        if self.os_name != "windows":
            return sid, (win or self._active_window())
        title = str(params.get("title") or "").strip()
        hwnd = params.get("hwnd")
        if title or hwnd:
            h = self._find_hwnd(title, hwnd)
            if h:
                self._front(h)
                win = self._win_rect(h) or win
                if sid:
                    with self.lock:
                        s = self.sessions.get(sid)
                        if s:
                            s["window"] = win
        if win and win.get("hwnd"):
            self._front(win["hwnd"])
            fresh = self._win_rect(win["hwnd"])
            if fresh:
                win = fresh
        if not win:
            aw = self._active_window()
            if aw:
                hwnd_a = self._find_hwnd(aw.get("title"))
                win = self._win_rect(hwnd_a) if hwnd_a else aw
        return sid, win

    def _uia_focused(self, hwnd):
        """读当前焦点控件（名称/类型/内容），用来判断刚才那一下有没有点进输入框。"""
        uia = self._uia()
        try:
            h = int(hwnd or 0)
        except Exception:
            return {}
        if not uia or not h:
            return {}
        info = {}
        try:
            from comtypes.gen import UIAutomationClient as UIA
            el = uia.GetFocusedElement()
            if not el:
                return {}
            r = el.CurrentBoundingRectangle
            wrect = self._win_rect(h) or {}
            if wrect and not (wrect["x"] - 8 <= r.left <= wrect["x"] + wrect["w"] + 8
                              and wrect["y"] - 8 <= r.top <= wrect["y"] + wrect["h"] + 8):
                return {}
            info = {"name": (el.CurrentName or "").strip(), "type": int(el.CurrentControlType),
                    "x": int(r.left), "y": int(r.top),
                    "w": int(r.right - r.left), "h": int(r.bottom - r.top), "value": ""}
            try:
                pat = el.GetCurrentPattern(UIA.UIA_ValuePatternId)
                vp = pat.QueryInterface(UIA.IUIAutomationValuePattern)
                info["value"] = (vp.CurrentValue or "")
                info["readonly"] = bool(vp.CurrentIsReadOnly)
            except Exception:
                pass
            # 50004 = Edit，50030 = Document（网页里的输入框常常是 Document/contenteditable）
            info["editable"] = info["type"] in (50004, 50030) and not info.get("readonly", False)
        except Exception:
            return info or {}
        return info

    def _uia_editable_candidates(self, hwnd, limit=4):
        """找窗口里最像“输入框”的控件（Edit / 可编辑 Document），按可信度排序返回中心点。"""
        uia = self._uia()
        try:
            h = int(hwnd or 0)
        except Exception:
            return []
        if not uia or not h:
            return []
        wrect = self._win_rect(h) or {}
        out = []
        try:
            from comtypes.gen import UIAutomationClient as UIA
            root = uia.ElementFromHandle(h)
            if not root:
                return []
            nodes = root.FindAll(UIA.TreeScope_Descendants, uia.CreateTrueCondition())
            n = min(int(nodes.Length or 0), 800)
            wwin = max(1, int(wrect.get("w") or 0))
            hwin = max(1, int(wrect.get("h") or 0))
            for i in range(n):
                try:
                    el = nodes.GetElement(i)
                    if not el:
                        continue
                    ct = int(el.CurrentControlType)
                    if ct not in (50004, 50030):
                        continue
                    r = el.CurrentBoundingRectangle
                    w = int(r.right - r.left)
                    hh = int(r.bottom - r.top)
                    if w < 120 or hh < 18 or hh > 420:
                        continue
                    if wwin and hwin and w > wwin * 0.96 and hh > hwin * 0.55:
                        continue          # 整个页面区域不算输入框
                    try:
                        if not el.CurrentIsKeyboardFocusable:
                            continue
                    except Exception:
                        pass
                    val = ""
                    editable = True
                    try:
                        pat = el.GetCurrentPattern(UIA.UIA_ValuePatternId)
                        vp = pat.QueryInterface(UIA.IUIAutomationValuePattern)
                        val = (vp.CurrentValue or "")
                        editable = not bool(vp.CurrentIsReadOnly)
                    except Exception:
                        if ct == 50030:
                            continue      # 纯文本区域，不当输入框
                    if not editable:
                        continue
                    name = (el.CurrentName or "").strip()
                    low = name.lower()
                    if any(k in low for k in ("地址", "address", "url", "网址")):
                        continue
                    score = 20_000_000 if ct == 50004 else 10_000_000
                    score += min(w, 1200) * 10
                    if hwin:
                        score += int((r.top - wrect.get("y", 0)) / hwin * 500)
                    if low in ("输入框", "消息输入框", "message", "chat input", "请输入", "发消息"):
                        score += 5_000_000
                    if val:
                        score -= min(len(val), 200) * 50      # 已经有字的通常是搜索/编辑区而非空输入框
                    out.append((score, int(r.left + w / 2), int(r.top + hh / 2)))
                except Exception:
                    continue
        except Exception:
            return []
        out.sort(key=lambda x: -x[0])
        return [(c[1], c[2]) for c in out[:limit]]

    def _uia_editable_rect(self, hwnd):
        pts = self._uia_editable_candidates(hwnd, 1)
        return pts[0] if pts else None

    def _paste_text(self, text):
        """贴文字：优先剪贴板粘贴（支持中文），失败退回逐字输入。"""
        if self.os_name == "windows":
            U, _ = self._w32()
            try:
                self._clipboard().copy(text)
                time.sleep(0.08)
                U.keybd_event(0x11, 0, 0, None)      # Ctrl down
                U.keybd_event(0x56, 0, 0, None)      # V down
                U.keybd_event(0x56, 0, 2, None)      # V up
                U.keybd_event(0x11, 0, 2, None)      # Ctrl up
                return True
            except Exception:
                pass
        try:
            pg = self._load()
            self._clipboard().copy(text)
            pg.hotkey("ctrl", "v")
            return True
        except Exception:
            try:
                self._load().write(text, interval=0.02)
                return True
            except Exception:
                return False

    def _press_enter(self):
        if self.os_name == "windows":
            U, _ = self._w32()
            try:
                U.keybd_event(0x0D, 0, 0, None)
                U.keybd_event(0x0D, 0, 2, None)
                return True
            except Exception:
                return False
        try:
            self._load().press("enter")
            return True
        except Exception:
            return False

    def send(self, params):
        """一次完成“点输入框 → 输入 → 回车”：给聊天框发消息用这个，不要连点。"""
        sid, win = self._target_win(params)
        hwnd = int((win or {}).get("hwnd") or 0) if self.os_name == "windows" else 0
        text = str(params.get("text") or "")
        submit = str(params.get("submit")).lower() not in ("false", "0", "no")
        into = str(params.get("into") or "").strip()
        info = {}
        if text == "" and not into:
            return {"ok": False, "error": "text 不能为空", "session_id": sid or ""}
        focused = self._uia_focused(hwnd) if hwnd else {}
        # 1) 先把输入框点一下，确保焦点真的在里面
        if hwnd and not into and not focused.get("editable"):
            self._front(hwnd)
            for pt in self._uia_editable_candidates(hwnd, 4):
                self._click_abs(pt[0], pt[1])
                time.sleep(0.25)
                if self._uia_focused(hwnd).get("editable"):
                    break
        # 2) 指定控件名就按文字点
        if hwnd and into:
            self._front(hwnd)
            self._uia_click(hwnd, into)
            time.sleep(0.3)
        typed = True
        if text:
            typed = self._paste_text(text)
            time.sleep(0.35)
        # 3) 读回来确认到底进去了没有：ok=确认进去了 / mismatch=没进去 / unknown=读不到值
        after = self._uia_focused(hwnd) if hwnd else {}
        cur = str(after.get("value") or "")
        check = "unknown"
        if not typed:
            check = "mismatch"
        elif after:
            if text and (text.strip() in cur or cur.strip().endswith(text.strip())):
                check = "ok"
            elif cur and text:
                check = "mismatch"
        # 4) 回车发送；发完窗口标题变了（浏览器跳转）也算成功证据
        sent = False
        before_title = (win or {}).get("title") or ""
        if submit and text:
            sent = self._press_enter()
            time.sleep(1.0)
            if hwnd:
                nw = self._win_rect(hwnd) or {}
                if nw.get("title") and before_title and nw.get("title") != before_title:
                    check = "ok"
                    win = nw
        extra = {"typed": text, "into": into, "value_after": cur[:200],
                 "submitted": bool(submit and sent), "focus": after.get("name") or "",
                 "check": check}
        res = self._result("desktop_send", sid, self._shot(win), extra, win=win)
        if check == "mismatch":
            res["ok"] = False
            res["error"] = ("文字没进到输入框：焦点在「%s」，输入框当前内容「%s」。"
                            "要打开网址直接用 browser_open；其他情况可以指定 into（输入框的名字）再试。"
                            % (after.get("name") or "未知控件", cur[:60]))
        return res

    def _find_browser_exe(self, prefer="chrome"):
        """找本机可用的浏览器 EXE：Chrome 优先，其次 Edge。"""
        la = os.environ.get("LOCALAPPDATA", "")
        cands = {
            "chrome": [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                       r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                       (os.path.join(la, r"Google\Chrome\Application\chrome.exe") if la else "")],
            "edge": [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                     r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"],
        }
        order = ["chrome", "edge"] if prefer != "edge" else ["edge", "chrome"]
        for name in order:
            for path in cands.get(name) or []:
                if path and os.path.exists(path):
                    return name, path
        return "", ""

    def browser_open(self, params):
        """用浏览器打开网址：一次调用完成，不用去点地址栏。"""
        import urllib.parse
        raw = str(params.get("url") or params.get("query") or "").strip()
        if not raw:
            return {"ok": False, "action": "browser_open", "error": "url 不能为空"}
        low = raw.lower()
        if low.startswith(("http://", "https://")):
            url = raw
        elif " " in raw or "." not in raw:
            url = "https://www.bing.com/search?q=" + urllib.parse.quote(raw)
        else:
            url = "https://" + raw
        prefer = str(params.get("browser") or "chrome").strip().lower()
        before = set()
        if self.os_name == "windows":
            try:
                before = set(w["hwnd"] for w in self._enum_windows())
            except Exception:
                before = set()
        name, exe = ("", "")
        if self.os_name == "windows":
            name, exe = self._find_browser_exe(prefer)
        try:
            if exe:
                subprocess.Popen([exe, url], close_fds=True)
            elif self.os_name == "windows":
                os.startfile(url)
                name = "default"
            else:
                subprocess.Popen(["xdg-open", url])
                name = "default"
        except Exception as e:
            return {"ok": False, "action": "browser_open", "error": "启动浏览器失败：" + str(e)[:200]}
        host = urllib.parse.urlparse(url).hostname or ""
        key = host.replace("www.", "").split(".")[0].lower() if host else ""
        hwnd = 0
        title = ""
        loaded = False
        deadline = time.time() + 8
        while self.os_name == "windows" and time.time() < deadline:
            time.sleep(0.5)
            try:
                wins = self._enum_windows()
            except Exception:
                wins = []
            pick = None
            for w in wins:
                t = (w.get("title") or "").lower()
                if not any(k in t for k in ("chrome", "edge")):
                    continue
                if w["hwnd"] not in before:
                    pick = w
                    break
                if key and key in t and "new tab" not in t:
                    pick = w
                    break
            if pick:
                hwnd = pick["hwnd"]
                title = pick["title"]
                if key and key in title.lower():
                    loaded = True
                    break
        win = self._win_rect(hwnd) if hwnd else None
        sid = "d_" + uuid.uuid4().hex[:12]
        if win:
            with self.lock:
                self.sessions[sid] = {"created": time.time(), "app": "browser", "window": win}
        extra = {"url": url, "browser": name or "浏览器", "window_title": title, "loaded": loaded}
        if not hwnd:
            extra["note"] = "已交给浏览器打开，但没等到窗口标题变化（页面可能还在加载）"
        return self._result("browser_open", sid if win else "", self._shot(win) if win else None, extra, win=win)

    def attach(self, params):
        """接管一个已经在运行的窗口（不用自己 launch），返回 session 与可点控件。"""
        if self.os_name != "windows":
            win = self._active_window()
            sid = "d_" + uuid.uuid4().hex[:12]
            with self.lock:
                self.sessions[sid] = {"created": time.time(), "app": "attach", "window": win}
            return self._result("desktop_attach", sid, self._shot(win), win=win)
        hwnd = self._find_hwnd(params.get("title"), params.get("hwnd"))
        if not hwnd:
            return {"ok": False, "error": "没找到这个窗口，先 desktop_windows 看当前窗口标题"}
        if params.get("solo"):
            self._solo_hide_others(hwnd)
        self._front(hwnd)
        win = self._win_rect(hwnd)
        sid = "d_" + uuid.uuid4().hex[:12]
        with self.lock:
            self.sessions[sid] = {"created": time.time(), "app": "attach", "window": win}
        shot = self._shot(win)
        els = self._uia_scan(hwnd)
        extra = {}
        if els:
            extra["elements"] = els
            extra["elements_text"] = "\n".join(
                "%d. %s（中心 %d,%d）" % (i, e["text"], e["cx"], e["cy"])
                for i, e in enumerate(els[:60]))
        return self._result("desktop_attach", sid, shot, extra, win=win)

    def click_text(self, params):
        """按文字点按钮：先 UI Automation，再 OCR 兜底。"""
        sid, win = self._target_win(params)
        hwnd = (win or {}).get("hwnd", 0)
        text = str(params.get("text") or "").strip()
        if not text:
            return {"ok": False, "error": "text 不能为空，例如“开始新对话”"}
        used = ""
        if self.os_name == "windows" and self._uia_click(hwnd, text):
            used = "uia"
        elif self.os_name == "windows" and hwnd:
            shot = self._shot(win)
            els = self._ocr_elements((shot or ("", None))[0]) if shot else []
            want = text.lower()
            hit = None
            for e in els:
                if want in (e.get("text") or "").lower():
                    hit = e
                    break
            if hit:
                self._front(hwnd)
                self._click_abs(hit["cx"], hit["cy"])
                used = "ocr"
        if not used:
            return {"ok": False, "session_id": sid or "",
                    "error": "没找到包含“%s”的可点控件，可以 desktop_attach 看控件清单再按坐标点" % text}
        time.sleep(0.7)
        if self.os_name == "windows" and hwnd:
            self._front(hwnd)
            win = self._win_rect(hwnd) or win
        extra = {"clicked": text, "via": used}
        f = self._uia_focused(int((win or {}).get("hwnd") or 0))
        if f:
            extra.update({"focus": f.get("name") or "", "focus_editable": bool(f.get("editable")),
                          "focus_value": str(f.get("value") or "")[:200]})
        return self._result("desktop_click_text", sid, self._shot(win), extra, win=win)

    def solo(self, params):
        """只显示一个窗口：其它窗口最小化、任务栏隐藏；off=true 恢复。"""
        off = str(params.get("off") or "").lower() in ("1", "true", "yes", "on")
        if off:
            info = self._solo_restore()
            return {"ok": True, "action": "desktop_solo",
                    "output": "已恢复桌面（还原 %d 个窗口）" % info.get("restored", 0)}
        sid, win = self._target_win(params)
        hwnd = (win or {}).get("hwnd")
        if self.os_name != "windows":
            return {"ok": False, "error": "单窗口显示只在 Windows 本机可用"}
        if not hwnd:
            return {"ok": False, "error": "先 desktop_attach 指定要显示的窗口"}
        info = self._solo_hide_others(hwnd)
        self._front(hwnd)
        win = self._win_rect(hwnd) or win
        return self._result("desktop_solo", sid, self._shot(win),
                            {"hidden_windows": info.get("minimized", 0),
                             "taskbar_hidden": info.get("taskbar_hidden", 0)}, win=win)

    def launch(self, params):
        """启动应用：默认后台（最小化、不抢焦点）；foreground=true 才切到前台。"""
        app = str(params.get("app") or "").strip().lower()
        path = str(params.get("path") or "").strip()
        args_str = str(params.get("args") or "").strip()
        cwd = str(params.get("cwd") or "").strip() or tempfile.gettempdir()
        fg_raw = str(params.get("mode") or "").strip().lower()
        foreground = bool(params.get("foreground")) or fg_raw in ("foreground", "front", "fg", "前台")
        if self.os_name == "windows":
            mapping = {
                "calculator": ["calc.exe"], "calc": ["calc.exe"],
                "notepad": ["notepad.exe"], "text": ["notepad.exe"],
                "files": ["explorer.exe"], "explorer": ["explorer.exe"],
                "paint": ["mspaint.exe"], "writer": ["wordpad.exe"],
                "chrome": ["chrome.exe"],
                "edge": ["msedge.exe"], "msedge": ["msedge.exe"],
            }
        else:
            mapping = {
                "calculator": ["galculator"], "calc": ["galculator"],
                "notepad": ["mousepad"], "text": ["mousepad"],
                "files": ["pcmanfm"], "explorer": ["pcmanfm"],
                "writer": ["libreoffice", "--writer"],
                "chrome": ["google-chrome", "--start-maximized"],
            }
        cmd = None
        if path and os.path.exists(path):
            cmd = [path]
        elif app in mapping:
            cmd = list(mapping[app])
        elif self.os_name == "windows" and app.endswith(".exe") and os.path.exists(app):
            cmd = [app]
        else:
            return {"ok": False, "error": "不支持的应用，可用：" + "、".join(sorted(set(mapping)))
                    + "；也可以传 path 指定 EXE 的完整路径", "sessions": self.count()}
        if args_str:
            try:
                import shlex
                cmd += [a.strip('"') for a in shlex.split(args_str, posix=False)]
            except Exception:
                cmd += args_str.split()
        env = dict(os.environ)
        if self.os_name != "windows":
            env.setdefault("DISPLAY", os.environ.get("DISPLAY", ":99"))
        popen_kw = dict(env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        cwd=cwd if os.path.isdir(cwd) else tempfile.gettempdir())
        if self.os_name == "windows" and not foreground:
            # 后台启动：窗口最小化出现，不激活、不抢焦点
            try:
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                si.wShowWindow = 7          # SW_SHOWMINNOACTIVE
                popen_kw["startupinfo"] = si
            except Exception:
                pass
        try:
            p = subprocess.Popen(cmd, **popen_kw)
        except Exception as e:
            return {"ok": False, "error": "应用启动失败：%s" % str(e)[:200], "sessions": self.count()}
        time.sleep(float(params.get("wait") or 2.5))
        win = None
        key = app or os.path.splitext(os.path.basename(path))[0].lower()
        if self.os_name == "windows":
            hwnd = 0
            deadline = time.time() + 3
            while time.time() < deadline and not hwnd:
                for w in self._enum_windows():
                    t = (w.get("title") or "")
                    if self._title_matches(key, t) or (key and key in t.lower()):
                        hwnd = w["hwnd"]
                        break
                if not hwnd:
                    time.sleep(0.4)
            if hwnd:
                if foreground:
                    self._front(hwnd)
                    time.sleep(0.3)
                else:
                    try:
                        U, _ = self._w32()
                        U.ShowWindow(hwnd, 7)   # 再确保一次最小化、不激活
                    except Exception:
                        pass
                win = self._win_rect(hwnd)
        else:
            titles = self._windows()
            for t in titles:
                if self._title_matches(key, t):
                    self._focus(t)
                    time.sleep(0.45)
                    win = self._active_window()
                    break
            if win is None:
                win = self._active_window()
        sid = "d_" + uuid.uuid4().hex[:12]
        with self.lock:
            self.sessions[sid] = {"created": time.time(), "app": key, "window": win}
        shot = self._shot(win) if (win and foreground) else None
        return self._result("desktop_launch", sid, shot,
                            {"app": key, "pid": p.pid, "foreground": bool(foreground)}, win=win)

    def screenshot(self, params):
        sid = params.get("session_id")
        win = self._get_window(sid)
        if not win and self.os_name == "windows":
            h = self._find_hwnd(params.get("title"), params.get("hwnd"))
            if h:
                win = self._win_rect(h)
        if not win:
            win = self._active_window()
        if win and params.get("solo"):
            self._solo_hide_others(win.get("hwnd"))
        if sid and win:
            with self.lock:
                s = self.sessions.get(sid)
                if s:
                    s["window"] = win
        shot = self._shot(win, crop=params.get("crop"), trim=bool(params.get("trim")))
        return self._result("desktop_screenshot", sid or "d_desktop", shot, win=win)

    def click(self, params):
        sid, win = self._target_win(params)
        x = float(params.get("x") or 0)
        y = float(params.get("y") or 0)
        if self.os_name == "windows" and win:
            self._click_abs(int(win["x"] + x), int(win["y"] + y))
            time.sleep(0.35)
            extra = {}
            f = self._uia_focused(int(win.get("hwnd") or 0))
            if f:
                extra = {"focus": f.get("name") or "", "focus_editable": bool(f.get("editable")),
                         "focus_value": str(f.get("value") or "")[:200],
                         "focus_x": f.get("x"), "focus_y": f.get("y")}
            return self._result("desktop_click", sid, self._shot(win), extra, win=win)
        if self.os_name != "windows" and win and win.get("id"):
            # X11 下用 xdotool 的窗口相对坐标点击，避免窗口边框/绝对坐标偏差
            env = self._env_display()
            try:
                subprocess.run(["xdotool", "windowactivate", win["id"]], env=env, timeout=5,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                subprocess.run(["xdotool", "mousemove", "--window", win["id"],
                                str(int(x)), str(int(y)), "click", "1"], env=env, timeout=5,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pg = self._load()
                pg.click((win["x"] if win else 0) + x, (win["y"] if win else 0) + y)
        else:
            pg = self._load()
            pg.click((win["x"] if win else 0) + x, (win["y"] if win else 0) + y)
        time.sleep(0.5)
        return self._result("desktop_click", sid, self._shot(win), win=win)


    def _abs(self, win, x, y):
        return (int((win or {}).get("x") or 0) + int(x), int((win or {}).get("y") or 0) + int(y))

    def drag(self, params):
        """应用内滑动/拖拽（滚动条、滑块、拖拽排序）。"""
        sid, win = self._target_win(params)
        pg = self._load()
        x1 = float(params.get("x") or 0); y1 = float(params.get("y") or 0)
        x2 = float(params.get("to_x") if params.get("to_x") is not None else x1 + 200)
        y2 = float(params.get("to_y") if params.get("to_y") is not None else y1)
        ax1, ay1 = self._abs(win, x1, y1)
        ax2, ay2 = self._abs(win, x2, y2)
        try:
            pg.moveTo(ax1, ay1, duration=0.15)
            pg.mouseDown()
            pg.moveTo(ax2, ay2, duration=float(params.get("duration") or 0.45))
            pg.mouseUp()
        except Exception as e:
            return {"ok": False, "action": "desktop_drag", "error": str(e)[:200]}
        time.sleep(0.4)
        return self._result("desktop_drag", sid, self._shot(win), win=win)

    def scroll(self, params):
        """应用内滚动滚轮（正数向上、负数向下）。"""
        sid, win = self._target_win(params)
        pg = self._load()
        clicks = int(params.get("clicks") or params.get("dy") or -5)
        if params.get("x") is not None:
            ax, ay = self._abs(win, params.get("x") or 0, params.get("y") or 0)
            pg.moveTo(ax, ay)
        pg.scroll(clicks)
        time.sleep(0.4)
        return self._result("desktop_scroll", sid, self._shot(win), win=win)

    def double_click(self, params):
        sid, win = self._target_win(params)
        if self.os_name == "windows" and win:
            self._click_abs(int(win["x"] + float(params.get("x") or 0)),
                            int(win["y"] + float(params.get("y") or 0)), double=True)
            time.sleep(0.45)
            return self._result("desktop_double_click", sid, self._shot(win), win=win)
        pg = self._load()
        ax, ay = self._abs(win, params.get("x") or 0, params.get("y") or 0)
        pg.doubleClick(ax, ay, interval=0.12)
        time.sleep(0.4)
        return self._result("desktop_double_click", sid, self._shot(win), win=win)

    def key_combo(self, params):
        """组合键，如 ctrl+c、ctrl+shift+t、alt+F4。"""
        sid, win = self._target_win(params)
        combo = str(params.get("combo") or params.get("key") or "").strip()
        if not combo:
            return {"ok": False, "error": "combo 不能为空，例如 ctrl+c"}
        keys = [k.strip().lower() for k in combo.replace(" ", "").split("+") if k.strip()]
        pg = self._load()
        pg.hotkey(*keys)
        time.sleep(0.4)
        return self._result("desktop_key_combo", sid, self._shot(win), {"combo": combo}, win=win)

    def type_text(self, params):
        sid, win = self._target_win(params)
        text = str(params.get("text") or "")
        if not text:
            return {"ok": False, "error": "text 不能为空", "sessions": self.count()}
        hwnd = int((win or {}).get("hwnd") or 0) if self.os_name == "windows" else 0
        into = str(params.get("into") or "").strip()
        if hwnd:
            if into:
                self._uia_click(hwnd, into)
                time.sleep(0.3)
            else:
                focused = self._uia_focused(hwnd)
                if not focused.get("editable"):
                    pt = self._uia_editable_rect(hwnd)
                    if pt:
                        self._front(hwnd)
                        self._click_abs(pt[0], pt[1])
                        time.sleep(0.25)
        pasted = False
        if self.os_name != "windows" and win and win.get("id"):
            env = self._env_display()
            try:
                self._clipboard().copy(text)
                subprocess.run(["xdotool", "windowactivate", win["id"]], env=env, timeout=5,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                subprocess.run(["xdotool", "key", "--clearmodifiers", "ctrl+v"], env=env, timeout=5,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if params.get("submit"):
                    subprocess.run(["xdotool", "key", "Return"], env=env, timeout=5,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                pasted = True
            except Exception:
                pasted = False
        if not pasted:
            pg = self._load()
            try:
                self._clipboard().copy(text)
                pg.hotkey("ctrl", "v")
            except Exception:
                pg.write(text, interval=0.02)
            if params.get("submit"):
                pg.press("enter")
        time.sleep(0.45)
        extra = {"typed": text}
        if hwnd:
            after = self._uia_focused(hwnd)
            cur = str(after.get("value") or "")
            check = "unknown"
            if after:
                if text.strip() in cur or cur.strip().endswith(text.strip()):
                    check = "ok"
                elif cur:
                    check = "mismatch"
            extra.update({"focus": after.get("name") or "", "value_after": cur[:200], "check": check})
            res = self._result("desktop_type", sid, self._shot(win), extra, win=win)
            if check == "mismatch":
                res["ok"] = False
                res["error"] = ("文字没输入成功：焦点在「%s」，输入框内容是「%s」。"
                                "先用 desktop_click_text 点准输入框，或改用 desktop_send。"
                                % (after.get("name") or "未知控件", cur[:60]))
            return res
        return self._result("desktop_type", sid, self._shot(win), extra, win=win)

    def key(self, params):
        sid, win = self._target_win(params)
        key = str(params.get("key") or "enter").strip()
        sent = False
        if self.os_name != "windows" and win and win.get("id"):
            env = self._env_display()
            try:
                subprocess.run(["xdotool", "windowactivate", win["id"]], env=env, timeout=5,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                subprocess.run(["xdotool", "key", "--clearmodifiers", key], env=env, timeout=5,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                sent = True
            except Exception:
                sent = False
        if not sent:
            self._load().press(key)
        time.sleep(0.4)
        return self._result("desktop_key", sid, self._shot(win), win=win)

    def windows_list(self, params):
        return {"ok": True, "action": "desktop_windows", "session_id": params.get("session_id"),
                "windows": self._windows()[:40], "sessions": self.count()}

    def focus(self, params):
        title = str(params.get("title") or "").strip()
        sid = params.get("session_id")
        hwnd = 0
        if self.os_name == "windows":
            hwnd = self._find_hwnd(title, params.get("hwnd"))
            if not hwnd and sid:
                hwnd = int((self._get_window(sid) or {}).get("hwnd") or 0)
            if hwnd:
                self._front(hwnd)
                time.sleep(0.3)
                win = self._win_rect(hwnd)
                if sid and win:
                    with self.lock:
                        s = self.sessions.get(sid)
                        if s:
                            s["window"] = win
                return self._result("desktop_focus", sid, self._shot(win),
                                    {"title": title, "hwnd": hwnd, "front": True}, win=win)
            return {"ok": False, "error": "没找到标题包含“%s”的窗口" % title, "session_id": sid or ""}
        self._focus(title)
        time.sleep(0.5)
        win = self._active_window()
        if sid and win:
            with self.lock:
                s = self.sessions.get(sid)
                if s:
                    s["window"] = win
        return self._result("desktop_focus", sid, self._shot(win), {"title": title}, win=win)

    def run(self, action, params):
        with self.lock:
            try:
                fn = {
                    "desktop_launch": self.launch, "desktop_screenshot": self.screenshot,
                    "desktop_click": self.click, "desktop_type": self.type_text,
                    "desktop_key": self.key, "desktop_windows": self.windows_list,
                    "desktop_focus": self.focus, "desktop_drag": self.drag,
                    "desktop_scroll": self.scroll, "desktop_double_click": self.double_click,
                    "desktop_key_combo": self.key_combo,
                    "desktop_attach": self.attach, "desktop_click_text": self.click_text,
                    "desktop_send": self.send, "browser_open": self.browser_open,
                    "desktop_solo": self.solo,
                }.get(action)
                if not fn:
                    return {"ok": False, "error": "不支持的应用工具动作: %s" % action, "sessions": self.count()}
                return fn(params)
            except Exception as e:
                return {"ok": False, "action": action, "error": str(e)[:400], "sessions": self.count()}


# ---------------------------------------------------------------- project files
PROJECT_SKIP_DIRS = {
    "node_modules", ".git", "__pycache__", ".venv", "venv", ".next", ".nuxt", ".cache",
    ".npm", ".yarn", ".pytest_cache", "site-packages", ".turbo", "bower_components",
    ".gradle", ".idea", ".vscode",
}
PROJECT_SKIP_EXT = (".bin", ".zip", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf",
                    ".woff", ".woff2", ".ttf", ".eot", ".mp3", ".mp4", ".mov", ".sqlite", ".db")


class ProjectOps:
    """工具机上的项目工作目录：每台机器保存一份任务工作副本。"""

    def __init__(self):
        self.root = os.path.abspath(os.path.join(tempfile.gettempdir(), "newera-projects"))
        try:
            os.makedirs(self.root, exist_ok=True)
        except Exception:
            pass
        self.lock = threading.RLock()

    def _safe_cid(self, cid):
        s = re.sub(r"[^A-Za-z0-9._-]", "-", str(cid or "task")).strip("-.")
        return (s or "task")[:60]

    def _dir(self, cid):
        d = os.path.join(self.root, self._safe_cid(cid))
        os.makedirs(d, exist_ok=True)
        return d

    def dir_for(self, cid):
        return self._dir(cid)

    def _clean_path(self, path):
        parts = []
        for p in str(path or "").replace("\\", "/").split("/"):
            p = p.strip()
            if not p or p in (".", ".."):
                continue
            p = re.sub(r"[^A-Za-z0-9._-]", "-", p)
            parts.append(p[:80])
        return "/".join(parts) or "artifact.txt"

    def _files(self, params):
        files = params.get("files")
        if not isinstance(files, dict):
            return {}
        out = {}
        for path, content in files.items():
            out[self._clean_path(path)] = str(content if content is not None else "")
        return out

    def _write(self, d, files):
        for path, content in files.items():
            full = os.path.abspath(os.path.join(d, path))
            if not full.startswith(os.path.abspath(d) + os.sep):
                continue
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as f:
                f.write(content)

    def init(self, params):
        cid = params.get("cid") or ""
        with self.lock:
            d = self._dir(cid)
            shutil.rmtree(d, ignore_errors=True)
            os.makedirs(d, exist_ok=True)
            files = self._files(params)
            self._write(d, files)
        return {"ok": True, "action": "project_init", "project_dir": d,
                "files": sorted(files), "count": len(files)}

    def write(self, params):
        cid = params.get("cid") or ""
        files = self._files(params)
        with self.lock:
            d = self._dir(cid)
            self._write(d, files)
        return {"ok": True, "action": "project_write", "project_dir": d,
                "files": sorted(files), "count": len(files)}

    def read(self, params):
        cid = params.get("cid") or ""
        path = self._clean_path(params.get("path") or params.get("filename") or "")
        with self.lock:
            d = self._dir(cid)
            full = os.path.abspath(os.path.join(d, path))
            if not full.startswith(os.path.abspath(d) + os.sep) or not os.path.isfile(full):
                return {"ok": False, "error": "文件不存在：%s" % path, "project_dir": d}
            text = open(full, encoding="utf-8", errors="replace").read()
        lines = text.splitlines()
        total = len(lines)
        try:
            start = int(params.get("start_line") or 1)
        except Exception:
            start = 1
        try:
            end = int(params.get("end_line") or total)
        except Exception:
            end = total
        start = max(1, start)
        end = min(max(start, end), total)
        return {"ok": True, "action": "project_read", "project_dir": d, "path": path,
                "content": "\n".join(lines[start - 1:end]), "total_lines": total,
                "start_line": start, "end_line": end}

    def list(self, params):
        cid = params.get("cid") or ""
        with self.lock:
            d = self._dir(cid)
            out = []
            for root, dirs, names in os.walk(d):
                dirs[:] = [x for x in dirs if x not in PROJECT_SKIP_DIRS]
                for name in names:
                    full = os.path.join(root, name)
                    rel = os.path.relpath(full, d).replace("\\", "/")
                    if rel.lower().endswith(PROJECT_SKIP_EXT):
                        continue
                    try:
                        size = os.path.getsize(full)
                    except Exception:
                        continue
                    if size > 1500000:
                        out.append({"path": rel, "lines": 0, "chars": size})
                        continue
                    try:
                        text = open(full, encoding="utf-8", errors="replace").read()
                    except Exception:
                        text = ""
                    out.append({"path": rel, "lines": len(text.splitlines()),
                                "chars": len(text)})
        return {"ok": True, "action": "project_list", "project_dir": d,
                "files": sorted(out, key=lambda x: x["path"])}

    def search(self, params):
        cid = params.get("cid") or ""
        query = str(params.get("query") or "").strip()
        if not query:
            return {"ok": False, "error": "query 不能为空"}
        try:
            limit = int(params.get("max_results") or 50)
        except Exception:
            limit = 50
        limit = max(1, min(limit, 200))
        hits = []
        with self.lock:
            d = self._dir(cid)
            for root, _dirs, names in os.walk(d):
                for name in names:
                    full = os.path.join(root, name)
                    rel = os.path.relpath(full, d).replace("\\", "/")
                    try:
                        lines = open(full, encoding="utf-8", errors="replace").read().splitlines()
                    except Exception:
                        continue
                    for i, line in enumerate(lines, 1):
                        if query.lower() in line.lower():
                            hits.append("%s:%d: %s" % (rel, i, line.strip()[:400]))
                            if len(hits) >= limit:
                                break
                    if len(hits) >= limit:
                        break
        return {"ok": True, "action": "project_search", "project_dir": d,
                "matches": hits, "count": len(hits)}

    def edit(self, params):
        """在文件里做局部替换；old_string 必须唯一（除非 replace_all）。"""
        cid = params.get("cid") or ""
        path = self._clean_path(params.get("path") or params.get("filename") or "")
        old_string = params.get("old_string")
        new_string = params.get("new_string")
        if old_string is None or new_string is None:
            return {"ok": False, "error": "edit 需要 old_string 与 new_string"}
        with self.lock:
            d = self._dir(cid)
            full = os.path.abspath(os.path.join(d, path))
            if not full.startswith(os.path.abspath(d) + os.sep) or not os.path.isfile(full):
                return {"ok": False, "error": "文件不存在：%s" % path}
            body = open(full, encoding="utf-8", errors="replace").read()
            if old_string == "":
                return {"ok": False, "error": "edit 的 old_string 不能为空"}
            if old_string not in body:
                return {"ok": False, "error": "没有在 %s 中找到 old_string" % path}
            count = body.count(old_string)
            replace_all = bool(params.get("replace_all"))
            if count > 1 and not replace_all:
                return {"ok": False,
                        "error": "old_string 在 %s 中出现 %d 处，不唯一。请提供更长上下文或设置 replace_all。" % (path, count)}
            new_body = body.replace(old_string, new_string, -1 if replace_all else 1)
            with open(full, "w", encoding="utf-8") as f:
                f.write(new_body)
        return {"ok": True, "action": "project_edit", "path": path,
                "replaced": count if replace_all else 1, "chars": len(new_body)}

    def delete(self, params):
        cid = params.get("cid") or ""
        path = self._clean_path(params.get("path") or params.get("filename") or "")
        with self.lock:
            d = self._dir(cid)
            full = os.path.abspath(os.path.join(d, path))
            if not full.startswith(os.path.abspath(d) + os.sep) or not os.path.isfile(full):
                return {"ok": False, "error": "文件不存在：%s" % path}
            try:
                os.unlink(full)
            except Exception as e:
                return {"ok": False, "error": str(e)[:200]}
        return {"ok": True, "action": "project_delete", "path": path}

    def read_all(self, params):
        cid = params.get("cid") or ""
        try:
            cap = int(params.get("max_chars") or 400000)
        except Exception:
            cap = 400000
        cap = max(1000, min(cap, 400000))
        with self.lock:
            d = self._dir(cid)
            parts = []
            total = 0
            used = 0
            truncated = False
            for root, _dirs, names in os.walk(d):
                for name in sorted(names):
                    full = os.path.join(root, name)
                    rel = os.path.relpath(full, d).replace("\\", "/")
                    try:
                        body = open(full, encoding="utf-8", errors="replace").read()
                    except Exception:
                        continue
                    header = "===== %s（%d 行 / %d 字符）=====\n" % (
                        rel, len(body.splitlines()), len(body))
                    piece = header + body
                    if total + len(piece) + 2 > cap:
                        parts.append(header + body[:max(0, cap - total - len(header) - 80)] +
                                     "\n…（达到 max_chars 上限，剩余文件未返回）")
                        truncated = True
                        break
                    parts.append(piece)
                    total += len(piece) + 2
                    used += 1
                if truncated:
                    break
        text = "\n\n".join(parts) if parts else "（空）"
        return {"ok": True, "action": "project_read_all", "content": text,
                "files": used, "chars": len(text), "truncated": truncated}

    def manifest(self, params):
        cid = params.get("cid") or ""
        with self.lock:
            d = self._dir(cid)
            out = []
            for root, dirs, names in os.walk(d):
                dirs[:] = [x for x in dirs if x not in PROJECT_SKIP_DIRS]
                for name in names:
                    full = os.path.join(root, name)
                    rel = os.path.relpath(full, d).replace("\\", "/")
                    if rel.lower().endswith(PROJECT_SKIP_EXT):
                        continue
                    try:
                        body = open(full, encoding="utf-8", errors="replace").read()
                    except Exception:
                        body = ""
                    out.append({"path": rel, "lines": len(body.splitlines()),
                                "chars": len(body)})
        return {"ok": True, "action": "project_manifest",
                "files": sorted(out, key=lambda x: x["path"])}

    def bundle(self, params):
        """一次返回项目里的全部文本文件（过滤依赖目录/二进制），主站回写缓存一次往返搞定。"""
        cid = params.get("cid") or ""
        try:
            cap = int(params.get("max_chars") or 400000)
        except Exception:
            cap = 400000
        cap = max(1000, min(cap, 800000))
        files = {}
        total = 0
        truncated = False
        with self.lock:
            d = self._dir(cid)
            for root, dirs, names in os.walk(d):
                dirs[:] = sorted(x for x in dirs if x not in PROJECT_SKIP_DIRS)
                for name in sorted(names):
                    full = os.path.join(root, name)
                    rel = os.path.relpath(full, d).replace("\\", "/")
                    if rel.lower().endswith(PROJECT_SKIP_EXT):
                        continue
                    try:
                        if os.path.getsize(full) > 500000:
                            continue
                        body = open(full, encoding="utf-8", errors="replace").read()
                    except Exception:
                        continue
                    if total + len(body) > cap:
                        truncated = True
                        continue
                    files[rel] = body
                    total += len(body)
        return {"ok": True, "action": "project_bundle", "files": files,
                "count": len(files), "chars": total, "truncated": truncated}

    def run(self, action, params):
        with self.lock:
            try:
                fn = {
                    "project_init": self.init, "project_write": self.write,
                    "project_read": self.read, "project_list": self.list,
                    "project_search": self.search, "project_edit": self.edit,
                    "project_delete": self.delete, "project_read_all": self.read_all,
                    "project_manifest": self.manifest,
                    "project_bundle": self.bundle,
                }.get(action)
                if not fn:
                    return {"ok": False, "error": "不支持的项目文件动作: %s" % action}
                return fn(params)
            except Exception as e:
                return {"ok": False, "action": action,
                        "error": (str(e) or e.__class__.__name__)[:400]}


# ---------------------------------------------------------------- AI 端口映射（port_map）
UDP_BRIDGE_CODE = r"""#!/usr/bin/env python3
import signal
import socket
import socketserver
import struct
import sys


def recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        tcp = self.request
        tcp.settimeout(3.0)
        try:
            hdr = recv_exact(tcp, 2)
            if not hdr:
                return
            ln = struct.unpack("!H", hdr)[0]
            data = recv_exact(tcp, ln) if ln else b""
            if data is None:
                return
            udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            udp.settimeout(1.2)
            udp.sendto(data, ("127.0.0.1", self.server.target_port))
            while True:
                try:
                    reply, _ = udp.recvfrom(65535)
                except socket.timeout:
                    break
                except Exception:
                    break
                if reply:
                    tcp.sendall(struct.pack("!H", len(reply)) + reply)
            udp.close()
        except Exception:
            pass


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr, handler, target_port):
        self.target_port = target_port
        super().__init__(addr, handler)


def main():
    if len(sys.argv) < 3:
        return 2
    listen_port = int(sys.argv[1])
    target_port = int(sys.argv[2])
    srv = Server(("127.0.0.1", listen_port), Handler, target_port)
    print("[portmap-udp-bridge] TCP 127.0.0.1:%d -> UDP 127.0.0.1:%d" % (listen_port, target_port), flush=True)
    srv.serve_forever(poll_interval=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
"""


class PortMapOps:
    """在工具机上为 AI 的 port_map 工具建立/停止到香港的反向隧道。"""

    def __init__(self):
        self.dir = "/tmp/newera-portmap"
        os.makedirs(self.dir, exist_ok=True)

    def _path(self, mid, suffix):
        return os.path.join(self.dir, "%s.%s" % (mid, suffix))

    def _read_meta(self, mid):
        try:
            with open(self._path(mid, "json"), encoding="utf-8") as f:
                return json.load(f) or {}
        except Exception:
            return {}

    def _write_meta(self, mid, data):
        with open(self._path(mid, "json"), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

    @staticmethod
    def _alive(pid):
        try:
            pid = int(pid or 0)
            if pid <= 1:
                return False
            os.kill(pid, 0)
            return True
        except Exception:
            return False

    @staticmethod
    def _kill(pid):
        try:
            pid = int(pid or 0)
            if pid <= 1:
                return
            try:
                os.killpg(pid, signal.SIGTERM)
            except Exception:
                os.kill(pid, signal.SIGTERM)
            deadline = time.time() + 2.0
            while time.time() < deadline:
                try:
                    os.kill(pid, 0)
                except OSError:
                    return
                time.sleep(0.15)
            try:
                os.killpg(pid, signal.SIGKILL)
            except Exception:
                os.kill(pid, signal.SIGKILL)
        except Exception:
            pass

    def _free_local_port(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])
        finally:
            s.close()

    def _ssh_cmd(self, hk_internal_port, local_port, mid):
        cfg = PORTMAP_CFG or {}
        host = str(cfg.get("host") or "")
        port = int(cfg.get("port") or 0)
        user = str(cfg.get("user") or "")
        key = os.path.expanduser(str(cfg.get("key") or "~/.ssh/ai_worker_tunnel"))
        if not host or not port or not user:
            return None, "工具机没有隧道配置，无法建立端口映射"
        if not os.path.exists(key):
            return None, "工具机缺少隧道私钥：%s" % key
        cmd = [
            "ssh", "-N", "-i", key,
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
            "-o", "LogLevel=ERROR", "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
            "-o", "ConnectTimeout=15",
            "-R", "127.0.0.1:%d:127.0.0.1:%d" % (int(hk_internal_port), int(local_port)),
            "%s@%s" % (user, host), "-p", str(port),
        ]
        return cmd, ""

    def start(self, params):
        mid = str(params.get("id") or "").strip()
        protocol = str(params.get("protocol") or "tcp").strip().lower()
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", mid):
            return {"ok": False, "error": "id 不合法"}
        if protocol not in ("tcp", "udp"):
            return {"ok": False, "error": "protocol 只能是 tcp 或 udp"}
        try:
            local_port = int(params.get("local_port"))
            hk_internal_port = int(params.get("hk_internal_port"))
        except Exception:
            return {"ok": False, "error": "local_port / hk_internal_port 不合法"}
        if not (1 <= local_port <= 65535 and 1 <= hk_internal_port <= 65535):
            return {"ok": False, "error": "端口必须在 1-65535 之间"}

        old = self._read_meta(mid)
        if old:
            old_pids = [old.get("ssh_pid"), old.get("bridge_pid")]
            if any(self._alive(p) for p in old_pids if p):
                return {"ok": True, "id": mid, "existing": True, "protocol": old.get("protocol") or protocol,
                        "local_port": old.get("local_port"), "hk_internal_port": old.get("hk_internal_port")}

        log_path = self._path(mid, "log")
        ssh_stdout = open(log_path, "a", encoding="utf-8")

        bridge_pid = 0
        ssh_local_port = local_port
        if protocol == "udp":
            bridge_script = self._path("udp_bridge", "py")
            # 固定脚本名，多映射共用同一份桥接程序
            try:
                bridge_script = os.path.join(self.dir, "udp_bridge.py")
                if not os.path.exists(bridge_script):
                    with open(bridge_script, "w", encoding="utf-8") as f:
                        f.write(UDP_BRIDGE_CODE)
            except Exception as e:
                ssh_stdout.close()
                return {"ok": False, "error": "写入 UDP 桥接脚本失败：%s" % str(e)[:160]}
            ssh_local_port = self._free_local_port()
            try:
                bridge = subprocess.Popen(
                    [sys.executable, bridge_script, str(ssh_local_port), str(local_port)],
                    stdout=ssh_stdout, stderr=ssh_stdout, start_new_session=True)
                bridge_pid = bridge.pid
            except Exception as e:
                ssh_stdout.close()
                return {"ok": False, "error": "启动 UDP 桥接失败：%s" % str(e)[:160]}
            time.sleep(1.0)
            if bridge.poll() is not None:
                try:
                    ssh_stdout.flush()
                    with open(log_path, encoding="utf-8", errors="replace") as f:
                        tail = f.read()[-400:].strip()
                except Exception:
                    tail = ""
                ssh_stdout.close()
                return {"ok": False, "error": "UDP 桥接启动失败：%s" % (tail or "进程退出")}

        cmd, err = self._ssh_cmd(hk_internal_port, ssh_local_port, mid)
        if err:
            if bridge_pid:
                self._kill(bridge_pid)
            ssh_stdout.close()
            return {"ok": False, "error": err}
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=ssh_stdout, start_new_session=True)
        except Exception as e:
            if bridge_pid:
                self._kill(bridge_pid)
            ssh_stdout.close()
            return {"ok": False, "error": "启动 SSH 反向隧道失败：%s" % str(e)[:160]}
        ssh_stdout.close()
        time.sleep(1.6)
        if proc.poll() is not None:
            if bridge_pid:
                self._kill(bridge_pid)
            try:
                with open(log_path, encoding="utf-8", errors="replace") as f:
                    tail = f.read()[-400:].strip()
            except Exception:
                tail = ""
            return {"ok": False, "error": "SSH 反向隧道启动失败：%s" % (tail or "进程退出")}
        meta = {
            "id": mid, "protocol": protocol, "local_port": local_port,
            "ssh_local_port": ssh_local_port, "hk_internal_port": hk_internal_port,
            "ssh_pid": proc.pid, "bridge_pid": bridge_pid,
            "started_at": time.time(),
        }
        try:
            self._write_meta(mid, meta)
        except Exception:
            pass
        return {"ok": True, **meta}

    def stop(self, params):
        mid = str(params.get("id") or "").strip()
        if not mid:
            return {"ok": False, "error": "缺少 id"}
        meta = self._read_meta(mid)
        for k in ("ssh_pid", "bridge_pid"):
            if meta.get(k):
                self._kill(meta.get(k))
        try:
            os.remove(self._path(mid, "json"))
        except Exception:
            pass
        return {"ok": True, "id": mid, "stopped": True, "protocol": meta.get("protocol") or ""}

    def run(self, action, params):
        if action == "port_forward_start":
            return self.start(params or {})
        if action == "port_forward_stop":
            return self.stop(params or {})
        return {"ok": False, "error": "未知端口映射动作: %s" % action}


# ---------------------------------------------------------------- job loop
def job_loop(os_name):
    bops = BrowserOps(max_sessions=2, idle_timeout=300)
    tops = TerminalOps(os_name, max_sessions=16, idle_timeout=14400)
    dops = DesktopOps(os_name)
    pops = ProjectOps()
    validate_op = ValidateOps()
    sync_op = TaskSync()
    pmops = PortMapOps()
    SERVICES["ops"] = {"browser": bops, "terminal": tops, "desktop": dops, "project": pops,
                       "validate": validate_op, "sync": sync_op, "portmap": pmops}
    STATE["sessions"] = 0
    while not STOP.is_set():
        try:
            job = JOBS.get(timeout=1)
        except queue.Empty:
            continue
        if job is None:
            break
        STATE["busy"] = True
        STATE["job"] = job.get("job_id", "")
        started = time.time()
        try:
            action = job.get("action") or ""
            params = job.get("params") or {}
            if action.startswith("project_"):
                out = pops.run(action, params)
            elif action.startswith("port_forward_"):
                out = pmops.run(action, params)
            elif action == "terminal_exec":
                out = tops.run(params)
            elif action.startswith("desktop_"):
                out = dops.run(action, params)
            elif action == "validate_preview":
                out = validate_op.run({"dir": pops.dir_for(params.get("cid") or ""),
                                       "manifest": params.get("manifest") or []})
            elif action in ("bind_task", "sync_task", "package_zip", "restore_task",
                            "task_status", "unbind_task"):
                params = dict(params or {})
                params["dir"] = pops.dir_for(params.get("cid") or "")
                out = sync_op.run(action, params)
            else:
                out = bops.run(action, params)
            out["elapsed"] = round(time.time() - started, 2)
            out["worker_id"] = STATE["worker_id"]
            STATE["sessions"] = bops.count() + tops.count() + dops.count()
            if not out.get("ok"):
                STATE["last_error"] = (out.get("error") or "")[:300]
            else:
                STATE["last_error"] = ""
        except Exception as e:
            out = {"ok": False, "error": ("工具机异常：" + str(e))[:400],
                   "worker_id": STATE["worker_id"]}
        job["result"] = out
        job["event"].set()
        STATE["busy"] = False
        STATE["job"] = ""
        STATE["done"] += 1


def submit_job(action, params, timeout=180):
    """MCP / HTTP 调用入口：把动作排进串行队列，等结果返回。"""
    job = {"job_id": uuid.uuid4().hex[:16], "action": action or "",
           "params": params or {}, "event": threading.Event(), "result": None}
    try:
        JOBS.put(job, timeout=10)
    except queue.Full:
        return {"ok": False, "error": "工具机繁忙，请稍后重试"}
    if not job["event"].wait(timeout=timeout):
        return {"ok": False, "error": "工具机任务超时"}
    return job.get("result") or {"ok": False, "error": "工具机没有返回结果"}


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "NeweraAIWorker/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stdout.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))
        sys.stdout.flush()

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/health":
            self._send(200, {
                "ok": True, "version": VERSION, "os": STATE["os"],
                "slot": STATE["slot"], "worker_id": STATE["worker_id"],
                "busy": STATE["busy"], "job": STATE["job"],
                "sessions": STATE["sessions"], "done": STATE["done"],
                "uptime": int(time.time() - STATE["started"]), "last_error": STATE["last_error"],
                "mcp": True, "mcp_path": "/mcp",
                "run_id": STATE["run_id"], "started_at": int(STATE["started"]),
            })
        elif path == "/log":
            try:
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                since = int((qs.get("since") or ["0"])[0] or 0)
                limit = max(1, min(600, int((qs.get("limit") or ["200"])[0] or 200)))
            except Exception:
                since, limit = 0, 200
            with _LOG_LOCK:
                items = [x for x in _LOG_LINES if x[0] > since][:limit]
                last = _LOG_SEQ[0]
            self._send(200, {"ok": True, "last": last,
                             "lines": ["%s %s" % (x[1], x[2]) for x in items]})
        elif path == "/uploads":
            self._upload_list()
        elif path == "/mcp":
            # MCP over HTTP：GET 只用于探测，实际调用走 POST JSON-RPC
            self._send(200, {"ok": True, "mcp": True, "protocol": mcp_server.PROTOCOL,
                             "tools": len(mcp_server.TOOLS),
                             "transport": "streamable-http"})
        else:
            self._send(404, {"ok": False, "error": "not found"})

    def _mcp_post(self):
        token = os.environ.get("AI_WORKER_TOKEN", "")
        got = self.headers.get("X-Worker-Token", "")
        if not token or not got or not _safe_eq(token, got):
            self._send(403, {"ok": False, "error": "invalid worker token"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 32 * 1024 * 1024:
                raise ValueError("bad length")
            raw = self.rfile.read(length).decode("utf-8")
            body = json.loads(raw)
        except Exception:
            self._send(400, {"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32700, "message": "Parse error"}})
            return

        def submit(action, params):
            _t = int(os.environ.get("MCP_JOB_TIMEOUT", "150"))
            if action == "terminal_exec":
                try:
                    _t = max(_t, int(float((params or {}).get("timeout") or 0)) + 30)
                except Exception:
                    pass
            return submit_job(action, params, timeout=min(_t, 960))

        def hub():
            return mcp_aggregate.start(MCP_WORKDIR, submit)

        if isinstance(body, list):
            replies = []
            for msg in body[:20]:
                rep = mcp_aggregate.handle(msg, hub)
                if rep is not None:
                    replies.append(rep)
            if not replies:
                self._send(202, {"ok": True})
            else:
                self._send(200, replies)
            return
        rep = mcp_aggregate.handle(body, hub)
        if rep is None:
            self._send(202, {"ok": True})
            return
        self._send(200, rep)


    def _upload(self):
        from urllib.parse import urlparse, parse_qs
        q = parse_qs(urlparse(self.path).query)
        token = (q.get("token") or [""])[0]
        info = verify_upload_token(token)
        if not info:
            self._send(403, {"ok": False, "error": "上传令牌无效或已过期"})
            return
        name = os.path.basename(str(info.get("name") or "file"))
        name = "".join(ch for ch in name if ch.isalnum() or ch in "._- ")[:80] or "file"
        try:
            size = int(info.get("size") or 0)
        except Exception:
            size = 0
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except Exception:
            length = 0
        if length <= 0 or length > UPLOAD_MAX:
            self._send(413, {"ok": False, "error": "文件大小不合法"})
            return
        if size and length != size:
            self._send(400, {"ok": False, "error": "文件大小与令牌不一致"})
            return
        try:
            os.makedirs(ATTACH_DIR, exist_ok=True)
        except Exception as e:
            self._send(500, {"ok": False, "error": "附件目录不可写：%s" % str(e)[:120]})
            return
        path = os.path.join(ATTACH_DIR, name)
        h = hashlib.sha256()
        left = length
        tmp = path + ".part"
        try:
            with open(tmp, "wb") as f:
                while left > 0:
                    chunk = self.rfile.read(min(1024 * 1024, left))
                    if not chunk:
                        break
                    f.write(chunk)
                    h.update(chunk)
                    left -= len(chunk)
            if left != 0:
                raise IOError("连接提前中断")
            os.replace(tmp, path)
        except Exception as e:
            try:
                os.remove(tmp)
            except Exception:
                pass
            self._send(500, {"ok": False, "error": "写入失败：%s" % str(e)[:120]})
            return
        self._send(200, {"ok": True, "name": name, "size": length,
                         "sha256": h.hexdigest(), "path": path})

    def _upload_list(self):
        from urllib.parse import urlparse, parse_qs
        q = parse_qs(urlparse(self.path).query)
        if not verify_upload_token((q.get("token") or [""])[0]):
            self._send(403, {"ok": False, "error": "令牌无效"})
            return
        out = []
        try:
            for n in sorted(os.listdir(ATTACH_DIR))[:200]:
                fp = os.path.join(ATTACH_DIR, n)
                if os.path.isfile(fp):
                    out.append({"name": n, "size": os.path.getsize(fp),
                                "mtime": int(os.path.getmtime(fp))})
        except Exception:
            pass
        self._send(200, {"ok": True, "files": out})


    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/upload":
            self._upload()
            return
        if path == "/mcp":
            self._mcp_post()
            return
        if path != "/run":
            self._send(404, {"ok": False, "error": "not found"})
            return
        token = os.environ.get("AI_WORKER_TOKEN", "")
        got = self.headers.get("X-Worker-Token", "")
        if not token or not got or not _safe_eq(token, got):
            self._send(403, {"ok": False, "error": "invalid worker token"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 2 * 1024 * 1024:
                raise ValueError("bad length")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("bad body")
        except Exception:
            self._send(400, {"ok": False, "error": "bad request"})
            return
        job = {
            "job_id": body.get("job_id") or uuid.uuid4().hex[:12],
            "action": body.get("action") or "",
            "params": body.get("params") or {},
            "event": threading.Event(),
        }
        try:
            JOBS.put_nowait(job)
        except queue.Full:
            self._send(429, {"ok": False, "error": "worker busy"})
            return
        try:
            _wait = 150
            if (body.get("action") or "") == "terminal_exec":
                try:
                    _wait = max(150, int(float((body.get("params") or {}).get("timeout") or 0)) + 30)
                except Exception:
                    pass
            if not job["event"].wait(timeout=min(_wait, 960)):
                self._send(504, {"ok": False, "error": "worker job timeout"})
                return
        except Exception:
            pass
        self._send(200, job.get("result") or {"ok": False, "error": "no result"})


def _safe_eq(a, b):
    try:
        import hmac
        return hmac.compare_digest(a, b)
    except Exception:
        return a == b


# ---------------------------------------------------------------- tunnel
def tunnel_loop(args):
    key_path = os.path.expanduser(args.key)
    if os.name == "nt" and os.path.exists(key_path):
        try:
            user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
            subprocess.run(["icacls", key_path, "/inheritance:r", "/grant:r", user + ":(R)"],
                           capture_output=True, timeout=20)
        except Exception as e:
            print("[tunnel] icacls failed:", e, flush=True)
    null = "NUL" if os.name == "nt" else "/dev/null"
    log_path = os.path.join(tempfile.gettempdir(), "newera-ai-tunnel.log")
    cmd = [
        "ssh", "-N", "-i", key_path,
        "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=" + null,
        "-o", "LogLevel=ERROR", "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
        "-o", "ConnectTimeout=15",
        "-R", "127.0.0.1:%d:127.0.0.1:%d" % (args.remote_port, args.port),
        args.tunnel_user + "@" + args.tunnel_host, "-p", str(args.tunnel_port),
    ]
    deadline = time.time() + args.duration_min * 60
    quick_failures = 0
    while not STOP.is_set() and time.time() < deadline:
        started = time.time()
        try:
            with open(log_path, "a", encoding="utf-8", errors="replace") as log:
                log.write("\n[%s] start tunnel -> HK 127.0.0.1:%d\n" %
                          (time.strftime("%F %T"), args.remote_port))
                log.flush()
                p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=log)
        except Exception as e:
            print("[tunnel] spawn failed:", e, flush=True)
            time.sleep(5)
            continue
        print("[tunnel] ssh pid %d -> HK 127.0.0.1:%d" % (p.pid, args.remote_port), flush=True)
        while p.poll() is None and not STOP.is_set() and time.time() < deadline:
            time.sleep(3)
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=8)
            except Exception:
                p.kill()
        ran = time.time() - started
        if STOP.is_set() or time.time() >= deadline:
            break
        if ran < 20:
            quick_failures += 1
            try:
                tail = open(log_path, "r", encoding="utf-8", errors="replace").read()[-600:]
                print("[tunnel] ssh exited quickly (%ds):\n%s" % (ran, tail), flush=True)
            except Exception:
                pass
        else:
            quick_failures = 0
        if quick_failures >= 3:
            print("[tunnel] failed 3 times, exiting worker", flush=True)
            STOP.set()
            os._exit(1)
            break
        time.sleep(3)


# ---------------------------------------------------------------- 在线预览（静态文件 + 反向隧道到香港）
# 工具机本地 127.0.0.1:8090 直接托管 /root/neswork（即 /tmp/newera-projects/<cid> 软链接）；
# 另开一条 SSH -R 把香港 127.0.0.1:(18000+槽位) 映射到本地 8090，
# 香港 nginx 再按任务 token 子域名反代到对应槽位端口（见主站 preview_links.py）。
PREVIEW_DIR = "/root/neswork"
PREVIEW_LOCAL_PORT = int(os.environ.get("AI_PREVIEW_PORT", "8090") or 8090)
PREVIEW_REMOTE_BASE = 18000


class _PreviewHandler(SimpleHTTPRequestHandler):
    server_version = "NewEraPreview/1.0"

    def log_message(self, fmt, *args):  # 静默访问日志，避免刷爆工具机输出
        return

    def end_headers(self):
        try:
            self.send_header("Cache-Control", "no-store, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Access-Control-Allow-Origin", "*")
        except Exception:
            pass
        SimpleHTTPRequestHandler.end_headers(self)

    def translate_path(self, path):
        raw = urllib.parse.unquote(urllib.parse.urlsplit(path).path or "/")
        for seg in raw.split("/"):
            if seg.startswith(".") and seg not in (".", ""):
                return os.path.join(self.directory, ".newera-blocked")
        return SimpleHTTPRequestHandler.translate_path(self, path)

    def list_directory(self, path):
        self.send_error(403, "Directory listing is disabled")
        return None

    def send_head(self):
        clean = urllib.parse.urlsplit(self.path).path or "/"
        fs = self.translate_path(self.path)
        if not os.path.exists(fs):
            base = os.path.basename(clean.rstrip("/"))
            idx = os.path.join(self.directory, "index.html")
            if ("." not in base) and os.path.isfile(idx):
                self.path = "/index.html"   # SPA 路由回退到根 index.html
        return SimpleHTTPRequestHandler.send_head(self)


def preview_server_loop():
    try:
        os.makedirs(PREVIEW_DIR, exist_ok=True)
    except Exception:
        pass
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PREVIEW_LOCAL_PORT),
                                  partial(_PreviewHandler, directory=PREVIEW_DIR))
    except Exception as e:
        print("[preview] static server failed on %d: %s" % (PREVIEW_LOCAL_PORT, e), flush=True)
        return
    srv.daemon_threads = True
    print("[preview] serving %s on 127.0.0.1:%d" % (PREVIEW_DIR, PREVIEW_LOCAL_PORT), flush=True)
    try:
        srv.serve_forever(poll_interval=1)
    except Exception as e:
        print("[preview] server stopped: %s" % e, flush=True)


def preview_tunnel_loop(args):
    """独立的预览反向隧道：失败只影响预览，绝不拖垮 MCP 主隧道/工具机进程。"""
    if args.no_tunnel or args.os != "linux":
        return
    key_path = os.path.expanduser(args.key)
    remote_port = args.preview_remote_port if args.preview_remote_port > 0 else (PREVIEW_REMOTE_BASE + args.slot)
    log_path = os.path.join(tempfile.gettempdir(), "newera-preview-tunnel.log")
    cmd = [
        "ssh", "-N", "-i", key_path,
        "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
        "-o", "LogLevel=ERROR", "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
        "-o", "ConnectTimeout=15",
        "-R", "127.0.0.1:%d:127.0.0.1:%d" % (remote_port, args.preview_local_port),
        args.tunnel_user + "@" + args.tunnel_host, "-p", str(args.tunnel_port),
    ]
    deadline = time.time() + args.duration_min * 60
    fails = 0
    while not STOP.is_set() and time.time() < deadline:
        started = time.time()
        try:
            with open(log_path, "a", encoding="utf-8", errors="replace") as log:
                log.write("\n[%s] preview tunnel -> HK 127.0.0.1:%d\n" % (time.strftime("%F %T"), remote_port))
                log.flush()
                p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=log)
        except Exception as e:
            print("[preview-tunnel] spawn failed: %s" % e, flush=True)
            time.sleep(5)
            continue
        print("[preview-tunnel] ssh pid %d -> HK 127.0.0.1:%d" % (p.pid, remote_port), flush=True)
        while p.poll() is None and not STOP.is_set() and time.time() < deadline:
            time.sleep(3)
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=8)
            except Exception:
                p.kill()
        ran = time.time() - started
        if STOP.is_set() or time.time() >= deadline:
            break
        if ran < 15:
            fails += 1
            print("[preview-tunnel] ssh exited quickly (%ds), attempt %d/6" % (ran, fails), flush=True)
        else:
            fails = 0
        if fails >= 6:
            print("[preview-tunnel] giving up (port %d may be occupied by a stale session)" % remote_port, flush=True)
            return
        time.sleep(4 if fails else 2)


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--os", choices=["linux", "windows"], required=True)
    ap.add_argument("--slot", type=int, required=True)
    ap.add_argument("--duration-min", type=float, default=330)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--remote-port", type=int, default=0)
    ap.add_argument("--tunnel-host", default=os.environ.get("TUNNEL_HOST", ""))
    ap.add_argument("--tunnel-port", type=int, default=int(os.environ.get("TUNNEL_PORT", "0") or 0))
    ap.add_argument("--tunnel-user", default="tunnel")
    ap.add_argument("--key", default=os.path.expanduser("~/.ssh/ai_worker_tunnel"))
    ap.add_argument("--no-tunnel", action="store_true")
    ap.add_argument("--preview-local-port", type=int, default=PREVIEW_LOCAL_PORT)
    ap.add_argument("--preview-remote-port", type=int, default=0)
    ap.add_argument("--no-preview", action="store_true")
    args = ap.parse_args()

    if not os.environ.get("AI_WORKER_TOKEN"):
        print("ERROR: AI_WORKER_TOKEN is empty", flush=True)
        sys.exit(2)
    if args.remote_port <= 0:
        if args.os == "linux":
            args.remote_port = (25000 + args.slot) if args.slot <= 10 else (35000 + args.slot - 10)
        else:
            args.remote_port = 26000 + args.slot
    if not args.no_tunnel and (not args.tunnel_host or not args.tunnel_port):
        print("ERROR: tunnel host/port missing (set TUNNEL_HOST / TUNNEL_PORT)", flush=True)
        sys.exit(2)
    if not args.no_tunnel and not os.path.exists(os.path.expanduser(args.key)):
        print("ERROR: tunnel key not found:", args.key, flush=True)
        sys.exit(2)

    PORTMAP_CFG.update({
        "host": args.tunnel_host, "port": args.tunnel_port,
        "user": args.tunnel_user, "key": args.key,
    })
    STATE["os"] = args.os
    STATE["slot"] = args.slot
    STATE["worker_id"] = ("linux-%d" if args.os == "linux" else "win-%d") % args.slot
    STATE["started"] = time.time()

    if not args.no_tunnel:
        t = threading.Thread(target=tunnel_loop, args=(args,), daemon=True)
        t.start()
    if args.os == "linux" and not args.no_preview:
        try:
            threading.Thread(target=preview_server_loop, daemon=True).start()
        except Exception as e:
            print("[preview] start failed: %s" % e, flush=True)
        if not args.no_tunnel:
            threading.Thread(target=preview_tunnel_loop, args=(args,), daemon=True).start()
    w = threading.Thread(target=job_loop, args=(args.os,), daemon=True)
    w.start()
    # 先起 MCP 聚合网关（Playwright / Filesystem / Desktop Commander），再对外提供 /mcp
    try:
        os.makedirs(MCP_WORKDIR, exist_ok=True)
        mcp_aggregate.start(MCP_WORKDIR, submit_job)
    except Exception as e:
        print("[mcp] hub start failed: %s" % e, flush=True)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    print("AI worker %s listening on %s:%d, duration %.0f min, remote HK port %d" %
          (STATE["worker_id"], args.host, args.port, args.duration_min, args.remote_port), flush=True)

    def shutdown():
        STOP.set()
        JOBS.put(None)
        threading.Thread(target=server.shutdown, daemon=True).start()

    def on_signal(signum, frame):
        shutdown()

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    timer = threading.Timer(max(args.duration_min * 60, 30), shutdown)
    timer.daemon = True
    timer.start()

    try:
        server.serve_forever(poll_interval=1)
    finally:
        STOP.set()
        try:
            server.server_close()
        except Exception:
            pass
        print("AI worker stopped at", time.strftime("%F %T"), flush=True)


if __name__ == "__main__":
    main()
