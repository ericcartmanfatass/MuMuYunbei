"""目录按当前安装位置解析，避免引用旧项目的代码和配置。"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RESOURCES = ROOT / "resources"
LOG_DIR = ROOT / "logs"
APP_DIR = Path(os.environ["LOCALAPPDATA"]) / "MuMuYunbeiAssistant-WinUI"
CONFIG_PATH = APP_DIR / "config.json"
