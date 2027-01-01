using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.IO.Compression;
using System.Reflection;
using System.Text;
using Microsoft.Win32;

namespace NewEraSetup
{
    internal static class STheme
    {
        public static readonly Color Blue = Color.FromArgb(0x25, 0x63, 0xEB);
        public static readonly Color BlueDark = Color.FromArgb(0x1D, 0x4E, 0xD8);
        public static readonly Color BlueLight = Color.FromArgb(0xEF, 0xF6, 0xFF);
        public static readonly Color Text = Color.FromArgb(0x0F, 0x17, 0x2A);
        public static readonly Color Muted = Color.FromArgb(0x64, 0x74, 0x8B);
        public static readonly Color Line = Color.FromArgb(0xE2, 0xE8, 0xF0);
        public static readonly Color Ok = Color.FromArgb(0x16, 0xA3, 0x4A);
        public static readonly Color Err = Color.FromArgb(0xDC, 0x26, 0x26);

        public static Font Font(float size, bool bold = false)
        {
            return new Font("Microsoft YaHei UI", size, bold ? FontStyle.Bold : FontStyle.Regular, GraphicsUnit.Point);
        }
        public static GraphicsPath RoundRect(RectangleF r, float radius)
        {
            var path = new GraphicsPath();
            float d = radius * 2;
            path.AddArc(r.X, r.Y, d, d, 180, 90);
            path.AddArc(r.Right - d, r.Y, d, d, 270, 90);
            path.AddArc(r.Right - d, r.Bottom - d, d, d, 0, 90);
            path.AddArc(r.X, r.Bottom - d, d, d, 90, 90);
            path.CloseFigure();
            return path;
        }
    }

    internal class SButton : Control
    {
        public bool Primary { get; set; } = true;
        public bool Busy { get; set; }
        private bool _hover, _down;
        public SButton()
        {
            SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.OptimizedDoubleBuffer | ControlStyles.UserPaint | ControlStyles.ResizeRedraw | ControlStyles.SupportsTransparentBackColor, true);
            BackColor = Color.Transparent;
            Cursor = Cursors.Hand;
            Font = STheme.Font(10.5f, true);
        }
        protected override void OnMouseEnter(EventArgs e) { _hover = true; Invalidate(); base.OnMouseEnter(e); }
        protected override void OnMouseLeave(EventArgs e) { _hover = false; _down = false; Invalidate(); base.OnMouseLeave(e); }
        protected override void OnMouseDown(MouseEventArgs e) { _down = true; Invalidate(); base.OnMouseDown(e); }
        protected override void OnMouseUp(MouseEventArgs e) { _down = false; Invalidate(); base.OnMouseUp(e); }
        protected override void OnEnabledChanged(EventArgs e) { Invalidate(); base.OnEnabledChanged(e); }
        protected override void OnPaint(PaintEventArgs e)
        {
            var g = e.Graphics;
            g.SmoothingMode = SmoothingMode.AntiAlias;
            var r = new RectangleF(0.5f, 0.5f, Width - 1f, Height - 1f);
            using var path = STheme.RoundRect(r, 8f);
            Color fill, border, fore;
            if (!Enabled || Busy)
            {
                fill = Primary ? Color.FromArgb(0x93, 0xB4, 0xF5) : Color.White;
                border = Primary ? fill : STheme.Line;
                fore = Primary ? Color.White : Color.FromArgb(0x94, 0xA3, 0xB8);
            }
            else if (Primary)
            {
                fill = _down ? Color.FromArgb(0x1E, 0x40, 0xAF) : (_hover ? STheme.BlueDark : STheme.Blue);
                border = fill; fore = Color.White;
            }
            else
            {
                fill = _down ? Color.FromArgb(0xDB, 0xE8, 0xFE) : (_hover ? STheme.BlueLight : Color.White);
                border = STheme.Blue; fore = STheme.Blue;
            }
            using (var b = new SolidBrush(fill)) g.FillPath(b, path);
            using (var p = new Pen(border, 1f)) g.DrawPath(p, path);
            TextRenderer.DrawText(g, Text ?? "", Font, new Rectangle(0, 0, Width, Height), fore,
                TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter | TextFormatFlags.EndEllipsis | TextFormatFlags.NoPrefix);
        }
    }

    internal class SProgress : Control
    {
        public int Value { get; set; }
        public SProgress()
        {
            SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.OptimizedDoubleBuffer | ControlStyles.UserPaint | ControlStyles.ResizeRedraw, true);
            BackColor = Color.FromArgb(0xE2, 0xE8, 0xF0);
            Height = 8;
        }
        protected override void OnPaint(PaintEventArgs e)
        {
            var g = e.Graphics;
            g.SmoothingMode = SmoothingMode.AntiAlias;
            using (var bg = new SolidBrush(Color.FromArgb(0xE2, 0xE8, 0xF0))) g.FillPath(bg, STheme.RoundRect(new RectangleF(0, 0, Width, Height), 4f));
            int w = (int)(Width * Math.Max(0, Math.Min(100, Value)) / 100.0);
            if (w > 0)
            {
                using var fg = new SolidBrush(STheme.Blue);
                using var clip = STheme.RoundRect(new RectangleF(0, 0, Math.Max(w, 8), Height), 4f);
                g.SetClip(clip);
                g.FillRectangle(fg, 0, 0, w, Height);
                g.ResetClip();
            }
        }
    }

    public class SetupForm : Form
    {
        private TextBox _txtPath;
        private SButton _btnBrowse, _btnCancel, _btnMain;
        private CheckBox _cbDesktop, _cbStart, _cbAuto;
        private SProgress _prog;
        private Label _lblHeading, _lblDesc, _lblStatus, _lblPercent;
        private Panel _progPanel;
        private bool _installing, _installed;
        private string _installDir = "";
        private bool _allowClose;

        public SetupForm()
        {
            Text = "新启年 AI 本地电脑客户端 · 安装程序";
            ClientSize = new Size(680, 520);
            FormBorderStyle = FormBorderStyle.FixedSingle;
            MaximizeBox = false;
            StartPosition = FormStartPosition.CenterScreen;
            BackColor = Color.White;
            Font = STheme.Font(9f);
            DoubleBuffered = true;
            try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }
            BuildUi();
            FormClosing += (s, e) => { if (_installing) e.Cancel = true; };
        }

        private void BuildUi()
        {
            var logo = new PictureBox { Location = new Point(32, 26), Size = new Size(44, 44), SizeMode = PictureBoxSizeMode.Zoom, BackColor = Color.White };
            try
            {
                using var st = Assembly.GetExecutingAssembly().GetManifestResourceStream("logo.png");
                if (st != null) logo.Image = Image.FromStream(st);
            }
            catch { }
            Controls.Add(logo);
            Controls.Add(new Label { Text = "新启年 AI", Font = STheme.Font(13f, true), ForeColor = STheme.Text, Location = new Point(88, 24), AutoSize = true });
            Controls.Add(new Label { Text = "本地电脑客户端 · 安装程序 v1.0.0", Font = STheme.Font(8.5f), ForeColor = STheme.Muted, Location = new Point(89, 52), AutoSize = true });
            var line = new Panel { Location = new Point(32, 88), Size = new Size(616, 1), BackColor = STheme.Line };
            Controls.Add(line);

            _lblHeading = new Label { Text = "安装本地电脑客户端", Font = STheme.Font(16f, true), ForeColor = STheme.Text, Location = new Point(32, 106), AutoSize = true };
            Controls.Add(_lblHeading);
            _lblDesc = new Label
            {
                Text = "把 AI 客户端安装到这台 Windows 电脑，安装过程会自动部署 Python 运行环境、浏览器与桌面控制组件、Git Bash 环境，\n并创建快捷方式。安装完成后登录一次，这台电脑就会出现在新启年 AI 的「本地电脑」列表里。",
                Font = STheme.Font(9f), ForeColor = STheme.Muted, Location = new Point(32, 144), Size = new Size(616, 44)
            };
            Controls.Add(_lblDesc);

            // ---------------- 选项区
            Controls.Add(new Label { Text = "安装位置", Font = STheme.Font(9.5f, true), ForeColor = STheme.Text, Location = new Point(32, 206), AutoSize = true });
            string defPath = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs", "NewEraAI");
            _txtPath = new TextBox
            {
                Text = defPath, Font = STheme.Font(9.5f), Location = new Point(32, 232), Size = new Size(512, 32),
                BorderStyle = BorderStyle.FixedSingle, BackColor = Color.White, ForeColor = STheme.Text
            };
            Controls.Add(_txtPath);
            _btnBrowse = new SButton { Text = "浏览…", Primary = false, Location = new Point(556, 230), Size = new Size(92, 34), Font = STheme.Font(9.5f, false) };
            _btnBrowse.Click += (s, e) => BrowsePath();
            Controls.Add(_btnBrowse);

            _cbDesktop = new CheckBox { Text = "创建桌面快捷方式", Font = STheme.Font(9.5f), ForeColor = STheme.Text, Location = new Point(32, 286), AutoSize = true, Checked = true, BackColor = Color.White };
            _cbStart = new CheckBox { Text = "创建开始菜单快捷方式", Font = STheme.Font(9.5f), ForeColor = STheme.Text, Location = new Point(236, 286), AutoSize = true, Checked = true, BackColor = Color.White };
            _cbAuto = new CheckBox { Text = "开机自动启动，启动后最小化到系统托盘", Font = STheme.Font(9.5f), ForeColor = STheme.Text, Location = new Point(32, 316), AutoSize = true, Checked = true, BackColor = Color.White };
            Controls.Add(_cbDesktop); Controls.Add(_cbStart); Controls.Add(_cbAuto);

            var infoCard = new Panel { Location = new Point(32, 358), Size = new Size(616, 62), BackColor = Color.White };
            infoCard.Paint += (s, e) =>
            {
                var g = e.Graphics;
                g.SmoothingMode = SmoothingMode.AntiAlias;
                using var path = STheme.RoundRect(new RectangleF(0.5f, 0.5f, infoCard.Width - 1f, infoCard.Height - 1f), 8f);
                using var b = new SolidBrush(Color.FromArgb(0xF8, 0xFA, 0xFC));
                g.FillPath(b, path);
                using var p = new Pen(STheme.Line, 1f);
                g.DrawPath(p, path);
            };
            infoCard.Controls.Add(new Label { Text = "安装内容", Font = STheme.Font(8.5f, true), ForeColor = STheme.Text, Location = new Point(16, 10), AutoSize = true });
            infoCard.Controls.Add(new Label
            {
                Text = "客户端主程序 · Python 3.12 运行环境 · Playwright（使用系统 Microsoft Edge）· 桌面控制组件 · Git Bash 环境 · 本地工具服务",
                Font = STheme.Font(8.5f), ForeColor = STheme.Muted, Location = new Point(16, 32), Size = new Size(584, 20), AutoEllipsis = true
            });
            Controls.Add(infoCard);

            // ---------------- 进度区（初始隐藏）
            _progPanel = new Panel { Location = new Point(32, 380), Size = new Size(616, 76), Visible = false, BackColor = Color.White };
            _prog = new SProgress { Location = new Point(0, 6), Size = new Size(528, 10), Value = 0 };
            _lblPercent = new Label { Text = "0%", Font = STheme.Font(10f, true), ForeColor = STheme.Blue, Location = new Point(538, 0), Size = new Size(78, 22), TextAlign = ContentAlignment.MiddleRight };
            _lblStatus = new Label { Text = "正在准备安装…", Font = STheme.Font(9f), ForeColor = STheme.Muted, Location = new Point(0, 30), Size = new Size(616, 24) };
            _progPanel.Controls.Add(_prog); _progPanel.Controls.Add(_lblPercent); _progPanel.Controls.Add(_lblStatus);
            Controls.Add(_progPanel);

            // ---------------- 底部按钮
            _btnCancel = new SButton { Text = "取消", Primary = false, Location = new Point(340, 446), Size = new Size(120, 46) };
            _btnCancel.Click += (s, e) => Close();
            Controls.Add(_btnCancel);
            _btnMain = new SButton { Text = "安装", Primary = true, Location = new Point(476, 446), Size = new Size(172, 46) };
            _btnMain.Click += (s, e) => OnMainClick();
            Controls.Add(_btnMain);

            Controls.Add(new Label { Text = "安装到当前用户目录，无需管理员权限。", Font = STheme.Font(8f), ForeColor = Color.FromArgb(0x94, 0xA3, 0xB8), Location = new Point(32, 470), AutoSize = true });
        }

        private void BrowsePath()
        {
            using var dlg = new FolderBrowserDialog { Description = "选择新启年 AI 本地电脑客户端的安装位置", UseDescriptionForTitle = true, ShowNewFolderButton = true };
            string cur = _txtPath.Text.Trim();
            if (Directory.Exists(cur)) dlg.SelectedPath = cur;
            else
            {
                try
                {
                    string parent = Path.GetDirectoryName(cur);
                    if (!string.IsNullOrEmpty(parent) && Directory.Exists(parent)) dlg.SelectedPath = parent;
                }
                catch { }
            }
            if (dlg.ShowDialog(this) == DialogResult.OK && !string.IsNullOrWhiteSpace(dlg.SelectedPath))
            {
                string sel = dlg.SelectedPath.TrimEnd('\\');
                if (string.Equals(Path.GetFileName(sel), "NewEraAI", StringComparison.OrdinalIgnoreCase))
                    _txtPath.Text = sel;
                else
                    _txtPath.Text = Path.Combine(sel, "NewEraAI");
            }
        }

        private void OnMainClick()
        {
            if (_installing) return;
            if (_installed)
            {
                LaunchClient();
                return;
            }
            string dir = (_txtPath.Text ?? "").Trim().Trim('"');
            if (string.IsNullOrWhiteSpace(dir) || dir.Length < 4 || !Path.IsPathRooted(dir))
            {
                MessageBox.Show(this, "请选择一个有效的安装位置（例如 D:\\Apps\\NewEraAI）。", "新启年 AI 安装程序", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return;
            }
            try { dir = Path.GetFullPath(dir); } catch { MessageBox.Show(this, "安装路径格式不正确。", "新启年 AI 安装程序", MessageBoxButtons.OK, MessageBoxIcon.Warning); return; }
            _installDir = dir;
            StartInstall();
        }

        private void SetInstallingUi(bool on)
        {
            _installing = on;
            _progPanel.Visible = on && !_installed;
            SetOptsVisible(false);
        }
        private void SetOptsVisible(bool vis)
        {
            foreach (Control c in Controls)
            {
                if (c is Label l && l.Left == 32 && l.Top == 206) l.Visible = vis;
            }
            _txtPath.Visible = vis; _btnBrowse.Visible = vis;
            _cbDesktop.Visible = vis; _cbStart.Visible = vis; _cbAuto.Visible = vis;
        }

        private void StartInstall()
        {
            _installing = true;
            foreach (Control c in Controls) if (!(c is Label lb && (lb.Top == 470))) c.Enabled = false;
            SetOptsVisible(false);
            // 隐藏选项卡片（infoCard 是 358 位置的 Panel）
            foreach (Control c in Controls) if (c is Panel p && p.Location == new Point(32, 358)) p.Visible = false;
            _progPanel.Visible = true;
            _lblHeading.Text = "正在安装…";
            _lblDesc.Text = "正在把运行环境和客户端程序安装到：" + _installDir;
            _btnMain.Text = "正在安装…";
            _btnMain.Enabled = false;
            _btnMain.Busy = true;
            _btnCancel.Enabled = false;
            bool wantDesktop = _cbDesktop.Checked, wantStart = _cbStart.Checked, wantAuto = _cbAuto.Checked;

            var progress = new Progress<(int pct, string stage)>(t =>
            {
                _prog.Value = t.pct; _prog.Invalidate();
                _lblPercent.Text = t.pct + "%";
                _lblStatus.Text = t.stage;
            });
            Task.Run(() =>
            {
                try
                {
                    DoInstall(_installDir, wantDesktop, wantStart, wantAuto, progress);
                    BeginInvoke(new Action(() => FinishInstall(true, null)));
                }
                catch (Exception ex)
                {
                    BeginInvoke(new Action(() => FinishInstall(false, ex)));
                }
            });
        }

        private void DoInstall(string dir, bool desktop, bool start, bool auto, IProgress<(int, string)> progress)
        {
            Directory.CreateDirectory(dir);
            try
            {
                var kp = new ProcessStartInfo("taskkill", "/F /IM NewEraAI.exe /T")
                { CreateNoWindow = true, UseShellExecute = false, RedirectStandardOutput = true, RedirectStandardError = true };
                using var kproc = Process.Start(kp);
                try { kproc?.WaitForExit(3000); } catch { }
            }
            catch { }
            try { System.Threading.Thread.Sleep(300); } catch { }
            progress.Report((0, "正在准备安装包…"));
            string tmpZip = Path.Combine(Path.GetTempPath(), "newera_ai_payload_" + Process.GetCurrentProcess().Id + ".zip");
            var asm = Assembly.GetExecutingAssembly();
            using (var res = asm.GetManifestResourceStream("payload.zip"))
            {
                if (res == null) throw new Exception("安装包数据缺失，请重新下载安装程序");
                using (var fs = new FileStream(tmpZip, FileMode.Create, FileAccess.Write, FileShare.None))
                {
                    var buf = new byte[1024 * 1024];
                    int n, lastPct = -1;
                    long copied = 0, totalRes = res.Length;
                    while ((n = res.Read(buf, 0, buf.Length)) > 0)
                    {
                        fs.Write(buf, 0, n); copied += n;
                        int pct = totalRes > 0 ? (int)(copied * 6 / totalRes) : 0;
                        if (pct != lastPct) { lastPct = pct; progress.Report((Math.Min(pct, 6), "正在读取安装数据… " + (copied / 1048576) + " MB")); }
                    }
                }
            }
            try
            {
                progress.Report((8, "正在部署客户端与运行环境…"));
                using var zip = ZipFile.OpenRead(tmpZip);
                long total = 0;
                foreach (var e in zip.Entries) total += Math.Max(0, e.Length);
                // 先解压 app 目录里的主程序，其余按顺序
                var entries = new List<ZipArchiveEntry>(zip.Entries);
                entries.Sort((a, b) =>
                {
                    int Rank(string s) => s.StartsWith("app/", StringComparison.OrdinalIgnoreCase) ? 0 : s.StartsWith("worker/", StringComparison.OrdinalIgnoreCase) ? 1 : s.StartsWith("python/", StringComparison.OrdinalIgnoreCase) ? 2 : 3;
                    return Rank(a.FullName).CompareTo(Rank(b.FullName));
                });
                long done = 0; int lastP = -1;
                string fullDir = Path.GetFullPath(dir) + Path.DirectorySeparatorChar;
                foreach (var e in entries)
                {
                    string rel = e.FullName.Replace('/', Path.DirectorySeparatorChar);
                    string dest = Path.GetFullPath(Path.Combine(dir, rel));
                    if (!dest.StartsWith(fullDir, StringComparison.OrdinalIgnoreCase)) continue;
                    if (string.IsNullOrEmpty(e.Name))
                    {
                        Directory.CreateDirectory(dest);
                        continue;
                    }
                    Directory.CreateDirectory(Path.GetDirectoryName(dest));
                    using (var src = e.Open())
                    using (var dst = new FileStream(dest, FileMode.Create, FileAccess.Write, FileShare.None))
                    {
                        var buf = new byte[1024 * 1024];
                        int n;
                        while ((n = src.Read(buf, 0, buf.Length)) > 0) dst.Write(buf, 0, n);
                    }
                    try { File.SetLastWriteTime(dest, e.LastWriteTime.DateTime); } catch { }
                    done += Math.Max(0, e.Length);
                    int pct = 8 + (total > 0 ? (int)(done * 82 / total) : 82);
                    if (pct >= lastP + 2 || pct >= 90)
                    {
                        lastP = pct;
                        string stage = rel.StartsWith("python") ? "正在部署 Python 运行环境与浏览器组件…"
                            : rel.StartsWith("git") ? "正在部署 Git Bash 环境…"
                            : rel.StartsWith("app") ? "正在安装客户端主程序…" : "正在部署本地工具服务…";
                        progress.Report((Math.Min(pct, 90), stage));
                    }
                }
            }
            finally
            {
                try { File.Delete(tmpZip); } catch { }
            }

            // 系统没有内置浏览器内核（WebView2）时，用安装包自带的安装器静默装上，不依赖用户手动装
            progress.Report((91, "正在检查浏览器内核…"));
            try
            {
                if (!WebView2Present())
                {
                    string boot = Path.Combine(dir, "wv2", "MicrosoftEdgeWebview2Setup.exe");
                    if (File.Exists(boot))
                    {
                        progress.Report((91, "正在安装浏览器内核…"));
                        var psi = new ProcessStartInfo(boot) { UseShellExecute = false, CreateNoWindow = true, Arguments = "/silent /install" };
                        using var bp = Process.Start(psi);
                        try { bp?.WaitForExit(240000); } catch { }
                    }
                }
            }
            catch { }

            progress.Report((92, "正在创建快捷方式…"));
            string appDir = Path.Combine(dir, "app");
            string exe = Path.Combine(appDir, "NewEraAI.exe");
            if (!File.Exists(exe)) throw new Exception("客户端主程序解压失败：" + exe);
            if (desktop) CreateShortcut(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), "新启年 AI 本地电脑.lnk"), exe, appDir, "新启年 AI 本地电脑客户端");
            if (start)
            {
                string programs = Environment.GetFolderPath(Environment.SpecialFolder.Programs);
                CreateShortcut(Path.Combine(programs, "新启年 AI 本地电脑.lnk"), exe, appDir, "新启年 AI 本地电脑客户端");
                try
                {
                    string folder = Path.Combine(programs, "新启年 AI");
                    Directory.CreateDirectory(folder);
                    CreateShortcut(Path.Combine(folder, "新启年 AI 本地电脑.lnk"), exe, appDir, "新启年 AI 本地电脑客户端");
                }
                catch { }
            }

            progress.Report((95, "正在设置开机自启动…"));
            try
            {
                using var run = Registry.CurrentUser.OpenSubKey(@"Software\Microsoft\Windows\CurrentVersion\Run", true) ?? Registry.CurrentUser.CreateSubKey(@"Software\Microsoft\Windows\CurrentVersion\Run");
                if (auto) run.SetValue("NewEraAI", "\"" + exe + "\" --minimized");
                else run.DeleteValue("NewEraAI", false);
            }
            catch { }
            try
            {
                using var un = Registry.CurrentUser.CreateSubKey(@"Software\Microsoft\Windows\CurrentVersion\Uninstall\NewEraAI");
                un.SetValue("DisplayName", "新启年 AI 本地电脑客户端");
                un.SetValue("DisplayVersion", "2.1.0");
                un.SetValue("Publisher", "新启年工作室");
                un.SetValue("DisplayIcon", exe + ",0");
                un.SetValue("InstallLocation", dir);
                un.SetValue("NoModify", 1, RegistryValueKind.DWord);
                un.SetValue("NoRepair", 1, RegistryValueKind.DWord);
                un.SetValue("UninstallString", "cmd.exe /c \"rmdir /s /q \"" + dir + "\" & reg delete HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\NewEraAI /f & reg delete HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run /v NewEraAI /f & del \"%USERPROFILE%\\Desktop\\新启年 AI 本地电脑.lnk\"\"");
            }
            catch { }
            progress.Report((100, "安装完成"));
            System.Threading.Thread.Sleep(250);
        }

        private static bool WebView2Present()
        {
            try
            {
                foreach (var root in new[]
                {
                    Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86), "Microsoft", "EdgeWebView", "Application"),
                    Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), "Microsoft", "EdgeWebView", "Application")
                })
                {
                    if (!Directory.Exists(root)) continue;
                    foreach (var d in Directory.GetDirectories(root))
                    {
                        if (File.Exists(Path.Combine(d, "msedgewebview2.exe"))) return true;
                    }
                }
            }
            catch { }
            return false;
        }

        private static void CreateShortcut(string lnkPath, string target, string workDir, string desc)
        {
            Type t = Type.GetTypeFromProgID("WScript.Shell");
            if (t == null) throw new Exception("系统缺少 WScript.Shell，无法创建快捷方式");
            dynamic shell = Activator.CreateInstance(t);
            dynamic sc = shell.CreateShortcut(lnkPath);
            sc.TargetPath = target;
            sc.WorkingDirectory = workDir;
            sc.IconLocation = target + ",0";
            sc.Description = desc;
            sc.Save();
        }

        private void FinishInstall(bool ok, Exception err)
        {
            _installing = false;
            _btnCancel.Enabled = true;
            if (!ok)
            {
                _progPanel.Visible = false;
                _lblHeading.Text = "安装失败";
                _lblDesc.Text = "安装没有完成，请检查安装位置是否可写后重试。";
                _btnMain.Text = "重试";
                _btnMain.Enabled = true;
                _btnMain.Busy = false;
                try { File.AppendAllText(Path.Combine(Path.GetTempPath(), "newera_setup_error.log"), DateTime.Now + " " + err + "\r\n"); } catch { }
                MessageBox.Show(this, "安装失败：" + (err != null ? err.Message : "未知错误"), "新启年 AI 安装程序", MessageBoxButtons.OK, MessageBoxIcon.Error);
                // 恢复可编辑
                foreach (Control c in Controls) c.Enabled = true;
                SetOptsVisible(true);
                foreach (Control c in Controls) if (c is Panel p && p.Location == new Point(32, 358)) p.Visible = true;
                return;
            }
            _installed = true;
            _progPanel.Visible = false;
            _prog.Value = 100;
            _lblHeading.Text = "安装完成";
            _lblDesc.Text = "新启年 AI 本地电脑客户端已安装到：\r\n" + _installDir + "\r\n点击「安装完成」立即启动客户端并登录。";
            _lblDesc.Height = 64;
            _btnMain.Text = "安装完成";
            _btnMain.Enabled = true;
            _btnMain.Busy = false;
            _btnMain.Primary = true;
            _btnMain.Focus();
        }

        private void LaunchClient()
        {
            try
            {
                string exe = Path.Combine(_installDir, "app", "NewEraAI.exe");
                if (File.Exists(exe))
                {
                    Process.Start(new ProcessStartInfo(exe) { WorkingDirectory = Path.GetDirectoryName(exe), UseShellExecute = true });
                }
                else
                {
                    MessageBox.Show(this, "没有找到客户端主程序：" + exe, "新启年 AI 安装程序", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                }
            }
            catch (Exception ex)
            {
                MessageBox.Show(this, "启动客户端失败：" + ex.Message + "\r\n请从桌面快捷方式手动启动。", "新启年 AI 安装程序", MessageBoxButtons.OK, MessageBoxIcon.Warning);
            }
            _allowClose = true;
            Close();
        }
    }
}
