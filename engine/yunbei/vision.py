from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

import cv2
import numpy as np

from .paths import RESOURCES


def compact(value: str) -> str:
    return re.sub(r"\s+", "", value).lower()


@dataclass(frozen=True)
class Hit:
    text: str
    score: float
    x: int
    y: int
    w: int
    h: int

    @property
    def rect(self) -> tuple[int, int, int, int]:
        return self.x, self.y, self.w, self.h

    @property
    def center(self) -> tuple[int, int]:
        return self.x + self.w // 2, self.y + self.h // 2


@dataclass(frozen=True)
class ReservationButton:
    state: str
    rect: tuple[int, int, int, int]


@dataclass(frozen=True)
class RewardButton:
    state: str
    rect: tuple[int, int, int, int]


class Frame:
    def __init__(self, image: np.ndarray, hits: list[Hit], node_matches: int = 0,
                 node_ad_close: tuple[int, int, int, int] | None = None, button_nodes=None):
        self.image = image
        self.h, self.w = image.shape[:2]
        self.hits = hits
        self.text = " ".join(hit.text for hit in hits)
        self.node_matches = node_matches
        self.node_ad_close = node_ad_close
        self.button_nodes = button_nodes or []

    def region(self, x1: float, y1: float, x2: float, y2: float) -> tuple[int, int, int, int]:
        return int(self.w * x1), int(self.h * y1), int(self.w * (x2 - x1)), int(self.h * (y2 - y1))

    def find_all(self, *terms: str, area: tuple[float, float, float, float] | None = None) -> list[Hit]:
        needles = [compact(x) for x in terms]
        matches = []
        eligible = []
        for hit in self.hits:
            cx, cy = hit.center
            if area and not (area[0] * self.w <= cx <= area[2] * self.w and area[1] * self.h <= cy <= area[3] * self.h):
                continue
            eligible.append(hit)
            value = compact(hit.text)
            if any(n in value for n in needles):
                matches.append(hit)

        # OCR 有时把同一行的按钮文字拆成相邻的多个框，例如“立即” + “预约”。
        # 仅拼接同一行、相邻且刚好组成目标的框，保留准确的点击范围。
        for needle in needles:
            for first in eligible:
                part = compact(first.text)
                if not part or part == needle or not needle.startswith(part):
                    continue
                group = [first]
                for next_hit in sorted(eligible, key=lambda h: h.x):
                    last = group[-1]
                    gap = next_hit.x - (last.x + last.w)
                    if gap < 0 or gap > self.w * 0.05:
                        continue
                    if abs(next_hit.center[1] - first.center[1]) > max(first.h, next_hit.h) * 0.7:
                        continue
                    candidate = part + compact(next_hit.text)
                    if not needle.startswith(candidate):
                        continue
                    group.append(next_hit)
                    part = candidate
                    if part == needle:
                        x1 = min(h.x for h in group)
                        y1 = min(h.y for h in group)
                        x2 = max(h.x + h.w for h in group)
                        y2 = max(h.y + h.h for h in group)
                        matches.append(Hit(needle, min(h.score for h in group), x1, y1, x2 - x1, y2 - y1))
                        break
        return matches

    def find(self, *terms: str, area: tuple[float, float, float, float] | None = None) -> Hit | None:
        matches = self.find_all(*terms, area=area)
        return matches[0] if matches else None

    def has(self, *terms: str) -> bool:
        value = compact(self.text)
        return any(compact(term) in value for term in terms)

    def song_progress(self) -> tuple[int, int] | None:
        for hit in self.hits:
            text = compact(hit.text).replace("／", "/")
            match = re.search(r"(\d{1,2})\s*/\s*(10)", text)
            if match and hit.center[1] < self.h * 0.3:
                return int(match.group(1)), int(match.group(2))
        return None

    def elapsed_seconds(self) -> int | None:
        candidates = []
        for hit in self.hits:
            if hit.center[0] > self.w * 0.52 or hit.center[1] > self.h * 0.9:
                continue
            text = compact(hit.text).replace("：", ":").replace("o", "0")
            joined = re.search(r"(?<![\d:])(\d{1,2}):(\d{2})(\d{1,2}):(\d{2})(?![\d:])", text)
            if joined and int(joined.group(2)) < 60 and int(joined.group(4)) < 60:
                candidates.append((hit.y, int(joined.group(1)) * 60 + int(joined.group(2))))
                continue
            match = re.search(r"(?<![\d:])(\d{1,2}):(\d{2})(?![\d:])", text)
            if match and int(match.group(2)) < 60:
                candidates.append((hit.y, int(match.group(1)) * 60 + int(match.group(2))))
        return max(candidates, default=(0, None))[1]


class Vision:
    def __init__(self, ocr_threads: int = 2, use_gpu: bool = False):
        # 第一次需要识别时由工作线程加载，打开界面和配置通知无需初始化 OCR。
        from rapidocr import RapidOCR

        cv2.setNumThreads(min(ocr_threads, 2))
        self.use_gpu = use_gpu
        self.gpu_stages: set[str] = set()
        if use_gpu:
            import onnxruntime as ort
            if "DmlExecutionProvider" not in ort.get_available_providers():
                raise RuntimeError("未发现 DirectML GPU 组件。请关闭助手，运行 tools 文件夹内的 Install-GPU.bat，完成后重新启动。")
        self.engine = RapidOCR(params={
            "EngineConfig.onnxruntime.intra_op_num_threads": ocr_threads,
            "EngineConfig.onnxruntime.inter_op_num_threads": 1,
            "EngineConfig.onnxruntime.use_dml": use_gpu,
        })
        self.ocr_image: np.ndarray | None = None
        self.ocr_hits: list[Hit] = []
        self.region_image: np.ndarray | None = None
        self.region_bounds: tuple[int, int, int, int] | None = None
        self.region_hits: list[Hit] = []
        self.templates = {}
        for name in ("star_filled", "star_outline", "envelope_claim", "envelope_done", "close_round", "close_flash_sale", "music_pause", "menu_hamburger", "menu_hamburger_light", "landing_back"):
            image = cv2.imdecode(np.fromfile(str(RESOURCES / f"{name}.png"), dtype=np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                raise RuntimeError(f"缺少识别素材：{name}.png")
            self.templates[name] = image

    def refresh_ocr(self) -> None:
        """复核首帧重新推理，后续相同画面仍可复用结果。"""
        self.ocr_image = self.region_image = None

    def _read_text(self, image: np.ndarray, x_offset: int = 0, y_offset: int = 0) -> list[Hit]:
        result = self.engine(image, text_score=0.28)
        if self.use_gpu:
            for name, model in (("文字检测", self.engine.text_det), ("方向分类", self.engine.text_cls),
                                ("文字识别", self.engine.text_rec)):
                if model is None or name in self.gpu_stages:
                    continue
                providers = model.session.session.get_providers()
                if not providers or providers[0] != "DmlExecutionProvider":
                    raise RuntimeError(f"GPU {name}模型未启用 DirectML，会话提供方：{providers}。请停止任务，检查 GPU 组件或切回 CPU。")
                self.gpu_stages.add(name)
        hits = []
        if result.boxes is not None and result.txts is not None:
            for points, text, score in zip(result.boxes, result.txts, result.scores):
                xy = np.asarray(points, dtype=float)
                x1, y1 = xy.min(axis=0)
                x2, y2 = xy.max(axis=0)
                hits.append(Hit(str(text), float(score), int(x1) + x_offset, int(y1) + y_offset,
                                max(1, int(x2 - x1)), max(1, int(y2 - y1))))
        return hits

    def recognize_region(self, image: np.ndarray, area: tuple[float, float, float, float]) -> Frame:
        h, w = image.shape[:2]
        x1, y1, x2, y2 = int(w * area[0]), int(h * area[1]), int(w * area[2]), int(h * area[3])
        crop = np.ascontiguousarray(image[y1:y2, x1:x2])
        bounds = (x1, y1, x2, y2)
        if self.region_bounds == bounds and self.region_image is not None and np.array_equal(crop, self.region_image):
            hits = self.region_hits.copy()
        else:
            hits = self._read_text(crop, x1, y1)
            self.region_image = crop.copy()
            self.region_bounds = bounds
            self.region_hits = hits.copy()
        return Frame(image, hits)

    def recognize(self, image: np.ndarray, nodes=None, reference: np.ndarray | None = None) -> Frame:
        if self.ocr_image is not None and np.array_equal(image, self.ocr_image):
            hits = self.ocr_hits.copy()
        else:
            hits = self._read_text(image)
            self.ocr_image = image.copy()
            self.ocr_hits = hits.copy()
        node_matches = 0
        close_candidates: set[tuple[int, int, int, int]] = set()
        button_nodes = []
        additions: list[Hit] = []
        if nodes and reference is not None and reference.shape == image.shape:
            for node in nodes:
                x, y, w, h = node.rect
                if w * h > image.shape[0] * image.shape[1] * 0.25:
                    continue
                if (node.clickable and compact(node.description) in ("关闭", "close")
                        and x >= image.shape[1] * 0.80 and y < image.shape[0] * 0.20
                        and w < image.shape[1] * 0.20 and h < image.shape[0] * 0.15):
                    before = reference[y:y + h, x:x + w]
                    now = image[y:y + h, x:x + w]
                    if before.size and before.shape == now.shape and float(np.mean(cv2.absdiff(before, now))) <= 12.0:
                        close_candidates.add(node.rect)
                value = compact(node.text)
                if len(value) < 2:
                    continue
                if value in ("立即领取", "立即预约", "明日来领", "明日來領"):
                    before = reference[y:y + h, x:x + w]
                    now = image[y:y + h, x:x + w]
                    if before.size and before.shape == now.shape and float(np.mean(cv2.absdiff(before, now))) <= 12.0:
                        button_nodes.append(node)
                for hit in hits:
                    x1, y1 = max(x, hit.x), max(y, hit.y)
                    x2, y2 = min(x + w, hit.x + hit.w), min(y + h, hit.y + hit.h)
                    overlap = max(0, x2 - x1) * max(0, y2 - y1)
                    if overlap < min(w * h, hit.w * hit.h) * 0.35:
                        continue
                    other = compact(hit.text)
                    if len(other) < 2:
                        continue
                    if re.findall(r"\d+", value) != re.findall(r"\d+", other):
                        continue
                    same = value == other or value in other or other in value
                    if not same and SequenceMatcher(None, value, other).ratio() < 0.75:
                        continue
                    before = reference[y:y + h, x:x + w]
                    now = image[y:y + h, x:x + w]
                    if before.size == 0 or before.shape != now.shape:
                        continue
                    # 节点导出和截图存在时间差，变化明显的区域只使用当前截图识别。
                    if float(np.mean(cv2.absdiff(before, now))) > 12.0:
                        continue
                    node_matches += 1
                    if value != other:
                        # 保留屏幕上 OCR 的实际文字区域，避免点击被遮挡的节点位置。
                        additions.append(Hit(node.text, hit.score, hit.x, hit.y, hit.w, hit.h))
                    break
        node_ad_close = next(iter(close_candidates)) if len(close_candidates) == 1 else None
        return Frame(image, hits + additions, node_matches, node_ad_close, button_nodes)

    def looks_like_reward_popup(self, frame: Frame) -> bool:
        if hasattr(frame, "_looks_like_reward_popup"):
            return frame._looks_like_reward_popup
        frame._looks_like_reward_popup = False
        h, w = frame.h, frame.w
        center = frame.image[int(h * 0.20):int(h * 0.75), int(w * 0.08):int(w * 0.92)]
        pale = float(np.mean(np.all(center >= 190, axis=2)))
        if pale <= 0.27:
            return False
        hsv = cv2.cvtColor(center, cv2.COLOR_BGR2HSV)
        red = cv2.bitwise_or(cv2.inRange(hsv, (0, 110, 130), (12, 255, 255)),
                             cv2.inRange(hsv, (165, 110, 130), (179, 255, 255)))
        red_ratio = float(np.mean(red > 0))
        side = frame.image[int(h * 0.20):int(h * 0.70), :int(w * 0.06)]
        shade = float(np.mean(side))
        benefit = frame.find("VIP特权", "云贝额外福利", area=(0.12, 0.30, 0.88, 0.68))
        frame._looks_like_reward_popup = red_ratio > 0.025 and (
            (shade < 115.0 and bool(self.close_button(frame))) or (shade < 165.0 and bool(benefit)))
        return frame._looks_like_reward_popup

    def enrich_reward_popup(self, frame: Frame) -> Frame:
        region = self.recognize_region(frame.image, (0.06, 0.14, 0.94, 0.80))
        enriched = Frame(frame.image, region.hits + frame.hits, frame.node_matches, frame.node_ad_close, frame.button_nodes)
        enriched._reward_enriched = True
        return enriched

    def rating_progress_area(self, frame: Frame) -> tuple[float, float, float, float] | None:
        times = [hit for hit in frame.hits if hit.center[0] < frame.w * 0.52
                 and hit.center[1] < frame.h * 0.90 and re.search(r"\d{1,2}[:：]\d{2}", hit.text)]
        if not times:
            return None
        elapsed = max(times, key=lambda hit: hit.y)
        labels = [hit for hit in frame.hits if any(word in compact(hit.text) for word in ("聆听", "评定"))
                  and abs(hit.center[1] - elapsed.center[1]) < frame.h * 0.30]
        if not labels:
            return None
        label = min(labels, key=lambda hit: abs(hit.center[1] - elapsed.center[1]))
        top = max(0.0, min(elapsed.y, label.y) / frame.h - 0.05)
        bottom = min(1.0, max(elapsed.y + elapsed.h, label.y + label.h) / frame.h + 0.05)
        return (0.0, top, 1.0, bottom) if bottom - top < 0.55 else None

    def reward_button(self, frame: Frame) -> RewardButton | None:
        """结合金额、云贝文字与弹窗按钮，识别标题被遮挡的奖励弹窗。"""
        if hasattr(frame, "_reward_button"):
            return frame._reward_button
        frame._reward_button = None
        area = (0.08, 0.20, 0.92, 0.80)
        actions = [("extra", hit) for hit in frame.find_all("看广告额外领", "看视频额外领", area=area)]
        actions.extend(("claim", hit) for hit in frame.find_all("立即领取", area=area))
        if not actions:
            return None
        amounts = [hit for hit in frame.hits
                   if re.fullmatch(r"\d{1,5}(?:云贝|雲貝)?", compact(hit.text))
                   and frame.w * 0.20 < hit.center[0] < frame.w * 0.80
                   and frame.h * 0.20 < hit.center[1] < frame.h * 0.68]
        currencies = frame.find_all("云贝", "雲貝", area=(0.12, 0.20, 0.88, 0.70))
        if not amounts or not currencies:
            return None
        hsv = cv2.cvtColor(frame.image, cv2.COLOR_BGR2HSV)
        red = cv2.bitwise_or(cv2.inRange(hsv, (0, 130, 150), (12, 255, 255)),
                             cv2.inRange(hsv, (165, 130, 150), (179, 255, 255)))
        contours, _ = cv2.findContours(red, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for state, hit in actions:
            amount = next((a for a in amounts if frame.h * 0.07 < hit.center[1] - a.center[1] < frame.h * 0.38
                           and any(abs(c.center[1] - a.center[1]) < frame.h * 0.12 for c in currencies)), None)
            if not amount:
                continue
            for contour in contours:
                x, y, w, h = cv2.boundingRect(contour)
                if (w < frame.w * 0.45 or h < frame.h * 0.035 or h > frame.h * 0.14
                        or not frame.w * 0.32 < x + w / 2 < frame.w * 0.68
                        or cv2.contourArea(contour) < w * h * 0.55):
                    continue
                cx, cy = hit.center
                if not (x + w * 0.04 <= cx <= x + w * 0.96 and y + h * 0.10 <= cy <= y + h * 0.90):
                    continue
                panel = frame.image[max(0, amount.y):y, x:x + w]
                if not panel.size or float(np.mean(np.all(panel >= 180, axis=2))) < 0.30:
                    continue
                frame._reward_button = RewardButton(state, (x, y, w, h))
                return frame._reward_button
        return None

    def reward_amount(self, frame: Frame, action: tuple[int, int, int, int]) -> int | None:
        """读取奖励主金额；福利说明和按钮上的额外奖励不参与统计。"""
        bx, by, bw, _ = action
        currencies = [hit for hit in frame.hits if compact(hit.text) in ("云贝", "雲貝")]
        values = set()
        for hit in frame.hits:
            text = compact(hit.text).replace(",", "").replace("，", "")
            match = re.fullmatch(r"(\d{1,6})(云贝|雲貝)?", text)
            if not match or hit.score < 0.75 or hit.h < frame.h * 0.03:
                continue
            if not (bx <= hit.center[0] <= bx + bw and frame.h * 0.16 <= hit.center[1] < by
                    and frame.h * 0.04 < by - hit.center[1] < frame.h * 0.40):
                continue
            currency_nearby = any(c.center[0] >= hit.center[0]
                                  and c.x - (hit.x + hit.w) < frame.w * 0.22
                                  and abs(c.center[1] - hit.center[1]) < max(hit.h, c.h) * 0.7
                                  for c in currencies)
            if match.group(2) or currency_nearby:
                values.add(int(match.group(1)))
        return next(iter(values)) if len(values) == 1 else None

    def reservation_button(self, frame: Frame) -> ReservationButton | None:
        """识别预约页底部按钮：文字必须位于对应颜色的宽按钮内部。"""
        if hasattr(frame, "_reservation_button"):
            return frame._reservation_button
        hsv = cv2.cvtColor(frame.image, cv2.COLOR_BGR2HSV)
        red = cv2.bitwise_or(cv2.inRange(hsv, (0, 130, 150), (12, 255, 255)),
                             cv2.inRange(hsv, (165, 130, 150), (179, 255, 255)))
        gray = cv2.inRange(hsv, (0, 0, 150), (179, 28, 235))
        text_candidates = [(hit.text, hit.center) for hit in frame.find_all("立即领取", "立即预约", "明日来领", "明日來領")]
        for node in frame.button_nodes:
            x, y, w, h = node.rect
            text_candidates.append((node.text, (x + w // 2, y + h // 2)))
        matches = []
        for color, mask in (("red", red), ("gray", gray)):
            mask[:int(frame.h * 0.56), :] = 0
            contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            for contour in contours:
                x, y, w, h = cv2.boundingRect(contour)
                if (w < frame.w * 0.52 or h < frame.h * 0.035 or h > frame.h * 0.14
                        or x < frame.w * 0.02 or x + w > frame.w * 0.98
                        or not frame.w * 0.35 < x + w / 2 < frame.w * 0.65):
                    continue
                if cv2.contourArea(contour) < w * h * 0.55:
                    continue
                states = set()
                for text, (cx, cy) in text_candidates:
                    if not (x + w * 0.04 <= cx <= x + w * 0.96 and y + h * 0.12 <= cy <= y + h * 0.88):
                        continue
                    text = compact(text)
                    if color == "red" and "立即领取" in text:
                        states.add("claim")
                    if color == "red" and "立即预约" in text:
                        states.add("reserve")
                    if color == "gray" and ("明日来领" in text or "明日來領" in text):
                        states.add("done")
                if len(states) == 1:
                    matches.append((w * h, ReservationButton(states.pop(), (x, y, w, h))))
        states = {button.state for _, button in matches}
        result = min(matches, key=lambda item: item[0])[1] if len(states) == 1 else None
        frame._reservation_button = result
        return result

    def template_hits(
        self,
        frame: Frame,
        name: str,
        area: tuple[float, float, float, float],
        *,
        base_width: int = 416,
        threshold: float = 0.80,
    ) -> list[tuple[float, tuple[int, int, int, int]]]:
        scale = base_width / frame.w
        image = cv2.resize(frame.image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        h, w = image.shape[:2]
        x1, y1, x2, y2 = int(w * area[0]), int(h * area[1]), int(w * area[2]), int(h * area[3])
        roi = image[y1:y2, x1:x2]
        template = self.templates[name]
        candidates = []
        for size_factor in (0.86, 0.94, 1.0, 1.06, 1.14):
            needle = cv2.resize(template, None, fx=size_factor, fy=size_factor, interpolation=cv2.INTER_AREA)
            nh, nw = needle.shape[:2]
            if roi.shape[0] < nh or roi.shape[1] < nw:
                continue
            result = cv2.matchTemplate(roi, needle, cv2.TM_CCOEFF_NORMED)
            ys, xs = np.where(result >= threshold)
            for y, x in zip(ys.tolist(), xs.tolist()):
                candidates.append((float(result[y, x]), (round((x + x1) / scale), round((y + y1) / scale), round(nw / scale), round(nh / scale))))
        candidates.sort(key=lambda item: item[0], reverse=True)
        kept = []
        for candidate in candidates:
            _, (x, y, w, h) = candidate
            if any(abs(x - px) < w * 0.55 and abs(y - py) < h * 0.55 for _, (px, py, _, _) in kept):
                continue
            kept.append(candidate)
        return kept

    def close_button(self, frame: Frame) -> tuple[int, int, int, int] | None:
        hits = self.template_hits(frame, "close_round", (0.32, 0.52, 0.68, 0.90), threshold=0.74)
        if hits:
            return hits[0][1]
        return None

    def ad_end_card_close(self, image: np.ndarray) -> tuple[int, int, int, int] | None:
        """用深色背景和居中的亮色卡片区分常见的广告结束弹窗。"""
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        height, width = gray.shape
        if float(np.mean(gray < 55)) < 0.35:
            return None
        mask = cv2.inRange(gray, 238, 255)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            x, y, w, h = cv2.boundingRect(contour)
            if w >= width * 0.50 and h >= height * 0.20 and 0.25 < (x + w / 2) / width < 0.75:
                center = (x + w / 2) / width
                top = (y + h) / height
                if top < 0.97:
                    area = (max(0.0, center - 0.16), top, min(1.0, center + 0.16), min(0.99, top + 0.26))
                    frame = Frame(image, [])
                    close = self.round_close_button(frame, area, threshold=0.78)
                    if close:
                        return close
                    matches = self.template_hits(frame, "close_round", area, threshold=0.74)
                    if matches:
                        return matches[0][1]
        return None

    def looks_like_ad_end_card(self, image: np.ndarray) -> bool:
        return self.ad_end_card_close(image) is not None

    def landing_back_button(self, image: np.ndarray) -> tuple[int, int, int, int] | None:
        """只检查落地页左上角箭头，正文不做文字识别。"""
        height, width = image.shape[:2]
        scale = 416 / width
        corner = image[:int(height * 0.15), :int(width * 0.15)]
        resized = cv2.resize(corner, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        roi = cv2.cvtColor(resized, cv2.COLOR_BGR2GRAY)
        original = cv2.cvtColor(self.templates["landing_back"], cv2.COLOR_BGR2GRAY)
        best = None
        for size in (0.75, 0.86, 0.94, 1.0, 1.06, 1.14, 1.26):
            template = cv2.resize(original, None, fx=size, fy=size, interpolation=cv2.INTER_AREA)
            h, w = template.shape[:2]
            if roi.shape[0] < h or roi.shape[1] < w:
                continue
            for needle in (template, 255 - template):
                _, score, _, position = cv2.minMaxLoc(cv2.matchTemplate(roi, needle, cv2.TM_CCOEFF_NORMED))
                if score >= 0.80 and (best is None or score > best[0]):
                    best = (score, (round(position[0] / scale), round(position[1] / scale),
                                    round(w / scale), round(h / scale)))
        return best[1] if best else None

    def home_menu_button(self, frame: Frame) -> tuple[tuple[int, int, int, int], str, float] | None:
        matches = []
        for name, theme in (("menu_hamburger", "深色"), ("menu_hamburger_light", "浅色")):
            for score, rect in self.template_hits(frame, name, (0.01, 0.04, 0.12, 0.12), threshold=0.82):
                matches.append((score, rect, theme))
        if not matches:
            return None
        score, rect, theme = max(matches, key=lambda item: item[0])
        return rect, theme, score

    def flash_sale_close_button(self, frame: Frame) -> tuple[int, int, int, int] | None:
        hits = self.template_hits(frame, "close_flash_sale", (0.72, 0.12, 0.99, 0.80), threshold=0.78)
        return hits[0][1] if hits else None

    def round_close_button(self, frame: Frame, area: tuple[float, float, float, float], *,
                           threshold: float = 0.76) -> tuple[int, int, int, int] | None:
        """在指定区域定位圆形叉号，跳过圆形以外的背景。"""
        scale = 416 / frame.w
        image = cv2.resize(frame.image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        h, w = gray.shape
        x1, y1, x2, y2 = int(w * area[0]), int(h * area[1]), int(w * area[2]), int(h * area[3])
        roi = gray[y1:y2, x1:x2]
        original = cv2.cvtColor(self.templates["close_round"], cv2.COLOR_BGR2GRAY)
        best = None
        for factor in (0.70, 0.78, 0.86, 0.94, 1.0, 1.06, 1.14, 1.22):
            needle = cv2.resize(original, None, fx=factor, fy=factor, interpolation=cv2.INTER_AREA)
            nh, nw = needle.shape
            if roi.shape[0] < nh or roi.shape[1] < nw:
                continue
            yy, xx = np.ogrid[:nh, :nw]
            mask = (((xx - (nw - 1) / 2) ** 2 + (yy - (nh - 1) / 2) ** 2)
                    <= (min(nw, nh) * 0.42) ** 2).astype(np.uint8) * 255
            scores = cv2.matchTemplate(roi, needle, cv2.TM_CCOEFF_NORMED, mask=mask)
            np.nan_to_num(scores, copy=False, nan=-1.0, posinf=-1.0, neginf=-1.0)
            _, score, _, (x, y) = cv2.minMaxLoc(scores)
            if score >= threshold and (best is None or score > best[0]):
                best = (score, (round((x + x1) / scale), round((y + y1) / scale),
                                round(nw / scale), round(nh / scale)))
        return best[1] if best else None

    def flash_sale_list_close_button(self, frame: Frame, action: Hit, *, below: float = 0.24) -> tuple[int, int, int, int] | None:
        """只在弹窗按钮下方查找圆形关闭图标。"""
        center_x = action.center[0] / frame.w
        top = (action.y + action.h) / frame.h + 0.01
        bottom = min(0.98, action.center[1] / frame.h + below)
        area = (max(0.0, center_x - 0.16), top, min(1.0, center_x + 0.16), bottom)
        return self.round_close_button(frame, area)

    def ad_top_close_button(self, frame: Frame) -> tuple[int, int, int, int] | None:
        return self.round_close_button(frame, (0.78, 0.01, 0.995, 0.22), threshold=0.82)

    def claim_envelopes(self, frame: Frame, top: float, bottom: float) -> list[tuple[int, int, int, int]]:
        hits = self.template_hits(frame, "envelope_claim", (0.0, top, 1.0, bottom), threshold=0.79)
        return [rect for _, rect in sorted(hits, key=lambda item: item[1][0])]

    def done_envelopes(self, frame: Frame, top: float, bottom: float) -> list[tuple[int, int, int, int]]:
        hits = self.template_hits(frame, "envelope_done", (0.0, top, 1.0, bottom), threshold=0.77)
        return [rect for _, rect in sorted(hits, key=lambda item: item[1][0])]

    def music_playing(self, frame: Frame) -> bool:
        return bool(self.template_hits(frame, "music_pause", (0.68, 0.34, 0.94, 0.82), threshold=0.76))

    def selected_star_count(self, frame: Frame, row_y: int) -> int | None:
        gray = cv2.cvtColor(frame.image, cv2.COLOR_BGR2GRAY)
        radius = max(2, int(frame.w * 0.006))

        def median_at(x_fraction: float) -> float:
            x = int(frame.w * x_fraction)
            return float(np.median(gray[max(0, row_y-radius):min(frame.h, row_y+radius+1), max(0, x-radius):min(frame.w, x+radius+1)]))

        background = median_at(0.42)
        differences = [median_at(x) - background for x in (0.483, 0.579, 0.675, 0.771, 0.867)]
        lighter = [value > 35 for value in differences]
        darker = [value < -35 for value in differences]
        if any(lighter) and any(darker):
            return None
        filled = lighter if any(lighter) else darker
        if not any(filled):
            return None
        count = sum(filled)
        return count if filled == [i < count for i in range(5)] else None

    def stars(self, frame: Frame, area: tuple[float, float, float, float]) -> list[tuple[int, int]]:
        found = []
        for name in ("star_filled", "star_outline"):
            for score, (x, y, w, h) in self.template_hits(frame, name, area, base_width=362, threshold=0.77):
                found.append((score, x + w // 2, y + h // 2))
        found.sort(reverse=True)
        unique = []
        for score, x, y in found:
            if not any(abs(x - ox) < frame.w * 0.035 and abs(y - oy) < frame.h * 0.015 for _, ox, oy in unique):
                unique.append((score, x, y))
        return [(x, y) for _, x, y in sorted(unique, key=lambda item: (item[2], item[1]))]
