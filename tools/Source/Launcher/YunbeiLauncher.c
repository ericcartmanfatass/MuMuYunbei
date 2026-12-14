// 云贝任务助手 Windows x64 启动入口。安装或启动主窗口之后立即退出。
#include <stddef.h>
#ifdef _WIN32
#include <windows.h>
#include <shellapi.h>
#else
// 交叉编译时使用与 Win64 SDK 一致的函数声明。
extern unsigned GetModuleFileNameW(void *, wchar_t *, unsigned);
extern int SetCurrentDirectoryW(const wchar_t *);
extern unsigned GetFileAttributesW(const wchar_t *);
extern long long ShellExecuteW(void *, const wchar_t *, const wchar_t *, const wchar_t *, const wchar_t *, int);
extern int MessageBoxW(void *, const wchar_t *, const wchar_t *, unsigned);
extern void ExitProcess(unsigned) __attribute__((noreturn));
#endif

static wchar_t folder[32768];

static int present(const wchar_t *name)
{
    return GetFileAttributesW(name) != 0xffffffffu;
}

void LaunchYunbei(void)
{
    const wchar_t *title = L"云贝任务助手";
    unsigned n = GetModuleFileNameW(NULL, folder, 32768);
    if (n == 32768) n = 0;
    while (n && folder[n-1] != L'\\') --n;
    folder[n] = 0;
    if (!n || !SetCurrentDirectoryW(folder) || !present(L"engine\\winui_host.py")
        || !present(L"resources\\app_logo.ico")) {
        MessageBoxW(NULL, L"请先完整解压云贝任务助手，再从解压目录打开。", title, 0x10);
        ExitProcess(1);
    }
    int ready = present(L"bin\\Yunbei.exe") && present(L"bin\\Yunbei.dll")
             && present(L"bin\\Yunbei.pri") && present(L"bin\\App.xbf")
             && present(L"engine\\runtime\\python.exe") && present(L"engine\\runtime\\yunbei.ready");
    const wchar_t *path = ready ? L"bin\\Yunbei.exe" : L"tools\\Setup.bat";
    if ((long long)ShellExecuteW(NULL, L"open", path, NULL, NULL, 1) <= 32) {
        MessageBoxW(NULL, L"启动失败，请打开 tools 文件夹并运行 Setup.bat。", title, 0x10);
        ExitProcess(1);
    }
    ExitProcess(0);
}
