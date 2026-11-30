"""遮挡跟踪测试用的带字视频。没有 cv2 或 libx264 时由调用方跳过。"""

from __future__ import annotations

import subprocess
from pathlib import Path

FPS = 30
SIZE = (640, 360)
_TEXT = "99.9"
_FONT_SCALE = 1.6
_STROKE = 8


def render_frame(index: int, kind: str) -> tuple[object, tuple[int, int, int, int] | None, float]:
    """返回 (BGR 帧, 真值框 (x0, y0, x1, y1) 或 None, 文字不透明度)。"""
    import cv2
    import numpy as np

    visible, origin, opacity = _placement(index, kind)
    frame = _background().copy()
    box = None
    if visible and opacity > 0:
        layer = frame.copy()
        _draw_text(layer, origin, color=(0, 0, 0), thickness=_STROKE)
        _draw_text(layer, origin, color=(255, 255, 255), thickness=4)
        if opacity < 1:
            frame = cv2.addWeighted(layer, opacity, frame, 1 - opacity, 0)
        else:
            frame = layer
        box = _truth_box(origin)
    noise = np.random.default_rng(index + 1).integers(-3, 4, size=frame.shape, dtype=np.int16)
    frame = np.clip(frame.astype(np.int16) + noise, 0, 255).astype(np.uint8)
    return frame, box, opacity if visible else 0.0


def make_text_video(path: Path, kind: str, seconds: float = 6.0) -> list[tuple[tuple[int, int, int, int] | None, float]]:
    """写出 mp4，返回每帧的 (真值框, 不透明度)。"""
    from app.core.ffmpeg import resolve_bin

    path.parent.mkdir(parents=True, exist_ok=True)
    count = int(round(seconds * FPS))
    truth: list[tuple[tuple[int, int, int, int] | None, float]] = []
    blobs: list[bytes] = []
    for index in range(count):
        frame, box, opacity = render_frame(index, kind)
        blobs.append(frame.tobytes())
        truth.append((box, opacity))
    subprocess.run(
        [
            resolve_bin("ffmpeg"),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "bgr24",
            "-s",
            f"{SIZE[0]}x{SIZE[1]}",
            "-r",
            str(FPS),
            "-i",
            "-",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-g",
            str(FPS),
            "-an",
            str(path),
        ],
        input=b"".join(blobs),
        check=True,
    )
    return truth


def model_samples(truth, *, fps: float = 1.0, seed: int = 0, shifted: int | None = 1) -> list[dict]:
    """模拟模型：每 1/fps 秒取一次，只在不透明度 ≥ 0.6 的帧给框。"""
    import numpy as np

    rng = np.random.default_rng(seed)
    boxes: list[dict] = []
    step = 1.0 / fps
    moment = 0.0
    duration = len(truth) / FPS
    while moment < duration - 1e-9:
        index = int(round(moment * FPS))
        if index >= len(truth):
            break
        box, opacity = truth[index]
        if box is not None and opacity >= 0.6:
            x0, y0, x1, y1 = box
            x = x0 / SIZE[0] + float(rng.uniform(-0.03, 0.03))
            y = y0 / SIZE[1] + float(rng.uniform(-0.03, 0.03))
            w = (x1 - x0) / SIZE[0]
            h = (y1 - y0) / SIZE[1]
            if shifted is not None and len(boxes) == shifted:
                x += 0.08
            x = min(max(0.0, x), max(0.0, 1.0 - w))
            y = min(max(0.0, y), max(0.0, 1.0 - h))
            boxes.append(
                {
                    "t": round(index / FPS, 3),
                    "x": round(x, 4),
                    "y": round(y, 4),
                    "w": round(w, 4),
                    "h": round(h, 4),
                }
            )
        moment += step
    return boxes


def _placement(index: int, kind: str) -> tuple[bool, tuple[int, int], float]:
    if kind == "static":
        return 60 <= index <= 149, (220, 200), 1.0
    if kind == "fade":
        if not 60 <= index <= 149:
            return False, (220, 200), 0.0
        if index <= 68:
            opacity = 0.1 + (index - 60) * (0.8 / 8)
        elif index >= 141:
            opacity = 0.9 - (index - 141) * (0.8 / 8)
        else:
            opacity = 1.0
        return True, (220, 200), opacity
    if kind == "move":
        if not 60 <= index <= 149:
            return False, (100, 200), 0.0
        x = int(round(100 + (index - 60) / (149 - 60) * 300))
        return True, (x, 200), 1.0
    if kind == "flash":
        return index in {90, 91}, (220, 200), 1.0
    if kind == "gap":
        return 30 <= index <= 60 or 105 <= index <= 150, (220, 200), 1.0
    raise ValueError(f"未知的测试画面：{kind}")


def _background():
    import cv2
    import numpy as np

    cached = getattr(_background, "image", None)
    if cached is not None:
        return cached
    rng = np.random.default_rng(0)
    base = rng.integers(0, 256, (SIZE[1], SIZE[0], 3), dtype=np.uint8)
    base = cv2.GaussianBlur(base, (0, 0), 6)
    gradient = np.linspace(0.55, 1.15, SIZE[0], dtype=np.float32)
    image = np.clip(base.astype(np.float32) * gradient[None, :, None], 0, 255).astype(np.uint8)
    _background.image = image
    return image


def _draw_text(image, origin: tuple[int, int], *, color: tuple[int, int, int], thickness: int) -> None:
    import cv2

    cv2.putText(
        image,
        _TEXT,
        origin,
        cv2.FONT_HERSHEY_SIMPLEX,
        _FONT_SCALE,
        color,
        thickness,
        cv2.LINE_AA,
    )


def _truth_box(origin: tuple[int, int]) -> tuple[int, int, int, int]:
    import cv2
    import numpy as np

    canvas = np.zeros((SIZE[1], SIZE[0]), dtype=np.uint8)
    cv2.putText(
        canvas,
        _TEXT,
        origin,
        cv2.FONT_HERSHEY_SIMPLEX,
        _FONT_SCALE,
        255,
        _STROKE,
        cv2.LINE_AA,
    )
    ys, xs = np.where(canvas > 0)
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1
