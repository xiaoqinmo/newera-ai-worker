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
        shot = self._shot_raw(win)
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
            try:
                import pygetwindow as gw
                return [w.title for w in gw.getAllWindows() if w.title and not any(b in (w.title or "").lower() for b in bad)]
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
        if extra:
            out.update(extra)
        return out

    def launch(self, params):
        app = str(params.get("app") or "").strip().lower()
        if self.os_name == "windows":
            mapping = {
                "calculator": ["calc.exe"], "calc": ["calc.exe"],
                "notepad": ["notepad.exe"], "text": ["notepad.exe"],
                "files": ["explorer.exe"], "explorer": ["explorer.exe"],
                "paint": ["mspaint.exe"], "writer": ["wordpad.exe"],
                "chrome": ["chrome.exe"],
            }
        else:
            mapping = {
                "calculator": ["galculator"], "calc": ["galculator"],
                "notepad": ["mousepad"], "text": ["mousepad"],
                "files": ["pcmanfm"], "explorer": ["pcmanfm"],
                "writer": ["libreoffice", "--writer"],
                "chrome": ["google-chrome", "--start-maximized"],
            }
        if app not in mapping:
            return {"ok": False, "error": "不支持的应用，可用：" + "、".join(sorted(set(mapping))), "sessions": self.count()}
        env = dict(os.environ)
        if self.os_name != "windows":
            env.setdefault("DISPLAY", os.environ.get("DISPLAY", ":99"))
        try:
            p = subprocess.Popen(mapping[app], env=env, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, cwd=tempfile.gettempdir())
        except Exception as e:
            return {"ok": False, "error": "应用启动失败：%s" % str(e)[:200], "sessions": self.count()}
        time.sleep(float(params.get("wait") or 2.5))
        titles = self._windows()
        win = None
        for t in titles:
            if self._title_matches(app, t):
                self._focus(t)
                time.sleep(0.45)
                win = self._active_window()
                break
        if win is None:
            win = self._active_window()
        sid = "d_" + uuid.uuid4().hex[:12]
        with self.lock:
            self.sessions[sid] = {"created": time.time(), "app": app, "window": win}
        shot = self._shot(win)
        return self._result("desktop_launch", sid, shot, {"app": app, "pid": p.pid}, win=win)

    def screenshot(self, params):
        sid = params.get("session_id")
        win = self._get_window(sid) or self._active_window()
        if sid and win:
            with self.lock:
                s = self.sessions.get(sid)
                if s:
                    s["window"] = win
        shot = self._shot(win, crop=params.get("crop"), trim=bool(params.get("trim")))
        return self._result("desktop_screenshot", sid or "d_desktop", shot, win=win)

    def click(self, params):
        sid = params.get("session_id")
        win = self._get_window(sid) or self._active_window()
        x = float(params.get("x") or 0)
        y = float(params.get("y") or 0)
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
        sid = params.get("session_id")
        win = self._get_window(sid) or self._active_window()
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
        sid = params.get("session_id")
        win = self._get_window(sid) or self._active_window()
        pg = self._load()
        clicks = int(params.get("clicks") or params.get("dy") or -5)
        if params.get("x") is not None:
            ax, ay = self._abs(win, params.get("x") or 0, params.get("y") or 0)
            pg.moveTo(ax, ay)
        pg.scroll(clicks)
        time.sleep(0.4)
        return self._result("desktop_scroll", sid, self._shot(win), win=win)

    def double_click(self, params):
        sid = params.get("session_id")
        win = self._get_window(sid) or self._active_window()
        pg = self._load()
        ax, ay = self._abs(win, params.get("x") or 0, params.get("y") or 0)
        pg.doubleClick(ax, ay, interval=0.12)
        time.sleep(0.4)
        return self._result("desktop_double_click", sid, self._shot(win), win=win)

    def key_combo(self, params):
        """组合键，如 ctrl+c、ctrl+shift+t、alt+F4。"""
        sid = params.get("session_id")
        win = self._get_window(sid) or self._active_window()
        combo = str(params.get("combo") or params.get("key") or "").strip()
        if not combo:
            return {"ok": False, "error": "combo 不能为空，例如 ctrl+c"}
        keys = [k.strip().lower() for k in combo.replace(" ", "").split("+") if k.strip()]
        pg = self._load()
        pg.hotkey(*keys)
        time.sleep(0.4)
        return self._result("desktop_key_combo", sid, self._shot(win), {"combo": combo}, win=win)

    def type_text(self, params):
        sid = params.get("session_id")
        win = self._get_window(sid) or self._active_window()
        text = str(params.get("text") or "")
        if not text:
            return {"ok": False, "error": "text 不能为空", "sessions": self.count()}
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
        time.sleep(0.5)
        return self._result("desktop_type", sid, self._shot(win), win=win)

    def key(self, params):
        sid = params.get("session_id")
        win = self._get_window(sid) or self._active_window()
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
        self._focus(title)
        time.sleep(0.5)
        win = self._active_window()
        if sid and win:
            with self.lock:
                s = self.sessions.get(sid)
                if s:
                    s["window"] = win
        return self._result("desktop_focus", sid, self._shot(win), {"title": title}, win=win)

    def close_window(self, params):
        """关闭应用窗口：默认礼貌关闭（WM_CLOSE / WM_DELETE），force=true 才强制结束进程。"""
        params = params or {}
        sid = str(params.get("session_id") or "")
        title = str(params.get("title") or "").strip()
        hwnd_arg = params.get("hwnd") or params.get("window_id")
        force = str(params.get("force") or "").strip().lower() in ("1", "true", "yes", "on", "force")
        win = self._get_window(sid) if sid else None
        if self.os_name == "windows":
            h = 0
            if hwnd_arg not in (None, "", 0, "0"):
                try:
                    h = int(hwnd_arg)
                except Exception:
                    h = 0
            if not h and (title or hwnd_arg):
                if hasattr(self, "_find_hwnd"):
                    h = int(self._find_hwnd(title, hwnd_arg) or 0)
                elif title:
                    try:
                        import pygetwindow as gw
                        ws = gw.getWindowsWithTitle(title)
                        if ws:
                            h = int(getattr(ws[0], "_hWnd", 0) or 0)
                    except Exception:
                        h = 0
            if not h and win:
                h = int(win.get("hwnd") or 0)
            if not h:
                return {"ok": False, "action": "desktop_close",
                        "error": "没找到要关闭的窗口，先用 desktop_windows 查看窗口标题或 hwnd",
                        "sessions": self.count()}
            import ctypes
            from ctypes import wintypes
            u = ctypes.windll.user32
            u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            u.PostMessageW.restype = wintypes.BOOL
            u.IsWindow.argtypes = [wintypes.HWND]
            u.IsWindow.restype = wintypes.BOOL
            wtitle = title
            try:
                buf = ctypes.create_unicode_buffer(512)
                u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
                u.GetWindowTextW(h, buf, 512)
                wtitle = buf.value or title
            except Exception:
                pass
            try:
                u.PostMessageW(h, 0x0010, 0, 0)  # WM_CLOSE
            except Exception as e:
                return {"ok": False, "action": "desktop_close",
                        "error": "发送关闭请求失败：%s" % str(e)[:200]}
            deadline = time.time() + 1.4
            while time.time() < deadline and u.IsWindow(h):
                time.sleep(0.1)
            closed = not bool(u.IsWindow(h))
            forced = False
            if not closed and force:
                pid = wintypes.DWORD()
                try:
                    u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
                    u.GetWindowThreadProcessId(h, ctypes.byref(pid))
                except Exception:
                    pid = wintypes.DWORD(0)
                if pid.value:
                    try:
                        subprocess.run(["taskkill", "/PID", str(pid.value), "/F"], timeout=8,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        forced = True
                    except Exception:
                        pass
                time.sleep(0.5)
                closed = not bool(u.IsWindow(h))
            target_id = h
        else:
            wid = None
            if hwnd_arg not in (None, "", 0, "0"):
                wid = str(hwnd_arg)
            if not wid and title:
                if hasattr(self, "_x11_find_window"):
                    w = self._x11_find_window(title=title)
                    if w:
                        wid = str(w.get("id") or "")
                if not wid:
                    try:
                        r = subprocess.run(["xdotool", "search", "--name", title],
                                           capture_output=True, text=True, timeout=5)
                        ids = [x.strip() for x in (r.stdout or "").splitlines() if x.strip()]
                        if ids:
                            wid = ids[-1]
                    except Exception:
                        pass
            if not wid and win:
                wid = str(win.get("id") or "")
            if not wid:
                return {"ok": False, "action": "desktop_close",
                        "error": "没找到要关闭的窗口，先用 desktop_windows 查看窗口标题或窗口 id",
                        "sessions": self.count()}
            wtitle = (win or {}).get("title") or title
            try:
                if hasattr(self, "_x11_win_info"):
                    w = self._x11_win_info(wid)
                    if w and w.get("title"):
                        wtitle = w["title"]
            except Exception:
                pass
            env = self._env_display()

            def _alive():
                try:
                    r = subprocess.run(["xdotool", "getwindowname", str(wid)], env=env, timeout=4,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return r.returncode == 0
                except Exception:
                    return False

            try:
                subprocess.run(["xdotool", "windowclose", str(wid)], env=env, timeout=6,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass
            deadline = time.time() + 1.4
            while time.time() < deadline and _alive():
                time.sleep(0.1)
            closed = not _alive()
            forced = False
            if not closed and force:
                try:
                    subprocess.run(["xdotool", "windowkill", str(wid)], env=env, timeout=6,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    forced = True
                except Exception:
                    pass
                time.sleep(0.4)
                closed = not _alive()
            target_id = wid
        if closed:
            with self.lock:
                for _sid, _s in list(self.sessions.items()):
                    _w = _s.get("window") or {}
                    if _sid == sid or str(_w.get("hwnd") or _w.get("id") or "") == str(target_id):
                        self.sessions.pop(_sid, None)
        if closed:
            note = "已关闭窗口「%s」" % (wtitle or target_id)
            if forced and force:
                note += "（强制结束）"
        else:
            note = ("已向窗口「%s」发送关闭请求，但窗口仍未关闭，可能有未保存内容或确认弹窗；"
                    "可先 desktop_screenshot 查看确认弹窗，不要直接 force=true。" % (wtitle or target_id))
        try:
            windows = self._windows()[:20]
        except Exception:
            windows = []
        return {"ok": True, "action": "desktop_close", "session_id": "" if closed else sid,
                "closed": bool(closed), "forced": bool(forced), "window_title": wtitle or "",
                "output": note, "summary": note, "windows": windows,
                "sessions": self.count()}

    def run(self, action, params):
        try:
            fn = {
                "desktop_close": self.close_window,
                "desktop_launch": self.launch, "desktop_screenshot": self.screenshot,
                "desktop_click": self.click, "desktop_type": self.type_text,
                "desktop_key": self.key, "desktop_windows": self.windows_list,
                "desktop_focus": self.focus, "desktop_drag": self.drag,
                "desktop_scroll": self.scroll, "desktop_double_click": self.double_click,
                "desktop_key_combo": self.key_combo,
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
    """云端工具机最多 5 个工具任务并行执行；不同浏览器会话各自独立通道。"""
    import concurrent.futures

    tops = TerminalOps(os_name, max_sessions=16, idle_timeout=14400)
    dops = DesktopOps(os_name)
    pops = ProjectOps()
    validate_op = ValidateOps()
    sync_op = TaskSync()
    pmops = PortMapOps()
    SERVICES["ops"] = {"browser": None, "terminal": tops, "desktop": dops, "project": pops,
                       "validate": validate_op, "sync": sync_op, "portmap": pmops}
    STATE["sessions"] = 0
    state_lock = threading.Lock()
    active = [0]
    browser_sessions = [0]

    def _start_job(job):
        with state_lock:
            active[0] += 1
            STATE["busy"] = True
            STATE["job"] = job.get("job_id", "")
        return time.time()

    def _finish_job(job, out, started):
        out = out if isinstance(out, dict) else {"ok": False, "error": "工具机没有返回结果"}
        out["elapsed"] = round(time.time() - started, 2)
        out["worker_id"] = STATE["worker_id"]
        with state_lock:
            if not out.get("ok"):
                STATE["last_error"] = (out.get("error") or "")[:300]
            else:
                STATE["last_error"] = ""
            active[0] = max(0, active[0] - 1)
            STATE["busy"] = active[0] > 0
            STATE["job"] = ""
            STATE["done"] += 1
        job["result"] = out
        job["event"].set()

    def _run_general(job):
        started = _start_job(job)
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
                out = {"ok": False, "error": "不支持的工具动作: %s" % action}
            try:
                STATE["sessions"] = browser_sessions[0] + tops.count() + dops.count()
            except Exception:
                pass
        except Exception as e:
            out = {"ok": False, "error": ("工具机异常：" + str(e))[:400],
                   "worker_id": STATE["worker_id"]}
        _finish_job(job, out, started)

    BROWSER_ACTS = {"navigate", "screenshot", "click", "type", "press", "scroll", "back",
                    "close", "hover", "drag", "swipe", "select", "wait", "info", "verify"}
    browser_qs = [queue.Queue() for _ in range(5)]
    browser_map = {}
    browser_map_lock = threading.Lock()
    browser_rr = [0]

    def _browser_worker(lane, q):
        bops = BrowserOps(max_sessions=2, idle_timeout=300)
        while True:
            job = q.get()
            if job is None:
                break
            started = _start_job(job)
            try:
                action = job.get("action") or ""
                params = job.get("params") or {}
                out = bops.run(action, params)
                sid = (out or {}).get("session_id") if isinstance(out, dict) else ""
                if sid:
                    with browser_map_lock:
                        if action == "close":
                            browser_map.pop(sid, None)
                        else:
                            browser_map[sid] = lane
                try:
                    browser_sessions[0] = bops.count()
                    STATE["sessions"] = browser_sessions[0] + tops.count() + dops.count()
                except Exception:
                    pass
            except Exception as e:
                out = {"ok": False, "error": ("工具机浏览器异常：" + str(e))[:400],
                       "worker_id": STATE["worker_id"]}
            _finish_job(job, out, started)

    for _lane in range(len(browser_qs)):
        threading.Thread(target=_browser_worker, args=(_lane, browser_qs[_lane]),
                         name="worker-browser-%d" % _lane, daemon=True).start()

    def _dispatch_browser(job):
        params = job.get("params") or {}
        sid = str(params.get("session_id") or "")
        with browser_map_lock:
            if sid and sid in browser_map:
                lane = browser_map[sid]
            else:
                lane = browser_rr[0] % len(browser_qs)
                browser_rr[0] += 1
        browser_qs[lane].put(job)

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=5, thread_name_prefix="worker-job")
    try:
        while not STOP.is_set():
            try:
                job = JOBS.get(timeout=1)
            except queue.Empty:
                continue
            if job is None:
                break
            action = str(job.get("action") or "")
            if action in BROWSER_ACTS:
                _dispatch_browser(job)
            else:
                pool.submit(_run_general, job)
    finally:
        pool.shutdown(wait=False)
        for _q in browser_qs:
            _q.put(None)


def submit_job(action, params, timeout=180):
    """MCP / HTTP 调用入口：把动作排进并发队列（最多 5 个同时执行），等结果返回。"""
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
