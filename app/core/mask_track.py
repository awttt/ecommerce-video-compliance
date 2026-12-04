"""把一条画面命中收成时间不重叠的遮挡分段。"""

from __future__ import annotations

import asyncio
import bisect
import logging
import math
import re
from dataclasses import dataclass
from pathlib import Path

from app.core.bbox import iou
from app.core.ffmpeg import VideoProbe, ffmpeg_slot, resolve_bin, spawn_process, thread_args, vfr_args
from app.core.ocr_anchor import Anchor
from app.core.text_index import TextTrack, normalize_text, text_similarity
from app.schemas import Finding

log = logging.getLogger(__name__)

TRACK_SCORE = 0.45
EDGE_FRAMES = 2
LOST_BREAK_SEC = 0.5
REFINE_EXPAND = 0.5
REFINE_MIN_EXPAND_PX = 40
PAD_RATIO = 0.06
PAD_MIN_PX = 6  # 至少盖住抗锯齿边缘，避免阈值把字边切掉
LOOSE_PAD_RATIO = 0.15
SEARCH_RATIO = 0.3
MIN_SEARCH_PX = 8
PIECE_TOLERANCE_PX = (3, 6, 12, 24)
MAX_PIECES = 300
REGION_MAX_W = 640
REGION_MAX_H = 360
MIN_TEMPLATE_STD = 5.0
MAX_SCAN_SEC = 120.0
BRIDGE_GAP = 0.8
# OCR 文本轨和画面命中的匹配门槛
OCR_MATCH_SCORE = 0.5
OCR_MIN_SIMILARITY = 0.6
OCR_CONTAIN_SIMILARITY = 0.8
OCR_MAX_TIME_GAP = 2.0
OCR_PLACE_DEFAULT = 0.5
# 合并两条遮挡时 method 的优先级，数字越小越优先
_METHOD_RANK = {"manual": 0, "model_only": 1, "tracked": 2, "ocr": 3}
_PTS_TIME = re.compile(r"pts_time:([0-9eE.+\-]+)")


@dataclass
class MaskPiece:
    start_sec: float
    end_sec: float
    x: float
    y: float
    w: float
    h: float


@dataclass
class MaskTrack:
    pieces: list[MaskPiece]
    method: str
    calibrated: bool = True


def _cv_available() -> bool:
    try:
        import cv2  # noqa: F401
        import numpy  # noqa: F401
    except ImportError:
        return False
    return True


def measure_strokes(
    gray,
    box: tuple[int, int, int, int],
    expand_ratio: float = 0.5,
    min_expand_px: int = 40,
) -> tuple[tuple[int, int, int, int], bool]:
    """在框附近找文字笔画。可信时返回笔画边界，否则原样返回传入的框。"""
    import cv2

    height_px, width_px = gray.shape[:2]
    x, y, w, h = box
    if w < 2 or h < 2:
        return box, False
    ex = max(int(w * expand_ratio), min_expand_px)
    ey = max(int(h * expand_ratio), min_expand_px)
    x0, y0 = max(0, x - ex), max(0, y - ey)
    x1, y1 = min(width_px, x + w + ex), min(height_px, y + h + ey)
    roi = gray[y0:y1, x0:x1]
    if roi.size == 0:
        return box, False
    k = max(3, int(round(h * 0.5)) | 1)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (k, k))
    strokes = cv2.max(cv2.morphologyEx(roi, cv2.MORPH_TOPHAT, kernel), cv2.morphologyEx(roi, cv2.MORPH_BLACKHAT, kernel))
    _, mask = cv2.threshold(strokes, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    join = cv2.getStructuringElement(cv2.MORPH_RECT, (max(3, int(round(h * 0.6))), 3))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, join)
    count, _labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    parts = []
    for index in range(1, count):
        cx, cy, cw, ch, area = (int(v) for v in stats[index])
        if area >= 6 and 0.25 * h <= ch <= 2.5 * h:
            parts.append((cx, cy, cx + cw, cy + ch))
    mx0, my0, mx1, my1 = x - x0, y - y0, x - x0 + w, y - y0 + h
    picked = [p for p in parts if not (p[2] < mx0 or p[0] > mx1 or p[3] < my0 or p[1] > my1)]
    if not picked:
        return box, False
    # 沿同一行往两边长：竖直方向和已选部分重叠一半以上、水平间隔不超过一个字高的，也收进来
    grown = True
    while grown:
        grown = False
        ux0, uy0 = min(p[0] for p in picked), min(p[1] for p in picked)
        ux1, uy1 = max(p[2] for p in picked), max(p[3] for p in picked)
        for p in parts:
            if p in picked:
                continue
            overlap = min(p[3], uy1) - max(p[1], uy0)
            gap = max(p[0] - ux1, ux0 - p[2], 0)
            if overlap >= 0.5 * (p[3] - p[1]) and gap <= h:
                picked.append(p)
                grown = True
    ux0, uy0 = min(p[0] for p in picked), min(p[1] for p in picked)
    ux1, uy1 = max(p[2] for p in picked), max(p[3] for p in picked)
    refined = (x0 + ux0, y0 + uy0, ux1 - ux0, uy1 - uy0)
    ratio = (refined[2] * refined[3]) / float(w * h)
    shift = ((refined[0] + refined[2] / 2 - x - w / 2) ** 2 + (refined[1] + refined[3] / 2 - y - h / 2) ** 2) ** 0.5
    if not (0.3 <= ratio <= 3.0) or shift > 0.5 * (w * w + h * h) ** 0.5:
        return box, False
    return refined, True


def refine_box(gray, box: tuple[int, int, int, int]) -> tuple[tuple[int, int, int, int], bool]:
    """在模型框附近找文字笔画，返回收紧后的框和是否可信。不可信时原样返回模型框。"""
    return _measure_with_retry(gray, box, REFINE_EXPAND, REFINE_MIN_EXPAND_PX)


def _measure_with_retry(
    gray,
    box: tuple[int, int, int, int],
    expand_ratio: float,
    min_expand_px: int,
) -> tuple[tuple[int, int, int, int], bool]:
    measured, trusted = measure_strokes(gray, box, expand_ratio, min_expand_px)
    if trusted:
        return measured, True
    return measure_strokes(gray, box, 1.0, max(60, min_expand_px))


def _method_rank(method: object) -> int:
    """合并遮挡时比 method 的优先级，认不出的排最后。"""
    return _METHOD_RANK.get(str(method or ""), -1)


def _preferred_method(first: object, second: object) -> str:
    """manual 永远优先，其余按 ocr > tracked > model_only 取更强的那个。"""
    if str(first) == "manual" or str(second) == "manual":
        return "manual"
    return str(second) if _method_rank(second) > _method_rank(first) else str(first)


def _bridge_gaps(pieces: list[MaskPiece], interval: float) -> list[MaskPiece]:
    """相邻两段之间的空档不超过 max(BRIDGE_GAP, interval) 就补上。
    两段框中心距离不超过 0.2 才补（框差太远说明是两处不同的文字）。
    补法：把前一段的 end_sec 和后一段的 start_sec 改成空档中点。"""
    ordered = sorted(pieces, key=lambda item: item.start_sec)
    limit = max(BRIDGE_GAP, interval)
    for index in range(len(ordered) - 1):
        cur, nxt = ordered[index], ordered[index + 1]
        gap = nxt.start_sec - cur.end_sec
        if gap <= 0 or gap > limit:
            continue
        cx = abs((cur.x + cur.w / 2) - (nxt.x + nxt.w / 2))
        cy = abs((cur.y + cur.h / 2) - (nxt.y + nxt.h / 2))
        if math.hypot(cx, cy) > 0.2:
            continue
        mid = (cur.end_sec + nxt.start_sec) / 2
        cur.end_sec = mid
        nxt.start_sec = mid
    return ordered


def _widen_to_text(piece: MaskPiece, text: str) -> MaskPiece:
    """按文字长度估最小宽度：数字/字母按 0.6 倍高、中日韩按 1.0 倍高累加，再加 1 个字高的余量。
    估出来比现宽的 0.9 倍还大就以当前中心加宽，宽度夹在 [0, 1] 内。
    没有可数文字时不加宽，避免把没有原文的框拉成正方形。"""
    plain = "".join(ch for ch in text if ch.isalnum())
    if not plain or piece.h <= 0:
        return piece
    units = sum(0.6 if ord(ch) < 0x2E80 else 1.0 for ch in plain)
    min_w = min(1.0, (units + 1.0) * piece.h)
    if piece.w >= 0.9 * min_w:
        return piece
    center = piece.x + piece.w / 2
    x = min(max(0.0, center - min_w / 2), max(0.0, 1.0 - min_w))
    width = min(min_w, 1.0 - x)
    if width <= 0:
        return piece
    return MaskPiece(piece.start_sec, piece.end_sec, round(x, 4), piece.y, round(width, 4), piece.h)


def merge_mask_list(masks: list[dict]) -> list[dict]:
    """把「同一处文字」的遮挡合并成一条。
    两条遮挡需校准状态一致，且较短遮挡大部分时间与另一条位于同一处。
    分段取两者全部分段按时间排序后合并（重叠或相接 < 0.5 秒的分段取并集框），
    text 取更长的，method 取 tracked 优先，manual 只要有一条是 True 就是 True，
    enabled 只要有一条是 True 就是 True，id 取第一条的，style/sticker 取第一条的。
    反复迭代到不再有可合并的为止。输入分段保证不重叠（同一条内）。"""
    def _overlap(a: dict, b: dict, min_iou: float) -> tuple[float, float]:
        spans_a = sorted(a["pieces"], key=lambda piece: piece["start_sec"])
        spans_b = sorted(b["pieces"], key=lambda piece: piece["start_sec"])
        total = matching = 0.0
        i = j = 0
        while i < len(spans_a) and j < len(spans_b):
            left, right = spans_a[i], spans_b[j]
            start = max(left["start_sec"], right["start_sec"])
            end = min(left["end_sec"], right["end_sec"])
            if end > start:
                total += end - start
                if iou(left, right) > min_iou:
                    matching += end - start
            if left["end_sec"] < right["end_sec"]:
                i += 1
            else:
                j += 1
        return total, matching

    def _duration(mask: dict) -> float:
        return sum(piece["end_sec"] - piece["start_sec"] for piece in mask.get("pieces", []))

    def _mergeable(a: dict, b: dict) -> bool:
        if not a.get("pieces") or not b.get("pieces"):
            return False
        if a.get("calibrated", True) != b.get("calibrated", True):
            return False
        different_categories = a.get("category") != b.get("category")
        if different_categories:
            # 一行 OCR 文字可能同时命中价格和规格。只合并持续重合的已校准轨迹。
            if a.get("method") != "ocr" or b.get("method") != "ocr" or not a.get("calibrated", True):
                return False
        shorter = min(_duration(a), _duration(b))
        overlap, matching = _overlap(a, b, min_iou=0.72 if different_categories else 0.5)
        return shorter > 0 and matching > 0.5 * shorter and matching >= 0.9 * overlap

    def _absorb(a: dict, b: dict) -> dict:
        merged = _merge_pieces(
            [(piece["start_sec"], piece["end_sec"], dict(piece)) for piece in a.get("pieces", [])],
            [(piece["start_sec"], piece["end_sec"], dict(piece)) for piece in b.get("pieces", [])],
        )
        out = dict(a)
        out["pieces"] = [dict(piece, start_sec=start, end_sec=end) for start, end, piece in merged]
        text_a, text_b = a.get("text", ""), b.get("text", "")
        out["text"] = text_a if len(text_a) >= len(text_b) else text_b
        method_a, method_b = a.get("method", ""), b.get("method", "")
        out["method"] = _preferred_method(method_a, method_b)
        out["calibrated"] = bool(a.get("calibrated", True) and b.get("calibrated", True))
        out["manual"] = bool(a.get("manual")) or bool(b.get("manual"))
        out["enabled"] = bool(a.get("enabled")) or bool(b.get("enabled"))
        ids: list[str] = []
        for item in list(a.get("finding_ids") or []) + list(b.get("finding_ids") or []):
            if isinstance(item, str) and item and item not in ids:
                ids.append(item)
        out["finding_ids"] = ids
        return out

    items = [dict(mask) for mask in masks]
    index = 0
    while index < len(items):
        other = index + 1
        while other < len(items):
            if _mergeable(items[index], items[other]):
                items[index] = _absorb(items[index], items[other])
                del items[other]
            else:
                other += 1
        index += 1
    return items


def _merge_pieces(a_pieces: list, b_pieces: list) -> list:
    flat = sorted(
        [(start, end, piece) for start, end, piece in a_pieces]
        + [(start, end, piece) for start, end, piece in b_pieces],
        key=lambda item: item[0],
    )
    result: list[tuple[float, float, dict]] = []
    for start, end, piece in flat:
        if result:
            prev_start, prev_end, prev = result[-1]
            if start <= prev_end + 0.5 and iou(piece, prev) > 0.4:
                merged = dict(prev)
                union_x = min(prev["x"], piece["x"])
                union_y = min(prev["y"], piece["y"])
                union_w = max(prev["x"] + prev["w"], piece["x"] + piece["w"]) - union_x
                union_h = max(prev["y"] + prev["h"], piece["y"] + piece["h"]) - union_y
                merged["x"] = union_x
                merged["y"] = union_y
                merged["w"] = union_w
                merged["h"] = union_h
                result[-1] = (prev_start, max(prev_end, end), merged)
                continue
            # 同一条遮挡里的分段不能重叠：框差得远时不并框，直接在空档中点切开
            if start < prev_end:
                middle = (start + prev_end) / 2
                result[-1] = (prev_start, middle, prev)
                start = middle
                if end <= start:
                    continue
        result.append((start, end, dict(piece)))
    return result


def compress(
    frames: list[tuple[int, tuple[int, int, int, int]]],
    tolerance: int,
) -> list[tuple[int, int, tuple[int, int, int, int]]]:
    """frames 是 [(全片帧号, (x0, y0, x1, y1))]，帧号升序。返回 [(首帧号, 末帧号, 并集框)]。

    帧号不连续，或四条边任一条离本段第一帧超过 tolerance，就开新段。
    """
    if not frames:
        return []
    pieces: list[tuple[int, int, tuple[int, int, int, int]]] = []
    start_index, base = frames[0]
    end_index = start_index
    ux0, uy0, ux1, uy1 = base
    for index, box in frames[1:]:
        jumped = index != end_index + 1
        moved = any(abs(box[edge] - base[edge]) > tolerance for edge in range(4))
        if jumped or moved:
            pieces.append((start_index, end_index, (ux0, uy0, ux1, uy1)))
            start_index = end_index = index
            base = box
            ux0, uy0, ux1, uy1 = box
            continue
        end_index = index
        ux0, uy0 = min(ux0, box[0]), min(uy0, box[1])
        ux1, uy1 = max(ux1, box[2]), max(uy1, box[3])
    pieces.append((start_index, end_index, (ux0, uy0, ux1, uy1)))
    return pieces


def compress_within_limit(
    frames: list[tuple[int, tuple[int, int, int, int]]],
) -> list[tuple[int, int, tuple[int, int, int, int]]]:
    chosen: list[tuple[int, int, tuple[int, int, int, int]]] = []
    for tolerance in PIECE_TOLERANCE_PX:
        chosen = compress(frames, tolerance)
        if len(chosen) <= MAX_PIECES:
            return chosen
    return _compress_capped(frames)


def _compress_capped(
    frames: list[tuple[int, tuple[int, int, int, int]]],
) -> list[tuple[int, int, tuple[int, int, int, int]]]:
    if not frames:
        return []
    chunk = max(1, math.ceil(len(frames) / MAX_PIECES))
    pieces: list[tuple[int, int, tuple[int, int, int, int]]] = []
    buf = [frames[0]]
    for item in frames[1:]:
        if item[0] != buf[-1][0] + 1 or len(buf) >= chunk:
            pieces.append(_union_frames(buf))
            buf = [item]
        else:
            buf.append(item)
    pieces.append(_union_frames(buf))
    return pieces


def _union_frames(
    frames: list[tuple[int, tuple[int, int, int, int]]],
) -> tuple[int, int, tuple[int, int, int, int]]:
    x0 = min(box[0] for _, box in frames)
    y0 = min(box[1] for _, box in frames)
    x1 = max(box[2] for _, box in frames)
    y1 = max(box[3] for _, box in frames)
    return frames[0][0], frames[-1][0], (x0, y0, x1, y1)


def model_only_track(
    boxes,
    *,
    interval: float,
    frame_times: list[float],
    duration: float,
    display_size: tuple[int, int],
    margin_sec: float,
    text: str = "",
) -> MaskTrack:
    ordered = sorted(boxes, key=lambda item: float(item.get("t") or 0))
    width, height = display_size
    count = len(ordered)
    mids = [
        (float(ordered[index]["t"]) + float(ordered[index + 1]["t"])) / 2
        for index in range(count - 1)
    ]
    pieces: list[MaskPiece] = []
    for index, box in enumerate(ordered):
        moment = float(box["t"])
        start = moment - interval if index == 0 else mids[index - 1]
        end = moment + interval if index == count - 1 else mids[index]
        if index == 0:
            start -= margin_sec
        if index == count - 1:
            end += margin_sec
        start = min(max(0.0, start), duration)
        end = min(max(0.0, end), duration)
        start = _snap_down(start, frame_times)
        end = _snap_up(end, frame_times)
        start = min(max(0.0, start), duration)
        end = min(max(0.0, end), duration)
        neighbors = [ordered[pos] for pos in (index - 1, index, index + 1) if 0 <= pos < count]
        rect = _union_sample_boxes(neighbors, width, height)
        if width > 0 and height > 0 and rect is not None:
            rect = _expand_px(*rect, LOOSE_PAD_RATIO, width, height)
            piece = _piece_from_px(start, end, rect, width, height)
        else:
            piece = MaskPiece(
                start_sec=start,
                end_sec=end,
                x=round(float(box["x"]), 4),
                y=round(float(box["y"]), 4),
                w=round(float(box["w"]), 4),
                h=round(float(box["h"]), 4),
            )
        if piece.end_sec > piece.start_sec:
            pieces.append(piece)
    return MaskTrack(pieces=_finish(pieces, interval), method="model_only")


async def build_track(
    video: Path,
    finding: Finding,
    *,
    probe: VideoProbe,
    frame_times: list[float],
    sample_fps: float,
    margin_sec: float = 0.0,
) -> MaskTrack | None:
    """finding.boxes 为空返回 None。其余情况一定返回轨迹，失败就退回 model_only。"""
    boxes = sorted(finding.boxes or [], key=lambda item: float(item.get("t") or 0))
    if not boxes:
        return None
    interval = 2.0 if sample_fps <= 0 else min(2.0, 1.0 / sample_fps)
    width, height = probe.display_width, probe.display_height
    duration = probe.duration

    def fallback() -> MaskTrack:
        return model_only_track(
            boxes,
            interval=interval,
            frame_times=frame_times,
            duration=duration,
            display_size=(width, height),
            margin_sec=margin_sec,
            text=finding.text or "",
        )

    span = float(boxes[-1]["t"]) - float(boxes[0]["t"])
    if not _cv_available() or not frame_times or width <= 0 or height <= 0 or span > MAX_SCAN_SEC:
        return fallback()
    t0 = min(max(0.0, float(boxes[0]["t"]) - interval), duration)
    t1 = min(max(t0, float(boxes[-1]["t"]) + interval), duration)
    region = _scan_region(boxes, width, height)
    if region is None or t1 <= t0:
        return fallback()
    scale = min(1.0, REGION_MAX_W / region[2], REGION_MAX_H / region[3])
    try:
        loaded = await read_region_frames(video, t0, t1, region, scale, probe.start_time)
    except Exception as exc:
        log.warning("读取遮挡区域失败：%s", exc)
        return fallback()
    if not loaded:
        return fallback()
    times, frames = loaded
    try:
        return await asyncio.to_thread(
            _track_sync,
            times,
            frames,
            boxes,
            region,
            scale,
            probe,
            frame_times,
            interval,
            margin_sec,
            finding.text or "",
            finding.box_source == "ocr",
        )
    except Exception as exc:
        log.warning("遮挡跟踪失败：%s", exc)
        return fallback()


def _text_match_score(finding_text: str, track_text: str) -> float:
    """两段文字规范化之后有多像；一方包含另一方时至少算 0.8。"""
    left, right = normalize_text(finding_text), normalize_text(track_text)
    if not left or not right:
        return 0.0
    similarity = text_similarity(finding_text, track_text)
    if left in right or right in left:
        similarity = max(similarity, OCR_CONTAIN_SIMILARITY)
    return similarity


def _track_span(track: TextTrack) -> tuple[float, float]:
    times = [frame.t for frame in track.frames]
    return min(times), max(times)


def _finding_span(finding: Finding, boxes: list[dict]) -> tuple[float, float]:
    """命中给的时间区间；有模型抽帧框时把抽帧时刻也算进那段区间。"""
    start = float(finding.start_sec or 0.0)
    end = float(finding.end_sec or start)
    for box in boxes:
        moment = float(box.get("t") or 0.0)
        start = min(start, moment)
        end = max(end, moment)
    return start, max(start, end)


def _time_score(
    track_span: tuple[float, float],
    finding_span: tuple[float, float],
    *,
    has_boxes: bool,
) -> float:
    """时间重叠程度。没有模型框时允许命中时间落在轨的 ±OCR_MAX_TIME_GAP 秒内。"""
    track_start, track_end = track_span
    find_start, find_end = finding_span
    overlap = min(track_end, find_end) - max(track_start, find_start)
    if overlap > 1e-6:
        shortest = max(1e-6, min(track_end - track_start, find_end - find_start))
        return min(1.0, overlap / shortest)
    gap = max(0.0, max(track_start - find_end, find_start - track_end))
    if has_boxes or gap > OCR_MAX_TIME_GAP:
        return 0.0
    return max(0.0, 1.0 - gap / OCR_MAX_TIME_GAP)


def _place_score(track: TextTrack, boxes: list[dict]) -> float:
    """命中没给框时按中间分算，给了框就取最近一帧文字框和这些框的最大 IoU。"""
    if not boxes:
        return OCR_PLACE_DEFAULT
    best = 0.0
    for box in boxes:
        moment = float(box.get("t") or 0.0)
        frame = min(track.frames, key=lambda item: abs(item.t - moment))
        candidate = {"x": frame.box[0], "y": frame.box[1], "w": frame.box[2], "h": frame.box[3]}
        best = max(best, iou(candidate, box))
    return best


def _match_tracks(tracks: list[TextTrack], finding: Finding, boxes: list[dict]) -> list[TextTrack]:
    """按文本 + 时间 + 位置挑轨；同一段文字在整片出现的每一处都收进来。"""
    finding_span = _finding_span(finding, boxes)
    kept: list[TextTrack] = []
    texts: set[str] = set()
    for track in tracks:
        if not track.frames:
            continue
        similarity = _text_match_score(finding.text, track.text)
        if similarity < OCR_MIN_SIMILARITY:
            continue
        time_score = _time_score(_track_span(track), finding_span, has_boxes=bool(boxes))
        if time_score <= 0:
            continue
        score = 0.5 * similarity + 0.3 * time_score + 0.2 * _place_score(track, boxes)
        if score < OCR_MATCH_SCORE:
            continue
        kept.append(track)
        normalized = normalize_text(track.text)
        if normalized:
            texts.add(normalized)
    if not texts:
        return kept
    # 合规按文字判：同一段文字在整片出现的每一处都要遮，包括硬切或短暂消失后重新出现的那几条。
    chosen = {id(track) for track in kept}
    for track in tracks:
        if id(track) in chosen or not track.frames:
            continue
        if normalize_text(track.text) in texts:
            kept.append(track)
    return kept


def _dense_boxes(
    track: TextTrack,
    frame_times: list[float],
) -> list[tuple[int, tuple[float, float, float, float]]]:
    """文字框落到最近的全片帧，帧与帧之间线性插值，保证区间内每一帧都有框。"""
    by_index: dict[int, tuple[float, float, float, float]] = {}
    distance: dict[int, float] = {}
    for frame in track.frames:
        index = _nearest_frame(frame.t, frame_times)
        gap = abs(frame_times[index] - frame.t)
        if index not in by_index or gap < distance[index]:
            by_index[index] = frame.box
            distance[index] = gap
    indexes = sorted(by_index)
    if not indexes:
        return []
    dense: list[tuple[int, tuple[float, float, float, float]]] = []
    for position, first in enumerate(indexes[:-1]):
        second = indexes[position + 1]
        head, tail = by_index[first], by_index[second]
        dense.append((first, head))
        span = second - first
        for index in range(first + 1, second):
            ratio = (index - first) / span
            dense.append(
                (
                    index,
                    tuple(head[axis] + (tail[axis] - head[axis]) * ratio for axis in range(4)),
                )
            )
    dense.append((indexes[-1], by_index[indexes[-1]]))
    return dense


def _smooth_boxes(
    dense: list[tuple[int, tuple[float, float, float, float]]],
) -> list[tuple[int, tuple[float, float, float, float]]]:
    """相邻三帧取中位数，消掉 OCR 框的逐帧抖动。"""
    last = len(dense) - 1
    smoothed: list[tuple[int, tuple[float, float, float, float]]] = []
    for position, (index, box) in enumerate(dense):
        before = dense[max(0, position - 1)][1]
        after = dense[min(last, position + 1)][1]
        smoothed.append(
            (
                index,
                tuple(
                    sorted((before[axis], box[axis], after[axis]))[1] for axis in range(4)
                ),
            )
        )
    return smoothed


def _track_segment(
    track: TextTrack,
    frame_times: list[float],
    width: int,
    height: int,
) -> list[tuple[int, tuple[int, int, int, int]]]:
    """一条文字轨变成逐帧像素框。"""
    segment: list[tuple[int, tuple[int, int, int, int]]] = []
    for index, (x, y, w, h) in _smooth_boxes(_dense_boxes(track, frame_times)):
        rect = _expand_px(
            x * width,
            y * height,
            (x + w) * width,
            (y + h) * height,
            PAD_RATIO,
            width,
            height,
        )
        segment.append((index, rect))
    return segment


def _clamp_time(value: float, duration: float) -> float:
    if duration <= 0:
        return max(0.0, value)
    return min(max(0.0, value), duration)


def _union_model_boxes(
    boxes: list[dict],
    pieces: list[MaskPiece],
    *,
    interval: float,
    margin_sec: float,
    width: int,
    height: int,
    duration: float,
) -> None:
    """模型抽帧框和 OCR 分段取并集：OCR 没扫到的时刻补一段，时间重叠时框取并集。"""
    for box in boxes:
        moment = float(box.get("t") or 0.0)
        if any(piece.start_sec - 1e-6 <= moment < piece.end_sec for piece in pieces):
            continue  # 这个时刻 OCR 已经认识，位置以 OCR 为准
        rect = _expand_px(
            float(box.get("x") or 0.0) * width,
            float(box.get("y") or 0.0) * height,
            (float(box.get("x") or 0.0) + float(box.get("w") or 0.0)) * width,
            (float(box.get("y") or 0.0) + float(box.get("h") or 0.0)) * height,
            LOOSE_PAD_RATIO,
            width,
            height,
        )
        start = _clamp_time(moment - interval / 2 - margin_sec, duration)
        end = _clamp_time(moment + interval / 2 + margin_sec, duration)
        if end <= start:
            continue
        overlapped = [
            position
            for position, piece in enumerate(pieces)
            if piece.start_sec < end and start < piece.end_sec
        ]
        if not overlapped:
            pieces.append(_piece_from_px(start, end, rect, width, height))
            continue
        target = pieces[overlapped[0]]
        union = _union_rect(
            (
                target.x * width,
                target.y * height,
                (target.x + target.w) * width,
                (target.y + target.h) * height,
            ),
            rect,
        )
        pieces[overlapped[0]] = _piece_from_px(
            min(start, target.start_sec),
            max(end, target.end_sec),
            union,
            width,
            height,
        )


def _cap_pieces(pieces: list[MaskPiece], limit: int) -> list[MaskPiece]:
    """分段超过上限时按相邻等分并段，保证写进方案时不超长。"""
    if len(pieces) <= limit:
        return pieces
    chunk = max(1, math.ceil(len(pieces) / limit))
    merged: list[MaskPiece] = []
    for start in range(0, len(pieces), chunk):
        group = pieces[start : start + chunk]
        x = min(item.x for item in group)
        y = min(item.y for item in group)
        right = max(item.x + item.w for item in group)
        bottom = max(item.y + item.h for item in group)
        merged.append(
            MaskPiece(
                start_sec=group[0].start_sec,
                end_sec=group[-1].end_sec,
                x=round(x, 4),
                y=round(y, 4),
                w=round(right - x, 4),
                h=round(bottom - y, 4),
            )
        )
    return merged


def locate_from_index(
    tracks: list[TextTrack],
    finding: Finding,
    limit: int = 2000,
) -> list[dict] | None:
    """给没有坐标的画面命中补几条代表框，供审计结果展示；匹配方式和遮挡一致。"""
    boxes = sorted(finding.boxes or [], key=lambda item: float(item.get("t") or 0))
    matched = _match_tracks(tracks, finding, boxes)
    if not matched:
        return None
    found: list[dict] = []
    for track in matched:
        frames = track.frames
        if not frames:
            continue
        for position in sorted({0, len(frames) // 2, len(frames) - 1}):
            frame = frames[position]
            x, y, width, height = frame.box
            found.append(
                {
                    "t": round(float(frame.t), 3),
                    "x": round(float(x), 4),
                    "y": round(float(y), 4),
                    "w": round(float(width), 4),
                    "h": round(float(height), 4),
                }
            )
    found.sort(key=lambda item: item["t"])
    return found[:limit] if found else None


def build_track_from_index(
    tracks: list[TextTrack],
    finding: Finding,
    *,
    probe: VideoProbe,
    frame_times: list[float],
    sample_fps: float,
    margin_sec: float = 0.0,
) -> MaskTrack | None:
    """用整片文字索引给一条画面命中生成遮挡分段；没有匹配的文本轨时返回 None。

    OCR 的逐帧框就是几何真值：不做模板匹配、不量笔画、不按文本长度估宽。
    模型抽帧框只在 OCR 没扫到的时刻补一段，并按宽松余量外扩。
    """
    if not tracks or not frame_times:
        return None
    width, height = probe.display_width, probe.display_height
    if width <= 0 or height <= 0:
        return None
    duration = probe.duration
    interval = 2.0 if sample_fps <= 0 else min(2.0, 1.0 / sample_fps)
    boxes = sorted(finding.boxes or [], key=lambda item: float(item.get("t") or 0))
    matched = _match_tracks(tracks, finding, boxes)
    if not matched:
        return None
    pieces: list[MaskPiece] = []
    for track in matched:
        segment = _track_segment(track, frame_times, width, height)
        if not segment:
            continue
        extended = _extend_segment(segment, frame_times, margin_sec)
        for start_index, end_index, rect in compress_within_limit(extended):
            start = _clamp_time(frame_times[start_index], duration)
            end = _clamp_time(_end_time(end_index, frame_times, duration), duration)
            piece = _piece_from_px(start, end, rect, width, height)
            if piece.end_sec > piece.start_sec:
                pieces.append(piece)
    _union_model_boxes(
        boxes,
        pieces,
        interval=interval,
        margin_sec=margin_sec,
        width=width,
        height=height,
        duration=duration,
    )
    # 文字轨的框已经是文字本身，跳过按文本长度估宽
    pieces = _cap_pieces(_finish(pieces, interval), MAX_PIECES)
    if not pieces:
        return None
    return MaskTrack(pieces=pieces, method="ocr")


async def read_region_frames(
    video: Path,
    start: float,
    end: float,
    region: tuple[int, int, int, int],
    scale: float,
    start_time: float,
) -> tuple[list[float], object] | None:
    """解出 [start, end] 内每一帧的这块区域，灰度、按 scale 缩小。"""
    import numpy as np

    rx, ry, rw, rh = region
    ow = max(2, int(rw * scale) // 2 * 2)
    oh = max(2, int(rh * scale) // 2 * 2)
    vf = f"crop={rw}:{rh}:{rx}:{ry},scale={ow}:{oh}:flags=area,format=gray,showinfo"
    cmd = [
        resolve_bin("ffmpeg"),
        "-hide_banner",
        "-loglevel",
        "info",
        "-nostdin",
        *thread_args(),
        "-copyts",
        "-ss",
        f"{start + start_time:.6f}",
        "-t",
        f"{end - start:.6f}",
        "-i",
        str(video),
        "-map",
        "0:v:0",
        "-an",
        "-vf",
        vf,
        *(await vfr_args()),
        "-f",
        "rawvideo",
        *thread_args(),
        "-",
    ]
    async with ffmpeg_slot():
        proc = await spawn_process(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
    code = proc.returncode or 0
    text = stderr.decode("utf-8", errors="replace")
    times = [float(item) - start_time for item in _PTS_TIME.findall(text)]
    frame_bytes = oh * ow
    count = len(stdout) // frame_bytes if frame_bytes else 0
    if code != 0 or abs(len(times) - count) > 2:
        return None
    kept = min(len(times), count)
    if kept <= 0:
        return None
    frames = np.frombuffer(stdout, dtype=np.uint8, count=kept * frame_bytes).reshape(kept, oh, ow)
    return times[:kept], frames


async def build_fixed_text_track(
    video: Path,
    probe: VideoProbe,
    frame_times: list[float],
    anchors: list[Anchor],
    *,
    scan_whole_video: bool,
) -> MaskTrack | None:
    """验证屏幕固定文字在模型采样区间之外的每一帧。"""
    if not frame_times or not anchors or not _cv_available():
        return None
    width, height = probe.display_width, probe.display_height
    by_time = {anchor.t: anchor for anchor in sorted(anchors, key=lambda item: item.score)}
    ordered = sorted(by_time.values(), key=lambda item: item.t)
    if len(ordered) < 2 or (not scan_whole_video and ordered[-1].t - ordered[0].t < 3):
        return None
    boxes = [dict(zip(("x", "y", "w", "h"), anchor.box)) for anchor in ordered]
    bounds = _union_sample_boxes(boxes, width, height)
    if bounds is None:
        return None
    left, top, right, bottom = _expand_px(*bounds, 0, width, height)
    x, y, x1, y1 = _expand_px(left - 6, top - 6, right + 6, bottom + 6, 0, width, height)
    x, x1 = _even_edge(x, x1, width)
    y, y1 = _even_edge(y, y1, height)
    region = (x, y, x1 - x, y1 - y)
    if region[2] < 8 or region[3] < 8:
        return None
    # 使用时间上分散的 OCR 锚点适应文字周围背景的变化。
    seed_indices = sorted({0, len(ordered) // 2, len(ordered) - 1})
    templates = []
    for index in seed_indices:
        sx, sy, sr, sb = _sample_px(boxes[index], width, height)
        start = max(0, ordered[index].t - 0.01)
        end = min(probe.duration, ordered[index].t + 0.15)
        if end <= start:
            continue
        sample = await read_region_frames(video, start, end, region, 1.0, probe.start_time)
        if sample is None:
            continue
        times, frames = sample
        sample_index = _nearest_frame(ordered[index].t, times)
        template, _origin = _cut_template(
            _text_edges(frames[sample_index]), (round(sx - x), round(sy - y), round(sr - sx), round(sb - sy))
        )
        if template is not None and template.std() >= 3:
            templates.append(template)
    if not templates:
        return None
    start = 0.0 if scan_whole_video else max(0, ordered[0].t - 2)
    end = probe.duration if scan_whole_video else min(probe.duration, ordered[-1].t + 2)
    # 分块解码，小区域逐帧比对，长片不累积整段像素。
    matched: list[int] = []
    chunk_seconds = min(24.0, 24_000_000 / (region[2] * region[3] * max(30.0, probe.fps)))
    while start < end:
        stop = min(start + chunk_seconds, end)
        first_frame = bisect.bisect_left(frame_times, start)
        if first_frame == len(frame_times) or frame_times[first_frame] >= stop:
            start = stop
            continue
        sample = await read_region_frames(video, start, stop, region, 1.0, probe.start_time)
        if sample is None:
            return None
        times, frames = sample
        present = await asyncio.to_thread(_fixed_text_matches, frames, templates)
        matched.extend(_nearest_frame(t, frame_times) for t, found in zip(times, present) if found)
        start = stop

    indices = sorted(set(matched))
    runs: list[tuple[int, int]] = []
    for index in indices:
        if runs and index <= runs[-1][1] + 2 and frame_times[index] - frame_times[runs[-1][1]] <= 0.09:
            runs[-1] = (runs[-1][0], index)
        else:
            runs.append((index, index))
    pieces = []
    for first, last in runs:
        end_time = _end_time(last, frame_times, probe.duration)
        if end_time - frame_times[first] >= 0.12:
            pieces.append(_piece_from_px(frame_times[first], end_time, (left, top, right, bottom), width, height))
    if not pieces or len(pieces) > MAX_PIECES:
        return None
    return MaskTrack(pieces=pieces, method="ocr")


def _text_edges(gray):
    import cv2

    return cv2.Laplacian(cv2.GaussianBlur(gray, (3, 3), 0), cv2.CV_32F)


def _fixed_text_matches(frames, templates) -> list[bool]:
    import cv2

    present = []
    for frame in frames:
        edges = _text_edges(frame)
        present.append(any(
            cv2.minMaxLoc(cv2.matchTemplate(edges, template, cv2.TM_CCOEFF_NORMED))[1] >= 0.62
            for template in templates
        ))
    return present


def _track_sync(
    times: list[float],
    frames,
    boxes: list[dict],
    region: tuple[int, int, int, int],
    scale: float,
    probe: VideoProbe,
    frame_times: list[float],
    interval: float,
    margin_sec: float,
    text: str = "",
    ocr_seed: bool = False,
) -> MaskTrack:
    import numpy as np

    width, height = probe.display_width, probe.display_height
    rx, ry, _rw, _rh = region
    count = len(times)
    if count == 0 or scale <= 0:
        return model_only_track(
            boxes,
            interval=interval,
            frame_times=frame_times,
            duration=probe.duration,
            display_size=(width, height),
            margin_sec=margin_sec,
            text=text,
        )

    def to_region(box: dict) -> tuple[int, int, int, int]:
        return (
            int(round((float(box["x"]) * width - rx) * scale)),
            int(round((float(box["y"]) * height - ry) * scale)),
            max(0, int(round(float(box["w"]) * width * scale))),
            max(0, int(round(float(box["h"]) * height * scale))),
        )

    sample_frames: list[int] = []
    refined: list[tuple[int, int, int, int]] = []
    trusted: list[bool] = []
    for box in boxes:
        nearest = min(range(count), key=lambda index: abs(times[index] - float(box["t"])))
        sample_frames.append(nearest)
        if ocr_seed:
            tight, ok = to_region(box), True
        else:
            tight, ok = refine_box(frames[nearest], to_region(box))
        refined.append(tight)
        trusted.append(ok)

    templates: list[tuple[object, int, int] | None] = []
    usable: list[int] = []
    for index, box in enumerate(refined):
        template, origin = _cut_template(frames[sample_frames[index]], box)
        if template is None or float(np.std(template)) < MIN_TEMPLATE_STD:
            templates.append(None)
            continue
        templates.append((template, origin[0], origin[1]))
        usable.append(index)
    if not usable:
        return model_only_track(
            boxes,
            interval=interval,
            frame_times=frame_times,
            duration=probe.duration,
            display_size=(width, height),
            margin_sec=margin_sec,
            text=text,
        )

    positions: list[tuple[int, int]] = [(0, 0)] * count
    sizes: list[tuple[int, int]] = [(0, 0)] * count
    scores: list[float] = [0.0] * count
    owners: list[int] = [usable[0]] * count
    stroke_boxes: list[tuple[int, int, int, int] | None] = [None] * count
    loose: list[bool] = [False] * count
    for index in range(count):
        owner = min(usable, key=lambda item: (abs(sample_frames[item] - index), item))
        template, _origin_x, _origin_y = templates[owner]
        height_t, width_t = template.shape[:2]
        if ocr_seed and index == sample_frames[owner]:
            found = (refined[owner][:2], 1.0)
        elif index > 0 and scores[index - 1] >= TRACK_SCORE and (not ocr_seed or owners[index - 1] == owner):
            pred_x, pred_y = positions[index - 1]
            found = _match(frames[index], template, pred_x, pred_y)
        else:
            pred_x, pred_y = refined[owner][0], refined[owner][1]
            found = _match(frames[index], template, pred_x, pred_y)
        positions[index] = found[0]
        sizes[index] = (width_t, height_t)
        scores[index] = found[1]
        owners[index] = owner
        # 匹配峰值是模板位置，会跟着背景偏。分数够了再量笔画，用文字边界代替匹配框。
        if found[1] >= TRACK_SCORE:
            candidate = (found[0][0], found[0][1], width_t, height_t)
            if ocr_seed:
                stroke_boxes[index] = candidate
            else:
                measured, ok = _measure_with_retry(
                    frames[index], candidate, expand_ratio=0.25, min_expand_px=16
                )
                if ok:
                    stroke_boxes[index] = measured
                else:
                    loose[index] = True

    first = min(sample_frames)
    last = max(sample_frames)
    start = first
    while start > 0 and scores[start - 1] >= TRACK_SCORE:
        start -= 1
    end = last
    while end + 1 < count and scores[end + 1] >= TRACK_SCORE:
        end += 1

    keep = [False] * count
    for index in range(start, end + 1):
        keep[index] = True
    sample_set = set(sample_frames)
    cursor = start
    while cursor <= end:
        if scores[cursor] >= TRACK_SCORE:
            cursor += 1
            continue
        stop = cursor
        while stop <= end and scores[stop] < TRACK_SCORE:
            stop += 1
        later = times[stop] if stop < count else times[stop - 1]
        if not any(index in sample_set for index in range(cursor, stop)) and later - times[cursor] > LOST_BREAK_SEC:
            for index in range(cursor, stop):
                keep[index] = False
        cursor = stop

    good = [index for index in range(count) if keep[index] and scores[index] >= TRACK_SCORE]
    for index in range(count):
        if not keep[index] or scores[index] >= TRACK_SCORE or not good:
            continue
        earlier = [item for item in good if item < index]
        donor = earlier[-1] if earlier else next(item for item in good if item > index)
        positions[index] = positions[donor]
        sizes[index] = sizes[donor]
        owners[index] = owners[donor]
        stroke_boxes[index] = stroke_boxes[donor]
        loose[index] = loose[donor]

    rows: list[tuple[int, tuple[int, int, int, int]] | None] = []
    previous_full = -1
    calibrated = True
    for index in range(count):
        if not keep[index]:
            rows.append(None)
            continue
        if stroke_boxes[index] is not None:
            rect = _measured_rect(stroke_boxes[index], rx, ry, scale, width, height)
        else:
            rect = _frame_rect(
                positions[index],
                sizes[index],
                owners[index],
                trusted,
                rx,
                ry,
                scale,
                width,
                height,
                loose=loose[index],
            )
        model_rect = None
        if ocr_seed or (
            times[first] - interval / 2 <= times[index] <= times[last] + interval / 2
        ):
            model_rect = _model_rect_at(boxes, times[index], width, height)
        if model_rect is not None:
            if model_rect is not None:
                mx0, my0, mx1, my1 = model_rect
                tx0, ty0, tx1, ty1 = rect
                intersection = max(0, min(mx1, tx1) - max(mx0, tx0)) * max(
                    0, min(my1, ty1) - max(my0, ty0)
                )
                model_area = max(0, mx1 - mx0) * max(0, my1 - my0)
                track_area = max(0, tx1 - tx0) * max(0, ty1 - ty0)
                union = model_area + track_area - intersection
                overlap = intersection / union if union else 0.0
                model_cx, model_cy = (mx0 + mx1) / 2, (my0 + my1) / 2
                track_cx, track_cy = (tx0 + tx1) / 2, (ty0 + ty1) / 2
                shift = math.hypot(track_cx - model_cx, track_cy - model_cy)
                if ocr_seed:
                    # 检测框是这一帧的像素事实。跟踪可以再盖大，不能缩进文字边缘。
                    rect = _union_rect(rect, (mx0, my0, mx1, my1))
                    if overlap < 0.2 or shift > 0.5 * max(mx1 - mx0, my1 - my0):
                        calibrated = False
                elif overlap < 0.2 or shift > 0.5 * max(mx1 - mx0, my1 - my0):
                    rect = _expand_px(mx0, my0, mx1, my1, LOOSE_PAD_RATIO, width, height)
                    calibrated = False
        full = _nearest_frame(times[index], frame_times)
        if full <= previous_full:
            if rows and rows[-1] is not None and rows[-1][0] == full:
                rows[-1] = (full, _union_rect(rows[-1][1], rect))
            continue
        rows.append((full, rect))
        previous_full = full

    segments: list[list[tuple[int, tuple[int, int, int, int]]]] = []
    current: list[tuple[int, tuple[int, int, int, int]]] = []
    for row in rows:
        if row is None:
            if current:
                segments.append(current)
                current = []
            continue
        current.append(row)
    if current:
        segments.append(current)
    extended = [_extend_segment(segment, frame_times, margin_sec) for segment in segments if segment]
    extended = _clip_ranges(extended)
    raw: list[tuple[int, int, tuple[int, int, int, int]]] = []
    for segment in extended:
        raw.extend(compress_within_limit(segment))
    pieces = [
        _piece_from_px(
            frame_times[start_index],
            _end_time(end_index, frame_times, probe.duration),
            rect,
            width,
            height,
        )
        for start_index, end_index, rect in raw
        if end_index >= start_index
    ]
    pieces = [item for item in pieces if item.end_sec > item.start_sec]
    if not pieces:
        return model_only_track(
            boxes,
            interval=interval,
            frame_times=frame_times,
            duration=probe.duration,
            display_size=(width, height),
            margin_sec=margin_sec,
            text=text,
        )
    return MaskTrack(
        pieces=_finish(pieces, interval),
        method="tracked",
        calibrated=calibrated,
    )


def _cut_template(gray, box: tuple[int, int, int, int]):
    x, y, w, h = box
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(gray.shape[1], x + w), min(gray.shape[0], y + h)
    if x1 - x0 < 2 or y1 - y0 < 2:
        return None, (x, y)
    return gray[y0:y1, x0:x1].copy(), (x0, y0)


def _match(gray, template, pred_x: int, pred_y: int) -> tuple[tuple[int, int], float]:
    pos, score = _match_template(gray, template, pred_x, pred_y)
    if score >= TRACK_SCORE + 0.15:
        return pos, score
    import cv2

    th, tw = template.shape[:2]
    best_pos, best_score = pos, score
    for factor in (0.9, 1.1):
        scaled_w = max(2, int(round(tw * factor)))
        scaled_h = max(2, int(round(th * factor)))
        if scaled_w == tw and scaled_h == th:
            continue
        interpolation = cv2.INTER_AREA if factor < 1 else cv2.INTER_LINEAR
        scaled = cv2.resize(template, (scaled_w, scaled_h), interpolation=interpolation)
        pred_cx = pred_x + tw / 2
        pred_cy = pred_y + th / 2
        scaled_pred_x = int(round(pred_cx - scaled_w / 2))
        scaled_pred_y = int(round(pred_cy - scaled_h / 2))
        spos, sscore = _match_template(gray, scaled, scaled_pred_x, scaled_pred_y)
        if sscore > best_score:
            matched_cx = spos[0] + scaled_w / 2
            matched_cy = spos[1] + scaled_h / 2
            best_pos = (int(round(matched_cx - tw / 2)), int(round(matched_cy - th / 2)))
            best_score = sscore
    return best_pos, best_score


def _match_template(gray, template, pred_x: int, pred_y: int) -> tuple[tuple[int, int], float]:
    import cv2

    th, tw = template.shape[:2]
    sx = max(MIN_SEARCH_PX, int(math.ceil(SEARCH_RATIO * tw)))
    sy = max(MIN_SEARCH_PX, int(math.ceil(SEARCH_RATIO * th)))
    x0 = max(0, int(math.floor(pred_x - sx)))
    y0 = max(0, int(math.floor(pred_y - sy)))
    x1 = min(gray.shape[1], int(math.ceil(pred_x + tw + sx)))
    y1 = min(gray.shape[0], int(math.ceil(pred_y + th + sy)))
    roi = gray[y0:y1, x0:x1]
    if roi.shape[0] < th or roi.shape[1] < tw:
        return (pred_x, pred_y), 0.0
    result = cv2.matchTemplate(roi, template, cv2.TM_CCOEFF_NORMED)
    _min_val, max_val, _min_loc, max_loc = cv2.minMaxLoc(result)
    if max_val is None or math.isnan(float(max_val)):
        return (pred_x, pred_y), 0.0
    return (x0 + int(max_loc[0]), y0 + int(max_loc[1])), float(max_val)


def _frame_rect(position, size, owner, trusted, rx, ry, scale, width, height, loose: bool = False):
    pos_x, pos_y = position
    tpl_w, tpl_h = size
    x = rx + pos_x / scale
    y = ry + pos_y / scale
    w = tpl_w / scale
    h = tpl_h / scale
    if loose or not trusted[owner]:
        ratio = LOOSE_PAD_RATIO
    else:
        ratio = PAD_RATIO
    return _expand_px(x, y, x + w, y + h, ratio, width, height)


def _measured_rect(box, rx, ry, scale, width, height):
    x, y, w, h = box
    left = rx + x / scale
    top = ry + y / scale
    return _expand_px(left, top, left + w / scale, top + h / scale, PAD_RATIO, width, height)


def _model_rect_at(boxes: list[dict], moment: float, width: int, height: int):
    """在相邻模型样本间线性插值位置，避免把正常运动误判为跟踪漂移。"""
    valid = sorted(
        (
            item
            for item in boxes
            if all(name in item for name in ("t", "x", "y", "w", "h"))
        ),
        key=lambda item: float(item["t"]),
    )
    if not valid:
        return None
    times = [float(item["t"]) for item in valid]
    right = bisect.bisect_left(times, moment)
    if right == 0:
        left_box = right_box = valid[0]
    elif right >= len(valid):
        left_box = right_box = valid[-1]
    else:
        left_box, right_box = valid[right - 1], valid[right]
    left_time, right_time = float(left_box["t"]), float(right_box["t"])
    ratio = 0.0 if right_time <= left_time else min(1.0, max(0.0, (moment - left_time) / (right_time - left_time)))
    values = {
        name: float(left_box[name]) + (float(right_box[name]) - float(left_box[name])) * ratio
        for name in ("x", "y", "w", "h")
    }
    x0, y0 = values["x"] * width, values["y"] * height
    x1, y1 = (values["x"] + values["w"]) * width, (values["y"] + values["h"]) * height
    return x0, y0, x1, y1


def _extend_segment(segment, frame_times, margin_sec):
    first = segment[0][0]
    last = segment[-1][0]
    first_box = segment[0][1]
    last_box = segment[-1][1]
    by_index = {index: box for index, box in segment}
    edge_start = max(0, first - EDGE_FRAMES)
    target = frame_times[edge_start] - margin_sec
    start_idx = edge_start
    while start_idx > 0 and frame_times[start_idx] > target + 1e-9:
        start_idx -= 1
    limit = len(frame_times) - 1
    edge_end = min(limit, last + EDGE_FRAMES)
    target_end = frame_times[edge_end] + margin_sec
    end_idx = edge_end
    while end_idx < limit and frame_times[end_idx] < target_end - 1e-9:
        end_idx += 1
    output = []
    for index in range(start_idx, end_idx + 1):
        if index < first:
            box = first_box
        elif index > last:
            box = last_box
        else:
            box = by_index.get(index, first_box)
        output.append((index, box))
    return output


def _clip_ranges(segments):
    clipped = [list(segment) for segment in segments if segment]
    for index in range(len(clipped) - 1):
        if not clipped[index] or not clipped[index + 1]:
            continue
        if clipped[index][-1][0] < clipped[index + 1][0][0]:
            continue
        mid = (clipped[index][-1][0] + clipped[index + 1][0][0]) // 2
        clipped[index] = [item for item in clipped[index] if item[0] <= mid]
        clipped[index + 1] = [item for item in clipped[index + 1] if item[0] > mid]
    return [segment for segment in clipped if segment]


def _scan_region(boxes: list[dict], width: int, height: int) -> tuple[int, int, int, int] | None:
    rects = [_sample_px(box, width, height) for box in boxes]
    rects = [item for item in rects if item is not None]
    if not rects:
        return None
    x0 = min(item[0] for item in rects)
    y0 = min(item[1] for item in rects)
    x1 = max(item[2] for item in rects)
    y1 = max(item[3] for item in rects)
    grow_x = max(REFINE_EXPAND * (x1 - x0), REFINE_MIN_EXPAND_PX)
    grow_y = max(REFINE_EXPAND * (y1 - y0), REFINE_MIN_EXPAND_PX)
    left = max(0, int(math.floor(x0 - grow_x)))
    top = max(0, int(math.floor(y0 - grow_y)))
    right = min(width, int(math.ceil(x1 + grow_x)))
    bottom = min(height, int(math.ceil(y1 + grow_y)))
    left, right = _even_edge(left, right, width)
    top, bottom = _even_edge(top, bottom, height)
    if right - left < 2 or bottom - top < 2:
        return None
    return left, top, right - left, bottom - top


def _even_edge(start: int, end: int, limit: int) -> tuple[int, int]:
    if start % 2:
        start = max(0, start - 1)
    if (end - start) % 2:
        if end < limit:
            end += 1
        elif start >= 2:
            start -= 2
    start = max(0, min(start, limit))
    end = max(start, min(end, limit))
    if (end - start) % 2 and end > start:
        end -= 1
    return start, end


def _sample_px(box: dict, width: int, height: int) -> tuple[float, float, float, float] | None:
    if width <= 0 or height <= 0:
        return None
    x = float(box["x"]) * width
    y = float(box["y"]) * height
    return x, y, x + float(box["w"]) * width, y + float(box["h"]) * height


def _union_sample_boxes(boxes, width: int, height: int):
    rects = [item for item in (_sample_px(box, width, height) for box in boxes) if item is not None]
    if not rects:
        return None
    return (
        min(item[0] for item in rects),
        min(item[1] for item in rects),
        max(item[2] for item in rects),
        max(item[3] for item in rects),
    )


def _union_rect(a, b):
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def _expand_px(x0, y0, x1, y1, ratio: float, width: int, height: int):
    pad_x = max(ratio * max(0.0, x1 - x0), PAD_MIN_PX)
    pad_y = max(ratio * max(0.0, y1 - y0), PAD_MIN_PX)
    left = max(0, min(width, int(math.floor(x0 - pad_x))))
    top = max(0, min(height, int(math.floor(y0 - pad_y))))
    right = max(left, min(width, int(math.ceil(x1 + pad_x))))
    bottom = max(top, min(height, int(math.ceil(y1 + pad_y))))
    return left, top, right, bottom


def _piece_from_px(start: float, end: float, rect, width: int, height: int) -> MaskPiece:
    x0, y0, x1, y1 = rect
    return MaskPiece(
        start_sec=start,
        end_sec=end,
        x=round(x0 / width, 4),
        y=round(y0 / height, 4),
        w=round(max(0.0, x1 - x0) / width, 4),
        h=round(max(0.0, y1 - y0) / height, 4),
    )


def _separate(pieces: list[MaskPiece]) -> list[MaskPiece]:
    ordered = sorted(pieces, key=lambda item: (item.start_sec, item.end_sec))
    for index in range(len(ordered) - 1):
        current = ordered[index]
        nxt = ordered[index + 1]
        if current.end_sec > nxt.start_sec:
            current.end_sec = nxt.start_sec
    return [item for item in ordered if item.end_sec > item.start_sec]


def _finish(pieces: list[MaskPiece], interval: float) -> list[MaskPiece]:
    bridged = _bridge_gaps(_separate(pieces), interval)
    return bridged


def _snap_down(sec: float, frame_times: list[float]) -> float:
    if not frame_times:
        return sec
    index = bisect.bisect_right(frame_times, sec + 1e-9) - 1
    if index < 0:
        return sec
    return frame_times[index]


def _snap_up(sec: float, frame_times: list[float]) -> float:
    if not frame_times:
        return sec
    index = bisect.bisect_left(frame_times, sec - 1e-9)
    if index >= len(frame_times):
        return sec
    return frame_times[index]


def _nearest_frame(sec: float, frame_times: list[float]) -> int:
    index = bisect.bisect_left(frame_times, sec)
    if index <= 0:
        return 0
    if index >= len(frame_times):
        return len(frame_times) - 1
    if abs(frame_times[index] - sec) < abs(frame_times[index - 1] - sec):
        return index
    return index - 1


def _end_time(last_index: int, frame_times: list[float], duration: float) -> float:
    if last_index + 1 < len(frame_times):
        return frame_times[last_index + 1]
    return duration
