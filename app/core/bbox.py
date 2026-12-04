"""画面命中的坐标框：统一成相对整帧的 0–1 小数。"""

from __future__ import annotations

import math
from pathlib import Path

# 标定脚本（calibrate.md）跑完后按结果改这里。提示词要求 0–1000，先都按这个。
BBOX_CONVENTION: dict[str, str] = {
    "glm-5.3-flash": "norm1000",
    "deepseek-flash": "norm1000",
    "qwen3.8-flash": "norm1000",
}
MIN_AREA = 0.0001
MAX_AREA = 0.6
_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def jpeg_size(path: str | Path) -> tuple[int, int] | None:
    """读 JPEG 头里的宽高，不解码。"""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    if data[:2] != b"\xff\xd8":
        return None
    index = 2
    while index + 9 < len(data):
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        if marker == 0xFF or marker == 0x01 or 0xD0 <= marker <= 0xD8:
            index += 1 if marker == 0xFF else 2
            continue
        length = int.from_bytes(data[index + 2 : index + 4], "big")
        if marker in _SOF:
            height = int.from_bytes(data[index + 5 : index + 7], "big")
            width = int.from_bytes(data[index + 7 : index + 9], "big")
            return (width, height) if width > 0 and height > 0 else None
        index += 2 + length
    return None


def normalize_box(
    raw: object,
    *,
    model: str = "",
    image_size: tuple[int, int] | None = None,
    crop: tuple[float, float, float, float] | None = None,
) -> tuple[float, float, float, float] | None:
    """模型的 [左, 上, 右, 下] 转成相对整帧的 (x, y, w, h)。不合理就返回 None。"""
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    try:
        values = [float(item) for item in raw]
    except (TypeError, ValueError):
        return None
    if any(math.isnan(item) or math.isinf(item) or item < -1 for item in values):
        return None
    convention = BBOX_CONVENTION.get(model, "")
    if not convention:
        peak = max(values)
        convention = "unit" if peak <= 1.0 else "norm1000" if peak <= 1000 else "pixel"
    if convention == "unit":
        scale_x = scale_y = 1.0
    elif convention == "norm1000":
        scale_x = scale_y = 1000.0
    else:
        if not image_size:
            return None
        scale_x, scale_y = float(image_size[0]), float(image_size[1])
    left, top, right, bottom = values[0] / scale_x, values[1] / scale_y, values[2] / scale_x, values[3] / scale_y
    left, right = sorted((left, right))
    top, bottom = sorted((top, bottom))
    left, top = max(0.0, left), max(0.0, top)
    right, bottom = min(1.0, right), min(1.0, bottom)
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0:
        return None
    if crop is not None:
        cx, cy, cw, ch = crop
        left, top, width, height = cx + left * cw, cy + top * ch, width * cw, height * ch
    # 面积按贴回整帧之后的框算。闪帧裁切里的整幅图在整帧上往往不到 0.6。
    if not (MIN_AREA <= width * height <= MAX_AREA):
        return None
    return (round(left, 4), round(top, 4), round(width, 4), round(height, 4))


def iou(a: dict, b: dict) -> float:
    """两个 {"x","y","w","h"} 的交并比。"""
    left, top = max(a["x"], b["x"]), max(a["y"], b["y"])
    right, bottom = min(a["x"] + a["w"], b["x"] + b["w"]), min(a["y"] + a["h"], b["y"] + b["h"])
    inter = max(0.0, right - left) * max(0.0, bottom - top)
    union = a["w"] * a["h"] + b["w"] * b["h"] - inter
    return inter / union if union > 0 else 0.0


def center_distance(a: dict, b: dict) -> float:
    return math.hypot((a["x"] + a["w"] / 2) - (b["x"] + b["w"] / 2), (a["y"] + a["h"] / 2) - (b["y"] + b["h"] / 2))


def source_frame_box(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    width: int,
    height: int,
    pad: int = 1,
) -> tuple[float, float, float, float] | None:
    """检测帧像素框外扩后转成 0–1。左上向下取整，右下向上取整，只放大不缩小。

    和织梦打码映射一样：框必须盖住检测帧上的文字边缘，不能因为除法或四舍五入缩进一列。
    """
    if width <= 0 or height <= 0 or pad < 0:
        return None
    if not all(math.isfinite(value) for value in (x0, y0, x1, y1)):
        return None
    left, right = sorted((float(x0), float(x1)))
    top, bottom = sorted((float(y0), float(y1)))
    if right <= left or bottom <= top:
        return None
    x = max(0, math.floor(left - pad))
    y = max(0, math.floor(top - pad))
    right_px = min(width, math.ceil(right + pad))
    bottom_px = min(height, math.ceil(bottom + pad))
    if right_px <= x or bottom_px <= y:
        return None
    return (x / width, y / height, (right_px - x) / width, (bottom_px - y) / height)
