using System.Diagnostics;
using System.Drawing;
using System.Net.Http;
using System.Text;
using System.Text.Json.Nodes;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace NewEraAI
{
    /// <summary>
    /// 新版客户端主窗口：完整内嵌网页版聊天界面（本地 HTML/CSS/JS 打包进 EXE，按需从本地读取），
    /// 登录态、会话记录、SSE 事件直接和主站同步；选“本地电脑”的任务由本机内置引擎直接执行。
    /// </summary>
    public class MainForm : Form
    {
        private readonly AgentService _svc = new AgentService();
        private readonly bool _startMinimized;
        private WebView2 _web;
        private NotifyIcon _tray;
        private ContextMenuStrip _menu;
        private System.Windows.Forms.Timer _bindTimer;
        private bool _allowExit;
        private bool _binding;
        private bool _webReady;
        private bool _balloonShown;

        public MainForm(bool startMinimized)
        {
            _startMinimized = startMinimized;
            Text = "新启年 AI";
            ClientSize = new Size(1320, 840);
            MinimumSize = new Size(980, 640);
            StartPosition = FormStartPosition.CenterScreen;
            BackColor = Color.White;
            DoubleBuffered = true;
            try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }

            _web = new WebView2 { Dock = DockStyle.Fill, DefaultBackgroundColor = Color.White };
            Controls.Add(_web);

            BuildTray();
            _svc.StatusChanged += OnSvcStatus;
            _svc.Log("client v2 started, minimized=" + startMinimized + " root=" + _svc.RootDir + " ui=" + _svc.UiDir);

            _bindTimer = new System.Windows.Forms.Timer { Interval = 2500 };
            _bindTimer.Tick += async (s, e) => await OnBindTickAsync();

            Shown += async (s, e) =>
            {
                if (_startMinimized && !string.IsNullOrEmpty(_svc.Config.DeviceToken))
                {
                    Hide();
                    _svc.StartRun();
                }
                else
                {
                    _svc.StartRun();
                }
                await InitWebAsync();
                _bindTimer.Start();
            };
            FormClosing += OnFormClosing;
        }

        private void BuildTray()
        {
            _menu = new ContextMenuStrip();
            _menu.Items.Add("打开主界面", null, (s, e) => ShowMain());
            _menu.Items.Add("重新加载界面", null, (s, e) => { try { _web?.Reload(); } catch { } });
            _menu.Items.Add(new ToolStripSeparator());
            _menu.Items.Add("退出", null, (s, e) => ExitApp());
            _tray = new NotifyIcon { Text = "新启年 AI", ContextMenuStrip = _menu, Visible = true };
            try { _tray.Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { _tray.Icon = SystemIcons.Application; }
            _tray.DoubleClick += (s, e) => ShowMain();
        }

        private async Task InitWebAsync()
        {
            try
            {
                string userData = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "NewEraAI", "WebView2");
                Directory.CreateDirectory(userData);
                var env = await CoreWebView2Environment.CreateAsync(null, userData);
                await _web.EnsureCoreWebView2Async(env);
                var cw = _web.CoreWebView2;
                cw.Settings.IsStatusBarEnabled = false;
                cw.Settings.AreDefaultContextMenusEnabled = true;
                cw.Settings.AreDevToolsEnabled = true;
                cw.Settings.IsZoomControlEnabled = true;
                cw.Settings.AreBrowserAcceleratorKeysEnabled = true;

                // 本地打包的网页版聊天界面：/chat 文档与 /static/* 从安装目录 ui 读取；
                // 所有 /api、SSE、WebSocket、SSO 跳转仍然直接访问主站，保持同源登录态与数据同步。
                cw.AddWebResourceRequestedFilter("https://ai.newera2625.top/chat*", CoreWebView2WebResourceContext.All);
                cw.AddWebResourceRequestedFilter("https://ai.newera2625.top/static/*", CoreWebView2WebResourceContext.All);
                cw.WebResourceRequested += OnWebResourceRequested;

                cw.NewWindowRequested += (s, e) =>
                {
                    try
                    {
                        if (!Uri.TryCreate(e.Uri, UriKind.Absolute, out var uri)) return;
                        e.Handled = true;
                        if (uri.Host.EndsWith("newera2625.top", StringComparison.OrdinalIgnoreCase))
                        {
                            _web.Source = uri;
                        }
                        else
                        {
                            Process.Start(new ProcessStartInfo(uri.AbsoluteUri) { UseShellExecute = true });
                        }
                    }
                    catch { }
                };
                cw.NavigationCompleted += (s, e) =>
                {
                    _webReady = true;
                    _svc.Log("webview navigation completed, success=" + e.IsSuccess + " status=" + e.WebErrorStatus);
                };
                _webReady = true;
                _web.Source = new Uri(_svc.Config.Server.TrimEnd('/') + "/chat");
            }
            catch (Exception e)
            {
                _svc.Log("webview init failed: " + e);
                MessageBox.Show("聊天界面初始化失败：" + e.Message + "\r\n请确认系统已安装 Microsoft Edge WebView2 Runtime（Windows 11 默认自带）。",
                    "新启年 AI", MessageBoxButtons.OK, MessageBoxIcon.Error);
            }
        }

        private static string MimeFor(string path)
        {
            string ext = Path.GetExtension(path).ToLowerInvariant();
            switch (ext)
            {
                case ".html": case ".htm": return "text/html; charset=utf-8";
                case ".js": case ".mjs": return "application/javascript; charset=utf-8";
                case ".css": return "text/css; charset=utf-8";
                case ".json": return "application/json; charset=utf-8";
                case ".webmanifest": return "application/manifest+json; charset=utf-8";
                case ".png": return "image/png";
                case ".jpg": case ".jpeg": return "image/jpeg";
                case ".gif": return "image/gif";
                case ".svg": return "image/svg+xml";
                case ".ico": return "image/x-icon";
                case ".webp": return "image/webp";
                case ".woff": return "font/woff";
                case ".woff2": return "font/woff2";
                case ".ttf": return "font/ttf";
                case ".otf": return "font/otf";
                case ".wasm": return "application/wasm";
                case ".txt": return "text/plain; charset=utf-8";
                case ".map": return "application/json";
                default: return "application/octet-stream";
            }
        }

        private void OnWebResourceRequested(object sender, CoreWebView2WebResourceRequestedEventArgs e)
        {
            try
            {
                var uri = new Uri(e.Request.Uri);
                if (!string.Equals(uri.Host, "ai.newera2625.top", StringComparison.OrdinalIgnoreCase)) return;
                string rel = null;
                string path = uri.AbsolutePath;
                if (path == "/chat" || path == "/chat/")
                {
                    rel = "index.html";
                }
                else if (path.StartsWith("/static/", StringComparison.Ordinal))
                {
                    rel = Uri.UnescapeDataString(path.Substring("/static/".Length));
                }
                if (string.IsNullOrEmpty(rel)) return;
                rel = rel.Replace('\\', '/').TrimStart('/');
                string baseDir = Path.GetFullPath(_svc.UiDir);
                string full = Path.GetFullPath(Path.Combine(baseDir, rel.Replace('/', Path.DirectorySeparatorChar)));
                if (!full.StartsWith(baseDir + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase)) return;
                if (!File.Exists(full)) return;
                var stream = new MemoryStream(File.ReadAllBytes(full));
                string headers = "Content-Type: " + MimeFor(full) + "\r\nCache-Control: no-cache\r\n";
                e.Response = _web.CoreWebView2.Environment.CreateWebResourceResponse(stream, 200, "OK", headers);
            }
            catch (Exception ex)
            {
                _svc.Log("webresource failed: " + ex.Message);
            }
        }

        private async Task<string> GetCookieHeaderAsync()
        {
            if (_web?.CoreWebView2 == null) return "";
            var cookies = await _web.CoreWebView2.CookieManager.GetCookiesAsync(_svc.Config.Server + "/");
            var parts = new List<string>();
            foreach (var c in cookies)
            {
                string dom = c.Domain ?? "";
                if (dom.Length > 0 && !dom.Contains("newera2625.top", StringComparison.OrdinalIgnoreCase)) continue;
                parts.Add(c.Name + "=" + c.Value);
            }
            return string.Join("; ", parts);
        }

        private async Task<bool> CheckLoggedInAsync()
        {
            string ck = await GetCookieHeaderAsync();
            if (string.IsNullOrEmpty(ck)) return false;
            using var req = new HttpRequestMessage(HttpMethod.Get, _svc.Config.Server.TrimEnd('/') + "/api/sso/check");
            req.Headers.TryAddWithoutValidation("Cookie", ck);
            using var resp = await AgentService.Http.SendAsync(req);
            if (!resp.IsSuccessStatusCode) return false;
            string txt = await resp.Content.ReadAsStringAsync();
            var jo = JsonNode.Parse(txt) as JsonObject;
            return jo?["logged_in"]?.GetValue<bool>() == true;
        }

        private async Task OnBindTickAsync()
        {
            if (_binding || !_webReady || _web?.CoreWebView2 == null) return;
            if (!string.IsNullOrEmpty(_svc.Config.DeviceToken)) return;
            try
            {
                if (!await CheckLoggedInAsync()) return;
                await BindDeviceAsync();
            }
            catch (Exception e)
            {
                _svc.Log("bind tick failed: " + e.Message);
            }
        }

        private async Task BindDeviceAsync()
        {
            if (_binding) return;
            _binding = true;
            try
            {
                string ck = await GetCookieHeaderAsync();
                if (string.IsNullOrEmpty(ck)) return;
                string baseUrl = _svc.Config.Server.TrimEnd('/');
                string pcName = Environment.MachineName;
                var codeBody = new JsonObject { ["name"] = pcName, ["port"] = 0, ["state"] = "ready" };
                using (var content = new StringContent(codeBody.ToJsonString(), Encoding.UTF8, "application/json"))
                using (var r = await AgentService.Http.PostAsync(baseUrl + "/api/local/code", content))
                {
                    string txt = await r.Content.ReadAsStringAsync();
                    if (!r.IsSuccessStatusCode) { _svc.Log("local code failed: " + txt); return; }
                    var jo = JsonNode.Parse(txt) as JsonObject;
                    string code = jo?["code"]?.GetValue<string>() ?? "";
                    string deviceCode = jo?["device_code"]?.GetValue<string>() ?? "";
                    if (string.IsNullOrEmpty(code)) return;

                    using var appReq = new HttpRequestMessage(HttpMethod.Post, baseUrl + "/api/local/approve");
                    appReq.Headers.TryAddWithoutValidation("Cookie", ck);
                    appReq.Content = new StringContent(new JsonObject { ["code"] = code }.ToJsonString(), Encoding.UTF8, "application/json");
                    using var ar = await AgentService.Http.SendAsync(appReq);
                    string atxt = await ar.Content.ReadAsStringAsync();
                    if (!ar.IsSuccessStatusCode) { _svc.Log("approve failed: " + atxt); return; }
                    var ajo = JsonNode.Parse(atxt) as JsonObject;
                    string id = ajo?["device_id"]?.GetValue<string>() ?? "";
                    string token = ajo?["token"]?.GetValue<string>() ?? "";
                    string name = ajo?["name"]?.GetValue<string>() ?? pcName;
                    if (string.IsNullOrEmpty(token) && !string.IsNullOrEmpty(deviceCode))
                    {
                        // 绑定接口不会直接回传长期令牌，按 device_code 轮询取回（与旧客户端兜底路径一致）
                        for (int i = 0; i < 4 && string.IsNullOrEmpty(token); i++)
                        {
                            if (i > 0) await Task.Delay(600);
                            using var pr = await AgentService.Http.GetAsync(baseUrl + "/api/local/code/" + Uri.EscapeDataString(deviceCode));
                            if (!pr.IsSuccessStatusCode) continue;
                            var pjo = JsonNode.Parse(await pr.Content.ReadAsStringAsync()) as JsonObject;
                            if (pjo?["approved"]?.GetValue<bool>() == true)
                            {
                                token = pjo?["token"]?.GetValue<string>() ?? "";
                                if (string.IsNullOrEmpty(id)) id = pjo?["device_id"]?.GetValue<string>() ?? "";
                                if (string.IsNullOrEmpty(name)) name = pjo?["name"]?.GetValue<string>() ?? pcName;
                            }
                        }
                    }
                    if (!string.IsNullOrEmpty(id) && !string.IsNullOrEmpty(token))
                    {
                        _svc.Log("auto bind ok device=" + id + " name=" + name);
                        _svc.ApplyBinding(id, token, name);
                    }
                }
            }
            finally
            {
                _binding = false;
            }
        }

        private void OnSvcStatus(ConnState state, string title, string detail)
        {
            try
            {
                if (IsDisposed) return;
                BeginInvoke(new Action(() =>
                {
                    string tip = "新启年 AI";
                    if (state == ConnState.Connected) tip = "新启年 AI · 在线 · " + _svc.PcName;
                    else if (state == ConnState.Connecting || state == ConnState.Reconnecting) tip = "新启年 AI · 连接中";
                    else if (state == ConnState.Error || state == ConnState.TokenInvalid) tip = "新启年 AI · 需要登录";
                    if (tip.Length > 63) tip = tip.Substring(0, 63);
                    try { _tray.Text = tip; } catch { }
                    if (state == ConnState.Connected && !_balloonShown)
                    {
                        _balloonShown = true;
                        try { _tray.ShowBalloonTip(2000, "新启年 AI", "本地电脑「" + _svc.PcName + "」已上线，可在新建任务时选择这台电脑。", ToolTipIcon.Info); } catch { }
                    }
                }));
            }
            catch { }
        }

        public void ShowMain()
        {
            try
            {
                Show();
                if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
                Activate();
                BringToFront();
            }
            catch { }
        }

        private void OnFormClosing(object sender, FormClosingEventArgs e)
        {
            if (!_allowExit && e.CloseReason == CloseReason.UserClosing)
            {
                e.Cancel = true;
                Hide();
                try { _tray.ShowBalloonTip(1500, "新启年 AI", "客户端已最小化到托盘，本地电脑保持在线。", ToolTipIcon.Info); } catch { }
            }
        }

        private void ExitApp()
        {
            _allowExit = true;
            try { _bindTimer?.Stop(); } catch { }
            try { _svc.StopAll(); } catch { }
            try { _tray.Visible = false; _tray.Dispose(); } catch { }
            Application.Exit();
        }

        protected override void OnFormClosed(FormClosedEventArgs e)
        {
            try { _bindTimer?.Stop(); _bindTimer?.Dispose(); } catch { }
            try { _svc.Dispose(); } catch { }
            try { _web?.Dispose(); } catch { }
            base.OnFormClosed(e);
        }
    }
}
