"""把画面上一直挂着的同一处文字收成一个时间区间。"""

from __future__ import annotations

import hashlib
import re
from collections import Counter

from app.core.bbox import center_distance, iou
from app.core.timeutil import format_range
from app.schemas import MANUAL_REVIEW_NOTE, Finding, RawHit, is_manual_review

# 口播只吸收时间戳的浮点误差。
MERGE_EPSILON = 0.08
# 画面空了一帧仍视为同一处文字还在，再久就断开。知道抽帧 FPS 时按一帧的长度算，
# 不知道时按最慢的 0.5 FPS 算。1 FPS 也按 2 秒的话，中间连着两帧都没有这段字，
# 前后两次出现（例如 1.5 秒的闪帧和 3 秒、6 秒的同一价格）会被串成一整段。
PICTURE_GAP = 2.0
# 帧起止秒保留三位小数，按一帧算间隔时留出这点舍入。
_FRAME_SLACK = 0.01
_CATEGORY_ORDER = {"价格": 0, "规格": 1, "品牌": 2}
_SAME_PLACE_IOU = 0.2
_SAME_PLACE_DISTANCE = 0.25
_PRICE_HEAD = re.compile(r"^(?P<mark>[¥￥$])?(?P<number>\d+(?:\.\d+)?)(?P<unit>元|块钱|块)?")
_COLON_DECIMAL = re.compile(r"\d[:：]\d")


def norm_text(text: str) -> str:
    return re.sub(r"\s+", "", text).casefold()


def ensure_finding_ids(findings: list[Finding]) -> list[Finding]:
    """给还没有 id 的命中补一个稳定 id，同一任务内不重复。

    id 由类别、来源、规范化原文和起止秒决定，重复读库时算出来的一样。
    已经有 id 的不改写；基础 id 撞车时依次加 #2、#3。
    """
    used = {item.id for item in findings if item.id}
    for item in findings:
        if item.id:
            continue
        basis = (
            f"{item.category}|{item.source}|{norm_text(item.text)}|"
            f"{round(float(item.start_sec), 3)}|{round(float(item.end_sec), 3)}"
        )
        base = hashlib.sha1(basis.encode("utf-8")).hexdigest()[:16]
        candidate = base
        suffix = 2
        while candidate in used:
            candidate = f"{base}#{suffix}"
            suffix += 1
        item.id = candidate
        used.add(candidate)
    return findings


def _unify_decimal(text: str) -> str:
    """把「5:55元」这种把小数点看成冒号的读法收成「5.55元」。"""
    return _COLON_DECIMAL.sub(lambda match: match.group(0).replace(":", ".").replace("：", "."), text.replace("．", "."))


def price_group_key(text: str) -> str:
    """同一处价格的不同读法用同一档。「5.55元」和「5.55元3把」是一档，「4.9元」不是。"""
    compact = _unify_decimal(norm_text(text))
    match = _PRICE_HEAD.match(compact)
    if match is None or (not match.group("mark") and not match.group("unit")):
        return compact
    return f"{match.group('mark') or ''}{match.group('number')}{match.group('unit') or ''}"


def _group_key(hit: RawHit) -> tuple[str, str, str]:
    source = hit.source or "画面"
    if is_manual_review(hit.category):
        return hit.category, f"{hit.start_sec:.3f}-{hit.end_sec:.3f}", source
    if source == "画面" and hit.category == "价格":
        text_key = price_group_key(hit.text)
    else:
        text_key = norm_text(hit.text)
    return hit.category, text_key, source


def _last_box(items: list[RawHit]) -> dict | None:
    for item in reversed(items):
        if item.boxes:
            return item.boxes[-1]
    return None


def _split_by_place(grouped: list[RawHit]) -> list[list[RawHit]]:
    """同一段文字在画面不同位置时分开。同一帧里的两条一定分开。没有框的跟时间最近的一簇。"""
    clusters: list[list[RawHit]] = []
    loose: list[RawHit] = []
    for hit in sorted(grouped, key=lambda item: (item.start_sec, item.end_sec)):
        if not hit.boxes:
            loose.append(hit)
            continue
        box = hit.boxes[0]
        best: list[RawHit] | None = None
        best_score = -1.0
        for cluster in clusters:
            if any(abs(item.start_sec - hit.start_sec) < 1e-3 and item.boxes for item in cluster):
                continue
            ref = _last_box(cluster)
            if ref is None:
                continue
            overlap = iou(box, ref)
            if overlap < _SAME_PLACE_IOU and center_distance(box, ref) > _SAME_PLACE_DISTANCE:
                continue
            score = overlap - center_distance(box, ref)
            if score > best_score:
                best, best_score = cluster, score
        if best is None:
            clusters.append([hit])
        else:
            best.append(hit)
    if not clusters:
        return [loose] if loose else []
    for hit in loose:
        nearest = min(clusters, key=lambda cluster: min(abs(item.start_sec - hit.start_sec) for item in cluster))
        nearest.append(hit)
    return clusters


def _collected_boxes(items: list[RawHit]) -> list[dict] | None:
    boxes = [box for item in items for box in item.boxes]
    boxes.sort(key=lambda box: box.get("t", 0))
    if len(boxes) > 2000:
        boxes = boxes[:2000]
    return boxes or None


def _gap_limit(source: str, sample_fps: float | None) -> float:
    if source != "画面":
        return MERGE_EPSILON
    if sample_fps is None or sample_fps <= 0:
        return PICTURE_GAP
    return min(PICTURE_GAP, 1.0 / sample_fps + _FRAME_SLACK)


def aggregate(hits: list[RawHit], sample_fps: float | None = None) -> list[Finding]:
    """sample_fps 是普通抽帧的 FPS，决定画面上空几秒还算同一处文字。"""
    groups: dict[tuple[str, str, str], list[RawHit]] = {}
    for hit in hits:
        groups.setdefault(_group_key(hit), []).append(hit)

    pieces: list[list[RawHit]] = []
    for grouped in groups.values():
        grouped.sort(key=lambda item: (item.start_sec, item.end_sec))
        source = grouped[0].source or "画面"
        if source == "画面" and not is_manual_review(grouped[0].category):
            pieces.extend(_split_by_place(grouped))
        else:
            pieces.append(grouped)

    findings: list[Finding] = []
    for piece in pieces:
        if not piece:
            continue
        piece.sort(key=lambda item: (item.start_sec, item.end_sec))
        limit = _gap_limit(piece[0].source or "画面", sample_fps)
        current = [piece[0]]
        for hit in piece[1:]:
            if hit.start_sec <= current[-1].end_sec + limit:
                current.append(hit)
            else:
                findings.append(_merge(current))
                current = [hit]
        findings.append(_merge(current))

    findings.sort(
        key=lambda item: (item.start_sec, _CATEGORY_ORDER.get(item.category, 9), item.source, item.text)
    )
    return findings


def refold_findings(findings: list[Finding], sample_fps: float | None = None) -> list[Finding]:
    """已保存的旧结果再收一次。已经收干净的列表再收一次，内容不变。

    以前按 2 秒串起来的段，这里不会拆开；只是不再把新的段串得那么宽。
    """
    if len(findings) < 2:
        return list(findings)
    if any(item.box_source == "ocr" for item in findings):
        # 已校准的坐标用于遮挡，不能再作为模型命中聚合的依据。
        return list(findings)
    hits = [
        RawHit(
            start_sec=item.start_sec,
            end_sec=item.end_sec,
            category=item.category,
            text=item.text,
            position=item.position,
            confidence=item.confidence,
            reason=item.reason,
            note=item.note,
            source=item.source,
            origin=item.origin,
            sentence_start=item.sentence_start,
            sentence_end=item.sentence_end,
            next_start=item.next_start,
            boxes=list(item.boxes or []),
        )
        for item in findings
    ]
    return aggregate(hits, sample_fps)


def _choose_text(items: list[RawHit]) -> str:
    pool = [item for item in items if item.confidence == "确定"] or list(items)
    counts: Counter[str] = Counter()
    sample: dict[str, str] = {}
    for item in pool:
        key = _unify_decimal(norm_text(item.text))
        counts[key] += 1
        previous = sample.get(key)
        if previous is None or (_COLON_DECIMAL.search(previous) and not _COLON_DECIMAL.search(item.text)):
            sample[key] = item.text
    best = max(sample, key=lambda key: (1 if counts[key] >= 2 else 0, len(key), counts[key]))
    return sample[best]


def _merge(items: list[RawHit]) -> Finding:
    origin = "model" if any(item.origin == "model" for item in items) else "rule"
    if is_manual_review(items[0].category):
        item = items[0]
        start = item.start_sec
        end = item.end_sec
        return Finding(
            time_range=format_range(start, end),
            category=item.category,
            source=item.source or "画面",
            text=item.text,
            position=item.position,
            confidence=item.confidence,
            reason=item.reason,
            note=item.note or MANUAL_REVIEW_NOTE,
            start_sec=round(start, 3),
            end_sec=round(end, 3),
            origin=origin,
        )
    start = min(item.start_sec for item in items)
    end = max(item.end_sec for item in items)
    confidence = "确定" if all(item.confidence == "确定" for item in items) else "疑似"
    text = _choose_text(items)
    position = Counter(item.position for item in items).most_common(1)[0][0]
    reason = _join(item.reason for item in items)
    note = _join(item.note for item in items if item.note)
    if len({_unify_decimal(norm_text(item.text)) for item in items}) > 1:
        extra = "同一处文字有多种读法，已按最完整的一条保留"
        note = f"{note}；{extra}" if note else extra
    if len({item.position for item in items}) > 1:
        extra = "相邻帧位置描述不完全一致"
        note = f"{note}；{extra}" if note else extra
    return Finding(
        time_range=format_range(start, end),
        category=items[0].category,
        source=items[0].source or "画面",
        text=text,
        position=position,
        confidence=confidence,
        reason=reason,
        note=note,
        start_sec=round(start, 3),
        end_sec=round(end, 3),
        sentence_start=_optional_min(item.sentence_start for item in items),
        sentence_end=_optional_max(item.sentence_end for item in items),
        next_start=_next_after(items, end),
        boxes=_collected_boxes(items),
        origin=origin,
    )


def _optional_min(values) -> float | None:
    nums = [value for value in values if value is not None]
    if not nums:
        return None
    return round(min(nums), 3)


def _optional_max(values) -> float | None:
    nums = [value for value in values if value is not None]
    if not nums:
        return None
    return round(max(nums), 3)


def _next_after(items: list[RawHit], end: float) -> float | None:
    candidates = [
        item.next_start
        for item in items
        if item.next_start is not None and item.next_start + 1e-3 >= end
    ]
    if not candidates:
        return None
    return round(min(candidates), 3)


def _join(values, limit: int = 2) -> str:
    unique: list[str] = []
    for value in values:
        if value and value not in unique:
            unique.append(value)
        if len(unique) >= limit:
            break
    return "；".join(unique)
