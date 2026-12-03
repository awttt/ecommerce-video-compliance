"""本地 OCR 引擎封装：只定位文字框、只读字，缺依赖或模型时静默降级。

画面模型负责判断这段文字算不算违规，本地 OCR 只回答「字在哪、写的是什么」。
detect 和 recognize 分开调用，整片扫描时先只跑 det，识别放到进程结束之后。
"""

from __future__ import annotations

import importlib.util
import logging
import math
import os
import threading
from dataclasses import dataclass
from pathlib import Path

from app.paths import bundle_root

log = logging.getLogger(__name__)

# 模型随安装包分发，运行时绝不联网下载。
DEFAULT_MODEL_SUBDIR = ("app", "assets", "ocr")
OCR_INTRA_OP_THREADS = 4
# 新版本优先，其次老的 rapidocr_onnxruntime。
_BACKENDS = ("rapidocr", "rapidocr_onnxruntime")

_LOCK = threading.Lock()
_ENGINE: OcrEngine | None = None
_READY = False


@dataclass(frozen=True)
class OcrLine:
    """一行文字：四边形（显示像素）、文本和置信度。detect 阶段 text 为空。"""

    quad: tuple[tuple[float, float], ...]
    text: str
    score: float

    def __post_init__(self) -> None:
        try:
            points = tuple(tuple(float(value) for value in point) for point in self.quad)
        except (TypeError, ValueError) as exc:
            raise ValueError("文字的四边形坐标必须是两个有限数") from exc
        if len(points) < 4:
            raise ValueError("文字的四边形至少要有 4 个点")
        for point in points:
            if len(point) != 2 or not all(math.isfinite(value) for value in point):
                raise ValueError("文字的四边形坐标必须是两个有限数")
        score = float(self.score)
        if not math.isfinite(score):
            raise ValueError("置信度必须是有限数")
        object.__setattr__(self, "quad", points)
        object.__setattr__(self, "score", min(1.0, max(0.0, score)))
        object.__setattr__(self, "text", str(self.text or ""))


class OcrEngine:
    """OCR 后端统一接口。detect 只找位置，recognize 只读已经找到的行。"""

    def detect(self, bgr) -> list[OcrLine]:
        raise NotImplementedError

    def recognize(self, bgr, lines: list[OcrLine]) -> list[OcrLine]:
        raise NotImplementedError


def model_dir() -> Path:
    """模型目录。EVC_OCR_MODEL_DIR 可覆盖，打包后在 _MEIPASS/app/assets/ocr。"""
    override = os.environ.get("EVC_OCR_MODEL_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return bundle_root().joinpath(*DEFAULT_MODEL_SUBDIR)


def _find_models() -> tuple[Path, Path, Path | None] | None:
    """det 和 rec 都在才可用，cls 可选。"""
    folder = model_dir()
    try:
        files = sorted(
            path for path in folder.iterdir() if path.is_file() and path.suffix.lower() == ".onnx"
        )
    except OSError:
        return None
    det = next((path for path in files if "det" in path.stem.lower()), None)
    rec = next((path for path in files if "rec" in path.stem.lower()), None)
    cls = next((path for path in files if "cls" in path.stem.lower()), None)
    if det is None or rec is None:
        return None
    return det, rec, cls


def models_present() -> bool:
    return _find_models() is not None


def _backend_name() -> str | None:
    """只查依赖是否装了，不真正 import。"""
    for name in _BACKENDS:
        try:
            if importlib.util.find_spec(name) is not None:
                return name
        except (ImportError, ValueError):
            continue
    return None


def model_signature() -> str:
    """后端名 + 模型文件名和大小。换了模型，缓存键自动失效。"""
    models = _find_models()
    if models is None:
        return "none"
    parts = [_backend_name() or "unknown"]
    for path in models:
        if path is None:
            continue
        try:
            size = path.stat().st_size
        except OSError:
            size = -1
        parts.append(f"{path.name}:{size}")
    return "|".join(parts)


def available() -> bool:
    """依赖和模型都在，或者测试已经注入了引擎。"""
    with _LOCK:
        if _READY:
            return _ENGINE is not None
        return _find_models() is not None and _backend_name() is not None


def get_engine() -> OcrEngine | None:
    """懒加载单例。失败也缓存成 None，不反复重试。"""
    global _ENGINE, _READY
    with _LOCK:
        if _READY:
            return _ENGINE
        try:
            engine = _build_engine()
        except Exception as exc:  # 缺依赖、模型坏了都只记日志
            log.warning("本地 OCR 初始化失败：%s", exc)
            engine = None
        _ENGINE = engine
        _READY = True
        return _ENGINE


def set_engine(engine: OcrEngine | None) -> None:
    """测试注入假引擎。"""
    global _ENGINE, _READY
    with _LOCK:
        _ENGINE = engine
        _READY = True


def reset_engine() -> None:
    global _ENGINE, _READY
    with _LOCK:
        _ENGINE = None
        _READY = False


def _build_engine() -> OcrEngine | None:
    models = _find_models()
    backend = _backend_name()
    if models is None:
        log.warning("本地 OCR 模型缺失：%s", model_dir())
        return None
    if backend is None:
        log.warning("没有安装本地 OCR 依赖，跳过读字")
        return None
    if backend == "rapidocr":
        from rapidocr import RapidOCR  # type: ignore[import-not-found]
    else:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]
    instance = _construct(RapidOCR, models)
    return _RapidEngine(instance) if instance is not None else None


def _construct(factory, models: tuple[Path, Path, Path | None]):
    """不同版本构造参数不同，按新到旧逐个试。"""
    det, rec, cls = models
    params = {
        "EngineConfig.onnxruntime.intra_op_num_threads": OCR_INTRA_OP_THREADS,
        "Det.model_path": str(det),
        "Rec.model_path": str(rec),
    }
    if cls is not None:
        params["Cls.model_path"] = str(cls)
    attempts = (
        lambda: factory(params=params),
        lambda: factory(params),
        lambda: factory(det_model_path=str(det), rec_model_path=str(rec), cls_model_path=str(cls or "")),
        lambda: factory(),
    )
    last: Exception | None = None
    for attempt in attempts:
        try:
            return attempt()
        except Exception as exc:  # 参数名对不上就换一种
            last = exc
    if last is not None:
        raise last
    return None


def _looks_like_quad(value) -> bool:
    try:
        return len(value) >= 4 and all(len(point) == 2 for point in value)
    except TypeError:
        return False


def _unwrap(result):
    """老版本返回 (结果, 耗时)，新版本直接返回结果。"""
    if isinstance(result, tuple) and len(result) == 2:
        return result[0]
    return result


def _iter_items(result) -> list[tuple[object | None, str, float]]:
    """统一成 (四边形|None, 文本, 分数) 列表。"""
    data = _unwrap(result)
    if data is None:
        return []
    boxes = getattr(data, "boxes", None)
    texts = getattr(data, "txts", None)
    scores = getattr(data, "scores", None)
    if scores is None:
        scores = ()
    if texts is not None:
        count = len(texts)
        return [
            (boxes[index] if boxes is not None and index < len(boxes) else None,
             str(texts[index] or ""),
             float(scores[index]) if index < len(scores) else 1.0)
            for index in range(count)
        ]
    if boxes is not None:
        return [
            (
                box,
                "",
                float(scores[index]) if index < len(scores) else 1.0,
            )
            for index, box in enumerate(boxes)
        ]
    if isinstance(data, dict):
        return []
    if not isinstance(data, (list, tuple)):
        return []
    items: list[tuple[object | None, str, float]] = []
    for item in data:
        if not isinstance(item, (list, tuple)) or not item:
            continue
        if len(item) >= 2 and _looks_like_quad(item[0]):
            text = item[1] if isinstance(item[1], str) else ""
            score = item[2] if len(item) > 2 else 1.0
            items.append((item[0], text, score))
        elif _looks_like_quad(item):
            items.append((item, "", 1.0))
    return items


def _as_score(value: object) -> float:
    try:
        score = float(value)
    except (TypeError, ValueError):
        return 0.0
    return score if math.isfinite(score) else 0.0


def _lines_from(result, *, with_text: bool) -> list[OcrLine]:
    lines: list[OcrLine] = []
    for box, text, score in _iter_items(result):
        if box is None:
            continue
        try:
            quad = tuple(tuple(float(value) for value in point[:2]) for point in box)
        except (TypeError, ValueError):
            continue
        if len(quad) < 4:
            continue
        try:
            lines.append(OcrLine(quad=quad, text=text if with_text else "", score=_as_score(score)))
        except ValueError:
            continue
    return lines


def _first_text(result) -> tuple[str, float]:
    items = _iter_items(result)
    if not items:
        return "", 0.0
    _box, text, score = items[0]
    return text, _as_score(score)


def _crop(bgr, quad: tuple[tuple[float, float], ...], width: int, height: int):
    xs = [point[0] for point in quad]
    ys = [point[1] for point in quad]
    pad = 2  # 留一点边，避免抗锯齿的笔画被切掉
    x0 = max(0, int(math.floor(min(xs))) - pad)
    y0 = max(0, int(math.floor(min(ys))) - pad)
    x1 = min(width, int(math.ceil(max(xs))) + pad)
    y1 = min(height, int(math.ceil(max(ys))) + pad)
    if x1 - x0 < 2 or y1 - y0 < 2:
        return None
    return bgr[y0:y1, x0:x1].copy()


class _RapidEngine(OcrEngine):
    """把 rapidocr 各版本不同的返回形状统一成 OcrLine。"""

    def __init__(self, engine: object):
        self._engine = engine
        self._call_lock = threading.Lock()

    def detect(self, bgr) -> list[OcrLine]:
        with self._call_lock:
            result = self._engine(bgr, use_det=True, use_cls=False, use_rec=False)
        return _lines_from(result, with_text=False)

    def recognize(self, bgr, lines: list[OcrLine]) -> list[OcrLine]:
        height, width = bgr.shape[:2]
        out: list[OcrLine] = []
        for line in lines:
            crop = _crop(bgr, line.quad, width, height)
            if crop is None:
                out.append(OcrLine(quad=line.quad, text="", score=0.0))
                continue
            try:
                with self._call_lock:
                    result = self._engine(crop, use_det=False, use_cls=False, use_rec=True)
                text, score = _first_text(result)
            except Exception as exc:  # 单行失败不影响整条轨
                log.debug("单行识别失败：%s", exc)
                text, score = "", 0.0
            out.append(OcrLine(quad=line.quad, text=text, score=score if text else 0.0))
        return out
