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
try:
    import pty as _pty_mod
    import fcntl as _fcntl_mod
    import termios as _termios_mod
except Exception:  # Windows
    _pty_mod = None
    _fcntl_mod = None
    _termios_mod = None

from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from browser_ops import BrowserOps  # noqa: E402
from task_sync import TaskSync  # noqa: E402
from validate_ops import ValidateOps  # noqa: E402
import mcp_server  # noqa: E402
import mcp_aggregate  # noqa: E402

IS_WIN = os.name == "nt"
WIN_WORK_DIR = r"C:\workspace\neswork"
WIN_ROOT = r"C:\workspace"
WIN_BASH = ""
WIN_BIN_DIR = os.path.join(WIN_ROOT, "bin")
WIN_SSH = ""


def setup_windows_env():
    """Windows 启动准备：DPI 感知、原生工作目录、Git Bash / ssh / sshpass 探测与 python3 兼容。"""
    global WIN_BASH, WIN_SSH
    if not IS_WIN:
        return
    try:
        from win_native import enable_dpi_awareness
        enable_dpi_awareness()
    except Exception:
        pass
    # 中文包兜底：workflow 已装过一次，这里再检查一遍，缺字体就本地安装
    try:
        _font = r"C:\Windows\Fonts\NotoSansSC-Regular.otf"
        _ps1 = os.path.join(os.path.dirname(os.path.abspath(__file__)), "install_zh.ps1")
        if not os.path.exists(_font) and os.path.exists(_ps1):
            subprocess.run(["powershell", "-ExecutionPolicy", "Bypass", "-NoProfile", "-File", _ps1],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180)
    except Exception:
        pass
    for d in (WIN_ROOT, os.path.join(WIN_ROOT, "neswork"), os.path.join(WIN_ROOT, "nesbuild"),
              os.path.join(WIN_ROOT, "nesshot"), os.path.join(WIN_ROOT, "nesattach"),
              os.path.join(WIN_ROOT, "nesattach", "github"), os.path.join(WIN_ROOT, "projects"),
              WIN_BIN_DIR):
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            pass
    candidates = [
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
        r"C:\Program Files (x86)\Git\bin\bash.exe",
    ]
    for c in candidates:
        if os.path.isfile(c):
            WIN_BASH = c
            break
    if not WIN_BASH:
        w = shutil.which("bash")
        if w and "system32" not in w.lower():
            WIN_BASH = w
    git_root = ""
    if WIN_BASH:
        git_root = os.path.dirname(os.path.dirname(WIN_BASH)) if "\\bin\\" in WIN_BASH.lower() else ""
    # 找 ssh 可执行文件：Windows runner 的默认 PATH 不一定带 Git usr/bin
    for cand in (os.path.join(git_root, "usr", "bin", "ssh.exe") if WIN_BASH else "",
                 r"C:\Windows\System32\OpenSSH\ssh.exe",
                 shutil.which("ssh") or ""):
        if cand and os.path.isfile(cand):
            WIN_SSH = cand
            break
    # 确保 sshpass 可用（工作流通常已预装；缺失时兜底下载到工作 bin）
    try:
        sp = os.path.join(WIN_BIN_DIR, "sshpass.exe")
        if not os.path.exists(sp):
            import urllib.request, zipfile, io
            url = "https://github.com/chuccp/win-sshpass/releases/download/v1.0.2/win-sshpass-v1.0.2-amd64.zip"
            with urllib.request.urlopen(url, timeout=25) as r:
                raw = r.read()
            zf = zipfile.ZipFile(io.BytesIO(raw))
            for name in zf.namelist():
                if name.lower().endswith("win-sshpass.exe"):
                    with open(sp, "wb") as f:
                        f.write(zf.read(name))
                    break
    except Exception:
        pass
    # Git Bash 默认没有 python3 命令：放一个 shell shim，调用 Windows 的 python
    try:
        py3 = os.path.join(WIN_BIN_DIR, "python3")
        if not os.path.exists(py3):
            with open(py3, "w", encoding="utf-8", newline="\n") as f:
                f.write('#!/bin/sh\nexec python "$@"\n')
            try:
                os.chmod(py3, 0o755)
            except Exception:
                pass
        pip3 = os.path.join(WIN_BIN_DIR, "pip3")
        if not os.path.exists(pip3):
            with open(pip3, "w", encoding="utf-8", newline="\n") as f:
                f.write('#!/bin/sh\nexec python -m pip "$@"\n')
            try:
                os.chmod(pip3, 0o755)
            except Exception:
                pass
    except Exception:
        pass


# MCP 聚合网关：Playwright MCP + Filesystem MCP + Desktop Commander MCP + 原生工具
MCP_WORKDIR = (WIN_WORK_DIR if IS_WIN else
               os.path.abspath(os.path.join(tempfile.gettempdir(), "newera-projects")))

VERSION = "1.7.0"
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
ATTACH_DIR = os.environ.get("NES_ATTACH_DIR", r"C:\workspace\nesattach" if IS_WIN else "/root/nesattach")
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
        self.bg_pids = set()
        self.lock = threading.RLock()
        self.bash = ""
        if os_name == "windows":
            setup_windows_env()
            self.bash = WIN_BASH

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

    def _kill_pid(self, pid):
        try:
            pid = int(pid or 0)
            if pid <= 1:
                return
            if IS_WIN:
                import win_native
                win_native.kill_pid(pid)
            else:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except Exception:
                    os.kill(pid, signal.SIGKILL)
        except Exception:
            pass

    def shutdown(self):
        """回收本任务所有终端会话与后台服务进程。"""
        with self.lock:
            pids = list(self.bg_pids)
            self.bg_pids.clear()
            sids = list(self.sessions)
        for pid in pids:
            self._kill_pid(pid)
        for sid in sids:
            self._drop(sid)

    def _new(self):
        self._cleanup()
        sid = "t_" + uuid.uuid4().hex[:12]
        d = tempfile.mkdtemp(prefix="s_", dir=self.root)
        # 终端默认就在项目工作目录里（Linux /root/neswork，Windows C:\workspace\neswork），
        # 不把工具机临时目录暴露给模型。
        be_win = self.os_name == "windows"
        work = ((WIN_WORK_DIR if os.path.isdir(WIN_WORK_DIR) else d) if be_win
                else ("/root/neswork" if os.path.isdir("/root/neswork") else d))
        self.sessions[sid] = {"dir": d, "cwd": work, "created": time.time(), "last": time.time()}
        return sid, self.sessions[sid]

    @staticmethod
    def _win_map_path(path):
        p = str(path or "")
        if IS_WIN:
            low = p.lower()
            for posix, win in (("/root/neswork", WIN_WORK_DIR),
                               ("/root/nesbuild", os.path.join(WIN_ROOT, "nesbuild")),
                               ("/root/nesshot", os.path.join(WIN_ROOT, "nesshot")),
                               ("/root/nesattach", os.path.join(WIN_ROOT, "nesattach"))):
                if low == posix or low.startswith(posix + "/"):
                    return win + p[len(posix):].replace("/", os.sep)
        return p

    def _resolve_cwd(self, s, cwd):
        if not cwd:
            return s["cwd"]
        cwd = self._win_map_path(str(cwd))
        if not os.path.isabs(cwd):
            cwd = os.path.join(s["cwd"], cwd)
        real = os.path.realpath(cwd)
        root = os.path.realpath(self.root)
        allowed = [root]
        extras = ((WIN_WORK_DIR, os.path.join(WIN_ROOT, "nesbuild"),
                   os.path.join(WIN_ROOT, "nesshot"), os.path.join(WIN_ROOT, "nesattach"))
                  if IS_WIN else ("/root/neswork", "/root/nesbuild", "/root/nesshot", "/root/nesattach"))
        for extra in extras:
            if os.path.exists(extra):
                allowed.append(os.path.realpath(extra))
        if not any(real == base or real.startswith(base + os.sep) for base in allowed):
            raise ValueError("cwd 必须位于工具机会话目录或项目工作目录内")
        if not os.path.isdir(real):
            os.makedirs(real, exist_ok=True)
        # 保留工作目录逻辑路径，不要把软链接解析成临时目录
        return os.path.abspath(cwd)

    def _env(self, s):
        env = {}
        for k, v in os.environ.items():
            if SECRET_KEY_RE.search(k):
                continue
            env[k] = v
        if not IS_WIN:
            env["HOME"] = s["dir"]
            env["TMPDIR"] = s["dir"]
        else:
            # Windows 下 Git Bash 需要访问用户目录中的 .ssh / git 配置；
            # 临时文件仍走系统 TEMP，python3 shim 目录放最前。
            env["PATH"] = WIN_BIN_DIR + os.pathsep + env.get("PATH", "")
        env["TEMP"] = s["dir"]
        env["TMP"] = s["dir"]
        env["LANG"] = "C.UTF-8"
        env["LC_ALL"] = "C.UTF-8"
        env["TERM"] = "dumb"
        env["NEWERA_AI_TERM"] = "1"
        # Python/文件工具用 Windows 原生反斜杠路径，Git Bash 命令用正斜杠路径
        env["NES_WORKDIR"] = WIN_WORK_DIR if IS_WIN else "/root/neswork"
        env["NES_WORKDIR_SH"] = "C:/workspace/neswork" if IS_WIN else "/root/neswork"
        env["NES_ROOT"] = WIN_ROOT if IS_WIN else "/root"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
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
        background = bool(params.get("background"))
        if self.os_name == "windows":
            if shell in ("powershell", "ps", "ps1"):
                argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; " + cmd]
                shell_name = "powershell"
            elif shell in ("cmd", "cmd.exe"):
                argv = ["cmd.exe", "/d", "/s", "/c", "chcp 65001 >nul & " + cmd]
                shell_name = "cmd"
            elif self.bash:
                # 默认走 Git Bash，Linux 风格的命令/路径/管道与主站工作区脚本直接通用
                argv = [self.bash, "-lc", cmd]
                shell_name = "bash"
            else:
                argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; " + cmd]
                shell_name = "powershell"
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
            log_dir = ((os.path.join(WIN_ROOT, "nesbuild") if os.path.isdir(os.path.join(WIN_ROOT, "nesbuild"))
                        else s["dir"]) if IS_WIN
                       else ("/root/nesbuild" if os.path.isdir("/root/nesbuild") else s["dir"]))
            try:
                os.makedirs(log_dir, exist_ok=True)
            except Exception:
                log_dir = s["dir"]
            log_path = os.path.join(log_dir, "nesbg-%s.log" % sid)
            try:
                log_f = open(log_path, "ab", buffering=0)
                popen_kw = dict(cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=log_f,
                                stderr=subprocess.STDOUT, close_fds=True)
                if IS_WIN:
                    popen_kw["creationflags"] = (subprocess.CREATE_NEW_PROCESS_GROUP |
                                                 getattr(subprocess, "CREATE_NO_WINDOW", 0))
                else:
                    popen_kw["start_new_session"] = True
                p = subprocess.Popen(argv, **popen_kw)
                log_f.close()
            except Exception as e:
                return {"ok": False, "error": "后台启动失败：%s" % str(e)[:300], "session_id": sid}
            s["cwd"] = cwd
            s["last"] = time.time()
            try:
                self.bg_pids.add(int(p.pid))
            except Exception:
                pass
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
            run_kw = dict(cwd=cwd, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)
            if IS_WIN:
                run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            p = subprocess.run(argv, **run_kw)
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
    """桌面应用操作：Linux 用 X11/pyautogui，Windows 用 Win32 原生窗口层。"""
    def __init__(self, os_name):
        self.os_name = os_name
        self.sessions = {}
        self.lock = threading.RLock()
        self._pg = None
        self._clip = None
        self._wn = None
        self.last_meta = {}
        self._shot_md5 = {}   # 每个会话上一张截图的指纹，用来判断点击/按键有没有生效
        if os_name == "windows":
            setup_windows_env()
            try:
                import win_native as _wn
                self._wn = _wn
                self._wn.enable_dpi_awareness()
            except Exception as e:
                print("[win-native] init failed: %s" % str(e)[:200], flush=True)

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
        if self.os_name != "windows" or not self._wn:
            return
        try:
            for w in self._wn.list_windows():
                low = (w.get("title") or "").lower()
                if any(x in low for x in ("hosted-compute-agent", "hostedcomputeagent", "github")):
                    try:
                        subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                                        "(New-Object -ComObject WScript.Shell).SendKeys('%%n')"],
                                       timeout=2, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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
            if self._wn:
                return self._wn.active_window()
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
        if self.os_name == "windows":
            if not self._wn:
                return (None, (0, 0))
            hwnd = (win or {}).get("hwnd")
            if not hwnd:
                act = self._active_window()
                hwnd = (act or {}).get("hwnd")
            if hwnd:
                cap = self._wn.capture_window(int(hwnd))
                if cap:
                    img, meta = cap
                    self.last_meta = meta
                    b64, size = self._wn.encode_png(img)
                    return b64, tuple(size)
                # 指定窗口抓取失败时绝不退回整屏截图，避免把桌面当成窗口
                return (None, (0, 0))
            # 只有当前确实没有任何应用窗口时才允许全屏
            try:
                img = self._wn.capture_full_screen()
                b64, size = self._wn.encode_png(img)
                self.last_meta = {"hwnd": 0, "x": 0, "y": 0, "w": size[0], "h": size[1],
                                  "capture": "full-screen"}
                return b64, tuple(size)
            except Exception:
                return (None, (0, 0))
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

    def _norm_sid(self, sid):
        """把模型可能传进来的 session_id 规整成字符串，并过滤掉不属于桌面会话的值。"""
        if isinstance(sid, dict):
            sid = sid.get("session_id") or sid.get("sid") or sid.get("id") or ""
        elif isinstance(sid, (list, tuple)):
            sid = sid[0] if sid else ""
        sid = str(sid or "").strip()
        if not sid or not sid.startswith("d_"):
            return ""
        return sid if sid in self.sessions else ""

    def _latest_sid(self):
        with self.lock:
            if not self.sessions:
                return ""
            return max(self.sessions,
                       key=lambda k: (self.sessions[k].get("last")
                                      or self.sessions[k].get("created") or 0))

    def _get_window(self, sid):
        sid = self._norm_sid(sid)
        with self.lock:
            s = self.sessions.get(sid or "")
            win = (s or {}).get("window")
            if s is not None:
                s["last"] = time.time()
            elif self.sessions:
                # 模型常传错 session_id（例如把终端会话号拿来点窗口）：
                # 这里回退到最近打开的桌面会话，避免整轮卡在“没有可点击的窗口”。
                latest = max(self.sessions,
                             key=lambda k: (self.sessions[k].get("last")
                                            or self.sessions[k].get("created") or 0))
                s = self.sessions[latest]
                sid = latest
                win = (s or {}).get("window")
        if self.os_name == "windows" and win and win.get("hwnd") and self._wn:
            info = self._wn.window_info(win["hwnd"])
            if info:
                if s is not None:
                    with self.lock:
                        s["window"] = info
                return info
        return win

    def _win_for_sessions(self, sid=""):
        """按会话 pid 找窗口，避免点到前台别的程序（终端等）。"""
        if not self._wn:
            return None
        s = (self.sessions or {}).get(self._norm_sid(sid) or "") or {}
        pid = int(s.get("pid") or 0)
        try:
            wins = self._wn.list_windows()
        except Exception:
            wins = []
        if pid:
            own = [w for w in wins if int(w.get("pid") or 0) == pid and w.get("w", 0) >= 30]
            if own:
                own.sort(key=lambda w: -(w["w"] * w["h"]))
                return own[0]
        try:
            items = sorted((self.sessions or {}).items(),
                           key=lambda kv: ((kv[1] or {}).get("last") or (kv[1] or {}).get("created") or 0),
                           reverse=True)
        except Exception:
            items = []
        for _sid, v in items:
            hwnd = int((((v or {}).get("window")) or {}).get("hwnd") or 0)
            if hwnd:
                info = self._wn.window_info(hwnd)
                if info:
                    return info
        return None

    def _title_matches(self, app, title):
        low = (title or "").lower()
        app = str(app or "").lower()
        aliases = {
            "notepad": ("notepad", "记事本", "无标题"),
            "text": ("notepad", "记事本", "无标题"),
            "calculator": ("calc", "calculator", "计算器"),
            "calc": ("calc", "calculator", "计算器"),
            "files": ("explorer", "文件资源管理器", "file explorer"),
            "explorer": ("explorer", "文件资源管理器", "file explorer"),
            "writer": ("writer", "word", "wordpad", "写字板"),
            "paint": ("paint", "画图", "mspaint"),
            "chrome": ("chrome", "chromium", "谷歌浏览器"),
            "edge": ("edge", "microsoft edge"),
        }
        keys = aliases.get(app, (app,))
        return any(k in low for k in keys)

    def _windows(self):
        bad = ("hosted-compute-agent", "hostedcomputeagent", "github", "system properties", "program manager")
        if self.os_name == "windows":
            if not self._wn:
                return []
            titles = []
            for w in self._wn.list_windows():
                t = w.get("title") or ""
                if t and not any(b in t.lower() for b in bad) and t not in titles:
                    titles.append(t)
            return titles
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

    def _focus(self, title, hwnd=0):
        if self.os_name == "windows":
            if not self._wn:
                return None
            win = self._wn.find_window(title, hwnd)
            if not win:
                return None
            self._wn.activate_window(win["hwnd"])
            time.sleep(0.35)
            return self._wn.window_info(win["hwnd"]) or win
        if not title:
            return None
        try:
            subprocess.run(["xdotool", "search", "--onlyvisible", "--name", title, "windowactivate"],
                           capture_output=True, timeout=5)
        except Exception:
            pass
        return None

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
                import io as _io
                img = Image.open(_io.BytesIO(raw))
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
        data, size = (shot if isinstance(shot, tuple) else (shot, (0, 0)))
        out = {"ok": True, "action": action, "session_id": sid,
               "screenshot_b64": data or "", "screen": [size[0], size[1]],
               "windows": self._windows()[:20], "sessions": self.count()}
        if not data:
            out["screenshot_error"] = "无法截取目标窗口"
        if win:
            out["window_title"] = win.get("title", "")
            if self.os_name == "windows" and win.get("hwnd"):
                out["window_id"] = win.get("id") or str(win["hwnd"])
                out["hwnd"] = int(win["hwnd"])
                out["window_rect"] = [win.get("x", 0), win.get("y", 0), win.get("w", 0), win.get("h", 0)]
                out["client_rect"] = [win.get("cx", 0), win.get("cy", 0), win.get("cw", 0), win.get("ch", 0)]
                out["dpi_scale"] = win.get("scale", 1.0)
                if self.last_meta.get("hwnd") == win.get("hwnd"):
                    out["capture"] = self.last_meta.get("capture", "")
        try:
            elements = self._ocr_elements(data or "")
            if elements:
                out["elements"] = elements
        except Exception:
            pass
        # 操作前后画面是否变化：点击没生效时直接告诉模型，别让它原地重试
        try:
            import hashlib
            _key = str(sid or "default")
            if data:
                _md5 = hashlib.md5(str(data).encode()).hexdigest()
                _prev = self._shot_md5.get(_key)
                out["screen_changed"] = True if _prev is None else (_prev != _md5)
                self._shot_md5[_key] = _md5
                if _prev and _prev == _md5 and action in (
                        "desktop_click", "desktop_key", "desktop_type", "desktop_drag", "desktop_scroll"):
                    out["hint"] = ("操作后画面没有变化，可能没点中目标：重新看截图确认位置；"
                                   "或用 desktop_key 的 tab/enter/space 走键盘；"
                                   "或先 desktop_focus 激活窗口再点击；不要重复点同一坐标")
        except Exception:
            pass
        if extra:
            out.update(extra)
        try:
            if self.os_name == "windows" and self._wn and win and win.get("pid"):
                cnt = len(self._wn.windows_of_pid(int(win["pid"])))
                if cnt >= 2:
                    out["program_windows"] = cnt
                    if out.get("scope") != "all":
                        out["note"] = ("该程序当前有 %d 个窗口。本图按点击坐标口径只画当前窗口；"
                                       "要确认多窗口效果（比如关一个弹两个）请再调 desktop_screenshot，"
                                       "scope 留空即自动合成全部窗口。" % cnt)
        except Exception:
            pass
        return out

    def _win_point(self, win, x, y):
        """把截图内相对坐标换算成屏幕物理像素；同时处理窗口移动/DPI/图片缩放。"""
        info = self._wn.window_info(win.get("hwnd")) or win
        shot_w = info.get("w", 1) or 1
        shot_h = info.get("h", 1) or 1
        meta = self.last_meta or {}
        if meta.get("hwnd") == info.get("hwnd"):
            size = meta.get("shot_size") or [shot_w, shot_h]
            shot_w, shot_h = max(1, size[0]), max(1, size[1])
        info = self._wn._ensure_on_screen(info.get("hwnd")) or info
        sx = float(info.get("x", 0)) + float(x) * float(info.get("w", shot_w) or shot_w) / shot_w
        sy = float(info.get("y", 0)) + float(y) * float(info.get("h", shot_h) or shot_h) / shot_h
        return sx, sy, info

    def _prepare_win(self, sid, params=None):
        win = self._get_window(sid)
        if not win:
            hwnd = int((params or {}).get("hwnd") or (params or {}).get("window_id") or 0)
            if hwnd and self._wn:
                win = self._wn.window_info(hwnd)
        if not win:
            win = self._win_for_sessions(sid)
        if not win:
            win = self._active_window()
        if win and self._wn:
            # 目标窗口必须属于本会话启动的进程，避免点到前台的终端/别的程序
            _s = (self.sessions or {}).get(self._norm_sid(sid) or "") or {}
            _pid = int(_s.get("pid") or 0)
            if _pid and int(win.get("pid") or 0) and int(win.get("pid")) != _pid:
                _own = self._win_for_sessions(sid)
                if _own and int(_own.get("pid") or 0) == _pid:
                    win = _own
            self._wn.activate_window(win["hwnd"])
            time.sleep(0.16)
            fresh = self._wn.window_info(win["hwnd"])
            if fresh:
                win = fresh
                if sid:
                    with self.lock:
                        s = self.sessions.get(sid)
                        if s:
                            s["window"] = win
        return win

    def launch(self, params):
        app = str(params.get("app") or "").strip()
        if self.os_name == "windows":
            if not self._wn:
                return {"ok": False, "error": "Windows 原生桌面层未初始化", "sessions": self.count()}
            before = {w["hwnd"] for w in self._wn.list_windows()}
            proc, exe, arg_list, err = self._wn.launch_process(params)
            if err or not proc:
                return {"ok": False, "action": "desktop_launch", "error": err or "启动失败",
                        "sessions": self.count()}
            hint_title = str(params.get("title") or "").strip()
            app_key = (app or os.path.splitext(os.path.basename(exe))[0]).lower()
            wait_s = float(params.get("window_wait") or params.get("wait") or 10.0)
            wait_s = min(30.0, max(2.0, wait_s))
            deadline = time.time() + wait_s
            found = None
            while time.time() < deadline:
                wins = [w for w in self._wn.list_windows(include_minimized=False)
                        if w.get("title") and w["w"] >= 30 and w["h"] >= 30]
                new_wins = [w for w in wins if w["hwnd"] not in before]
                pool = new_wins or []
                if hint_title:
                    named = [w for w in pool if hint_title.lower() in w["title"].lower()]
                    if named:
                        pool = named
                if not pool:
                    named = [w for w in wins if self._title_matches(app_key, w["title"])]
                    if named and not new_wins:
                        pool = named
                if not pool:
                    # 有些程序（calc/explorer/商店应用）启动器进程会立刻退出，但窗口随后出现，
                    # 因此不因 proc.poll() 提前结束，统一等到窗口出现或超时。
                    time.sleep(0.22)
                    continue
                # 优先启动进程自己的窗口，否则选面积最大的新窗口
                own = [w for w in pool if w.get("pid") == proc.pid]
                pick = (own or pool)
                pick.sort(key=lambda w: -(w["w"] * w["h"]))
                found = pick[0]
                break
            if not found:
                return {"ok": False, "action": "desktop_launch",
                        "error": "应用进程已启动（pid %s），但在 %d 秒内没有检测到窗口；请确认程序是否会创建可见窗口" % (proc.pid, int(wait_s)),
                        "pid": proc.pid, "exe": exe, "args": arg_list, "sessions": self.count()}
            self._wn.activate_window(found["hwnd"])
            time.sleep(0.4)
            win = self._wn._ensure_on_screen(found["hwnd"]) or self._wn.window_info(found["hwnd"]) or found
            sid = "d_" + uuid.uuid4().hex[:12]
            with self.lock:
                self.sessions[sid] = {"created": time.time(), "app": app_key or exe,
                                      "window": win, "pid": proc.pid, "exe": exe}
            shot = self._shot(win)
            extra = {"app": app or os.path.basename(exe), "exe": exe, "args": arg_list,
                     "pid": proc.pid, "hwnd": win["hwnd"],
                     "capture": self.last_meta.get("capture", "")}
            return self._result("desktop_launch", sid, shot, extra, win=win)
        # Linux 原逻辑
        mapping = {
            "calculator": ["galculator"], "calc": ["galculator"],
            "notepad": ["mousepad"], "text": ["mousepad"],
            "files": ["pcmanfm"], "explorer": ["pcmanfm"],
            "writer": ["libreoffice", "--writer"],
            "chrome": ["google-chrome", "--start-maximized"],
        }
        app = app.lower()
        if app not in mapping:
            return {"ok": False, "error": "不支持的应用，可用：" + "、".join(sorted(set(mapping))), "sessions": self.count()}
        env = self._env_display()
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
        win = self._get_window(sid) or (None if sid else self._active_window())
        if self.os_name == "windows" and sid and not win:
            return {"ok": False, "action": "desktop_screenshot", "session_id": sid,
                    "error": "目标窗口已关闭或不存在，请重新 desktop_launch 或 desktop_focus",
                    "sessions": self.count()}
        if sid and win:
            with self.lock:
                s = self.sessions.get(sid)
                if s:
                    s["window"] = win
        scope = str(params.get("scope") or params.get("range") or "auto").strip().lower()
        if scope in ("", "auto", "default"):
            scope = "auto"
        shot, meta = self._shot_scope(win, scope, crop=params.get("crop"),
                                     trim=bool(params.get("trim")))
        if meta.get("scope") == "all":
            win = None
        return self._result("desktop_screenshot", sid or "d_desktop", shot, meta, win=win)

    def _shot_scope(self, win, scope="auto", crop=None, trim=False):
        """按 scope 决定截图范围：window=当前窗口，all=同一程序全部窗口拼图，auto=多窗口时拼图，screen=整屏。"""
        scope = str(scope or "auto").lower()
        if self.os_name != "windows" or not self._wn:
            return self._shot(win, crop, trim), {"scope": "window", "window_count": 1}
        if scope in ("screen", "full", "desktop"):
            try:
                img = self._wn.capture_full_screen()
                b64, size = self._wn.encode_png(img)
                self.last_meta = {"hwnd": 0, "shot_size": list(size), "capture": "full-screen"}
                return (b64, tuple(size)), {"scope": "screen",
                                            "desktop": self._wn.desktop_state()}
            except Exception:
                return self._shot(win, crop, trim), {"scope": "window", "window_count": 1}
        pid = int((win or {}).get("pid") or 0)
        if pid and scope in ("all", "auto"):
            try:
                wins = [w for w in self._wn.windows_of_pid(pid) if not w.get("minimized")]
            except Exception:
                wins = []
            if len(wins) >= 2:
                try:
                    img, umeta = self._wn.capture_windows(wins)
                except Exception:
                    img, umeta = None, {}
                if img is not None:
                    b64, size = self._wn.encode_png(img)
                    self.last_meta = {"hwnd": 0, "shot_size": list(size), "capture": "union"}
                    return (b64, tuple(size)), {"scope": "all", "window_count": len(wins),
                                                "union": umeta, "program_windows": len(wins)}
        return self._shot(win, crop, trim), {"scope": "window", "window_count": 1}

    def env_op(self, params):
        """独立桌面：create=建一个干净桌面并切过去，leave=切回默认桌面，status=看状态。"""
        action = str(params.get("action") or params.get("op") or "status").strip().lower()
        if self.os_name != "windows" or not self._wn:
            return {"ok": False, "action": "desktop_env",
                    "error": "独立桌面仅在 Windows 工具机可用"}
        name = str(params.get("name") or "NES-App").strip() or "NES-App"
        if action in ("create", "enter", "open", "on"):
            ok, err = self._wn.create_desktop(name)
            if not ok:
                return {"ok": False, "action": "desktop_env", "error": err}
            ok2, err2 = self._wn.switch_desktop(name)
            if not ok2:
                return {"ok": False, "action": "desktop_env",
                        "error": "桌面已创建但切换失败：%s" % err2}
            shot = (None, (0, 0))
            try:
                if self._windows():
                    shot = self._shot(None)
            except Exception:
                pass
            return self._result("desktop_env", "d_env", shot,
                                {"desktop": name, "desktop_active": True, "op": "create"})
        if action in ("leave", "off", "default", "exit", "close"):
            ok, err = self._wn.switch_default_desktop()
            if not ok:
                return {"ok": False, "action": "desktop_env", "error": err,
                        "sessions": self.count()}
            if str(params.get("close") or "").lower() in ("1", "true", "yes", "on"):
                self._wn.close_desktop()
            return {"ok": True, "action": "desktop_env", "op": "leave",
                    "desktop_active": False, "desktop": self._wn.desktop_state(),
                    "sessions": self.count()}
        return {"ok": True, "action": "desktop_env", "op": "status",
                "desktop": self._wn.desktop_state(), "sessions": self.count()}

    def click(self, params):
        sid = params.get("session_id")
        x = float(params.get("x") or 0)
        y = float(params.get("y") or 0)
        if self.os_name == "windows":
            if not self._wn:
                return {"ok": False, "error": "Windows 原生桌面层未初始化"}
            win = self._prepare_win(sid, params)
            if not win:
                return {"ok": False, "action": "desktop_click", "error": "没有可点击的窗口", "sessions": self.count()}
            sx, sy, win = self._win_point(win, x, y)
            self._wn.click(sx, sy, "left", 1)
            time.sleep(0.35)
            return self._result("desktop_click", sid, self._shot(win),
                                {"clicked_at": [round(sx, 1), round(sy, 1)]}, win=win)
        win = self._get_window(sid) or self._active_window()
        if win and win.get("id"):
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
        sid = params.get("session_id")
        x1 = float(params.get("x") or 0); y1 = float(params.get("y") or 0)
        x2 = float(params.get("to_x") if params.get("to_x") is not None else x1 + 200)
        y2 = float(params.get("to_y") if params.get("to_y") is not None else y1)
        duration = float(params.get("duration") or 0.45)
        if self.os_name == "windows":
            if not self._wn:
                return {"ok": False, "error": "Windows 原生桌面层未初始化"}
            win = self._prepare_win(sid, params)
            if not win:
                return {"ok": False, "action": "desktop_drag", "error": "没有目标窗口"}
            sx1, sy1, win = self._win_point(win, x1, y1)
            sx2, sy2, win = self._win_point(win, x2, y2)
            self._wn.drag(sx1, sy1, sx2, sy2, duration)
            time.sleep(0.35)
            return self._result("desktop_drag", sid, self._shot(win), win=win)
        win = self._get_window(sid) or self._active_window()
        pg = self._load()
        ax1, ay1 = self._abs(win, x1, y1)
        ax2, ay2 = self._abs(win, x2, y2)
        try:
            pg.moveTo(ax1, ay1, duration=0.15)
            pg.mouseDown()
            pg.moveTo(ax2, ay2, duration=duration)
            pg.mouseUp()
        except Exception as e:
            return {"ok": False, "action": "desktop_drag", "error": str(e)[:200]}
        time.sleep(0.4)
        return self._result("desktop_drag", sid, self._shot(win), win=win)

    def scroll(self, params):
        sid = params.get("session_id")
        clicks = int(params.get("clicks") or params.get("dy") or -5)
        if self.os_name == "windows":
            if not self._wn:
                return {"ok": False, "error": "Windows 原生桌面层未初始化"}
            win = self._prepare_win(sid, params)
            if not win:
                return {"ok": False, "action": "desktop_scroll", "error": "没有目标窗口"}
            if params.get("x") is not None:
                sx, sy, win = self._win_point(win, params.get("x") or 0, params.get("y") or 0)
            else:
                sx = (win.get("x") or 0) + (win.get("w") or 0) / 2.0
                sy = (win.get("y") or 0) + (win.get("h") or 0) / 2.0
            self._wn.scroll(sx, sy, clicks)
            time.sleep(0.35)
            return self._result("desktop_scroll", sid, self._shot(win), win=win)
        win = self._get_window(sid) or self._active_window()
        pg = self._load()
        if params.get("x") is not None:
            ax, ay = self._abs(win, params.get("x") or 0, params.get("y") or 0)
            pg.moveTo(ax, ay)
        pg.scroll(clicks)
        time.sleep(0.4)
        return self._result("desktop_scroll", sid, self._shot(win), win=win)

    def double_click(self, params):
        sid = params.get("session_id")
        x = float(params.get("x") or 0)
        y = float(params.get("y") or 0)
        if self.os_name == "windows":
            if not self._wn:
                return {"ok": False, "error": "Windows 原生桌面层未初始化"}
            win = self._prepare_win(sid, params)
            if not win:
                return {"ok": False, "action": "desktop_double_click", "error": "没有目标窗口"}
            sx, sy, win = self._win_point(win, x, y)
            self._wn.click(sx, sy, "left", 2, 0.12)
            time.sleep(0.35)
            return self._result("desktop_double_click", sid, self._shot(win),
                                {"clicked_at": [round(sx, 1), round(sy, 1)]}, win=win)
        win = self._get_window(sid) or self._active_window()
        pg = self._load()
        ax, ay = self._abs(win, x, y)
        pg.doubleClick(ax, ay, interval=0.12)
        time.sleep(0.4)
        return self._result("desktop_double_click", sid, self._shot(win), win=win)

    def key_combo(self, params):
        sid = params.get("session_id")
        combo = str(params.get("combo") or params.get("key") or "").strip()
        if not combo:
            return {"ok": False, "error": "combo 不能为空，例如 ctrl+c"}
        if self.os_name == "windows":
            if not self._wn:
                return {"ok": False, "error": "Windows 原生桌面层未初始化"}
            win = self._prepare_win(sid, params)
            self._wn.key_combo(combo)
            time.sleep(0.35)
            return self._result("desktop_key_combo", sid, self._shot(win), {"combo": combo}, win=win)
        win = self._get_window(sid) or self._active_window()
        keys = [k.strip().lower() for k in combo.replace(" ", "").split("+") if k.strip()]
        pg = self._load()
        pg.hotkey(*keys)
        time.sleep(0.4)
        return self._result("desktop_key_combo", sid, self._shot(win), {"combo": combo}, win=win)

    def type_text(self, params):
        sid = params.get("session_id")
        text = str(params.get("text") or "")
        if not text:
            return {"ok": False, "error": "text 不能为空", "sessions": self.count()}
        if self.os_name == "windows":
            if not self._wn:
                return {"ok": False, "error": "Windows 原生桌面层未初始化"}
            win = self._prepare_win(sid, params)
            self._wn.type_text(text, submit=bool(params.get("submit")))
            time.sleep(0.4)
            return self._result("desktop_type", sid, self._shot(win), win=win)
        win = self._get_window(sid) or self._active_window()
        pasted = False
        if win and win.get("id"):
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
        key = str(params.get("key") or "enter").strip()
        if self.os_name == "windows":
            if not self._wn:
                return {"ok": False, "error": "Windows 原生桌面层未初始化"}
            win = self._prepare_win(sid, params)
            self._wn.key_combo(key)
            time.sleep(0.35)
            return self._result("desktop_key", sid, self._shot(win), {"key": key}, win=win)
        win = self._get_window(sid) or self._active_window()
        sent = False
        if win and win.get("id"):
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
        out = {"ok": True, "action": "desktop_windows", "session_id": params.get("session_id"),
               "windows": self._windows()[:40], "sessions": self.count()}
        if self.os_name == "windows" and self._wn:
            out["details"] = [{"hwnd": w["hwnd"], "title": w["title"], "pid": w["pid"],
                               "rect": [w["x"], w["y"], w["w"], w["h"]],
                               "client_rect": [w["cx"], w["cy"], w["cw"], w["ch"]],
                               "dpi_scale": w.get("scale", 1.0),
                               "minimized": w.get("minimized", False)}
                              for w in self._wn.list_windows()[:40]]
        return out

    def focus(self, params):
        title = str(params.get("title") or "").strip()
        hwnd = int(params.get("hwnd") or params.get("window_id") or 0)
        sid = params.get("session_id")
        if self.os_name == "windows":
            if not self._wn:
                return {"ok": False, "error": "Windows 原生桌面层未初始化"}
            win = self._focus(title, hwnd)
            if not win:
                return {"ok": False, "action": "desktop_focus",
                        "error": "没有找到窗口：%s" % (title or hwnd), "sessions": self.count()}
            if sid:
                with self.lock:
                    s = self.sessions.get(sid)
                    if s:
                        s["window"] = win
            return self._result("desktop_focus", sid, self._shot(win), {"title": title}, win=win)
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
        params = dict(params or {})
        _sid = params.get("session_id")
        if isinstance(_sid, (dict, list, tuple)):
            # 模型偶尔把对象/数组塞进 session_id，先规整成桌面会话号
            params["session_id"] = self._norm_sid(_sid)
        elif isinstance(_sid, str) and _sid and not _sid.startswith("d_"):
            # 其它前缀（终端/浏览器会话）不是桌面会话，交给下面按最近窗口回退
            params["session_id"] = ""
        with self.lock:
            try:
                fn = {
                    "desktop_launch": self.launch, "desktop_screenshot": self.screenshot,
                    "desktop_click": self.click, "desktop_type": self.type_text,
                    "desktop_key": self.key, "desktop_windows": self.windows_list,
                    "desktop_focus": self.focus, "desktop_drag": self.drag,
                    "desktop_scroll": self.scroll, "desktop_double_click": self.double_click,
                    "desktop_key_combo": self.key_combo, "desktop_env": self.env_op,
                }.get(action)
                if not fn:
                    return {"ok": False, "error": "不支持的应用工具动作: %s" % action, "sessions": self.count()}
                return fn(params)
            except Exception as e:
                return {"ok": False, "action": action, "error": str(e)[:400], "sessions": self.count()}



    def shutdown(self):
        """回收本任务启动的桌面应用（按窗口和启动进程 PID 结束）。"""
        if self.os_name != "windows":
            self.sessions.clear()
            return
        # 独立桌面必须先切回默认桌面，否则用户连不回自己的桌面
        try:
            import win_native
            if win_native.desktop_state().get("active"):
                win_native.switch_default_desktop()
            win_native.close_desktop()
        except Exception:
            pass
        try:
            import win_native
        except Exception:
            win_native = None
        with self.lock:
            sessions = list(self.sessions.values())
            self.sessions.clear()
        own = os.getpid()
        killed = set()
        for s in sessions:
            cand = []
            win = s.get("window") or {}
            if win.get("pid"):
                cand.append(int(win["pid"]))
            if win.get("hwnd") and win_native:
                try:
                    info = win_native.window_info(int(win["hwnd"])) or {}
                    if info.get("pid"):
                        cand.append(int(info["pid"]))
                except Exception:
                    pass
            if s.get("pid"):
                cand.append(int(s["pid"]))
            for pid in cand:
                if pid <= 1 or pid == own or pid in killed:
                    continue
                killed.add(pid)
                try:
                    if win_native:
                        win_native.kill_pid(pid)
                except Exception:
                    pass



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
        if IS_WIN:
            os.makedirs(WIN_WORK_DIR, exist_ok=True)
            self.root = WIN_WORK_DIR
        else:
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
        if IS_WIN:
            os.makedirs(self.root, exist_ok=True)
            return self.root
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

    def _write(self, d, files, tolerant=False):
        warnings = []
        for path, content in files.items():
            full = os.path.abspath(os.path.join(d, path))
            if not full.startswith(os.path.abspath(d) + os.sep):
                continue
            try:
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with open(full, "w", encoding="utf-8") as f:
                    f.write(content)
            except PermissionError:
                # Windows 上正在运行的 exe 无法覆盖：保留旧文件，继续写其它文件
                if tolerant and os.path.exists(full):
                    warnings.append(path)
                    continue
                raise
        return warnings

    def init(self, params):
        cid = params.get("cid") or ""
        with self.lock:
            d = self._dir(cid)
            files = self._files(params)
            # 逐项清理旧文件：被占用（如正在运行的 exe）的删不掉就保留，
            # 不能像以前那样 rmtree 删一半再写失败，把源码目录整没。
            if os.path.isdir(d):
                for root, dirs, names in os.walk(d, topdown=False):
                    for name in names:
                        try:
                            os.remove(os.path.join(root, name))
                        except Exception:
                            pass
                    for dn in dirs:
                        try:
                            os.rmdir(os.path.join(root, dn))
                        except Exception:
                            pass
            os.makedirs(d, exist_ok=True)
            warnings = self._write(d, files, tolerant=True)
        return {"ok": True, "action": "project_init", "project_dir": d,
                "files": sorted(files), "count": len(files), "warnings": warnings}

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


def _ssh_bin():
    """返回可用的 ssh 可执行文件；Windows 用 Git 自带 OpenSSH，避免 PATH 缺失。"""
    if IS_WIN:
        if WIN_SSH and os.path.isfile(WIN_SSH):
            return WIN_SSH
        for cand in (r"C:\Program Files\Git\usr\bin\ssh.exe",
                     r"C:\Windows\System32\OpenSSH\ssh.exe",
                     shutil.which("ssh") or ""):
            if cand and os.path.isfile(cand):
                return cand
    return "ssh"


class PortMapOps:
    """在工具机上为 AI 的 port_map 工具建立/停止到香港的反向隧道。"""

    def __init__(self):
        self.dir = (os.path.join(tempfile.gettempdir(), "newera-portmap")
                    if IS_WIN else "/tmp/newera-portmap")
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
            if IS_WIN:
                import win_native
                return win_native.is_alive_pid(pid)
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
            if IS_WIN:
                import win_native
                win_native.kill_pid(pid)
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
            _ssh_bin(), "-N", "-i", key,
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=" + ("NUL" if IS_WIN else "/dev/null"),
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
                    stdout=ssh_stdout, stderr=ssh_stdout,
                    **({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WIN
                       else {"start_new_session": True}))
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
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=ssh_stdout,
                                    **({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WIN
                                       else {"start_new_session": True}))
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

    def stop_all(self):
        stopped = 0
        try:
            names = os.listdir(self.dir)
        except Exception:
            names = []
        ids = sorted({n.rsplit(".", 1)[0] for n in names if n.endswith(".json")})
        for mid in ids:
            try:
                self.stop({"id": mid})
                stopped += 1
            except Exception:
                pass
        return stopped

    def run(self, action, params):
        if action == "port_forward_start":
            return self.start(params or {})
        if action == "port_forward_stop":
            return self.stop(params or {})
        return {"ok": False, "error": "未知端口映射动作: %s" % action}


def _kill_workdir_processes():
    """结束命令行仍指向任务工作目录的残留进程（EXE/服务/脚本）。"""
    if not IS_WIN:
        return 0
    import json as _json
    own = os.getpid()
    protected = ("agent.py", "mcp_server", "mcp_aggregate", "sshd", "ssh.exe", "preview_tunnel")
    markers = (r"c:\workspace\neswork", r"c:\workspace\nesbuild",
               r"c:\workspace\nesshot", r"c:\workspace\nesattach")
    ps = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
          "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name,CommandLine | ConvertTo-Json -Compress")
    try:
        r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, timeout=25)
        raw = (r.stdout or b"").decode("utf-8", "replace").strip().lstrip("\ufeff")
        rows = _json.loads(raw) if raw else []
        if isinstance(rows, dict):
            rows = [rows]
    except Exception:
        rows = []
    found = []
    for row in rows:
        try:
            pid = int(row.get("ProcessId") or 0)
            name = str(row.get("Name") or "").lower()
            cmd = str(row.get("CommandLine") or "").lower()
            if pid <= 1 or pid == own:
                continue
            if not any(m in cmd for m in markers):
                continue
            if name in ("sshd.exe", "ssh.exe") or any(x in cmd for x in protected):
                continue
            found.append(pid)
        except Exception:
            continue
    killed = 0
    for pid in found[:40]:
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            killed += 1
        except Exception:
            pass
    return killed


def _task_cleanup(bops, tops, dops, pmops):
    """回收一个任务在工具机上的全部易失资源，不删除任务工作目录文件。"""
    out = {"ok": True, "action": "task_cleanup", "browser": 0, "desktop": 0,
           "terminal": 0, "portmap": 0, "leftover": 0, "errors": []}
    try:
        out["browser"] = int(bops.count())
        bops.shutdown()
    except Exception as e:
        out["errors"].append("browser: " + str(e)[:120])
    try:
        out["desktop"] = int(dops.count())
        dops.shutdown()
    except Exception as e:
        out["errors"].append("desktop: " + str(e)[:120])
    try:
        out["terminal"] = int(tops.count())
        tops.shutdown()
    except Exception as e:
        out["errors"].append("terminal: " + str(e)[:120])
    try:
        out["portmap"] = int(pmops.stop_all())
    except Exception as e:
        out["errors"].append("portmap: " + str(e)[:120])
    try:
        out["leftover"] = int(_kill_workdir_processes())
    except Exception as e:
        out["errors"].append("leftover: " + str(e)[:120])
    return out


# ---------------------------------------------------------------- 交互式终端 PTY
PTY_MGR = None
PTY_MAX_BUF = 512 * 1024
PTY_CHUNK = 128 * 1024


class PtySession:
    """一个真正跑在工具机上的伪终端会话（Linux pty / Windows ConPTY）。"""

    def __init__(self, sid, cwd, cols, rows, os_name):
        self.id = sid
        self.os_name = os_name
        self.cols = cols
        self.rows = rows
        self.cwd = cwd or (WIN_WORK_DIR if os_name == "windows" else "/root/neswork")
        self.cond = threading.Condition()
        self.buf = bytearray()
        self.start = 0          # buf[0] 在整个输出流中的绝对偏移
        self.total = 0          # 已产生的总字节数
        self.alive = True
        self.exit_code = None
        self.last_io = time.time()
        self.fd = None
        self.pid = None
        self.proc = None
        self._closed = False
        self._spawn()
        self._thread = threading.Thread(target=self._read_loop, daemon=True)
        self._thread.start()

    def _env(self):
        env = {}
        for k, v in os.environ.items():
            if SECRET_KEY_RE.search(str(k)):
                continue
            env[str(k)] = str(v)
        env["TERM"] = "xterm-256color"
        env["COLORTERM"] = "truecolor"
        env["LANG"] = "C.UTF-8"
        env["LC_ALL"] = "C.UTF-8"
        env["PS1"] = r"\[\e[1;32m\]\u@newera\[\e[0m\]:\[\e[1;34m\]\w\[\e[0m\]\$ "
        env["CHERE_INVOKING"] = "1"
        return env

    def _safe_cwd(self):
        cwd = str(self.cwd or "").strip()
        try:
            if cwd and os.path.isdir(cwd):
                return cwd
        except Exception:
            pass
        fallback = WIN_WORK_DIR if self.os_name == "windows" else "/root/neswork"
        try:
            os.makedirs(fallback, exist_ok=True)
        except Exception:
            pass
        return fallback if os.path.isdir(fallback) else (os.path.expanduser("~") or "/")

    def _set_winsize_fd(self, fd, rows, cols):
        if not _fcntl_mod or not _termios_mod:
            return
        try:
            _fcntl_mod.ioctl(fd, _termios_mod.TIOCSWINSZ,
                             struct.pack("HHHH", int(rows), int(cols), 0, 0))
        except Exception:
            pass

    def _spawn(self):
        cwd = self._safe_cwd()
        env = self._env()
        if self.os_name == "windows":
            from winpty import PtyProcess  # python 包 pywinpty
            shell = shutil.which("bash") or WIN_BASH
            if shell and os.path.isfile(shell):
                argv = [shell, "--login", "-i"]
            else:
                argv = ["powershell.exe", "-NoLogo"]
            try:
                self.proc = PtyProcess.spawn(argv, cwd=cwd, env=env,
                                             dimensions=(self.rows, self.cols))
            except TypeError:
                self.proc = PtyProcess.spawn(argv, cwd=cwd, env=env)
            try:
                self.proc.setwinsize(self.rows, self.cols)
            except Exception:
                pass
            return
        shell = shutil.which("bash") or "/bin/bash"
        if not os.path.isfile(shell):
            shell = "/bin/sh"
        pid, fd = _pty_mod.fork()
        if pid == 0:
            try:
                os.chdir(cwd)
            except Exception:
                pass
            try:
                os.execvpe(shell, [shell, "-i"], env)
            except Exception:
                os._exit(127)
        self.pid = pid
        self.fd = fd
        self._set_winsize_fd(fd, self.rows, self.cols)

    def _append(self, data):
        if not data:
            return
        with self.cond:
            self.buf.extend(data)
            self.total += len(data)
            if len(self.buf) > PTY_MAX_BUF:
                drop = len(self.buf) - PTY_MAX_BUF
                del self.buf[:drop]
                self.start += drop
            self.last_io = time.time()
            self.cond.notify_all()

    def _mark_dead(self, code=None):
        with self.cond:
            if not self.alive and self.exit_code is not None:
                return
            self.alive = False
            self.exit_code = code
            self.cond.notify_all()

    def _read_loop(self):
        code = None
        if self.os_name == "windows":
            try:
                while True:
                    try:
                        chunk = self.proc.read(8192)
                    except EOFError:
                        break
                    except Exception:
                        break
                    if not chunk:
                        break
                    if isinstance(chunk, str):
                        chunk = chunk.encode("utf-8", "replace")
                    self._append(chunk)
            finally:
                try:
                    if self.proc.isalive():
                        self.proc.terminate(force=True)
                except Exception:
                    pass
                try:
                    code = self.proc.exitstatus
                except Exception:
                    code = None
                self._mark_dead(code)
            return
        import select as _select
        try:
            while not STOP.is_set():
                try:
                    ready, _, _ = _select.select([self.fd], [], [], 0.4)
                except Exception:
                    ready = []
                if ready:
                    try:
                        chunk = os.read(self.fd, 65536)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        break
                    self._append(chunk)
                try:
                    wpid, status = os.waitpid(self.pid, os.WNOHANG)
                    if wpid == self.pid:
                        if os.WIFEXITED(status):
                            code = os.WEXITSTATUS(status)
                        elif os.WIFSIGNALED(status):
                            code = -os.WTERMSIG(status)
                        break
                except ChildProcessError:
                    break
                except Exception:
                    pass
        finally:
            try:
                os.close(self.fd)
            except Exception:
                pass
            for _ in range(25):
                try:
                    wpid, status = os.waitpid(self.pid, os.WNOHANG)
                except Exception:
                    wpid = 0
                if wpid == self.pid:
                    if os.WIFEXITED(status):
                        code = os.WEXITSTATUS(status)
                    elif os.WIFSIGNALED(status):
                        code = -os.WTERMSIG(status)
                    break
                if code is not None:
                    break
                if not self.alive and STOP.is_set():
                    break
                time.sleep(0.02)
            self.fd = None
            self._mark_dead(code)

    def write_bytes(self, data):
        if not data:
            return True
        with self.cond:
            self.last_io = time.time()
        try:
            if self.os_name == "windows":
                self.proc.write(data.decode("utf-8", "replace"))
            else:
                if self.fd is None:
                    return False
                os.write(self.fd, data)
            return True
        except Exception:
            return False

    def resize(self, cols, rows):
        self.cols = max(20, min(400, int(cols or 80)))
        self.rows = max(5, min(200, int(rows or 24)))
        with self.cond:
            self.last_io = time.time()
        try:
            if self.os_name == "windows":
                self.proc.setwinsize(self.rows, self.cols)
            else:
                if self.fd is not None:
                    self._set_winsize_fd(self.fd, self.rows, self.cols)
        except Exception:
            pass

    def read(self, since=0, timeout=15.0):
        try:
            since_i = int(since or 0)
        except Exception:
            since_i = 0
        with self.cond:
            self.last_io = time.time()
            reset = False
            if since_i <= 0:
                # 首次/新标签：先等一小会儿拿初始提示符；有历史缓冲则全量回放
                if self.total == 0 and self.alive:
                    self.cond.wait(min(float(timeout), 2.0))
                data = bytes(self.buf)
                seq = self.total
            elif since_i < self.start or since_i > self.total:
                data = bytes(self.buf)
                seq = self.total
                reset = True
            else:
                deadline = time.time() + max(0.2, min(float(timeout), 25.0))
                while self.total <= since_i and self.alive and not STOP.is_set():
                    left = deadline - time.time()
                    if left <= 0:
                        break
                    self.cond.wait(min(left, 1.0))
                if since_i < self.start:
                    data = bytes(self.buf)
                    seq = self.total
                    reset = True
                else:
                    offset = since_i - self.start
                    data = bytes(self.buf[offset:offset + PTY_CHUNK])
                    seq = since_i + len(data)
            return {
                "ok": True, "id": self.id, "seq": seq,
                "data_b64": base64.b64encode(data).decode("ascii"),
                "alive": bool(self.alive), "exit_code": self.exit_code,
                "reset": reset, "cols": self.cols, "rows": self.rows, "cwd": self.cwd,
            }

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if self.os_name == "windows":
                if self.proc and self.proc.isalive():
                    self.proc.terminate(force=True)
            elif self.pid:
                for sig in (signal.SIGTERM, signal.SIGKILL):
                    try:
                        os.killpg(self.pid, sig)
                    except Exception:
                        try:
                            os.kill(self.pid, sig)
                        except Exception:
                            pass
                    time.sleep(0.15)
                    try:
                        wpid, _ = os.waitpid(self.pid, os.WNOHANG)
                        if wpid:
                            break
                    except Exception:
                        break
        except Exception:
            pass
        self._mark_dead(self.exit_code)


class PtyManager:
    def __init__(self, os_name, max_sessions=24, idle_timeout=14400):
        self.os_name = os_name
        self.max_sessions = max_sessions
        self.idle_timeout = idle_timeout
        self.sessions = {}
        self.lock = threading.RLock()

    def _cleanup_locked(self):
        now = time.time()
        for sid, s in list(self.sessions.items()):
            if not s.alive and now - s.last_io > 60:
                s.close()
                self.sessions.pop(sid, None)
            elif s.alive and now - s.last_io > self.idle_timeout:
                s.close()
                self.sessions.pop(sid, None)
        if len(self.sessions) > self.max_sessions:
            ordered = sorted(self.sessions.items(), key=lambda kv: kv[1].last_io)
            for sid, s in ordered[:len(self.sessions) - self.max_sessions]:
                s.close()
                self.sessions.pop(sid, None)

    def open(self, params):
        sid = str(params.get("id") or "").strip()
        if not sid or len(sid) > 80 or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in sid):
            return {"ok": False, "error": "非法终端会话 ID"}
        try:
            cols = max(20, min(400, int(params.get("cols") or 100)))
            rows = max(5, min(200, int(params.get("rows") or 30)))
        except Exception:
            cols, rows = 100, 30
        cwd = str(params.get("cwd") or "").strip()
        with self.lock:
            self._cleanup_locked()
            s = self.sessions.get(sid)
            if s and s.alive:
                s.resize(cols, rows)
                return {"ok": True, "id": sid, "already": True, "cols": s.cols,
                        "rows": s.rows, "cwd": s.cwd, "pid": s.pid or 0}
            if s:
                s.close()
                self.sessions.pop(sid, None)
            try:
                s = PtySession(sid, cwd, cols, rows, self.os_name)
            except Exception as e:
                return {"ok": False, "error": "启动终端失败：%s" % (str(e) or e.__class__.__name__)[:240]}
            self.sessions[sid] = s
            return {"ok": True, "id": sid, "already": False, "cols": s.cols,
                    "rows": s.rows, "cwd": s.cwd, "pid": s.pid or 0}

    def _get(self, sid):
        with self.lock:
            return self.sessions.get(str(sid or ""))

    def read(self, params):
        s = self._get(params.get("id"))
        if not s:
            return {"ok": False, "error": "终端会话不存在"}
        try:
            timeout = float(params.get("timeout") or 15)
        except Exception:
            timeout = 15.0
        return s.read(params.get("since") or 0, timeout)

    def write(self, params):
        s = self._get(params.get("id"))
        if not s:
            return {"ok": False, "error": "终端会话不存在"}
        try:
            data = base64.b64decode(str(params.get("data_b64") or "").encode("ascii"), validate=False)
        except Exception:
            return {"ok": False, "error": "输入数据格式错误"}
        if len(data) > 2 * 1024 * 1024:
            return {"ok": False, "error": "输入过大"}
        if not s.alive:
            return {"ok": False, "error": "终端会话已结束"}
        ok = s.write_bytes(data)
        return {"ok": bool(ok), "error": "" if ok else "写入终端失败"}

    def resize(self, params):
        s = self._get(params.get("id"))
        if not s:
            return {"ok": False, "error": "终端会话不存在"}
        s.resize(params.get("cols") or 100, params.get("rows") or 30)
        return {"ok": True, "cols": s.cols, "rows": s.rows}

    def close(self, params):
        sid = str(params.get("id") or "")
        with self.lock:
            s = self.sessions.pop(sid, None)
        if s:
            s.close()
        return {"ok": True}

    def close_all(self):
        with self.lock:
            items = list(self.sessions.values())
            self.sessions.clear()
        for s in items:
            s.close()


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
            elif action == "fs_read_b64":
                out = read_file_b64(params)
            elif action == "terminal_exec":
                out = tops.run(params)
            elif action == "task_cleanup":
                out = _task_cleanup(bops, tops, dops, pmops)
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


# ---------------------------------------------------------------- 图片/二进制读取
IMG_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp"}


def read_file_b64(params):
    """读取工作区内的图片/二进制文件，返回 base64，供主站转成视觉输入。"""
    raw = str(params.get("path") or "").strip()
    if not raw:
        return {"ok": False, "error": "需要 path（图片文件的完整路径）"}
    root = WIN_ROOT if IS_WIN else "/root"
    cand = raw
    if not os.path.isabs(cand):
        base = WIN_WORK_DIR if IS_WIN else "/root/neswork"
        cand = os.path.join(base, cand)
    cand = os.path.abspath(cand)
    root_abs = os.path.abspath(root)
    if not (cand == root_abs or cand.startswith(root_abs + os.sep)):
        return {"ok": False, "error": "只能读取 %s 内的文件：%s" % (root, raw)}
    if not os.path.isfile(cand):
        dirs = ([os.path.join(root, x) for x in ("neswork", "nesbuild", "nesshot", "nesattach")]
                if IS_WIN else ["/root/neswork", "/root/nesbuild", "/root/nesshot", "/root/nesattach"])
        alt = [os.path.join(d, os.path.basename(cand)) for d in dirs
               if os.path.isfile(os.path.join(d, os.path.basename(cand)))]
        if not alt:
            return {"ok": False, "error": "文件不存在：%s" % raw}
        cand = alt[0]
    try:
        size = os.path.getsize(cand)
    except Exception as e:
        return {"ok": False, "error": "读取大小失败：%s" % e}
    limit = 12 * 1024 * 1024
    if size > limit:
        return {"ok": False, "size": size,
                "error": "文件过大（%.1f MB），上限 12 MB" % (size / 1048576.0)}
    try:
        data = open(cand, "rb").read()
    except Exception as e:
        return {"ok": False, "error": "读取失败：%s" % e}
    ext = os.path.splitext(cand)[1].lower()
    mime = IMG_MIME.get(ext) or (params.get("mime") or "application/octet-stream")
    return {"ok": True, "action": "fs_read_b64", "path": cand, "size": size, "mime": mime,
            "base64": base64.b64encode(data).decode("ascii")}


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
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/health":
            self._send(200, {
                "ok": True, "version": VERSION, "os": STATE["os"],
                "slot": STATE["slot"], "worker_id": STATE["worker_id"],
                "busy": STATE["busy"], "job": STATE["job"],
                "sessions": STATE["sessions"], "done": STATE["done"],
                "uptime": int(time.time() - STATE["started"]), "last_error": STATE["last_error"],
                "mcp": True, "mcp_path": "/mcp", "pty": True,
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
        elif path == "/download":
            self._download()
        elif path == "/pty/read":
            self._pty_get()
        elif path == "/mcp":
            # MCP over HTTP：GET 只用于探测，实际调用走 POST JSON-RPC
            self._send(200, {"ok": True, "mcp": True, "protocol": mcp_server.PROTOCOL,
                             "tools": len(mcp_server.get_tools()),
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

    def _download(self):
        from urllib.parse import urlparse, parse_qs, quote
        q = parse_qs(urlparse(self.path).query)
        token = (q.get("token") or [""])[0]
        info = verify_upload_token(token)
        if not info or not info.get("dl"):
            self._send(403, {"ok": False, "error": "下载令牌无效或已过期"})
            return
        rel = str(info.get("path") or "").replace("\\", "/").strip().lstrip("/")
        parts = [p for p in rel.split("/") if p and p != "."]
        if not parts or any(p == ".." for p in parts):
            self._send(400, {"ok": False, "error": "非法文件路径"})
            return
        base = WIN_WORK_DIR if IS_WIN else "/root/neswork"
        root = os.path.realpath(base)
        full = os.path.realpath(os.path.join(root, *parts))
        if not (full == root or full.startswith(root + os.sep)) or not os.path.isfile(full):
            self._send(404, {"ok": False, "error": "文件不存在或已失效"})
            return
        name = os.path.basename(full) or str(info.get("name") or "download")
        try:
            size = os.path.getsize(full)
            f = open(full, "rb")
        except Exception as e:
            self._send(500, {"ok": False, "error": "读取文件失败：%s" % str(e)[:120]})
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(name))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            while True:
                chunk = f.read(1024 * 256)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except Exception:
            pass
        finally:
            try:
                f.close()
            except Exception:
                pass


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


    def _pty_authed(self):
        token = os.environ.get("AI_WORKER_TOKEN", "")
        got = self.headers.get("X-Worker-Token", "")
        if not token or not got or not _safe_eq(token, got):
            self._send(403, {"ok": False, "error": "invalid worker token"})
            return False
        return True

    def _pty_get(self):
        if not self._pty_authed():
            return
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        sid = (q.get("id") or [""])[0]
        try:
            since = int((q.get("since") or ["0"])[0] or 0)
        except Exception:
            since = 0
        try:
            timeout = float((q.get("timeout") or ["15"])[0] or 15)
        except Exception:
            timeout = 15.0
        if PTY_MGR is None:
            self._send(503, {"ok": False, "error": "终端服务未启动"})
            return
        self._send(200, PTY_MGR.read({"id": sid, "since": since, "timeout": timeout}))

    def _pty_post(self):
        if not self._pty_authed():
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 4 * 1024 * 1024:
                raise ValueError("bad length")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("bad body")
        except Exception:
            self._send(400, {"ok": False, "error": "bad request"})
            return
        if PTY_MGR is None:
            self._send(503, {"ok": False, "error": "终端服务未启动"})
            return
        path = self.path.split("?")[0]
        if path == "/pty/open":
            out = PTY_MGR.open(body)
        elif path == "/pty/write":
            out = PTY_MGR.write(body)
        elif path == "/pty/resize":
            out = PTY_MGR.resize(body)
        elif path == "/pty/close":
            out = PTY_MGR.close(body)
        else:
            out = {"ok": False, "error": "not found"}
        self._send(200 if out.get("ok") else 400, out)

    def do_POST(self):
        path = self.path.split("?")[0]
        if path in ("/pty/open", "/pty/write", "/pty/resize", "/pty/close"):
            self._pty_post()
            return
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
        _ssh_bin(), "-N", "-i", key_path,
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
PREVIEW_DIR = WIN_WORK_DIR if IS_WIN else "/root/neswork"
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
    if args.no_tunnel:
        return
    key_path = os.path.expanduser(args.key)
    remote_port = args.preview_remote_port if args.preview_remote_port > 0 else (PREVIEW_REMOTE_BASE + args.slot)
    log_path = os.path.join(tempfile.gettempdir(), "newera-preview-tunnel.log")
    cmd = [
        _ssh_bin(), "-N", "-i", key_path,
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=" + ("NUL" if IS_WIN else "/dev/null"),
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
    if args.os == "windows":
        setup_windows_env()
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
    global PTY_MGR
    PTY_MGR = PtyManager(args.os, max_sessions=24, idle_timeout=14400)
    STATE["worker_id"] = ("linux-%d" if args.os == "linux" else "win-%d") % args.slot
    STATE["started"] = time.time()

    if not args.no_tunnel:
        t = threading.Thread(target=tunnel_loop, args=(args,), daemon=True)
        t.start()
    if not args.no_preview:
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
            if PTY_MGR is not None:
                PTY_MGR.close_all()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
        print("AI worker stopped at", time.strftime("%F %T"), flush=True)


if __name__ == "__main__":
    main()
