"""整片文字索引：流式解码、逐帧检测、串轨、识别和缓存。

一次扫描把整片的文字位置串成轨，供遮挡使用。逐帧只跑 det，
每条轨保留少量裁剪区域，进程结束后再识别，避免二次解码和整帧驻留。
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
import math
import re
import unicodedata
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

from app import paths
from app.core import ocr
from app.core.bbox import center_distance, iou
from app.core.ffmpeg import (
    VideoProbe,
    decode_bytes,
    ffmpeg_slot,
    resolve_bin,
    spawn_process,
    thread_args,
    vfr_args,
)
from app.core.ocr import OcrEngine, OcrLine

log = logging.getLogger(__name__)

SCAN_LONG_EDGE = 960
COAST_SEC = 0.4
MATCH_IOU = 0.15
MAX_CENTER_DIST = 0.12
MAX_SIZE_RATIO = 1.8
MAX_SAMPLES = 5
SAMPLE_STRIDE_SEC = 0.5
CACHE_VERSION = 1
_PTS_TIME = re.compile(r"pts_time:([0-9]+\.[0-9]+)")


@dataclass(frozen=True)
class TextFrame:
    """某一时刻的文字框，坐标是相对显示后整帧的 0–1 小数。"""

    t: float
    box: tuple[float, float, float, float]
    score: float


@dataclass(frozen=True)
class TextTrack:
    """同一处文字的一条轨。文本在识别后由多数票定。"""

    text: str
    score: float
    frames: list[TextFrame]


def normalize_text(value: str) -> str:
    """全角转半角、转小写、去掉空白和标点。"""
    text = unicodedata.normalize("NFKC", str(value or "")).lower()
    return "".join(
        char
        for char in text
        if not char.isspace() and not unicodedata.category(char).startswith("P")
    )


def text_similarity(left: str, right: str) -> float:
    """两段文字规范化之后有多像，0 到 1。"""
    first, second = normalize_text(left), normalize_text(right)
    if not first or not second:
        return 0.0
    if first == second:
        return 1.0
    return SequenceMatcher(None, first, second).ratio()


def scan_size(probe: VideoProbe) -> tuple[int, int]:
    """扫描用的宽高：长边不超过 960，不放大，宽高取偶数。"""
    width, height = int(probe.display_width), int(probe.display_height)
    if width < 2 or height < 2:
        return (0, 0)
    long_edge = max(width, height)
    if long_edge > SCAN_LONG_EDGE:
        scale = SCAN_LONG_EDGE / float(long_edge)
        width, height = width * scale, height * scale
    return (_even(width), _even(height))


def _even(value: float) -> int:
    return max(2, int(round(value)) // 2 * 2)


async def build_index(
    video: Path,
    probe: VideoProbe,
    *,
    fps: float = 8.0,
    progress: Callable[[int, int], None] | None = None,
    engine: OcrEngine | None = None,
) -> list[TextTrack]:
    """扫一遍整片，返回文字轨。没有引擎或出错时返回空列表，不抛异常。"""
    try:
        if engine is None:
            engine = await asyncio.to_thread(ocr.get_engine)
        if engine is None:
            return []
        return await _scan(Path(video), probe, fps=float(fps), progress=progress, engine=engine)
    except Exception as exc:
        log.warning("本地读字失败：%s", exc)
        return []


async def _scan(
    video: Path,
    probe: VideoProbe,
    *,
    fps: float,
    progress: Callable[[int, int], None] | None,
    engine: OcrEngine,
) -> list[TextTrack]:
    width, height = scan_size(probe)
    if width < 2 or height < 2 or fps <= 0:
        return []
    total = max(0, math.ceil(probe.duration * fps)) if probe.duration > 0 else 0
    builders: list[_Builder] = []
    times: list[float] = []
    done = 0
    async for moment, frame in _iter_frames(video, width, height, fps, times):
        lines = await asyncio.to_thread(engine.detect, frame)
        detections = _detections(lines, width, height)
        _assign(builders, detections, moment, fps, frame)
        done += 1
        if progress is not None:
            progress(done, total)
    return await _finish(builders, engine)


async def _iter_frames(
    video: Path,
    width: int,
    height: int,
    fps: float,
    times: list[float],
) -> AsyncIterator[tuple[float, object]]:
    """按原始顺序逐帧吐 BGR 整帧。时间戳从 showinfo 读，读不齐就用帧率推算。"""
    import numpy as np

    frame_bytes = width * height * 3
    vf = f"fps={fps},scale={width}:{height}:flags=bilinear,showinfo"
    cmd = [
        resolve_bin("ffmpeg"),
        "-hide_banner",
        "-loglevel",
        "info",
        "-nostdin",
        *thread_args(),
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
        "-pix_fmt",
        "bgr24",
        *thread_args(),
        "pipe:1",
    ]
    async with ffmpeg_slot():
        proc = await spawn_process(*cmd)
        assert proc.stdout is not None
        assert proc.stderr is not None

        async def read_stderr() -> None:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                for match in _PTS_TIME.finditer(decode_bytes(line)):
                    try:
                        times.append(float(match.group(1)))
                    except ValueError:
                        continue

        reader = asyncio.create_task(read_stderr())
        index = 0
        try:
            while True:
                chunk = await _read_exact(proc.stdout, frame_bytes)
                if len(chunk) != frame_bytes:
                    break
                moment = times[index] if index < len(times) else index / fps
                yield moment, np.frombuffer(chunk, dtype=np.uint8).reshape(height, width, 3)
                index += 1
        finally:
            if proc.returncode is None:
                proc.kill()
                try:
                    await proc.wait()
                except ProcessLookupError:
                    pass
            await reader


async def _read_exact(stream: asyncio.StreamReader, size: int) -> bytes:
    chunks: list[bytes] = []
    got = 0
    while got < size:
        try:
            piece = await asyncio.wait_for(stream.read(size - got), timeout=0.5)
        except TimeoutError:
            continue
        if not piece:
            break
        chunks.append(piece)
        got += len(piece)
    return b"".join(chunks)


def _clamp01(value: float) -> float:
    return min(1.0, max(0.0, float(value)))


def _detections(lines: list[OcrLine], width: int, height: int) -> list[dict]:
    """把四边形的外接矩形换算成 0–1 的 (x, y, w, h)。"""
    found: list[dict] = []
    for line in lines:
        xs = [point[0] for point in line.quad]
        ys = [point[1] for point in line.quad]
        x = _clamp01(min(xs) / width)
        y = _clamp01(min(ys) / height)
        w = _clamp01(max(xs) / width) - x
        h = _clamp01(max(ys) / height) - y
        if w <= 0 or h <= 0:
            continue
        found.append({"x": x, "y": y, "w": w, "h": h, "score": float(line.score)})
    return found


def _box_tuple(box: dict) -> tuple[float, float, float, float]:
    return (box["x"], box["y"], box["w"], box["h"])


def _size_ratio(left: dict, right: dict) -> float:
    ratios = [
        max(left[key], right[key]) / max(min(left[key], right[key]), 1e-6)
        for key in ("w", "h")
    ]
    return max(ratios)


def _match_quality(predicted: dict, detection: dict) -> float | None:
    overlap = iou(predicted, detection)
    if overlap >= MATCH_IOU:
        return 1.0 + overlap
    distance = center_distance(predicted, detection)
    if distance <= MAX_CENTER_DIST and _size_ratio(predicted, detection) <= MAX_SIZE_RATIO:
        return 0.5 * (1.0 - distance / MAX_CENTER_DIST)
    return None


class _Builder:
    """一条还在生长的几何轨：逐帧框、匀速模型和少量采样裁剪。"""

    def __init__(self, moment: float, detection: dict, fps: float, frame) -> None:
        self.box = _box_tuple(detection)
        self.last_t = moment
        self.vx = 0.0
        self.vy = 0.0
        self.frames: list[TextFrame] = []
        self.samples: list[tuple[float, object]] = []
        self.stride = max(1.0 / max(fps, 1e-6), SAMPLE_STRIDE_SEC)
        self.next_sample = moment
        self._record(moment, detection, frame)

    def active(self, moment: float) -> bool:
        return moment - self.last_t <= COAST_SEC

    def predict(self, moment: float) -> dict:
        dt = max(0.0, moment - self.last_t)
        return {
            "x": _clamp01(self.box[0] + self.vx * dt),
            "y": _clamp01(self.box[1] + self.vy * dt),
            "w": self.box[2],
            "h": self.box[3],
        }

    def push(self, moment: float, detection: dict, fps: float, frame) -> None:
        dt = max(moment - self.last_t, 1.0 / max(fps, 1e-6))
        old_x = self.box[0] + self.box[2] / 2
        old_y = self.box[1] + self.box[3] / 2
        new_x = detection["x"] + detection["w"] / 2
        new_y = detection["y"] + detection["h"] / 2
        self.vx += 0.5 * ((new_x - old_x) / dt - self.vx)
        self.vy += 0.5 * ((new_y - old_y) / dt - self.vy)
        self.box = _box_tuple(detection)
        self.last_t = moment
        self._record(moment, detection, frame)

    def _record(self, moment: float, detection: dict, frame) -> None:
        self.frames.append(TextFrame(t=moment, box=_box_tuple(detection), score=float(detection["score"])))
        if moment + 1e-6 < self.next_sample:
            return
        crop = _crop(frame, detection)
        if crop is not None:
            self.samples.append((moment, crop))
        self.next_sample = moment + self.stride
        # 轨太长时保留首帧，其余隔一丢弃，保证内存恒定又覆盖首中尾
        while len(self.samples) > MAX_SAMPLES:
            self.samples = [self.samples[0]] + self.samples[2::2]
            self.stride *= 2
            self.next_sample = moment + self.stride


def _crop(frame, detection: dict):
    height, width = frame.shape[:2]
    pad = 2
    x0 = max(0, int(math.floor(detection["x"] * width)) - pad)
    y0 = max(0, int(math.floor(detection["y"] * height)) - pad)
    x1 = min(width, int(math.ceil((detection["x"] + detection["w"]) * width)) + pad)
    y1 = min(height, int(math.ceil((detection["y"] + detection["h"]) * height)) + pad)
    if x1 - x0 < 2 or y1 - y0 < 2:
        return None
    crop = frame[y0:y1, x0:x1]
    return crop.copy() if crop.size else None


def _assign(builders: list[_Builder], detections: list[dict], moment: float, fps: float, frame) -> None:
    active = [builder for builder in builders if builder.active(moment)]
    candidates: list[tuple[float, int, int]] = []
    for builder_index, builder in enumerate(active):
        predicted = builder.predict(moment)
        for detection_index, detection in enumerate(detections):
            quality = _match_quality(predicted, detection)
            if quality is not None:
                candidates.append((quality, builder_index, detection_index))
    candidates.sort(key=lambda item: item[0], reverse=True)
    used_builders: set[int] = set()
    used_detections: set[int] = set()
    for _quality, builder_index, detection_index in candidates:
        if builder_index in used_builders or detection_index in used_detections:
            continue
        used_builders.add(builder_index)
        used_detections.add(detection_index)
        active[builder_index].push(moment, detections[detection_index], fps, frame)
    for detection_index, detection in enumerate(detections):
        if detection_index in used_detections:
            continue
        builders.append(_Builder(moment, detection, fps, frame))


async def _finish(builders: list[_Builder], engine: OcrEngine) -> list[TextTrack]:
    if not builders:
        return []
    samples = await asyncio.to_thread(_recognize_samples, engine, builders)
    tracks: list[TextTrack] = []
    for builder, found in zip(builders, samples):
        tracks.extend(_split_track(builder, found))
    tracks.sort(key=lambda track: (track.frames[0].t, track.frames[0].box[0]) if track.frames else (0.0, 0.0))
    return tracks


def _recognize_samples(
    engine: OcrEngine, builders: list[_Builder]
) -> list[list[tuple[float, str, float]]]:
    """对每条轨的采样裁剪跑识别。CPU 计算，调用方放到线程里。"""
    results: list[list[tuple[float, str, float]]] = []
    for builder in builders:
        items: list[tuple[float, str, float]] = []
        for moment, crop in builder.samples:
            height, width = crop.shape[:2]
            line = OcrLine(
                quad=((0.0, 0.0), (float(width), 0.0), (float(width), float(height)), (0.0, float(height))),
                text="",
                score=1.0,
            )
            try:
                lines = engine.recognize(crop, [line])
                text = lines[0].text if lines else ""
                score = lines[0].score if lines else 0.0
            except Exception as exc:
                log.debug("采样识别失败：%s", exc)
                text, score = "", 0.0
            items.append((moment, str(text or ""), float(score)))
        results.append(items)
    return results


def _fill_texts(items: list[tuple[float, str, float]]) -> list[tuple[float, str, str, float]]:
    """规范化后的空文本沿用相邻的已知采样。"""
    filled: list[tuple[float, str, str, float]] = []
    last = ""
    for moment, text, score in items:
        normalized = normalize_text(text)
        if normalized:
            last = normalized
        filled.append((moment, normalized, text, score))
    first_known = next((item[1] for item in filled if item[1]), "")
    return [(moment, normalized or first_known, text, score) for moment, normalized, text, score in filled]


def _runs(items: list[tuple[float, str, str, float]]) -> list[tuple[int, int, str]]:
    runs: list[tuple[int, int, str]] = []
    if not items:
        return runs
    start = 0
    for index in range(1, len(items) + 1):
        if index == len(items) or items[index][1] != items[start][1]:
            runs.append((start, index - 1, items[start][1]))
            start = index
    return runs


def _track_score(frames: list[TextFrame], scores: list[float]) -> float:
    if not frames:
        return 0.0
    detected = sum(frame.score for frame in frames) / len(frames)
    known = [score for score in scores if score > 0]
    if not known:
        return detected
    return (detected + sum(known) / len(known)) / 2


def _split_track(builder: _Builder, samples: list[tuple[float, str, float]]) -> list[TextTrack]:
    """同一位置换了字就拆成两条轨，避免把旧文字的框套到新文字上。"""
    if not builder.frames:
        return []
    items = _fill_texts(samples)
    runs = _runs(items)
    if not runs:
        return [TextTrack(text="", score=_track_score(builder.frames, []), frames=list(builder.frames))]
    tracks: list[TextTrack] = []
    for index, (first, last, _norm) in enumerate(runs):
        lower = None if index == 0 else (items[runs[index - 1][1]][0] + items[first][0]) / 2
        upper = None if index == len(runs) - 1 else (items[last][0] + items[runs[index + 1][0]][0]) / 2
        frames = [
            frame
            for frame in builder.frames
            if (lower is None or frame.t >= lower - 1e-6) and (upper is None or frame.t < upper - 1e-6)
        ]
        if not frames:
            continue
        raw = [items[position][2] for position in range(first, last + 1) if items[position][2]]
        text = _majority(raw)
        scores = [items[position][3] for position in range(first, last + 1)]
        tracks.append(TextTrack(text=text, score=_track_score(frames, scores), frames=frames))
    return tracks


def _majority(values: list[str]) -> str:
    if not values:
        return ""
    counts: dict[str, int] = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    return max(counts.items(), key=lambda item: item[1])[0]


def cache_path(job_id: str) -> Path:
    return paths.data_dir() / "text_index" / f"{job_id}.json.gz"


def index_key(video: Path | str, fps: float) -> str:
    """源文件大小和修改时间、扫描帧率、模型版本一起决定缓存是否还能用。"""
    path = Path(video)
    parts = [str(path.resolve())]
    try:
        stat = path.stat()
        parts.extend([str(stat.st_size), str(stat.st_mtime_ns)])
    except OSError:
        parts.append("?")
    parts.append(f"{float(fps):.3f}")
    parts.append(ocr.model_signature())
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()


def save_index(job_id: str, tracks: list[TextTrack], *, key: str) -> None:
    payload = {
        "version": CACHE_VERSION,
        "key": key,
        "tracks": [
            {
                "text": track.text,
                "score": track.score,
                "frames": [[frame.t, list(frame.box), frame.score] for frame in track.frames],
            }
            for track in tracks
        ],
    }
    path = cache_path(job_id)
    temporary = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(temporary, "wt", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        temporary.replace(path)
    except OSError as exc:
        log.warning("文字索引写入失败：%s", exc)
        temporary.unlink(missing_ok=True)


def load_index(job_id: str, *, key: str) -> list[TextTrack] | None:
    """读缓存。文件不在、解析失败、键或结构对不上都返回 None。"""
    path = cache_path(job_id)
    if not path.is_file():
        return None
    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("version") != CACHE_VERSION or payload.get("key") != key:
        return None
    raw_tracks = payload.get("tracks")
    if not isinstance(raw_tracks, list):
        return None
    tracks: list[TextTrack] = []
    for item in raw_tracks:
        track = _track_from_json(item)
        if track is None:
            return None
        tracks.append(track)
    return tracks


def _track_from_json(item: object) -> TextTrack | None:
    if not isinstance(item, dict):
        return None
    text = item.get("text")
    score = item.get("score")
    frames = item.get("frames")
    if not isinstance(text, str) or not isinstance(score, (int, float)) or not isinstance(frames, list):
        return None
    parsed: list[TextFrame] = []
    for frame in frames:
        if not isinstance(frame, (list, tuple)) or len(frame) != 3:
            return None
        moment, box, value = frame
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            return None
        try:
            numbers = [float(entry) for entry in box]
            moment_f = float(moment)
            score_f = float(value)
        except (TypeError, ValueError):
            return None
        if not all(math.isfinite(entry) for entry in [*numbers, moment_f, score_f]):
            return None
        parsed.append(TextFrame(t=moment_f, box=(numbers[0], numbers[1], numbers[2], numbers[3]), score=score_f))
    return TextTrack(text=text, score=float(score), frames=parsed)
