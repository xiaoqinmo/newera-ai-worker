#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""新启年 AI 本地电脑代理（Windows 客户端内置）。

在用户本机 127.0.0.1:<port> 提供与云端工具机一致的 HTTP / MCP / PTY / 上传接口，
由客户端的反向 WebSocket 隧道转发主站请求。复用云端 worker 的 ops 实现：
- /mcp（JSON-RPC）：文件、命令、浏览器（系统 Edge）、桌面应用（真实桌面，不用虚拟桌面）
- /pty/*：真实交互式终端（Windows 用 ConPTY，默认 Git Bash；Linux 用 pty）
- /upload：分片上传附件到本地附件目录
"""
import argparse
import base64
import importlib.util
import io
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

IS_WIN = (os.name == "nt")
VERSION = "1.0.0"

# ------------------------------------------------------------------ 加载云端 worker 实现
def _load_cloud_agent():
    path = os.path.join(HERE, "agent.py")
    spec = importlib.util.spec_from_file_location("newera_cloud_agent", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["newera_cloud_agent"] = mod
    spec.loader.exec_module(mod)
    return mod

ca = _load_cloud_agent()
mcp_server = ca.mcp_server
mcp_aggregate = ca.mcp_aggregate

ROOT = ""
DIRS = {}
SERVER_URL = ""
DEVICE_TOKEN = ""
BUNDLED_GIT = ""
GIT_BASH = ""
NAME = ""
STARTED = time.time()
PTYS = {}
PTY_LOCK = threading.RLock()


def _setup_dirs(root):
    global ROOT, DIRS
    ROOT = os.path.abspath(root)
    DIRS = {
        "root": ROOT,
        "work": os.path.join(ROOT, "projects"),
        "projects": os.path.join(ROOT, "projects"),
        "build": os.path.join(ROOT, "build"),
        "shot": os.path.join(ROOT, "shot"),
        "attach": os.path.join(ROOT, "attach"),
        "attach_github": os.path.join(ROOT, "attach", "github"),
        "attach_persist": os.path.join(ROOT, "attach", ".newera_attachments"),
    }
    for d in DIRS.values():
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            pass


def _find_git_bash():
    """定位内置 MinGit 的 bash.exe。"""
    cands = []
    base = HERE
    if getattr(sys, "frozen", False):
        base = os.path.dirname(sys.executable)
    for up in (base, os.path.dirname(base), os.path.dirname(os.path.dirname(base))):
        for rel in (r"git\bin\bash.exe", r"git\usr\bin\bash.exe", r"MinGit\bin\bash.exe",
                    r"MinGit\usr\bin\bash.exe", r"runtime\git\bin\bash.exe"):
            cands.append(os.path.join(up, rel))
    env_git = os.environ.get("NEWERA_GIT_BASH", "")
    if env_git:
        cands.insert(0, env_git)
    cands += [r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe",
              r"C:\Program Files (x86)\Git\bin\bash.exe"]
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return ""


def _to_bash_path(p):
    """C:\\a\\b -> /c/a/b（Git Bash 可识别）。"""
    p = str(p or "").replace("\\", "/")
    m = re.match(r"^([A-Za-z]):/(.*)$", p)
    if m:
        return "/" + m.group(1).lower() + "/" + m.group(2)
    return p


def _to_win_path(p):
    """Git Bash 回复的 /c/a/b -> C:\\a\\b。"""
    p = str(p or "").strip()
    m = re.match(r"^/([A-Za-z])(/.*)?$", p)
    if m:
        rest = (m.group(2) or "").replace("/", "\\")
        return m.group(1).upper() + ":" + rest
    return p


# ------------------------------------------------------------------ 终端执行（本地默认 Git Bash）
class LocalTerminalOps(ca.TerminalOps):
    def __init__(self, os_name):
        self.os_name = os_name
        self.max_sessions = 16
        self.idle_timeout = 14400
        self.root = DIRS["root"]
        for d in (DIRS["work"], DIRS["build"], DIRS["shot"], DIRS["attach"]):
            try:
                os.makedirs(d, exist_ok=True)
            except Exception:
                pass
        self.sessions = {}
        self.lock = threading.RLock()

    def _new(self):
        self._cleanup()
        sid = "t_" + uuid.uuid4().hex[:12]
        d = tempfile.mkdtemp(prefix="s_", dir=self.root)
        self.sessions[sid] = {"dir": d, "cwd": DIRS["work"], "created": time.time(), "last": time.time()}
        return sid, self.sessions[sid]

    def _resolve_cwd(self, s, cwd):
        if not cwd:
            return s["cwd"]
        cwd = str(cwd).strip()
        if IS_WIN and re.match(r"^/[A-Za-z](/|$)", cwd):
            cwd = _to_win_path(cwd)
        if not os.path.isabs(cwd):
            cwd = os.path.join(s["cwd"], cwd)
        real = os.path.realpath(cwd)
        allowed = [os.path.realpath(x) for x in
                   (self.root, DIRS["work"], DIRS.get("projects") or DIRS["work"], DIRS["build"], DIRS["shot"],
                    DIRS["attach"], DIRS["attach_github"], tesseract_workspace())]
        # 允许用户桌面 / 文档等常用目录（本机就是用户自己的电脑）
        try:
            home = os.path.expanduser("~")
            for sub in ("Desktop", "Documents", "Downloads", "桌面", "文档", "下载"):
                allowed.append(os.path.realpath(os.path.join(home, sub)))
        except Exception:
            pass
        if not any(real == base or real.startswith(base + os.sep) for base in allowed):
            raise ValueError("cwd 必须位于工作目录或用户常用目录内")
        if not os.path.isdir(real):
            os.makedirs(real, exist_ok=True)
        return os.path.abspath(cwd)

    def _shell_cmd(self, cmd, shell):
        """返回 (argv, shell_name, 用于 bash 的命令字符串)。"""
        if IS_WIN:
            if shell == "cmd":
                return ["cmd.exe", "/d", "/s", "/c", "chcp 65001 >nul & " + cmd], "cmd", cmd
            if shell == "powershell":
                return ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command",
                        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; $OutputEncoding=[System.Text.Encoding]::UTF8; " + cmd], "powershell", cmd
            bash = GIT_BASH or _find_git_bash()
            if bash:
                return [bash, "--noprofile", "--norc", "-c", cmd], "bash", cmd
            return ["cmd.exe", "/d", "/s", "/c", "chcp 65001 >nul & " + cmd], "cmd", cmd
        return ["/bin/bash", "-lc", cmd], "bash", cmd

    def run(self, params):
        cmd = str(params.get("command") or "").strip()
        if not cmd:
            return {"ok": False, "error": "command 不能为空"}
        if len(cmd) > 1000000:
            return {"ok": False, "error": "命令过长（最多 1000000 字符）"}
        if ca.BLOCK_RE and ca.BLOCK_RE.search(cmd):
            return {"ok": False, "error": "命令包含被禁止的敏感/危险操作（密钥、SSH、磁盘、关机等）"}
        params = dict(params or {})
        project_dir = str(params.get("project_dir") or "").strip()
        sid = str(params.get("session_id") or "")
        with self.lock:
            if sid:
                s = self.sessions.get(sid)
                if not s:
                    return {"ok": False, "error": "终端会话不存在或已过期，请重新执行（不传 session_id）"}
                if project_dir and os.path.isdir(project_dir):
                    s["cwd"] = project_dir
            else:
                sid, s = self._new()
                if project_dir:
                    os.makedirs(project_dir, exist_ok=True)
                    s["cwd"] = project_dir
            try:
                cwd = self._resolve_cwd(s, params.get("cwd") or (project_dir or None))
            except Exception as e:
                return {"ok": False, "error": str(e), "session_id": sid}
            s["last"] = time.time()
        shell = str(params.get("shell") or ("powershell" if IS_WIN else "bash")).lower()
        if not IS_WIN and shell in ("cmd", "powershell"):
            return {"ok": False, "error": "本地 Linux 环境不支持 %s，请使用 bash" % shell, "session_id": sid}
        try:
            timeout = int(min(max(float(params.get("timeout") or 60), 3), 900))
        except Exception:
            timeout = 60
        argv, shell_name, real_cmd = self._shell_cmd(cmd, shell)
        env = self._env(s)
        env["PWD"] = cwd
        env["OLDPWD"] = cwd
        if IS_WIN:
            # 内置 Git / Python 目录正确加入 PATH（MinGit 根目录是 bin/bash 往上 3 层）
            parts = []
            if GIT_BASH:
                git_bin = os.path.dirname(GIT_BASH)
                git_root = os.path.dirname(os.path.dirname(git_bin))
                parts += [git_bin, os.path.join(git_root, "mingw64", "bin"),
                          os.path.join(git_root, "cmd")]
            py_dir = os.path.dirname(sys.executable)
            if py_dir:
                parts.append(py_dir)
            parts += [p for p in env.get("PATH", "").split(os.pathsep) if p and p not in parts]
            env["PATH"] = os.pathsep.join(parts)
            env.setdefault("CHERE_INVOKING", "1")
            env["LANG"] = "C.UTF-8"
            env["LC_ALL"] = "C.UTF-8"
        started = time.time()
        background = bool(params.get("background"))
        if background:
            log_dir = DIRS["build"]
            log_path = os.path.join(log_dir, "bg-%s.log" % sid)
            outs = ""
            try:
                log_f = open(log_path, "wb")
                kwargs = {}
                if not IS_WIN:
                    kwargs["start_new_session"] = True
                p = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                     stdout=log_f, stderr=subprocess.STDOUT, close_fds=True, **kwargs)
                log_f.close()
            except Exception as e:
                return {"ok": False, "error": "后台启动失败：%s" % str(e)[:300], "session_id": sid}
            s["cwd"] = cwd
            time.sleep(1.2)
            rc = p.poll()
            try:
                outs = open(log_path, "rb").read().decode("utf-8", "replace")[-2000:]
            except Exception:
                outs = ""
            if rc is not None and rc != 0:
                return {"ok": False, "action": "terminal_exec", "session_id": sid, "exit_code": rc,
                        "stdout": outs, "stderr": "", "output": "后台进程启动失败（exit %s）\n%s" % (rc, outs),
                        "cwd": cwd, "shell": shell_name, "background": True, "log_path": log_path,
                        "elapsed": round(time.time() - started, 2)}
            return {"ok": True, "action": "terminal_exec", "session_id": sid, "exit_code": 0,
                    "stdout": "", "stderr": "",
                    "output": "已在后台启动（pid %s），日志：%s" % (p.pid, log_path),
                    "cwd": cwd, "shell": shell_name, "background": True, "pid": p.pid,
                    "log_path": log_path, "elapsed": round(time.time() - started, 2)}
        try:
            p = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=timeout)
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
        # 之后不带 cwd 的调用继续在同一工作目录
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
        return {"ok": True, "action": "terminal_exec", "session_id": sid,
                "exit_code": exit_code, "stdout": stdout, "stderr": stderr,
                "output": output, "cwd": cwd, "shell": shell_name,
                "elapsed": elapsed, "truncated": truncated, "sessions": self.count()}


def tesseract_workspace():
    return DIRS.get("work") or ROOT


# ------------------------------------------------------------------ 真实交互式终端（PTY）
class PtySession:
    def __init__(self, sid, cols, rows, cwd):
        self.id = sid
        self.cols = cols
        self.rows = rows
        self.cwd = cwd
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.buf = bytearray()
        self.seq = 0
        self.alive = True
        self.exit_code = None
        self.started = time.time()
        self.reset_pending = False
        self.proc = None
        self._spawn()

    def _spawn(self):
        if IS_WIN:
            try:
                from winpty import PtyProcess  # pywinpty
            except Exception as e:
                raise RuntimeError("本机缺少终端组件 pywinpty：%s" % str(e)[:120])
            argv = self._win_argv()
            env = dict(os.environ)
            env["TERM"] = "xterm-256color"
            env["COLORTERM"] = "truecolor"
            env["CHERE_INVOKING"] = "1"
            self.proc = PtyProcess.spawn(argv, cwd=self.cwd, env=env, dimensions=(self.rows, self.cols))
        else:
            import pty
            import fcntl
            import struct
            import termios
            pid, fd = pty.fork()
            if pid == 0:
                try:
                    os.chdir(self.cwd)
                except Exception:
                    pass
                env = dict(os.environ)
                env["TERM"] = "xterm-256color"
                env["LANG"] = "C.UTF-8"
                os.execvpe("/bin/bash", ["/bin/bash", "-l"], env)
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", self.rows, self.cols, 0, 0))
            self.proc = {"pid": pid, "fd": fd}
        self.reader = threading.Thread(target=self._read_loop, daemon=True)
        self.reader.start()

    def _win_argv(self):
        bash = GIT_BASH or _find_git_bash()
        if bash:
            return [bash, "--login", "-i"]
        return ["cmd.exe"]

    def _read_loop(self):
        try:
            while True:
                if IS_WIN:
                    try:
                        data = self.proc.read(4096, blocking=False)
                    except TypeError:
                        data = self.proc.read(4096)
                    except EOFError:
                        break
                    if data:
                        if isinstance(data, str):
                            data = data.encode("utf-8", "replace")
                        self._append(data)
                        continue
                    if not self.proc.isalive():
                        break
                    time.sleep(0.02)
                else:
                    import select
                    fd = self.proc["fd"]
                    r, _, _ = select.select([fd], [], [], 0.1)
                    if r:
                        try:
                            data = os.read(fd, 4096)
                        except OSError:
                            break
                        if not data:
                            break
                        self._append(data)
        except Exception:
            pass
        finally:
            with self.cond:
                self.alive = False
                self.exit_code = 0
                self.cond.notify_all()

    def _append(self, data):
        with self.cond:
            self.buf.extend(data)
            if len(self.buf) > 200000:
                del self.buf[:len(self.buf) - 200000]
                self.reset_pending = True
            self.seq += 1
            self.cond.notify_all()

    def read(self, since, timeout):
        deadline = time.time() + max(0.0, min(timeout, 25.0))
        with self.cond:
            while self.seq <= since and self.alive and time.time() < deadline:
                self.cond.wait(timeout=min(0.5, max(0.02, deadline - time.time())))
            data = bytes(self.buf)
            reset = self.reset_pending
            self.reset_pending = False
            return {"ok": True, "seq": self.seq, "data_b64": base64.b64encode(data).decode("ascii"),
                    "alive": self.alive, "reset": reset, "exit_code": self.exit_code}

    def write(self, data: bytes):
        if not self.alive:
            return {"ok": False, "error": "终端已退出"}
        try:
            text = data.decode("utf-8", "replace")
            if IS_WIN:
                self.proc.write(text)
            else:
                os.write(self.proc["fd"], data)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)[:160]}

    def resize(self, cols, rows):
        try:
            if IS_WIN:
                self.proc.setwinsize(rows, cols)
            else:
                import fcntl, struct, termios
                fcntl.ioctl(self.proc["fd"], termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            self.cols, self.rows = cols, rows
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)[:160]}

    def close(self):
        try:
            if IS_WIN:
                self.proc.close(force=True)
            else:
                os.close(self.proc["fd"])
                os.kill(self.proc["pid"], signal.SIGHUP)
        except Exception:
            pass
        self.alive = False


def pty_open(sid, cols, rows, cwd):
    sid = re.sub(r"[^A-Za-z0-9._-]", "-", str(sid or ""))[:60] or ("t-" + uuid.uuid4().hex[:8])
    with PTY_LOCK:
        cur = PTYS.get(sid)
        if cur and cur.alive:
            cur.resize(cols, rows)
            return {"ok": True, "id": sid, "cwd": cur.cwd, "cols": cols, "rows": rows}
        # 清理空闲会话
        for k in [k for k, v in PTYS.items() if not v.alive]:
            PTYS.pop(k, None)
        if len(PTYS) >= 12:
            oldest = sorted(PTYS.items(), key=lambda kv: kv[1].started)[0][0]
            try:
                PTYS[oldest].close()
            except Exception:
                pass
            PTYS.pop(oldest, None)
        wd = cwd or DIRS["work"]
        if IS_WIN and re.match(r"^/[A-Za-z](/|$)", str(wd)):
            wd = _to_win_path(wd)
        wd = os.path.abspath(wd)
        if not os.path.isdir(wd):
            for base in (DIRS["work"], DIRS["build"], DIRS["root"]):
                if os.path.isdir(base):
                    wd = base
                    break
        try:
            sess = PtySession(sid, cols, rows, wd)
        except Exception as e:
            return {"ok": False, "error": "终端启动失败：%s" % str(e)[:200]}
        PTYS[sid] = sess
        return {"ok": True, "id": sid, "cwd": wd, "cols": cols, "rows": rows}


# ------------------------------------------------------------------ 任务队列
OPS = {}
JOBS = queue.Queue(maxsize=16)
STATE = {"worker_id": "local", "busy": False, "job": "", "last_error": "", "sessions": 0, "done": 0}


def job_loop():
    bops = ca.BrowserOps(max_sessions=2, idle_timeout=600)
    tops = LocalTerminalOps("windows" if IS_WIN else "linux")
    dops = ca.DesktopOps("windows" if IS_WIN else "linux")
    pops = ca.ProjectOps()
    validate_op = ca.ValidateOps()
    pmops = ca.PortMapOps()
    OPS.update({"browser": bops, "terminal": tops, "desktop": dops, "project": pops,
                "validate": validate_op, "portmap": pmops})
    while True:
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
                out = {"ok": False, "error": "本地电脑不支持端口映射到公网，请直接在本机访问对应端口"}
            elif action == "terminal_exec":
                out = tops.run(params)
            elif action.startswith("desktop_") or action == "browser_open":
                out = dops.run(action, params)
            elif action.startswith("browser_"):
                out = bops.run(action[len("browser_"):], params)
            elif action == "validate_preview":
                out = validate_op.run({"dir": pops.dir_for(params.get("cid") or ""),
                                       "manifest": params.get("manifest") or []})
            else:
                out = bops.run(action, params)
            out["elapsed"] = round(time.time() - started, 2)
            out["worker_id"] = STATE["worker_id"]
            try:
                STATE["sessions"] = bops.count() + tops.count() + dops.count()
            except Exception:
                pass
            STATE["last_error"] = "" if out.get("ok") else (out.get("error") or "")[:300]
        except Exception as e:
            out = {"ok": False, "error": ("本地电脑异常：" + str(e))[:400], "worker_id": STATE["worker_id"]}
        job["result"] = out
        job["event"].set()
        STATE["busy"] = False
        STATE["job"] = ""
        STATE["done"] += 1


def submit_job(action, params, timeout=180):
    job = {"job_id": uuid.uuid4().hex[:16], "action": action or "",
           "params": params or {}, "event": threading.Event(), "result": None}
    try:
        JOBS.put(job, timeout=10)
    except queue.Full:
        return {"ok": False, "error": "本地电脑繁忙，请稍后重试"}
    if not job["event"].wait(timeout=timeout):
        return {"ok": False, "error": "本地电脑任务超时"}
    return job.get("result") or {"ok": False, "error": "本地电脑没有返回结果"}


# ------------------------------------------------------------------ HTTP 服务
class LocalHandler(BaseHTTPRequestHandler):
    server_version = "NeweraAILocal/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            pass

    def _json_body(self, limit=40 * 1024 * 1024):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except Exception:
            length = 0
        if length <= 0 or length > limit:
            return None
        try:
            return json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except Exception:
            return None

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path = u.path
        q = urllib.parse.parse_qs(u.query)
        if path == "/health":
            self._send(200, {"ok": True, "version": VERSION, "os": "windows" if IS_WIN else "linux",
                             "name": NAME, "worker_id": STATE["worker_id"], "busy": STATE["busy"],
                             "sessions": STATE["sessions"], "done": STATE["done"],
                             "python": sys.version.split()[0], "git_bash": bool(GIT_BASH),
                             "root": ROOT, "uptime": int(time.time() - STARTED),
                             "mcp": True, "mcp_path": "/mcp"})
            return
        if path == "/mcp":
            self._send(200, {"ok": True, "mcp": True, "protocol": mcp_server.PROTOCOL,
                             "tools": len(mcp_server.TOOLS), "transport": "streamable-http"})
            return
        if path == "/pty/read":
            sid = (q.get("id") or [""])[0]
            try:
                since = int((q.get("since") or ["0"])[0] or 0)
            except Exception:
                since = 0
            try:
                timeout = float((q.get("timeout") or ["10"])[0] or 10)
            except Exception:
                timeout = 10.0
            with PTY_LOCK:
                sess = PTYS.get(sid)
            if not sess or not sess.alive and since >= sess.seq:
                if not sess:
                    self._send(404, {"ok": False, "error": "终端会话不存在"})
                else:
                    self._send(200, {"ok": True, "seq": sess.seq,
                                     "data_b64": base64.b64encode(bytes(sess.buf)).decode("ascii"),
                                     "alive": False, "reset": False, "exit_code": sess.exit_code})
                return
            self._send(200, sess.read(since, timeout))
            return
        if path == "/log":
            self._send(200, {"ok": True, "lines": []})
            return
        self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        path = u.path
        q = urllib.parse.parse_qs(u.query)
        if path == "/mcp":
            self._mcp_post()
            return
        if path == "/local_preview_proxy":
            self._preview_proxy()
            return
        if path == "/pty/open":
            body = self._json_body(1024 * 1024) or {}
            try:
                cols = max(20, min(400, int(body.get("cols") or 100)))
                rows = max(5, min(200, int(body.get("rows") or 30)))
            except Exception:
                cols, rows = 100, 30
            self._send(200, pty_open(body.get("id") or "", cols, rows, body.get("cwd") or ""))
            return
        if path == "/pty/write":
            body = self._json_body(4 * 1024 * 1024) or {}
            sid = str(body.get("id") or "")
            with PTY_LOCK:
                sess = PTYS.get(sid)
            if not sess:
                self._send(404, {"ok": False, "error": "终端会话不存在"})
                return
            try:
                data = base64.b64decode(body.get("data_b64") or "")
            except Exception:
                data = b""
            self._send(200, sess.write(data))
            return
        if path == "/pty/resize":
            body = self._json_body(1024 * 1024) or {}
            sid = str(body.get("id") or "")
            with PTY_LOCK:
                sess = PTYS.get(sid)
            if not sess:
                self._send(404, {"ok": False, "error": "终端会话不存在"})
                return
            try:
                cols = max(20, min(400, int(body.get("cols") or 100)))
                rows = max(5, min(200, int(body.get("rows") or 30)))
            except Exception:
                cols, rows = 100, 30
            self._send(200, sess.resize(cols, rows))
            return
        if path == "/agent/run":
            import local_agent
            body = self._json_body(4 * 1024 * 1024)
            if not isinstance(body, dict):
                self._send(400, {"ok": False, "error": "bad request"})
                return
            local_agent.init({"server": SERVER_URL, "token": DEVICE_TOKEN, "name": NAME,
                              "submit": submit_job, "dirs": dict(DIRS)})
            self._send(200, local_agent.start_run(body))
            return
        if path == "/agent/stop":
            import local_agent
            body = self._json_body(1024 * 1024) or {}
            self._send(200, local_agent.stop_run(body.get("cid") if isinstance(body, dict) else ""))
            return
        if path == "/upload":
            self._upload(q)
            return
        if path == "/run":
            body = self._json_body(2 * 1024 * 1024)
            if not isinstance(body, dict):
                self._send(400, {"ok": False, "error": "bad request"})
                return
            ans = submit_job(body.get("action") or "", body.get("params") or {}, timeout=600)
            self._send(200, ans)
            return
        self._send(404, {"ok": False, "error": "not found"})

    def _upload(self, q):
        """分片上传：POST /upload?name=xxx&offset=N，body 为该偏移处的字节块。"""
        name = os.path.basename(str((q.get("name") or ["file"])[0] or "file"))
        name = "".join(ch for ch in name if ch.isalnum() or ch in "._-")[:100] or "file"
        try:
            offset = int((q.get("offset") or ["0"])[0] or 0)
        except Exception:
            offset = 0
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except Exception:
            length = 0
        if length < 0 or length > 64 * 1024 * 1024:
            self._send(413, {"ok": False, "error": "分片大小不合法"})
            return
        os.makedirs(DIRS["attach"], exist_ok=True)
        target = os.path.join(DIRS["attach"], name)
        tmp = target + ".part"
        try:
            if offset == 0:
                f = open(tmp, "wb")
            else:
                if not os.path.exists(tmp):
                    raise IOError("分片顺序错误：缺少已有分片")
                f = open(tmp, "r+b")
                f.seek(offset)
            left = length
            while left > 0:
                chunk = self.rfile.read(min(1024 * 1024, left))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
            f.close()
            if left != 0:
                raise IOError("连接提前中断")
            total = 0
            try:
                total = int(self.headers.get("X-Upload-Total") or 0)
            except Exception:
                total = 0
            size_now = os.path.getsize(tmp)
            finished = True if total <= 0 else (size_now >= total)
            if finished:
                os.replace(tmp, target)
            self._send(200, {"ok": True, "name": name, "offset": offset, "size": size_now,
                             "received": offset + (length - left), "done": finished,
                             "path": target})
        except Exception as e:
            self._send(500, {"ok": False, "error": "写入失败：%s" % str(e)[:160]})

    def _preview_proxy(self):
        """主站本地预览中继：把一个 HTTP 请求转发到本机 127.0.0.1:<port>，返回状态/响应头/正文。"""
        import http.client
        body = self._json_body(20 * 1024 * 1024)
        if not isinstance(body, dict):
            self._send(400, {"ok": False, "error": "bad request"})
            return
        try:
            port = int(body.get("port") or 0)
        except Exception:
            port = 0
        if not (1 <= port <= 65535):
            self._send(200, {"ok": False, "status": 502, "error": "本地端口不合法"})
            return
        method = str(body.get("method") or "GET").upper()
        target = str(body.get("path") or "/")
        if not target.startswith("/"):
            target = "/" + target
        hdrs = {}
        for pair in (body.get("headers") or []):
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                k, v = str(pair[0]), str(pair[1])
                if k and "\r" not in k and "\n" not in k:
                    hdrs[k] = v
        for h in ("Connection", "Keep-Alive", "Transfer-Encoding", "Content-Length",
                  "Upgrade", "Proxy-Connection", "TE", "Trailer"):
            hdrs.pop(h, None)
        hdrs["Accept-Encoding"] = "identity"
        data = None
        if body.get("body_b64"):
            try:
                data = base64.b64decode(body.get("body_b64") or "")
            except Exception:
                data = None
        conn = None
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=25)
            conn.request(method, target, body=data, headers=hdrs)
            resp = conn.getresponse()
            raw = b"" if method == "HEAD" else resp.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024:
                out = {"ok": False, "status": 502, "error": "响应内容超过 8MB，预览中继不支持"}
            else:
                out = {"ok": True, "status": resp.status,
                       "headers": [[k, v] for k, v in resp.getheaders()],
                       "body_b64": base64.b64encode(raw).decode("ascii")}
        except Exception as e:
            out = {"ok": False, "status": 502,
                   "error": "本机端口 %d 没有响应（%s）" % (port, (str(e) or e.__class__.__name__)[:120])}
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        self._send(200, out)

    def _mcp_post(self):
        body = self._json_body(32 * 1024 * 1024)
        if body is None:
            self._send(400, {"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32700, "message": "Parse error"}})
            return

        def submit(action, params):
            return _mcp_submit(action, params)

        def hub():
            return mcp_aggregate.start(ca.MCP_WORKDIR, submit)

        try:
            if isinstance(body, list):
                replies = []
                for msg in body[:20]:
                    rep = mcp_aggregate.handle(msg, hub)
                    if rep is not None:
                        replies.append(rep)
                self._send(200, replies if replies else {"ok": True})
                return
            rep = mcp_aggregate.handle(body, hub)
            if rep is None:
                self._send(202, {"ok": True})
                return
            self._send(200, rep)
        except Exception as e:
            self._send(200, {"jsonrpc": "2.0", "id": (body or {}).get("id") if isinstance(body, dict) else None,
                             "error": {"code": -32603, "message": "本地 MCP 异常：%s" % str(e)[:200]}})


def _mcp_submit(action, params):
    _t = 240
    if action == "terminal_exec":
        try:
            _t = max(_t, int(float((params or {}).get("timeout") or 0)) + 30)
        except Exception:
            pass
    return submit_job(action, params, timeout=min(_t, 960))


def _preinit_mcp():
    """本地电脑只用自带原生工具（文件/命令/浏览器 Edge/桌面），不拉起 npx 外部 MCP。"""
    os.environ["MCP_SERVERS"] = "none"
    try:
        native = mcp_aggregate.NativeMCP(_mcp_submit)
        hub = mcp_aggregate.build_hub(ca.MCP_WORKDIR)
        hub.start_all(native)
        mcp_aggregate._HUB["hub"] = hub
        mcp_aggregate._HUB["native"] = native
        return hub
    except Exception as e:
        print("[mcp] preinit failed:", e, flush=True)
        return None


def _patch_tool_descs():
    """本地电脑提示词统一：工具说明里的云端 Linux 路径改为本地项目目录。"""
    for t in getattr(mcp_server, "TOOLS", []):
        d = str(t.get("description") or "")
        if "/root/neswork" in d:
            d = d.replace("/root/neswork", "当前任务项目目录（fs_* 工具的 cid 目录，或终端默认工作目录）")
            t["description"] = d


def main():
    global GIT_BASH, NAME
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--root", default="")
    ap.add_argument("--name", default="")
    ap.add_argument("--git-bash", default="")
    ap.add_argument("--server", default=os.environ.get("NEWERA_SERVER", ""))
    ap.add_argument("--token", default=os.environ.get("NEWERA_DEVICE_TOKEN", ""))
    args = ap.parse_args()
    global SERVER_URL, DEVICE_TOKEN
    SERVER_URL = str(args.server or "").rstrip("/")
    DEVICE_TOKEN = str(args.token or "")
    NAME = args.name or os.environ.get("COMPUTERNAME") or "我的电脑"
    # 本地电脑用系统自带的 Edge（msedge）作为浏览器通道，不打包 Chromium
    os.environ.setdefault("BROWSER_CHANNEL", "msedge")
    root = args.root
    if not root:
        if IS_WIN:
            root = r"C:\NewEraAI"
        else:
            root = os.path.join(tempfile.gettempdir(), "newera-local-agent")
    _setup_dirs(root)
    if args.git_bash and os.path.isfile(args.git_bash):
        GIT_BASH = args.git_bash
    else:
        GIT_BASH = _find_git_bash()
    # 复用云端 worker 的全局变量
    ca.STATE["os"] = "windows" if IS_WIN else "linux"
    ca.STATE["worker_id"] = "local"
    ca.ATTACH_DIR = DIRS["attach"]
    ca.MCP_WORKDIR = ca.MCP_WORKDIR
    _patch_tool_descs()
    threading.Thread(target=job_loop, daemon=True).start()
    _preinit_mcp()
    srv = ThreadingHTTPServer((args.host, args.port), LocalHandler)
    port = srv.server_address[1]
    sys.stdout.write("NEWERA_LOCAL_WORKER_READY port=%d root=%s git_bash=%s\n" % (port, ROOT, GIT_BASH or "-"))
    sys.stdout.flush()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
