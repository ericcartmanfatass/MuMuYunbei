using System.Runtime.InteropServices;
using Microsoft.UI.Xaml;

namespace Yunbei;

public partial class App : Application
{
    private MainWindow? window;
    internal static string Stage { get; set; } = "加载应用资源";
    private static bool reported;

    [DllImport("user32.dll", EntryPoint = "MessageBoxW", ExactSpelling = true, CharSet = CharSet.Unicode)]
    private static extern int MessageBox(IntPtr owner, string text, string title, uint flags);

    public App()
    {
        UnhandledException += (_, e) => Report(e.Exception, e.Message);
        try { InitializeComponent(); }
        catch (Exception e)
        {
            Report(e);
            throw;
        }
    }

    protected override void OnLaunched(LaunchActivatedEventArgs args)
    {
        try
        {
            Stage = "创建主窗口";
            window = new MainWindow();
            Stage = "显示主窗口";
            window.Activate();
        }
        catch (Exception e)
        {
            Report(e);
            Exit();
        }
    }

    // 启动期间 XAML 根节点可能尚未创建，此时用系统消息框显示错误。
    private static void Report(Exception e, string? detail = null)
    {
        if (reported) return;
        reported = true;
        string message = string.IsNullOrWhiteSpace(detail) ? e.Message : detail;
        string status = $"0.2.14 · {Stage} · {e.GetType().Name} (0x{e.HResult:X8})";
        Paths.Diagnostic($"{status}\r\n{message}\r\n{e}");
        MessageBox(IntPtr.Zero, $"{status}\n\n{message}\n\n详细记录位于\n{Path.Combine(Paths.Logs, "winui.log")}",
            "云贝任务助手遇到错误", 0x10);
    }
}
