using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Controls.Primitives;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Automation;
using Windows.Globalization.NumberFormatting;
using Pickers = Microsoft.Windows.Storage.Pickers;

namespace Yunbei;

public sealed partial class MainWindow
{
    private static T? Resource<T>(string key) where T : class
    {
        // 样式和画刷可能在首次取用时才解析。失败时让控件使用默认外观。
        try
        {
            var resources = Application.Current.Resources;
            return resources.TryGetValue(key, out var value) ? value as T : null;
        }
        catch (Exception e)
        {
            Paths.Diagnostic($"加载界面资源 {key} 失败，改用默认外观。0x{e.HResult:X8} {e.Message}");
            return null;
        }
    }

    private static Style? Look(string key) => Resource<Style>(key);
    private static TextBlock Label(string text) => new() { Text = text, Style = Look("BodyLabel"), VerticalAlignment = VerticalAlignment.Center, TextWrapping = TextWrapping.Wrap };
    private static TextBlock Hint(string text) => new() { Text = text, Style = Look("Muted") };
    private static FontIcon Glyph(string glyph, double size = 16) => new()
    {
        Glyph = glyph, FontSize = size, VerticalAlignment = VerticalAlignment.Center,
        HorizontalAlignment = HorizontalAlignment.Center
    };
    private static StackPanel Stack(double space, params UIElement[] children)
    {
        var box = new StackPanel { Spacing = space };
        foreach (var child in children) box.Children.Add(child);
        return box;
    }

    private static StackPanel Line(params UIElement[] children)
    {
        var line = Stack(8, children);
        line.Orientation = Orientation.Horizontal;
        line.VerticalAlignment = VerticalAlignment.Center;
        return line;
    }

    private static Grid Split(UIElement left, FrameworkElement right)
    {
        var grid = new Grid { ColumnSpacing = 10 };
        grid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        grid.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        Grid.SetColumn(right, 1);
        grid.Children.Add(left);
        grid.Children.Add(right);
        return grid;
    }

    private static StackPanel Heading(string icon, string text) =>
        Line(Glyph(icon, 20), Caption(text, 18));

    private static Border Card(params UIElement[] rows) =>
        new() { Style = Look("PanelCard"), Child = Stack(10, rows) };

    private static ScrollViewer Scroller(UIElement content) => new()
    {
        Content = new Border { Child = content, Padding = new Thickness(0, 0, 6, 1) },
        HorizontalContentAlignment = HorizontalAlignment.Stretch,
        HorizontalScrollMode = ScrollMode.Disabled, VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
        VerticalScrollMode = ScrollMode.Auto
    };

    private static Button ActionButton(string text, RoutedEventHandler handler, bool subtle = false)
    {
        var b = new Button { Content = text, VerticalAlignment = VerticalAlignment.Center,
            VerticalContentAlignment = VerticalAlignment.Center, CornerRadius = new CornerRadius(7), MinWidth = 0 };
        if (subtle) UseToolbarButton(b);
        else UseNeutralButtons(b);
        b.Click += handler;
        return b;
    }

    private static CheckBox Check(string text, bool value, Action<bool> changed)
    {
        var box = new CheckBox
        {
            Content = RowText(text), IsChecked = value, MinHeight = 32, MinWidth = 0,
            VerticalAlignment = VerticalAlignment.Center, VerticalContentAlignment = VerticalAlignment.Center,
            Padding = new Thickness(8, 0, 0, 0)
        };
        UseRoseAccent(box);
        AutomationProperties.SetName(box, text);
        box.Checked += (_, _) => changed(true);
        box.Unchecked += (_, _) => changed(false);
        return box;
    }

    private static ToggleSwitch Switch(string name, bool value, Action<bool> changed)
    {
        var toggle = new ToggleSwitch
        {
            IsOn = value, OnContent = "", OffContent = "", MinWidth = 0,
            VerticalAlignment = VerticalAlignment.Center, HorizontalAlignment = HorizontalAlignment.Right,
            VerticalContentAlignment = VerticalAlignment.Center, Padding = new Thickness(0)
        };
        UseRoseAccent(toggle);
        AutomationProperties.SetName(toggle, name);
        toggle.Toggled += (_, _) => changed(toggle.IsOn);
        return toggle;
    }

    private static ContentControl Number(string name, int value, int min, int max, Action<int> changed)
    {
        var number = new NumberBox
        {
            MinWidth = 0, Minimum = min, Maximum = max, SmallChange = 1,
            LargeChange = max <= 10 ? 1 : 5, Value = value, SpinButtonPlacementMode = NumberBoxSpinButtonPlacementMode.Hidden,
            NumberFormatter = new DecimalFormatter { IntegerDigits = 1, FractionDigits = 0 },
            CornerRadius = new CornerRadius(6, 0, 0, 6),
            MinHeight = 32, VerticalAlignment = VerticalAlignment.Center, VerticalContentAlignment = VerticalAlignment.Center,
            HorizontalAlignment = HorizontalAlignment.Stretch
        };
        UseEditorPalette(number);
        AutomationProperties.SetName(number, name);

        // 数值输入和两枚箭头各占固定区域。编辑时的清除键留在输入区域内。
        RepeatButton Step(int delta, string glyph, string action)
        {
            var button = new RepeatButton
            {
                MinWidth = 0, MinHeight = 0, Padding = new Thickness(0),
                BorderThickness = new Thickness(0), Background = new SolidColorBrush(Microsoft.UI.Colors.Transparent),
                HorizontalAlignment = HorizontalAlignment.Stretch, VerticalAlignment = VerticalAlignment.Stretch,
                CornerRadius = new CornerRadius(3), IsTabStop = false,
                Content = new FontIcon { Glyph = glyph, FontSize = 10 }, Delay = 400, Interval = 85
            };
            UseStepperPalette(button);
            AutomationProperties.SetName(button, action + name);
            button.Click += (_, _) =>
            {
                int current = int.TryParse(number.Text, out int typed) ? Math.Clamp(typed, min, max) : value;
                number.Value = Math.Clamp(current + delta, min, max);
            };
            return button;
        }

        var arrows = new Grid { Width = 28, MinHeight = 32 };
        Rows(arrows, Star(), Star());
        Place(arrows, Step(1, "\uE70E", "增加"));
        Place(arrows, Step(-1, "\uE70D", "减少"), 1);
        var end = new Border { Style = Look("StepperEnd"), Child = arrows };
        // 步进区和编辑区是一块底色。跟随原生输入状态，不依赖应用级同名资源的查找次序。
        bool over = false, focused = false;
        void SyncStepper()
        {
            string style = !number.IsEnabled ? "StepperEndDisabled" :
                focused ? "StepperEndFocused" : over ? "StepperEndHover" : "StepperEnd";
            end.Style = Look(style);
        }
        number.IsEnabledChanged += (_, _) => SyncStepper();
        number.GotFocus += (_, _) => { focused = true; SyncStepper(); };
        number.LostFocus += (_, _) => { focused = false; SyncStepper(); };
        number.PointerEntered += (_, _) => { over = true; SyncStepper(); };
        number.PointerExited += (_, _) => { over = false; SyncStepper(); };
        var layout = Split(number, end);
        layout.ColumnSpacing = 0;
        number.ValueChanged += (_, args) =>
        {
            double v = double.IsNaN(args.NewValue) ? value : args.NewValue;
            int next = (int)Math.Clamp(Math.Round(v), min, max);
            if (number.Value != next) number.Value = next;
            if (value == next) return;
            value = next;
            changed(value);
        };
        return new ContentControl
        {
            Content = layout, Width = 112, MinWidth = 0, Padding = new Thickness(0), IsTabStop = false,
            HorizontalContentAlignment = HorizontalAlignment.Stretch, VerticalAlignment = VerticalAlignment.Center,
            VerticalContentAlignment = VerticalAlignment.Center
        };
    }

    private static Grid Choice(string name, string[] choices, int index, Action<int> changed)
    {
        var group = new Grid { ColumnSpacing = 9 };
        AutomationProperties.SetName(group, name);
        for (int i = 0; i < choices.Length; i++)
        {
            int item = i;
            var button = new RadioButton
            {
                GroupName = name, IsChecked = i == index,
                Content = RowText(choices[i], 13)
            };
            button.Style = Look("Segment");
            AutomationProperties.SetName(button, name + "，" + choices[i]);
            button.Checked += (_, _) => changed(item);
            double weight = name == "评定数量" && i == 1 ? 1.65 : choices.Length == 3 && i > 0 ? 1.28 : 1;
            Columns(group, Star(weight));
            Place(group, button, column: i);
        }
        return group;
    }

    private static Grid Range(string name, string unit, int min, int max, int from, int to,
        Action<int> setFrom, Action<int> setTo)
    {
        var pair = Line(Number(name + "下限", from, min, max, setFrom), BodyText("至"),
                        Number(name + "上限", to, min, max, setTo), BodyText(unit));
        pair.Spacing = 9;
        return FormRow(name, pair);
    }

    private static TextBox Input(string name, string value, string hint = "", bool multiline = false)
    {
        var input = new TextBox
        {
            AcceptsReturn = multiline, TextWrapping = multiline ? TextWrapping.Wrap : TextWrapping.NoWrap,
            PlaceholderText = hint, MinWidth = 0, MinHeight = 32, CornerRadius = new CornerRadius(6),
            VerticalAlignment = VerticalAlignment.Center,
            VerticalContentAlignment = multiline ? VerticalAlignment.Top : VerticalAlignment.Center,
            Padding = multiline ? new Thickness(11, 7, 11, 7) : new Thickness(10, 5, 10, 7),
            Text = value
        };
        UseEditorPalette(input);
        AutomationProperties.SetName(input, name);
        return input;
    }

    private Grid Browse(TextBox target, bool file = false)
    {
        var pick = ActionButton(file ? "选择文件" : "选择目录", async (_, _) =>
        {
            try
            {
                if (file)
                {
                    var picker = new Pickers.FileOpenPicker(AppWindow.Id);
                    picker.FileTypeFilter.Add(".exe");
                    var picked = await picker.PickSingleFileAsync();
                    if (picked != null) target.Text = picked.Path;
                }
                else
                {
                    var folder = await new Pickers.FolderPicker(AppWindow.Id).PickSingleFolderAsync();
                    if (folder != null) target.Text = folder.Path;
                }
            }
            catch (Exception e) { ShowInfo("选择器打开失败", e.Message, InfoBarSeverity.Error); }
        });
        string title = file ? "选择文件" : "选择安装目录";
        ToolTipService.SetToolTip(pick, title);
        AutomationProperties.SetName(pick, title);
        pick.Content = Glyph("\uE8B7");
        pick.Width = 38;
        pick.Padding = new Thickness(0);
        return Split(target, pick);
    }

    private async void PcSettings(object sender, RoutedEventArgs args)
    {
        var path = Input("电脑客户端安装目录", prefs.PcDirectory, "留空时自动查找 cloudmusic.exe");
        path.TextAlignment = TextAlignment.Center;
        int seconds = prefs.PcLaunchTimeout;
        var wait = Number("客户端启动等待上限", seconds, 10, 600, v => seconds = v);
        var quit = Check("签到完成后关闭电脑客户端", prefs.PcCloseAfter, _ => { });
        var content = Stack(12, FormRow("网易云音乐目录", Browse(path), 116),
            FormRow("启动等待上限", Line(wait, BodyText("秒")), 116), quit);
        content.Width = 462;
        if (await Modal("\uE713", "客户端设置", content, "确定", width: content.Width).ShowAsync() == ContentDialogResult.Primary)
        {
            prefs.PcDirectory = path.Text.Trim();
            prefs.PcLaunchTimeout = seconds;
            prefs.PcCloseAfter = quit.IsChecked == true;
        }
    }

    private async void AdbSettings(object sender, RoutedEventArgs args)
    {
        var path = Input("ADB 文件", prefs.AdbFile, "选择 adb.exe");
        var address = Input("ADB 地址", prefs.AdbAddress, "127.0.0.1:端口");
        var content = Stack(12, FormRow("ADB 程序", Browse(path, true)), FormRow("设备地址", address),
            Hint("请填写当前 MuMu 实例的 ADB 地址，例如 127.0.0.1:5555。"));
        content.Width = 394;
        if (await Modal("\uE8EA", "ADB 程序和地址", content, "确定").ShowAsync() == ContentDialogResult.Primary)
        {
            prefs.AdbFile = path.Text.Trim().Trim('"');
            prefs.AdbAddress = address.Text.Trim();
        }
    }
}
