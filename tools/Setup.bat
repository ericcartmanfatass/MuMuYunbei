@echo off
setlocal
cd /d "%~dp0.."
title Yunbei Assistant 0.2.14 - Setup
set "FRONTEND=false"
if /i "%~1"=="--ui-only" set "FRONTEND=true"
if "%FRONTEND%"=="true" (
    if not exist "engine\runtime\yunbei.ready" goto needengine
    if not exist "engine\runtime\python.exe" goto needengine
)
if not exist logs mkdir logs
if not exist bin mkdir bin
set "DOTNET_NOLOGO=1"
set "DOTNET_CLI_TELEMETRY_OPTOUT=1"
set "DOTNET=%ProgramFiles%\dotnet\dotnet.exe"
if not exist "%DOTNET%" set "DOTNET=dotnet"
echo [1/3] Preparing WinUI build files...
"%DOTNET%" --list-sdks 2>nul | findstr /b /l "10.0." >nul
if not errorlevel 1 goto unpack
echo Microsoft .NET 10 SDK x64 is required for the first build.
echo https://dotnet.microsoft.com/download/dotnet/10.0
where winget.exe >nul 2>&1
if errorlevel 1 goto failed
choice /C YN /M "Install Microsoft.DotNet.SDK.10 x64 via WinGet"
if errorlevel 2 goto failed
winget install --id Microsoft.DotNet.SDK.10 --exact --source winget --architecture x64
if errorlevel 1 goto failed
set "DOTNET=%ProgramFiles%\dotnet\dotnet.exe"
:unpack
powershell.exe -NoProfile -NonInteractive -Command "$ErrorActionPreference='Stop'; Expand-Archive -LiteralPath '.\tools\Source.zip' -DestinationPath '.\tools\build' -Force"
if errorlevel 1 goto failed
if "%FRONTEND%"=="true" (
    echo [2/3] Updating the WinUI front end only. NuGet may download dependencies...
) else (
    echo [2/3] Publishing WinUI and the local Python runtime. Internet access is required...
)
pushd "tools\build\WinUI" || goto failed
"%DOTNET%" publish Yunbei.csproj -c Release -p:Platform=x64 -p:FrontendOnly=%FRONTEND% -r win-x64 --self-contained true -o "..\..\..\bin" -fl "-flp:logfile=..\..\..\logs\winui-build.log;verbosity=normal"
set "BUILD_STATUS=%ERRORLEVEL%"
popd
if not "%BUILD_STATUS%"=="0" goto failed
for %%F in (bin\Yunbei.exe bin\Yunbei.dll bin\Yunbei.pri bin\App.xbf engine\runtime\python.exe) do (
    if not exist "%%F" goto incomplete
    for %%A in ("%%F") do if %%~zA EQU 0 goto incomplete
)
if "%FRONTEND%"=="true" (
    echo [3/3] WinUI updated. Python and OCR were kept in place.
    goto launch
)
echo [3/3] Setting up OCR and importing your previous settings...
"engine\runtime\python.exe" -I -X utf8 "tools\Prepare.py"
if errorlevel 1 goto failed
echo Setup complete.
:launch
if /i not "%~1"=="--prepare" start "" "%~dp0..\bin\Yunbei.exe"
exit /b 0
:needengine
echo No existing engine found. For a fresh installation, use the complete package and run tools\Setup.bat.
pause
exit /b 1
:incomplete
echo One or more runtime files are missing. Check the publish log.
:failed
echo Setup did not finish. See the error above and logs\winui-build.log if present.
if "%FRONTEND%"=="true" echo Close Yunbei and run tools\Update-UI.bat to retry.
if "%FRONTEND%"=="false" echo Run tools\Setup.bat to retry.
pause
exit /b 1
