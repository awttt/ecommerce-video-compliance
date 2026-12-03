"""把遮挡写成 ffmpeg 滤镜。分段时间在原片时间轴上，先打码再剪。"""

from __future__ import annotations

import math
from dataclasses import dataclass

_BUILTIN_Y = {"gray": 128, "black": 16, "white": 235}


def _floor_even(value: float) -> int:
    return int(math.floor(value / 2.0)) * 2


def _ceil_even(value: float) -> int:
    return int(math.ceil(value / 2.0)) * 2


@dataclass
class MaskLayout:
    width: int
    height: int
    xs: list[int]
    ys: list[int]
    gates: list[tuple[float, float]]


def _cover_origin(near: int, far: int, size: int, limit: int) -> int:
    """偶数起点，让 [origin, origin+size) 盖住 [near, far)。居中后再取偶会露出一边，这里补回。"""
    if size <= 0 or limit <= 0:
        return 0
    max_origin = _floor_even(max(0, limit - size))
    center = _floor_even((near + far) / 2 - size / 2)
    low = max(0, far - size)
    high = min(near, max_origin)
    candidates = [center, _floor_even(max(0, near)), _ceil_even(low), _floor_even(max(0, high)), 0, max_origin]
    best = max(0, min(center, max_origin))
    best_miss = _edge_miss(best, near, far, size)
    best_dist = abs(best - center)
    for origin in candidates:
        if origin % 2:
            origin -= 1
        origin = max(0, min(origin, max_origin))
        miss = _edge_miss(origin, near, far, size)
        dist = abs(origin - center)
        if miss < best_miss or (miss == best_miss and dist < best_dist):
            best, best_miss, best_dist = origin, miss, dist
    return best


def _edge_miss(origin: int, near: int, far: int, size: int) -> int:
    return max(0, origin - near) + max(0, far - (origin + size))


def _clamp_pieces(pieces: list[dict]) -> list[dict]:
    """同一条遮挡里的分段不能时间重叠：把后一段推到前一段结束处。
    保存过的旧方案和合并结果都可能带重叠；两个 gate 同时为真时坐标是相加的，框会跳出去。"""
    ordered: list[dict] = []
    for piece in pieces:
        if ordered and piece["start_sec"] < ordered[-1]["end_sec"]:
            piece = dict(piece, start_sec=ordered[-1]["end_sec"])
        if piece["end_sec"] > piece["start_sec"]:
            ordered.append(piece)
    return ordered


def _layout_cluster(pieces: list[dict], display_w: int, display_h: int, start_time: float, half: float) -> MaskLayout:
    """块取该组分段里最大的宽高再加 6 像素，居中盖住每段的框。"""
    boxes = []
    for p in pieces:
        x0 = max(0, math.floor(p["x"] * display_w))
        y0 = max(0, math.floor(p["y"] * display_h))
        x1 = min(display_w, math.ceil((p["x"] + p["w"]) * display_w))
        y1 = min(display_h, math.ceil((p["y"] + p["h"]) * display_h))
        boxes.append((x0, y0, x1, y1))
    max_w, max_h = _floor_even(display_w), _floor_even(display_h)
    width = min(_ceil_even(max(b[2] - b[0] for b in boxes) + 6), max_w)
    height = min(_ceil_even(max(b[3] - b[1] for b in boxes) + 6), max_h)
    xs, ys, gates = [], [], []
    for p, (x0, y0, x1, y1) in zip(pieces, boxes):
        xs.append(_cover_origin(x0, x1, width, display_w))
        ys.append(_cover_origin(y0, y1, height, display_h))
        gates.append((p["start_sec"] + start_time - half, p["end_sec"] + start_time - half))
    return MaskLayout(width, height, xs, ys, gates)


def layout_mask(
    mask: dict, display_w: int, display_h: int, start_time: float, half: float
) -> list[MaskLayout]:
    """按相邻尺寸变化拆分遮挡块，每条遮挡最多生成三个尺寸簇。"""
    pieces = _clamp_pieces(sorted(mask.get("pieces") or [], key=lambda item: item["start_sec"]))
    if not pieces or display_w < 4 or display_h < 4:
        return []
    dimensions = [
        (
            piece,
            max(1, math.ceil(float(piece["w"]) * display_w)),
            max(1, math.ceil(float(piece["h"]) * display_h)),
        )
        for piece in pieces
    ]
    by_size = sorted(dimensions, key=lambda item: item[1] * item[2])
    groups: list[list[dict]] = []
    bounds = (1, 1, 1, 1)
    for piece, width, height in by_size:
        min_w, min_h, max_w, max_h = bounds
        next_bounds = min(min_w, width), min(min_h, height), max(max_w, width), max(max_h, height)
        different_size = next_bounds[2] > 1.5 * next_bounds[0] or next_bounds[3] > 1.5 * next_bounds[1]
        if not groups or (different_size and len(groups) < 3):
            groups.append([piece])
            bounds = (width, height, width, height)
        else:
            groups[-1].append(piece)
            bounds = next_bounds
    return [
        _layout_cluster(
            sorted(group, key=lambda item: item["start_sec"]),
            display_w,
            display_h,
            start_time,
            half,
        )
        for group in groups
    ]


def _gate(start: float, end: float) -> str:
    return f"gte(t,{start:.6f})*lt(t,{end:.6f})"


def _sum_expr(parts: list[str]) -> str:
    """求值栈大约只有 100 层。平铺相加超过约 99 段会报无法分配内存，所以折成平衡树。"""
    if not parts:
        return "0"
    items = list(parts)
    while len(items) > 1:
        folded: list[str] = []
        for index in range(0, len(items), 2):
            if index + 1 == len(items):
                folded.append(items[index])
            else:
                folded.append(f"({items[index]}+{items[index + 1]})")
        items = folded
    return items[0]


def position_expr(values: list[int], gates: list[tuple[float, float]]) -> str:
    return _sum_expr([f"{_gate(s, e)}*{v}" for v, (s, e) in zip(values, gates)])


def enable_expr(gates: list[tuple[float, float]]) -> str:
    return _sum_expr([_gate(s, e) for s, e in gates])


def effect_filter(style: str, sticker: str | None, width: int, height: int, has_gblur: bool) -> str:
    block = max(8, min(width, height) // 6)
    mosaic = f"scale={max(1, width // block)}:{max(1, height // block)}:flags=area,scale={width}:{height}:flags=neighbor"
    if style == "blur":
        sigma = max(8.0, min(width, height) / 4)
        if has_gblur:
            return f"gblur=sigma={sigma:.1f}:steps=3"
        radius = max(1, min(int(sigma), min(width, height) // 2 - 1))
        return f"boxblur={radius}:3"
    if style == "sticker" and sticker and sticker.startswith("builtin:"):
        luma = _BUILTIN_Y[sticker.split(":", 1)[1]]
        return f"format=yuv420p,lutyuv=y={luma}:u=128:v=128"
    return mosaic


def build_mask_chain(
    masks: list[dict],
    *,
    display_w: int,
    display_h: int,
    start_time: float,
    half: float,
    has_gblur: bool,
    sticker_inputs: dict[str, int],
) -> tuple[list[str], str]:
    """返回 (滤镜片段, 输出标签)。没有启用的遮挡时返回 ([], "0:v")。"""
    laid = []
    for mask in masks:
        if not mask.get("enabled", True):
            continue
        laid.extend((mask, layout) for layout in layout_mask(mask, display_w, display_h, start_time, half))
    if not laid:
        return [], "0:v"
    parts = ["[0:v]split=" + str(len(laid) + 1) + "[mbase]" + "".join(f"[msrc{i}]" for i in range(len(laid)))]
    current = "mbase"
    sticker_layouts: dict[str, list[tuple[int, int, MaskLayout]]] = {}
    for index, (mask, layout) in enumerate(laid):
        mask_id = str(mask.get("id") or "")
        if mask_id in sticker_inputs:
            sticker_layouts.setdefault(mask_id, []).append((index, sticker_inputs[mask_id], layout))
    for entries in sticker_layouts.values():
        sticker_index = entries[0][1]
        parts.append(
            f"[{sticker_index}:v]split={len(entries)}"
            + "".join(f"[sticker_src{entry[0]}]" for entry in entries)
        )
    for i, (mask, layout) in enumerate(laid):
        x_expr = position_expr(layout.xs, layout.gates)
        y_expr = position_expr(layout.ys, layout.gates)
        effect = effect_filter(mask.get("style", "mosaic"), mask.get("sticker"), layout.width, layout.height, has_gblur)
        parts.append(f"[msrc{i}]crop={layout.width}:{layout.height}:x='{x_expr}':y='{y_expr}',{effect}[meff{i}]")
        top = f"meff{i}"
        if mask.get("id") in sticker_inputs:
            k = f"sticker_src{i}"
            parts.append(
                f"[{k}]scale={layout.width}:{layout.height}:force_original_aspect_ratio=increase,"
                f"crop={layout.width}:{layout.height},format=rgba[mst{i}]"
            )
            parts.append(f"[meff{i}][mst{i}]overlay=0:0:shortest=1[mstk{i}]")
            top = f"mstk{i}"
        parts.append(f"[{current}][{top}]overlay=x='{x_expr}':y='{y_expr}':enable='{enable_expr(layout.gates)}'[mout{i}]")
        current = f"mout{i}"
    return parts, current
