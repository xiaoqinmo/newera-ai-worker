#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地电脑内置 Agent 引擎（新启年 AI Windows 客户端）。

设计要点：
- 选了“本地电脑”的任务，由客户端进程内的本模块直接跑完整的模型→工具→模型循环；
- 文件读写、PowerShell/Git Bash 终端、真实桌面操作都在本机进程内直接执行，不再由主站
  把每个工具调用经 API/WSS 隧道转一圈；
- 只有模型推理请求经主站模型网关（/api/local/runtime/llm），事件与最终结果同步回主站，
  保证网页版和客户端聊天记录一致；
- 每个对话使用独立项目目录：C:\\NewEraAI\\projects\\<conversation_id>。
"""
import base64
import json
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.request
import urllib.parse
import uuid

BRIDGE = {}
RUNS = {}
RUNS_LOCK = threading.RLock()
MAX_TURNS = 60
MAX_LLM_OUTPUT = 12000


def init(bridge):
    BRIDGE.clear()
    BRIDGE.update(bridge or {})


def _server():
    return str(BRIDGE.get("server") or "").rstrip("/")


def _token():
    return str(BRIDGE.get("token") or "")


def _dirs():
    return BRIDGE.get("dirs") or {}


def _safe_cid(cid):
    s = re.sub(r"[^A-Za-z0-9._-]", "-", str(cid or "task")).strip("-.")
    return (s or "task")[:80]


def project_dir(cid):
    root = _dirs().get("projects") or os.path.join(_dirs().get("root") or ".", "projects")
    d = os.path.join(root, _safe_cid(cid))
    os.makedirs(d, exist_ok=True)
    return os.path.abspath(d)


def _http_json(url, payload, headers=None, timeout=180):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    req.add_header("User-Agent", "NewEraAI-LocalEngine/2.0")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
        try:
            return r.status, json.loads(raw)
        except Exception:
            return r.status, {"ok": False, "error": raw[:300]}


def _post_event(cid, run_id, ev):
    """把事件同步回主站（用于网页端实时显示和聊天记录落库）。"""
    srv = _server()
    if not srv or not _token():
        return
    body = {"cid": cid, "run_id": run_id, "event": ev}
    for attempt in range(2):
        try:
            _http_json(srv + "/api/local/runtime/event", body,
                       {"X-Local-Token": _token()}, timeout=15)
            return
        except Exception:
            if attempt == 0:
                time.sleep(0.3)


def _llm_call(cid, messages, tools, model, thinking, effort, stop_event):
    srv = _server()
    payload = {
        "cid": cid, "messages": messages, "tools": tools,
        "model": model or "", "thinking": thinking or "adaptive",
        "effort": effort, "max_tokens": 16384,
    }
    for attempt in range(2):
        if stop_event.is_set():
            return None
        try:
            status, data = _http_json(srv + "/api/local/runtime/llm", payload,
                                      {"X-Local-Token": _token()}, timeout=420)
            if isinstance(data, dict) and data.get("ok"):
                return data
            err = (data or {}).get("error") if isinstance(data, dict) else ""
            if attempt == 0 and any(x in str(err).lower() for x in ("超时", "timeout", "繁忙", "502", "503")):
                time.sleep(2)
                continue
            raise RuntimeError(err or ("模型请求失败（HTTP %s）" % status))
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            raise RuntimeError("模型请求失败：%s" % (detail or ("HTTP %d" % e.code)))
        except Exception as e:
            if attempt == 0:
                time.sleep(1.5)
                continue
            raise RuntimeError(str(e)[:300] or "模型请求失败")
    raise RuntimeError("模型请求失败")


# ------------------------------------------------------------------ 路径与文件工具
def _resolve_path(project, filename, allow_abs=True):
    raw = str(filename or "").strip().strip('"')
    if not raw:
        raise ValueError("路径不能为空")
    if os.path.isabs(raw) or re.match(r"^[A-Za-z]:[\\/]", raw):
        if not allow_abs:
            raise ValueError("只允许使用项目目录内的相对路径")
        return os.path.abspath(raw)
    # Git Bash 风格 /c/... 转 Windows 路径
    m = re.match(r"^/([A-Za-z])(/.*)?$", raw)
    if m and os.name == "nt":
        raw = m.group(1).upper() + ":" + (m.group(2) or "/").replace("/", "\\")
        return os.path.abspath(raw)
    full = os.path.abspath(os.path.join(project, raw.replace("/", os.sep)))
    if not (full == project or full.startswith(project + os.sep)):
        raise ValueError("路径超出当前对话项目目录")
    return full


def _rel(project, full):
    try:
        return os.path.relpath(full, project)
    except Exception:
        return full


def _tool_write_file(project, args):
    full = _resolve_path(project, args.get("filename") or args.get("path"))
    content = args.get("content")
    if content is None:
        content = ""
    content = str(content)
    os.makedirs(os.path.dirname(full) or project, exist_ok=True)
    with open(full, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    return {"ok": True, "summary": "已写入 %s（%d 字符）" % (_rel(project, full), len(content)),
            "output": "文件已写入：%s\n字符数：%d" % (full, len(content)),
            "llm": "已写入 %s（%d 字符）" % (_rel(project, full), len(content)),
            "file": {"action": "write", "path": _rel(project, full), "size": len(content.encode("utf-8"))}}


def _tool_read_file(project, args):
    full = _resolve_path(project, args.get("filename") or args.get("path"))
    if not os.path.isfile(full):
        raise ValueError("文件不存在：%s" % _rel(project, full))
    with open(full, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    lines = text.splitlines()
    start = args.get("start_line")
    end = args.get("end_line")
    try:
        s = max(1, int(start)) if start else 1
    except Exception:
        s = 1
    try:
        e = min(len(lines), int(end)) if end else len(lines)
    except Exception:
        e = len(lines)
    selected = "\n".join(lines[s - 1:e]) if lines else ""
    maxc = 14000
    clipped = selected[:maxc] + ("\n…（已截断）" if len(selected) > maxc else "")
    return {"ok": True, "summary": "已读取 %s（%d 行）" % (_rel(project, full), len(lines)),
            "output": clipped or "（空文件）", "llm": clipped or "（空文件）"}


def _tool_edit_file(project, args):
    full = _resolve_path(project, args.get("filename") or args.get("path"))
    if not os.path.isfile(full):
        raise ValueError("文件不存在：%s" % _rel(project, full))
    old = str(args.get("old_string") or "")
    new = str(args.get("new_string") or "")
    if not old:
        raise ValueError("old_string 不能为空")
    with open(full, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    count = text.count(old)
    if count <= 0:
        raise ValueError("未找到要替换的内容（old_string 不匹配）")
    if count > 1 and not args.get("replace_all"):
        raise ValueError("old_string 出现了 %d 次，请提供更多上下文或设置 replace_all=true" % count)
    text2 = text.replace(old, new) if args.get("replace_all") else text.replace(old, new, 1)
    with open(full, "w", encoding="utf-8", newline="") as f:
        f.write(text2)
    n = count if args.get("replace_all") else 1
    return {"ok": True, "summary": "已修改 %s（替换 %d 处）" % (_rel(project, full), n),
            "output": "文件已更新：%s" % full, "llm": "已修改 %s（替换 %d 处）" % (_rel(project, full), n)}


def _tool_list_files(project, args):
    out = []
    for base, dirs, files in os.walk(project):
        dirs[:] = [d for d in dirs if d not in (".newera", "__pycache__", "node_modules", ".git")]
        for fn in files:
            full = os.path.join(base, fn)
            try:
                sz = os.path.getsize(full)
            except Exception:
                continue
            out.append("%s (%d B)" % (_rel(project, full).replace("\\", "/"), sz))
        if len(out) > 500:
            break
    out = sorted(out)[:500]
    text = "\n".join(out) if out else "（项目目录为空）"
    return {"ok": True, "summary": "共 %d 个文件" % len(out), "output": text, "llm": text}


def _tool_search_files(project, args):
    q = str(args.get("query") or "")
    if not q:
        raise ValueError("query 不能为空")
    out = []
    for base, dirs, files in os.walk(project):
        dirs[:] = [d for d in dirs if d not in (".newera", "__pycache__", "node_modules", ".git")]
        for fn in files:
            full = os.path.join(base, fn)
            if os.path.getsize(full) > 2 * 1024 * 1024:
                continue
            try:
                with open(full, "r", encoding="utf-8", errors="ignore") as f:
                    for i, line in enumerate(f, 1):
                        if q.lower() in line.lower():
                            out.append("%s:%d:%s" % (_rel(project, full).replace("\\", "/"), i, line.strip()[:240]))
                            if len(out) >= 80:
                                break
            except Exception:
                continue
            if len(out) >= 80:
                break
    text = "\n".join(out) if out else "没有找到匹配内容"
    return {"ok": True, "summary": "找到 %d 处匹配" % len(out), "output": text, "llm": text}


def _tool_delete_file(project, args):
    full = _resolve_path(project, args.get("filename") or args.get("path"))
    if not os.path.isfile(full):
        raise ValueError("文件不存在：%s" % _rel(project, full))
    os.remove(full)
    return {"ok": True, "summary": "已删除 %s" % _rel(project, full),
            "output": "已删除：%s" % full, "llm": "已删除 %s" % _rel(project, full)}


def _tool_upload_file(project, cid, args):
    files = args.get("files")
    if isinstance(files, str):
        files = [files]
    if not isinstance(files, list) or not files:
        raise ValueError("files 不能为空")
    uploaded = []
    downloads = []
    note = str(args.get("note") or "")
    for f in files[:12]:
        full = _resolve_path(project, f)
        if not os.path.isfile(full):
            raise ValueError("要交付的文件不存在：%s" % f)
        size = os.path.getsize(full)
        if size > 75 * 1024 * 1024:
            raise ValueError("单个文件超过 75MB，无法交付：%s" % os.path.basename(full))
        with open(full, "rb") as fh:
            raw = fh.read()
        name = os.path.basename(full)
        try:
            status, data = _http_json(_server() + "/api/local/runtime/deliver", {
                "cid": cid, "name": name, "note": note,
                "data_b64": base64.b64encode(raw).decode("ascii"),
            }, {"X-Local-Token": _token()}, timeout=180)
        except Exception as e:
            raise RuntimeError("上传交付文件失败：%s" % str(e)[:200])
        if not isinstance(data, dict) or not data.get("ok"):
            raise RuntimeError("上传交付文件失败：%s" % ((data or {}).get("error") or "服务器拒绝"))
        up = data.get("upload") or {}
        url = up.get("url") or ""
        uploaded.append(name)
        downloads.append({"name": name, "url": url, "path": full})
    lines = ["已交付文件："] + ["- %s → %s" % (d["name"], d["url"]) for d in downloads]
    return {"ok": True, "summary": "已交付 %d 个文件" % len(downloads),
            "output": "\n".join(lines), "llm": "\n".join(lines), "downloads": downloads}


# ------------------------------------------------------------------ 项目图片 / 用户上传的附件
def _fmt_size(n):
    try:
        n = int(n or 0)
    except Exception:
        n = 0
    if n < 1024:
        return "%d B" % n
    if n < 1024 * 1024:
        return "%.1f KB" % (n / 1024.0)
    return "%.1f MB" % (n / 1024.0 / 1024.0)


def _as_data_url(b64, max_width=1600):
    """把图片字节转成给模型看的 data URL（识图失败返回空串）。"""
    try:
        from io import BytesIO
        from PIL import Image
        im = Image.open(BytesIO(base64.b64decode(b64)))
        im.verify()
    except Exception:
        return ""
    return _image_data_url(b64, max_width)


def _tool_view_image(project, cid, args):
    p = str(args.get("path") or args.get("filename") or args.get("image") or "").strip()
    if not p:
        raise ValueError("view_image 需要 path（图片路径）")
    full = _resolve_path(project, p)
    if not os.path.isfile(full):
        raise ValueError("图片不存在：%s" % _rel(project, full))
    with open(full, "rb") as f:
        raw = f.read()
    if not raw:
        raise ValueError("图片文件是空的：%s" % _rel(project, full))
    du = _as_data_url(base64.b64encode(raw).decode("ascii"), 1600)
    if not du:
        raise ValueError("这个文件不是能查看的图片：%s" % _rel(project, full))
    shown = _rel(project, full).replace("\\", "/")
    size_txt = _fmt_size(len(raw))
    url = _save_shot_b64(cid, du.split(",", 1)[-1])
    rr = {"ok": True, "summary": "已查看图片 %s（%s）" % (os.path.basename(full), size_txt),
          "output": "图片已作为视觉输入给你，并展示给了用户。路径：%s" % shown,
          "llm": "图片 %s 已作为视觉输入发给你（%s），直接看图判断，不要重复查看。" % (shown, size_txt)}
    if url:
        rr["screenshot_url"] = url
        rr["screenshots"] = [url]
    rr["images_b64"] = [du]
    return rr


def _attach_dir():
    d = _dirs().get("attach") or os.path.join(_dirs().get("root") or ".", "attach")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


def _upload_files():
    """本地附件目录里用户上传的文件：{文件名: 完整路径}。"""
    d = _attach_dir()
    out = {}
    try:
        for fn in os.listdir(d):
            full = os.path.join(d, fn)
            if os.path.isfile(full) and not fn.endswith(".part"):
                out[fn] = full
    except Exception:
        pass
    return out


def _resolve_upload(uploads, args):
    """按 upload_id 或文件名在本地附件目录里找用户上传的文件，返回 (文件名, 完整路径)。"""
    idx = _upload_files()
    uid = str(args.get("upload_id") or "").strip()
    want = str(args.get("name") or args.get("filename") or "").strip()
    if not want and uid:
        for u in (uploads or []):
            if isinstance(u, dict) and str(u.get("id") or "") == uid and u.get("name"):
                want = str(u.get("name") or "")
                break
    if not want and uid:
        want = os.path.basename(uid.replace("\\", "/"))
    if not want:
        return "", ""
    w = os.path.basename(want.replace("\\", "/"))
    if w in idx:
        return w, idx[w]
    low = w.lower()
    for k in idx:
        if k.lower() == low:
            return k, idx[k]
    for k in idx:
        if low and (low in k.lower() or k.lower() in low):
            return k, idx[k]
    return "", ""


def _safe_member(rel):
    rel = str(rel or "").replace("\\", "/").strip().lstrip("/")
    parts = []
    for seg in rel.split("/"):
        if not seg or seg in (".", ".."):
            continue
        parts.append(re.sub(r'[<>:"|?*\x00-\x1f]', "_", seg))
    return "/".join(parts)


def _extract_dir_for(name):
    import hashlib
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", str(name or ""))[:60] or "upload"
    # 中文文件名会被替换成下划线，加一段哈希避免不同压缩包解压到同一个目录
    safe += "-" + hashlib.md5(str(name or "").encode("utf-8")).hexdigest()[:8]
    return os.path.join(_attach_dir(), "_extracted", safe)


def _is_archive(name):
    low = str(name or "").lower()
    return low.endswith((".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".gz", ".bz2", ".xz"))


def _extract_upload(name, full):
    """把 zip/tar 解压到附件目录的 _extracted/<name>/，返回 (解压目录, [(相对路径, 大小)])。"""
    base = _extract_dir_for(name)
    os.makedirs(base, exist_ok=True)
    out = []
    total = 0
    low = str(name or "").lower()
    if low.endswith(".zip"):
        import zipfile
        with zipfile.ZipFile(full) as z:
            for zi in z.infolist():
                if zi.is_dir():
                    continue
                rel = _safe_member(zi.filename)
                if not rel:
                    continue
                target = os.path.join(base, rel.replace("/", os.sep))
                if not os.path.abspath(target).startswith(os.path.abspath(base) + os.sep):
                    continue
                if zi.file_size > 60 * 1024 * 1024 or total + zi.file_size > 300 * 1024 * 1024:
                    out.append((rel, zi.file_size))
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with z.open(zi) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                total += zi.file_size
                out.append((rel, zi.file_size))
                if len(out) >= 1000:
                    break
        return base, out
    import tarfile
    with tarfile.open(full) as tf:
        for ti in tf.getmembers():
            if not ti.isfile():
                continue
            rel = _safe_member(ti.name)
            if not rel:
                continue
            target = os.path.join(base, rel.replace("/", os.sep))
            if not os.path.abspath(target).startswith(os.path.abspath(base) + os.sep):
                continue
            if ti.size > 60 * 1024 * 1024 or total + ti.size > 300 * 1024 * 1024:
                out.append((rel, ti.size))
                continue
            src = tf.extractfile(ti)
            if src is None:
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            total += ti.size
            out.append((rel, ti.size))
            if len(out) >= 1000:
                break
    return base, out


def _looks_binary(raw):
    if not raw:
        return False
    head = raw[:4096]
    if b"\x00" in head:
        return True
    try:
        head.decode("utf-8")
    except UnicodeDecodeError:
        ctrl = sum(1 for b in head if b < 9 or (13 < b < 32))
        if ctrl > len(head) * 0.05:
            return True
    return False


def _upload_missing_msg(uploads, args):
    avail = "、".join(list(_upload_files())[:12]) or "无"
    return ("没有找到这个上传文件（%s）；当前上传目录已有：%s。请先调用 list_uploads 查看文件名。"
            % (str(args.get("name") or args.get("upload_id") or "未填名称"), avail))


def _tool_list_uploads(uploads):
    idx = _upload_files()
    if not idx:
        msg = "当前没有上传文件"
        return {"ok": True, "summary": msg, "output": msg, "llm": msg}
    items = sorted(idx.items(), key=lambda kv: os.path.getmtime(kv[1]), reverse=True)
    lines = []
    for k, full in items:
        try:
            sz = os.path.getsize(full)
        except Exception:
            sz = 0
        ext = os.path.splitext(k)[1].lower().lstrip(".") or "file"
        lines.append("%s | %s | %s" % (k, ext, _fmt_size(sz)))
    txt = "\n".join(lines)
    return {"ok": True, "summary": "共 %d 个上传文件" % len(items), "output": txt, "llm": txt}


def _tool_read_upload(uploads, args):
    name, full = _resolve_upload(uploads, args)
    if not full:
        raise ValueError(_upload_missing_msg(uploads, args))
    shown = name
    rel = str(args.get("path") or "").strip().replace("\\", "/").strip("/")
    if rel:
        base = _extract_dir_for(name)
        target = os.path.join(base, rel.replace("/", os.sep))
        if not os.path.isfile(target) and _is_archive(name):
            try:
                _extract_upload(name, full)
            except Exception as e:
                raise ValueError("解压失败：%s" % str(e)[:160])
        if not os.path.isfile(target):
            raise ValueError("压缩包里没有这个文件：%s（先用 extract_upload 查看文件清单）" % rel)
        full = target
        shown = name + "/" + rel
    try:
        size = os.path.getsize(full)
    except Exception:
        size = 0
    if size > 8 * 1024 * 1024:
        raise ValueError("文件太大（%s），read_upload 只读取 8MB 以内的文本：%s" % (_fmt_size(size), shown))
    with open(full, "rb") as f:
        raw = f.read()
    if _looks_binary(raw):
        raise ValueError("这不是文本文件（像是二进制/图片）：%s。图片请用 view_upload_image 查看。" % shown)
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    try:
        s = max(1, int(args.get("start_line"))) if args.get("start_line") else 1
    except Exception:
        s = 1
    try:
        e = min(len(lines), int(args.get("end_line"))) if args.get("end_line") else len(lines)
    except Exception:
        e = len(lines)
    selected = "\n".join(lines[s - 1:e]) if lines else ""
    clipped = selected[:14000] + ("\n…（已截断）" if len(selected) > 14000 else "")
    return {"ok": True, "summary": "已读取 %s" % shown, "output": clipped or "（空文件）",
            "llm": clipped or "（空文件）"}


def _tool_view_upload_image(uploads, args):
    name, full = _resolve_upload(uploads, args)
    if not full:
        raise ValueError(_upload_missing_msg(uploads, args))
    shown = name
    rel = str(args.get("path") or "").strip().replace("\\", "/").strip("/")
    if rel:
        base = _extract_dir_for(name)
        target = os.path.join(base, rel.replace("/", os.sep))
        if not os.path.isfile(target) and _is_archive(name):
            try:
                _extract_upload(name, full)
            except Exception:
                pass
        if not os.path.isfile(target):
            raise ValueError("压缩包里没有这个图片：%s（先用 extract_upload 查看文件清单）" % rel)
        full = target
        shown = name + "/" + rel
    with open(full, "rb") as f:
        raw = f.read()
    if not raw:
        raise ValueError("图片文件是空的：%s" % shown)
    du = _as_data_url(base64.b64encode(raw).decode("ascii"), 1600)
    if not du:
        raise ValueError("无法查看这个上传文件（不是图片）：%s" % shown)
    return {"ok": True, "summary": "已查看图片 %s" % shown,
            "output": "图片 %s 已作为视觉输入发给你。" % shown,
            "llm": "图片 %s 已作为视觉输入发给你，直接看图判断。" % shown,
            "images_b64": [du]}


def _tool_extract_upload(uploads, args):
    name, full = _resolve_upload(uploads, args)
    if not full:
        raise ValueError(_upload_missing_msg(uploads, args))
    if not _is_archive(name):
        raise ValueError("这不是压缩包：%s" % name)
    try:
        base, files = _extract_upload(name, full)
    except Exception as e:
        raise ValueError("解压失败：%s" % str(e)[:200])
    lines = ["%s | %s" % (p, _fmt_size(sz)) for p, sz in files[:500]]
    txt = "\n".join(lines) or "（压缩包里没有文件）"
    return {"ok": True, "summary": "已解压 %d 个文件" % len(files), "output": txt, "llm": txt}


# ------------------------------------------------------------------ 办公文件（Word / PPT / Excel）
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


def _tool_create_office(project, name, args):
    kind = name.split("_", 1)[1] if "_" in name else name
    rel = _clean_office_filename((args or {}).get("filename"), kind)
    try:
        import office_docs
    except Exception as e:
        raise RuntimeError("办公文档组件不可用：%s" % str(e)[:160])
    data = office_docs.build(kind, args or {})
    if not data:
        raise RuntimeError("生成结果为空")
    full = _resolve_path(project, rel)
    os.makedirs(os.path.dirname(full) or project, exist_ok=True)
    with open(full, "wb") as f:
        f.write(data)
    shown = _rel(project, full).replace("\\", "/")
    size_txt = _fmt_size(len(data))
    msg = ("已生成 %s（%s，%s）。文件保存在当前项目目录；需要发给用户下载时用 upload_file 上传 %s。"
           % (shown, kind.upper(), size_txt, shown))
    return {"ok": True, "summary": "已生成 %s（%s，%s）" % (shown, kind.upper(), size_txt),
            "output": msg, "llm": msg,
            "file": {"action": "write", "path": shown, "size": len(data)}}


# ------------------------------------------------------------------ 终端与桌面工具（走本机 worker 执行队列）
def _submit(action, params, timeout=180):
    fn = BRIDGE.get("submit")
    if not fn:
        return {"ok": False, "error": "本地执行器未初始化"}
    return fn(action, params, timeout)


def _save_shot_b64(cid, b64):
    if not b64 or not _server() or not _token():
        return ""
    try:
        if b64.startswith("data:"):
            b64 = b64.split(",", 1)[-1]
        status, data = _http_json(_server() + "/api/local/runtime/shot",
                                  {"cid": cid, "data_b64": b64},
                                  {"X-Local-Token": _token()}, timeout=60)
        if isinstance(data, dict) and data.get("ok"):
            return str(data.get("url") or "")
    except Exception:
        pass
    return ""


def _tool_terminal_exec(project, args):
    cmd = str(args.get("command") or "").strip()
    if not cmd:
        raise ValueError("command 不能为空")
    try:
        timeout = int(min(max(float(args.get("timeout") or 120), 5), 900))
    except Exception:
        timeout = 120
    params = {
        "command": cmd,
        "shell": str(args.get("shell") or "powershell").lower(),
        "timeout": timeout,
        "project_dir": project,
        "cwd": args.get("cwd") or project,
        "background": bool(args.get("background")),
    }
    if params["shell"] not in ("powershell", "bash", "cmd"):
        params["shell"] = "powershell"
    res = _submit("terminal_exec", params, timeout=timeout + 40)
    res = res if isinstance(res, dict) else {"ok": False, "error": "本地终端没有返回结果"}
    out = str(res.get("output") or res.get("error") or "")
    exit_code = res.get("exit_code")
    ok = bool(res.get("ok")) and (exit_code in (0, None) or params.get("background"))
    if len(out) > 16000:
        out = out[:16000] + "\n…（输出已截断）"
    summary = ""
    if ok:
        if params.get("background"):
            summary = "已在后台启动"
        else:
            summary = "exit 0 · %s 秒" % res.get("elapsed", 0)
    else:
        summary = (str(res.get("error") or ("exit %s" % exit_code)) or "命令执行失败")[:160]
    return {"ok": ok, "summary": summary, "output": out or "（无输出）",
            "llm": out or "（无输出）", "elapsed": res.get("elapsed", 0)}


# 这些工具重复执行会重复产生副作用（写文件、跑命令、启动程序、上传），相邻同参调用只执行一次
_DEDUPE_TOOLS = {"write_file", "edit_file", "delete_file", "terminal_exec", "desktop_launch", "upload_file"}

_DESKTOP_TOOLS = {
    "desktop_launch", "desktop_screenshot", "desktop_click", "desktop_double_click",
    "desktop_type", "desktop_key", "desktop_key_combo", "desktop_scroll", "desktop_drag",
    "desktop_windows", "desktop_focus", "desktop_active_window",
    "desktop_attach", "desktop_click_text", "desktop_solo", "desktop_send",
    "browser_open",
}

MAX_INLINE_IMAGES = 3          # 只把最近几张画面带进模型上下文，避免撑爆
IMAGE_MAX_WIDTH = 1280
IMAGE_MAX_WIDTH_DESKTOP = 1920   # 桌面截图尽量不缩放，保证模型看到的像素和点击坐标一一对应


def _image_data_url(b64, max_width=IMAGE_MAX_WIDTH):
    """把截图压到合理尺寸后转成 data URL，给模型看。"""
    if not b64:
        return ""
    try:
        if b64.startswith("data:"):
            return b64
        try:
            from io import BytesIO
            from PIL import Image
            raw = base64.b64decode(b64)
            img = Image.open(BytesIO(raw))
            if img.width > max_width:
                h = max(1, int(img.height * max_width / img.width))
                img = img.resize((max_width, h), Image.LANCZOS)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            buf = BytesIO()
            img.save(buf, format="JPEG", quality=82)
            raw = buf.getvalue()
            return "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")
        except Exception:
            return "data:image/png;base64," + b64
    except Exception:
        return ""


def _img_size(b64):
    try:
        from io import BytesIO
        from PIL import Image
        im = Image.open(BytesIO(base64.b64decode(b64)))
        return (im.width, im.height)
    except Exception:
        return None


def _crop_data_url(b64, cx, cy, cw=900, ch=520, max_width=900):
    """围绕操作位置裁一小块画面，既看得清又省时间和 token。"""
    if not b64:
        return ""
    try:
        from io import BytesIO
        from PIL import Image
        raw = base64.b64decode(b64)
        img = Image.open(BytesIO(raw))
        try:
            cx, cy = int(cx), int(cy)
        except Exception:
            cx, cy = img.width // 2, img.height // 2
        left = max(0, cx - cw // 2)
        top = max(0, cy - ch // 2)
        right = min(img.width, left + cw)
        bottom = min(img.height, top + ch)
        if right - left < 60 or bottom - top < 40:
            return _image_data_url(b64, max_width)
        img = img.crop((left, top, right, bottom))
        if img.width > max_width:
            h = max(1, int(img.height * max_width / img.width))
            img = img.resize((max_width, h), Image.LANCZOS)
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=82)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return _image_data_url(b64, max_width)


# ------------------------------------------------------------------ 后台浏览器工具（无头，不弹窗口、不打扰用户）
_BROWSER_TOOLS = {
    "browser_navigate", "browser_screenshot", "browser_info", "browser_click",
    "browser_type", "browser_press", "browser_scroll", "browser_back",
    "browser_close", "browser_hover", "browser_drag", "browser_swipe",
    "browser_select", "browser_wait", "browser_verify",
}


def _norm_browser_url(raw):
    u = str(raw or "").strip()
    if not u:
        return ""
    low = u.lower()
    if low.startswith(("http://", "https://")):
        return u
    if " " in u or "." not in u:
        return "https://www.bing.com/search?q=" + urllib.parse.quote(u)
    return "https://" + u


def _tool_browser(cid, name, args):
    params = dict(args or {})
    act = name[len("browser_"):] if name.startswith("browser_") else name
    for k in ("session_id", "selector", "text", "key", "url", "label", "value",
              "full_page", "mobile", "submit"):
        if k in params and params[k] in (None, ""):
            params.pop(k, None)
    if act == "navigate":
        url = _norm_browser_url(params.get("url") or "")
        if not url:
            raise ValueError("url 不能为空")
        params["url"] = url
    timeout = 180 if act == "navigate" else 90
    res = _submit(name, params, timeout=timeout)
    res = res if isinstance(res, dict) else {"ok": False, "error": "浏览器没有返回结果"}
    ok = bool(res.get("ok"))
    page = res.get("page") or {}
    shot_b64 = res.get("screenshot_b64") or ""
    shot_url = ""
    if shot_b64:
        shot_url = _save_shot_b64(cid, shot_b64)
    sid = str(res.get("session_id") or params.get("session_id") or "")
    if not ok:
        out = str(res.get("error") or "浏览器操作失败")[:1200]
        return {"ok": False, "summary": out.splitlines()[0][:120], "output": out, "llm": out,
                "elapsed": res.get("elapsed", 0)}
    if act == "close":
        out = "后台浏览器会话已关闭"
        return {"ok": True, "summary": out, "output": out, "llm": out, "elapsed": res.get("elapsed", 0)}
    lines = []
    if act == "info":
        el = res.get("element")
        if isinstance(el, dict):
            lines.append("元素信息：selector=%s  tag=%s  visible=%s  文字=%s"
                         % (el.get("selector") or params.get("selector") or "",
                            el.get("tag") or "", el.get("visible"),
                            (el.get("text_content") or el.get("text") or "")[:80]))
        els = res.get("elements")
        if isinstance(els, list) and els:
            lines.append("页面「%s」可交互元素（%d 个）：" % (page.get("title") or "", len(els)))
            for i, e in enumerate(els[:24], 1):
                sel = str(e.get("selector") or "")
                lab = str(e.get("text") or e.get("placeholder") or e.get("aria") or "").replace("\n", " ").strip()[:30]
                lines.append("%d. %s  [%s] %s" % (i, sel, e.get("tag") or "", lab))
        if res.get("hint"):
            lines.append(str(res.get("hint")))
    elif act == "verify":
        kinds = "、".join(str(k) for k in (res.get("detected") or [])) or "未识别"
        if res.get("verified"):
            if res.get("had_captcha"):
                lines.append("页面出现过人机验证（类型：%s），已自动尝试通过（方法：%s，尝试 %s 次）。"
                             % (kinds, res.get("method") or "无", res.get("attempts") or 0))
            else:
                lines.append("当前页面没有检测到人机验证（类型：%s）。" % kinds)
            lines.append("结论：verified=true，当前页面已没有人机验证，可以继续原任务。")
        else:
            lines.append("页面仍有人机验证未通过（verified=false）：类型=%s，已尝试方法=%s，尝试次数=%s。"
                         % (kinds, res.get("method") or "无", res.get("attempts") or 0))
            lines.append("截图已展示给用户。请如实告诉用户遇到哪种验证、没有通过，不要谎称已经通过。")
        if page.get("title"):
            lines.append("页面：%s" % page.get("title"))
        if page.get("url"):
            lines.append("网址：%s" % page.get("url"))
        if res.get("hint"):
            lines.append(str(res.get("hint")))
    else:
        lines.append("页面：%s" % (page.get("title") or "（无标题）"))
        if page.get("url"):
            lines.append("网址：%s" % page.get("url"))
        text = str(page.get("text") or "").strip()
        if text:
            lines.append("正文：\n" + text[:1800])
        links = page.get("links") or []
        if links:
            ls = []
            for l in links[:12]:
                if isinstance(l, dict) and l.get("text"):
                    ls.append("%s -> %s" % (str(l.get("text"))[:50], str(l.get("href"))[:150]))
            if ls:
                lines.append("链接：\n" + "\n".join(ls))
        if res.get("hint"):
            lines.append(str(res.get("hint")))
    if sid:
        lines.append("session_id=%s（后续 browser_* 操作带上它）" % sid)
    if shot_b64:
        sz = _img_size(shot_b64)
        if sz:
            lines.append("画面 %dx%d（后台浏览器视口截图，坐标可直接照图填）" % sz)
    out = "\n".join(lines)
    if len(out) > 6000:
        out = out[:6000] + "…"
    rr = {"ok": True, "summary": (out.splitlines()[0][:120] if out else "已完成"),
          "output": out, "llm": out, "elapsed": res.get("elapsed", 0)}
    if shot_url:
        rr["screenshot_url"] = shot_url
        rr["screenshots"] = [shot_url]
    if shot_b64:
        du = _image_data_url(shot_b64, IMAGE_MAX_WIDTH_DESKTOP)
        if du:
            rr["images_b64"] = [du]
    return rr


def _tool_desktop(project, cid, name, args):
    params = dict(args or {})
    for k in ("session_id", "scope", "crop", "trim", "title", "hwnd", "text", "off", "index", "combo"):
        if k in args and args[k] in (None, ""):
            params.pop(k, None)
    if name == "desktop_launch":
        path = args.get("path")
        cwd = args.get("cwd")
        if path and not cwd:
            try:
                cwd = os.path.dirname(_resolve_path(project, path))
                params["cwd"] = cwd
            except Exception:
                pass
    timeout = 90 if name != "desktop_screenshot" else 60
    res = _submit(name, params, timeout=timeout)
    res = res if isinstance(res, dict) else {"ok": False, "error": "桌面工具没有返回结果"}
    shot_url = ""
    shot_b64 = res.get("screenshot_b64") or ""
    if shot_b64:
        shot_url = _save_shot_b64(cid, shot_b64)
        res = dict(res)
        res.pop("screenshot_b64", None)
    ok = bool(res.get("ok"))
    out = str(res.get("output") or res.get("summary") or res.get("error") or "")
    if not out and ok:
        out = "操作已完成"
    if name == "desktop_windows" and isinstance(res.get("windows"), list):
        out = "\n".join(str(x) for x in res.get("windows")[:40]) or "当前没有可见窗口"
    elif name == "desktop_launch" and ok:
        _fg = bool(res.get("foreground"))
        out = ("已在前台打开 %s（session_id=%s）" if _fg else "已在后台启动 %s（窗口最小化、不抢焦点，不打扰用户；session_id=%s）") % (
            args.get("app") or args.get("path") or "", res.get("session_id") or "")
    elif name == "desktop_screenshot" and ok:
        out = "截图已完成，画面已交给用户查看，同时你也可以直接看到这张图"
        if res.get("screenshot_error"):
            out += "；" + str(res.get("screenshot_error"))
    elif name == "desktop_attach" and ok:
        head = "已接管窗口「%s」（session_id=%s）" % (res.get("window_title") or "", res.get("session_id") or "")
        els = str(res.get("elements_text") or "")
        out = head + ("\n窗口里可点的控件：\n" + els if els else "\n没读到控件清单，可以直接看截图按坐标点")
    elif name == "desktop_click_text" and ok:
        out = "已按文字点击「%s」（%s）" % (res.get("clicked") or args.get("text") or "",
                                          "UI Automation" if res.get("via") == "uia" else "OCR")
        if res.get("focus") is not None:
            out += "\n点完焦点在：「%s」%s" % (res.get("focus") or "未知",
                                            "（这是个输入框，可以直接输入）" if res.get("focus_editable") else "")
    elif name == "desktop_send":
        out = ("已输入「%s」%s" % (res.get("typed") or args.get("text") or "",
                                 "并回车发送" if res.get("submitted") else "")
               + "\n输入框当前内容：「%s」" % (str(res.get("value_after") or "")[:120]))
        if res.get("check") == "unknown":
            out += "\n【未确认】读不到输入框内容，不能确认文字是否真的输进去了；请看截图/窗口标题是否变化。"
    elif name == "browser_open" and ok:
        out = "已用 %s 打开 %s" % (res.get("browser") or "浏览器", res.get("url") or args.get("url") or "")
        if res.get("window_title"):
            out += "\n窗口标题：「%s」" % res.get("window_title")
        if res.get("loaded"):
            out += "（页面已加载）"
        if res.get("note"):
            out += "\n" + str(res.get("note"))
    elif name == "desktop_click" and ok and res.get("focus") is not None:
        out = ("已点击并成功，焦点现在在：「%s」%s" % (res.get("focus") or "未知",
                                               "（输入框，可以直接输入）" if res.get("focus_editable") else ""))
    elif name == "desktop_type" and ok:
        out = "已输入「%s」" % (res.get("typed") or args.get("text") or "")
        if res.get("value_after") is not None:
            out += "\n输入框当前内容：「%s」" % str(res.get("value_after"))[:120]
        if res.get("check") == "unknown":
            out += "\n【未确认】读不到输入框内容，不能确认文字是否真的输进去了。"
    elif name == "desktop_solo" and ok:
        out = str(res.get("output") or ("已进入单窗口显示：其它窗口最小化 %s 个，任务栏隐藏 %s 个"
                                        % (res.get("hidden_windows", 0), res.get("taskbar_hidden", 0))))
    elif name == "desktop_key" and ok:
        out = "已按下 %s 键" % (args.get("key") or "")
    if shot_b64 and name.startswith("desktop_"):
        sz = _img_size(shot_b64)
        if sz:
            if sz[0] > IMAGE_MAX_WIDTH_DESKTOP:
                out += ("\n画面 %dx%d（已等比缩到 %d 宽；填坐标请按 %dx%d 换算）"
                        % (sz[0], sz[1], IMAGE_MAX_WIDTH_DESKTOP, sz[0], sz[1]))
            else:
                out += "\n画面 %dx%d，和窗口像素一一对应，坐标直接照图填。" % sz
    if len(out) > 4000:
        out = out[:4000] + "…"
    summary = out.splitlines()[0][:120] if out else ("已完成" if ok else "操作失败")
    rr = {"ok": ok, "summary": summary, "output": out, "llm": out,
          "elapsed": res.get("elapsed", 0)}
    if shot_url:
        rr["screenshot_url"] = shot_url
        rr["screenshots"] = [shot_url]
    data_url = _image_data_url(shot_b64, IMAGE_MAX_WIDTH_DESKTOP) if shot_b64 else ""
    if data_url:
        rr["images_b64"] = [data_url]
    if res.get("downloads"):
        rr["downloads"] = res.get("downloads")
    return rr


def _tool_wait(args, stop_event):
    try:
        sec = int(min(max(float(args.get("seconds") or 5), 0.2), 120))
    except Exception:
        sec = 5
    stop_event.wait(sec)
    reason = str(args.get("reason") or "")
    msg = "已等待 %d 秒%s" % (sec, ("（%s）" % reason) if reason else "")
    return {"ok": True, "summary": msg, "output": msg, "llm": msg}


# ------------------------------------------------------------------ 主站工具（联网搜索 / SSO / 新启年生态工具）
SERVER_TOOL_PREFIXES = ("dns_", "cdn_", "mail_", "api_", "seven_", "mozhu_")
_SERVER_DEFS = {"tools": [], "ts": 0.0}
ASK_USER_WAIT = 1500            # 等用户回答的最长时间（秒）


def is_server_tool(name):
    name = str(name or "")
    return name in ("web_search", "sso_info", "design_guide", "preview") or name.startswith(SERVER_TOOL_PREFIXES)


def _http_get_json(url, headers=None, timeout=60):
    req = urllib.request.Request(url, method="GET")
    req.add_header("User-Agent", "NewEraAI-LocalEngine/2.0")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
        try:
            return r.status, json.loads(raw)
        except Exception:
            return r.status, {"ok": False, "error": raw[:300]}


def server_tool_defs():
    """向主站拉取本地电脑可用的主站工具定义（联网搜索、SSO、DNS/CDN/邮箱/API/SevenEndpoint/墨竹）。"""
    now = time.time()
    if _SERVER_DEFS["tools"] and now - _SERVER_DEFS["ts"] < 300:
        return list(_SERVER_DEFS["tools"])
    if not _server() or not _token():
        return list(_SERVER_DEFS["tools"])
    try:
        status, data = _http_get_json(_server() + "/api/local/runtime/tool_defs",
                                      {"X-Local-Token": _token()}, timeout=20)
        tools_list = (data or {}).get("tools") if isinstance(data, dict) else None
        if isinstance(tools_list, list):
            _SERVER_DEFS["tools"] = tools_list
            _SERVER_DEFS["ts"] = now
    except Exception:
        pass
    return list(_SERVER_DEFS["tools"])


def _tool_server(cid, name, args, confirmed=False):
    """调用主站上的工具（web_search / sso_info / design_guide / 生态工具）。"""
    if not _server() or not _token():
        raise RuntimeError("主站未连接，暂时无法使用 %s" % name)
    body = {"cid": cid, "name": name, "args": args or {}, "confirmed": bool(confirmed)}
    timeout = 300 if name == "web_search" else 180
    try:
        status, data = _http_json(_server() + "/api/local/runtime/tool", body,
                                  {"X-Local-Token": _token()}, timeout=timeout)
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        try:
            detail = json.loads(detail).get("detail") or detail
        except Exception:
            pass
        raise RuntimeError("%s 调用失败：%s" % (name, str(detail)[:300] or ("HTTP %d" % e.code)))
    data = data if isinstance(data, dict) else {}
    if not data.get("ok") and not data.get("summary") and not data.get("output"):
        raise RuntimeError(str(data.get("error") or ("%s 没有返回结果" % name))[:300])
    ok = bool(data.get("ok"))
    out = str(data.get("output") or data.get("error") or data.get("summary") or "")
    summary = str(data.get("summary") or "")
    if not summary:
        summary = out.splitlines()[0][:120] if out else ("已完成" if ok else "调用失败")
    rr = {"ok": ok, "summary": summary[:200], "output": out, "llm": out}
    if not ok:
        rr["error"] = str(data.get("error") or summary)[:400]
    if isinstance(data.get("sources"), list) and data.get("sources"):
        rr["sources"] = data.get("sources")
    return rr


def _wait_user_answer(cid, stop_event=None, timeout=ASK_USER_WAIT, grace_gone=25):
    """轮询主站，等用户在界面上回答（ask_user 工具卡或确认面板）。返回 (是否回答, 回答文本)。"""
    deadline = time.time() + timeout
    gone_since = 0.0
    url = _server() + "/api/local/runtime/answer?cid=" + urllib.parse.quote(str(cid or ""))
    while time.time() < deadline:
        if stop_event is not None and stop_event.is_set():
            return False, ""
        try:
            status, data = _http_get_json(url, {"X-Local-Token": _token()}, timeout=20)
        except Exception:
            time.sleep(1.0)
            continue
        data = data if isinstance(data, dict) else {}
        if data.get("answered"):
            return True, str(data.get("answer") or "")
        if data.get("gone"):
            if not gone_since:
                gone_since = time.time()
            elif time.time() - gone_since > grace_gone:
                return False, ""
        else:
            gone_since = 0.0
        time.sleep(0.7)
    return False, ""


def _tool_ask_user(cid, args, stop_event):
    question = str(args.get("question") or "").strip()
    if not question:
        raise ValueError("ask_user 需要 question 参数")
    ok, answer = _wait_user_answer(cid, stop_event)
    if not ok:
        raise RuntimeError("用户还没有回答（或已停止等待）。请如实告诉用户需要他回答这个问题，不要把答案编出来。")
    answer = answer.strip() or "（用户没有输入内容）"
    return {"ok": True, "summary": "用户回答：" + answer[:200], "output": answer[:2000],
            "llm": "用户回答：" + answer[:2000]}


def _tool_cdn_deploy(cid, args, stop_event, emit):
    """部署到用户的新启年 CDN 站点：先在对话里弹确认面板，用户点“允许本次操作”才真正部署。"""
    sid = str(args.get("site_id") or "")
    q = "需要你确认：允许把文件部署到新启年 CDN 站点（site_id=%s）吗？" % (sid or "未指定")
    if emit:
        try:
            emit({"type": "question", "question": q, "options": ["允许本次操作", "拒绝"],
                  "tool": "cdn_deploy", "allow_all": False})
        except Exception:
            pass
    ok, answer = _wait_user_answer(cid, stop_event)
    allowed = bool(ok) and ("允许" in answer) and ("拒绝" not in answer)
    if not allowed:
        msg = "用户没有允许本次部署，未执行 cdn_deploy。"
        return {"ok": False, "summary": msg, "output": msg, "llm": msg, "error": msg}
    return _tool_server(cid, "cdn_deploy", args, confirmed=True)


def _execute_tool(cid, project, name, args, stop_event, emit=None, uploads=None):
    if name == "terminal_exec":
        return _tool_terminal_exec(project, args)
    if name == "write_file":
        return _tool_write_file(project, args)
    if name == "read_file":
        return _tool_read_file(project, args)
    if name == "edit_file":
        return _tool_edit_file(project, args)
    if name == "list_files":
        return _tool_list_files(project, args)
    if name == "search_files":
        return _tool_search_files(project, args)
    if name == "delete_file":
        return _tool_delete_file(project, args)
    if name == "upload_file":
        return _tool_upload_file(project, cid, args)
    if name == "view_image":
        return _tool_view_image(project, cid, args)
    if name == "list_uploads":
        return _tool_list_uploads(uploads)
    if name == "read_upload":
        return _tool_read_upload(uploads, args)
    if name == "view_upload_image":
        return _tool_view_upload_image(uploads, args)
    if name == "extract_upload":
        return _tool_extract_upload(uploads, args)
    if name in ("create_docx", "create_pptx", "create_xlsx"):
        return _tool_create_office(project, name, args)
    if name == "ask_user":
        return _tool_ask_user(cid, args, stop_event)
    if name == "cdn_deploy":
        return _tool_cdn_deploy(cid, args, stop_event, emit)
    if is_server_tool(name):
        return _tool_server(cid, name, args)
    if name in _BROWSER_TOOLS:
        return _tool_browser(cid, name, args)
    if name in _DESKTOP_TOOLS:
        return _tool_desktop(project, cid, name, args)
    if name == "wait":
        return _tool_wait(args, stop_event)
    raise ValueError("未知工具：%s" % name)


# ------------------------------------------------------------------ 工具定义（OpenAI function calling）
def _p(desc, type="string", **kw):
    d = {"type": type, "description": desc}
    d.update(kw)
    return d


def _fn(name, desc, props, required=None):
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props or {}, "required": required or []},
    }}


TOOL_DEFS = [
    _fn("terminal_exec",
        "在用户本地 Windows 电脑上执行命令（默认 PowerShell，可传 shell=bash 使用 Git Bash，shell=cmd 使用 cmd）。"
        "默认工作目录是当前对话项目目录。设置壁纸、改注册表、下载文件、启动程序、编译等都可以用本工具。"
        "长命令可把 timeout 设为 900；后台常驻用 background=true。",
        {"command": _p("完整命令"),
         "shell": _p("powershell / bash / cmd，默认 powershell"),
         "cwd": _p("工作目录（可选，默认当前对话项目目录）"),
         "timeout": _p("超时秒数，默认 120，最大 900", "number"),
         "background": _p("是否后台运行", "boolean")},
        ["command"]),
    _fn("write_file", "新建或整体覆盖文件（UTF-8）。路径相对当前对话项目目录。",
        {"filename": _p("文件路径"), "content": _p("完整文件内容")}, ["filename", "content"]),
    _fn("read_file", "读取文本文件内容，可指定起止行号。",
        {"filename": _p("文件路径"), "start_line": _p("起始行", "integer"),
         "end_line": _p("结束行", "integer")}, ["filename"]),
    _fn("edit_file", "对已有文件做精确字符串替换，old_string 需唯一。",
        {"filename": _p("文件路径"), "old_string": _p("要替换的原文"),
         "new_string": _p("替换后的内容"), "replace_all": _p("是否全部替换", "boolean")},
        ["filename", "old_string", "new_string"]),
    _fn("list_files", "列出当前对话项目目录里的文件。", {}),
    _fn("search_files", "在当前对话项目目录里搜索文本内容。",
        {"query": _p("搜索关键词"), "max_results": _p("最多结果数", "integer")}, ["query"]),
    _fn("delete_file", "删除文件。", {"filename": _p("文件路径")}, ["filename"]),
    _fn("desktop_windows", "列出本机当前可见的窗口标题（看有哪些应用在跑）。", {}),
    _fn("desktop_attach",
        "接管一个已经在运行的窗口（用户自己开着的软件）。返回 session_id 和窗口里可点的控件清单 elements_text。"
        "之后用 session_id 或 title 去截图/点击/输入都行；solo=true 会同时进入单窗口沉浸显示。",
        {"title": _p("窗口标题（可只写一部分）"), "hwnd": _p("窗口句柄", "integer"),
         "solo": _p("是否只显示这个窗口", "boolean")}),
    _fn("desktop_screenshot",
        "截取窗口或桌面并把画面返回给你看（你能直接看到图）。只截某个窗口时传 session_id 或 title/hwnd，"
        "画面就是这个窗口本身，不含桌面和任务栏。",
        {"session_id": _p("应用会话 ID"),
         "title": _p("窗口标题（可只写一部分）"), "hwnd": _p("窗口句柄", "integer"),
         "scope": _p("window / all / screen"), "solo": _p("截图前先只显示这个窗口", "boolean"),
         "crop": _p("裁剪区域 [x,y,w,h]"), "trim": _p("是否裁剪纯色边框", "boolean")}),
    _fn("browser_navigate",
        "后台浏览器打开网址（无头浏览器，不弹窗口、不抢鼠标，不打扰用户）。返回页面标题、正文、链接和截图，"
        "返回的 session_id 后面所有 browser_* 都要带上。url 传完整网址或域名都行（例 https://www.bilibili.com / bilibili.com），"
        "不是网址的词会自动用必应搜索。用户说“打开/看看某个网页”“上网搜一下”“查一下网站上的信息”第一步就用它；"
        "不要用 desktop_* 去操控浏览器窗口，也不要 terminal 用 curl 当浏览器。同一任务复用同一个 session_id。",
        {"url": _p("要打开的网址或搜索词"),
         "full_page": _p("true=整页长截图，默认 false 只看当前视口", "boolean"),
         "mobile": _p("true=手机视口 390x844", "boolean"),
         "session_id": _p("复用已打开的会话时填它；首次留空")},
        ["url"]),
    _fn("browser_screenshot", "给后台浏览器当前页面重新截图（截图会展示给用户，你也能直接看到）。",
        {"session_id": _p("浏览器会话 ID"), "full_page": _p("整页长截图", "boolean")}, ["session_id"]),
    _fn("browser_info",
        "看后台页面上的真实可交互元素：不传 selector/text 返回全部可交互元素的 selector 和文字；"
        "传了返回该元素是否可见和位置。点/输入前不确定就用它拿真实选择器，不要猜。",
        {"session_id": _p("浏览器会话 ID"), "selector": _p("CSS 选择器"),
         "text": _p("按可见文字找"), "timeout": _p("等待毫秒，默认 6000", "number")}, ["session_id"]),
    _fn("browser_click",
        "在后台页面点击按钮/链接。优先用 text（可见文字，最稳），其次 selector（来自 browser_info），最后才是 x/y 坐标。"
        "点击后返回新页面状态和截图。",
        {"session_id": _p("浏览器会话 ID"), "text": _p("可见文字，如「登录」「搜索」"),
         "selector": _p("CSS 选择器"), "x": _p("视口 x", "number"), "y": _p("视口 y", "number"),
         "timeout": _p("等待毫秒，默认 6000", "number")}, ["session_id"]),
    _fn("browser_type",
        "往后台页面的输入框填文字（搜索框、登录框、表单）。selector 指定输入框（来自 browser_info），不填就填到当前焦点。"
        "submit=true 填完回车提交。",
        {"session_id": _p("浏览器会话 ID"), "text": _p("要输入的文字"),
         "selector": _p("输入框 CSS 选择器"), "submit": _p("填完回车", "boolean")}, ["session_id", "text"]),
    _fn("browser_press", "在后台页面按一个键，例如 Enter、Escape、Tab、PageDown。",
        {"session_id": _p("浏览器会话 ID"), "key": _p("键名")}, ["session_id", "key"]),
    _fn("browser_scroll", "后台页面上下滚动，dy 正数向下、负数向上，默认 600。",
        {"session_id": _p("浏览器会话 ID"), "dy": _p("滚动像素", "number")}, ["session_id"]),
    _fn("browser_back", "后台浏览器后退一页。", {"session_id": _p("浏览器会话 ID")}, ["session_id"]),
    _fn("browser_close", "关掉后台浏览器会话，释放资源（任务结束时调用）。",
        {"session_id": _p("浏览器会话 ID")}, ["session_id"]),
    _fn("browser_hover", "鼠标悬停到元素上展开菜单/提示（selector 或 text 指定）。",
        {"session_id": _p("浏览器会话 ID"), "selector": _p("CSS 选择器"), "text": _p("可见文字"),
         "timeout": _p("等待毫秒", "number")}, ["session_id"]),
    _fn("browser_drag", "拖动/滑动滑块、轮播图。起点 selector/text 或 x/y，终点 to_selector/to_text 或 to_x/to_y。",
        {"session_id": _p("浏览器会话 ID"), "selector": _p("起点选择器"), "text": _p("起点文字"),
         "x": _p("起点 x", "number"), "y": _p("起点 y", "number"),
         "to_selector": _p("终点选择器"), "to_text": _p("终点文字"),
         "to_x": _p("终点 x", "number"), "to_y": _p("终点 y", "number"),
         "steps": _p("分几步", "number")}, ["session_id"]),
    _fn("browser_select", "原生下拉框选一项：selector 指向 select，按 label / value / index 选。",
        {"session_id": _p("浏览器会话 ID"), "selector": _p("select 的 CSS 选择器"),
         "label": _p("显示文本"), "value": _p("option 的值"), "index": _p("第几项，从 0 开始", "number")},
        ["session_id", "selector"]),
    _fn("browser_wait", "等页面：等 selector 元素出现 / 等 text 文字出现 / 纯等 seconds 秒。",
        {"session_id": _p("浏览器会话 ID"), "selector": _p("等这个元素"), "text": _p("等这段文字"),
         "seconds": _p("等几秒", "number"), "timeout": _p("最长毫秒，默认 15000", "number")}, ["session_id"]),
    _fn("browser_verify",
        "自动识别当前网页上的人机验证（验证码）并尝试自动通过：复选框类（「我不是机器人」「请验证您是真人」）、"
        "滑块/拖动拼图类、常见验证 iframe（reCAPTCHA / hCaptcha / Turnstile）。只要传 session_id 直接调用，"
        "脚本会自动扫描整个页面；页面弹出验证码或提示「请验证您是真人」时第一时间调本工具，不要靠 browser_click 瞎猜。"
        "返回 verified=true 表示当前页面已没有人机验证，可以继续原任务；verified=false 表示仍未通过，"
        "此时截图已展示给用户，要如实说明遇到哪种验证，不要谎称已经通过。",
        {"session_id": _p("浏览器会话 ID"),
         "selector": _p("可选：验证码容器 CSS 选择器；一般不用传，默认扫描全页")}, ["session_id"]),
    _fn("browser_swipe",
        "browser_drag 的别名，语义就是「滑一下」：拖动滑块、轮播图。参数同 browser_drag。",
        {"session_id": _p("浏览器会话 ID"), "selector": _p("起点元素 CSS 选择器"),
         "x": _p("起点 x", "number"), "y": _p("起点 y", "number"),
         "to_x": _p("终点 x", "number"), "to_y": _p("终点 y", "number"),
         "steps": _p("滑动分几步完成，默认 20", "number")}, ["session_id"]),
    _fn("browser_open",
        "【前台可见】在桌面上用看得见的浏览器窗口打开网址（Chrome 优先，其次 Edge/默认浏览器），一次调用完成，"
        "返回窗口标题和截图。只在用户明确要在桌面上看到浏览器窗口时才用（例如“在桌面打开给我看”"
        "“操控我桌面上的谷歌浏览器访问某网站”）；一般的打开网页/查资料用后台的 browser_navigate。"
        "url 可以传完整网址或域名，不是网址的词会自动用必应搜索。"
        "不要去点浏览器地址栏、不要按 Ctrl+L 输入网址，也不要用终端查浏览器历史或进程来确认。",
        {"url": _p("要打开的网址或搜索词"),
         "browser": _p("chrome / edge，默认 chrome"),
         "new_window": _p("是否新开窗口", "boolean")},
        ["url"]),
    _fn("desktop_click_text",
        "按文字点按钮，例如 text=“开始新对话”。内部用 UI Automation / OCR 找到控件并点击，点完自动回一张截图。"
        "要操作图形界面里的按钮优先用这个，不要写 PowerShell 脚本。",
        {"text": _p("按钮或控件上的文字"), "session_id": _p("应用会话 ID"),
         "title": _p("窗口标题（可只写一部分）"), "hwnd": _p("窗口句柄", "integer")},
        ["text"]),
    _fn("desktop_send",
        "一步把文字送进输入框并发送：自动点准输入框、粘贴文字（支持中文）、回车，然后读回输入框内容确认。"
        "给聊天框/搜索框发消息就用这一个工具，不要连着点好几次再输入。",
        {"text": _p("要输入的文字"), "submit": _p("是否回车发送，默认 true", "boolean"),
         "into": _p("输入框的控件名（不确定就不用传）"),
         "session_id": _p("应用会话 ID"), "title": _p("窗口标题"), "hwnd": _p("窗口句柄", "integer")},
        ["text"]),
    _fn("desktop_click",
        "在窗口内点击，坐标以这个窗口左上角为原点（和截图上看到的像素一致）。",
        {"x": _p("x 坐标", "number"), "y": _p("y 坐标", "number"),
         "session_id": _p("应用会话 ID"), "title": _p("窗口标题"),
         "hwnd": _p("窗口句柄", "integer")}, ["x", "y"]),
    _fn("desktop_double_click", "在窗口内双击（坐标以窗口左上角为原点）。",
        {"x": _p("x 坐标", "number"), "y": _p("y 坐标", "number"),
         "session_id": _p("应用会话 ID"), "title": _p("窗口标题"),
         "hwnd": _p("窗口句柄", "integer")}, ["x", "y"]),
    _fn("desktop_type",
        "向窗口输入文字（支持中文）。会先确保焦点在输入框里，输完读回内容确认；"
        "要连输入带发送请直接用 desktop_send。",
        {"text": _p("要输入的文字"), "submit": _p("输入后回车", "boolean"),
         "into": _p("输入框的控件名（不确定就不用传）"),
         "session_id": _p("应用会话 ID"), "title": _p("窗口标题"),
         "hwnd": _p("窗口句柄", "integer")}, ["text"]),
    _fn("desktop_key_combo", "按组合键，例如 ctrl+c、ctrl+k、alt+F4。",
        {"combo": _p("组合键"), "session_id": _p("应用会话 ID"), "title": _p("窗口标题"),
         "hwnd": _p("窗口句柄", "integer")}, ["combo"]),
    _fn("desktop_key", "按单个键，例如 Enter、Escape、Tab；计算器可用 7、plus、8、Return。",
        {"key": _p("键名，例如 Enter"), "session_id": _p("应用会话 ID"), "title": _p("窗口标题"),
         "hwnd": _p("窗口句柄", "integer")}, ["key"]),
    _fn("desktop_scroll", "在窗口内滚动滚轮，clicks 正数向上、负数向下。",
        {"clicks": _p("滚轮格数", "number"), "x": _p("x 坐标", "number"), "y": _p("y 坐标", "number"),
         "session_id": _p("应用会话 ID"), "title": _p("窗口标题")}, ["clicks"]),
    _fn("desktop_solo",
        "单窗口沉浸显示：只显示目标窗口，其它窗口最小化、任务栏和桌面图标隐藏，截图也只有这个窗口。"
        "off=true 恢复原来的桌面。",
        {"session_id": _p("应用会话 ID"), "title": _p("窗口标题"), "hwnd": _p("窗口句柄", "integer"),
         "off": _p("传 true 表示恢复桌面", "boolean")}),
    _fn("desktop_launch",
        "在本机启动一个应用（如 notepad、explorer、calc、msedge、chrome），也可传 path 启动任意 EXE。"
        "默认后台启动：窗口最小化、不抢焦点、不打扰用户；只有用户明确要看到界面时才传 foreground=true。返回 session_id。",
        {"app": _p("应用名"), "path": _p("EXE 完整路径"), "args": _p("启动参数（可选）"),
         "cwd": _p("启动目录（可选）"),
         "foreground": _p("是否前台显示：默认 false（后台最小化启动）", "boolean")}),
    _fn("desktop_focus", "把窗口切到前台（按标题或句柄）。",
        {"title": _p("窗口标题"), "hwnd": _p("窗口句柄", "integer"),
         "session_id": _p("应用会话 ID")}),
    _fn("desktop_drag", "在窗口内从 (x,y) 拖动到 (to_x,to_y)。",
        {"x": _p("起点 x", "number"), "y": _p("起点 y", "number"),
         "to_x": _p("终点 x", "number"), "to_y": _p("终点 y", "number"),
         "session_id": _p("应用会话 ID"), "title": _p("窗口标题")},
        ["x", "y", "to_x", "to_y"]),
    _fn("upload_file",
        "把文件发到本次对话里供用户下载。只有用户明确要求把文件发给他（例如“发我”“给我文件”“导出来下载”）时才调用；"
        "用户只是让创建、修改、保存到桌面或某个目录、检查内容时不要调用，成品留在磁盘即可。",
        {"files": {"type": "array", "items": {"type": "string"}, "description": "文件路径数组"},
         "note": _p("可选说明")}, ["files"]),
    _fn("wait", "等待一段时间（秒），用于等启动完成等。",
        {"seconds": _p("等待秒数", "number"), "reason": _p("原因")}),
    _fn("view_image",
        "【用途】查看当前对话项目目录（或本机路径）里的图片：应用截图、生成的图表、设计稿、界面截图都会作为视觉输入给你，"
        "同时展示给用户。项目里的 png/jpg 用它；用户上传的图用 view_upload_image。",
        {"path": _p("图片路径：相对当前对话项目目录，或本机绝对路径")}, ["path"]),
    _fn("list_uploads", "列出用户在当前对话上传的所有文件（名称、类型、大小）。", {}),
    _fn("read_upload",
        "读取用户上传的文本/代码文件。压缩包请先用 extract_upload 解压，再用 path 指定压缩包内的文件路径。不要假设文件内容。",
        {"upload_id": _p("文件 ID（可选）"), "name": _p("或按文件名查找"),
         "path": _p("压缩包内文件路径（解压后使用）"),
         "start_line": _p("起始行，可选", "integer"), "end_line": _p("结束行，可选", "integer")}),
    _fn("view_upload_image",
        "查看用户上传的图片（或压缩包内图片）。调用后图片会作为视觉输入提供给你。",
        {"upload_id": _p("文件 ID（可选）"), "name": _p("或按文件名查找"),
         "path": _p("压缩包内图片路径（解压后使用）")}),
    _fn("extract_upload", "解压用户上传的 zip/tar/tar.gz/gz 文件，返回内部文件清单。",
        {"upload_id": _p("文件 ID（可选）"), "name": _p("或按文件名查找")}),
    _fn("ask_user",
        "遇到拿不准、需要用户选择的问题时，向用户提问。用户会看到选项并回答；只有真的需要用户拍板时才用，"
        "能自己判断的不要问。",
        {"question": _p("要问用户的问题"),
         "options": {"type": "array", "items": {"type": "string"},
                     "description": "最多 5 个可选项，用户也可自己输入回答"}},
        ["question"]),
    _fn("design_guide", "准备制作或重做网页、前端界面、H5 页面时调用，获取页面设计规范与工程规范。", {}),
    _fn("create_docx",
        "【办公工具】生成 Word 文档（.docx），直接保存到当前对话项目目录。"
        "适合报告、方案、说明、总结、合同草稿等文档。内容由你结构化传入，自动排版（标题、蓝色小标题、正文、要点、表格、页脚）。"
        "用户需要下载时再调用 upload_file 上传 filename。",
        {"filename": _p("保存的文件名，带 .docx，例如 产品介绍.docx"),
         "title": _p("文档标题"),
         "subtitle": _p("副标题（可选）"),
         "author": _p("署名/作者（可选）"),
         "sections": {
             "type": "array",
             "description": "章节列表。每节可含 heading、paragraphs、bullets、table、page_break",
             "items": {
                 "type": "object",
                 "properties": {
                     "heading": {"type": "string", "description": "小标题"},
                     "paragraphs": {"type": "array", "items": {"type": "string"}, "description": "正文段落"},
                     "bullets": {"type": "array", "items": {"type": "string"}, "description": "要点列表"},
                     "table": {"type": "object", "properties": {
                         "headers": {"type": "array", "items": {"type": "string"}},
                         "rows": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}}},
                         "required": ["headers", "rows"]},
                     "page_break": {"type": "boolean", "description": "本节之后是否分页"},
                 },
             },
         },
         "markdown": _p("也可以直接传 Markdown 文本（# 小标题、- 列表、| 表格），系统自动解析")},
        ["filename"]),
    _fn("create_pptx",
        "【办公工具】生成 PPT 演示文稿（.pptx，16:9），直接保存到当前对话项目目录。"
        "自动生成封面、内容页、章节页、双栏卡片页、表格页，内置蓝/深色/绿色/橙色/极简主题。"
        "用户需要下载时再调用 upload_file 上传 filename。",
        {"filename": _p("保存的文件名，带 .pptx，例如 项目汇报.pptx"),
         "title": _p("演示标题（封面标题）"),
         "subtitle": _p("副标题（可选）"),
         "author": _p("汇报人/作者（可选）"),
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
                     "left": {"type": "object", "properties": {
                         "heading": {"type": "string"},
                         "bullets": {"type": "array", "items": {"type": "string"}},
                         "paragraphs": {"type": "array", "items": {"type": "string"}}}},
                     "right": {"type": "object", "properties": {
                         "heading": {"type": "string"},
                         "bullets": {"type": "array", "items": {"type": "string"}},
                         "paragraphs": {"type": "array", "items": {"type": "string"}}}},
                     "table": {"type": "object", "properties": {
                         "headers": {"type": "array", "items": {"type": "string"}},
                         "rows": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}}},
                         "required": ["headers", "rows"]},
                     "notes": {"type": "string", "description": "演讲者备注（可选）"},
                 },
                 "required": ["title"],
             },
         },
         "content": _p("没有 slides 时可传纯文本，每行作为一个要点生成一页")},
        ["filename"]),
    _fn("create_xlsx",
        "【办公工具】生成 Excel 表格（.xlsx），直接保存到当前对话项目目录。"
        "支持多个工作表、表头深蓝样式、冻结首行、筛选、列宽与隔行底色。"
        "用户需要下载时再调用 upload_file 上传 filename。",
        {"filename": _p("保存的文件名，带 .xlsx，例如 数据统计.xlsx"),
         "title": _p("表格标题（可选）"),
         "sheet_name": _p("单表时的表名，默认 Sheet1"),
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
         }},
        ["filename"]),
]


def build_system_prompt(cid, username, project, uploads=None):
    attach = _dirs().get("attach") or os.path.join(_dirs().get("root") or ".", "attach")
    lines = []
    lines.append("你是新启年AI（NewEra Copilot）的工作模式助手，当前运行在用户自己的 Windows 电脑（本地电脑）上。"
                 "这不是云电脑，也不是虚拟桌面；所有工具都在用户本机直接执行。")
    lines.append("【工作方式】\n"
                 "- 先按用户真正的要求行事：能直接回答就直接回答；需要执行命令、操作文件、操作桌面应用时再调用工具。\n"
                 "- 不需要套用固定流程，不要为了展示结果额外制作页面或报告。\n"
                 "- 最终回复用简洁自然的中文，只讲结果；不要输出 emoji；不要暴露内部路径、端口、127.0.0.1 等内部信息，"
                 "用户明确问文件保存在哪里时可以用自然语言说明。")
    lines.append("【本地环境】\n"
                 "- 当前对话的独立项目目录：%s（文件工具的相对路径都基于这里，终端默认也在这里）。\n"
                 "- 不要使用 C:\\workspace\\neswork、/root/neswork 等云端路径；本任务所有成品放在当前项目目录。\n"
                 "- 用户上传的附件目录：%s。\n"
                 "- 终端默认是 Windows PowerShell；只有需要 bash 语法时才传 shell=\"bash\"（Git Bash 可用）。\n"
                 "- 设置桌面壁纸、修改注册表、下载/生成图片、启动程序等可以直接用 terminal_exec 执行 PowerShell，"
                 "不需要桌面键鼠工具。\n"
                 "- 网页相关的操作用后台浏览器 browser_*（无头浏览器，不弹窗口、不抢焦点，不打扰用户，和工具机同一套）：\n"
                 "  · 打开网页 / 上网搜索 / 看网站内容：browser_navigate(url=...)，支持完整网址或域名，不是网址的词自动必应搜索；"
                 "返回 session_id 后，browser_click / browser_type / browser_info / browser_scroll / browser_screenshot 都带上它；\n"
                 "  · 用户说“用浏览器打开某网站 / 搜一下 / 看看这个网页”，默认就用后台 browser_*，不要用 desktop_* 去操控浏览器窗口，"
                 "也不要用终端查浏览器历史/进程/DNS 来确认；\n"
                 "  · 只有用户明确要在桌面上看到浏览器窗口（“在桌面打开给我看”“操控我桌面上的谷歌浏览器”）时才用 browser_open；\n"
                 "  · 页面弹出验证码/滑块/「请验证您是真人」时第一时间用 browser_verify（传 session_id），不要瞎猜着点；\n"
                 "- 桌面操控 desktop_* 是前台操作（会切窗口、动鼠标）：只在用户明确要操控他桌面上的窗口/软件时用，"
                 "不要为了点一个按钮去写 PowerShell 脚本、"
                 "也不要用 SendKeys/UIAutomation 脚本代替：\n"
                 "  · 用户自己已经在跑的软件：先 desktop_attach（title 写窗口标题的一部分）拿到 session_id 和控件清单；\n"
                 "  · 点按钮优先 desktop_click_text（text 写按钮上的字），失败再按截图上的坐标 desktop_click；\n"
                 "  · 要给某个框里填字并发送（聊天输入框、搜索框），直接用 desktop_send 一次做完，\n"
                 "    不要“点一下-输入-再点一下-再输入”地反复试；\n"
                 "  · desktop_click / desktop_type / desktop_send 的返回里会写“焦点在哪个控件”“输入框当前内容”，\n"
                 "    看到内容正确就说明成功了，立刻做下一步，不要重复点同一个地方；\n"
                 "  · 看到【未确认】或“文字没进到输入框”时不要反复重试同一招：是打开网页就改用后台 browser_navigate"
                 "（或要可见窗口时 browser_open）；\n"
                 "  · desktop_launch 启动应用默认后台（最小化、不抢焦点）；只有用户明确要看到界面才传 foreground=true；\n"
                 "  · 每次 desktop_* 都会把这一步的窗口截图直接给你看（返回里会写画面尺寸），照着图判断下一步，\n"
                 "    别反复空截图；\n"
                 "  · 要给用户只看一个窗口时用 desktop_solo（其它窗口和任务栏都会藏起来），结束时 desktop_solo off=true 还原。\n"
                 "- 文件：新建/整体覆盖用 write_file，局部修改用 edit_file，查看用 read_file/list_files/search_files。\n"
                 "- 图片和用户上传的附件：项目里的图片（截图、生成的图表）用 view_image(path=...) 看（会同时展示给用户）；"
                 "用户上传的文本/代码用 list_uploads + read_upload 读，上传的图片用 view_upload_image，压缩包用 extract_upload 解压后再读；"
                 "不要假设上传文件的内容。\n"
                 "- 办公文件：用户要 Word/PPT/Excel 时直接用 create_docx / create_pptx / create_xlsx 生成到当前项目目录，"
                 "内容写在参数里一次生成；不要用 write_file 往文本项目里塞二进制，也不要写脚本手搓 Office 文件。\n"
                 "- 联网搜索用 web_search（主站联网搜索，返回标题、链接、正文）；查资料、核对最新信息、找官网时优先用它。"
                 "新启年生态工具也能直接调用：sso_info（当前账号资料）、dns_* / cdn_* / mail_* / api_* / seven_* / mozhu_*（DNS、CDN、邮箱、API 平台、SevenEndpoint 杀毒控制台、墨竹论坛）。\n"
                 "- 预览：用户说“预览链接 / 给我预览 / 公网地址 / 预览一下”或做好了本地网站想让用户直接打开看时，"
                 "先用终端在本机启动服务（如项目目录里 python -m http.server 8090），再调用 preview 工具"
                 "（action=\"create\", local_port=8090, protocol=\"tcp\", mode=\"domain\"），把返回的 "
                 "https://p-xxxxxxxx.preview.newera2625.top/ 链接原样告诉用户并说明 1 小时内有效；"
                 "不要用 127.0.0.1 链接当预览，也不要改为调用 cdn_deploy（只有用户明确说部署到 CDN 才用 CDN）。\n"
                 "- 要做网页、前端界面、H5 页面时先调用 design_guide 拿页面设计规范；拿不准、需要用户在几个选项里做选择时用 ask_user 问用户，不要自己替用户拍板。\n"
                 "- 成品按用户要求放到指定位置（桌面、项目目录等）就完成了；只有用户明确要文件发到对话里才用 upload_file，\n"
                 "  自己不要主动上传副本，也不要在回复里汇报上传。\n"
                 "- 写文件改文件不要用 PowerShell here-string 拼大段代码，优先用 write_file；命令失败先看报错换正确方式。"
                 % (project, attach))
    if uploads:
        names = []
        for u in uploads:
            if isinstance(u, dict) and u.get("name"):
                names.append("- %s（%s）" % (u["name"], os.path.join(attach, u["name"])))
        if names:
            lines.append("【本轮上传的附件】\n" + "\n".join(names))
    lines.append("当前用户：%s。" % (username or "用户"))
    return "\n\n".join(lines)


# ------------------------------------------------------------------ 主循环
class LocalRun:
    def __init__(self, body):
        self.cid = str(body.get("cid") or "")
        self.run_id = str(body.get("run_id") or uuid.uuid4().hex[:12])
        self.title = str(body.get("title") or "")
        self.username = str(body.get("username") or "")
        self.model = str(body.get("model") or "")
        self.thinking = str(body.get("thinking") or "adaptive")
        self.effort = body.get("effort")
        self.message_for_ai = str(body.get("message_for_ai") or body.get("message") or "")
        self.history = body.get("history") if isinstance(body.get("history"), list) else []
        self.uploads = body.get("uploads") if isinstance(body.get("uploads"), list) else []
        self.stop_event = threading.Event()
        self.project = project_dir(self.cid)
        self.tools_used = []
        self.reasoning_parts = []
        self.final_text = ""
        self._last_sig = ""
        self._last_ok = False
        self.tool_defs = None

    def all_tools(self):
        """本地工具 + 主站工具（联网搜索 / SSO / 新启年生态工具，定义从主站拉取，和云端保持一致）。"""
        extra = server_tool_defs()
        have = {d["function"]["name"] for d in TOOL_DEFS}
        return list(TOOL_DEFS) + [d for d in extra if (d.get("function") or {}).get("name") not in have]

    def emit(self, ev):
        ev = dict(ev or {})
        ev.setdefault("ts", time.time())
        _post_event(self.cid, self.run_id, ev)

    @staticmethod
    def _trim_images(messages):
        """只保留最近 MAX_INLINE_IMAGES 张画面，避免上下文无限膨胀。"""
        img_msgs = [m for m in messages if isinstance(m.get("content"), list)]
        while len(img_msgs) > MAX_INLINE_IMAGES:
            old = img_msgs.pop(0)
            try:
                messages.remove(old)
            except ValueError:
                pass

    @staticmethod
    def _strip_images(messages):
        """模型不支持看图时，把带图的消息降级成纯文本。"""
        for i, m in enumerate(list(messages)):
            if isinstance(m.get("content"), list):
                texts = [p.get("text") or "" for p in m["content"] if isinstance(p, dict) and p.get("type") == "text"]
                keep = "\n".join(t for t in texts if t) or "（这一步的画面已省略）"
                messages[i] = {"role": m.get("role"), "content": keep}

    def ask(self, messages):
        tools = self.tool_defs or TOOL_DEFS
        try:
            return _llm_call(self.cid, messages, tools, self.model, self.thinking,
                             self.effort, self.stop_event)
        except RuntimeError as e:
            msg = str(e).lower()
            if any(k in msg for k in ("image", "vision", "multimodal", "图片", "不支持图")):
                self._strip_images(messages)
                self.emit({"type": "status", "text": "当前模型不支持看图，已改为文字模式继续"})
                return _llm_call(self.cid, messages, tools, self.model, self.thinking,
                                 self.effort, self.stop_event)
            raise

    def run(self):
        try:
            self.emit({"type": "status", "text": "本地电脑正在处理…"})
            self.tool_defs = self.all_tools()
            system = build_system_prompt(self.cid, self.username, self.project, self.uploads)
            messages = [{"role": "system", "content": system}]
            for m in self.history[-20:]:
                role = m.get("role")
                content = m.get("content")
                if role in ("user", "assistant") and content:
                    messages.append({"role": role, "content": str(content)})
            messages.append({"role": "user", "content": self.message_for_ai or "请继续。"})

            final_content = ""
            trunc_retries = 0
            empty_retries = 0
            for turn in range(MAX_TURNS):
                if self.stop_event.is_set():
                    return
                data = self.ask(messages)
                if data is None:
                    return
                content = str(data.get("content") or "")
                reasoning = str(data.get("reasoning") or "")
                tool_calls = data.get("tool_calls") or []
                finish_reason = str(data.get("finish_reason") or "")
                if reasoning:
                    self.reasoning_parts.append(reasoning)
                    for i in range(0, len(reasoning), 400):
                        self.emit({"type": "reasoning", "text": reasoning[i:i + 400]})
                if not tool_calls:
                    stripped = content.strip()
                    # 输出被长度限流截断（常常只输出了思考就断了）：让模型接着做，不能当作已完成
                    if finish_reason == "length" and trunc_retries < 3:
                        trunc_retries += 1
                        self.emit({"type": "status", "text": "输出被截断，正在继续完成…"})
                        messages.append({"role": "assistant", "content": stripped or "…"})
                        messages.append({"role": "user", "content":
                                         "（系统提示）你上一轮输出因长度限制被截断了，用户的任务还没有完成。"
                                         "请直接接着完成任务：需要调用工具就立刻调用工具，"
                                         "或者一次给出完整但简短的最终回复，不要再重复思考。"})
                        continue
                    # 只返回了思考、既没有正文也没有工具调用：重试一次要模型继续，不能假装“已经处理完成”
                    if not stripped:
                        if empty_retries < 1:
                            empty_retries += 1
                            self.emit({"type": "status", "text": "模型没有返回内容，正在重试…"})
                            messages.append({"role": "assistant", "content": "…"})
                            messages.append({"role": "user", "content":
                                             "（系统提示）你上一轮只输出了思考，没有输出任何正文也没有调用工具，"
                                             "用户的任务还没有完成。请直接继续：需要调用工具就调用工具，"
                                             "不需要就给一两句简短的最终回复，不要留空。"})
                            continue
                        final_content = "模型这次没有返回有效内容（输出在思考阶段就中断了），任务还没有完成。请再发一次，或换一个模型重试。"
                        break
                    final_content = stripped
                    break

                calls = []
                for i, tc in enumerate(tool_calls):
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function") or {}
                    name = str(fn.get("name") or "")
                    raw_args = fn.get("arguments")
                    if isinstance(raw_args, dict):
                        args = raw_args
                        args_str = json.dumps(args, ensure_ascii=False)
                    else:
                        args_str = str(raw_args or "{}")
                        try:
                            args = json.loads(args_str) if args_str.strip() else {}
                        except Exception:
                            args = {}
                        if not isinstance(args, dict):
                            args = {}
                    call_id = str(tc.get("id") or ("call_" + uuid.uuid4().hex[:12]))
                    calls.append({"id": call_id, "name": name, "args": args, "args_str": args_str})

                assistant_msg = {"role": "assistant", "content": content,
                                 "tool_calls": [{"id": c["id"], "type": "function",
                                                 "function": {"name": c["name"], "arguments": c["args_str"]}}
                                                for c in calls]}
                if reasoning:
                    assistant_msg["reasoning_content"] = reasoning
                messages.append(assistant_msg)

                for c in calls:
                    if self.stop_event.is_set():
                        return
                    name, args, call_id = c["name"], c["args"], c["id"]
                    sig = name + "|" + json.dumps(args, ensure_ascii=False, sort_keys=True)
                    if name in _DEDUPE_TOOLS and self._last_sig == sig and self._last_ok:
                        note = ("这一步与上一步完全相同（%s），已经执行过，结果同上，没有重复执行。请按已有结果继续。"
                                % name)
                        self.emit({"type": "tool_call", "id": call_id, "name": name,
                                   "args": args, "args_text": "(重复调用，已跳过)", "worker": "本地电脑"})
                        self.emit({"type": "tool_result", "id": call_id, "name": name, "ok": True,
                                   "summary": "重复调用已跳过", "output": note, "worker": "本地电脑",
                                   "elapsed": 0})
                        messages.append({"role": "tool", "tool_call_id": call_id, "content": note})
                        continue
                    display_args = args
                    args_text = ""
                    if name in ("write_file", "read_file", "edit_file", "delete_file"):
                        args_text = str(args.get("filename") or args.get("path") or "")
                        if name == "write_file":
                            display_args = {k: v for k, v in args.items() if k != "content"}
                    elif name == "search_files":
                        args_text = str(args.get("query") or "")
                    elif name == "terminal_exec":
                        args_text = str(args.get("command") or "")[:300]
                    elif name in ("view_image",):
                        args_text = str(args.get("path") or "")[:300]
                    elif name in ("create_docx", "create_pptx", "create_xlsx", "upload_file"):
                        display_args = {k: v for k, v in args.items() if k not in ("content", "markdown", "slides", "sections", "rows", "sheets")}
                        args_text = str(args.get("filename") or "")[:300]
                    elif name == "web_search":
                        args_text = str(args.get("query") or "")[:300]
                    elif name == "preview":
                        args_text = ("%s %s 端口 %s" % (args.get("action") or "create",
                                                        args.get("mode") or "domain",
                                                        args.get("local_port") or "-")).strip()[:100]
                    if name == "design_guide":
                        # 设计规范直接喂给模型，不在对话里显示这个工具卡（和云端一致）
                        try:
                            res = _execute_tool(self.cid, self.project, name, args, self.stop_event,
                                                emit=self.emit, uploads=self.uploads)
                        except Exception as e:
                            res = {"ok": False, "summary": str(e)[:300], "output": str(e)[:2000], "error": str(e)[:500]}
                        ok = bool(res.get("ok"))
                        out = str(res.get("llm") or res.get("output") or res.get("summary") or "")
                        if not ok:
                            out = "工具执行失败：" + out
                        self._last_sig = sig
                        self._last_ok = ok
                        messages.append({"role": "tool", "tool_call_id": call_id, "content": out[:MAX_LLM_OUTPUT]})
                        continue
                    self.emit({"type": "tool_call", "id": call_id, "name": name,
                               "args": display_args, "args_text": args_text[:400],
                               "worker": "本地电脑"})
                    started = time.time()
                    try:
                        res = _execute_tool(self.cid, self.project, name, args, self.stop_event,
                                            emit=self.emit, uploads=self.uploads)
                        res = res if isinstance(res, dict) else {"ok": True, "output": str(res)}
                    except Exception as e:
                        res = {"ok": False, "summary": str(e)[:160], "output": str(e)[:2000],
                               "llm": str(e)[:2000], "error": str(e)[:500]}
                    elapsed = round(time.time() - started, 2)
                    if not res.get("elapsed"):
                        res["elapsed"] = elapsed
                    ok = bool(res.get("ok"))
                    summary = str(res.get("summary") or ("已完成" if ok else "失败"))
                    output = str(res.get("output") or "")
                    llm_out = str(res.get("llm") or output or "")
                    ev = {"type": "tool_result", "id": call_id, "name": name, "ok": ok,
                          "summary": summary, "output": output[:6000],
                          "worker": "本地电脑", "elapsed": res.get("elapsed", elapsed),
                          "error": "" if ok else str(res.get("error") or summary)[:500]}
                    if res.get("screenshot_url"):
                        ev["screenshot_url"] = res["screenshot_url"]
                    if res.get("screenshots"):
                        ev["screenshots"] = res["screenshots"]
                    if res.get("downloads"):
                        ev["downloads"] = res["downloads"]
                    if res.get("sources"):
                        ev["sources"] = res["sources"]
                    self.emit(ev)
                    if res.get("file"):
                        f = res["file"]
                        self.emit({"type": "file", "action": f.get("action") or "write",
                                   "path": f.get("path") or "", "size": f.get("size") or 0})
                    self.tools_used.append({
                        "id": call_id, "name": name, "args": display_args,
                        "ok": ok, "summary": summary, "output": output[:4000],
                        "worker": "本地电脑", "elapsed": res.get("elapsed", elapsed),
                        "screenshot_url": ev.get("screenshot_url") or "",
                        "screenshots": ev.get("screenshots") or [],
                        "error": ev.get("error") or "",
                        "downloads": ev.get("downloads") or [],
                        "sources": ev.get("sources") or None,
                    })
                    self._last_sig = sig
                    self._last_ok = ok
                    if len(llm_out) > MAX_LLM_OUTPUT:
                        llm_out = llm_out[:MAX_LLM_OUTPUT] + "\n…（结果过长已截断）"
                    if not ok:
                        llm_out = "工具执行失败：" + (llm_out or summary)
                    messages.append({"role": "tool", "tool_call_id": call_id, "content": llm_out})
                    imgs = res.get("images_b64")
                    if isinstance(imgs, list) and imgs:
                        _img_note = ("这是 %s 看到的图片，直接看图判断。" % name
                                     if name in ("view_image", "view_upload_image")
                                     else "这是刚才 %s 之后的画面，直接看这张图判断下一步（不要重复截图确认）。" % name)
                        parts = [{"type": "text", "text": _img_note}]
                        for u in imgs:
                            if isinstance(u, str) and u.startswith("data:"):
                                parts.append({"type": "image_url", "image_url": {"url": u}})
                        if len(parts) > 1:
                            messages.append({"role": "user", "content": parts})
                            self._trim_images(messages)
            else:
                final_content = "任务步骤较多，已达到单轮上限；请回复“继续”接着执行。"

            if self.stop_event.is_set():
                return
            self.final_text = final_content
            for i in range(0, len(final_content), 48):
                self.emit({"type": "delta", "text": final_content[i:i + 48]})
                time.sleep(0.006)
            self.emit({"type": "__finish", "content": final_content,
                       "reasoning": "".join(self.reasoning_parts),
                       "tools": self.tools_used, "error": ""})
        except Exception as e:
            err = str(e) or e.__class__.__name__
            self.emit({"type": "__finish", "content": "",
                       "reasoning": "".join(self.reasoning_parts),
                       "tools": self.tools_used, "error": err[:400]})
        finally:
            with RUNS_LOCK:
                RUNS.pop(self.cid, None)


def start_run(body):
    cid = str((body or {}).get("cid") or "")
    if not cid:
        return {"ok": False, "error": "缺少 cid"}
    with RUNS_LOCK:
        old = RUNS.get(cid)
        if old is not None and old[1].is_alive():
            return {"ok": False, "error": "当前对话已有本地任务正在执行"}
        run = LocalRun(body)
        t = threading.Thread(target=run.run, name="local-agent-" + cid[:8], daemon=True)
        RUNS[cid] = (run, t)
        t.start()
    return {"ok": True, "run_id": run.run_id, "project_dir": run.project}


def stop_run(cid):
    with RUNS_LOCK:
        item = RUNS.get(str(cid))
    if not item:
        return {"ok": True, "stopped": False}
    run = item[0]
    run.stop_event.set()
    return {"ok": True, "stopped": True}
