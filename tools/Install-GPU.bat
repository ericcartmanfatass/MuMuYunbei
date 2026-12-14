@echo off
setlocal
cd /d "%~dp0.."
title Yunbei GPU Setup

if not exist "engine\runtime\python.exe" goto not_ready
if not exist "engine\runtime\yunbei.ready" goto not_ready

echo Close Yunbei Assistant before continuing.
echo This installs the DirectML runtime inside engine\runtime.
echo The runtime contains both GPU and CPU providers.
echo Internet access is required. Downloading packages may take several minutes.
pause

set "GPU_CACHE=tools\gpu_package_cache"
if not exist "%GPU_CACHE%" mkdir "%GPU_CACHE%"
echo Downloading GPU runtime and its dependencies...
"engine\runtime\python.exe" -I -m pip download --only-binary=:all: --dest "%GPU_CACHE%" "onnxruntime-directml>=1.18,<2"
if errorlevel 1 goto download_failed
echo Downloading a CPU runtime for recovery...
"engine\runtime\python.exe" -I -m pip download --only-binary=:all: --no-deps --dest "%GPU_CACHE%" "onnxruntime>=1.18,<2"
if errorlevel 1 goto download_failed

echo Replacing the runtime in this virtual environment...
"engine\runtime\python.exe" -I -m pip uninstall -y onnxruntime onnxruntime-gpu onnxruntime-directml
if errorlevel 1 goto restore_cpu
"engine\runtime\python.exe" -I -m pip install --no-index --find-links="%GPU_CACHE%" "onnxruntime-directml>=1.18,<2"
if errorlevel 1 goto restore_cpu
"engine\runtime\python.exe" -I -c "import onnxruntime as r,sys; print('Providers:', r.get_available_providers()); sys.exit(0 if 'DmlExecutionProvider' in r.get_available_providers() else 1)"
if errorlevel 1 goto restore_cpu

echo GPU components are ready. Open the root launcher and enable GPU in the assistant.
pause
exit /b 0

:not_ready
echo Run tools\Setup.bat once and let it install the basic dependencies first.
pause
exit /b 1

:download_failed
echo Download failed. The existing runtime was not changed.
echo Check the network and share the error above if needed.
pause
exit /b 1

:restore_cpu
echo GPU installation failed. Restoring the CPU runtime from the downloaded package...
"engine\runtime\python.exe" -I -m pip uninstall -y onnxruntime-directml
"engine\runtime\python.exe" -I -m pip install --no-index --find-links="%GPU_CACHE%" "onnxruntime>=1.18,<2"
if errorlevel 1 goto restore_failed
"engine\runtime\python.exe" -I -c "import onnxruntime as r; print('Providers:', r.get_available_providers())"
if errorlevel 1 goto restore_failed
echo CPU runtime restored. Share the GPU installation error above for help.
pause
exit /b 1

:restore_failed
echo CPU recovery failed. Close the assistant and share this window for help.
pause
exit /b 1
