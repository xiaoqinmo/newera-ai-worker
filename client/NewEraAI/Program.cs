using System.Threading;

namespace NewEraAI
{
    internal static class Program
    {
        [STAThread]
        static void Main(string[] args)
        {
            bool minimized = args != null && Array.Exists(args, a => string.Equals(a, "--minimized", StringComparison.OrdinalIgnoreCase));
            bool createdNew;
            using var mutex = new Mutex(true, "NewEraAI_Client_SingleInstance_v2", out createdNew);
            if (!createdNew)
            {
                try
                {
                    using var ev = EventWaitHandle.OpenExisting("NewEraAI_ShowWindow_Event");
                    ev.Set();
                }
                catch { }
                return;
            }
            Application.SetHighDpiMode(HighDpiMode.PerMonitorV2);
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);

            var form = new MainForm(minimized);
            var showEvent = new EventWaitHandle(false, EventResetMode.AutoReset, "NewEraAI_ShowWindow_Event");
            var waiter = new Thread(() =>
            {
                while (true)
                {
                    try
                    {
                        if (!showEvent.WaitOne()) continue;
                        if (form.IsDisposed) break;
                        form.BeginInvoke(new Action(() => form.ShowMain()));
                    }
                    catch { break; }
                }
            }) { IsBackground = true };
            waiter.Start();
            Application.Run(form);
        }
    }
}
