using System.Diagnostics;
using System.Net;
using System.Net.Http;
using System.Net.Sockets;
using System.Net.WebSockets;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace NewEraAI
{
    public class AppConfig
    {
        public string Server { get; set; } = "https://ai.newera2625.top";
        public string DeviceToken { get; set; } = "";
        public string DeviceId { get; set; } = "";
        public string DeviceName { get; set; } = "";

        public static string DataDir
        {
            get
            {
                string d = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData), "NewEraAI");
                Directory.CreateDirectory(d);
                return d;
            }
        }
        public static string ConfigPath => Path.Combine(DataDir, "config.json");
        public static string AgentRoot
        {
            get
            {
                string d = "C:\\NewEraAI";
                try
                {
                    Directory.CreateDirectory(d);
                    return d;
                }
                catch
                {
                    string fb = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "NewEraAI");
                    try { Directory.CreateDirectory(fb); } catch { }
                    return fb;
                }
            }
        }
        public static string LogDir { get { string d = Path.Combine(DataDir, "logs"); Directory.CreateDirectory(d); return d; } }

        public static AppConfig Load()
        {
            try
            {
                if (File.Exists(ConfigPath))
                {
                    var c = JsonSerializer.Deserialize<AppConfig>(File.ReadAllText(ConfigPath, Encoding.UTF8));
                    if (c != null)
                    {
                        if (string.IsNullOrWhiteSpace(c.Server)) c.Server = "https://ai.newera2625.top";
                        c.Server = c.Server.TrimEnd('/');
                        return c;
                    }
                }
            }
            catch { }
            return new AppConfig();
        }

        public void Save()
        {
            try { File.WriteAllText(ConfigPath, JsonSerializer.Serialize(this, new JsonSerializerOptions { WriteIndented = true }), Encoding.UTF8); }
            catch { }
        }
    }

    public enum ConnState { Idle, LoggingIn, Connecting, Connected, Reconnecting, TokenInvalid, Error }

    public class AgentService : IDisposable
    {
        public static readonly HttpClient Http = new HttpClient { Timeout = TimeSpan.FromSeconds(30) };
        private static readonly HttpClient WorkerHttp = new HttpClient { Timeout = Timeout.InfiniteTimeSpan };
        public AppConfig Config { get; private set; }
        public string PcName { get; private set; }
        public string BaseDir { get; private set; }
        public string RootDir { get; private set; }
        public string UiDir => Path.Combine(RootDir, "ui");
        public string WorkerLogPath => Path.Combine(AppConfig.LogDir, "worker.log");
        public string ClientLogPath => Path.Combine(AppConfig.LogDir, "client.log");

        public event Action<ConnState, string, string> StatusChanged; // state, title, detail

        private Process _worker;
        private int _workerPort;
        private readonly object _workerLock = new object();
        private CancellationTokenSource _loginCts;
        private CancellationTokenSource _runCts;
        private HttpListener _cbListener;
        private bool _disposed;
        private readonly SemaphoreSlim _logLock = new SemaphoreSlim(1, 1);

        public AgentService()
        {
            Config = AppConfig.Load();
            PcName = Environment.MachineName;
            BaseDir = AppContext.BaseDirectory.TrimEnd('\\', '/');
            string parent = Path.GetDirectoryName(BaseDir);
            RootDir = (parent != null && Directory.Exists(Path.Combine(parent, "python"))) ? parent : BaseDir;
            if (!Directory.Exists(UiDir) && Directory.Exists(Path.Combine(BaseDir, "ui"))) RootDir = BaseDir;
        }

        public void Log(string line)
        {
            try
            {
                string msg = "[" + DateTime.Now.ToString("HH:mm:ss") + "] " + line + "\r\n";
                File.AppendAllText(ClientLogPath, msg, Encoding.UTF8);
            }
            catch { }
        }

        private void Emit(ConnState s, string title, string detail)
        {
            try { StatusChanged?.Invoke(s, title, detail); } catch { }
        }

        // ------------------------------------------------------------ 云端地址
        private string Api(string path) => Config.Server.TrimEnd('/') + path;
        private string WsUrl(string token)
        {
            string b = Config.Server.TrimEnd('/');
            if (b.StartsWith("https://", StringComparison.OrdinalIgnoreCase)) b = "wss://" + b.Substring(8);
            else if (b.StartsWith("http://", StringComparison.OrdinalIgnoreCase)) b = "ws://" + b.Substring(7);
            return b + "/api/local/agent/ws?token=" + Uri.EscapeDataString(token);
        }

        // ------------------------------------------------------------ 登录流程（默认浏览器 + 本地回调 + 登录态交接）
        public event Action<string, string, string, string> LoggedIn; // deviceId, token, name, ticket

        public void StartLogin()
        {
            CancelLogin();
            _loginCts = new CancellationTokenSource();
            var ct = _loginCts.Token;
            Emit(ConnState.LoggingIn, "等待浏览器登录…", "已用默认浏览器打开新启年登录页，完成登录后这里会自动继续");
            Task.Run(async () =>
            {
                try { await LoginFlowAsync(ct); }
                catch (OperationCanceledException) { }
                catch (Exception e)
                {
                    Log("login error: " + e);
                    string msg = e.Message ?? "未知错误";
                    Emit(ConnState.Error, "登录失败", msg.Length > 90 ? msg.Substring(0, 90) : msg);
                }
            });
        }

        private void CancelLogin()
        {
            try { _loginCts?.Cancel(); } catch { }
            try { _cbListener?.Stop(); _cbListener?.Close(); } catch { }
            _cbListener = null;
        }

        public void CancelRun()
        {
            try { _runCts?.Cancel(); } catch { }
            _runCts = null;
        }

        private static int FreePort()
        {
            var l = new TcpListener(IPAddress.Loopback, 0);
            l.Start();
            int p = ((IPEndPoint)l.LocalEndpoint).Port;
            l.Stop();
            return p;
        }

        private void OnLoggedIn(string id, string token, string name, string ticket)
        {
            Config.DeviceId = id;
            Config.DeviceToken = token;
            Config.DeviceName = name;
            Config.Save();
            Log("login ok device=" + id + " name=" + name + " ticket=" + (string.IsNullOrEmpty(ticket) ? "none" : "yes"));
            Emit(ConnState.Connecting, "登录成功，正在进入客户端…", "设备「" + name + "」已绑定到当前账号");
            try { LoggedIn?.Invoke(id, token, name, ticket); } catch { }
        }

        private async System.Threading.Tasks.Task LoginFlowAsync(CancellationToken ct)
        {
            int cbPort = FreePort();
            var listener = new HttpListener();
            listener.Prefixes.Add("http://127.0.0.1:" + cbPort + "/");
            try { listener.Start(); }
            catch (Exception e)
            {
                // 端口占用或权限不足时不阻断登录：仍走轮询兜底
                Log("callback listener failed: " + e.Message);
                listener = null;
            }
            _cbListener = listener;

            var cbResult = new TaskCompletionSource<(string id, string token, string name, string ticket)>(TaskCreationOptions.RunContinuationsAsynchronously);
            if (listener != null)
            {
                var lsn = listener;
                _ = Task.Run(async () =>
                {
                    while (lsn.IsListening && !ct.IsCancellationRequested)
                    {
                        HttpListenerContext ctx;
                        try { ctx = await lsn.GetContextAsync(); }
                        catch { break; }
                        try
                        {
                            var q = ctx.Request.QueryString;
                            string id = q["device_id"] ?? "";
                            string token = q["token"] ?? "";
                            string name = q["name"] ?? PcName;
                            string ticket = q["ticket"] ?? "";
                            bool ok = !string.IsNullOrEmpty(token) && !string.IsNullOrEmpty(id);
                            byte[] body = Encoding.UTF8.GetBytes(CallbackHtml(ok, name));
                            ctx.Response.StatusCode = 200;
                            ctx.Response.ContentType = "text/html; charset=utf-8";
                            ctx.Response.ContentLength64 = body.Length;
                            await ctx.Response.OutputStream.WriteAsync(body, 0, body.Length);
                            ctx.Response.OutputStream.Close();
                            if (ok) cbResult.TrySetResult((id, token, name, ticket));
                        }
                        catch { }
                    }
                }, ct);
            }

            var reqObj = new JsonObject { ["name"] = PcName, ["port"] = cbPort, ["state"] = "ready" };
            var resp = await PostJsonAsync(Api("/api/local/code"), reqObj, ct);
            string code = resp?["code"]?.GetValue<string>() ?? "";
            string deviceCode = resp?["device_code"]?.GetValue<string>() ?? "";
            string url = resp?["url"]?.GetValue<string>() ?? "";
            if (string.IsNullOrEmpty(code) || string.IsNullOrEmpty(url))
                throw new Exception("服务器没有返回登录地址，请稍后重试");

            if (!OpenBrowser(url))
                throw new Exception("无法打开默认浏览器，请手动访问：" + url);
            Log("login url: " + url + " cbPort=" + cbPort);

            using var linked = CancellationTokenSource.CreateLinkedTokenSource(ct);
            linked.CancelAfter(TimeSpan.FromMinutes(10));
            var pollTask = PollCodeAsync(deviceCode, linked.Token);
            var done = await Task.WhenAny(cbResult.Task, pollTask);
            if (linked.IsCancellationRequested && !ct.IsCancellationRequested && !cbResult.Task.IsCompleted)
            {
                if (pollTask.IsCompletedSuccessfully && pollTask.Result == null)
                    throw new Exception("登录超时，请重新点击登录");
            }
            string devId, devToken, devName, devTicket;
            if (done == cbResult.Task)
            {
                var r = await cbResult.Task;
                devId = r.id; devToken = r.token; devName = r.name; devTicket = r.ticket;
            }
            else
            {
                var r = await pollTask;
                if (r == null) return;
                devId = r.Value.id; devToken = r.Value.token; devName = r.Value.name; devTicket = r.Value.ticket;
            }
            CancelLogin();
            OnLoggedIn(devId, devToken, devName, devTicket);
        }

        /// <summary>用系统默认浏览器打开登录页；失败时返回 false，由界面回退到内置浏览器窗口。</summary>
        public bool OpenBrowser(string url)
        {
            try
            {
                Process.Start(new ProcessStartInfo(url) { UseShellExecute = true });
                return true;
            }
            catch (Exception e)
            {
                Log("open default browser failed: " + e.Message);
                return false;
            }
        }

        private async Task<(string id, string token, string name, string ticket)?> PollCodeAsync(string deviceCode, CancellationToken ct)
        {
            if (string.IsNullOrEmpty(deviceCode)) return null;
            while (!ct.IsCancellationRequested)
            {
                try
                {
                    await Task.Delay(1500, ct);
                    using var r = await Http.GetAsync(Api("/api/local/code/" + Uri.EscapeDataString(deviceCode)), ct);
                    string txt = await r.Content.ReadAsStringAsync(ct);
                    var node = JsonNode.Parse(txt) as JsonObject;
                    if (node != null && node["approved"]?.GetValue<bool>() == true)
                    {
                        string id = node["device_id"]?.GetValue<string>() ?? "";
                        string token = node["token"]?.GetValue<string>() ?? "";
                        string name = node["name"]?.GetValue<string>() ?? PcName;
                        string ticket = node["ticket"]?.GetValue<string>() ?? "";
                        if (!string.IsNullOrEmpty(id) && !string.IsNullOrEmpty(token)) return (id, token, name, ticket);
                    }
                }
                catch (OperationCanceledException) { return null; }
                catch { }
            }
            return null;
        }

        /// <summary>把浏览器里的登录态换到客户端（一次性票据，单次可用）。</summary>
        public async Task<(string name, string value, string domain)> ExchangeSessionAsync(string ticket)
        {
            using var req = new HttpRequestMessage(HttpMethod.Post, Api("/api/local/session"));
            req.Headers.TryAddWithoutValidation("X-Local-Token", Config.DeviceToken);
            req.Content = new StringContent(new JsonObject { ["ticket"] = ticket }.ToJsonString(), Encoding.UTF8, "application/json");
            using var resp = await Http.SendAsync(req);
            string txt = await resp.Content.ReadAsStringAsync();
            if (!resp.IsSuccessStatusCode)
            {
                string msg = txt;
                try { msg = (JsonNode.Parse(txt) as JsonObject)?["detail"]?.GetValue<string>() ?? txt; } catch { }
                throw new Exception(string.IsNullOrEmpty(msg) ? ("HTTP " + (int)resp.StatusCode) : msg);
            }
            var jo = JsonNode.Parse(txt) as JsonObject;
            return (jo?["cookie_name"]?.GetValue<string>() ?? "auth_token",
                    jo?["cookie_value"]?.GetValue<string>() ?? "",
                    jo?["domain"]?.GetValue<string>() ?? ".newera2625.top");
        }

        private static string CallbackHtml(bool ok, string name)
        {
            string color = ok ? "#16a34a" : "#dc2626";
            string title = ok ? "登录成功" : "绑定失败";
            string sub = ok ? ("本地电脑「" + WebUtility.HtmlEncode(name) + "」已绑定，可以关闭本页面，回到客户端继续。")
                            : "设备码无效或已过期，请回到客户端重新点击登录。";
            return "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"><title>" + title +
                " - 新启年 AI</title><style>body{margin:0;background:#f5f7fb;font-family:-apple-system,'Segoe UI','Microsoft YaHei',sans-serif;color:#0f172a}" +
                ".w{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px}.c{width:100%;max-width:420px;background:#fff;border:1px solid #e2e8f0;border-radius:10px;padding:30px 26px}" +
                ".t{font-size:20px;font-weight:700;margin:0 0 10px}.d{font-size:14px;color:#64748b;line-height:1.6;margin:0}" +
                ".b{margin-top:18px;display:flex;align-items:center;gap:10px;border:1px solid #e2e8f0;border-radius:8px;padding:12px 14px;font-size:14px}" +
                ".dot{width:10px;height:10px;border-radius:50%;background:" + color + "}</style></head><body><div class=\"w\"><div class=\"c\">" +
                "<h1 class=\"t\">新启年 AI · " + title + "</h1><p class=\"d\">" + sub + "</p>" +
                "<div class=\"b\"><span class=\"dot\"></span><span>" + WebUtility.HtmlEncode(name) + "</span></div></div></div></body></html>";
        }

        private async Task<JsonNode> PostJsonAsync(string url, JsonObject body, CancellationToken ct)
        {
            using var content = new StringContent(body.ToJsonString(), Encoding.UTF8, "application/json");
            using var r = await Http.PostAsync(url, content, ct);
            string txt = await r.Content.ReadAsStringAsync(ct);
            if (!r.IsSuccessStatusCode)
            {
                string err = txt;
                try { var j = JsonNode.Parse(txt) as JsonObject; if (j != null && j["error"] != null) err = j["error"].GetValue<string>(); } catch { }
                throw new Exception(string.IsNullOrEmpty(err) ? ("服务器返回 HTTP " + (int)r.StatusCode) : err);
            }
            return JsonNode.Parse(txt);
        }

        // ------------------------------------------------------------ 运行（本地 worker + 反向隧道）
        public bool HasDevice => !string.IsNullOrEmpty(Config.DeviceToken) && !string.IsNullOrEmpty(Config.DeviceId);

        /// <summary>已在本机跑着就不重复启动，避免设备在列表里闪断。</summary>
        public void EnsureRun()
        {
            if (_runCts != null && !_runCts.IsCancellationRequested) return;
            StartRun();
        }

        public void StartRun()
        {
            if (string.IsNullOrEmpty(Config.DeviceToken)) return;
            CancelRun();
            _runCts = new CancellationTokenSource();
            var ct = _runCts.Token;
            StopWorker();
            Task.Run(async () =>
            {
                try
                {
                    Emit(ConnState.Connecting, "正在启动本地运行环境…", "正在启动本机 Python 运行环境与本地 Agent 引擎");
                    if (!await EnsureWorkerAsync(ct))
                    {
                        Emit(ConnState.Error, "本地运行环境启动失败", "请查看日志：" + WorkerLogPath);
                        return;
                    }
                    await TunnelLoopAsync(ct);
                }
                catch (OperationCanceledException) { }
                catch (Exception e)
                {
                    Log("run error: " + e);
                    Emit(ConnState.Error, "本地服务异常", (e.Message ?? "未知错误"));
                }
            });
        }

        private void EnsureJunctions()
        {
            if (!OperatingSystem.IsWindows()) return;
            try
            {
                string ws = "C:\\workspace";
                Directory.CreateDirectory(ws);
                Directory.CreateDirectory(AppConfig.AgentRoot);
                string[][] maps =
                {
                    new[] { Path.Combine(ws, "neswork"), Path.Combine(AppConfig.AgentRoot, "work") },
                    new[] { Path.Combine(ws, "nesattach"), Path.Combine(AppConfig.AgentRoot, "attach") },
                    new[] { Path.Combine(ws, "nesbuild"), Path.Combine(AppConfig.AgentRoot, "build") },
                    new[] { Path.Combine(ws, "nesshot"), Path.Combine(AppConfig.AgentRoot, "shot") },
                };
                foreach (var m in maps)
                {
                    try
                    {
                        Directory.CreateDirectory(m[1]);
                        if (!Directory.Exists(m[0]) && !File.Exists(m[0]))
                        {
                            var psi = new ProcessStartInfo("cmd.exe", "/c mklink /J \"" + m[0] + "\" \"" + m[1] + "\"")
                            { CreateNoWindow = true, UseShellExecute = false, RedirectStandardOutput = true, RedirectStandardError = true };
                            using var p = Process.Start(psi);
                            p?.WaitForExit(4000);
                        }
                    }
                    catch { }
                }
            }
            catch { }
        }

        private async Task<bool> EnsureWorkerAsync(CancellationToken ct)
        {
            lock (_workerLock)
            {
                if (_worker != null && !_worker.HasExited && _workerPort > 0) return true;
            }
            string python = Path.Combine(RootDir, "python", "python.exe");
            string script = Path.Combine(RootDir, "worker", "local_worker.py");
            string gitBash = Path.Combine(RootDir, "git", "usr", "bin", "bash.exe");
            if (!File.Exists(python) || !File.Exists(script))
            {
                Log("worker missing: python=" + python + " script=" + script);
                Emit(ConnState.Error, "本地运行环境缺失", "安装目录不完整，请重新运行安装程序");
                return false;
            }
            int port = FreePort();
            var psi = new ProcessStartInfo
            {
                FileName = python,
                Arguments = "\"" + script + "\" --port " + port + " --root \"" + AppConfig.AgentRoot + "\" --name \"" + PcName + "\"" +
                            " --server \"" + Config.Server + "\" --token \"" + (Config.DeviceToken ?? "") + "\"" +
                            (File.Exists(gitBash) ? " --git-bash \"" + gitBash + "\"" : ""),
                WorkingDirectory = RootDir,
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8,
                StandardErrorEncoding = Encoding.UTF8,
            };
            psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
            psi.EnvironmentVariables["PYTHONUTF8"] = "1";
            psi.EnvironmentVariables["COMPUTERNAME"] = PcName;
            Process p;
            try { p = Process.Start(psi); }
            catch (Exception e) { Log("worker start failed: " + e.Message); return false; }
            var ready = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
            var started = DateTime.UtcNow;
            _ = Task.Run(async () =>
            {
                try
                {
                    string line;
                    while ((line = await p.StandardOutput.ReadLineAsync()) != null)
                    {
                        Log("[worker] " + line);
                        if (line.Contains("NEWERA_LOCAL_WORKER_READY")) ready.TrySetResult(true);
                    }
                }
                catch { }
            });
            _ = Task.Run(async () =>
            {
                try
                {
                    string line;
                    while ((line = await p.StandardError.ReadLineAsync()) != null) Log("[worker-err] " + line);
                }
                catch { }
            });
            var timeout = Task.Delay(60000, ct);
            var done = await Task.WhenAny(ready.Task, timeout);
            if (done != ready.Task || !ready.Task.Result)
            {
                Log("worker not ready in time");
                try { if (!p.HasExited) p.Kill(true); } catch { }
                return false;
            }
            lock (_workerLock) { _worker = p; _workerPort = port; }
            Log("worker ready on port " + port + " root=" + AppConfig.AgentRoot);
            return true;
        }

        private void StopWorker()
        {
            lock (_workerLock)
            {
                try { if (_worker != null && !_worker.HasExited) _worker.Kill(true); } catch { }
                _worker = null;
                _workerPort = 0;
            }
        }

        private async Task TunnelLoopAsync(CancellationToken ct)
        {
            int attempt = 0;
            while (!ct.IsCancellationRequested)
            {
                string token = Config.DeviceToken;
                if (string.IsNullOrEmpty(token)) { Emit(ConnState.Idle, "未登录", "点击下方按钮登录新启年账号"); return; }
                bool tokenInvalid = false;
                try
                {
                    if (!await EnsureWorkerAsync(ct)) { await Task.Delay(5000, ct); continue; }
                    using var ws = new ClientWebSocket();
                    ws.Options.KeepAliveInterval = TimeSpan.FromSeconds(20);
                    ws.Options.SetRequestHeader("User-Agent", "NewEraAI-Desktop/1.0");
                    var connectCts = CancellationTokenSource.CreateLinkedTokenSource(ct);
                    connectCts.CancelAfter(TimeSpan.FromSeconds(20));
                    try
                    {
                        await ws.ConnectAsync(new Uri(WsUrl(token)), connectCts.Token);
                    }
                    catch (OperationCanceledException) when (!ct.IsCancellationRequested)
                    {
                        throw new Exception("连接服务器超时");
                    }
                    attempt = 0;
                    Log("tunnel connected");
                    Emit(ConnState.Connected, "已连接 · " + PcName, "本地电脑已在线，可在网页版新建任务时选择这台电脑");
                    await SendJsonAsync(ws, new JsonObject
                    {
                        ["type"] = "hello",
                        ["name"] = PcName,
                        ["paths"] = new JsonObject { ["root"] = AppConfig.AgentRoot.Replace('\\', '/') }
                    }, ct);
                    var statusTask = StatusLoopAsync(ws, ct);
                    var recvTask = ReceiveLoopAsync(ws, ct);
                    var fin = await Task.WhenAny(recvTask, statusTask);
                    try { ws.Abort(); } catch { }
                    if (recvTask.IsCompleted && recvTask.Result == -1) tokenInvalid = true;
                    try { await statusTask; } catch { }
                    try { await recvTask; } catch { }
                }
                catch (OperationCanceledException) when (ct.IsCancellationRequested) { break; }
                catch (Exception e)
                {
                    Log("tunnel error: " + e.GetType().Name + ": " + e.Message);
                }
                if (tokenInvalid)
                {
                    Log("token invalid/revoked");
                    Config.DeviceToken = "";
                    Config.DeviceId = "";
                    Config.Save();
                    Emit(ConnState.TokenInvalid, "登录已失效", "设备绑定已被移除，请重新点击登录");
                    return;
                }
                attempt++;
                int wait = Math.Min(15, 1 + attempt * 2);
                Emit(ConnState.Reconnecting, "连接已断开，正在重连…", "第 " + attempt + " 次重连，约 " + wait + " 秒后重试");
                try { await Task.Delay(wait * 1000, ct); } catch (OperationCanceledException) { break; }
            }
        }

        private async Task SendJsonAsync(ClientWebSocket ws, JsonNode node, CancellationToken ct)
        {
            try
            {
                if (ws.State != WebSocketState.Open) return;
                byte[] bytes = Encoding.UTF8.GetBytes(node.ToJsonString());
                await _sendLock.WaitAsync(ct);
                try { await ws.SendAsync(new ArraySegment<byte>(bytes), WebSocketMessageType.Text, true, ct); }
                finally { _sendLock.Release(); }
            }
            catch (Exception e) { Log("send failed: " + e.Message); }
        }
        private readonly SemaphoreSlim _sendLock = new SemaphoreSlim(1, 1);

        private async Task StatusLoopAsync(ClientWebSocket ws, CancellationToken ct)
        {
            try
            {
                while (ws.State == WebSocketState.Open && !ct.IsCancellationRequested)
                {
                    await Task.Delay(20000, ct);
                    await SendJsonAsync(ws, new JsonObject
                    {
                        ["type"] = "status",
                        ["name"] = PcName,
                        ["busy"] = false,
                        ["sessions"] = 0,
                        ["paths"] = new JsonObject { ["root"] = AppConfig.AgentRoot.Replace('\\', '/') }
                    }, ct);
                }
            }
            catch (OperationCanceledException) { }
            catch { }
        }

        // 返回 -1 表示令牌失效/被撤销
        private async Task<int> ReceiveLoopAsync(ClientWebSocket ws, CancellationToken ct)
        {
            var buf = new byte[64 * 1024];
            using var ms = new MemoryStream();
            try
            {
                while (ws.State == WebSocketState.Open && !ct.IsCancellationRequested)
                {
                    ms.SetLength(0);
                    WebSocketReceiveResult rr;
                    do
                    {
                        rr = await ws.ReceiveAsync(new ArraySegment<byte>(buf), ct);
                        if (rr.MessageType == WebSocketMessageType.Close)
                        {
                            Log("ws closed by server: " + rr.CloseStatus + " " + rr.CloseStatusDescription);
                            if (rr.CloseStatus == WebSocketCloseStatus.PolicyViolation || (int?)rr.CloseStatus == 4401) return -1;
                            return 0;
                        }
                        ms.Write(buf, 0, rr.Count);
                        if (ms.Length > 100 * 1024 * 1024) break;
                    } while (!rr.EndOfMessage);
                    string text = Encoding.UTF8.GetString(ms.ToArray());
                    JsonNode msg;
                    try { msg = JsonNode.Parse(text); } catch { continue; }
                    if (msg is not JsonObject jo) continue;
                    string type = jo["type"]?.GetValue<string>() ?? "";
                    if (type == "req")
                    {
                        _ = Task.Run(() => HandleRequestAsync(ws, jo, ct));
                    }
                    else if (type == "ping")
                    {
                        await SendJsonAsync(ws, new JsonObject { ["type"] = "pong" }, ct);
                    }
                }
            }
            catch (OperationCanceledException) { }
            catch (WebSocketException e)
            {
                Log("recv ws error: " + e.Message);
                if (e.WebSocketErrorCode == WebSocketError.ConnectionClosedPrematurely) return 0;
            }
            catch (Exception e) { Log("recv error: " + e.Message); }
            return 0;
        }

        private async Task HandleRequestAsync(ClientWebSocket ws, JsonObject req, CancellationToken ct)
        {
            string id = req["id"]?.GetValue<string>() ?? "";
            string method = (req["method"]?.GetValue<string>() ?? "POST").ToUpperInvariant();
            string path = req["path"]?.GetValue<string>() ?? "/";
            try
            {
                int port = _workerPort;
                if (port <= 0) throw new Exception("本地运行环境未就绪");
                string url = "http://127.0.0.1:" + port + path;
                using var msg = new HttpRequestMessage(new HttpMethod(method), url);
                if (req["json"] is JsonNode jn)
                {
                    msg.Content = new StringContent(jn.ToJsonString(), Encoding.UTF8, "application/json");
                }
                else if (req["body_b64"]?.GetValue<string>() is string b64 && b64.Length > 0)
                {
                    msg.Content = new ByteArrayContent(Convert.FromBase64String(b64));
                    msg.Content.Headers.TryAddWithoutValidation("Content-Type", "application/octet-stream");
                }
                if (req["headers"] is JsonObject hjo)
                {
                    foreach (var kv in hjo)
                    {
                        string v = kv.Value?.ToString() ?? "";
                        if (string.Equals(kv.Key, "X-Worker-Token", StringComparison.OrdinalIgnoreCase)) continue;
                        msg.Headers.TryAddWithoutValidation(kv.Key, v);
                    }
                }
                int timeoutMs = path.StartsWith("/pty/read") ? 40000 : (path.StartsWith("/mcp") || path.StartsWith("/pty/open") ? 300000 : 120000);
                using var cts = CancellationTokenSource.CreateLinkedTokenSource(ct);
                cts.CancelAfter(timeoutMs);
                using var resp = await WorkerHttp.SendAsync(msg, HttpCompletionOption.ResponseHeadersRead, cts.Token);
                byte[] data = await resp.Content.ReadAsByteArrayAsync(cts.Token);
                var outObj = new JsonObject { ["type"] = "resp", ["id"] = id, ["status"] = (int)resp.StatusCode };
                string ctype = resp.Content.Headers.ContentType?.MediaType ?? "";
                bool isJson = ctype.Contains("json");
                if (isJson && data.Length > 0)
                {
                    try
                    {
                        var parsed = JsonNode.Parse(Encoding.UTF8.GetString(data));
                        outObj["json"] = parsed;
                    }
                    catch
                    {
                        outObj["body_b64"] = Convert.ToBase64String(data);
                    }
                }
                else
                {
                    outObj["body_b64"] = Convert.ToBase64String(data);
                }
                await SendJsonAsync(ws, outObj, ct);
            }
            catch (Exception e)
            {
                Log("handle req failed " + method + " " + path + ": " + e.Message);
                await SendJsonAsync(ws, new JsonObject { ["type"] = "resp", ["id"] = id, ["error"] = e.Message }, ct);
            }
        }

        public void ApplyBinding(string deviceId, string token, string name)
        {
            Config.DeviceId = deviceId;
            Config.DeviceToken = token;
            Config.DeviceName = name;
            Config.Save();
            Log("binding applied device=" + deviceId + " name=" + name);
            Emit(ConnState.Connecting, "登录成功，正在启动本地服务…", "设备「" + name + "」已绑定到当前账号");
            StartRun();
        }

        // ------------------------------------------------------------ 停止
        public void StopAll()
        {
            CancelLogin();
            CancelRun();
            StopWorker();
        }

        public void Logout()
        {
            CancelLogin();
            CancelRun();
            Config.DeviceToken = "";
            Config.DeviceId = "";
            Config.DeviceName = "";
            Config.Save();
            Emit(ConnState.Idle, "未登录", "点击下方按钮登录新启年账号");
        }

        public void Dispose()
        {
            if (_disposed) return;
            _disposed = true;
            StopAll();
        }
    }
}
