"""云贝通知。界面只提交设置快照和事件，网络请求由独立线程串行处理。"""
from __future__ import annotations

import ctypes
import json
import queue
import re
import ssl
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

EVENTS = {"pause": "等待处理", "error": "运行异常", "done": "任务完成", "stop": "已停止", "test": "测试通知"}
DEFAULT_MESSAGE = "【云贝助手 · {event}】\n{task}  ·  {instance}\n{message}\n{time}  ·  已运行 {duration}"
DEFAULT_BODY = '{"text": "{text}"}'


@dataclass(frozen=True)
class Settings:
    enabled: bool = False
    channel: str = "telegram"
    token: str = field(default="", repr=False)
    chat: str = ""
    url: str = field(default="", repr=False)
    events: tuple[str, ...] = ("pause", "error")
    cooldown: int = 5
    template: str = DEFAULT_MESSAGE
    body: str = DEFAULT_BODY


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def _protect(data: bytes, encrypt: bool) -> bytes:
    """Windows DPAPI，当前用户范围，禁止请求交互式凭据。"""
    buf = ctypes.create_string_buffer(data)
    src = _Blob(len(data), ctypes.addressof(buf))
    dst = _Blob()
    api = ctypes.windll.crypt32
    operation = api.CryptProtectData if encrypt else api.CryptUnprotectData
    if not operation(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(dst.data, dst.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dst.data))


def save(path: Path, settings: Settings) -> None:
    payload = _protect(json.dumps(asdict(settings), ensure_ascii=False).encode("utf-8"), True)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_bytes(payload)
    temp.replace(path)


def load(path: Path) -> Settings:
    if not path.is_file():
        return Settings()
    fields = json.loads(_protect(path.read_bytes(), False))
    fields["events"] = tuple(fields["events"])
    return Settings(**fields)


def context(event: str, task: str, message: str, instance: str, elapsed: int, summary: str) -> dict[str, str]:
    # 只发送任务事件本身。屏幕文字、附件、堆栈和本机截图位置保留在本地。
    message = re.split(r"\n(?:最后)?画面已保存在[：:]|\nTraceback ", message, maxsplit=1)[0]
    message = re.sub(r"https?://\S+", "（链接已省略）", message, flags=re.I)
    message = re.sub(r"(?i)[a-z]:[\\/][^\r\n]*", "（本地路径已省略）", message)
    return {
        "event": EVENTS[event], "event_id": event, "task": task, "message": message[:800],
        "instance": instance, "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "duration": f"{elapsed // 3600:02d}:{elapsed // 60 % 60:02d}:{elapsed % 60:02d}",
        "summary": summary,
    }


def sample() -> dict[str, str]:
    return context("test", "通知设置", "这是一条测试消息，收到即表示通知通道可用。",
                   "本机", 0, "仅测试通知，未执行任务。")


def _replace(value: str, fields: dict[str, str]) -> str:
    def substitute(match):
        key = match[1]
        if key not in fields:
            raise ValueError("未知变量 " + match[0])
        return fields[key]
    return re.sub(r"\{(\w+)\}", substitute, value)


def render(settings: Settings, fields: dict[str, str]) -> str:
    text = _replace(settings.template, fields).strip()
    if not text:
        raise ValueError("请填写消息模板。")
    return text


def _json_body(template: str, values: dict[str, str]) -> dict:
    # 先解析结构再替换字符串，避免消息里的换行、引号或反斜杠破坏 JSON。
    def expand(item):
        if isinstance(item, str):
            return _replace(item, values)
        if isinstance(item, list):
            return [expand(v) for v in item]
        if isinstance(item, dict):
            return {k: expand(v) for k, v in item.items()}
        return item

    try:
        body = json.loads(template)
    except json.JSONDecodeError as exc:
        raise ValueError(f"请求体 JSON 格式有误，第 {exc.lineno} 行第 {exc.colno} 列。") from None
    if not isinstance(body, dict) or not body:
        raise ValueError("请求体需要一个非空的 JSON 对象。")
    return expand(body)


def validate(settings: Settings, *, manual: bool = False) -> None:
    if not 0 <= settings.cooldown <= 1440:
        raise ValueError("去重间隔请填写 0～1440 分钟。")
    if not manual and not settings.enabled:
        return
    if not manual and not settings.events:
        raise ValueError("请至少选择一种通知事件。")
    if settings.channel == "telegram":
        if not re.fullmatch(r"[0-9]+:[a-zA-Z0-9_-]+", settings.token):
            raise ValueError("请填写 BotFather 提供的 Bot Token。")
        if not settings.chat:
            raise ValueError("请填写 Chat ID 或频道用户名。")
    else:
        try:
            url = urlsplit(settings.url)
            valid = (url.scheme in ("https", "http") and url.hostname and url.port != 0
                     and not url.username and not url.password and not url.fragment
                     and settings.url.isascii() and not re.search(r"\s", settings.url))
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("请填写完整的 HTTP 或 HTTPS Webhook 地址，中文请先做 URL 编码。")
    fields = sample()
    text = render(settings, fields)
    if settings.channel == "json":
        _json_body(settings.body, {**fields, "text": text})


class _Direct(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _Rejected(Exception):
    """只包含本地生成的错误提示，不含对端返回的原文。"""


def preview(settings: Settings) -> str:
    fields = sample()
    text = render(settings, fields)
    if settings.channel == "json":
        data = _json_body(settings.body, {**fields, "text": text})
        return json.dumps(data, ensure_ascii=False, indent=2)
    return text[:4096] if settings.channel == "telegram" else text


def _send(settings: Settings, fields: dict[str, str]) -> str:
    text = render(settings, fields)
    url = settings.url
    if settings.channel == "telegram":
        url = f"https://api.telegram.org/bot{settings.token}/sendMessage"
        payload = {"chat_id": settings.chat, "text": text[:4096],
                   "link_preview_options": {"is_disabled": True}}
    elif settings.channel == "json":
        payload = _json_body(settings.body, {**fields, "text": text})
    else:
        payload = None
    if payload is None:
        data, kind = text.encode("utf-8"), "text/plain"
    else:
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        kind = "application/json"
    request = Request(url, data=data, headers={"Content-Type": kind + "; charset=utf-8",
                                              "User-Agent": "MuMuYunbei/0.2.1"}, method="POST")
    with build_opener(_Direct()).open(request, timeout=8) as response:
        status = response.status
        raw = response.read(65536)
    try:
        result = json.loads(raw)
    except (ValueError, UnicodeError):
        result = None
    if settings.channel == "telegram":
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise _Rejected("Telegram 未确认发送，请检查机器人和会话权限。")
        return "Telegram 已确认发送"
    if isinstance(result, dict):
        if result.get("ok") is False or result.get("success") is False:
            raise _Rejected("Webhook 返回失败，请检查接收端配置。")
        for key in ("errcode", "StatusCode", "code"):
            if key in result and str(result[key]) not in {"0", "200", "201", "202", "204", "OK", "ok"}:
                raise _Rejected(f"Webhook 返回非成功的 {key}，请检查请求体。")
    return f"Webhook 已响应（HTTP {status}）"


def _deliver(settings: Settings, fields: dict[str, str]) -> tuple[bool, str]:
    try:
        return True, _send(settings, fields)
    except _Rejected as exc:
        return False, str(exc)
    except HTTPError as exc:
        exc.close()
        hints = {400: "请检查 Chat ID 或请求内容", 401: "认证信息无效", 403: "接收端拒绝，请确认发送权限",
                 404: "请检查 Token 或地址", 429: "请求过于频繁，请稍后再试"}
        hint = hints.get(exc.code, "请填写最终地址" if 300 <= exc.code < 400 else "接收端请求失败")
        return False, f"HTTP {exc.code}，{hint}"
    except (OSError, HTTPException) as exc:
        cause = exc.reason if isinstance(exc, URLError) else exc
        if isinstance(cause, TimeoutError):
            return False, "连接或读取超时，请检查网络和代理"
        if isinstance(cause, ssl.SSLError):
            return False, "TLS 连接失败，请检查证书与系统时间"
        return False, "无法连接，请检查网络、代理和接收端地址"
    except Exception:
        # urllib 的异常可能包含整个请求地址，禁止原样写入日志。
        return False, "发送失败，请检查通知模板、地址及接收端响应"


class Notifications:
    def __init__(self, path: Path, ui_queue: queue.Queue):
        self.path = path
        self.ui_queue = ui_queue
        self.load_error = ""
        try:
            self.settings = load(path)
        except (OSError, ValueError, TypeError, KeyError):
            self.settings = Settings()
            self.load_error = "通知设置读取失败，请使用原 Windows 账户或重新配置。"
        self._jobs = queue.Queue()
        threading.Thread(target=self._work, name="notifications", daemon=True).start()

    def configure(self, settings: Settings) -> None:
        validate(settings)
        save(self.path, settings)
        self.settings = settings
        self.load_error = ""

    def send_test(self, settings: Settings) -> None:
        validate(settings, manual=True)
        self._jobs.put((settings, sample(), None))

    def publish(self, event: str, run: float, fields: dict[str, str]) -> None:
        cfg = self.settings
        if cfg.enabled and event in cfg.events:
            self._jobs.put((cfg, fields, run))

    def drain(self) -> None:
        """仅供正常退出前等待已入队的通知。"""
        complete = threading.Event()
        self._jobs.put(complete)
        complete.wait()

    def _work(self) -> None:
        recent = {}
        current_run = None
        while True:
            item = self._jobs.get()
            if isinstance(item, threading.Event):
                item.set()
                continue
            settings, fields, run = item
            manual = run is None
            if not manual:
                if settings != self.settings:
                    continue
                if (run, settings) != current_run:
                    recent.clear()
                    current_run = (run, settings)
                key = (fields["event_id"], fields["task"], fields["instance"], fields["message"])
                if time.monotonic() - recent.get(key, float("-inf")) < settings.cooldown * 60:
                    self.ui_queue.put(("notification", (False, True, "重复事件已合并")))
                    continue
            ok, detail = _deliver(settings, fields)
            if ok and not manual and settings == self.settings:
                recent[key] = time.monotonic()
            self.ui_queue.put(("notification", (manual, ok, detail)))
