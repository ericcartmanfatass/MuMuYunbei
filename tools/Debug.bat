@echo off
setlocal
cd /d "%~dp0.."
if not exist logs mkdir logs
set "REPORT=logs\winui-startup.log"
set "OUT=bin"
>"%REPORT%" echo [%DATE% %TIME%] WinUI 0.2.14
call :files
if not exist "bin\Yunbei.exe" goto repair
if not exist "bin\Yunbei.pri" goto repair
if not exist "bin\App.xbf" goto repair
if not exist "engine\runtime\yunbei.ready" goto repair
goto launch
:repair
call tools\Setup.bat --prepare
if errorlevel 1 goto failed
call :files
:launch
echo Starting Yunbei. Leave this window open until the app exits.
echo Report: "%~dp0..\%REPORT%"
>>"%REPORT%" echo [%DATE% %TIME%] Starting Yunbei.exe
start "" /wait "%~dp0..\bin\Yunbei.exe"
set "YUNBEI_EXIT=%ERRORLEVEL%"
>>"%REPORT%" echo [%DATE% %TIME%] Exit code: %YUNBEI_EXIT%
if "%YUNBEI_EXIT%"=="0" exit /b 0
echo Exit code: %YUNBEI_EXIT%
powershell.exe -NoProfile -NonInteractive -Command "$file = 'logs\winui-startup.log'; ('Exit code (hex) 0x{0:X8}' -f [int]$env:YUNBEI_EXIT) | Add-Content -Path $file -Encoding UTF8; Start-Sleep -Seconds 2; Get-WinEvent -FilterHashtable @{LogName='Application'; Id=1000,1001,1026; StartTime=(Get-Date).AddMinutes(-2)} -ErrorAction SilentlyContinue | Where-Object { $_.Message -match '\bYunbei\.(exe|dll)\b' } | Select-Object -First 3 TimeCreated,Id,ProviderName,Message | Format-List | Out-String -Width 250 | Add-Content -Path $file -Encoding UTF8"
echo See "%~dp0..\%REPORT%" for the exit code and any Windows crash events for Yunbei.
pause
exit /b 1

:failed
>>"%REPORT%" echo Launch preparation failed. See winui-build.log if setup ran.
exit /b 1

:files
for %%F in (Yunbei.exe Yunbei.dll Yunbei.pri App.xbf Microsoft.UI.Xaml.dll Microsoft.UI.Xaml.Controls.pri) do (
  if exist "%OUT%\%%F" (
    for %%A in ("%OUT%\%%F") do >>"%REPORT%" echo %%F  %%~zA bytes
  ) else (
    >>"%REPORT%" echo %%F  missing
  )
)
exit /b 0
