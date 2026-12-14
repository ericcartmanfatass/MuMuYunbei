using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Media;

namespace Yunbei;

public sealed partial class MainWindow
{
    private Border BuildNotices()
    {
        var panel = new StackPanel { Spacing = 10 };
        var footer = new StackPanel { Margin = new Thickness(0, 10, 6, 0), Spacing = 6 };
        var marker = Hint("当前配置");
        var view = PageFrame(Split(Heading("\uEA8F", "通知设置"), Tag(marker)), panel, footer);
        _ = LoadNotices(panel, footer, marker);
        return view;
    }

    private async Task LoadNotices(StackPanel panel, StackPanel footer, TextBlock marker)
    {
        panel.Children.Clear();
        try
        {
            var cfg = await Task.Run(NotificationSettings.Load);
            if (closing) return;
            NoticeForm(panel, footer, marker, cfg);
        }
        catch (Exception e) when (e is IOException or UnauthorizedAccessException or
            System.Security.Cryptography.CryptographicException or System.Text.Json.JsonException)
        {
            if (closing) return;
            panel.Children.Add(Card(Heading("\uE7BA", "通知设置读取失败"), Hint("请确认配置文件可读，且当前使用的是保存配置时的 Windows 账户。"),
                Line(ActionButton("重新读取", async (_, _) => await LoadNotices(panel, footer, marker)),
                     ActionButton("使用空白配置", (_, _) => NoticeForm(panel, footer, marker, new NotificationSettings()))),
                Hint("仅在点击保存设置后覆盖原有的本机配置。")));
        }
    }

    private static PasswordBox PrivateInput(string name, string value)
    {
        var field = new PasswordBox
        {
            Password = value, PasswordRevealMode = PasswordRevealMode.Peek, CornerRadius = new CornerRadius(6),
            MinWidth = 0, MinHeight = 32, Padding = new Thickness(10, 5, 10, 7),
            HorizontalAlignment = HorizontalAlignment.Stretch, VerticalAlignment = VerticalAlignment.Center,
            VerticalContentAlignment = VerticalAlignment.Center
        };
        UseEditorPalette(field);
        AutomationProperties.SetName(field, name);
        return field;
    }

    private static void PutEditorText(TextBox edit, string text)
    {
        edit.Text = text.ReplaceLineEndings("\r\n");
        edit.Select(0, 0);
    }

    private static TextBox Editor(string name, string text, string fallback)
    {
        // 设置多行模式后再赋值，避免首次载入时只保留第一行。
        var edit = Input(name, "", multiline: true);
        edit.IsSpellCheckEnabled = false;
        edit.IsTextPredictionEnabled = false;
        edit.MaxHeight = 250;
        ScrollViewer.SetVerticalScrollBarVisibility(edit, ScrollBarVisibility.Auto);
        PutEditorText(edit, string.IsNullOrWhiteSpace(text) ? fallback : text);
        return edit;
    }

    private static Grid TemplateFields(TextBox editor)
    {
        (string Token, string Title, string Example)[] fields =
        [
            ("{event}", "事件名称", "等待处理、运行异常、任务完成、已停止"),
            ("{event_id}", "事件代码", "等待处理为 pause，运行异常为 error，完成为 done，停止为 stop，测试为 test"),
            ("{task}", "当前任务", "如音乐合伙人歌曲评定"),
            ("{instance}", "运行实例", "如 MuMu #1"),
            ("{message}", "详细消息", "事件详情或暂停原因"),
            ("{time}", "发生时间", "年-月-日 时:分:秒"),
            ("{duration}", "运行时长", "时:分:秒，包含暂停时间"),
            ("{summary}", "任务统计", "本轮任务的执行统计")
        ];
        var buttons = new FrameworkElement[fields.Length];
        for (int i = 0; i < fields.Length; i++)
        {
            var (token, title, example) = fields[i];
            var name = RowText(title, 12);
            var button = ActionButton("", (_, _) =>
            {
                int start = editor.SelectionStart;
                editor.SelectedText = token;
                editor.Focus(FocusState.Programmatic);
                editor.Select(start + token.Length, 0);
            });
            button.AllowFocusOnInteraction = false;
            button.HorizontalAlignment = HorizontalAlignment.Stretch;
            button.HorizontalContentAlignment = HorizontalAlignment.Stretch;
            button.Padding = new Thickness(7, 4, 7, 4);
            var key = Hint(token);
            key.FontSize = 11;
            key.TextWrapping = TextWrapping.NoWrap;
            var text = Line(Glyph("\uE710", 11), name);
            text.Spacing = 4;
            var label = Split(text, key);
            label.ColumnSpacing = 3;
            button.Content = label;
            AutomationProperties.SetName(button, $"插入{title} {token}");
            ToolTipService.SetToolTip(button, $"插入{title} · {example}");
            buttons[i] = button;
        }
        return AdaptiveGrid(buttons, 4, 146);
    }

    private void NoticeForm(StackPanel panel, StackPanel footer, TextBlock marker, NotificationSettings cfg)
    {
        panel.Children.Clear();
        int revision = 0;
        void Changed()
        {
            revision++;
            marker.Text = "有未保存的更改";
        }
        void Watch(TextBox field)
        {
            // 首次赋值的 TextChanged 可能在表单挂载后才送达。
            string previous = field.Text;
            field.TextChanged += (_, _) =>
            {
                if (field.Text == previous) return;
                previous = field.Text;
                Changed();
            };
        }

        var master = Switch("启用自动通知", cfg.Enabled, v => { cfg.Enabled = v; Changed(); });
        var token = PrivateInput("Bot Token", cfg.Token);
        var chat = Input("Chat ID", cfg.Chat, "会话 ID 或 @频道用户名");
        const double fieldWidth = 108;
        var tg = Stack(7, FormRow("Bot Token", token, fieldWidth), FormRow("Chat ID", chat, fieldWidth));
        var url = PrivateInput("Webhook 地址", cfg.Url);
        var endpoint = FormRow("Webhook 地址", url, fieldWidth);
        var body = Editor("JSON 请求体", cfg.Body, NotificationSettings.DefaultBody);
        body.MinHeight = 90;
        body.FontFamily = new FontFamily("Consolas");
        var resetBody = Tool(new Button(), "\uE7A7", "恢复默认 JSON 请求体",
            (_, _) => PutEditorText(body, NotificationSettings.DefaultBody));
        var jsonSection = Stack(7, Rule(), Split(BodyText("请求体 JSON"), resetBody), body,
            Hint("{text} 代表套用消息模板后的全文。"));
        void DisplayChannel()
        {
            bool telegram = cfg.Channel == "telegram";
            tg.Visibility = telegram ? Visibility.Visible : Visibility.Collapsed;
            endpoint.Visibility = telegram ? Visibility.Collapsed : Visibility.Visible;
            jsonSection.Visibility = cfg.Channel == "json" ? Visibility.Visible : Visibility.Collapsed;
        }
        string[] keys = ["telegram", "json", "text"];
        var channel = Choice("通知通道", ["Telegram", "Webhook · JSON", "Webhook · 纯文本"],
            Math.Max(0, Array.IndexOf(keys, cfg.Channel)), i =>
            {
                cfg.Channel = keys[i];
                DisplayChannel();
                Changed();
            });
        DisplayChannel();
        token.PasswordChanged += (_, _) => Changed();
        Watch(chat);
        url.PasswordChanged += (_, _) => Changed();
        Watch(body);

        var events = new HashSet<string>(cfg.Events);
        CheckBox EventBox(string key, string title) => Check(title, events.Contains(key), on =>
        {
            if (on) events.Add(key); else events.Remove(key);
            Changed();
        });
        var timing = Number("相同事件去重间隔", cfg.Cooldown, 0, 1440, n => { cfg.Cooldown = n; Changed(); });
        // 让输入框随实际行数和换行自然测高，不强撑到 106；到达 MaxHeight 后在框内滚动。
        var format = Editor("消息模板", cfg.Template, NotificationSettings.DefaultTemplate);
        format.Padding = new Thickness(11, 8, 11, 8);
        Watch(format);
        var reset = IconAction("\uE7A7", "恢复默认",
            (_, _) => PutEditorText(format, NotificationSettings.DefaultTemplate));
        var feedback = new InfoBar { IsClosable = true };
        UseInfoPalette(feedback);
        var actions = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8, HorizontalAlignment = HorizontalAlignment.Right };
        var progress = new ProgressRing { Width = 20, Height = 20, IsActive = false, Visibility = Visibility.Collapsed };

        async Task Submit(string operation)
        {
            cfg.Token = token.Password.Trim();
            cfg.Chat = chat.Text.Trim();
            cfg.Url = url.Password.Trim();
            cfg.Events = events.OrderBy(x => x).ToArray();
            cfg.Template = format.Text.ReplaceLineEndings("\n");
            cfg.Body = body.Text.ReplaceLineEndings("\n");
            int sentRevision = revision;
            feedback.IsOpen = false;
            foreach (var control in actions.Children.OfType<Button>()) control.IsEnabled = false;
            progress.Visibility = Visibility.Visible;
            progress.IsActive = true;
            try
            {
                var reply = await Engine.Notice(operation, cfg);
                if (closing) return;
                if (operation == "preview" && reply.Ok)
                {
                    var content = Label(reply.Message ?? "");
                    content.IsTextSelectionEnabled = true;
                    var preview = new Grid { ColumnSpacing = 14, Width = 394 };
                    Columns(preview, GridLength.Auto, Star());
                    var emblem = new Image { Source = Logo.Source, Width = 40, Height = 40, VerticalAlignment = VerticalAlignment.Top };
                    Place(preview, emblem);
                    Place(preview, Stack(8, Caption("云贝任务助手", 17), content), column: 1);
                    var scroll = Scroller(preview);
                    scroll.MaxHeight = 320;
                    await Modal("\uEA8F", "通知预览", scroll, "确定", false).ShowAsync();
                    return;
                }
                if (reply.Ok && operation == "save")
                {
                    if (revision == sentRevision) marker.Text = "已保存";
                    if (engine.Connected) await SendCommand("reload");
                }
                feedback.Severity = reply.Ok ? InfoBarSeverity.Success : InfoBarSeverity.Warning;
                feedback.Message = reply.Message ?? "";
                feedback.IsOpen = true;
            }
            catch (Exception)
            {
                feedback.Severity = InfoBarSeverity.Error;
                feedback.Message = "通知操作未完成，请检查 Python 环境，或关闭当前对话框后再试。";
                feedback.IsOpen = true;
            }
            finally
            {
                progress.IsActive = false;
                progress.Visibility = Visibility.Collapsed;
                foreach (var control in actions.Children.OfType<Button>()) control.IsEnabled = true;
            }
        }

        var save = IconAction("\uE74E", "保存设置", async (_, _) => await Submit("save"));
        UseRoseAccent(save, whiteAction: true);
        actions.Children.Add(progress);
        actions.Children.Add(save);
        actions.Children.Add(IconAction("\uE724", "发送测试", async (_, _) => await Submit("test")));
        actions.Children.Add(IconAction("\uE890", "预览", async (_, _) => await Submit("preview")));

        var heading = Split(Line(Glyph("\uEA8F", 18), Caption("启用自动通知")), master);
        var channelName = BodyText("通知通道");
        channelName.MinWidth = fieldWidth;
        var channels = new Grid { ColumnSpacing = 8 };
        Columns(channels, GridLength.Auto, Star());
        Rows(channels, GridLength.Auto, GridLength.Auto);
        Place(channels, channelName);
        Place(channels, channel, column: 1);
        channels.SizeChanged += (_, args) =>
        {
            if (args.NewSize.Width == 0) return;
            bool slim = args.NewSize.Width < 584;
            if (slim == (Grid.GetRow(channel) == 1)) return;
            channels.RowSpacing = slim ? 6 : 0;
            Grid.SetRow(channel, slim ? 1 : 0);
            Grid.SetColumn(channel, slim ? 0 : 1);
            Grid.SetColumnSpan(channel, slim ? 2 : 1);
        };
        var sendOn = AdaptiveGrid([
            EventBox("pause", "等待处理"), EventBox("error", "运行异常"),
            EventBox("done", "任务完成"), EventBox("stop", "手动停止")
        ], 4, 107);
        var interval = Line(BodyText("相同事件去重"), timing, BodyText("分钟"));
        interval.Spacing = 12;
        var desc = Hint("填 0 时每次都发送");
        desc.TextWrapping = TextWrapping.NoWrap;
        var cooldown = new Grid { ColumnSpacing = 14 };
        Columns(cooldown, GridLength.Auto, Star());
        Place(cooldown, interval);
        Place(cooldown, desc, column: 1);
        var fields = Hint("插入变量");
        panel.Children.Add(Inset(Stack(8, heading, Rule(), channels, tg, endpoint)));
        panel.Children.Add(Inset(Stack(7, Heading("\uE724", "发送时机"), Rule(), sendOn, cooldown)));
        panel.Children.Add(Inset(Stack(8, Split(Heading("\uE70F", "消息模板"), reset), Rule(), format,
            fields, TemplateFields(format), jsonSection)));
        footer.Children.Add(feedback);
        footer.Children.Add(actions);
    }
}
