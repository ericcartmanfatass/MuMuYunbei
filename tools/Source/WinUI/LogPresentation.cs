using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Documents;
using Microsoft.UI.Xaml.Media;

namespace Yunbei;

public enum LogLevel { Info, Detail, Success, Warning, Attention, Error }

// 条目按实例区分：同一秒内的相同文本也是不同的记录，定位时不能误选前一条。
// Message 保留原文；颜色不进入数据模型，模板按日志卡片当前主题解析画刷。
public sealed partial class LogEntry
{
    public string Stamp { get; }
    public string Message { get; }
    public LogLevel Level { get; }
    public string Prefix { get; }
    public string Body { get; }
    public string Detail { get; }
    public override string ToString() => $"{Stamp}  {Message}";

    private static readonly (string Prefix, LogLevel Level)[] Rules =
    {
        ("暂停前识别到的文字：", LogLevel.Detail),
        ("电脑签到区域识别到的文字：", LogLevel.Detail),
        ("画面已保存在：", LogLevel.Detail),
        ("最后画面已保存在：", LogLevel.Detail),
        ("需要处理，任务已暂停：", LogLevel.Attention),
        ("警告：", LogLevel.Warning),
        ("控件辅助暂不可用：", LogLevel.Warning),
        ("窗口后台截图组件暂不可用，", LogLevel.Warning),
        ("解除防止休眠请求失败：", LogLevel.Warning),
        ("通知设置读取失败，", LogLevel.Warning),
        ("Traceback (most recent call last):", LogLevel.Error),
        ("程序遇到异常：", LogLevel.Error),
        ("Python 任务进程意外结束。", LogLevel.Error),
        ("所选任务执行结束。", LogLevel.Success)
    };

    // 只拆分后端追加在独立行的画面路径；不裁剪正文，不改 CRLF 或原有缩进。
    private static int DetailStart(string message)
    {
        for (int i = message.IndexOf('\n'); i >= 0; i = message.IndexOf('\n', i + 1))
        {
            var rest = message.AsSpan(i + 1);
            if (rest.StartsWith("画面已保存在：", StringComparison.Ordinal) ||
                rest.StartsWith("最后画面已保存在：", StringComparison.Ordinal))
                return i > 0 && message[i - 1] == '\r' ? i - 1 : i;
        }
        return message.Length;
    }

    internal static string AlertText(string message) => message[..DetailStart(message)];

    internal LogEntry(string stamp, string message, LogLevel? source, string prefix)
    {
        Stamp = stamp;
        Message = message;
        // 带事件的通知、参数错误和后端错误优先；普通日志只匹配行首的已知格式。
        if (source == null)
        {
            foreach (var rule in Rules)
            {
                if (!message.StartsWith(rule.Prefix, StringComparison.Ordinal)) continue;
                source = rule.Level;
                prefix = rule.Prefix;
                break;
            }
        }
        Level = source ?? LogLevel.Info;
        if (Level == LogLevel.Detail)
        {
            Prefix = Body = "";
            Detail = message;
            return;
        }
        int split = DetailStart(message);
        Prefix = Level != LogLevel.Info && prefix.Length <= split &&
                 message.StartsWith(prefix, StringComparison.Ordinal) ? prefix : "";
        Body = message[Prefix.Length..split];
        Detail = message[split..];
    }

    // 后端也用 ok=true 上报“重复事件已合并”；不能将它或未知结果误报为发送成功。
    internal static LogLevel DeliveryLevel(bool ok, string detail)
    {
        if (!ok) return LogLevel.Error;
        const string head = "Webhook 已响应（HTTP ";
        if (detail == "Telegram 已确认发送" ||
            (detail.StartsWith(head, StringComparison.Ordinal) && detail.EndsWith('）') &&
             detail.Length == head.Length + 4 && detail[head.Length] == '2' &&
             char.IsAsciiDigit(detail[head.Length + 1]) && char.IsAsciiDigit(detail[head.Length + 2])))
            return LogLevel.Success;
        return LogLevel.Info;
    }
}

// 桌面 WinUI 的 Run.Text 没有公开 TextProperty。只对 TextBlock 绑定一次，
// 在条目变化时写入既有 Run；不要依赖 Run 自身的 DataContext 或给整行换色。
public sealed partial class LogParts : DependencyObject
{
    public static readonly DependencyProperty EntryProperty = DependencyProperty.RegisterAttached(
        "Entry", typeof(object), typeof(LogParts), new PropertyMetadata(null, EntryChanged));

    public static object GetEntry(DependencyObject element) => element.GetValue(EntryProperty);
    public static void SetEntry(DependencyObject element, object value) => element.SetValue(EntryProperty, value);

    private static void EntryChanged(DependencyObject element, DependencyPropertyChangedEventArgs args)
    {
        if (element is not TextBlock block) return;
        if (!block.IsLoaded && block.Inlines.Count != 3)
        {
            // 模板第一次展开时，绑定可能比子元素先就绪。
            block.Loaded -= Ready;
            block.Loaded += Ready;
            return;
        }
        Write(block, args.NewValue as LogEntry);
    }

    private static void Ready(object sender, RoutedEventArgs args)
    {
        var block = (TextBlock)sender;
        block.Loaded -= Ready;
        Write(block, GetEntry(block) as LogEntry);
    }

    private static void Write(TextBlock block, LogEntry? line)
    {
        var parts = block.Inlines;
        if (parts.Count == 3 && parts[0] is Run prefix && parts[1] is Run body && parts[2] is Run detail)
        {
            prefix.Text = line?.Prefix ?? "";
            body.Text = line?.Body ?? "";
            detail.Text = line?.Detail ?? "";
        }
        else block.Text = line?.Message ?? ""; // 模板不可用时也保留可选择的原文。
    }
}

internal sealed partial class LogTemplateSelector : DataTemplateSelector
{
    private readonly Dictionary<LogLevel, DataTemplate> templates = new();

    internal LogTemplateSelector(Func<string, DataTemplate?> lookup)
    {
        foreach (var level in Enum.GetValues<LogLevel>())
            if (lookup($"{level}LogMessage") is { } template) templates[level] = template;
    }

    protected override DataTemplate SelectTemplateCore(object item)
    {
        if (item is LogEntry entry && templates.TryGetValue(entry.Level, out var template)) return template;
        // 未匹配时由原生内容展示器使用 ToString()，不截断原文。
        return null!;
    }

    protected override DataTemplate SelectTemplateCore(object item, DependencyObject container)
        => SelectTemplateCore(item);
}

public sealed partial class MainWindow
{
    // 只在关掉跟随、开始淘汰旧记录时记一次位置。原生虚拟化面板优先，
    // 不假定每条等高，也不在每条日志到达时强制布局或重设 ItemsSource。
    private sealed record ReadingAnchor(LogEntry Item, double Y, double Offset, double Width, double Height);
    private ScrollViewer? logViewer;
    private ReadingAnchor? readingAnchor;
    private bool logScrolling;

    private void FindLogViewer()
    {
        if (logViewer != null) return;
        for (DependencyObject? node = LogList.ItemsPanelRoot; node != null && node != LogList;
             node = VisualTreeHelper.GetParent(node))
        {
            if (node is not ScrollViewer viewer) continue;
            logViewer = viewer;
            viewer.ViewChanged += LogViewChanged;
            break;
        }
    }

    private void LogUnloaded(object sender, RoutedEventArgs args)
    {
        DropReadingAnchor();
        if (logViewer != null) logViewer.ViewChanged -= LogViewChanged;
        logViewer = null;
        logScrolling = false;
    }

    private void LogViewChanged(object? sender, ScrollViewerViewChangedEventArgs args)
    {
        logScrolling = args.IsIntermediate;
        // 交互滚动和面板已经自行修正的位置优先，不与滚轮或拖动滚动条争夺位置。
        DropReadingAnchor();
    }

    private void RememberReadingPosition()
    {
        if (readingAnchor != null || logScrolling || Follow.IsChecked == true ||
            LogCard.Visibility != Visibility.Visible || LogList.ItemsPanelRoot is not ItemsStackPanel panel) return;
        FindLogViewer();
        if (logViewer is not { IsLoaded: true } viewer) return;
        int index = panel.FirstVisibleIndex;
        if (index <= 0 || index >= lines.Count ||
            LogList.ContainerFromIndex(index) is not FrameworkElement { IsLoaded: true } row ||
            !ReferenceEquals(LogList.ItemFromContainer(row), lines[index])) return;
        double y = row.TransformToVisual(viewer).TransformPoint(default).Y;
        readingAnchor = new(lines[index], y, viewer.VerticalOffset, viewer.ViewportWidth, viewer.ViewportHeight);
        LogList.LayoutUpdated += RestoreReadingPosition;
    }

    private void DropReadingAnchor()
    {
        if (readingAnchor == null) return;
        LogList.LayoutUpdated -= RestoreReadingPosition;
        readingAnchor = null;
    }

    private void RestoreReadingPosition(object? sender, object args)
    {
        var saved = readingAnchor;
        DropReadingAnchor(); // 只等本批布局一次；无重试、无常驻布局监听。
        if (saved == null || closing || logScrolling || Follow.IsChecked == true ||
            LogCard.Visibility != Visibility.Visible || logViewer is not { IsLoaded: true } viewer ||
            saved.Width != viewer.ViewportWidth || saved.Height != viewer.ViewportHeight ||
            Math.Abs(viewer.VerticalOffset - saved.Offset) > 0.5 ||
            LogList.ContainerFromItem(saved.Item) is not FrameworkElement { IsLoaded: true } row ||
            !ReferenceEquals(LogList.ItemFromContainer(row), saved.Item)) return;
        double delta = row.TransformToVisual(viewer).TransformPoint(default).Y - saved.Y;
        if (Math.Abs(delta) >= 0.5)
            viewer.ChangeView(null, Math.Clamp(viewer.VerticalOffset + delta, 0, viewer.ScrollableHeight), null, true);
    }
}
