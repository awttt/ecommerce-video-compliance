"""在音频能量上找删除段的切点。时间戳只圈范围，切点落在句间停顿里。"""

from __future__ import annotations

import asyncio
import logging
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from pathlib import Path

from app.core.ffmpeg import FFmpegError, ffmpeg_slot, resolve_bin, spawn_process, thread_args

log = logging.getLogger(__name__)

SAMPLE_RATE = 16000
HOP = 0.005
WIN = 0.020
MIN_RUN = 0.03
SEARCH_PAD = 0.15
EDGE_SNAP = 0.15
KEEP_PAUSE = 0.08
VALLEY_RADIUS = 0.08
MIN_DYNAMIC_DB = 6.0
THRESHOLD_RATIO = 0.35
DISTANCE_WEIGHT = 2.0
NO_PREV_LOOKBACK = 0.6


@dataclass
class Envelope:
    db: object            # numpy 一维数组，每 HOP 秒一个值
    threshold: float | None
    duration: float

    def time_at(self, index: int) -> float:
        return index * HOP + WIN / 2

    def index_at(self, sec: float) -> int:
        return int(round((sec - WIN / 2) / HOP))


@dataclass
class Boundary:
    time: float
    method: str
    lo: float
    hi: float


def envelope_from_pcm(pcm: bytes, sample_rate: int = SAMPLE_RATE) -> Envelope | None:
    try:
        import numpy as np
    except ImportError:
        return None
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float64) / 32768.0
    hop = int(round(HOP * sample_rate))
    win = int(round(WIN * sample_rate))
    if samples.size < win * 4:
        return None
    squares = np.concatenate([[0.0], np.cumsum(samples * samples)])
    starts = np.arange(0, samples.size - win + 1, hop)
    energy = (squares[starts + win] - squares[starts]) / win
    db = 10.0 * np.log10(np.maximum(energy, 0.0) + 1e-12)
    floor = float(np.percentile(db, 10))
    peak = float(np.percentile(db, 90))
    threshold = floor + THRESHOLD_RATIO * (peak - floor) if peak - floor >= MIN_DYNAMIC_DB else None
    return Envelope(db=db, threshold=threshold, duration=samples.size / sample_rate)


async def load_envelope(source: Path) -> Envelope | None:
    """从原视频解出 16 kHz 单声道。压掉 200 Hz 以下和 3.8 kHz 以上，减少背景音乐干扰。"""
    try:
        binary = resolve_bin("ffmpeg")
    except FFmpegError:
        return None
    cmd = [
        binary, "-hide_banner", "-loglevel", "error", "-nostdin", *thread_args(),
        "-i", str(source), "-map", "0:a:0", "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE),
        "-af", "highpass=f=200,lowpass=f=3800", "-f", "s16le", *thread_args(), "-",
    ]
    try:
        async with ffmpeg_slot():
            proc = await spawn_process(*cmd, stdout=asyncio.subprocess.PIPE)
            pcm, _ = await proc.communicate()
    except OSError:
        log.warning("剪辑前解音频失败，改用时间戳")
        return None
    if proc.returncode != 0 or not pcm:
        return None
    return await asyncio.to_thread(envelope_from_pcm, pcm)


def _runs(env: Envelope, lo: float, hi: float) -> list[tuple[float, float]]:
    first = max(0, env.index_at(lo))
    last = min(len(env.db) - 1, env.index_at(hi))
    runs: list[tuple[float, float]] = []
    begin: int | None = None
    for index in range(first, last + 2):
        quiet = index <= last and env.db[index] < env.threshold
        if quiet and begin is None:
            begin = index
        elif not quiet and begin is not None:
            start = env.time_at(begin) - HOP / 2
            stop = env.time_at(index - 1) + HOP / 2
            if stop - start >= MIN_RUN:
                runs.append((start, stop))
            begin = None
    return runs


def _valley(env: Envelope, lo: float, hi: float) -> float | None:
    import numpy as np

    first = max(0, env.index_at(lo))
    last = min(len(env.db) - 1, env.index_at(hi))
    if last - first < 2:
        return None
    window = np.asarray(env.db[first : last + 1])
    smooth = np.convolve(window, np.ones(5) / 5, mode="same")
    return env.time_at(first + int(np.argmin(smooth)))


def _boundary(env: Envelope | None, lo: float, hi: float, expected: float, side: str) -> Boundary:
    if env is None or env.threshold is None or hi - lo < MIN_RUN:
        return Boundary(expected, "timestamp", expected - 0.02, expected + 0.02)
    runs = _runs(env, lo, hi)
    if runs:
        def score(run: tuple[float, float]) -> float:
            start, stop = run
            distance = 0.0 if start <= expected <= stop else min(abs(expected - start), abs(expected - stop))
            return (stop - start) - DISTANCE_WEIGHT * distance

        start, stop = max(runs, key=score)
        keep = min(KEEP_PAUSE, (stop - start) / 2)
        time = start + keep if side == "start" else stop - keep
        return Boundary(time, "silence", start + 0.005, stop - 0.005)
    valley = _valley(env, max(lo, expected - VALLEY_RADIUS), min(hi, expected + VALLEY_RADIUS))
    if valley is None:
        valley = _valley(env, lo, hi)
    if valley is None:
        return Boundary(expected, "timestamp", expected - 0.02, expected + 0.02)
    return Boundary(valley, "valley", valley - 0.01, valley + 0.01)


_BOUNDARY_GUARD = 0.005  # 切点至少离上/下一句词边界这么远


def start_boundary(env: Envelope | None, start: float, prev_end: float | None) -> Boundary:
    """删除段起点。prev_end 是上一句最后一个字的终点。"""
    if prev_end is None and start <= EDGE_SNAP:
        return Boundary(0.0, "edge", 0.0, 0.0)
    anchor = prev_end if prev_end is not None else max(0.0, start - NO_PREV_LOOKBACK)
    lo = max(0.0, min(anchor, start) - SEARCH_PAD)
    hi = start + SEARCH_PAD
    # 切点不能吃掉上一句的末字
    if prev_end is not None:
        lo = max(lo, prev_end + _BOUNDARY_GUARD)
    expected = (anchor + start) / 2 if prev_end is not None else max(0.0, start - 0.05)
    expected = max(expected, lo)
    b = _boundary(env, lo, hi, expected, "start")
    if b.time < lo:
        b.time = lo
        b.method = "timestamp" if b.method == "silence" and b.time == expected else b.method
    if b.lo < lo:
        b.lo = lo
    return b


def end_boundary(env: Envelope | None, end: float, next_start: float | None, duration: float) -> Boundary:
    """删除段终点。next_start 是下一句第一个字的起点。"""
    if next_start is None and duration - end <= EDGE_SNAP:
        return Boundary(duration, "edge", duration, duration)
    anchor = next_start if next_start is not None else min(duration, end + NO_PREV_LOOKBACK)
    lo = max(0.0, end - SEARCH_PAD)
    hi = min(duration, max(anchor, end) + SEARCH_PAD)
    # 切点不能切进下一句的第一个字
    if next_start is not None:
        hi = min(hi, next_start - _BOUNDARY_GUARD)
    expected = (end + anchor) / 2 if next_start is not None else min(duration, end + 0.05)
    expected = min(expected, hi)
    b = _boundary(env, lo, hi, expected, "end")
    if b.time > hi:
        b.time = hi
    if b.hi > hi:
        b.hi = hi
    return b


def snap_to_frame(boundary: Boundary, frame_times: list[float]) -> float:
    """吸附到帧起点。优先选落在 [lo, hi] 里的帧，没有就取最近的。"""
    if boundary.method == "edge" or not frame_times:
        return boundary.time
    inside = frame_times[bisect_left(frame_times, boundary.lo) : bisect_right(frame_times, boundary.hi)]
    if inside:
        return min(inside, key=lambda sec: abs(sec - boundary.time))
    at = bisect_left(frame_times, boundary.time)
    near = frame_times[max(0, at - 1) : at + 1]
    return min(near, key=lambda sec: abs(sec - boundary.time))
