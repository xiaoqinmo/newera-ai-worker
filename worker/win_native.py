"""Windows 原生桌面自动化底层。

只依赖 ctypes + Pillow，不依赖 pygetwindow/pyautogui：
- 进程启动即开启 Per-Monitor V2 DPI 感知，统一物理像素坐标；
- 用 HWND + DWM 扩展边框拿真实窗口位置，用客户区做坐标换算；
- 截图优先 PrintWindow（窗口被遮挡也可截到目标窗口，不会截到桌面），失败才置前后抓屏幕区域；
- 鼠标键盘使用 Win32 API，点击前强制激活并校验前台窗口。
"""
import ctypes
import ctypes.wintypes as wt
import io
import os
import shlex
import shutil
import subprocess
import tempfile
import time

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

user32.EnumWindows.argtypes = [WNDENUMPROC, wt.LPARAM]
user32.EnumWindows.restype = wt.BOOL
# 枚举指定桌面上的窗口（专属桌面里的程序窗口只能这样拿到）
try:
    user32.EnumDesktopWindows.argtypes = [wt.HANDLE, WNDENUMPROC, wt.LPARAM]
    user32.EnumDesktopWindows.restype = wt.BOOL
except Exception:
    pass
user32.IsWindow.argtypes = [wt.HWND]
user32.IsWindow.restype = wt.BOOL
user32.IsWindowVisible.argtypes = [wt.HWND]
user32.IsWindowVisible.restype = wt.BOOL
user32.IsIconic.argtypes = [wt.HWND]
user32.IsIconic.restype = wt.BOOL
user32.IsZoomed.argtypes = [wt.HWND]
user32.IsZoomed.restype = wt.BOOL
user32.GetWindowTextLengthW.argtypes = [wt.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.GetWindowThreadProcessId.restype = wt.DWORD
user32.GetForegroundWindow.restype = wt.HWND
user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
user32.GetWindowRect.restype = wt.BOOL
user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
user32.GetClientRect.restype = wt.BOOL
user32.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
user32.ClientToScreen.restype = wt.BOOL
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.ShowWindow.restype = wt.BOOL
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.SetForegroundWindow.restype = wt.BOOL
user32.BringWindowToTop.argtypes = [wt.HWND]
user32.BringWindowToTop.restype = wt.BOOL
user32.SetActiveWindow.argtypes = [wt.HWND]
user32.SetActiveWindow.restype = wt.HWND
user32.SetFocus.argtypes = [wt.HWND]
user32.SetFocus.restype = wt.HWND
user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
user32.AttachThreadInput.restype = wt.BOOL
user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_uint]
user32.SetWindowPos.restype = wt.BOOL
user32.PrintWindow.argtypes = [wt.HWND, wt.HDC, ctypes.c_uint]
user32.PrintWindow.restype = wt.BOOL
user32.GetWindowDC.argtypes = [wt.HWND]
user32.GetWindowDC.restype = wt.HDC
user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long
user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.SetCursorPos.restype = wt.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
user32.GetCursorPos.restype = wt.BOOL
user32.mouse_event.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p]
user32.mouse_event.restype = None
user32.keybd_event.argtypes = [wt.BYTE, wt.BYTE, ctypes.c_uint, ctypes.c_void_p]
user32.keybd_event.restype = None
user32.MapVirtualKeyW.argtypes = [ctypes.c_uint, ctypes.c_uint]
user32.MapVirtualKeyW.restype = ctypes.c_uint
user32.OpenClipboard.argtypes = [wt.HWND]
user32.OpenClipboard.restype = wt.BOOL
user32.EmptyClipboard.restype = wt.BOOL
user32.CloseClipboard.restype = wt.BOOL
user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
user32.SetClipboardData.restype = ctypes.c_void_p
user32.GetClipboardData.argtypes = [ctypes.c_uint]
user32.GetClipboardData.restype = ctypes.c_void_p
user32.GetDpiForWindow.argtypes = [wt.HWND]
user32.GetDpiForWindow.restype = ctypes.c_uint
try:
    user32.GetDpiForWindow.restype = ctypes.c_uint
except Exception:
    pass

gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
gdi32.CreateCompatibleDC.restype = wt.HDC
gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
gdi32.SelectObject.restype = wt.HGDIOBJ
gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
gdi32.DeleteObject.restype = wt.BOOL
gdi32.DeleteDC.argtypes = [wt.HDC]
gdi32.DeleteDC.restype = wt.BOOL
gdi32.GetDIBits.argtypes = [wt.HDC, wt.HBITMAP, ctypes.c_uint, ctypes.c_uint,
                           ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
gdi32.GetDIBits.restype = ctypes.c_int
gdi32.BitBlt.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                         wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
gdi32.BitBlt.restype = wt.BOOL

kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wt.HGLOBAL
kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
kernel32.GlobalUnlock.restype = wt.BOOL
kernel32.GetCurrentThreadId.restype = wt.DWORD
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
kernel32.GetExitCodeProcess.restype = wt.BOOL
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CloseHandle.restype = wt.BOOL

try:
    dwmapi.DwmGetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
    dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
except Exception:
    pass

SW_RESTORE = 9
SW_SHOW = 5
HWND_TOPMOST = wt.HWND(-1)
HWND_NOTOPMOST = wt.HWND(-2)
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
DWMWA_EXTENDED_FRAME_BOUNDS = 9
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
GWL_STYLE = -16
WS_CHILD = 0x40000000
PW_RENDERFULLCONTENT = 2

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
KEYEVENTF_KEYUP = 0x0002
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
SRCCOPY = 0x00CC0020

SKIP_TITLES = ("program manager", "hosted-compute-agent", "hostedcomputeagent",
               "newera ai worker", "cmd.exe", "命令提示符")
SKIP_CLASSES = ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
                "ApplicationFrameWindow", "Windows.UI.Core.CoreWindow")


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
        ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


def enable_dpi_awareness():
    """必须在创建任何窗口/读屏幕坐标前调用。"""
    try:
        fn = user32.SetProcessDpiAwarenessContext
        fn.argtypes = [ctypes.c_void_p]
        fn.restype = wt.BOOL
        if fn(ctypes.c_void_p(-4)):  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
            return True
    except Exception:
        pass
    try:
        shcore = ctypes.WinDLL("shcore")
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness(2)
        return True
    except Exception:
        pass
    try:
        user32.SetProcessDPIAware()
        return True
    except Exception:
        return False


def _text(hwnd, fn, n):
    buf = ctypes.create_unicode_buffer(n + 1)
    fn(hwnd, buf, n + 1)
    return buf.value or ""


def _frame_rect(hwnd):
    r = wt.RECT()
    hr = dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS,
                                      ctypes.byref(r), ctypes.sizeof(r))
    if hr != 0:
        user32.GetWindowRect(hwnd, ctypes.byref(r))
    return int(r.left), int(r.top), int(r.right - r.left), int(r.bottom - r.top)


def _pid_of(hwnd):
    pid = wt.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _dpi_scale(hwnd):
    try:
        dpi = int(user32.GetDpiForWindow(hwnd) or 96)
        return round(dpi / 96.0, 3) if dpi > 0 else 1.0
    except Exception:
        return 1.0


def _hwnd_val(h):
    """ctypes 回调里的 HWND 可能是 c_void_p 对象，也可能是 int；统一转成无符号整数。"""
    if h is None:
        return 0
    v = getattr(h, "value", h)
    try:
        return int(v or 0)
    except Exception:
        return 0


def window_info(hwnd):
    hv = _hwnd_val(hwnd)
    if hv <= 0:
        return None
    hwnd = wt.HWND(hv)
    if not user32.IsWindow(hwnd):
        return None
    title = _text(hwnd, user32.GetWindowTextW, max(1, user32.GetWindowTextLengthW(hwnd)))
    cls = _text(hwnd, user32.GetClassNameW, 128)
    x, y, w, h = _frame_rect(hwnd)
    cr = wt.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(cr))
    pt = wt.POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(pt))
    return {
        "id": str(hv), "hwnd": hv, "title": title,
        "class": cls, "pid": _pid_of(hwnd),
        "x": x, "y": y, "w": max(0, w), "h": max(0, h),
        "cx": int(pt.x), "cy": int(pt.y),
        "cw": max(0, int(cr.right - cr.left)), "ch": max(0, int(cr.bottom - cr.top)),
        "minimized": bool(user32.IsIconic(hwnd)), "maximized": bool(user32.IsZoomed(hwnd)),
        "scale": _dpi_scale(hwnd),
        "visible": bool(user32.IsWindowVisible(hwnd)),
    }


def _skip_window(info):
    if not info or not info.get("title"):
        return True
    low = info["title"].lower()
    if any(t in low for t in SKIP_TITLES):
        return True
    if info.get("class") in SKIP_CLASSES:
        return True
    return False


def _enum_windows(on_win):
    """回调式枚举，去重后交给 on_win(info)。"""
    seen = set()
    state = {"cb": None}

    def cb(hwnd, _lp):
        try:
            if not hwnd or hwnd in seen:
                return True
            seen.add(hwnd)
            info = window_info(hwnd)
            if not info:
                return True
            on_win(info)
        except Exception:
            pass
        return True

    proc = WNDENUMPROC(cb)
    state["cb"] = proc  # 防回调对象被回收
    try:
        user32.EnumWindows(proc, 0)
    except Exception:
        pass
    # 专属桌面：工作线程可能还在默认桌面，EnumWindows 看不到它，这里补一次
    handle = _DESKTOP.get("handle")
    if handle:
        try:
            user32.EnumDesktopWindows(handle, proc, 0)
        except Exception:
            pass
    return state


def list_windows(include_minimized=True):
    out = []

    def on_win(info):
        try:
            if not user32.IsWindowVisible(info["hwnd"]):
                return
            if _skip_window(info):
                return
            if info["hwnd"] == int(user32.GetForegroundWindow() or 0) and info["minimized"]:
                return
            if not include_minimized and info["minimized"]:
                return
            if info["w"] < 30 or info["h"] < 30:
                return
            out.append(info)
        except Exception:
            pass

    _enum_windows(on_win)
    return out


def active_window():
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None
    info = window_info(hwnd)
    if not info or _skip_window(info) or info["w"] < 20 or info["h"] < 20:
        return None
    return info


def find_window(title="", hwnd=0):
    if hwnd:
        info = window_info(hwnd)
        if info:
            return info
    low = str(title or "").strip().lower()
    if not low:
        return None
    wins = list_windows(include_minimized=True)
    exact = [w for w in wins if w["title"].lower() == low]
    part = [w for w in wins if low in w["title"].lower()]
    picked = exact or part
    if not picked:
        return None
    picked.sort(key=lambda w: (1 if w["minimized"] else 0, -(w["w"] * w["h"])))
    return picked[0]


def is_alive_pid(pid):
    try:
        pid = int(pid or 0)
        if pid <= 0:
            return False
        h = kernel32.OpenProcess(0x1000, False, pid)
        if not h:
            return False
        code = wt.DWORD(0)
        ok = kernel32.GetExitCodeProcess(h, ctypes.byref(code))
        kernel32.CloseHandle(h)
        return bool(ok and code.value == 259)
    except Exception:
        return False


def activate_window(hwnd):
    hv = _hwnd_val(hwnd)
    if hv <= 0:
        return False
    hwnd = wt.HWND(hv)
    if not user32.IsWindow(hwnd):
        return False
    # 已经在前台且未最小化时不要重复激活：多余的前台操作可能打断输入焦点
    if int(user32.GetForegroundWindow() or 0) == hv and not user32.IsIconic(hwnd):
        return True
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    else:
        user32.ShowWindow(hwnd, SW_SHOW)
    try:
        user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                            SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE)
    except Exception:
        pass
    user32.SetForegroundWindow(hwnd)
    if int(user32.GetForegroundWindow() or 0) != hv:
        try:
            fg = user32.GetForegroundWindow()
            fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
            cur_tid = kernel32.GetCurrentThreadId()
            attached = bool(fg_tid and user32.AttachThreadInput(cur_tid, fg_tid, True))
            user32.BringWindowToTop(hwnd)
            user32.SetActiveWindow(hwnd)
            user32.SetFocus(hwnd)
            user32.SetForegroundWindow(hwnd)
            if attached:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
        except Exception:
            pass
    deadline = time.time() + 1.6
    while time.time() < deadline:
        if int(user32.GetForegroundWindow() or 0) == hv:
            return True
        time.sleep(0.08)
    return int(user32.GetForegroundWindow() or 0) == hv


def _valid_image(img):
    try:
        if img is None or img.width < 20 or img.height < 20:
            return False
        gray = img.convert("L")
        lo, hi = gray.getextrema()
        if hi <= 4:
            return False
        if hi - lo < 3:
            return False
        # 允许纯白页面（例如记事本空白），但全黑/全透明判为失败
        return True
    except Exception:
        return False


def _print_window_image(hwnd, w, h):
    """PrintWindow 抓完整窗口内容；窗口被遮挡也能拿到，且不会把桌面截进来。"""
    from PIL import Image
    hdc_win = None
    hdc_mem = None
    hbmp = None
    old = None
    try:
        hdc_win = user32.GetWindowDC(hwnd)
        if not hdc_win:
            return None
        hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
        hbmp = gdi32.CreateCompatibleBitmap(hdc_win, int(w), int(h))
        if not hdc_mem or not hbmp:
            return None
        old = gdi32.SelectObject(hdc_mem, hbmp)
        ok = bool(user32.PrintWindow(hwnd, hdc_mem, PW_RENDERFULLCONTENT))
        if not ok:
            ok = bool(user32.PrintWindow(hwnd, hdc_mem, 0))
        if not ok:
            return None
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = int(w)
        bmi.bmiHeader.biHeight = -int(h)  # top-down
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB
        size = int(w) * int(h) * 4
        buf = ctypes.create_string_buffer(size)
        lines = gdi32.GetDIBits(hdc_mem, hbmp, 0, int(h), buf, ctypes.byref(bmi), 0)
        if not lines:
            return None
        img = Image.frombuffer("RGBA", (int(w), int(h)), buf, "raw", "BGRA", 0, 1).convert("RGB")
        return img if _valid_image(img) else None
    except Exception:
        return None
    finally:
        try:
            if old and hdc_mem:
                gdi32.SelectObject(hdc_mem, old)
            if hbmp:
                gdi32.DeleteObject(hbmp)
            if hdc_mem:
                gdi32.DeleteDC(hdc_mem)
            if hdc_win:
                user32.ReleaseDC(hwnd, hdc_win)
        except Exception:
            pass


_LAST_SHOT = {}


def _screen_size():
    try:
        return int(user32.GetSystemMetrics(0) or 0), int(user32.GetSystemMetrics(1) or 0)
    except Exception:
        return 0, 0


def _ensure_on_screen(hwnd):
    """把窗口摆进屏幕可见区域，避免截图框超出屏幕带进桌面区域。"""
    info = window_info(hwnd)
    if not info:
        return None
    sw, sh = _screen_size()
    if sw < 100 or sh < 100:
        return info
    if info["minimized"]:
        activate_window(hwnd)
        time.sleep(0.15)
        info = window_info(hwnd) or info
    max_w, max_h = int(sw * 0.96), int(sh * 0.94)
    w = min(max(240, info["w"]), max_w)
    h = min(max(160, info["h"]), max_h)
    x = min(max(0, info["x"]), max(0, sw - w))
    y = min(max(0, info["y"]), max(0, sh - h))
    if (x, y, w, h) != (info["x"], info["y"], info["w"], info["h"]):
        user32.SetWindowPos(hwnd, None, x, y, w, h,
                            SWP_NOZORDER | SWP_NOACTIVATE)
        time.sleep(0.12)
        info = window_info(hwnd) or info
    return info


def _same_as_last(hwnd, img):
    """检测 PrintWindow 是否返回上一帧缓存（某些应用不刷新）。"""
    try:
        import hashlib
        h = hashlib.md5(img.convert("RGB").tobytes()).hexdigest()
    except Exception:
        return False
    prev = _LAST_SHOT.get(int(_hwnd_val(hwnd)) or 0)
    _LAST_SHOT[int(_hwnd_val(hwnd)) or 0] = h
    return bool(prev and prev == h)


def _screen_grab(info):
    from PIL import ImageGrab
    x, y, w, h = int(info["x"]), int(info["y"]), int(info["w"]), int(info["h"])
    if w < 20 or h < 20:
        return None
    try:
        img = ImageGrab.grab(bbox=(x, y, x + w, y + h), all_screens=True)
        return img.convert("RGB") if img is not None and _valid_image(img) else None
    except Exception:
        return None


def capture_window(hwnd, allow_screen_fallback=True):
    """只截目标窗口本身，绝不把桌面带进截图。

    先用 PrintWindow(PW_RENDERFULLCONTENT) 让窗口自己绘制到内存位图，桌面不会被包含；
    某些应用返回旧缓存或全黑时，才把窗口摆正到屏幕内、置前，再按窗口矩形裁剪真实屏幕像素。
    两条路径都只取该窗口的区域，任何时候都不会退化成整屏截图。
    """
    info = window_info(hwnd)
    if not info:
        return None
    if info["minimized"]:
        activate_window(hwnd)
        time.sleep(0.2)
        info = window_info(hwnd) or info
    info = _ensure_on_screen(wt.HWND(info["hwnd"])) or info
    if info["w"] < 20 or info["h"] < 20:
        return None

    img = _print_window_image(wt.HWND(info["hwnd"]), info["w"], info["h"])
    method = "printwindow"
    stale = bool(img is not None and _same_as_last(info["hwnd"], img))
    if img is None or stale:
        # 回退：窗口已经摆进屏幕内，前台裁剪也只会包含这个窗口
        if allow_screen_fallback:
            if int(user32.GetForegroundWindow() or 0) != int(info["hwnd"]):
                activate_window(wt.HWND(info["hwnd"]))
                time.sleep(0.15)
                info = window_info(info["hwnd"]) or info
                info = _ensure_on_screen(wt.HWND(info["hwnd"])) or info
            grabbed = _screen_grab(info)
            if grabbed is not None:
                img = grabbed
                method = "screen-crop"
                _LAST_SHOT[int(info["hwnd"]) or 0] = ""
    if img is None:
        return None
    if img.size != (int(info["w"]), int(info["h"])):
        try:
            img = img.resize((int(info["w"]), int(info["h"])))
        except Exception:
            pass
    info = dict(info)
    info["capture"] = method
    info["shot_size"] = [img.width, img.height]
    return img, info


def capture_full_screen():
    from PIL import ImageGrab
    img = ImageGrab.grab(all_screens=True)
    return img.convert("RGB")


def encode_png(img):
    import base64
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii"), [img.width, img.height]


def _mouse_flags(button):
    if str(button or "left").lower() == "right":
        return MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
    return MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP


def click(x, y, button="left", clicks=1, interval=0.12):
    down, up = _mouse_flags(button)
    user32.SetCursorPos(int(round(x)), int(round(y)))
    time.sleep(0.06)
    for i in range(max(1, int(clicks))):
        user32.mouse_event(down, 0, 0, 0, None)
        time.sleep(0.04)
        user32.mouse_event(up, 0, 0, 0, None)
        if i + 1 < int(clicks):
            time.sleep(interval)


def drag(x1, y1, x2, y2, duration=0.45):
    user32.SetCursorPos(int(round(x1)), int(round(y1)))
    time.sleep(0.08)
    user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, None)
    steps = max(8, int(float(duration or 0.45) * 60))
    for i in range(1, steps + 1):
        t = i / float(steps)
        user32.SetCursorPos(int(round(x1 + (x2 - x1) * t)), int(round(y1 + (y2 - y1) * t)))
        time.sleep(max(0.004, float(duration or 0.45) / steps))
    user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, None)


def scroll(x, y, clicks):
    if x is not None and y is not None:
        user32.SetCursorPos(int(round(x)), int(round(y)))
        time.sleep(0.05)
    # Windows WHEEL_DELTA=120；clicks 正数向上
    delta = int(int(clicks) * 120)
    u = ctypes.c_uint(delta & 0xFFFFFFFF)
    user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, u.value, None)


KEY_MAP = {
    "ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B, "meta": 0x5B,
    "enter": 0x0D, "return": 0x0D, "esc": 0x1B, "escape": 0x1B, "tab": 0x09,
    "space": 0x20, "backspace": 0x08, "delete": 0x2E, "del": 0x2E,
    "insert": 0x2D, "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "capslock": 0x14, "printscreen": 0x2C, "pause": 0x13, "apps": 0x5D,
    "plus": 0xBB, "minus": 0xBD, "comma": 0xBC, "period": 0xBE,
    "slash": 0xBF, "backslash": 0xDC, "semicolon": 0xBA, "quote": 0xDE,
    "bracketleft": 0xDB, "bracketright": 0xDD, "grave": 0xC0,
}
for _i in range(1, 25):
    KEY_MAP["f%d" % _i] = 0x6F + _i


def vk_of(key):
    k = str(key or "").strip().lower()
    if not k:
        return 0
    if k in KEY_MAP:
        return KEY_MAP[k]
    if len(k) == 1:
        ch = k.upper()
        if "A" <= ch <= "Z" or "0" <= ch <= "9":
            return ord(ch)
        extra = {"+": 0xBB, "-": 0xBD, ",": 0xBC, ".": 0xBE, "/": 0xBF,
                 "\\": 0xDC, ";": 0xBA, "'": 0xDE, "[": 0xDB, "]": 0xDD, "`": 0xC0}
        return extra.get(k, 0)
    return 0


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", wt.DWORD),
                ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("mi", _MOUSEINPUT), ("_pad", ctypes.c_byte * 32)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("u", _INPUTUNION)]


KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_UNICODE = 0x0004
_INPUT_KEYBOARD = 1
_EXTENDED_VK = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E,
                0x5B, 0x5C, 0x5D, 0x2C, 0x90, 0x2C}


def _send_inputs(inputs):
    if not inputs:
        return 0
    arr = (_INPUT * len(inputs))(*inputs)
    try:
        user32.SendInput.argtypes = [ctypes.c_uint, ctypes.POINTER(_INPUT), ctypes.c_int]
        user32.SendInput.restype = ctypes.c_uint
    except Exception:
        pass
    return int(user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT)) or 0)


def _vk_input(vk, keyup=False):
    scan = int(user32.MapVirtualKeyW(int(vk), 0) or 0)
    flags = KEYEVENTF_KEYUP if keyup else 0
    if int(vk) in _EXTENDED_VK:
        flags |= KEYEVENTF_EXTENDEDKEY
    return _INPUT(type=_INPUT_KEYBOARD,
                  u=_INPUTUNION(ki=_KEYBDINPUT(int(vk) & 0xFF, scan & 0xFFFF, flags, 0, 0)))


def key_combo(combo):
    parts = [p.strip().lower() for p in str(combo or "").replace(" ", "").split("+") if p.strip()]
    vks = [vk_of(p) for p in parts]
    vks = [v for v in vks if v]
    if not vks:
        return False
    total = 0
    for vk in vks:
        total += _send_inputs([_vk_input(vk, False)])
        time.sleep(0.025)
    for vk in reversed(vks):
        total += _send_inputs([_vk_input(vk, True)])
        time.sleep(0.025)
    return total > 0


def _set_clipboard_text(text):
    data = (str(text) + "\0").encode("utf-16-le")
    for _ in range(6):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        return False
    try:
        user32.EmptyClipboard()
        h = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not h:
            return False
        ptr = kernel32.GlobalLock(h)
        if not ptr:
            return False
        try:
            ctypes.memmove(ptr, data, len(data))
        finally:
            kernel32.GlobalUnlock(h)
        if not user32.SetClipboardData(CF_UNICODETEXT, h):
            return False
        return True
    finally:
        user32.CloseClipboard()


def _send_unicode_text(text):
    """剪贴板不可用时的兜底：用 SendInput 按 Unicode 码点逐字符输入（支持中文）。"""
    items = []
    for ch in str(text):
        code = ord(ch)
        items.append(_INPUT(type=_INPUT_KEYBOARD,
                            u=_INPUTUNION(ki=_KEYBDINPUT(0, code & 0xFFFF, KEYEVENTF_UNICODE, 0, 0))))
        items.append(_INPUT(type=_INPUT_KEYBOARD,
                            u=_INPUTUNION(ki=_KEYBDINPUT(0, code & 0xFFFF,
                                                         KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, 0))))
    sent = 0
    for i in range(0, len(items), 64):
        sent += _send_inputs(items[i:i + 64])
        time.sleep(0.012)
    return sent > 0


def type_text(text, submit=False):
    pasted = False
    if _set_clipboard_text(text):
        time.sleep(0.06)
        pasted = key_combo("ctrl+v")
    if not pasted:
        _send_unicode_text(text)
    if submit:
        time.sleep(0.1)
        key_combo("enter")


def _which_exe(name):
    if not name:
        return ""
    raw = os.path.expandvars(os.path.expanduser(str(name).strip().strip('"')))
    if os.path.isfile(raw):
        return os.path.abspath(raw)
    found = shutil.which(raw)
    if found and os.path.isfile(found):
        return os.path.abspath(found)
    base = raw if raw.lower().endswith(".exe") else raw + ".exe"
    roots = [
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        os.environ.get("LOCALAPPDATA", ""),
        os.environ.get("SystemRoot", r"C:\Windows"),
    ]
    candidates = [
        r"Google\Chrome\Application\chrome.exe",
        r"Microsoft\Edge\Application\msedge.exe",
        r"Microsoft\Edge\Application\msedge.exe",
        r"Windows\System32\notepad.exe",
        r"Windows\System32\mspaint.exe",
        r"Windows\System32\calc.exe",
        r"Windows\explorer.exe",
        r"Windows\System32\cmd.exe",
        r"Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        r"Windows\System32\WindowsPowerShell\v1.0\pwsh.exe",
        r"Windows\System32\charmap.exe",
    ]
    lower = base.lower()
    for r in roots:
        if not r:
            continue
        direct = os.path.join(r, "System32", lower) if os.path.basename(r).lower() == "windows" else ""
        if direct and os.path.isfile(direct):
            return os.path.abspath(direct)
        for rel in candidates:
            if os.path.basename(rel).lower() == lower:
                p = os.path.join(r, rel)
                if os.path.isfile(p):
                    return os.path.abspath(p)
    # 开始菜单快捷方式：按名称找 .lnk
    start_dirs = [
        os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs"),
        os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), r"Microsoft\Windows\Start Menu\Programs"),
    ]
    for sd in start_dirs:
        if not sd or not os.path.isdir(sd):
            continue
        for root, _dirs, files in os.walk(sd):
            for fn in files:
                low = fn.lower()
                if low == lower + ".lnk" or low == lower or (raw.lower() in low and low.endswith(".lnk")):
                    return os.path.join(root, fn)
    return ""


alias_map = {
    "calculator": "calc.exe", "calc": "calc.exe",
    "notepad": "notepad.exe", "text": "notepad.exe",
    "files": "explorer.exe", "explorer": "explorer.exe",
    "paint": "mspaint.exe", "writer": "wordpad.exe",
    "chrome": "chrome.exe", "edge": "msedge.exe",
    "cmd": "cmd.exe", "powershell": "powershell.exe", "terminal": "cmd.exe",
}


def launch_process(params):
    """启动任意 EXE / 快捷方式 / PATH 命令；返回 (proc, exe, args, error)。"""
    app = str(params.get("app") or "").strip()
    raw = str(params.get("path") or params.get("exe") or app).strip().strip('"')
    if not raw:
        return None, "", [], "缺少 app 或 path"
    low = raw.lower()
    # 映射内置简称
    if low in alias_map:
        raw = alias_map[low]
    exe = _which_exe(raw)
    if not exe and low in ("writer", "wordpad", "write"):
        exe = _which_exe("notepad.exe")
    if not exe:
        # 上传的绿色软件可能就在附件目录
        for base in (r"C:\workspace\nesattach", r"C:\workspace\neswork"):
            cand = os.path.join(base, raw)
            if os.path.isfile(cand):
                exe = os.path.abspath(cand)
                break
    if not exe:
        return None, raw, [], "找不到可执行文件：%s（请传完整路径，例如 C:\\Program Files\\App\\app.exe）" % raw
    args = params.get("args")
    if isinstance(args, str):
        try:
            arg_list = shlex.split(args, posix=False)
        except Exception:
            arg_list = [args]
        arg_list = [a[1:-1] if len(a) >= 2 and a[0] == a[-1] and a[0] in ("'", '"') else a
                    for a in arg_list]
    elif isinstance(args, (list, tuple)):
        arg_list = [str(a) for a in args]
    else:
        arg_list = []
    cwd = str(params.get("cwd") or "").strip()
    if not cwd or not os.path.isdir(cwd):
        cwd = r"C:\workspace\neswork" if os.path.isdir(r"C:\workspace\neswork") else tempfile.gettempdir()
    ext = os.path.splitext(exe)[1].lower()
    desk = _desktop_name() if _desktop_active() else ""
    if desk and ext not in (".bat", ".cmd", ".lnk"):
        p = _spawn_on_desktop(exe, arg_list, cwd, desk)
        if p is not None:
            return p, exe, arg_list, ""
    try:
        if ext in (".bat", ".cmd"):
            cmdline = '"%s" %s' % (exe, " ".join(subprocess.list2cmdline([a]) for a in arg_list))
            p = subprocess.Popen(cmdline, cwd=cwd, shell=True)
        elif ext == ".lnk":
            p = subprocess.Popen(["cmd.exe", "/c", "start", "", exe] + arg_list, cwd=cwd)
        else:
            p = subprocess.Popen([exe] + arg_list, cwd=cwd,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return p, exe, arg_list, ""
    except Exception as e:
        return None, exe, arg_list, "应用启动失败：%s" % str(e)[:240]


def kill_pid(pid):
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(int(pid))],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except Exception:
        pass


# ---------------------------------------------------------------- 多窗口与独立桌面
def _desktop_state():
    return _DESKTOP


def _desktop_name():
    return str(_DESKTOP.get("name") or "")


def _desktop_active():
    return bool(_DESKTOP.get("active"))


def windows_of_pid(pid, include_minimized=True):
    """取某个进程的全部顶层窗口（多窗口程序靠它一次拿全）。"""
    try:
        pid = int(pid or 0)
    except Exception:
        return []
    if pid <= 0:
        return []
    out = []
    for w in list_windows(include_minimized=include_minimized):
        if int(w.get("pid") or 0) == pid:
            out.append(w)
    out.sort(key=lambda w: (int(w.get("y") or 0), int(w.get("x") or 0)))
    return out


def capture_windows(wins, pad=10, bg=(20, 22, 26)):
    """把同一程序的多个窗口按真实位置拼成一张图：只含这些窗口，不含桌面。

    单窗口时结果就等于该窗口本身，所以“只有一个小窗口”的情形会自然退化成单窗口截图。
    """
    from PIL import Image, ImageDraw
    if not wins:
        return None, {"count": 0, "shown": 0}
    sw, sh = _screen_size()
    vis, off = [], []
    for w in wins:
        if int(w.get("w") or 0) < 20 or int(w.get("h") or 0) < 20:
            off.append(w)
            continue
        if w.get("minimized"):
            off.append(w)
            continue
        if sw and sh:
            if (w["x"] + w["w"] <= 0 or w["y"] + w["h"] <= 0
                    or w["x"] >= sw or w["y"] >= sh):
                off.append(w)
                continue
        vis.append(w)
    if not vis:
        return None, {"count": len(wins), "shown": 0, "offscreen": len(off)}
    minx = min(int(w["x"]) for w in vis) - pad
    miny = min(int(w["y"]) for w in vis) - pad
    maxx = max(int(w["x"]) + int(w["w"]) for w in vis) + pad
    maxy = max(int(w["y"]) + int(w["h"]) for w in vis) + pad
    if sw and sh:
        minx, miny = max(0, minx), max(0, miny)
        maxx, maxy = min(sw, maxx), min(sh, maxy)
    cw, ch = max(40, maxx - minx), max(40, maxy - miny)
    canvas = Image.new("RGB", (cw, ch), bg)
    draw = ImageDraw.Draw(canvas)
    shown, missing = 0, 0
    for w in vis:
        img = _print_window_image(wt.HWND(w["hwnd"]), w["w"], w["h"])
        if img is None:
            img = _screen_grab(w)
        if img is None:
            missing += 1
            continue
        try:
            canvas.paste(img, (int(w["x"]) - minx, int(w["y"]) - miny))
            shown += 1
        except Exception:
            missing += 1
    for i, w in enumerate(vis, 1):
        ox, oy = int(w["x"]) - minx, int(w["y"]) - miny
        try:
            draw.rectangle([ox - 1, oy - 1, ox + int(w["w"]), oy + int(w["h"])],
                           outline=(90, 200, 255))
            draw.rectangle([ox, oy, ox + 26, oy + 15], fill=(90, 200, 255))
            draw.text((ox + 4, oy + 2), "#%d" % i, fill=(0, 0, 0))
        except Exception:
            pass
    meta = {"count": len(wins), "shown": shown, "missing": missing,
            "offscreen": len(off), "rect": [minx, miny, cw, ch],
            "titles": [w.get("title") or "" for w in vis]}
    return canvas, meta


class _DesktopHandle(object):
    pass


def _desk_name_of(handle):
    try:
        buf = ctypes.create_unicode_buffer(256)
        need = wt.DWORD(0)
        if user32.GetUserObjectInformationW(handle, 2, buf, ctypes.sizeof(buf),
                                            ctypes.byref(need)):
            return buf.value
    except Exception:
        pass
    return ""


def create_desktop(name="NES-App"):
    """建一个独立的 Win32 桌面（不是任务视图里的虚拟桌面）：上面只有本任务启动的程序。"""
    name = str(name or "NES-App").strip() or "NES-App"
    if _DESKTOP.get("handle"):
        return True, ""
    try:
        handle = user32.CreateDesktopW(name, None, None, 0, 0x10000000, None)
    except Exception as e:
        return False, "创建独立桌面异常：%s" % str(e)[:160]
    if not handle:
        return False, "创建独立桌面失败（错误码 %s）" % ctypes.get_last_error()
    _DESKTOP["handle"] = handle
    _DESKTOP["name"] = name
    return True, ""


def switch_desktop(name=""):
    handle = _DESKTOP.get("handle")
    if not handle:
        return False, "还没有独立桌面，请先 create"
    if not _desktop_active():
        try:
            if int(user32.GetForegroundWindow() or 0):
                pass
        except Exception:
            pass
        pass
    ok = user32.SwitchDesktop(handle)
    if not ok:
        return False, "切换到独立桌面失败（错误码 %s）" % ctypes.get_last_error()
    _DESKTOP["active"] = True
    time.sleep(0.4)
    return True, ""


def switch_default_desktop():
    try:
        handle = user32.OpenDesktopW("Default", 0, False, 0x10000000)
    except Exception as e:
        return False, "打开默认桌面异常：%s" % str(e)[:160]
    if not handle:
        return False, "打开默认桌面失败（错误码 %s）" % ctypes.get_last_error()
    ok = user32.SwitchDesktop(handle)
    try:
        user32.CloseDesktop(handle)
    except Exception:
        pass
    _DESKTOP["active"] = False
    return (True, "") if ok else (False, "切回默认桌面失败（错误码 %s）" % ctypes.get_last_error())


def close_desktop():
    handle = _DESKTOP.get("handle")
    _DESKTOP["active"] = False
    _DESKTOP["handle"] = None
    name = _DESKTOP.get("name")
    _DESKTOP["name"] = ""
    if handle:
        try:
            user32.CloseDesktop(handle)
        except Exception:
            pass
    return name


def desktop_state():
    return {"name": _DESKTOP.get("name") or "", "active": bool(_DESKTOP.get("active")),
            "current": _desk_name_of(user32.GetThreadDesktop(kernel32.GetCurrentThreadId()))}


class _Proc(object):
    """CreateProcessW 启动的进程壳，提供 .pid 与 .poll()，与 subprocess.Popen 用法一致。"""

    def __init__(self, pid):
        self.pid = int(pid)

    def poll(self):
        return None


def _spawn_on_desktop(exe, arg_list, cwd, desktop):
    try:
        si = STARTUPINFOW()
        si.cb = ctypes.sizeof(STARTUPINFOW)
        si.lpDesktop = desktop
        pi = PROCESS_INFORMATION()
        cmdline = subprocess.list2cmdline([exe] + [str(a) for a in (arg_list or [])])
        ok = kernel32.CreateProcessW(exe, cmdline, None, None, False,
                                     0x00000200 | 0x08000000,
                                     None, cwd or None,
                                     ctypes.byref(si), ctypes.byref(pi))
        if not ok:
            return None
        try:
            kernel32.CloseHandle(pi.hThread)
            kernel32.CloseHandle(pi.hProcess)
        except Exception:
            pass
        return _Proc(pi.dwProcessId)
    except Exception:
        return None


# ---------------------------------------------------------------- 独立桌面 ctypes 声明
class STARTUPINFOW(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR),
                ("lpTitle", wt.LPWSTR), ("dwX", wt.DWORD), ("dwY", wt.DWORD),
                ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD), ("dwXCountChars", wt.DWORD),
                ("dwYCountChars", wt.DWORD), ("dwFillAttribute", wt.DWORD),
                ("dwFlags", wt.DWORD), ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD),
                ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
                ("hStdInput", wt.HANDLE), ("hStdOutput", wt.HANDLE), ("hStdError", wt.HANDLE)]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wt.HANDLE), ("hThread", wt.HANDLE),
                ("dwProcessId", wt.DWORD), ("dwThreadId", wt.DWORD)]


_DESKTOP = {"handle": None, "name": "", "active": False}

user32.CreateDesktopW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_void_p,
                                  wt.DWORD, wt.DWORD, ctypes.c_void_p]
user32.CreateDesktopW.restype = ctypes.c_void_p
user32.OpenDesktopW.argtypes = [ctypes.c_wchar_p, wt.DWORD, wt.BOOL, wt.DWORD]
user32.OpenDesktopW.restype = ctypes.c_void_p
user32.CloseDesktop.argtypes = [ctypes.c_void_p]
user32.CloseDesktop.restype = wt.BOOL
user32.SwitchDesktop.argtypes = [ctypes.c_void_p]
user32.SwitchDesktop.restype = wt.BOOL
user32.GetThreadDesktop.argtypes = [wt.DWORD]
user32.GetThreadDesktop.restype = ctypes.c_void_p
user32.GetUserObjectInformationW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
                                             wt.DWORD, ctypes.POINTER(wt.DWORD)]
user32.GetUserObjectInformationW.restype = wt.BOOL
kernel32.GetCurrentThreadId.restype = wt.DWORD
kernel32.CreateProcessW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_void_p,
                                    ctypes.c_void_p, wt.BOOL, wt.DWORD, ctypes.c_void_p,
                                    ctypes.c_wchar_p, ctypes.POINTER(STARTUPINFOW),
                                    ctypes.POINTER(PROCESS_INFORMATION)]
kernel32.CreateProcessW.restype = wt.BOOL
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CloseHandle.restype = wt.BOOL
