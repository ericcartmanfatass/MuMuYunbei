@echo off
setlocal
cd /d "%~dp0"
if not exist "..\engine\winui_host.py" (
    echo Copy the tools folder into the existing Yunbei installation first.
    pause
    exit /b 1
)
tasklist /FI "IMAGENAME eq Yunbei.exe" /NH 2>nul | findstr /I /L /C:"Yunbei.exe" >nul
if not errorlevel 1 (
    echo Close the running Yunbei window, then run this updater again.
    pause
    exit /b 1
)
call Setup.bat --ui-only
exit /b %ERRORLEVEL%
