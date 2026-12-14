using System.Collections.ObjectModel;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.Json;
using Microsoft.UI.Dispatching;
using Microsoft.UI.Windowing;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Media.Imaging;
using Windows.ApplicationModel.DataTransfer;
using Windows.Graphics;
using Windows.UI.ViewManagement;
using DesktopThemeSettings = Microsoft.UI.System.ThemeSettings;

namespace Yunbei;

internal enum RunState
{
    Idle, Starting, Connecting, Running, Paused, NeedsAttention,
    Stopping, Stopped, Completed, Failed
}

public sealed partial class MainWindow : Window
{
    private readonly Engine engine;
    private readonly Preferences prefs;
    private readonly ObservableCollection<LogEntry> lines = new();
    private bool compact, busy, paused, connected, stopping, closing, closePrompt, exitAfterRun;
    private bool followScheduled, configError;
    private RunState runState;
    private const int MaxLogEntries = 800;
    private int widthBand = -1;
    private string stageName = "点击“开始运行”执行所选任务";
    private string? balanceSummary;

    [DllImport("user32.dll")]
    private static extern uint GetDpiForWindow(IntPtr hwnd);

    public MainWindow()
    {
        appearanceQueue = DispatcherQueue;
        try { systemColors = new UISettings(); }
        catch (Exception e) { ThemeDiagnostic("读取系统应用配色", e); }
        BuildWindow();
        engine = new Engine(DispatcherQueue, Receive);
        App.Stage = "设置窗口外观";
        ExtendsContentIntoTitleBar = true;
        SetTitleBar(DragBar);
        SetWindowAppearance();
        LogPath.Text = Paths.Logs;
        ToolTipService.SetToolTip(LogPath, Paths.Logs);
        LogList.ItemsSource = lines;
        App.Stage = "读取任务配置";
        try { prefs = Preferences.Load(); }
        catch (Exception e) when (e is IOException or JsonException or UnauthorizedAccessException)
        {
            prefs = new Preferences();
            configError = true;
            ShowInfo("原配置读取失败", "已保留原文件。请修复或备份后移走配置并重新启动。\n" + Paths.Config, InfoBarSeverity.Error);
        }

        App.Stage = "创建任务设置";
        tasksPage = BuildTasks();
        PageHost.Children.Add(tasksPage);
        Shell.SizeChanged += (_, e) => Layout(e.NewSize.Width);
        Shell.ActualThemeChanged += (_, _) => ApplyTheme();
        App.Stage = "初始化窗口主题";
        StartThemeObservers();
        RefreshAppearance();
        UpdateEnvironment();
        UpdateSummary();
        SetState(RunState.Idle);
        Log("准备就绪。任务设置将在开始运行时保存。");
        App.Stage = "定位窗口";
        SizeWindow();
        Shell.Loaded += (_, _) =>
        {
            App.Stage = "主窗口运行中";
            ApplyTheme();
            DispatcherQueue.TryEnqueue(DispatcherQueuePriority.Low, () =>
            {
                if (!closing) noticePage ??= Mount(BuildNotices());
            });
        };
        AppWindow.Closing += CheckClosing;
        Closed += async (_, _) =>
        {
            closing = true;
            DropReadingAnchor();
            StopThemeObservers();
            await engine.Release();
        };
    }

    private void SetWindowAppearance()
    {
        try
        {
            if (Microsoft.UI.Composition.SystemBackdrops.MicaController.IsSupported())
            {
                SystemBackdrop = new MicaBackdrop();
                if (Look("ScreenMica") is Style mica) Shell.Style = mica;
            }
        }
        catch (COMException e) { Paths.Diagnostic($"云母背景不可用 · {e.Message}"); }

        try
        {
            var ico = Path.Combine(Paths.Root, "resources", "app_logo.ico");
            if (File.Exists(ico)) AppWindow.SetIcon(ico);
            Logo.Source = new BitmapImage(new Uri("ms-appx:///Assets/app_logo.png"));
        }
        catch (Exception e) when (e is COMException or IOException or ArgumentException)
        {
            Paths.Diagnostic($"窗口图标加载失败 · {e.Message}");
            Logo.Visibility = Visibility.Collapsed;
        }
    }

    private void SizeWindow()
    {
        double scale = GetDpiForWindow(WinRT.Interop.WindowNative.GetWindowHandle(this)) / 96.0;
        int Px(int n) => (int)Math.Round(n * scale);
        var work = DisplayArea.GetFromWindowId(AppWindow.Id, DisplayAreaFallback.Primary).WorkArea;
        int w = Math.Min(Px(1300), work.Width - Px(32));
        int h = Math.Min(Px(920), work.Height - Px(36));
        if (AppWindow.Presenter is OverlappedPresenter presenter)
        {
            presenter.PreferredMinimumWidth = Math.Min(Px(580), w);
            presenter.PreferredMinimumHeight = Math.Min(Px(590), h);
        }
        AppWindow.MoveAndResize(new RectInt32(work.X + (work.Width - w) / 2, work.Y + (work.Height - h) / 2, w, h));
        Layout(w / scale);
    }

    private static readonly string AppearanceFile = Path.Combine(Path.GetDirectoryName(Paths.Config)!, "window-theme.txt");

    private enum WindowScheme { Light, Dark, System }
    private WindowScheme scheme = ReadTheme();
    private readonly UISettings? systemColors;
    private DesktopThemeSettings? windowTheme;
    private bool watchingColors, watchingContrast;
    private readonly DispatcherQueue appearanceQueue;

    private static void ThemeDiagnostic(string operation, Exception e) =>
        Paths.Diagnostic($"窗口外观 · {operation}不可用，继续使用可用的系统配色。0x{e.HResult:X8} {e.Message}");

    private void StartThemeObservers()
    {
        // 明暗与高对比度是两个独立的可选通知源，任一不可用都不应阻止打开窗口。
        if (systemColors != null)
        {
            try
            {
                systemColors.ColorValuesChanged += SystemColorsChanged;
                watchingColors = true;
            }
            catch (Exception e) { ThemeDiagnostic("监听明暗变化", e); }
        }

        // WinUI 3 桌面窗口没有 UWP CoreWindow。使用当前 AppWindow 的桌面主题对象，
        // 并在窗口存活期间保留强引用。即使订阅失败也可在刷新时读取当前对比度。
        try
        {
            windowTheme = DesktopThemeSettings.CreateForWindowId(AppWindow.Id);
            windowTheme.Changed += ContrastChanged;
            watchingContrast = true;
        }
        catch (Exception e) { ThemeDiagnostic("监听对比度变化", e); }
    }

    private void StopThemeObservers()
    {
        if (watchingColors && systemColors != null)
        {
            watchingColors = false;
            try { systemColors.ColorValuesChanged -= SystemColorsChanged; }
            catch (Exception e) { ThemeDiagnostic("解除明暗监听", e); }
        }
        if (watchingContrast && windowTheme != null)
        {
            watchingContrast = false;
            try { windowTheme.Changed -= ContrastChanged; }
            catch (Exception e) { ThemeDiagnostic("解除对比度监听", e); }
        }
        windowTheme = null;
    }

    private static WindowScheme ReadTheme()
    {
        try
        {
            if (File.Exists(AppearanceFile))
                return File.ReadAllText(AppearanceFile).Trim() switch
                {
                    "Dark" => WindowScheme.Dark,
                    "System" => WindowScheme.System,
                    _ => WindowScheme.Light
                };
        }
        catch (Exception e) when (e is IOException or UnauthorizedAccessException) { Paths.Diagnostic("无法读取窗口配色。"); }
        return WindowScheme.Light;
    }

    private ElementTheme ResolveTheme()
    {
        if (scheme == WindowScheme.Light) return ElementTheme.Light;
        if (scheme == WindowScheme.Dark) return ElementTheme.Dark;
        // 取 Windows 的应用颜色而非当前窗口的颜色；浅色前景对应深色背景。
        if (systemColors != null)
        {
            try
            {
                var fg = systemColors.GetColorValue(UIColorType.Foreground);
                return 5 * fg.G + 2 * fg.R + fg.B > 8 * 128 ? ElementTheme.Dark : ElementTheme.Light;
            }
            catch (Exception e) { ThemeDiagnostic("读取应用前景色", e); }
        }
        return Application.Current.RequestedTheme == ApplicationTheme.Dark ? ElementTheme.Dark : ElementTheme.Light;
    }

    private void SystemColorsChanged(UISettings sender, object args)
    {
        // 事件可来自非 UI 线程。回到 UI 线程后再次检查选择，避免覆盖刚刚指定的明暗。
        appearanceQueue.TryEnqueue(() =>
        {
            if (!closing && scheme == WindowScheme.System) RefreshAppearance();
            else if (!closing && !watchingContrast) UpdateCaptionColors();
        });
    }

    private void ContrastChanged(DesktopThemeSettings sender, object args)
    {
        appearanceQueue.TryEnqueue(() =>
        {
            if (!closing) UpdateCaptionColors();
        });
    }

    private void UpdateCaptionColors()
    {
        if (!AppWindowTitleBar.IsCustomizationSupported()) return;
        var bar = AppWindow.TitleBar;
        bool dark = Shell.ActualTheme == ElementTheme.Dark;
        bar.PreferredTheme = dark ? TitleBarTheme.Dark : TitleBarTheme.Light;
        // 窗口处于非活动状态时也要能读出系统图标。悬停、按下和关闭键红底交给系统。
        // 查询失败时不覆盖系统标题栏颜色。XAML 高对比度资源仍由系统处理。
        bool contrast = true;
        try { if (windowTheme != null) contrast = windowTheme.HighContrast; }
        catch (Exception e) { ThemeDiagnostic("读取对比度", e); }
        bar.ButtonBackgroundColor = contrast ? null : Microsoft.UI.Colors.Transparent;
        bar.ButtonForegroundColor = contrast ? null : dark ? Windows.UI.Color.FromArgb(255, 242, 242, 242) : Windows.UI.Color.FromArgb(255, 32, 33, 36);
        bar.ButtonInactiveForegroundColor = contrast ? null : dark ? Windows.UI.Color.FromArgb(255, 164, 166, 173) : Windows.UI.Color.FromArgb(255, 109, 113, 124);
    }

    private void RefreshAppearance()
    {
        var theme = ResolveTheme();
        if (Shell.RequestedTheme != theme) Shell.RequestedTheme = theme;
        ApplyTheme();
    }

    private void ApplyTheme()
    {
        bool dark = Shell.ActualTheme == ElementTheme.Dark;
        var icon = scheme == WindowScheme.System ? "\uE770" : dark ? "\uE708" : "\uE706";
        var face = Line(Glyph(icon, 17), Glyph("\uE70D", 10));
        face.Spacing = 6;
        SwitchAppearance.Content = face;
        string current = scheme == WindowScheme.System ? "跟随系统" : dark ? "深色" : "浅色";
        string hint = $"窗口主题：{current}。选择浅色、深色或跟随系统";
        ToolTipService.SetToolTip(SwitchAppearance, hint);
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(SwitchAppearance, hint);
        SyncAppearanceMenu();
        UpdateCaptionColors();
        UpdateLogIcon();
    }

    private void ChangeAppearance(WindowScheme choice)
    {
        scheme = choice;
        RefreshAppearance();
        try
        {
            Directory.CreateDirectory(Path.GetDirectoryName(AppearanceFile)!);
            // 保存用户选择，不把跟随系统误存成此刻解析出的 Light 或 Dark。
            File.WriteAllText(AppearanceFile, scheme.ToString());
        }
        catch (Exception e) when (e is IOException or UnauthorizedAccessException)
        {
            ShowInfo("配色已切换", "本次窗口配色未能保存。", InfoBarSeverity.Warning);
        }
    }

    private void UpdateLogIcon() => SwitchLogTheme.Content =
        Glyph(LogCard.ActualTheme == ElementTheme.Dark ? "\uE706" : "\uE708", 17);

    private void Layout(double width)
    {
        int next = width < 700 ? 0 : width < 920 ? 1 : width < 1020 ? 2 : 3;
        if (widthBand == next) return;
        widthBand = next;
        compact = next != 3;
        ComputeText.Visibility = ComputeDivider.Visibility = next < 2 ? Visibility.Collapsed : Visibility.Visible;
        double tabPadding = next == 0 ? 7 : next == 1 ? 10 : 20;
        double side = next == 0 ? 12 : 20;
        Body.Margin = new Thickness(side, 0, side, 18);
        ConnectionChip.Padding = next == 0 ? new Thickness(8, 6, 8, 6) : new Thickness(12, 6, 12, 6);
        foreach (var icon in navigationIcons) icon.Visibility = next == 0 ? Visibility.Collapsed : Visibility.Visible;
        foreach (var button in navigationButtons)
            button.Padding = new Thickness(tabPadding, 7, tabPadding, 7);
        Body.ColumnSpacing = compact ? 0 : 16;
        Body.ColumnDefinitions[1].Width = compact ? new GridLength(0) : Star();
        Grid.SetRow(PageHost, compact ? 1 : 0);
        Grid.SetRowSpan(PageHost, compact ? 1 : 2);
        SelectPage();
    }

    private FrameworkElement Mount(FrameworkElement view)
    {
        view.Visibility = Visibility.Collapsed;
        PageHost.Children.Add(view);
        return view;
    }

    private void SelectPage()
    {
        foreach (var update in navigationStyles) update();
        bool logs = active == Section.Logs;
        bool wideLog = logs && !compact;
        bool logWasHidden = LogCard.Visibility == Visibility.Collapsed;
        PageHost.Visibility = logs ? Visibility.Collapsed : Visibility.Visible;
        LogCard.Visibility = compact && !logs ? Visibility.Collapsed : Visibility.Visible;
        foreach (var card in new[] { ControlCard, LogCard })
        {
            Grid.SetColumn(card, compact || logs ? 0 : 1);
            Grid.SetColumnSpan(card, wideLog ? 2 : 1);
        }
        ControlGrid.ColumnDefinitions[1].Width = wideLog ? Star(0.72) : new GridLength(0);
        ControlGrid.ColumnSpacing = wideLog ? 36 : 0;
        ControlGrid.RowSpacing = wideLog ? 0 : 13;
        Grid.SetRow(Buttons, wideLog ? 0 : 1);
        Grid.SetColumn(Buttons, wideLog ? 1 : 0);
        if (!logs)
        {
            var current = active switch
            {
                Section.Notices => noticePage ??= Mount(BuildNotices()),
                Section.Performance => performancePage ??= Mount(BuildPerformance()),
                _ => tasksPage
            };
            foreach (var page in PageHost.Children)
                page.Visibility = page == current ? Visibility.Visible : Visibility.Collapsed;
        }
        if (LogCard.Visibility == Visibility.Collapsed) DropReadingAnchor();
        if (logs || logWasHidden) FollowTail();
    }

    private void ShowInfo(string title, string message, InfoBarSeverity severity)
    {
        var text = message.Length > 200 ? message[..200] + "…" : message;
        if (Alert.IsOpen && Alert.Severity == severity && Alert.Title == title && Alert.Message == text) return;
        Alert.Title = title;
        Alert.Message = text;
        Alert.Severity = severity;
        if (!Alert.IsOpen) Alert.IsOpen = true;
    }

    private void SetState(RunState next, bool awaitingFinish = false)
    {
        runState = next;
        paused = next is RunState.Paused or RunState.NeedsAttention;
        // fatal 先于汇总和 finished：立即显示失败，但在工作线程真正退出前不可再次启动。
        stopping = next == RunState.Stopping || awaitingFinish;
        busy = paused || stopping || next is RunState.Starting or RunState.Connecting or RunState.Running;
        var (title, glyph, tone, detail) = next switch
        {
            RunState.Starting => ("正在启动", "\uE895", "Red", stageName),
            RunState.Connecting => ("正在连接", "\uE703", "Red", stageName),
            RunState.Running => ("运行中", "\uE768", "Red", stageName),
            RunState.Paused => ("已暂停", "\uE769", "Neutral", "点击“继续运行”恢复任务"),
            RunState.NeedsAttention => ("等待处理", "\uE7BA", "Wait", "处理完毕后，点击“继续运行”恢复任务"),
            RunState.Stopping => ("正在停止", "\uE71A", "Neutral", "正在结束当前任务"),
            RunState.Stopped => ("已停止", "\uE71A", "Neutral", "本轮已停止，可以重新选择任务"),
            RunState.Completed => ("任务执行结束", "\uE73E", "Good", balanceSummary ?? "本轮已结束，运行统计见日志"),
            RunState.Failed => ("运行异常", "\uEA39", "Error", "请查看日志中的错误详情"),
            _ => ("等待开始", "\uE917", "Neutral", "点击“开始运行”执行所选任务")
        };
        StateTitle.Text = title;
        StateBadge.Style = Look(tone + "Tile");
        StateIcon.Style = Look(tone + "Icon");
        StateIcon.Glyph = glyph;
        Stage.Text = detail;
        RunButton.Visibility = paused ? Visibility.Collapsed : Visibility.Visible;
        Buttons.ColumnDefinitions[0].Width = Star(paused ? 0.5 : 1.25);
        Buttons.ColumnDefinitions[1].Width = Star(paused ? 0.5 : 1);
        Grid.SetColumn(PauseButton, paused ? 0 : 1);
        Grid.SetColumnSpan(PauseButton, paused ? 2 : 1);
        PauseButton.Content = paused ? ButtonLabel("\uE768", "继续运行", 16) : ButtonLabel("\uE769", "暂停", 15);
        if (paused) PauseButton.Style = Look("AccentButtonStyle");
        else PauseButton.ClearValue(FrameworkElement.StyleProperty);
        PauseButton.IsEnabled = StopButton.IsEnabled = busy && !stopping;
        LockControls();
    }

    private async Task<bool> SendCommand(string op)
    {
        try
        {
            await engine.Send(op, op is "start" or "resume" ? prefs : null);
            return true;
        }
        catch (Exception e)
        {
            Paths.Diagnostic(e.ToString());
            const string failure = "无法与 Python 后端通信：";
            Log(failure + e.Message, source: LogLevel.Error, prefix: failure);
            ShowInfo("无法与 Python 后端通信", e.Message, InfoBarSeverity.Error);
            SetState(RunState.Failed, awaitingFinish: true);
            await engine.Release();
            Finished(RunState.Failed);
            return false;
        }
    }

    private async void StartClick(object sender, RoutedEventArgs args)
    {
        if (busy || configError) return;
        Alert.IsOpen = false;
        balanceSummary = null;
        stageName = "正在加载 Python 任务引擎";
        SetState(RunState.Starting);
        Log("开始运行所选任务。");
        await SendCommand("start");
    }

    private async void PauseClick(object sender, RoutedEventArgs args)
    {
        if (!busy || stopping) return;
        PauseButton.IsEnabled = false;
        if (paused) Alert.IsOpen = false;
        await SendCommand(paused ? "resume" : "pause");
    }

    private async void StopClick(object sender, RoutedEventArgs args) => await StopRun();

    private async Task StopRun()
    {
        if (stopping || !busy) return;
        Alert.IsOpen = false;
        SetState(RunState.Stopping);
        await SendCommand("stop");
    }

    private async void CheckClosing(AppWindow sender, AppWindowClosingEventArgs args)
    {
        if (!busy || closing) return;
        args.Cancel = true;
        if (exitAfterRun || closePrompt) return;
        closePrompt = true;
        try
        {
            var confirm = Modal("\uE7BA", "任务仍在运行", Label("停止当前任务并退出云贝任务助手？"), "停止并退出");
            if (await confirm.ShowAsync() != ContentDialogResult.Primary) return;
            exitAfterRun = true;
            if (busy) await StopRun();
            else Close();
        }
        catch (COMException) { /* 先关闭当前设置对话框。 */ }
        finally { closePrompt = false; }
    }

    private void Finished(RunState result)
    {
        connected = false;
        UpdateEnvironment();
        SetState(result);
        if (!prefs.KeepWarm || exitAfterRun) _ = engine.Release();
        if (exitAfterRun) Close();
    }

    private void Receive(string kind, JsonElement value)
    {
        if (closing) return;
        switch (kind)
        {
            case "log":
                Log(value.GetString()!, false);
                break;
            case "stage":
                stageName = value.GetString()!;
                if (runState is RunState.Starting or RunState.Connecting or RunState.Running)
                    Stage.Text = stageName;
                break;
            case "status":
                if (!busy || stopping) break;
                switch (value.GetString())
                {
                    case "正在连接" when !paused:
                        SetState(RunState.Connecting);
                        break;
                    case "运行中" when !paused || !PauseButton.IsEnabled:
                        // 已暂停时，只接受点击“继续运行”后的恢复回执。
                        SetState(RunState.Running);
                        break;
                    case "已暂停" when runState != RunState.NeedsAttention:
                        SetState(RunState.Paused);
                        break;
                }
                break;
            case "pause":
                if (busy && !stopping)
                {
                    SetState(RunState.NeedsAttention);
                    ShowInfo("任务需要处理", LogEntry.AlertText(value.GetString()!), InfoBarSeverity.Warning);
                }
                break;
            case "mumu_connection":
                connected = value[0].GetBoolean();
                UpdateEnvironment();
                break;
            case "notification":
            {
                bool ok = value[1].GetBoolean();
                string detail = value[2].GetString() ?? "";
                string prefix = ok ? "通知 · " : "通知 · 发送失败 · ";
                Log(prefix + detail, source: LogEntry.DeliveryLevel(ok, detail), prefix: prefix);
                break;
            }
            case "fatal":
                Log(value.GetString()!, source: LogLevel.Error, prefix: "程序遇到异常：");
                SetState(RunState.Failed, awaitingFinish: true);
                ShowInfo("运行异常", value.GetString()!, InfoBarSeverity.Error);
                break;
            case "invalid":
                ShowInfo("请检查任务设置", value.GetString()!, InfoBarSeverity.Warning);
                Log("设置有误 · " + value.GetString(), source: LogLevel.Warning, prefix: "设置有误 · ");
                Finished(RunState.Idle);
                break;
            case "finished":
                Finished(value.GetString() switch
                {
                    "已停止" => RunState.Stopped,
                    "任务执行结束" => RunState.Completed,
                    "运行异常" => RunState.Failed,
                    _ => RunState.Failed
                });
                break;
            case "exit":
                if (busy)
                {
                    const string unexpected = "Python 任务进程意外结束。";
                    Log(unexpected, source: LogLevel.Error, prefix: unexpected);
                    if (runState != RunState.Failed)
                        ShowInfo("后端意外退出", "请打开日志目录查看 winui.log，或运行 tools 文件夹内的 Setup.bat 修复环境。", InfoBarSeverity.Error);
                    Finished(RunState.Failed);
                }
                break;
        }
    }

    private void Log(string message, bool timestamp = true, LogLevel? source = null, string prefix = "")
    {
        // 引擎日志的前十个字符为 HH:mm:ss 和两个空格；保留其余内容的原始换行和缩进。
        bool stamped = !timestamp && message.Length >= 10 && message[2] == ':' && message[5] == ':'
                       && message[8] == ' ' && message[9] == ' ';
        var entry = new LogEntry(stamped ? $"[{message[..8]}]" : $"[{DateTime.Now:HH:mm:ss}]",
            stamped ? message[10..] : message, source, prefix);
        if (!timestamp && entry.Message.StartsWith("云贝余额净变化：", StringComparison.Ordinal))
            balanceSummary = entry.Message;
        if (lines.Count >= MaxLogEntries)
        {
            RememberReadingPosition();
            if (ReferenceEquals(readingAnchor?.Item, lines[0])) DropReadingAnchor();
            lines.RemoveAt(0);
        }
        lines.Add(entry);
        FollowTail();
    }

    private void FollowTail()
    {
        if (followScheduled || closing || Follow.IsChecked != true || LogCard.Visibility != Visibility.Visible) return;
        followScheduled = true;
        if (!DispatcherQueue.TryEnqueue(DispatcherQueuePriority.Low, () =>
        {
            followScheduled = false;
            if (!closing && lines.Count > 0 && Follow.IsChecked == true && LogCard.Visibility == Visibility.Visible)
                LogList.ScrollIntoView(lines[^1]);
        })) followScheduled = false;
    }

    private void FollowClick(object sender, RoutedEventArgs args)
    {
        DropReadingAnchor();
        FollowTail();
    }

    private void ClearClick(object sender, RoutedEventArgs args)
    {
        DropReadingAnchor();
        lines.Clear(); // 仅清空当前视图；不清除磁盘日志或本轮余额摘要。
    }

    private void ThemeClick(object sender, RoutedEventArgs args)
    {
        var next = LogCard.ActualTheme == ElementTheme.Dark ? ElementTheme.Light : ElementTheme.Dark;
        LogCard.RequestedTheme = next == Shell.ActualTheme ? ElementTheme.Default : next;
    }

    private void CopyClick(object sender, RoutedEventArgs args)
    {
        try
        {
            var data = new DataPackage();
            data.SetText(string.Join(Environment.NewLine, lines));
            Clipboard.SetContent(data);
            Clipboard.Flush();
            ShowInfo("已复制当前日志", $"{lines.Count} 条记录", InfoBarSeverity.Success);
        }
        catch (Exception e) { ShowInfo("复制失败", e.Message, InfoBarSeverity.Error); }
    }

    private void FolderClick(object sender, RoutedEventArgs args)
    {
        try
        {
            Directory.CreateDirectory(Paths.Logs);
            Process.Start(new ProcessStartInfo(Paths.Logs) { UseShellExecute = true });
        }
        catch (Exception e) { ShowInfo("无法打开日志目录", e.Message, InfoBarSeverity.Error); }
    }
}
