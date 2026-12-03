"""命中的遮挡覆盖率：每条命中要么被遮住，要么已经被删除段剪掉。

审计列表里的每一条画面命中都要能回答两个问题：它在成片里还在不在，
在的话对应哪几条遮挡、遮了多少。完成门槛只接受「已遮盖」和「被剪掉」。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from app.core.aggregate import norm_text
from app.core.editor import keeps_for, merge_intervals
from app.schemas import Finding

COVER_RATIO = 0.95
_EPS = 1e-6


@dataclass(frozen=True)
class FindingCoverage:
    finding_id: str
    text: str
    category: str
    start_sec: float
    end_sec: float
    output_start_sec: float | None
    output_end_sec: float | None
    mask_ids: list[str]
    boxes: list[dict]
    status: str
    reason: str
    misplaced: bool = False


def _cut_spans(cuts) -> list[tuple[float, float]]:
    spans: list[tuple[float, float]] = []
    for item in cuts or []:
        try:
            if isinstance(item, dict):
                start, end = float(item["start_sec"]), float(item["end_sec"])
            else:
                start, end = float(item[0]), float(item[1])
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if end < start:
            start, end = end, start
        if end - start > _EPS:
            spans.append((start, end))
    return merge_intervals(spans)


def _piece_spans(mask: dict) -> list[tuple[float, float]]:
    spans: list[tuple[float, float]] = []
    for piece in mask.get("pieces") or []:
        try:
            start = float(piece["start_sec"])
            end = float(piece["end_sec"])
        except (KeyError, TypeError, ValueError):
            continue
        if end < start:
            start, end = end, start
        spans.append((start, end))
    return spans


def _surviving(start: float, end: float, keeps: list[tuple[float, float]]) -> list[tuple[float, float]]:
    parts: list[tuple[float, float]] = []
    for keep_start, keep_end in keeps:
        left = max(start, keep_start)
        right = min(end, keep_end)
        if right - left > _EPS:
            parts.append((left, right))
    return parts


def _removed_before(point: float, cuts: list[tuple[float, float]]) -> float:
    total = 0.0
    for start, end in cuts:
        if start >= point:
            break
        total += min(end, point) - start
    return total


def _union_length(intervals: list[tuple[float, float]]) -> float:
    total = 0.0
    for start, end in merge_intervals(intervals):
        total += end - start
    return total


def _contains(spans: list[tuple[float, float]], moment: float) -> bool:
    return any(start - _EPS <= moment <= end + _EPS for start, end in spans)


def _box_values(box: dict) -> tuple[float, float, float, float] | None:
    try:
        x, y, width, height = (float(box[key]) for key in ("x", "y", "w", "h"))
    except (KeyError, TypeError, ValueError):
        return None
    if width <= 0 or height <= 0 or not all(math.isfinite(value) for value in (x, y, width, height)):
        return None
    return x, y, x + width, y + height


def _union_area(rectangles: list[tuple[float, float, float, float]]) -> float:
    """几何并集面积，矩形可重叠。"""
    if not rectangles:
        return 0.0
    edges = sorted({value for rect in rectangles for value in (rect[0], rect[2])})
    area = 0.0
    for left, right in zip(edges, edges[1:]):
        if right <= left:
            continue
        spans = sorted(
            (rect[1], rect[3])
            for rect in rectangles
            if rect[0] < right and rect[2] > left and rect[3] > rect[1]
        )
        covered_y = 0.0
        if spans:
            start, end = spans[0]
            for next_start, next_end in spans[1:]:
                if next_start <= end:
                    end = max(end, next_end)
                else:
                    covered_y += end - start
                    start, end = next_start, next_end
            covered_y += end - start
        area += (right - left) * covered_y
    return area


def _spatially_covered(
    finding: Finding, masks: list[dict], keeps: list[tuple[float, float]], duration: float
) -> bool:
    """每个存活的命中框都要落在已校准遮挡框内，或达到覆盖面积阈值。"""
    raw_boxes = finding.boxes or []
    if not raw_boxes:
        return True
    hit_boxes: list[tuple[float, tuple[float, float, float, float]]] = []
    for box in raw_boxes:
        try:
            moment = float(box["t"])
        except (KeyError, TypeError, ValueError):
            continue
        if abs(moment - duration) <= _EPS:
            moment = math.nextafter(duration, -math.inf)
        if not any(start - _EPS <= moment < end for start, end in keeps):
            continue
        bounds = _box_values(box)
        if bounds is None:
            return False
        hit_boxes.append((moment, bounds))
    if not hit_boxes:
        return True

    for moment, (x0, y0, x1, y1) in hit_boxes:
        active: list[tuple[float, float, float, float]] = []
        for mask in masks:
            if mask.get("calibrated") is False:
                continue
            for piece in mask.get("pieces") or []:
                try:
                    start, end = float(piece["start_sec"]), float(piece["end_sec"])
                except (KeyError, TypeError, ValueError):
                    continue
                if start - _EPS <= moment < end:
                    bounds = _box_values(piece)
                    if bounds is not None:
                        active.append(bounds)
        if not active:
            return False
        clipped = [
            (max(x0, left), max(y0, top), min(x1, right), min(y1, bottom))
            for left, top, right, bottom in active
            if min(x1, right) > max(x0, left) and min(y1, bottom) > max(y0, top)
        ]
        intersection = _union_area(clipped)
        hit_area = (x1 - x0) * (y1 - y0)
        mask_area = _union_area(active)
        union = hit_area + mask_area - intersection
        overlap = intersection / union if union > 0 else 0.0
        center_x, center_y = (x0 + x1) / 2, (y0 + y1) / 2
        center_inside = any(
            left <= center_x <= right and top <= center_y <= bottom
            for left, top, right, bottom in active
        )
        if overlap < 0.5 and not (center_inside and intersection / hit_area >= 0.6):
            return False
    return True


def _linked(mask: dict, finding: Finding, start: float, end: float, zero: bool) -> bool:
    """按 finding_ids 关联；旧遮挡没有这个字段时按原文 + 时间重叠认。"""
    ids = [item for item in (mask.get("finding_ids") or []) if isinstance(item, str) and item]
    if ids:
        return bool(finding.id) and finding.id in ids
    text_matches = norm_text(str(mask.get("text") or "")) == norm_text(finding.text)
    manual_with_box = mask.get("manual") and finding.boxes
    if not text_matches and not manual_with_box:
        return False
    spans = _piece_spans(mask)
    if zero:
        return _contains(spans, start)
    return any(min(end, right) - max(start, left) > _EPS for left, right in spans)


def build_coverage(
    findings: list[Finding],
    masks: list[dict],
    cuts,
    duration: float,
) -> list[FindingCoverage]:
    """逐条命中判断已遮、未遮还是被剪掉，并换算成成片里的时间。"""
    cut_spans = _cut_spans(cuts)
    keeps = keeps_for(max(0.0, float(duration)), cut_spans)
    enabled = [mask for mask in masks or [] if mask.get("enabled", True)]
    result: list[FindingCoverage] = []
    for finding in findings:
        start = min(float(finding.start_sec), float(finding.end_sec))
        end = max(float(finding.start_sec), float(finding.end_sec))
        base = dict(
            finding_id=finding.id,
            text=finding.text,
            category=finding.category,
            start_sec=start,
            end_sec=end,
            boxes=list(finding.boxes or []),
        )
        zero = end - start <= _EPS
        if zero:
            in_keep = any(
                keep_start - _EPS <= start <= keep_end + _EPS for keep_start, keep_end in keeps
            )
            if not in_keep:
                result.append(
                    FindingCoverage(
                        **base,
                        output_start_sec=None,
                        output_end_sec=None,
                        mask_ids=[],
                        status="cut_away",
                        reason="被删除段切掉",
                    )
                )
                continue
            linked = [mask for mask in enabled if _linked(mask, finding, start, end, True)]
            covered = any(_contains(_piece_spans(mask), start) for mask in linked)
            misplaced = covered and not _spatially_covered(finding, linked, keeps, duration)
            covered = covered and not misplaced
            shifted = start - _removed_before(start, cut_spans)
            result.append(
                FindingCoverage(
                    **base,
                    output_start_sec=round(shifted, 3),
                    output_end_sec=round(shifted, 3),
                    mask_ids=_mask_ids(linked),
                    status="covered" if covered else "uncovered",
                    reason="" if covered else _reason(finding, covered, misplaced),
                    misplaced=misplaced,
                )
            )
            continue

        parts = _surviving(start, end, keeps)
        survived = sum(right - left for left, right in parts)
        if survived <= _EPS:
            result.append(
                FindingCoverage(
                    **base,
                    output_start_sec=None,
                    output_end_sec=None,
                    mask_ids=[],
                    status="cut_away",
                    reason="被删除段切掉",
                )
            )
            continue

        linked = [mask for mask in enabled if _linked(mask, finding, start, end, False)]
        covered_length = _union_length(
            [
                (max(left, piece_start), min(right, piece_end))
                for mask in linked
                for piece_start, piece_end in _piece_spans(mask)
                for left, right in parts
                if min(right, piece_end) - max(left, piece_start) > _EPS
            ]
        )
        covered = covered_length >= survived * COVER_RATIO - _EPS
        misplaced = covered and not _spatially_covered(finding, linked, parts, duration)
        covered = covered and not misplaced
        output_start = parts[0][0] - _removed_before(parts[0][0], cut_spans)
        output_end = parts[-1][1] - _removed_before(parts[-1][1], cut_spans)
        result.append(
            FindingCoverage(
                **base,
                output_start_sec=round(output_start, 3),
                output_end_sec=round(output_end, 3),
                mask_ids=_mask_ids(linked),
                status="covered" if covered else "uncovered",
                reason="" if covered else _reason(finding, covered, misplaced),
                misplaced=misplaced,
            )
        )
    return result


def _mask_ids(masks: list[dict]) -> list[str]:
    ids: list[str] = []
    for mask in masks:
        mask_id = mask.get("id")
        if isinstance(mask_id, str) and mask_id and mask_id not in ids:
            ids.append(mask_id)
    return ids


def _reason(finding: Finding, covered: bool, misplaced: bool = False) -> str:
    if covered:
        return ""
    if misplaced:
        return "遮挡位置不对"
    if not finding.boxes:
        return "没有坐标"
    return "遮挡没有覆盖"
