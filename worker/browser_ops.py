"""浏览器操作内核 —— 网站本机与 GitHub Actions 工具机共用。

设计要点：
- 同步 Playwright，所有调用必须发生在同一个线程（网站用单线程执行器，工具机用专用线程）。
- 每个 session 一个独立 BrowserContext + Page，可多步操作（打开→点击→输入→截图）。
- 只允许 http/https，禁止 file://、chrome://、javascript:，避免工具机被用来读取本地文件。
- 返回统一结构：{ok, action, session_id, page:{title,url,text,links}, screenshot_b64, error}
"""
import base64
import os
import random
import shutil
import re
import threading
import time
import uuid

MAX_TEXT = 8000
MAX_LINKS = 40
SHOT_QUALITY = 72
try:
    ACTION_TIMEOUT_MS = int(os.environ.get("BROWSER_ACTION_TIMEOUT", "6000") or 6000)
except Exception:
    ACTION_TIMEOUT_MS = 6000

BLOCKED_SCHEMES = ("file:", "chrome:", "chrome-extension:", "devtools:", "javascript:", "data:")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36")

LAUNCH_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-infobars",
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows",
    "--lang=zh-CN",
    "--window-size=1920,1080",
    "--start-maximized",
    "--use-gl=angle",
    "--use-angle=swiftshader",
]

# 让网站看到一台普通的 Windows 桌面 Chrome，而不是 Playwright/无头浏览器
STEALTH_JS = r"""
(() => {
  const defineGetter = (obj, prop, value) => {
    try { Object.defineProperty(obj, prop, { get: () => value, configurable: true }); } catch (e) {}
  };
  try { Object.defineProperty(Navigator.prototype, 'webdriver', { get: () => false, configurable: true }); } catch (e) {}
  defineGetter(Navigator.prototype, 'platform', 'Win32');
  defineGetter(Navigator.prototype, 'vendor', 'Google Inc.');
  defineGetter(Navigator.prototype, 'productSub', '20030107');
  defineGetter(Navigator.prototype, 'languages', ['zh-CN', 'zh', 'en']);
  defineGetter(Navigator.prototype, 'hardwareConcurrency', 8);
  defineGetter(Navigator.prototype, 'deviceMemory', 8);
  defineGetter(Navigator.prototype, 'maxTouchPoints', 0);
  defineGetter(Navigator.prototype, 'pdfViewerEnabled', true);
  defineGetter(Navigator.prototype, 'appVersion', '5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36');

  const names = ['PDF Viewer', 'Chrome PDF Viewer', 'Chromium PDF Viewer', 'Microsoft Edge PDF Viewer', 'WebKit built-in PDF'];
  const plugins = names.map(name => {
    let p;
    try { p = Object.create(Plugin.prototype); } catch (e) { p = {}; }
    let mime0;
    try { mime0 = Object.create(MimeType.prototype); } catch (e) { mime0 = {}; }
    try {
      Object.defineProperties(mime0, {
        type: { value: 'application/pdf', enumerable: true },
        suffixes: { value: 'pdf', enumerable: true },
        description: { value: 'Portable Document Format', enumerable: true },
        enabledPlugin: { value: p, enumerable: true }
      });
      Object.defineProperties(p, {
        name: { value: name, enumerable: true },
        filename: { value: 'internal-pdf-viewer', enumerable: true },
        description: { value: 'Portable Document Format', enumerable: true },
        length: { value: 1, enumerable: true },
        0: { value: mime0, enumerable: true }
      });
    } catch (e) {}
    return p;
  });
  let pluginArray;
  try {
    pluginArray = Object.create(PluginArray.prototype);
    plugins.forEach((p, i) => {
      Object.defineProperty(pluginArray, i, { get: () => p, enumerable: true, configurable: true });
      Object.defineProperty(pluginArray, p.name, { get: () => p, enumerable: false, configurable: true });
    });
    Object.defineProperty(pluginArray, 'length', { get: () => plugins.length, configurable: true });
  } catch (e) {
    pluginArray = Object.assign([], plugins);
    Object.defineProperty(pluginArray, 'length', { get: () => plugins.length, configurable: true });
  }
  pluginArray.item = i => plugins[i] || null;
  pluginArray.namedItem = n => plugins.find(p => p.name === n) || null;
  pluginArray.refresh = () => {};
  defineGetter(Navigator.prototype, 'plugins', pluginArray);

  const mime = plugins[0][0];
  let mimeArray;
  try {
    mimeArray = Object.create(MimeTypeArray.prototype);
    Object.defineProperty(mimeArray, 0, { get: () => mime, enumerable: true, configurable: true });
    Object.defineProperty(mimeArray, 'length', { get: () => 1, configurable: true });
  } catch (e) {
    mimeArray = [mime];
  }
  mimeArray.item = i => (i === 0 ? mime : null);
  mimeArray.namedItem = n => n === 'application/pdf' ? mime : null;
  defineGetter(Navigator.prototype, 'mimeTypes', mimeArray);

  window.chrome = window.chrome || {};
  window.chrome.runtime = window.chrome.runtime || {};
  window.chrome.app = window.chrome.app || {
    isInstalled: false,
    InstallState: { DISABLED: 'disabled', INSTALLED: 'installed', NOT_INSTALLED: 'not_installed' },
    RunningState: { RUNNING: 'running', CANNOT_RUN: 'cannot_run', READY_TO_RUN: 'ready_to_run' }
  };
  window.chrome.csi = window.chrome.csi || function () { return {}; };
  window.chrome.loadTimes = window.chrome.loadTimes || function () { return {}; };

  try {
    const uaData = {
      brands: [
        { brand: 'Chromium', version: '136' },
        { brand: 'Google Chrome', version: '136' },
        { brand: 'Not.A/Brand', version: '99' }
      ],
      mobile: false,
      platform: 'Windows',
      getHighEntropyValues: async () => ({
        architecture: 'x86', bitness: '64', brands: uaData.brands,
        fullVersionList: [
          { brand: 'Chromium', version: '136.0.0.0' },
          { brand: 'Google Chrome', version: '136.0.0.0' },
          { brand: 'Not.A/Brand', version: '99.0.0.0' }
        ],
        mobile: false, model: '', platform: 'Windows',
        platformVersion: '15.0.0', uaFullVersion: '136.0.0.0', wow64: false
      }),
      toJSON: () => ({ brands: uaData.brands, mobile: false, platform: 'Windows' })
    };
    Object.defineProperty(Navigator.prototype, 'userAgentData', { get: () => uaData, configurable: true });
  } catch (e) {}

  try { Object.defineProperty(Notification, 'permission', { get: () => 'default', configurable: true }); } catch (e) {}
  try {
    const query = navigator.permissions && navigator.permissions.query;
    if (query) {
      navigator.permissions.query = p => {
        if (p && p.name === 'notifications') return Promise.resolve({ state: 'prompt', onchange: null });
        return query.call(navigator.permissions, p);
      };
    }
  } catch (e) {}

  const spoofGL = proto => {
    if (!proto) return;
    const orig = proto.getParameter;
    proto.getParameter = function (p) {
      if (p === 37445) return 'Google Inc. (NVIDIA)';
      if (p === 37446) return 'ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)';
      return orig.apply(this, arguments);
    };
  };
  try { spoofGL(window.WebGLRenderingContext && WebGLRenderingContext.prototype); } catch (e) {}
  try { spoofGL(window.WebGL2RenderingContext && WebGL2RenderingContext.prototype); } catch (e) {}

  try {
    const origToString = Function.prototype.toString;
    const fake = new WeakSet();
    if (window.chrome.csi) fake.add(window.chrome.csi);
    if (window.chrome.loadTimes) fake.add(window.chrome.loadTimes);
    Function.prototype.toString = function () {
      if (fake.has(this)) return 'function () { [native code] }';
      return origToString.call(this);
    };
  } catch (e) {}
})();
"""

SNAPSHOT_JS = """
() => {
  const body = document.body;
  let text = body ? (body.innerText || '') : '';
  text = text.replace(/\\n{3,}/g, '\\n\\n').slice(0, 9000);
  const links = [];
  const seen = new Set();
  for (const a of document.querySelectorAll('a[href]')) {
    const t = (a.innerText || a.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 80);
    const h = a.href || '';
    if (!t || !/^https?:/i.test(h) || seen.has(h)) continue;
    seen.add(h);
    links.push({text: t, href: h});
    if (links.length >= 40) break;
  }
  return {title: document.title || '', url: location.href, text, links};
}
"""


ELEMENTS_JS = r"""
(max) => {
  const esc = (s) => { try { return CSS.escape(s); } catch (e) { return String(s).replace(/[^A-Za-z0-9_-]/g, '\\$&'); } };
  const vis = (el) => {
    try {
      const r = el.getBoundingClientRect();
      const st = getComputedStyle(el);
      return r.width > 0 && r.height > 0 && st.visibility !== 'hidden' && st.display !== 'none' && st.opacity !== '0';
    } catch (e) { return false; }
  };
  const mkSel = (el) => {
    const tag = el.tagName.toLowerCase();
    if (el.id) return '#' + esc(el.id);
    const name = el.getAttribute('name');
    if (name) return tag + '[name="' + name.replace(/"/g, '\\"') + '"]';
    const ph = el.getAttribute('placeholder');
    if (ph) return tag + '[placeholder="' + ph.replace(/"/g, '\\"') + '"]';
    const al = el.getAttribute('aria-label');
    if (al) return tag + '[aria-label="' + al.replace(/"/g, '\\"') + '"]';
    const tp = el.getAttribute('type');
    if (tp && tag === 'input') return 'input[type="' + tp + '"]';
    return tag;
  };
  const out = [];
  const groups = ['input, textarea, select', 'button, [role="button"], [role="searchbox"]', 'a[href]'];
  for (const g of groups) {
    let nodes = [];
    try { nodes = document.querySelectorAll(g); } catch (e) { continue; }
    for (const el of nodes) {
      if (out.length >= max) break;
      const tp = (el.getAttribute('type') || '').toLowerCase();
      if (tp === 'hidden') continue;
      if (!vis(el)) continue;
      const r = el.getBoundingClientRect();
      const tag = el.tagName.toLowerCase();
      let raw = el.innerText || el.value || el.getAttribute('placeholder') || el.getAttribute('aria-label') || el.getAttribute('title') || '';
      raw = String(raw).trim().replace(/\s+/g, ' ').slice(0, 40);
      if (tag === 'a' && !raw) continue;
      out.push({selector: mkSel(el), tag: tag, type: tp, id: el.id || '', name: el.getAttribute('name') || '',
                placeholder: el.getAttribute('placeholder') || '', text: raw,
                x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2)});
    }
  }
  return out;
}
"""


CAPTCHA_JS = r"""
(sel) => {
  const vis = (el) => {
    try {
      const r = el.getBoundingClientRect();
      const st = getComputedStyle(el);
      return r.width > 2 && r.height > 2 && st.visibility !== 'hidden' && st.display !== 'none' && st.opacity !== '0';
    } catch (e) { return false; }
  };
  const rect = (el) => { const r = el.getBoundingClientRect(); return {x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height)}; };
  const esc = (s) => { try { return CSS.escape(s); } catch (e) { return String(s).replace(/[^A-Za-z0-9_-]/g, '\\$&'); } };
  const nodeSel = (el) => {
    if (el.id) return '#' + esc(el.id);
    const tag = el.tagName.toLowerCase();
    const cls = String(el.className || '').trim().split(/\s+/).filter(Boolean).slice(0, 2);
    if (cls.length) return tag + '.' + cls.map(esc).join('.');
    return tag;
  };
  const bodyText = document.body ? (document.body.innerText || '') : '';
  const textHit = /验证您是真人|请验证您是真人|请完成.{0,6}验证|人机验证|安全验证|滑动验证|拖动滑块|向右滑动|verify you are human|verify you.re human|are you a robot|i.m not a robot|human verification|captcha/i.test(bodyText);
  let root = null;
  if (sel) { try { root = document.querySelector(sel); } catch (e) {} }
  const scope = root || document;
  const containers = [];
  const csel = '[id*="captcha" i],[class*="captcha" i],[id*="geetest" i],[class*="geetest" i],[id*="nc_1" i],[class*="nc_wrapper" i],[class*="nc-container" i],[class*="tcaptcha" i],[id*="tcaptcha" i],[class*="turnstile" i],[class*="hcaptcha" i],[class*="recaptcha" i],[class*="verify" i],[id*="verify" i]';
  try {
    for (const el of scope.querySelectorAll(csel)) {
      if (!vis(el)) continue;
      containers.push({selector: nodeSel(el), id: el.id || '', cls: String(el.className || '').slice(0, 80), box: rect(el)});
      if (containers.length >= 12) break;
    }
  } catch (e) {}
  const frames = [];
  try {
    for (const fr of document.querySelectorAll('iframe')) {
      if (!vis(fr)) continue;
      const sig = (fr.src || '') + ' ' + (fr.name || '') + ' ' + (fr.title || '');
      if (/captcha|challenge|verify|recaptcha|hcaptcha|turnstile|验证/i.test(sig)) {
        frames.push({src: (fr.src || '').slice(0, 160), title: (fr.title || '').slice(0, 60), box: rect(fr)});
      }
    }
  } catch (e) {}
  let checkbox = null;
  try {
    const cbs = [...scope.querySelectorAll('input[type="checkbox"], [role="checkbox"]')].filter(vis);
    if (cbs.length && (textHit || containers.length || frames.length)) {
      const el = cbs[0];
      const r = el.getBoundingClientRect();
      checkbox = {selector: nodeSel(el), x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2), box: rect(el)};
    }
  } catch (e) {}
  let textBox = null;
  if (!checkbox) {
    try {
      let best = null;
      for (const el of scope.querySelectorAll('button, a, label, div, span, p')) {
        if (!vis(el)) continue;
        const t = (el.innerText || '').trim();
        if (!t || t.length > 60) continue;
        if (!/验证您是真人|verify you are human|verify you.re human|i.m not a robot|我不是机器人|请验证/i.test(t)) continue;
        const r = el.getBoundingClientRect();
        if (r.width < 30 || r.width > 650 || r.height < 16 || r.height > 160) continue;
        if (!best || r.width * r.height < best.area) {
          best = {area: r.width * r.height, selector: nodeSel(el), box: rect(el),
                  x: Math.round(r.left + Math.min(24, r.width / 4)), y: Math.round(r.top + r.height / 2)};
        }
      }
      if (best) textBox = best;
    } catch (e) {}
  }
  let slider = null;
  try {
    const cands = [];
    const addEl = (el, via) => {
      if (!el || !vis(el)) return;
      const r = el.getBoundingClientRect();
      if (r.width < 10 || r.width > 140 || r.height < 10 || r.height > 100) return;
      let p = el.parentElement, track = null;
      for (let i = 0; i < 4 && p; i++, p = p.parentElement) {
        const pr = p.getBoundingClientRect();
        if (pr.width >= r.width * 1.8 && pr.width <= 900 && pr.height >= r.height * 0.6 && pr.height <= 190) {
          track = {x: Math.round(pr.left), y: Math.round(pr.top), w: Math.round(pr.width), h: Math.round(pr.height)};
          break;
        }
      }
      cands.push({selector: nodeSel(el), via: via, x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2), box: rect(el), track: track});
    };
    const sels = ['.geetest_slider_button', '.geetest_slider_knob', '.geetest_holder .geetest_slider_button',
      '.nc_iconfont.btn_slide', '.btn_slide', '#nc_1_n1z', '.slider-btn', '.slider-button', '.verify-slider-btn',
      '[class*="slide-verify"] [class*="btn"]', '[class*="slideVerify"] [class*="btn"]',
      '[class*="slider"] [class*="btn"]', '[class*="slider"] [class*="handle"]', '[class*="slider"] [class*="knob"]',
      '[class*="slider"] [class*="thumb"]', '[class*="slider"] [class*="block"]', '[class*="slide"] [class*="btn"]',
      '[class*="slide"] [class*="handle"]', '[class*="drag"] [class*="btn"]', '[class*="captcha"] [class*="btn"]',
      '[class*="verify"] [class*="btn"]', '[class*="verify"] [class*="slider"]'];
    for (const s of sels) {
      try { for (const el of scope.querySelectorAll(s)) addEl(el, s); } catch (e) {}
    }
    if (!cands.length) {
      try {
        for (const el of scope.querySelectorAll('div, span, a, button')) {
          if (!vis(el)) continue;
          const c = String(el.className || '') + ' ' + (el.id || '');
          if (/slide|slider|drag|handle|knob|thumb/i.test(c)) addEl(el, 'generic');
        }
      } catch (e) {}
    }
    if (cands.length) {
      cands.sort((a, b) => (a.box.w * a.box.h) - (b.box.w * b.box.h));
      slider = cands[0];
    }
  } catch (e) {}
  const sliderReal = Boolean(slider && (slider.via !== 'generic' || textHit || containers.length || frames.length));
  if (!sliderReal) slider = null;
  const present = Boolean(textHit || containers.length || frames.length || slider);
  return {present: present, text_hit: textHit, containers: containers.slice(0, 6), frames: frames.slice(0, 4),
          checkbox: checkbox, text_box: textBox, slider: slider};
}
"""


def _clean_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        raise ValueError("url 不能为空")
    if not re.match(r"^https?://", url, re.I):
        if re.match(r"^[\w.-]+\.[a-z]{2,}", url, re.I):
            url = "https://" + url
        else:
            raise ValueError("只支持 http/https 网址")
    low = url.lower()
    for s in BLOCKED_SCHEMES:
        if low.startswith(s):
            raise ValueError("不支持的协议")
    return url


_PW = None


def shared_playwright():
    """整个工具机共用一个 Playwright 实例。

    同步 API 在同一线程里不能并存两个实例：第二个 sync_playwright() 会撞上
    第一个还在跑的 asyncio 循环，报 "Sync API inside the asyncio loop"。
    """
    global _PW
    if _PW is None:
        from playwright.sync_api import sync_playwright
        _PW = sync_playwright().start()
    return _PW


def _hint_text(page, limit=6):
    """列出当前页面上真实可交互元素的选择器，selector 超时时直接告诉模型。"""
    try:
        els = page.evaluate(ELEMENTS_JS, limit) or []
    except Exception:
        return ""
    parts = []
    for e in els[:limit]:
        sel = (e.get("selector") or "").strip()
        if not sel:
            continue
        label = (e.get("text") or e.get("placeholder") or "").strip().replace("\n", " ")[:14]
        item = sel + (("(" + label + ")") if label else "")
        if item not in parts:
            parts.append(item)
    return "；".join(parts)[:260]


def _timeout_error(page, what, desc, ms):
    hint = _hint_text(page, 6)
    msg = "在 %d 毫秒内没找到元素（%s=%s）。页面可能没有这个元素或还没加载。" % (ms, what, str(desc)[:80])
    if hint:
        msg += "当前页面可交互元素：" + hint
    msg += "。请改用以上真实选择器、text 或 x/y 坐标，或先调用 browser_info 获取元素清单；不要重复同一个 selector。"
    return ValueError(msg[:900])


def _locator(page, selector="", text=""):
    selector = (selector or "").strip()
    text = (text or "").strip()
    if selector:
        return page.locator(selector).first, "selector", selector
    if text:
        # 按文字定位时优先点可交互元素（按钮/链接/标签），避免点到同名的标题或普通文字
        try:
            clickable = page.locator(
                "button, a[href], [role='button'], [role='link'], [role='menuitem'], "
                "[role='tab'], input[type='submit'], input[type='button'], label, summary"
            ).filter(has_text=text)
            if clickable.count() > 0:
                return clickable.first, "text", text
        except Exception:
            pass
        return page.get_by_text(text, exact=False).first, "text", text
    return None, "", ""


class BrowserOps:
    def __init__(self, max_sessions=6, idle_timeout=600):
        self._pw = None
        self._browser = None
        self._sessions = {}
        self._max_sessions = max_sessions
        self._idle_timeout = idle_timeout
        self._lock = threading.RLock()

    # ---------- lifecycle ----------
    def _ensure_browser(self):
        if self._browser is not None and self._browser.is_connected():
            return
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass
        self._pw = shared_playwright()

        env_headless = os.environ.get("BROWSER_HEADLESS", "1").strip().lower()
        headless = env_headless not in ("0", "false", "no", "off")
        # 云电脑只有 7GB 内存：默认强制 headless，避免 Xvfb + 有头 Chrome 多标签把内存吃满（OOM exit 137）。
        if os.environ.get("ALLOW_HEADED_BROWSER", "0").strip() != "1":
            headless = True
        channel = os.environ.get("BROWSER_CHANNEL", "chrome").strip() or None
        attempts = []
        if channel:
            attempts.append({"channel": channel, "headless": headless})
        attempts.append({"headless": headless})
        if not headless:
            if channel:
                attempts.append({"channel": channel, "headless": True})
            attempts.append({"headless": True})
        # 系统预装 Chrome / Chromium 兜底：不依赖 playwright install chromium 的浏览器包
        for exe_name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
            exe = shutil.which(exe_name)
            if not exe:
                continue
            attempts.append({"executable_path": exe, "headless": headless})
            if not headless:
                attempts.append({"executable_path": exe, "headless": True})

        seen = set()
        last = None
        for opt in attempts:
            hl = opt.get("headless", True)
            ch = opt.get("channel") or ""
            exe = opt.get("executable_path") or ""
            key = (ch, exe, hl)
            if key in seen:
                continue
            seen.add(key)
            try:
                kwargs = {"headless": hl, "args": LAUNCH_ARGS}
                if ch:
                    kwargs["channel"] = ch
                if exe:
                    kwargs["executable_path"] = exe
                self._browser = self._pw.chromium.launch(**kwargs)
                print("[browser] launched channel=%s exe=%s headless=%s" %
                      (ch or "bundled", exe or "-", hl), flush=True)
                return
            except Exception as e:
                last = e
                print("[browser] launch failed channel=%s exe=%s headless=%s: %s" %
                      (ch or "bundled", exe or "-", hl, str(e)[:180]), flush=True)
        raise RuntimeError("浏览器启动失败: %s" % (str(last)[:300] if last else "unknown"))

    def _cleanup(self):
        now = time.time()
        dead = [sid for sid, s in self._sessions.items() if now - s["last"] > self._idle_timeout]
        for sid in dead:
            self._close_session(sid)
        if len(self._sessions) > self._max_sessions:
            oldest = sorted(self._sessions.items(), key=lambda kv: kv[1]["last"])
            for sid, _ in oldest[: len(self._sessions) - self._max_sessions]:
                self._close_session(sid)

    def _close_session(self, sid):
        s = self._sessions.pop(sid, None)
        if not s:
            return
        try:
            s["context"].close()
        except Exception:
            pass

    def _new_session(self, mobile=False):
        self._ensure_browser()
        # 同类型（桌面/手机）只保留一个会话，旧的先关掉，防止多上下文把内存吃满
        for _sid, _s in list(self._sessions.items()):
            if bool(_s.get("mobile")) == bool(mobile):
                self._close_session(_sid)
        self._cleanup()
        _ua_mobile = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36")
        ctx_kwargs = {
            "viewport": {"width": 390, "height": 844} if mobile else {"width": 1366, "height": 768},
            "screen": {"width": 390, "height": 844} if mobile else {"width": 1920, "height": 1080},
            "user_agent": _ua_mobile if mobile else UA,
            "locale": "zh-CN",
            "timezone_id": "Asia/Shanghai",
            "color_scheme": "light",
            "device_scale_factor": 1,
            "is_mobile": bool(mobile),
            "has_touch": bool(mobile),
            "java_script_enabled": True,
            "accept_downloads": False,
            "extra_http_headers": {
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Sec-CH-UA-Platform": '"Android"' if mobile else '"Windows"',
                "Sec-CH-UA-Mobile": "?1" if mobile else "?0",
            },
        }
        try:
            ctx = self._browser.new_context(**ctx_kwargs)
        except TypeError:
            ctx_kwargs.pop("screen", None)
            ctx = self._browser.new_context(**ctx_kwargs)
        ctx.add_init_script(STEALTH_JS)
        page = ctx.new_page()
        page.set_default_timeout(20000)
        page.set_default_navigation_timeout(30000)
        sid = "s_" + uuid.uuid4().hex[:12]
        self._sessions[sid] = {"context": ctx, "page": page, "last": time.time(),
                               "created": time.time(), "mobile": bool(mobile)}
        return sid, self._sessions[sid]

    def _get(self, sid):
        s = self._sessions.get(sid)
        if not s:
            raise ValueError("会话不存在或已过期，请重新调用 browser_navigate")
        s["last"] = time.time()
        return s

    # ---------- snapshot ----------
    def _snapshot(self, page, full_page=False, with_shot=True):
        try:
            page.wait_for_timeout(200)
        except Exception:
            pass
        if with_shot:
            self._wait_assets(page)
        info = {}
        try:
            info = page.evaluate(SNAPSHOT_JS) or {}
        except Exception:
            try:
                info = {"title": page.title(), "url": page.url, "text": "", "links": []}
            except Exception:
                info = {"title": "", "url": "", "text": "", "links": []}
        dims = {}
        try:
            dims = page.evaluate(
                """() => ({iw: window.innerWidth || 0,
                           sw: Math.max(document.documentElement ? document.documentElement.scrollWidth : 0,
                                        document.body ? document.body.scrollWidth : 0)})""") or {}
        except Exception:
            dims = {}
        data = {
            "title": (info.get("title") or "")[:300],
            "url": (info.get("url") or "")[:2000],
            "text": (info.get("text") or "")[:MAX_TEXT],
            "links": (info.get("links") or [])[:MAX_LINKS],
            "full_page": bool(full_page),
            "inner_width": int(dims.get("iw") or 0),
            "scroll_width": int(dims.get("sw") or 0),
        }
        shot = None
        if with_shot:
            try:
                png = page.screenshot(full_page=bool(full_page), type="jpeg", quality=SHOT_QUALITY)
                shot = base64.b64encode(png).decode("ascii")
            except Exception:
                shot = None
        return data, shot

    def _after(self, page, wait_ms=900):
        try:
            page.wait_for_load_state("domcontentloaded", timeout=8000)
        except Exception:
            pass
        try:
            page.wait_for_timeout(wait_ms)
        except Exception:
            pass

    def _wait_assets(self, page, timeout_ms=4500):
        """截图前等网络空闲并确保页面里的图片已加载完，避免远程头像/图片截成空白。"""
        try:
            page.wait_for_load_state("networkidle", timeout=min(int(timeout_ms), 5000))
        except Exception:
            pass
        try:
            page.evaluate(
                """(ms) => Promise.all(Array.from(document.images).map(img => {
                    if (img.complete) return Promise.resolve();
                    return new Promise(res => {
                        img.addEventListener('load', res, {once: true});
                        img.addEventListener('error', res, {once: true});
                        setTimeout(res, ms);
                    });
                }))""", int(timeout_ms))
        except Exception:
            pass

    # ---------- actions ----------
    def navigate(self, params):
        url = _clean_url(params.get("url"))
        full_page = bool(params.get("full_page"))
        session_id = params.get("session_id")
        want_mobile = bool(params.get("mobile"))
        _reused = False
        if session_id:
            s = self._get(session_id)
            if want_mobile and not bool(s.get("mobile")):
                # 明确要求手机视口时，不能拿旧的桌面 session 来用
                session_id = None
                s = None
            else:
                page = s["page"]
        if not session_id:
            _same = [(sid, sess) for sid, sess in self._sessions.items()
                     if bool(sess.get("mobile")) == want_mobile]
            if _same:
                session_id, s = max(_same, key=lambda kv: kv[1].get("last") or 0)
                s["last"] = time.time()
                page = s["page"]
                _reused = True
            else:
                session_id, s = self._new_session(mobile=want_mobile)
                page = s["page"]
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=int(params.get("timeout") or 30000))
        except Exception:
            if not _reused:
                raise
            # 旧页面崩溃/被关闭时自动重建一次
            self._close_session(session_id)
            session_id, s = self._new_session(mobile=want_mobile)
            page = s["page"]
            page.goto(url, wait_until="domcontentloaded", timeout=int(params.get("timeout") or 30000))
        self._after(page, int(params.get("wait_ms") or 1200))
        data, shot = self._snapshot(page, full_page=full_page)
        return {"ok": True, "action": "navigate", "session_id": session_id,
                "page": data, "screenshot_b64": shot}

    def screenshot(self, params):
        s = self._get(params.get("session_id") or "")
        data, shot = self._snapshot(s["page"], full_page=bool(params.get("full_page")))
        return {"ok": True, "action": "screenshot", "session_id": params.get("session_id"),
                "page": data, "screenshot_b64": shot}

    def click(self, params):
        s = self._get(params.get("session_id") or "")
        page = s["page"]
        selector = (params.get("selector") or "").strip()
        text = (params.get("text") or "").strip()
        ms = int(params.get("timeout") or ACTION_TIMEOUT_MS)
        if selector or text:
            loc, kind, val = _locator(page, selector, text)
            try:
                loc.wait_for(state="visible", timeout=ms)
                try:
                    loc.scroll_into_view_if_needed(timeout=min(ms, 3000))
                except Exception:
                    pass
                loc.click(timeout=ms)
            except Exception as e:
                if "Timeout" in (str(e) or e.__class__.__name__) or "timeout" in (str(e) or "").lower():
                    raise _timeout_error(page, kind, val, ms)
                raise ValueError(("点击失败（%s=%s）：%s" % (kind, val[:60], str(e)[:180]))[:400])
        elif params.get("x") is not None and params.get("y") is not None:
            page.mouse.click(float(params["x"]), float(params["y"]))
        else:
            raise ValueError("需要 selector、text 或 x/y 坐标")
        self._after(page)
        data, shot = self._snapshot(page)
        return {"ok": True, "action": "click", "session_id": params.get("session_id"),
                "page": data, "screenshot_b64": shot}

    def type(self, params):
        s = self._get(params.get("session_id") or "")
        page = s["page"]
        text = str(params.get("text") or "")
        if not text:
            raise ValueError("text 不能为空")
        selector = (params.get("selector") or "").strip()
        ms = int(params.get("timeout") or ACTION_TIMEOUT_MS)
        if selector:
            loc = page.locator(selector).first
            try:
                loc.wait_for(state="visible", timeout=ms)
                loc.fill(text, timeout=ms)
            except Exception as e:
                msg = str(e) or e.__class__.__name__
                if "Timeout" in msg or "timeout" in msg.lower():
                    raise _timeout_error(page, "selector", selector, ms)
                raise ValueError(("输入失败（selector=%s）：%s" % (selector[:60], msg[:180]))[:400])
        elif params.get("x") is not None and params.get("y") is not None:
            page.mouse.click(float(params["x"]), float(params["y"]))
            page.keyboard.type(text)
        else:
            page.keyboard.type(text)
        if params.get("submit"):
            page.keyboard.press("Enter")
        self._after(page)
        data, shot = self._snapshot(page)
        return {"ok": True, "action": "type", "session_id": params.get("session_id"),
                "page": data, "screenshot_b64": shot}

    def hover(self, params):
        s = self._get(params.get("session_id") or "")
        page = s["page"]
        selector = (params.get("selector") or "").strip()
        text = (params.get("text") or "").strip()
        if not selector and not text:
            raise ValueError("browser_hover 需要 selector 或 text")
        ms = int(params.get("timeout") or ACTION_TIMEOUT_MS)
        loc, kind, val = _locator(page, selector, text)
        try:
            loc.wait_for(state="visible", timeout=ms)
            loc.hover(timeout=ms)
        except Exception as e:
            msg = str(e) or e.__class__.__name__
            if "Timeout" in msg or "timeout" in msg.lower():
                raise _timeout_error(page, kind, val, ms)
            raise ValueError(("悬停失败（%s=%s）：%s" % (kind, val[:60], msg[:180]))[:400])
        self._after(page, 500)
        data, shot = self._snapshot(page)
        return {"ok": True, "action": "hover", "session_id": params.get("session_id"),
                "page": data, "screenshot_b64": shot}

    def drag(self, params):
        s = self._get(params.get("session_id") or "")
        page = s["page"]
        selector = (params.get("selector") or "").strip()
        text = (params.get("text") or "").strip()
        ms = int(params.get("timeout") or ACTION_TIMEOUT_MS)
        if selector or text:
            loc, kind, val = _locator(page, selector, text)
            try:
                loc.wait_for(state="visible", timeout=ms)
                box = loc.bounding_box() or {}
            except Exception as e:
                if "Timeout" in (str(e) or ""):
                    raise _timeout_error(page, kind, val, ms)
                raise
            sx = box.get("x", 0) + box.get("width", 0) / 2
            sy = box.get("y", 0) + box.get("height", 0) / 2
        elif params.get("x") is not None and params.get("y") is not None:
            sx, sy = float(params["x"]), float(params["y"])
        else:
            raise ValueError("browser_drag 需要起点 selector/text 或 x/y 坐标")
        to_sel = (params.get("to_selector") or "").strip()
        to_text = (params.get("to_text") or "").strip()
        if to_sel or to_text:
            eloc, tk, tv = _locator(page, to_sel, to_text)
            try:
                eloc.wait_for(state="visible", timeout=ms)
                ebox = eloc.bounding_box() or {}
            except Exception:
                raise _timeout_error(page, tk, tv, ms)
            ex = ebox.get("x", 0) + ebox.get("width", 0) / 2
            ey = ebox.get("y", 0) + ebox.get("height", 0) / 2
        else:
            ex = float(params["to_x"]) if params.get("to_x") is not None else sx + 260
            ey = float(params["to_y"]) if params.get("to_y") is not None else sy
        try:
            steps = max(2, min(60, int(params.get("steps") or 20)))
        except Exception:
            steps = 20
        page.mouse.move(sx, sy)
        page.mouse.down()
        for i in range(1, steps + 1):
            page.mouse.move(sx + (ex - sx) * i / steps, sy + (ey - sy) * i / steps)
            try:
                page.wait_for_timeout(12)
            except Exception:
                pass
        page.mouse.up()
        self._after(page, 600)
        data, shot = self._snapshot(page)
        return {"ok": True, "action": "drag", "session_id": params.get("session_id"),
                "page": data, "screenshot_b64": shot}

    def swipe(self, params):
        return self.drag(params)

    def select(self, params):
        s = self._get(params.get("session_id") or "")
        page = s["page"]
        selector = (params.get("selector") or "").strip()
        if not selector:
            raise ValueError("browser_select 需要 selector")
        ms = int(params.get("timeout") or ACTION_TIMEOUT_MS)
        loc = page.locator(selector).first
        try:
            loc.wait_for(state="visible", timeout=ms)
        except Exception:
            raise _timeout_error(page, "selector", selector, ms)
        kw = {}
        if params.get("label") is not None:
            kw["label"] = str(params.get("label"))
        elif params.get("value") is not None:
            kw["value"] = str(params.get("value"))
        elif params.get("index") is not None:
            kw["index"] = int(params.get("index"))
        else:
            raise ValueError("browser_select 需要 label、value 或 index 之一")
        try:
            loc.select_option(**kw)
        except Exception as e:
            raise ValueError("选择下拉项失败：%s（可先调用 browser_info 看选项文本）" % str(e)[:160])
        self._after(page, 500)
        data, shot = self._snapshot(page)
        return {"ok": True, "action": "select", "session_id": params.get("session_id"),
                "page": data, "screenshot_b64": shot}

    def wait(self, params):
        s = self._get(params.get("session_id") or "")
        page = s["page"]
        selector = (params.get("selector") or "").strip()
        text = (params.get("text") or "").strip()
        timeout = int(params.get("timeout") or 10000)
        timeout = max(500, min(timeout, 60000))
        if selector:
            try:
                page.wait_for_selector(selector, timeout=timeout, state="visible")
            except Exception:
                hint = _hint_text(page, 6)
                msg = "等待元素超时（selector=%s，%d 毫秒）。" % (selector[:80], timeout)
                if hint:
                    msg += "当前页面可交互元素：" + hint
                msg += "。页面可能加载慢、被验证码/弹层挡住，或该元素不存在；可先 browser_screenshot 看实际情况。"
                raise ValueError(msg[:800])
        elif text:
            try:
                page.get_by_text(text, exact=False).first.wait_for(state="visible", timeout=timeout)
            except Exception:
                raise ValueError("等待文字超时（text=%s，%d 毫秒）：页面上没有出现这段文字。" % (text[:60], timeout))
        else:
            try:
                seconds = float(params.get("seconds") if params.get("seconds") is not None else 1)
            except Exception:
                seconds = 1.0
            page.wait_for_timeout(int(max(0.0, min(seconds, 30.0)) * 1000))
        self._after(page, 500)
        data, shot = self._snapshot(page)
        return {"ok": True, "action": "wait", "session_id": params.get("session_id"),
                "page": data, "screenshot_b64": shot}

    def info(self, params):
        s = self._get(params.get("session_id") or "")
        page = s["page"]
        selector = (params.get("selector") or "").strip()
        text = (params.get("text") or "").strip()
        timeout = int(params.get("timeout") or 3000)
        timeout = max(300, min(timeout, 20000))
        if selector or text:
            loc, kind, val = _locator(page, selector, text)
            try:
                loc.wait_for(state="visible", timeout=timeout)
            except Exception:
                hint = _hint_text(page, 8)
                msg = "找不到元素（%s=%s）。" % (kind, val[:80])
                if hint:
                    msg += "当前页面可交互元素：" + hint
                msg += "。请直接使用以上选择器或文字，不要凭记忆猜。"
                raise ValueError(msg[:800])
            el = loc
            box = {}
            try:
                box = el.bounding_box() or {}
            except Exception:
                pass
            try:
                tag = el.evaluate("e => e.tagName.toLowerCase()")
            except Exception:
                tag = ""
            try:
                content = (el.inner_text(timeout=1500) or "").strip()[:200]
            except Exception:
                content = ""
            element = {"selector": selector, "text": text, "tag": tag,
                       "visible": bool(box.get("width")), "text_content": content,
                       "box": {k: round(v, 1) for k, v in box.items() if isinstance(v, (int, float))}}
            data, _ = self._snapshot(page, with_shot=False)
            return {"ok": True, "action": "info", "session_id": params.get("session_id"),
                    "page": data, "element": element}
        try:
            els = page.evaluate(ELEMENTS_JS, 24) or []
        except Exception as e:
            els = []
        data, _ = self._snapshot(page, with_shot=False)
        return {"ok": True, "action": "info", "session_id": params.get("session_id"),
                "page": data, "elements": els,
                "hint": "以上是页面当前可交互元素的真实选择器（elements[].selector），点击/输入优先用它们，也可用元素的可见文字作为 text 参数。"}

    def press(self, params):
        s = self._get(params.get("session_id") or "")
        key = (params.get("key") or "").strip()
        if not key:
            raise ValueError("key 不能为空")
        s["page"].keyboard.press(key)
        self._after(s["page"], 700)
        data, shot = self._snapshot(s["page"])
        return {"ok": True, "action": "press", "session_id": params.get("session_id"),
                "page": data, "screenshot_b64": shot}

    def scroll(self, params):
        s = self._get(params.get("session_id") or "")
        dy = int(params.get("dy") or 600)
        s["page"].mouse.wheel(0, dy)
        self._after(s["page"], 700)
        data, shot = self._snapshot(s["page"])
        return {"ok": True, "action": "scroll", "session_id": params.get("session_id"),
                "page": data, "screenshot_b64": shot}

    def back(self, params):
        s = self._get(params.get("session_id") or "")
        s["page"].go_back(wait_until="domcontentloaded", timeout=20000)
        self._after(s["page"])
        data, shot = self._snapshot(s["page"])
        return {"ok": True, "action": "back", "session_id": params.get("session_id"),
                "page": data, "screenshot_b64": shot}

    def close(self, params):
        sid = params.get("session_id") or ""
        self._close_session(sid)
        return {"ok": True, "action": "close", "session_id": sid, "page": {}, "screenshot_b64": None}

    # ---------- captcha verify ----------
    def _detect_captcha(self, page, selector=""):
        try:
            d = page.evaluate(CAPTCHA_JS, selector or None) or {}
        except Exception:
            d = {}
        return d if isinstance(d, dict) else {}

    def _squash_captcha(self, page, rounds=3):
        """自动处理常见人机验证：复选框 / 点击文字验证 / 滑块拖动 / 常见验证 iframe 点击。"""
        methods = []
        attempts = 0
        last = self._detect_captcha(page)
        for _ in range(rounds):
            d = last
            if not d.get("present"):
                break
            acted = False
            cb = d.get("checkbox")
            tb = d.get("text_box")
            sl = d.get("slider")
            frames = d.get("frames") or []
            if cb:
                try:
                    sel = cb.get("selector") or ""
                    if sel and sel != "input":
                        try:
                            page.locator(sel).first.click(timeout=1200)
                        except Exception:
                            page.mouse.click(float(cb.get("x") or 0), float(cb.get("y") or 0))
                    else:
                        page.mouse.move(float(cb.get("x") or 0), float(cb.get("y") or 0))
                        page.mouse.click(float(cb.get("x") or 0), float(cb.get("y") or 0))
                    methods.append("checkbox")
                    acted = True
                except Exception:
                    pass
            elif tb:
                try:
                    page.mouse.move(float(tb.get("x") or 0), float(tb.get("y") or 0))
                    page.mouse.click(float(tb.get("x") or 0), float(tb.get("y") or 0))
                    methods.append("text_click")
                    acted = True
                except Exception:
                    pass
            elif sl:
                try:
                    box = sl.get("box") or {}
                    track = sl.get("track") or {}
                    sx, sy = float(sl.get("x") or 0), float(sl.get("y") or 0)
                    if track and track.get("w"):
                        tx = float(track["x"]) + float(track["w"]) - float(box.get("w") or 0) / 2 - 2
                    else:
                        tx = sx + 260
                    if tx <= sx + 12:
                        tx = sx + 260
                    page.mouse.move(sx, sy)
                    page.mouse.down()
                    steps = 30
                    for i in range(1, steps + 1):
                        t = i / steps
                        ease = 1 - (1 - t) * (1 - t)
                        x = sx + (tx - sx) * ease + (random.uniform(-1.3, 1.3) if i < steps else 0)
                        y = sy + random.uniform(-1.5, 1.5)
                        page.mouse.move(x, y)
                        page.wait_for_timeout(random.randint(12, 26))
                    page.wait_for_timeout(random.randint(160, 260))
                    page.mouse.up()
                    methods.append("slider")
                    acted = True
                except Exception:
                    pass
            elif frames:
                fr = frames[0]
                box = fr.get("box") or {}
                try:
                    fx = float(box.get("x") or 0) + min(28.0, max(18.0, float(box.get("w") or 60) * 0.1))
                    fy = float(box.get("y") or 0) + float(box.get("h") or 40) / 2
                    page.mouse.move(fx, fy)
                    page.mouse.click(fx, fy)
                    methods.append("frame_click")
                    acted = True
                except Exception:
                    pass
            if not acted:
                break
            attempts += 1
            # 点完/拖完等一下，看验证是否消失（可能刷新出第二种验证，如点完复选框出滑块）
            for _j in range(6):
                try:
                    page.wait_for_timeout(300)
                except Exception:
                    pass
                last = self._detect_captcha(page)
                if not last.get("present"):
                    return {"present": False, "methods": methods, "attempts": attempts, "detected": last}
            if methods and methods[-1] == "slider":
                # 滑块可能差几个像素没对齐：稍微再补一次
                sl2 = last.get("slider")
                if sl2 and sl2.get("box"):
                    try:
                        page.mouse.move(float(sl2.get("x") or 0), float(sl2.get("y") or 0))
                        page.mouse.down()
                        page.mouse.move(float(sl2.get("x") or 0) + 18, float(sl2.get("y") or 0), steps=6)
                        page.mouse.up()
                        page.wait_for_timeout(500)
                        last = self._detect_captcha(page)
                        if not last.get("present"):
                            return {"present": False, "methods": methods, "attempts": attempts, "detected": last}
                    except Exception:
                        pass
        return {"present": bool(last.get("present")), "methods": methods, "attempts": attempts,
                "detected": last}

    def verify(self, params):
        s = self._get(params.get("session_id") or "")
        page = s["page"]
        selector = (params.get("selector") or "").strip()
        before = self._detect_captcha(page, selector)
        had = bool(before.get("present"))
        out = {"present": False, "methods": [], "attempts": 0, "detected": before}
        if had:
            out = self._squash_captcha(page, rounds=3)
        self._after(page, 500)
        data, shot = self._snapshot(page)
        kinds = []
        if before.get("checkbox"): kinds.append("checkbox")
        if before.get("text_box"): kinds.append("text")
        if before.get("slider"): kinds.append("slider")
        if before.get("frames"): kinds.append("iframe")
        if had and not kinds: kinds.append("text_hint")
        verified = not bool(out.get("present"))
        return {"ok": True, "action": "verify", "session_id": params.get("session_id"),
                "had_captcha": had, "verified": verified, "present": bool(out.get("present")),
                "method": "+".join(out.get("methods") or []), "attempts": out.get("attempts") or 0,
                "detected": kinds, "page": data, "screenshot_b64": shot}

    # ---------- entry ----------
    def run(self, action, params=None):
        params = dict(params or {})
        with self._lock:
            try:
                fn = getattr(self, action, None)
                if action not in ("navigate", "screenshot", "click", "type", "press",
                                  "scroll", "back", "close", "hover", "drag", "swipe",
                                  "select", "wait", "info", "verify") or fn is None:
                    return {"ok": False, "action": action, "error": "不支持的工具动作: %s" % action}
                out = fn(params)
                out["sessions"] = len(self._sessions)
                return out
            except Exception as e:
                msg = str(e).strip().replace("\n", " ")[:900] or e.__class__.__name__
                return {"ok": False, "action": action, "error": msg,
                        "session_id": params.get("session_id"), "sessions": len(self._sessions)}

    def count(self):
        with self._lock:
            return len(self._sessions)

    def cleanup(self):
        with self._lock:
            self._cleanup()

    def shutdown(self):
        with self._lock:
            for sid in list(self._sessions):
                self._close_session(sid)
            try:
                if self._browser:
                    self._browser.close()
            except Exception:
                pass
            try:
                if self._pw:
                    self._pw.stop()
            except Exception:
                pass
            self._browser = None
            self._pw = None
