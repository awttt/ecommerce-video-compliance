"""按审核命中少量抽帧，用本地 OCR 生成文字位置锚点。"""

from __future__ import annotations

import asyncio
import bisect
import gzip
import hashlib
import json
import logging
import math
import os
import re
import shutil
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from app import paths
from app.core import ocr
from app.core.ffmpeg import VideoProbe, extract_one_frame
from app.core.ocr import OcrEngine, OcrLine
from app.core.text_index import normalize_text, text_similarity
from app.schemas import Finding

log = logging.getLogger(__name__)
MAX_ANCHORS = 6
MAX_JOB_FRAMES = 120
CACHE_VERSION = 4
_CACHE_LOCK = threading.RLock()


@dataclass(frozen=True)
class Anchor:
    t: float
    box: tuple[float, float, float, float]
    text: str
    score: float


@dataclass
class AnchorBudget:
    remaining: int = MAX_JOB_FRAMES


def anchor_times(
    finding: Finding,
    frame_times: list[float],
    duration: float,
    *,
    max_anchors: int = MAX_ANCHORS,
) -> list[float]:
    """在命中首尾及均匀间隔处取帧，短命中只取首尾。"""
    limit = max(1, min(int(max_anchors), MAX_ANCHORS))
    start = min(max(0.0, min(float(finding.start_sec), float(finding.end_sec))), max(0.0, duration))
    end = min(max(0.0, max(float(finding.start_sec), float(finding.end_sec))), max(0.0, duration))
    if duration > 0:
        end = min(end, max(0.0, duration - 1e-3))
    if "封面" in finding.position and 0.5 <= end - start < 3.0:
        targets = [start, (start + end) / 2, end]
    elif end - start < 3.0:
        targets = [start, end]
    elif limit == 1:
        targets = [start]
    else:
        step = max(3.0, (end - start) / (limit - 1))
        targets = [start]
        while targets[-1] + step < end - 1e-6 and len(targets) < limit - 1:
            targets.append(targets[-1] + step)
        targets.append(end)
    model_times = []
    for box in finding.boxes or []:
        try:
            moment = float(box["t"])
        except (KeyError, TypeError, ValueError):
            continue
        if start <= moment <= end:
            model_times.append(moment)
    if end - start >= 3.0 and limit > 1:
        targets[-1] = max(start, end - 1.0)
        if model_times and 0 < end - max(model_times) <= 1.5:
            targets[-1] = max(model_times)
    snapped: list[float] = []
    for target in targets:
        if frame_times:
            index = bisect.bisect_left(frame_times, target)
            candidates = frame_times[max(0, index - 1) : min(len(frame_times), index + 1)]
            if candidates:
                target = min(candidates, key=lambda value: abs(value - target))
        target = round(float(target), 3)
        if not snapped or abs(target - snapped[-1]) > 1e-3:
            snapped.append(target)
    return snapped[:limit]


def anchors_key(video: Path, finding: Finding) -> str:
    """源文件版本、命中信息和 OCR 模型共同决定锚点缓存是否仍有效。"""
    source = Path(video)
    try:
        stat = source.stat()
        file_state = (str(source.resolve()), stat.st_size, stat.st_mtime_ns)
    except OSError:
        file_state = (str(source.resolve()), None, None)
    identity = {
        "file": file_state,
        "finding": finding.id,
        "text": finding.text,
        "position": finding.position,
        "category": finding.category,
        "span": [finding.start_sec, finding.end_sec],
        "boxes": finding.boxes or [],
        "model": ocr.model_signature(),
    }
    payload = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def _cache_path(job_id: str) -> Path:
    safe_id = _safe_job_id(job_id)
    return paths.data_dir() / "ocr_anchors" / f"{safe_id}.json.gz"


def _safe_job_id(job_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(job_id)) or "unknown"


def clear_cache(job_id: str) -> None:
    """删除任务关联的锚点缓存和临时抽帧目录。"""
    root = paths.data_dir() / "ocr_anchors"
    try:
        _cache_path(job_id).unlink(missing_ok=True)
        shutil.rmtree(root / "frames" / _safe_job_id(job_id), ignore_errors=True)
    except OSError as exc:
        log.warning("删除 OCR 锚点缓存失败：%s", exc)


def _load_cached(path: Path, key: str) -> list[Anchor] | None:
    with _CACHE_LOCK:
        try:
            with gzip.open(path, "rt", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError):
            return None
    if not isinstance(payload, dict) or payload.get("version") != CACHE_VERSION:
        return None
    raw = payload.get("anchors", {}).get(key) if isinstance(payload.get("anchors"), dict) else None
    if not isinstance(raw, list):
        return None
    try:
        return [
            Anchor(
                t=float(item["t"]),
                box=tuple(float(value) for value in item["box"]),
                text=str(item["text"]),
                score=float(item["score"]),
            )
            for item in raw
            if isinstance(item, dict) and len(item.get("box", [])) == 4
        ]
    except (KeyError, TypeError, ValueError):
        return None


def _save_cached(path: Path, key: str, anchors: list[Anchor]) -> None:
    with _CACHE_LOCK:
        payload: dict = {"version": CACHE_VERSION, "anchors": {}}
        try:
            if path.is_file():
                with gzip.open(path, "rt", encoding="utf-8") as handle:
                    old = json.load(handle)
                if isinstance(old, dict) and old.get("version") == CACHE_VERSION and isinstance(old.get("anchors"), dict):
                    payload["anchors"] = old["anchors"]
        except (OSError, ValueError):
            pass
        payload["anchors"][key] = [
            {"t": item.t, "box": list(item.box), "text": item.text, "score": item.score}
            for item in anchors
        ]
        temporary: Path | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp", delete=False) as raw:
                temporary = Path(raw.name)
            with gzip.open(temporary, "wt", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
            os.replace(temporary, path)
        except OSError as exc:
            log.warning("OCR 锚点缓存写入失败：%s", exc)
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def _line_box(line: OcrLine) -> tuple[float, float, float, float] | None:
    if not line.text.strip():
        return None
    xs = [point[0] for point in line.quad]
    ys = [point[1] for point in line.quad]
    x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
    if x1 <= x0 or y1 <= y0:
        return None
    return x0, y0, x1, y1


def _combined_lines(lines: list[OcrLine]) -> list[OcrLine]:
    """把同一行且相邻的 OCR 小框合成候选，兼容文字被 det 拆行。"""
    rows: list[list[tuple[OcrLine, tuple[float, float, float, float]]]] = []
    for line in sorted(lines, key=lambda item: (min(point[1] for point in item.quad), min(point[0] for point in item.quad))):
        bounds = _line_box(line)
        if bounds is None:
            continue
        x0, y0, x1, y1 = bounds
        height = y1 - y0
        row = next(
            (
                current
                for current in reversed(rows)
                if min(y1, max(item[1][3] for item in current))
                - max(y0, min(item[1][1] for item in current))
                >= 0.5 * max(height, max(item[1][3] - item[1][1] for item in current))
                and max(
                    0.0,
                    x0 - max(item[1][2] for item in current),
                    min(item[1][0] for item in current) - x1,
                )
                <= 0.6 * max(height, max(item[1][3] - item[1][1] for item in current))
            ),
            None,
        )
        if row is None:
            rows.append([(line, bounds)])
        else:
            row.append((line, bounds))
    combined: list[OcrLine] = []
    for row in rows:
        row.sort(key=lambda item: item[1][0])
        quad = (
            (min(item[1][0] for item in row), min(item[1][1] for item in row)),
            (max(item[1][2] for item in row), min(item[1][1] for item in row)),
            (max(item[1][2] for item in row), max(item[1][3] for item in row)),
            (min(item[1][0] for item in row), max(item[1][3] for item in row)),
        )
        combined.append(
            OcrLine(
                quad=quad,
                text="".join(item[0].text for item in row),
                score=min(item[0].score for item in row),
            )
        )
    return combined


def match_anchor_text(
    finding_text: str,
    lines: list[OcrLine],
    *,
    t: float = 0.0,
    frame_size: tuple[int, int] = (1, 1),
    crop_origin: tuple[int, int] = (0, 0),
    crop_scale: tuple[float, float] = (1.0, 1.0),
) -> list[Anchor]:
    """筛选原文相似的 OCR 行，并将裁剪坐标换算为整帧 0–1 坐标。"""
    target = normalize_text(finding_text)
    width, height = frame_size
    if not target or width <= 0 or height <= 0:
        return []
    def matching_lines(candidates: list[OcrLine]) -> list[OcrLine]:
        return [
            line
            for line in candidates
            if normalize_text(line.text)
            and (
                text_similarity(finding_text, line.text) >= 0.6
                or target in normalize_text(line.text)
                or normalize_text(line.text) in target
            )
        ]

    direct = matching_lines(lines)
    preferred = [line for line in direct if target in normalize_text(line.text)]
    candidates = preferred or matching_lines(_combined_lines(lines)) or direct
    anchors: list[Anchor] = []
    for line in candidates:
        candidate = normalize_text(line.text)
        similarity = text_similarity(target, candidate)
        bounds = _line_box(line)
        if bounds is None:
            continue
        x0 = min(width, max(0.0, crop_origin[0] + bounds[0] * crop_scale[0]))
        y0 = min(height, max(0.0, crop_origin[1] + bounds[1] * crop_scale[1]))
        x1 = min(width, max(0.0, crop_origin[0] + bounds[2] * crop_scale[0]))
        y1 = min(height, max(0.0, crop_origin[1] + bounds[3] * crop_scale[1]))
        if x1 <= x0 or y1 <= y0:
            continue
        anchors.append(
            Anchor(
                t=float(t),
                box=(x0 / width, y0 / height, (x1 - x0) / width, (y1 - y0) / height),
                text=line.text,
                score=min(1.0, max(0.0, line.score * max(similarity, 0.6))),
            )
        )
    return anchors


def _crop_rect(finding: Finding, width: int, height: int, margin: float) -> tuple[int, int, int, int]:
    boxes = []
    for box in finding.boxes or []:
        try:
            x, y, w, h = (float(box[name]) for name in ("x", "y", "w", "h"))
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(value) for value in (x, y, w, h)) or w <= 0 or h <= 0:
            continue
        boxes.append((x * width, y * height, (x + w) * width, (y + h) * height))
    if not boxes:
        return 0, 0, width, height
    x0, y0 = min(box[0] for box in boxes), min(box[1] for box in boxes)
    x1, y1 = max(box[2] for box in boxes), max(box[3] for box in boxes)
    grow_x = max((x1 - x0) * margin, 48.0)
    grow_y = max((y1 - y0) * margin, 48.0)
    if finding.category in {"价格", "规格"} and (y0 + y1) / 2 <= 0.3 * height:
        # 小模型框常只指向价格行中的一两个字，甚至落到下一行。
        grow_x = max(grow_x, 0.28 * width)
        grow_y = max(grow_y, 0.075 * height)
    if "封面" in finding.position:
        grow_x = max(grow_x, 0.3 * width)
        grow_y = max(grow_y, 0.17 * height)
    left = max(0, int(math.floor(x0 - grow_x)))
    top = max(0, int(math.floor(y0 - grow_y)))
    right = min(width, int(math.ceil(x1 + grow_x)))
    bottom = min(height, int(math.ceil(y1 + grow_y)))
    # 角标的文字描述经常正确，但模型框可能从边缘向内偏一截。
    for corner, (corner_left, corner_top, corner_right, corner_bottom) in {
        "左上角": (0, 0, width // 3, height // 8),
        "右上角": (2 * width // 3, 0, width, height // 8),
        "左下角": (0, 7 * height // 8, width // 3, height),
        "右下角": (2 * width // 3, 7 * height // 8, width, height),
    }.items():
        if corner in finding.position:
            left, top = min(left, corner_left), min(top, corner_top)
            right, bottom = max(right, corner_right), max(bottom, corner_bottom)
            break
    return left, top, max(left + 1, right), max(top + 1, bottom)


def _nearest_model_box(finding: Finding, t: float) -> dict | None:
    valid = []
    for box in finding.boxes or []:
        try:
            values = {key: float(box[key]) for key in ("t", "x", "y", "w", "h")}
        except (KeyError, TypeError, ValueError):
            continue
        if all(math.isfinite(value) for value in values.values()) and values["w"] > 0 and values["h"] > 0:
            valid.append(values)
    return min(valid, key=lambda item: abs(item["t"] - t)) if valid else None


def _select_frame_matches(finding: Finding, t: float, matches: list[Anchor]) -> list[Anchor]:
    model_box = _nearest_model_box(finding, t)
    if model_box is None or not matches:
        return matches
    center_x = model_box["x"] + model_box["w"] / 2
    center_y = model_box["y"] + model_box["h"] / 2
    return [
        min(
            matches,
            key=lambda item: math.hypot(
                item.box[0] + item.box[2] / 2 - center_x,
                item.box[1] + item.box[3] / 2 - center_y,
            ),
        )
    ]


def _one_crop(engine: OcrEngine, bgr) -> list[OcrLine]:
    detected = engine.detect(bgr)
    return engine.recognize(bgr, detected)


async def anchors_for_finding(
    video: Path,
    probe: VideoProbe,
    finding: Finding,
    frame_times: list[float],
    *,
    engine: OcrEngine | None = None,
    max_anchors: int = MAX_ANCHORS,
    crop_margin: float = 0.6,
    job_id: str = "",
    budget: AnchorBudget | None = None,
) -> list[Anchor]:
    """在命中周围裁剪少量视频帧并 OCR，识别失败时返回空列表。"""
    moments = anchor_times(finding, frame_times, probe.duration, max_anchors=max_anchors)
    if not moments:
        return []
    key = f"{anchors_key(video, finding)}:{crop_margin:g}:{','.join(map(str, moments))}"
    cache_file = _cache_path(job_id) if job_id else None
    if cache_file is not None:
        cached = _load_cached(cache_file, key)
        if cached is not None:
            return cached
    if budget is not None and budget.remaining < len(moments):
        return []
    selected_engine = engine if engine is not None else await asyncio.to_thread(ocr.get_engine)
    if selected_engine is None:
        return []
    try:
        import cv2
    except ImportError:
        log.warning("缺少 OpenCV，跳过 OCR 锚点")
        return []
    anchors: list[Anchor] = []
    complete = True
    temporary = paths.data_dir() / "ocr_anchors" / "frames" / _safe_job_id(job_id)
    cancel = asyncio.Event()
    temporary.mkdir(parents=True, exist_ok=True)
    for moment in moments:
        with tempfile.NamedTemporaryFile(dir=temporary, suffix=".jpg", delete=False) as file:
            frame_path = Path(file.name)
        try:
            frame = await extract_one_frame(
                Path(video),
                frame_path,
                index=0,
                fps=1.0,
                duration=probe.duration,
                max_edge=max(probe.display_width, probe.display_height),
                jpeg_q=2,
                cancel=cancel,
                at_sec=moment,
            )
            image = cv2.imread(frame.path)
            if image is None:
                complete = False
                continue
            frame_height, frame_width = image.shape[:2]
            left, top, right, bottom = _crop_rect(finding, frame_width, frame_height, crop_margin)
            crop = image[top:bottom, left:right].copy()
            if budget is not None:
                budget.remaining -= 1
            lines = await asyncio.to_thread(_one_crop, selected_engine, crop)
            matches = match_anchor_text(
                finding.text,
                lines,
                t=moment,
                frame_size=(frame_width, frame_height),
                crop_origin=(left, top),
            )
            anchors.extend(_select_frame_matches(finding, moment, matches))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            complete = False
            log.warning("OCR 锚点抽帧失败：%s", exc)
        finally:
            frame_path.unlink(missing_ok=True)
    if complete and cache_file is not None:
        _save_cached(cache_file, key, anchors)
    return anchors
