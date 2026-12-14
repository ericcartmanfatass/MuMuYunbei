"""仅首次安装和手动修复时运行，使用项目自己的解释器。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from importlib.metadata import distributions

root = Path(__file__).resolve().parents[1]
runtime = root / "engine" / "runtime"
local = Path(os.environ["LOCALAPPDATA"])
old = local / "MuMuYunbeiAssistant"
data = local / "MuMuYunbeiAssistant-WinUI"
ready = runtime / "yunbei.ready"


def migrate():
    data.mkdir(parents=True, exist_ok=True)
    stamp = data / "settings-imported"
    if stamp.exists():
        return
    for name in ("config.json", "notifications.bin"):
        src, dest = old / name, data / name
        if src.is_file() and not dest.exists():
            tmp = data / (name + ".import")
            shutil.copyfile(src, tmp)
            tmp.replace(dest)
            print("Imported", name)
    stamp.write_text("0.2.1\n", encoding="ascii")


def install(*args):
    subprocess.run([sys.executable, "-I", "-m", "pip", "--disable-pip-version-check",
                    "install", "--no-user", "--no-warn-script-location", *args], check=True)


def prepare():
    migrate()
    ready.unlink(missing_ok=True)
    cfg = data / "config.json"
    gpu = False
    if cfg.exists():
        try:
            gpu = bool(json.loads(cfg.read_text(encoding="utf-8-sig")).get("use_gpu"))
        except json.JSONDecodeError:
            print("Saved configuration needs attention. It has been kept unchanged.")

    install("-r", str(root / "engine" / "requirements.txt"))
    installed = {d.metadata["Name"].lower().replace("_", "-") for d in distributions()}
    if not installed.intersection({"onnxruntime", "onnxruntime-directml"}):
        if gpu:
            try:
                install("onnxruntime-directml>=1.18,<2")
            except subprocess.CalledProcessError:
                print("DirectML download failed. Installing the CPU runtime instead.")
                install("onnxruntime>=1.18,<2")
                print("Turn off GPU in the app or run tools\\Install-GPU.bat before starting a task.")
        else:
            install("onnxruntime>=1.18,<2")
    try:
        install("--only-binary=:all:", "--no-deps", "--retries", "1", "windows-capture==2.0.1")
    except subprocess.CalledProcessError:
        print("Optional capture package unavailable. Using the original capture fallback.")
    ready.write_text("0.2.1\n", encoding="ascii")


if __name__ == "__main__":
    prepare()
