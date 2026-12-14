using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Shapes;

namespace Yunbei;

public sealed partial class MainWindow
{
    private readonly Grid Shell = new(), DragBar = new(), Body = new(), PageHost = new();
    private readonly Image Logo = new() { Width = 26, Height = 26 };
    private readonly StackPanel EnvironmentStrip = new()
    {
        Orientation = Orientation.Horizontal, Spacing = 10, VerticalAlignment = VerticalAlignment.Center
    };
    private readonly Ellipse ConnectionDot = new() { Width = 10, Height = 10 };
    private readonly TextBlock ConnectionText = Caption("", 13), ComputeText = Hint("");
    private readonly Border ConnectionChip = new(), ComputeDivider = new();
    private enum Section { Tasks, Performance, Notices, Logs }
    private Section active;
    private readonly List<Action> navigationStyles = new();
    private readonly List<FontIcon> navigationIcons = new();
    private readonly List<Button> navigationButtons = new();
    private readonly Button SwitchAppearance = new();
    private readonly InfoBar Alert = new() { IsOpen = false, Margin = new Thickness(20, 0, 20, 10) };
    private readonly Border ControlCard = new(), LogCard = new(), StateBadge = new();
    private readonly FontIcon StateIcon = Glyph("\uE917", 24);
    private readonly Grid ControlGrid = new() { RowSpacing = 13 }, Buttons = new() { ColumnSpacing = 10 };
    private readonly TextBlock StateTitle = Caption("等待开始", 20);
    private readonly TextBlock Stage = Hint(""), CountLabel = BodyText("", 13), Plan = BodyText(""), ChestPlan = BodyText(""), LogPath = Hint("");
    private readonly StackPanel SummaryLines = new() { Spacing = 5, VerticalAlignment = VerticalAlignment.Center };
    private readonly Grid ChestRow = new();
    private readonly Button RunButton = new(), PauseButton = new(), StopButton = new();
    private readonly CheckBox Follow = new()
    {
        Content = RowText("跟随最新", 13), IsChecked = true, MinWidth = 0, MinHeight = 32,
        Padding = new Thickness(8, 0, 0, 0),
        VerticalAlignment = VerticalAlignment.Center, VerticalContentAlignment = VerticalAlignment.Center
    };
    private readonly Button SwitchLogTheme = new();
    private readonly ListView LogList = new();

    private static GridLength Star(double weight = 1) => new(weight, GridUnitType.Star);

    private static void Rows(Grid grid, params GridLength[] heights)
    {
        foreach (var height in heights) grid.RowDefinitions.Add(new RowDefinition { Height = height });
    }

    private static void Columns(Grid grid, params GridLength[] widths)
    {
        foreach (var width in widths) grid.ColumnDefinitions.Add(new ColumnDefinition { Width = width });
    }

    private static void Place(Grid grid, FrameworkElement child, int row = 0, int column = 0)
    {
        if (row != 0) Grid.SetRow(child, row);
        if (column != 0) Grid.SetColumn(child, column);
        grid.Children.Add(child);
    }

    private Grid Tab(Section id, string glyph, string title)
    {
        var icon = Glyph(glyph, 18);
        var text = RowText(title, 15);
        var target = ActionButton("", (_, _) =>
        {
            if (active == id) return;
            active = id;
            SelectPage();
        }, true);
        target.Content = Line(icon, text);
        target.MinHeight = 42;
        target.VerticalAlignment = VerticalAlignment.Stretch;
        target.HorizontalAlignment = HorizontalAlignment.Stretch;
        AutomationProperties.SetName(target, title);
        var wash = new Border { Style = Look("ActiveTabTile"), Margin = new Thickness(0, 3, 0, 4) };
        var indicator = new Border { Style = Look("ActiveLine"), VerticalAlignment = VerticalAlignment.Bottom };
        var tab = new Grid();
        Place(tab, wash);
        Place(tab, target);
        Place(tab, indicator);
        navigationButtons.Add(target);
        navigationIcons.Add(icon);
        navigationStyles.Add(() =>
        {
            bool selected = id == active;
            indicator.Visibility = wash.Visibility = selected ? Visibility.Visible : Visibility.Collapsed;
            text.Style = selected ? Look("ActiveLabel") : null;
            icon.Style = selected ? Look("ActiveTabIcon") : null;
            AutomationProperties.SetItemStatus(target, selected ? "已选中" : "");
        });
        return tab;
    }

    private void BuildWindow()
    {
        Title = "云贝任务助手";
        Shell.RequestedTheme = ResolveTheme();
        Shell.Style = Look("Screen");
        Rows(Shell, new GridLength(46), GridLength.Auto, GridLength.Auto, Star());
        App.Stage = "标题栏和导航";
        DragBar.Padding = new Thickness(22, 0, 154, 0);
        DragBar.Background = new SolidColorBrush(Microsoft.UI.Colors.Transparent);
        var version = Hint("v0.2.14");
        version.FontSize = 12;
        var brand = Line(Logo, Caption(Title), Tag(version));
        brand.Spacing = 11;
        Place(DragBar, brand);
        Place(Shell, DragBar);

        var tabs = Line(Tab(Section.Tasks, "\uE73A", "任务设置"), Tab(Section.Performance, "\uE770", "连接与性能"),
                        Tab(Section.Notices, "\uEA8F", "通知"), Tab(Section.Logs, "\uE8A5", "日志"));
        tabs.Spacing = 3;
        tabs.VerticalAlignment = VerticalAlignment.Stretch;
        foreach (var update in navigationStyles) update();
        ComputeDivider.Width = 1;
        ComputeDivider.Height = 16;
        ComputeDivider.Style = Look("SettingsRule");
        EnvironmentStrip.Children.Add(ConnectionDot);
        EnvironmentStrip.Children.Add(ConnectionText);
        EnvironmentStrip.Children.Add(ComputeDivider);
        EnvironmentStrip.Children.Add(ComputeText);
        ConnectionChip.Style = Look("InnerCard");
        ConnectionChip.VerticalAlignment = VerticalAlignment.Center;
        ConnectionChip.Padding = new Thickness(12, 6, 12, 6);
        ConnectionChip.Child = EnvironmentStrip;
        var menu = new MenuFlyout();
        void AddTheme(string label, WindowScheme choice)
        {
            var option = new RadioMenuFlyoutItem
            {
                Text = label, GroupName = "YunbeiWindowScheme", IsChecked = scheme == choice
            };
            option.Click += (_, _) => ChangeAppearance(choice);
            menu.Items.Add(option);
        }
        AddTheme("浅色", WindowScheme.Light);
        AddTheme("深色", WindowScheme.Dark);
        AddTheme("跟随系统", WindowScheme.System);
        SwitchAppearance.MinWidth = 0;
        SwitchAppearance.Width = 50;
        SwitchAppearance.Height = 32;
        SwitchAppearance.Padding = new Thickness(0);
        SwitchAppearance.CornerRadius = new CornerRadius(7);
        // 与同栏导航及日志工具一致：常态透明，仅悬停和按下时显示当前主题的底色。
        UseToolbarButton(SwitchAppearance);
        SwitchAppearance.Flyout = menu;
        menu.Opening += (_, _) => SyncAppearanceMenu();
        var navigation = Split(tabs, Line(SwitchAppearance, ConnectionChip));
        navigation.MinHeight = 52;
        Place(Shell, new Border
        {
            Style = Look("NavStrip"), Padding = new Thickness(20, 0, 20, 0),
            Margin = new Thickness(0, 0, 0, 16), Child = navigation
        }, 1);
        UseInfoPalette(Alert);
        Place(Shell, Alert, 2);

        Columns(Body, Star(1.22), Star());
        Rows(Body, GridLength.Auto, Star());
        Body.Margin = new Thickness(20, 0, 20, 18);
        Body.ColumnSpacing = 16;
        Body.RowSpacing = 14;
        Grid.SetRowSpan(PageHost, 2);
        Place(Body, PageHost);
        App.Stage = "任务控制区";
        BuildControlCard();
        Place(Body, ControlCard, column: 1);
        App.Stage = "日志面板";
        BuildLogCard();
        Place(Body, LogCard, 1, 1);
        Place(Shell, Body, 3);
        Content = Shell;
    }

    private void SyncAppearanceMenu()
    {
        if (SwitchAppearance.Flyout is not MenuFlyout menu) return;
        var theme = Shell.ActualTheme;
        menu.MenuFlyoutPresenterStyle = Look(theme == ElementTheme.Dark ? "AppearanceMenuDark" : "AppearanceMenuLight");
        foreach (var item in menu.Items) item.RequestedTheme = theme;
    }

    private void BuildControlCard()
    {
        var header = new Grid { ColumnSpacing = 14 };
        Columns(header, GridLength.Auto, Star(), GridLength.Auto);
        StateBadge.Width = StateBadge.Height = 50;
        StateBadge.CornerRadius = new CornerRadius(25);
        StateBadge.Child = StateIcon;
        StateBadge.Style = Look("NeutralTile");
        StateIcon.Style = Look("NeutralIcon");
        Place(header, StateBadge);
        Stage.MaxLines = 1;
        Stage.TextWrapping = TextWrapping.NoWrap;
        Stage.TextTrimming = TextTrimming.CharacterEllipsis;
        var state = Stack(2, StateTitle, Stage);
        state.VerticalAlignment = VerticalAlignment.Center;
        Place(header, state, column: 1);
        Place(header, Tag(CountLabel), column: 2);
        var summaryArea = new Border { MinHeight = 47, Child = SummaryLines };
        var taskRow = new Grid();
        // 以实际字号留足两行的空间，单行时由容器居中，切换不改变按钮位置。
        taskRow.SizeChanged += (_, e) =>
        {
            if (e.NewSize.Height > 0 && e.NewSize.Height != e.PreviousSize.Height)
                summaryArea.MinHeight = e.NewSize.Height * 2 + SummaryLines.Spacing;
        };
        void AddSummaryLine(Grid row, TextBlock line, string icon)
        {
            line.MinHeight = 21;
            line.TextTrimming = TextTrimming.CharacterEllipsis;
            row.ColumnSpacing = 12;
            Columns(row, GridLength.Auto, Star());
            Place(row, Glyph(icon, 17));
            Place(row, line, column: 1);
            SummaryLines.Children.Add(row);
        }
        AddSummaryLine(taskRow, Plan, "\uE9D5");
        AddSummaryLine(ChestRow, ChestPlan, "\uF133");

        Columns(Buttons, Star(1.25), Star(), Star());
        RunButton.Content = ButtonLabel("\uE768", "开始运行", 16);
        UseRoseAccent(RunButton, whiteAction: true);
        RunButton.Click += StartClick;
        UseRoseAccent(PauseButton, setButtonStyle: false, whiteAction: true);
        PauseButton.Content = ButtonLabel("\uE769", "暂停", 15);
        PauseButton.Click += PauseClick;
        StopButton.Content = ButtonLabel("\uE71A", "停止", 15);
        StopButton.Click += StopClick;
        UseNeutralButtons(StopButton);
        PauseButton.IsEnabled = StopButton.IsEnabled = false;
        int column = 0;
        foreach (Button button in new[] { RunButton, PauseButton, StopButton })
        {
            button.MinHeight = 42;
            button.Padding = new Thickness(5, 4, 5, 5);
            button.CornerRadius = new CornerRadius(8);
            button.HorizontalAlignment = HorizontalAlignment.Stretch;
            Place(Buttons, button, column: column++);
        }
        ControlCard.Style = Look("PanelCard");
        ControlCard.Padding = new Thickness(18, 15, 18, 16);
        Columns(ControlGrid, Star(), new GridLength(0));
        Rows(ControlGrid, GridLength.Auto, GridLength.Auto);
        Place(ControlGrid, Stack(13, header, Rule(), summaryArea));
        Place(ControlGrid, Buttons, 1);
        Buttons.VerticalAlignment = VerticalAlignment.Center;
        ControlCard.Child = ControlGrid;
    }

    private static Button Tool(Button button, string glyph, string help, RoutedEventHandler action)
    {
        UseToolbarButton(button);
        button.Width = 34;
        button.Height = 32;
        button.MinWidth = 0;
        button.Padding = new Thickness(0);
        button.Content = Glyph(glyph, 17);
        button.Click += action;
        ToolTipService.SetToolTip(button, help);
        AutomationProperties.SetName(button, help);
        return button;
    }

    private void BuildLogCard()
    {
        var panel = new Grid();
        Rows(panel, GridLength.Auto, Star(), GridLength.Auto);
        UseRoseAccent(Follow);
        AutomationProperties.SetName(Follow, "跟随最新");
        Follow.Click += FollowClick;
        var tools = Line(Follow,
            Tool(SwitchLogTheme, "\uE708", "切换日志配色", ThemeClick),
            Tool(new Button(), "\uE8C8", "复制当前日志", CopyClick),
            Tool(new Button(), "\uE74D", "清空当前日志", ClearClick));
        tools.Spacing = 3;
        var top = Split(Heading("\uE8A5", "运行日志"), tools);
        top.Margin = new Thickness(16, 8, 10, 7);
        Place(panel, Stack(0, top, Rule()));
        LogList.SelectionMode = ListViewSelectionMode.None;
        LogList.Padding = new Thickness(0, 6, 0, 7);
        LogList.ItemContainerStyle = Look("LogRow");
        LogList.ItemTemplateSelector = new LogTemplateSelector(Resource<DataTemplate>);
        if (Resource<ItemsPanelTemplate>("LogPanel") is { } panelTemplate) LogList.ItemsPanel = panelTemplate;
        // 长时间运行后会连续移首、补尾；仅禁用日志容器的进场/增删/重排动画与占位闪烁。
        LogList.ItemContainerTransitions = new Microsoft.UI.Xaml.Media.Animation.TransitionCollection();
        LogList.ShowsScrollingPlaceholders = false;
        LogList.Loaded += (_, _) => FindLogViewer();
        LogList.Unloaded += LogUnloaded;
        ScrollViewer.SetHorizontalScrollMode(LogList, ScrollMode.Disabled);
        ScrollViewer.SetHorizontalScrollBarVisibility(LogList, ScrollBarVisibility.Disabled);
        Place(panel, LogList, 1);
        var footer = new Grid { ColumnSpacing = 8, Margin = new Thickness(16, 8, 10, 9) };
        Columns(footer, GridLength.Auto, GridLength.Auto, Star(), GridLength.Auto);
        Place(footer, Glyph("\uE8B7"));
        Place(footer, Hint("日志目录"), column: 1);
        LogPath.FontSize = 12;
        LogPath.TextWrapping = TextWrapping.NoWrap;
        LogPath.TextTrimming = TextTrimming.CharacterEllipsis;
        Place(footer, LogPath, column: 2);
        Place(footer, IconAction("\uE8A7", "打开目录", FolderClick), column: 3);
        Place(panel, Stack(0, Rule(), footer), 2);
        LogCard.Style = Look("PanelCard");
        LogCard.Padding = new Thickness(0);
        LogCard.Child = panel;
        LogCard.ActualThemeChanged += (_, _) => UpdateLogIcon();
    }
}
