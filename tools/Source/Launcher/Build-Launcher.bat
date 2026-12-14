@echo off
setlocal
cd /d "%~dp0"
rem Optional. Run in an x64 Visual Studio Native Tools prompt.
rc.exe /nologo Launcher.rc || exit /b 1
cl.exe /nologo /utf-8 /O1 /GS- /Zl /c YunbeiLauncher.c || exit /b 1
link.exe /nologo /nodefaultlib /machine:x64 /entry:LaunchYunbei /subsystem:windows /out:YunbeiLauncher.exe YunbeiLauncher.obj Launcher.res kernel32.lib shell32.lib user32.lib
