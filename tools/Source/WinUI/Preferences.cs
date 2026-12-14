using System.Text.Json;
using System.Text.Json.Serialization;
using System.Security.Cryptography;

namespace Yunbei;

internal static class Paths
{
    public static readonly string Root = Path.GetFullPath(Path.Combine(AppContext.BaseDirectory, ".."));
    public static readonly string Engine = Path.Combine(Root, "engine");
    public static readonly string Logs = Path.Combine(Root, "logs");
    public static readonly string Config = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "MuMuYunbeiAssistant-WinUI", "config.json");
    public static readonly JsonSerializerOptions Json = new() { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower };

    public static void Diagnostic(string message)
    {
        try
        {
            Directory.CreateDirectory(Logs);
            File.AppendAllText(Path.Combine(Logs, "winui.log"), $"{DateTime.Now:yyyy-MM-dd HH:mm:ss}  {message}\r\n");
        }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
    }
}

internal sealed class Preferences
{
    public bool PcSignin { get; set; }
    public string PcDirectory { get; set; } = "";
    public int PcLaunchTimeout { get; set; } = 120;
    public bool PcCloseAfter { get; set; } = true;
    public bool Rating { get; set; } = true;
    public int RatingCount { get; set; } = 23;
    public int RatingStarMin { get; set; } = 1;
    public int RatingStarMax { get; set; } = 5;
    public int RatingListenMin { get; set; } = 15;
    public int RatingListenMax { get; set; } = 20;
    public bool Explore { get; set; } = true;
    public int ExploreMin { get; set; } = 35;
    public int ExploreMax { get; set; } = 40;
    public bool Reserve { get; set; } = true;
    public bool Packets { get; set; } = true;
    public bool Chest { get; set; } = true;
    public string ChestMode { get; set; } = "video";
    public string ChestTiming { get; set; } = "after_task";
    public string Path { get; set; } = "";
    public int Instance { get; set; }
    public bool MumuAuto { get; set; }
    public int MumuStartTimeout { get; set; } = 120;
    public bool MumuCloseAfter { get; set; }
    public int LoadTimeout { get; set; } = 45;
    public bool AutoReview { get; set; } = true;
    public int ReviewSeconds { get; set; } = 3;
    public int SettleSeconds { get; set; } = 5;
    public int OcrThreads { get; set; } = 2;
    public bool UseGpu { get; set; }
    public bool PreventSleep { get; set; }
    public bool UiNodes { get; set; }
    public string AdbFile { get; set; } = "";
    public string AdbAddress { get; set; } = "";
    public bool KeepWarm { get; set; }
    [JsonExtensionData] public Dictionary<string,JsonElement>? Extra { get; set; }

    internal static Preferences Load()
    {
        if (File.Exists(Paths.Config))
            return JsonSerializer.Deserialize<Preferences>(File.ReadAllText(Paths.Config), Paths.Json)
                   ?? throw new JsonException("配置为空");
        Preferences settings = new();
        string collector = System.IO.Path.Combine(Paths.Engine, "ui_collector_settings.json");
        if (File.Exists(collector))
        {
            using var doc = JsonDocument.Parse(File.ReadAllText(collector));
            if (doc.RootElement.TryGetProperty("adb_file", out var exe)) settings.AdbFile = exe.GetString() ?? "";
            if (doc.RootElement.TryGetProperty("address", out var address)) settings.AdbAddress = address.GetString() ?? "";
        }
        foreach (var root in new[] {Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), @"D:\Program Files", @"D:\"})
            foreach (var suffix in new[] {@"Netease\MuMu", @"Netease\MuMu Player 12", "MuMu Player 12", "MuMu"})
            {
                var dir = System.IO.Path.Combine(root, suffix);
                if (Directory.Exists(dir)) { settings.Path = dir; return settings; }
            }
        return settings;
    }
}

internal sealed class NotificationSettings
{
    internal const string DefaultTemplate = "【云贝助手 · {event}】\n{task}  ·  {instance}\n{message}\n{time}  ·  已运行 {duration}";
    internal const string DefaultBody = "{\"text\": \"{text}\"}";

    public bool Enabled { get; set; }
    public string Channel { get; set; } = "telegram";
    public string Token { get; set; } = "";
    public string Chat { get; set; } = "";
    public string Url { get; set; } = "";
    public string[] Events { get; set; } = ["pause", "error"];
    public int Cooldown { get; set; } = 5;
    public string Template { get; set; } = DefaultTemplate;
    public string Body { get; set; } = DefaultBody;

    // 与 Python 端 notifications.load 共用原文件和 Windows 当前用户加密范围。
    internal static NotificationSettings Load()
    {
        string file = Path.Combine(Path.GetDirectoryName(Paths.Config)!, "notifications.bin");
        if (!File.Exists(file)) return new NotificationSettings();
        byte[] data = ProtectedData.Unprotect(File.ReadAllBytes(file), null, DataProtectionScope.CurrentUser);
        try
        {
            return JsonSerializer.Deserialize<NotificationSettings>(data, Paths.Json)
                ?? throw new JsonException("通知配置为空。");
        }
        finally { CryptographicOperations.ZeroMemory(data); }
    }
}
