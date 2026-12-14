using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Automation;

namespace Yunbei;

public sealed partial class MainWindow
{
    private readonly List<CheckBox> tasks = new();
    private readonly List<Control> lockedDuringRun = new();
    private readonly List<Control> connectionEditors = new();
    private readonly List<Action> refreshOptions = new();
    private FrameworkElement? tasksPage, performancePage, noticePage;
    private bool bulkChange;

    private Border BuildTasks()
    {
        var selectAll = IconAction("\uE73A", "全选", (_, _) => SelectTasks(true));
        var clear = IconAction("\uE74D", "清空", (_, _) => SelectTasks(false));
        var client = IconAction("\uE713", "客户端设置", PcSettings);
        lockedDuringRun.AddRange([selectAll, clear, client]);

        CheckBox TaskBox(string name, bool value, Action<bool> setter)
        {
            var box = Check(name, value, on =>
            {
                setter(on);
                if (!bulkChange) UpdateSummary();
            });
            tasks.Add(box);
            lockedDuringRun.Add(box);
            return box;
        }

        var pc = TaskBox("电脑端签到与乐签打卡", prefs.PcSignin, v => prefs.PcSignin = v);
        var rating = TaskBox("音乐合伙人歌曲评定", prefs.Rating, v => prefs.Rating = v);
        var count = Choice("评定数量", ["每日 5 首", "继续评满（最多 23 首）"],
            prefs.RatingCount == 5 ? 0 : 1, i => prefs.RatingCount = i == 0 ? 5 : 23);
        var stars = Range("总星级", "星", 1, 5, prefs.RatingStarMin, prefs.RatingStarMax,
                          v => prefs.RatingStarMin = v, v => prefs.RatingStarMax = v);
        var listen = Range("听歌时长", "秒", 15, 3600, prefs.RatingListenMin, prefs.RatingListenMax,
                           v => prefs.RatingListenMin = v, v => prefs.RatingListenMax = v);
        var explore = TaskBox("探索小众歌曲", prefs.Explore, v => prefs.Explore = v);
        var wait = Range("每首等待", "秒", 1, 3600, prefs.ExploreMin, prefs.ExploreMax,
                         v => prefs.ExploreMin = v, v => prefs.ExploreMax = v);
        var reserve = TaskBox("预约领云贝", prefs.Reserve, v => prefs.Reserve = v);
        var videos = TaskBox("看视频赚云贝红包", prefs.Packets, v => prefs.Packets = v);
        var chest = TaskBox("云贝宝箱", prefs.Chest, v => prefs.Chest = v);
        var mode = Choice("宝箱领取方式", ["直接领取", "看视频领取"], prefs.ChestMode == "direct" ? 0 : 1,
                          i => { prefs.ChestMode = i == 0 ? "direct" : "video"; UpdateSummary(); });
        var timing = Choice("宝箱处理时机", ["当前任务完成后", "发现后立即处理"], prefs.ChestTiming == "immediate" ? 1 : 0,
                            i => { prefs.ChestTiming = i == 0 ? "after_task" : "immediate"; UpdateSummary(); });

        Border TaskCard(CheckBox box, string glyph, FrameworkElement? detail = null, Button? action = null)
        {
            string title = AutomationProperties.GetName(box);
            var heading = Line(Tile(glyph), Caption(title, inheritInk: true));
            heading.Spacing = 12;
            heading.Margin = new Thickness(6, 0, 0, 0);
            box.Content = heading;
            if (detail == null)
                return Inset(action == null ? box : Split(box, action), 16, 10);

            var options = new ContentControl
            {
                Content = detail, Margin = new Thickness(41, 10, 0, 3),
                HorizontalContentAlignment = HorizontalAlignment.Stretch, IsTabStop = false
            };
            refreshOptions.Add(() => options.IsEnabled = !busy && box.IsChecked == true);
            var fold = new Button();
            Tool(fold, "\uE70E", "折叠" + title + "设置", (_, _) =>
            {
                bool expand = options.Visibility == Visibility.Collapsed;
                options.Visibility = expand ? Visibility.Visible : Visibility.Collapsed;
                fold.Content = Glyph(expand ? "\uE70E" : "\uE70D", 17);
                string hint = (expand ? "折叠" : "展开") + title + "设置";
                AutomationProperties.SetName(fold, hint);
                ToolTipService.SetToolTip(fold, hint);
            });
            return Inset(Stack(0, Split(box, fold), options), 16, 10);
        }

        static Grid Option(string name, Grid buttons)
        {
            buttons.MaxWidth = 360;
            buttons.HorizontalAlignment = HorizontalAlignment.Left;
            return FormRow(name, buttons);
        }
        var header = Split(Heading("\uE9D5", "任务清单"), Line(selectAll, clear));
        var content = Stack(10,
            TaskCard(pc, "\uE770", action: client),
            TaskCard(rating, "\uEC4F", Stack(10, Option("评定数量", count), stars, listen)),
            TaskCard(explore, "\uECCD", wait),
            TaskCard(reserve, "\uE787"),
            TaskCard(videos, "\uE714"),
            TaskCard(chest, "\uF133", Stack(10, Option("领取方式", mode), Option("处理时机", timing))));
        return PageFrame(Stack(11, header, Rule()), content);
    }

    private void SelectTasks(bool select)
    {
        bulkChange = true;
        foreach (var t in tasks) t.IsChecked = select;
        bulkChange = false;
        UpdateSummary();
    }

    private void UpdateSummary()
    {
        var names = new[] { "电脑签到", "歌曲评定", "探索小众", "预约云贝", "视频红包", "云贝宝箱" };
        var selected = tasks.Select((c, i) => c.IsChecked == true ? names[i] : null)
                            .Where(n => n != null).ToList();
        CountLabel.Text = $"已选 {selected.Count} 项";
        string main = selected.Count == 0 ? "选择一项任务后即可开始。" :
            string.Join(" → ", prefs.Chest && selected.Count > 1 ? selected.SkipLast(1) : selected);
        string extra = "";
        if (prefs.Chest)
        {
            var timing = prefs.ChestTiming == "immediate" ? "发现后立即处理" : "当前任务完成后处理";
            var mode = prefs.ChestMode == "direct" ? "直接领取" : "看视频领取";
            extra = (selected.Count > 1 ? "云贝宝箱  ·  " : "") + mode + "  ·  " + timing;
        }
        Plan.Text = main;
        ChestPlan.Text = extra;
        ChestRow.Visibility = prefs.Chest ? Visibility.Visible : Visibility.Collapsed;
        ToolTipService.SetToolTip(SummaryLines, extra.Length == 0 ? main : main + "\n" + extra);
        RefreshAvailability();
    }

    // 运行/暂停等状态只影响能否操作，不必重新拼接任务计划或重设提示。
    private void RefreshAvailability()
    {
        RunButton.IsEnabled = !busy && !configError && tasks.Any(c => c.IsChecked == true);
        foreach (var refresh in refreshOptions) refresh();
    }

    private void LockControls()
    {
        foreach (var editor in lockedDuringRun) editor.IsEnabled = !busy;
        foreach (var editor in connectionEditors) editor.IsEnabled = !busy || paused;
        RefreshAvailability();
    }

    private void UpdateEnvironment()
    {
        string instance = $"MuMu #{prefs.Instance}  " + (connected ? "已连接" : "未连接");
        string compute = $"OCR {prefs.OcrThreads} 线程 · {(prefs.UseGpu ? "GPU" : "CPU")}  ·  ADB {(prefs.UiNodes ? "开" : "关")}";
        ConnectionText.Text = instance;
        ComputeText.Text = compute;
        ToolTipService.SetToolTip(ConnectionChip, instance + "\n" + compute);
        ConnectionDot.Style = Look(connected ? "ConnectionOn" : "ConnectionOff");
    }

    // 让分隔线之间和首尾两行具有相同中心线。不要在列表外再加只落在首尾的竖向留白。
    private const double PerformanceRowHeight = 46;

    private static Border SettingsGroup(string glyph, string title, params Grid[] rows)
    {
        var list = new StackPanel();
        foreach (var row in rows)
        {
            if (list.Children.Count > 0) list.Children.Add(Rule());
            row.MinHeight = PerformanceRowHeight;
            row.VerticalAlignment = VerticalAlignment.Center;
            list.Children.Add(row);
        }
        var heading = Heading(glyph, title);
        heading.Margin = new Thickness(7, 0, 0, 0);
        return new Border { Style = Look("PanelCard"), Child = Stack(10, heading, Inset(list, 14, 0)) };
    }

    private static Grid Setting(string icon, string title, FrameworkElement? control = null,
                                ToggleSwitch? toggle = null, double labelWidth = 0)
    {
        var row = new Grid { ColumnSpacing = 12, VerticalAlignment = VerticalAlignment.Center };
        var label = BodyText(title);
        label.MinWidth = labelWidth;
        Columns(row, new GridLength(22), control == null ? Star() : GridLength.Auto,
                control == null ? GridLength.Auto : Star(), GridLength.Auto);
        Place(row, Glyph(icon, 18));
        Place(row, label, column: 1);
        if (control != null)
        {
            control.HorizontalAlignment = HorizontalAlignment.Left;
            control.VerticalAlignment = VerticalAlignment.Center;
            Place(row, control, column: 2);
        }
        if (toggle != null) Place(row, toggle, column: 3);
        return row;
    }

    private static Grid TimePair(string icon1, string left, ContentControl first, string icon2, string right, ContentControl second)
    {
        static Grid Time(string glyph, string title, ContentControl control)
        {
            control.Width = 98;
            var value = Line(control, BodyText("秒"));
            value.Spacing = 6;
            var cell = new Grid { ColumnSpacing = 7, MinHeight = PerformanceRowHeight };
            Columns(cell, new GridLength(22), Star(), GridLength.Auto);
            Place(cell, Glyph(glyph, 17));
            Place(cell, BodyText(title), column: 1);
            Place(cell, value, column: 2);
            return cell;
        }
        var pair = AdaptiveGrid([Time(icon1, left, first), Time(icon2, right, second)], 2, 228, 0);
        pair.ColumnSpacing = 16;
        return pair;
    }

    private ScrollViewer BuildPerformance()
    {
        T Lock<T>(T control) where T : Control { lockedDuringRun.Add(control); return control; }
        var path = Input("MuMu 安装目录", prefs.Path, "选择 MuMu 安装目录");
        path.TextChanged += (_, _) => prefs.Path = path.Text.Trim().Trim('"');
        var directory = new ContentControl { Content = Browse(path), HorizontalContentAlignment = HorizontalAlignment.Stretch,
            VerticalAlignment = VerticalAlignment.Center, IsTabStop = false };
        var instance = Number("多开实例编号", prefs.Instance, 0, 99, v => { prefs.Instance = v; UpdateEnvironment(); });
        var adb = IconAction("\uE713", "ADB 设置", AdbSettings);
        connectionEditors.AddRange([directory, instance, adb]);

        var automatic = Lock(Switch("自动准备 MuMu", prefs.MumuAuto, v => { prefs.MumuAuto = v; UpdateSummary(); }));
        var wait = Number("自动启动等待上限", prefs.MumuStartTimeout, 10, 600, v => prefs.MumuStartTimeout = v);
        refreshOptions.Add(() => wait.IsEnabled = prefs.MumuAuto && !busy);
        var close = Lock(Switch("完成后关闭当前实例", prefs.MumuCloseAfter, v => prefs.MumuCloseAfter = v));
        var load = Lock(Number("页面加载上限", prefs.LoadTimeout, 10, 180, v => prefs.LoadTimeout = v));
        var settle = Lock(Number("操作后等待", prefs.SettleSeconds, 1, 30, v => prefs.SettleSeconds = v));
        var review = Lock(Switch("异常自动复核", prefs.AutoReview, v => { prefs.AutoReview = v; UpdateSummary(); }));
        var seconds = Number("复核时长", prefs.ReviewSeconds, 1, 30, v => prefs.ReviewSeconds = v);
        refreshOptions.Add(() => seconds.IsEnabled = prefs.AutoReview && !busy);

        var nodes = Lock(Switch("用 ADB 读取控件", prefs.UiNodes, v => { prefs.UiNodes = v; UpdateEnvironment(); }));
        var threads = Lock(Number("OCR 线程数", prefs.OcrThreads, 1, 8, v => { prefs.OcrThreads = v; UpdateEnvironment(); }));
        var gpu = Lock(Switch("GPU 加速", prefs.UseGpu, v => { prefs.UseGpu = v; UpdateEnvironment(); }));
        var help = IconAction("\uE946", "使用说明", async (_, _) =>
        {
            var info = Label("先退出云贝任务助手，在 tools 文件夹运行 Install-GPU.bat，安装完成后重新打开助手并启用 GPU 加速。");
            info.Width = 394;
            await Modal("\uEEA1", "DirectML 加速", info, "知道了", false).ShowAsync();
        });
        var power = Lock(Switch("运行时阻止系统自动休眠", prefs.PreventSleep, v => prefs.PreventSleep = v));
        var keep = Lock(Switch("保留 OCR 模型", prefs.KeepWarm, v =>
        {
            prefs.KeepWarm = v;
            if (!v && !busy) _ = engine.Release();
        }));
        var location = new Grid { ColumnSpacing = 12 };
        var locationLabel = BodyText("安装目录");
        locationLabel.MinWidth = 120;
        Columns(location, new GridLength(22), GridLength.Auto, Star());
        Place(location, Glyph("\uE8B7", 18));
        Place(location, locationLabel, column: 1);
        Place(location, directory, column: 2);

        var page = Scroller(Stack(10,
            SettingsGroup("\uE770", "模拟器连接", location,
                Setting("\uE81E", "实例编号", instance, labelWidth: 120),
                Setting("\uE7E8", "自动准备 MuMu", toggle: automatic),
                Setting("\uE7E8", "任务完成后关闭当前实例", toggle: close)),
            SettingsGroup("\uE917", "等待与复核",
                TimePair("\uE768", "启动上限", wait, "\uE9F5", "加载上限", load),
                TimePair("\uE7C9", "操作等待", settle, "\uF13E", "复核时长", seconds),
                Setting("\uE895", "异常自动复核", toggle: review)),
            SettingsGroup("\uEEA1", "识别与性能",
                Setting("\uE8FF", "OCR 线程数", threads, labelWidth: 154),
                Setting("\uE756", "用 ADB 读取控件", adb, nodes, 154),
                Setting("\uE950", "GPU 加速 · DirectML", help, gpu, 154),
                Setting("\uE708", "运行时阻止系统自动休眠", toggle: power),
                Setting("\uEDA2", "任务结束后保留 OCR 模型", toggle: keep))));
        LockControls();
        return page;
    }
}
