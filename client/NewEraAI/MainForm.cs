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
    /// 客户端主窗口：未登录显示登录页（点按钮用系统默认浏览器打开 SSO），
    /// 登录完成后把登录态写入内嵌 WebView2，用打包在本地的网页版界面聊天；
    /// 选“本地电脑”的任务由本机内置引擎直接执行，不经过远端桌面。
    /// </summary>
    public class MainForm : Form
    {
        private readonly AgentService _svc = new AgentService();
        private readonly bool _startMinimized;
        private WebView2 _web;
        private Panel _loginHost;
        private NotifyIcon _tray;
        private ContextMenuStrip _menu;
        private bool _allowExit;
        private bool _balloonShown;
        private bool _loginPending;
        private (string name, string value, string domain)? _pendingCookie;

        private RoundedButton _btnLogin;
        private Label _lblStatus;
        private FlatLink _linkWeb;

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

            _web = new WebView2 { Dock = DockStyle.Fill, DefaultBackgroundColor = Color.White, Visible = false };
            _loginHost = BuildLoginHost();
            Controls.Add(_web);
            Controls.Add(_loginHost);

            BuildTray();
            _svc.StatusChanged += OnSvcStatus;
            _svc.LoggedIn += OnLoggedIn;
            _svc.Log("client started, minimized=" + startMinimized + " root=" + _svc.RootDir + " ui=" + _svc.UiDir);

            Shown += async (s, e) => await StartupAsync();
            FormClosing += OnFormClosing;
        }

        // ------------------------------------------------------------ 登录页
        private Panel BuildLoginHost()
        {
            var host = new Panel { Dock = DockStyle.Fill, BackColor = Color.White };

            var card = new BorderPanel { Size = new Size(468, 452), BackColor = Color.White };

            var logo = new PictureBox
            {
                Size = new Size(60, 60),
                SizeMode = PictureBoxSizeMode.Zoom,
                BackColor = Color.Transparent,
                Image = LoadLogo()
            };

            var title = new Label
            {
                Text = "新启年 AI",
                Font = Theme.Font(21f, true),
                ForeColor = Theme.Text,
                AutoSize = true,
                BackColor = Color.Transparent
            };
            var sub = new Label
            {
                Text = "本地电脑客户端",
                Font = Theme.Font(10f),
                ForeColor = Theme.Muted,
                AutoSize = true,
                BackColor = Color.Transparent
            };
            var line = new Panel { Height = 1, Width = 388, BackColor = Theme.Line };

            var head = new Label
            {
                Text = "登录后开始使用",
                Font = Theme.Font(13f, true),
                ForeColor = Theme.Text,
                AutoSize = true,
                BackColor = Color.Transparent
            };
            var desc = new Label
            {
                Text = "点击登录按钮，会用系统默认浏览器打开新启年登录页。\r\n授权完成后自动回到这里，这台电脑会出现在网站的本地电脑列表里。",
                Font = Theme.Font(9.5f),
                ForeColor = Theme.Muted,
                AutoSize = false,
                Size = new Size(388, 52),
                BackColor = Color.Transparent
            };

            _btnLogin = new RoundedButton
            {
                Text = "登录新启年账号",
                Size = new Size(388, 46),
                Primary = true,
                Font = Theme.Font(11f, true)
            };
            _btnLogin.Click += (s, e) => StartLogin();

            _lblStatus = new Label
            {
                Text = "未登录",
                Font = Theme.Font(9f),
                ForeColor = Theme.Muted,
                AutoSize = false,
                Size = new Size(388, 40),
                TextAlign = ContentAlignment.MiddleCenter,
                BackColor = Color.Transparent
            };

            _linkWeb = new FlatLink { Text = "先在网页版打开", AutoSize = true };
            _linkWeb.Click += (s, e) => OpenWebSite();

            var foot = new Label
            {
                Text = "本地电脑执行的任务只在这台电脑上跑，文件保存在 C:\\NewEraAI",
                Font = Theme.Font(8.5f),
                ForeColor = Color.FromArgb(0x94, 0xA3, 0xB8),
                AutoSize = false,
                Size = new Size(388, 18),
                TextAlign = ContentAlignment.MiddleCenter,
                BackColor = Color.Transparent
            };

            card.Controls.Add(logo);
            card.Controls.Add(title);
            card.Controls.Add(sub);
            card.Controls.Add(line);
            card.Controls.Add(head);
            card.Controls.Add(desc);
            card.Controls.Add(_btnLogin);
            card.Controls.Add(_lblStatus);
            card.Controls.Add(_linkWeb);
            card.Controls.Add(foot);

            LayoutCard(card, logo, title, sub, line, head, desc, foot);
            host.Controls.Add(card);
            host.Resize += (s, e) =>
            {
                card.Left = Math.Max(0, (host.Width - card.Width) / 2);
                card.Top = Math.Max(0, (host.Height - card.Height) / 2);
            };
            return host;
        }

        private static void LayoutCard(BorderPanel card, PictureBox logo, Label title, Label sub,
                                       Panel line, Label head, Label desc, Label foot)
        {
            int w = card.Width;
            int cx = w / 2;
            logo.Left = cx - logo.Width / 2;
            logo.Top = 26;

            title.Left = cx - title.Width / 2;
            title.Top = 94;
            sub.Left = cx - sub.Width / 2;
            sub.Top = 96 + title.Height;

            line.Left = (w - line.Width) / 2;
            line.Top = 150;

            head.Left = (w - 388) / 2;
            head.Top = 172;
            desc.Left = (w - 388) / 2;
            desc.Top = 202;

            var btn = card.Controls.OfType<RoundedButton>().FirstOrDefault();
            if (btn != null) { btn.Left = (w - btn.Width) / 2; btn.Top = 268; }
            var status = card.Controls.OfType<Label>().FirstOrDefault(x => x.TextAlign == ContentAlignment.MiddleCenter && x != foot);
            if (status != null) { status.Left = (w - status.Width) / 2; status.Top = 320; }
            var link = card.Controls.OfType<FlatLink>().FirstOrDefault();
            if (link != null) { link.Left = cx - link.Width / 2; link.Top = 368; }
            foot.Left = (w - foot.Width) / 2;
            foot.Top = 400;
        }

        private static Image LoadLogo()
        {
            try
            {
                var asm = typeof(MainForm).Assembly;
                using var st = asm.GetManifestResourceStream("logo.png");
                if (st != null) using (var ms = new MemoryStream()) { st.CopyTo(ms); ms.Position = 0; return Image.FromStream(ms); }
            }
            catch { }
            try
            {
                string p = Path.Combine(AppContext.BaseDirectory, "logo.png");
                if (File.Exists(p)) return Image.FromFile(p);
            }
            catch { }
            return null;
        }

        private void StartLogin()
        {
            if (_loginPending) return;
            _loginPending = true;
            _btnLogin.Enabled = false;
            _btnLogin.Text = "等待浏览器登录…";
            _btnLogin.Invalidate();
            _lblStatus.ForeColor = Theme.Muted;
            _lblStatus.Text = "已用系统默认浏览器打开登录页，请完成授权…";
            _svc.StartLogin();
            // 登录超时或用户直接关掉浏览器时，30 秒后允许重新点击
            var t = new System.Windows.Forms.Timer { Interval = 30000 };
            t.Tick += (s, e) =>
            {
                t.Stop(); t.Dispose();
                if (_loginPending)
                {
                    _loginPending = false;
                    _btnLogin.Enabled = true;
                    _btnLogin.Text = _svc.HasDevice ? "重新登录新启年账号" : "登录新启年账号";
                    _btnLogin.Invalidate();
                    _lblStatus.Text = "还没完成登录，可以再点一次登录按钮";
                }
            };
            t.Start();
        }

        private void OpenWebSite()
        {
            try { Process.Start(new ProcessStartInfo(_svc.Config.Server.TrimEnd('/') + "/chat") { UseShellExecute = true }); }
            catch (Exception e) { _svc.Log("open web failed: " + e.Message); }
        }

        // ------------------------------------------------------------ 启动
        private async Task StartupAsync()
        {
            if (_startMinimized && _svc.HasDevice)
            {
                Hide();
                _svc.EnsureRun();
            }

            await EnsureWebView2Async();
            await InitWebAsync();

            if (_svc.HasDevice)
            {
                _svc.EnsureRun();
                bool ok = false;
                try { ok = await CheckLoggedInAsync(); } catch { }
                if (ok) ShowChat();
                else ShowLogin("登录状态已过期，请重新登录", "这台电脑已绑定账号，重新登录只是恢复客户端内的登录态。");
            }
            else
            {
                ShowLogin("未登录", null);
            }
        }

        /// <summary>系统没装 WebView2 运行时时，静默安装安装包里自带的安装器。</summary>
        private async Task EnsureWebView2Async()
        {
            try
            {
                string probe = CoreWebView2Environment.GetAvailableBrowserVersionString();
                if (!string.IsNullOrEmpty(probe)) return;
            }
            catch { }

            string boot = Path.Combine(_svc.RootDir, "wv2", "MicrosoftEdgeWebview2Setup.exe");
            if (!File.Exists(boot)) boot = Path.Combine(AppContext.BaseDirectory, "wv2", "MicrosoftEdgeWebview2Setup.exe");
            if (!File.Exists(boot))
            {
                _svc.Log("webview2 runtime missing and bootstrapper not found");
                MessageBox.Show("这台电脑缺少 Microsoft Edge WebView2 运行时，请在安装程序里修复安装。",
                    "新启年 AI", MessageBoxButtons.OK, MessageBoxIcon.Error);
                return;
            }
            try
            {
                _svc.Log("installing webview2 runtime from " + boot);
                var psi = new ProcessStartInfo(boot) { UseShellExecute = false, CreateNoWindow = true, Arguments = "/silent /install" };
                using var p = Process.Start(psi);
                if (p != null) await p.WaitForExitAsync();
            }
            catch (Exception e)
            {
                _svc.Log("webview2 install failed: " + e.Message);
            }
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

                // 聊天界面文档与静态资源从安装目录 ui 本地读取（零延迟），API/SSE/WS 仍直连主站
                cw.AddWebResourceRequestedFilter("https://ai.newera2625.top/chat*", CoreWebView2WebResourceContext.All);
                cw.AddWebResourceRequestedFilter("https://ai.newera2625.top/static/*", CoreWebView2WebResourceContext.All);
                cw.WebResourceRequested += OnWebResourceRequested;

                cw.NewWindowRequested += (s, e) =>
                {
                    try
                    {
                        if (!Uri.TryCreate(e.Uri, UriKind.Absolute, out var uri)) return;
                        e.Handled = true;
                        if (uri.Host.EndsWith("newera2625.top", StringComparison.OrdinalIgnoreCase)) _web.Source = uri;
                        else Process.Start(new ProcessStartInfo(uri.AbsoluteUri) { UseShellExecute = true });
                    }
                    catch { }
                };

                // 页面里点击本地电脑任务交付的文件卡片（“打开所在文件夹”）时：
                // 文件就在这台电脑上就直接用资源管理器打开它所在的文件夹；本机找不到就回复 ok=false，页面自动回退为云端下载
                cw.WebMessageReceived += (s, e) =>
                {
                    try
                    {
                        var raw = e.WebMessageAsJson;
                        var node = JsonNode.Parse(raw) as JsonObject;
                        var type = node != null ? (string)(node["type"] ?? "") : "";
                        if (type != "open-local-folder") return;
                        var path = node != null ? (string)(node["path"] ?? "") : "";
                        bool ok = false;
                        try
                        {
                            if (!string.IsNullOrEmpty(path))
                            {
                                if (System.IO.File.Exists(path))
                                {
                                    Process.Start(new ProcessStartInfo("explorer.exe", "/select,\"" + path + "\"") { UseShellExecute = false });
                                    ok = true;
                                }
                                else if (System.IO.Directory.Exists(path))
                                {
                                    Process.Start(new ProcessStartInfo("explorer.exe", "\"" + path + "\"") { UseShellExecute = false });
                                    ok = true;
                                }
                            }
                        }
                        catch { ok = false; }
                        var reply = new JsonObject
                        {
                            ["type"] = "local-folder-result",
                            ["path"] = path ?? "",
                            ["ok"] = ok,
                        };
                        cw.PostWebMessageAsJson(reply.ToJsonString());
                    }
                    catch (Exception ex) { _svc.Log("webmessage failed: " + ex.Message); }
                };
                cw.NavigationCompleted += (s, e) =>
                {
                    _svc.Log("webview navigation completed, success=" + e.IsSuccess + " status=" + e.WebErrorStatus);
                };

                if (_pendingCookie != null)
                {
                    await ApplyCookieAsync(_pendingCookie.Value);
                    _pendingCookie = null;
                    ShowChat();
                }
            }
            catch (Exception e)
            {
                _svc.Log("webview init failed: " + e);
                MessageBox.Show("聊天界面初始化失败：" + e.Message, "新启年 AI", MessageBoxButtons.OK, MessageBoxIcon.Error);
            }
        }

        private Task ApplyCookieAsync((string name, string value, string domain) ck)
        {
            if (_web?.CoreWebView2 == null) { _pendingCookie = ck; return Task.CompletedTask; }
            var cm = _web.CoreWebView2.CookieManager;
            foreach (var dom in new[] { ck.domain, "ai.newera2625.top" })
            {
                try
                {
                    var c = cm.CreateCookie(ck.name, ck.value, dom, "/");
                    c.IsHttpOnly = true;
                    c.IsSecure = true;
                    c.Expires = DateTime.Now.AddDays(30);
                    try { c.SameSite = CoreWebView2CookieSameSiteKind.Lax; } catch { }
                    cm.AddOrUpdateCookie(c);
                }
                catch (Exception e) { _svc.Log("set cookie failed for " + dom + ": " + e.Message); }
            }
            return Task.CompletedTask;
        }

        private void ShowLogin(string status, string desc)
        {
            try
            {
                if (IsDisposed) return;
                _loginHost.Visible = true;
                _loginHost.BringToFront();
                _web.Visible = false;
                _btnLogin.Enabled = true;
                _btnLogin.Text = _svc.HasDevice ? "重新登录新启年账号" : "登录新启年账号";
                _btnLogin.Invalidate();
                _lblStatus.ForeColor = Theme.Muted;
                _lblStatus.Text = string.IsNullOrEmpty(desc) ? (status ?? "未登录") : (status + "\r\n" + desc);
            }
            catch { }
        }

        private async void ShowChat()
        {
            try
            {
                if (IsDisposed) return;
                if (InvokeRequired) { BeginInvoke(new Action(ShowChat)); return; }
                if (_pendingCookie != null && _web?.CoreWebView2 != null)
                {
                    var ck = _pendingCookie.Value;
                    _pendingCookie = null;
                    await ApplyCookieAsync(ck);
                    await Task.Delay(200);
                }
                _loginHost.Visible = false;
                _web.Visible = true;
                string target = _svc.Config.Server.TrimEnd('/') + "/chat";
                if (_web.Source == null || _web.Source.AbsoluteUri.TrimEnd('/') != target)
                    _web.Source = new Uri(target);
            }
            catch { }
        }

        private void OnLoggedIn(string deviceId, string token, string name, string ticket)
        {
            try
            {
                if (InvokeRequired) { BeginInvoke(new Action(async () => await AfterLoginAsync(ticket))); return; }
                _ = AfterLoginAsync(ticket);
            }
            catch { }
        }

        private async Task AfterLoginAsync(string ticket)
        {
            _lblStatus.ForeColor = Theme.Ok;
            _lblStatus.Text = "登录成功，正在进入客户端…";
            if (!string.IsNullOrEmpty(ticket))
            {
                try
                {
                    var ck = await _svc.ExchangeSessionAsync(ticket);
                    await ApplyCookieAsync(ck);
                    await Task.Delay(200);
                    _svc.Log("login state handed over, cookie=" + ck.name);
                }
                catch (Exception e)
                {
                    _svc.Log("exchange session failed: " + e.Message);
                    MessageBox.Show("登录成功，但把登录态同步到客户端时失败：" + e.Message +
                        "\r\n\r\n可以点“重新登录”再走一遍。", "新启年 AI", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                }
            }
            _svc.EnsureRun();
            ShowChat();
        }

        // ------------------------------------------------------------ 托盘
        private void BuildTray()
        {
            _menu = new ContextMenuStrip();
            _menu.Items.Add("打开主界面", null, (s, e) => ShowMain());
            _menu.Items.Add("重新登录", null, (s, e) => { ShowMain(); ShowLogin("未登录", null); });
            _menu.Items.Add("重新加载界面", null, (s, e) => { try { _web?.Reload(); } catch { } });
            _menu.Items.Add(new ToolStripSeparator());
            _menu.Items.Add("退出", null, (s, e) => ExitApp());
            _tray = new NotifyIcon { Text = "新启年 AI", ContextMenuStrip = _menu, Visible = true };
            try { _tray.Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { _tray.Icon = SystemIcons.Application; }
            _tray.DoubleClick += (s, e) => ShowMain();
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
                if (path == "/chat" || path == "/chat/") rel = "index.html";
                else if (path.StartsWith("/static/", StringComparison.Ordinal)) rel = Uri.UnescapeDataString(path.Substring("/static/".Length));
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
            var jo = JsonNode.Parse(await resp.Content.ReadAsStringAsync()) as JsonObject;
            return jo?["logged_in"]?.GetValue<bool>() == true;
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
                    if (_loginPending && state == ConnState.Error)
                    {
                        _lblStatus.ForeColor = Theme.Err;
                        _lblStatus.Text = detail;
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
            try { _svc.StopAll(); } catch { }
            try { _tray.Visible = false; _tray.Dispose(); } catch { }
            Application.Exit();
        }

        protected override void OnFormClosed(FormClosedEventArgs e)
        {
            try { _svc.Dispose(); } catch { }
            try { _web?.Dispose(); } catch { }
            base.OnFormClosed(e);
        }
    }
}
