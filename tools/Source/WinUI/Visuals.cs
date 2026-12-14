using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;

namespace Yunbei;

public sealed partial class MainWindow
{
    private static SolidColorBrush Paint(uint argb) => new(Windows.UI.Color.FromArgb(
        (byte)(argb >> 24), (byte)((argb >> 16) & 255), (byte)((argb >> 8) & 255), (byte)(argb & 255)));

    // 同一控件可能同时使用普通和主按钮样式（暂停/继续），不要覆盖已注册的局部画刷。
    private static ResourceDictionary Palette(Control control, string theme)
    {
        var dictionaries = control.Resources.ThemeDictionaries;
        if (dictionaries.TryGetValue(theme, out var item) && item is ResourceDictionary existing) return existing;
        var result = new ResourceDictionary();
        dictionaries[theme] = result;
        return result;
    }

    // 按指定字典读取，而非用启动时的窗口主题替所有控件取色。
    // 原生模板只认自己的键；两套局部资源均引用 App.xaml 的对应语义色。
    private static void Token(ResourceDictionary target, string theme, string name, string key)
    {
        if (Application.Current.Resources.ThemeDictionaries.TryGetValue(theme, out var source)
            && source is ResourceDictionary colors && colors.TryGetValue(key, out var value)
            && value is SolidColorBrush brush)
            target[name] = new SolidColorBrush(brush.Color) { Opacity = brush.Opacity };
    }

    private static void UseInfoPalette(InfoBar bar)
    {
        // 保留原生 Severity、关闭按钮、提示图标及辅助功能。高对比度使用系统默认值。
        foreach (var theme in new[] { "Light", "Dark" })
        {
            var local = Palette(bar, theme);
            void Map(string severity, string key)
            {
                Token(local, theme, $"InfoBar{severity}SeverityBackgroundBrush", key + "Tint");
                Token(local, theme, $"InfoBar{severity}SeverityIconBackground", key);
            }
            Map("Warning", "YbWarning");
            Map("Error", "YbError");
            Map("Success", "YbGood");
            Token(local, theme, "InfoBarTitleForeground", "YbText");
            Token(local, theme, "InfoBarMessageForeground", "YbText");
        }
        Palette(bar, "HighContrast");
    }

    // 普通按钮也要有完整的主题对。仅放 Light 会让切到深色后的模板留在浅色画刷上。
    // 只改本控件：不覆盖标题栏、子按钮、独立主题的日志工具或高对比度系统配色。
    private static void UseNeutralButtons(Control control)
    {
        foreach (var theme in new[] { "Light", "Dark" })
        {
            var brushes = Palette(control, theme);
            void State(string suffix, uint fill, uint edge, uint ink)
            {
                brushes["ButtonBackground" + suffix] = Paint(fill);
                brushes["ButtonBorderBrush" + suffix] = Paint(edge);
                brushes["ButtonForeground" + suffix] = Paint(ink);
            }
            if (theme == "Light")
            {
                State("",            0xFFF6F7F9, 0xFFE2E5EA, 0xFF202124);
                State("PointerOver", 0xFFEEF0F3, 0xFFDCDFE4, 0xFF202124);
                State("Pressed",     0xFFE6E8ED, 0xFFD6D9DF, 0xFF494C53);
                State("Disabled",    0xFFFAFBFC, 0xFFECEEF1, 0xFF90949D);
            }
            else
            {
                State("",            0xFF292C32, 0xFF363940, 0xFFF2F2F2);
                State("PointerOver", 0xFF31343B, 0xFF41454E, 0xFFF2F2F2);
                State("Pressed",     0xFF25272C, 0xFF363940, 0xFFCFD1D7);
                State("Disabled",    0xFF25272C, 0xFF30333A, 0xFF898D96);
            }
        }
        Palette(control, "HighContrast");
    }

    private static void UseToolbarButton(Button button)
    {
        // 工具按钮平时透明。只在交互时显示与窗口或独立日志区相匹配的中性底色。
        foreach (var theme in new[] { "Light", "Dark" })
        {
            bool light = theme == "Light";
            var brushes = Palette(button, theme);
            brushes["SubtleButtonForeground"] = Paint(light ? 0xFF202124 : 0xFFF2F2F2);
            brushes["SubtleButtonForegroundPointerOver"] = Paint(light ? 0xFF202124 : 0xFFF2F2F2);
            brushes["SubtleButtonForegroundPressed"] = Paint(light ? 0xFF494C53 : 0xFFCFD1D7);
            brushes["SubtleButtonBackgroundPointerOver"] = Paint(light ? 0x0D202124u : 0x11F2F2F2u);
            brushes["SubtleButtonBackgroundPressed"] = Paint(light ? 0x17202124u : 0x1BF2F2F2u);
        }
        Palette(button, "HighContrast");
        button.Style = Look("SubtleButtonStyle");
    }

    private static void UseStepperPalette(Control step)
    {
        // RepeatButton 的禁用模板会盖一层系统底色，透明后才能露出下方完整的数值框。
        foreach (var theme in new[] { "Light", "Dark" })
        {
            var brushes = Palette(step, theme);
            bool light = theme == "Light";
            brushes["RepeatButtonBackground"] = Paint(0);
            brushes["RepeatButtonBackgroundDisabled"] = Paint(0);
            brushes["RepeatButtonBackgroundPointerOver"] = Paint(light ? 0x0B000000u : 0x12FFFFFFu);
            brushes["RepeatButtonBackgroundPressed"] = Paint(light ? 0x16000000u : 0x1AFFFFFFu);
        }
        Palette(step, "HighContrast");
    }

    private static void UseEditorPalette(Control field)
    {
        // 数字框与步进区共用一圈 1 DIP 的中性细边。无内部分隔线、无额外下划线。
        var width = field is NumberBox ? new Thickness(1, 1, 0, 1) : new Thickness(1);
        foreach (var theme in new[] { "Light", "Dark" })
        {
            var brushes = Palette(field, theme);
            brushes["TextControlBorderThemeThickness"] = width;
            brushes["TextControlBorderThemeThicknessFocused"] = width;
            Token(brushes, theme, "TextControlBackgroundFocused", "YbControl");
            Token(brushes, theme, "TextControlBorderBrushFocused", "YbIndicator");
            Token(brushes, theme, "TextControlForegroundFocused", "YbText");
            Token(brushes, theme, "TextControlPlaceholderForegroundFocused", "YbMuted");
            void State(string suffix, uint fill, uint edge, uint ink, uint hint)
            {
                brushes["TextControlBackground" + suffix] = Paint(fill);
                brushes["TextControlBorderBrush" + suffix] = Paint(edge);
                brushes["TextControlForeground" + suffix] = Paint(ink);
                brushes["TextControlPlaceholderForeground" + suffix] = Paint(hint);
            }
            if (theme == "Light")
            {
                State("",            0xFFF6F7F9, 0xFFE2E5EA, 0xFF202124, 0xFF656A73);
                State("PointerOver", 0xFFEEF0F3, 0xFFE2E5EA, 0xFF202124, 0xFF656A73);
                State("Disabled",    0xFFFAFBFC, 0xFFE2E5EA, 0xFF90949D, 0xFF999DA6);
            }
            else
            {
                State("",            0xFF292C32, 0xFF363940, 0xFFF2F2F2, 0xFFB9BCC4);
                State("PointerOver", 0xFF31343B, 0xFF363940, 0xFFF2F2F2, 0xFFB9BCC4);
                State("Disabled",    0xFF25272C, 0xFF363940, 0xFF898D96, 0xFF898D96);
            }
        }
        Palette(field, "HighContrast");
    }

    private static void UseRoseAccent(Control control, bool setButtonStyle = true, bool whiteAction = false)
    {
        const uint white = 0xFFFFFFFF;
        // “暂停”随状态在主次样式之间切换；对话框还含有普通的取消按钮。
        if (control is ContentDialog || (control is Button && !setButtonStyle)) UseNeutralButtons(control);
        foreach (var theme in new[] { "Light", "Dark" })
        {
            bool light = theme == "Light";
            var brushes = Palette(control, theme);
            void States(string key, uint normal, uint hover, uint pressed)
            {
                brushes[key] = Paint(normal);
                brushes[key + "PointerOver"] = Paint(hover);
                brushes[key + "Pressed"] = Paint(pressed);
            }
            void On(string fill, string stroke, string ink, bool isText = false)
            {
                // 只覆盖启用态。普通暂停和强调的继续运行共用一个控件，但资源键互不影响。
                foreach (string key in new[] { fill, stroke })
                {
                    Token(brushes, theme, key, "YbAction");
                    Token(brushes, theme, key + "PointerOver", "YbActionHover");
                    Token(brushes, theme, key + "Pressed", "YbActionPressed");
                }
                uint face = !isText || whiteAction ? white : (light ? 0xFF0F0D0D : 0xFF16181C);
                States(ink, face, face, face);
            }
            void Off(string fill, string stroke)
            {
                if (light)
                {
                    States(fill, 0xFFF6F7F9, 0xFFEEF0F3, 0xFFE6E8ED);
                    States(stroke, 0xFF878C95, 0xFF717680, 0xFF62666E);
                }
                else
                {
                    States(fill, 0xFF292C32, 0xFF31343B, 0xFF25272C);
                    States(stroke, 0xFFA1A6AF, 0xFFB9BCC4, 0xFFCFD1D7);
                }
            }

            if (control is CheckBox)
            {
                On("CheckBoxCheckBackgroundFillChecked", "CheckBoxCheckBackgroundStrokeChecked", "CheckBoxCheckGlyphForegroundChecked");
                Off("CheckBoxCheckBackgroundFillUnchecked", "CheckBoxCheckBackgroundStrokeUnchecked");
                uint label = light ? 0xFF202124 : 0xFFF2F2F2;
                States("CheckBoxForegroundChecked", label, label, label);
                States("CheckBoxForegroundUnchecked", label, label, label);
            }
            else if (control is ToggleSwitch)
            {
                On("ToggleSwitchFillOn", "ToggleSwitchStrokeOn", "ToggleSwitchKnobFillOn");
                Off("ToggleSwitchFillOff", "ToggleSwitchStrokeOff");
                if (light) States("ToggleSwitchKnobFillOff", 0xFF656A73, 0xFF555A64, 0xFF4B505A);
                else States("ToggleSwitchKnobFillOff", 0xFFB9BCC4, 0xFFCFD1D7, 0xFFDFE1E5);
            }
            else if (control is Button or ContentDialog)
            {
                On("AccentButtonBackground", "AccentButtonBorderBrush", "AccentButtonForeground", isText: true);
            }
        }
        // 禁用的主操作、复选框及开关保留原生禁用态，高对比度沿用系统画刷。
        Palette(control, "HighContrast");
        if (setButtonStyle && control is Button button) button.Style = Look("AccentButtonStyle");
    }

    // 中文单行字形的视觉中心略低于行框中心。只校正字形，保留原有点击区域。
    private static TextBlock RowText(string text, double size = 14) => new()
    {
        Text = text, FontSize = size, TextWrapping = TextWrapping.NoWrap, VerticalAlignment = VerticalAlignment.Center,
        RenderTransform = new TranslateTransform { Y = size >= 16 ? -2 : -1 }
    };

    private static TextBlock BodyText(string text, double size = 14)
    {
        var label = RowText(text, size);
        label.Style = Look("BodyLabel");
        return label;
    }

    private static TextBlock Caption(string text, double size = 16, bool inheritInk = false)
    {
        var caption = RowText(text, size);
        caption.Style = Look(inheritInk ? "HeadingFont" : "GroupHeading");
        return caption;
    }

    private static Border Tile(string glyph, double side = 34)
        => new()
        {
            Style = Look("RedTile"), Width = side, Height = side, VerticalAlignment = VerticalAlignment.Center,
            Child = new FontIcon { Glyph = glyph, Style = Look("RedIcon"), FontSize = side * 0.53 }
        };

    private static Border Rule() => new() { Style = Look("SettingsRule") };
    private static Border Tag(TextBlock text) => new() { Style = Look("Badge"), Child = text };

    private static StackPanel ButtonLabel(string icon, string title, double size = 14)
    {
        var line = Line(Glyph(icon, size + 1), RowText(title, size));
        line.Spacing = 7;
        return line;
    }

    private static Button IconAction(string icon, string text, RoutedEventHandler click, bool subtle = false)
    {
        var button = ActionButton(text, click, subtle);
        button.Content = ButtonLabel(icon, text);
        button.Padding = new Thickness(11, 4, 11, 4);
        AutomationProperties.SetName(button, text);
        return button;
    }

    private static Grid FormRow(string title, FrameworkElement field, double width = 80)
    {
        var row = new Grid { ColumnSpacing = 8 };
        var label = BodyText(title);
        label.MinWidth = width;
        Columns(row, GridLength.Auto, Star());
        Place(row, label);
        field.VerticalAlignment = VerticalAlignment.Center;
        Place(row, field, column: 1);
        return row;
    }

    private static Border PageFrame(FrameworkElement header, UIElement body, FrameworkElement? footer = null)
    {
        var grid = new Grid();
        Rows(grid, GridLength.Auto, Star(), GridLength.Auto);
        header.Margin = new Thickness(6, 0, 6, 11);
        Place(grid, header);
        Place(grid, Scroller(body), 1);
        if (footer != null) Place(grid, footer, 2);
        return new Border { Style = Look("PanelCard"), Child = grid };
    }

    private static Border Inset(UIElement child, double horizontal = 14, double vertical = 10)
        => new() { Style = Look("InnerCard"), Padding = new Thickness(horizontal, vertical, horizontal, vertical), Child = child };

    private static Grid AdaptiveGrid(FrameworkElement[] items, int wideColumns, double minCell, double rowSpacing = 6)
    {
        var grid = new Grid { ColumnSpacing = 7, RowSpacing = rowSpacing };
        int previous = 0;
        void SetColumns(int count)
        {
            if (count == previous) return;
            previous = count;
            grid.ColumnDefinitions.Clear();
            grid.RowDefinitions.Clear();
            for (int i = 0; i < count; i++) Columns(grid, Star());
            for (int i = 0; i < items.Length; i++)
            {
                if (i % count == 0) Rows(grid, GridLength.Auto);
                Grid.SetRow(items[i], i / count);
                Grid.SetColumn(items[i], i % count);
            }
        }
        foreach (var item in items) grid.Children.Add(item);
        SetColumns(wideColumns);
        grid.SizeChanged += (_, e) =>
        {
            if (e.NewSize.Width > 0)
                SetColumns(e.NewSize.Width < wideColumns * minCell ? wideColumns / 2 : wideColumns);
        };
        return grid;
    }

    private ContentDialog Modal(string icon, string title, UIElement body, string action, bool cancel = true, double width = 394)
    {
        var dialog = new ContentDialog
        {
            XamlRoot = Shell.XamlRoot, RequestedTheme = Shell.RequestedTheme,
            Content = body, PrimaryButtonText = action, CloseButtonText = cancel ? "取消" : "",
            DefaultButton = ContentDialogButton.Primary, PrimaryButtonStyle = Look("AccentButtonStyle")
        };
        UseRoseAccent(dialog);
        void SyncTheme(FrameworkElement sender, object args) => dialog.RequestedTheme = Shell.RequestedTheme;
        dialog.Opened += (_, _) => Shell.ActualThemeChanged += SyncTheme;
        dialog.Closed += (_, _) => Shell.ActualThemeChanged -= SyncTheme;
        var close = Tool(new Button(), "\uE711", "关闭", (_, _) => dialog.Hide());
        var row = Split(Line(Glyph(icon, 19), Caption(title, 18)), close);
        row.Width = width;
        dialog.Title = row;
        return dialog;
    }
}
