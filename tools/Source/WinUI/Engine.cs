using System.Collections.Concurrent;
using System.Diagnostics;
using System.Text;
using System.Text.Json;
using Microsoft.UI.Dispatching;

namespace Yunbei;

internal sealed record NoticeReply(bool Ok, string? Message, NotificationSettings? Settings);

// 主通道只携带任务参数、状态和日志。进程内的截图、像素及 OCR 模型不经过管道。
internal sealed class Engine(DispatcherQueue dispatcher, Action<string,JsonElement> receive)
{
    private sealed class Session(Process process)
    {
        public Process Process { get; } = process;
        public readonly ConcurrentQueue<(string Kind, JsonElement Value)> Events = new();
        public int Posted;
        public bool Retired;
    }

    private Session? session;
    private readonly SemaphoreSlim writes = new(1, 1);
    private static readonly UTF8Encoding Utf8 = new(false);
    internal bool Connected => session is { Retired: false };

    private static Process Launch(bool notice)
    {
        var exe = Path.Combine(Paths.Engine, "runtime", "python.exe");
        if (!File.Exists(exe))
            throw new FileNotFoundException("找不到 Python 环境，请先运行 tools 文件夹内的 Setup.bat。");
        var start = new ProcessStartInfo(exe)
        {
            WorkingDirectory = Paths.Engine, UseShellExecute = false, CreateNoWindow = true,
            RedirectStandardOutput = true, RedirectStandardInput = true, RedirectStandardError = true,
            StandardInputEncoding = Utf8, StandardOutputEncoding = Utf8, StandardErrorEncoding = Utf8
        };
        start.ArgumentList.Add("-E");
        start.ArgumentList.Add("-s");
        start.ArgumentList.Add("-X");
        start.ArgumentList.Add("utf8");
        start.ArgumentList.Add("-u");
        start.ArgumentList.Add(Path.Combine(Paths.Engine, "winui_host.py"));
        if (notice) start.ArgumentList.Add("notice");
        return Process.Start(start) ?? throw new IOException("Python 进程启动失败。");
    }

    public static async Task<NoticeReply> Notice(string op, NotificationSettings? settings = null)
    {
        // 通知编辑器使用短进程，用户的配置经标准输入传递，不放进命令行或日志。
        var request = JsonSerializer.Serialize(new {op, settings}, Paths.Json);
        using var p = await Task.Run(() => Launch(true));
        var reply = p.StandardOutput.ReadToEndAsync();
        var errors = p.StandardError.ReadToEndAsync();
        await p.StandardInput.WriteLineAsync(request);
        p.StandardInput.Close();
        await p.WaitForExitAsync();
        await errors;
        if (p.ExitCode != 0) throw new IOException("通知组件启动失败，请检查 Python 环境。");
        return JsonSerializer.Deserialize<NoticeReply>(await reply, Paths.Json)
               ?? throw new IOException("未收到通知组件的响应。");
    }

    public async Task Send(string op, Preferences? settings = null)
    {
        string line = JsonSerializer.Serialize(new {op, settings}, Paths.Json);
        await writes.WaitAsync();
        try
        {
            if (session == null)
            {
                if (op != "start") return;
                var proc = await Task.Run(() => Launch(false));
                var current = session = new Session(proc);
                _ = Task.Run(() => Pump(current));
            }
            await session.Process.StandardInput.WriteLineAsync(line);
            await session.Process.StandardInput.FlushAsync();
        }
        finally { writes.Release(); }
    }

    private async Task Pump(Session s)
    {
        var p = s.Process;
        try
        {
            var errors = ReadErrors(p);
            while (await p.StandardOutput.ReadLineAsync() is { } line)
            {
                using var doc = JsonDocument.Parse(line);
                var e = doc.RootElement;
                s.Events.Enqueue((e[0].GetString()!, e[1].Clone()));
                Schedule(s);
            }
            await p.WaitForExitAsync();
            await errors;
        }
        catch (Exception e) when (e is JsonException or IOException or InvalidOperationException)
        {
            Paths.Diagnostic(e.Message);
        }
        finally
        {
            s.Events.Enqueue(("exit", default));
            Schedule(s);
        }
    }

    private static async Task ReadErrors(Process p)
    {
        while (await p.StandardError.ReadLineAsync() is { } line)
            if (!string.IsNullOrWhiteSpace(line)) Paths.Diagnostic(line);
    }

    private void Schedule(Session s)
    {
        if (Interlocked.Exchange(ref s.Posted, 1) != 0) return;
        dispatcher.TryEnqueue(() =>
        {
            for (int i = 0; i < 60 && s.Events.TryDequeue(out var e); i++)
            {
                if (e.Kind == "exit")
                {
                    s.Process.Dispose();
                    if (s == session) { session = null; receive("exit", default); }
                }
                else if (s == session || e.Kind == "notification") receive(e.Kind, e.Value);
            }
            Interlocked.Exchange(ref s.Posted, 0);
            if (!s.Events.IsEmpty) Schedule(s);
        });
    }

    // 关闭写端让后端结束任务、释放防休眠、断开连接并送完排队中的通知。
    public async Task Release()
    {
        await writes.WaitAsync();
        try
        {
            var current = session;
            if (current == null) return;
            session = null;
            current.Retired = true;
            try { current.Process.StandardInput.Close(); }
            catch (IOException) { /* 进程已关闭输入端。 */ }
        }
        finally { writes.Release(); }
    }
}
