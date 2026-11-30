# P1b：在音频上找切点

先读 `README.md`、`P1a-sentences.md`。本步新增纯算法模块，不接入流程。

## 改动清单

- [ ] 新增 `app/core/speech_bounds.py`
- [ ] 新增 `tests/speech_audio.py`（测试用合成音频，不是测试文件）
- [ ] 新增 `tests/test_speech_bounds.py`

## 思路（实现前读懂）

- 词级时间戳会偏 50–150 ms，只用来**圈搜索范围**。
- 切点落在句间的**低能量段**里。门限按全片自适应，不写死 dB，因为带货视频有背景音乐。
- 删除段起点：切在停顿开头往后 80 ms（给上一句留一点自然停顿）。终点：切在停顿结尾往前 80 ms。停顿不够 160 ms 时切在中点。
- 找不到停顿（两句贴着说）：取期望位置 ±80 ms 内能量最低点，方法记 `valley`。
- 没有能量包络（没装 numpy、解码失败、全片动态范围不够）：用时间戳中点，方法记 `timestamp`。
- 切点最后吸附到视频帧边界，吸附时尽量不出停顿范围。

## 参考实现 `app/core/speech_bounds.py`

常量、签名、`method` 取值（`silence` / `valley` / `timestamp` / `edge`）不许改。

```python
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


def start_boundary(env: Envelope | None, start: float, prev_end: float | None) -> Boundary:
    """删除段起点。prev_end 是上一句最后一个字的终点。"""
    if prev_end is None and start <= EDGE_SNAP:
        return Boundary(0.0, "edge", 0.0, 0.0)
    anchor = prev_end if prev_end is not None else max(0.0, start - NO_PREV_LOOKBACK)
    lo = max(0.0, min(anchor, start) - SEARCH_PAD)
    hi = start + SEARCH_PAD
    expected = (anchor + start) / 2 if prev_end is not None else max(0.0, start - 0.05)
    return _boundary(env, lo, hi, expected, "start")


def end_boundary(env: Envelope | None, end: float, next_start: float | None, duration: float) -> Boundary:
    """删除段终点。next_start 是下一句第一个字的起点。"""
    if next_start is None and duration - end <= EDGE_SNAP:
        return Boundary(duration, "edge", duration, duration)
    anchor = next_start if next_start is not None else min(duration, end + NO_PREV_LOOKBACK)
    lo = max(0.0, end - SEARCH_PAD)
    hi = min(duration, max(anchor, end) + SEARCH_PAD)
    expected = (end + anchor) / 2 if next_start is not None else min(duration, end + 0.05)
    return _boundary(env, lo, hi, expected, "end")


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
```

## 测试帮助 `tests/speech_audio.py`

```python
def synth_speech(layout: list[tuple[str, float]], *, music: bool = False, sr: int = 16000, seed: int = 0) -> tuple[bytes, list[tuple[float, float]]]:
    """layout 例：[("say", 5), ("gap", 0.15), ("say", 4)]。say 的值是音节数，每个音节 0.18 秒。
    返回 s16le 单声道 PCM 和每句真实起止秒。"""
```

实现要求（照做）：
- 音节：`n = round(0.18 * sr)`，`f0 = 160 + 15 * ((i * 7) % 5)`，`tone = Σ_{h=1..5} sin(2π·f0·h·t)/h`，包络 `0.4 + 0.6·sin(π·t/0.18)`，幅度乘 0.3。句内音节首尾相接，不留空。
- gap：全零。
- music=True：叠加 220、277.2、329.6 Hz 三个正弦之和 / 3 × 10^(-18/20)，再加标准差 10^(-40/20) 的高斯噪声（`np.random.default_rng(seed)`）。
- 最后 `clip(-1, 1)`，乘 32767 转 `<i2`。

## 测试 `tests/test_speech_bounds.py`

没装 numpy 时整个文件 `pytest.importorskip("numpy")`。下面「真值」指 `synth_speech` 返回的起止。layout 统一用 `[("gap", 1.0), ("say", 6), ("gap", G), ("say", 5), ("gap", G2), ("say", 6), ("gap", 1.0)]`，删中间那句。

| 测试名 | 条件 | 断言 |
| --- | --- | --- |
| `test_envelope_threshold_sits_between_music_and_speech` | music=True | `threshold` 不为 None，且高于 gap 区间的中位 dB、低于句中中位 dB |
| `test_envelope_without_dynamics_has_no_threshold` | 只有音乐、没有 say | `threshold is None` |
| `test_boundaries_land_inside_the_gaps` | 参数化 G=G2∈{0.08, 0.15, 0.4}，music∈{False, True} | 起点 `method == "silence"`，且 `真值[0].end ≤ time ≤ 真值[1].start`；终点同理落在第 2、3 句之间 |
| `test_boundaries_survive_shifted_timestamps` | G=G2∈{0.15, 0.4}，传入的时间戳整体 +0.1 和 -0.1 | 同上断言仍成立 |
| `test_long_gap_keeps_a_natural_pause` | G=G2=0.4，music=False | 起点 ≈ `真值[0].end + 0.08`，终点 ≈ `真值[2].start - 0.08`，误差 ≤ 0.015 |
| `test_touching_sentences_use_the_valley` | G=0（不放 gap 项），时间戳准确 | 起点 `method == "valley"`，`abs(time - 真值[1].start) ≤ 0.015` |
| `test_edges_snap_to_the_start_and_end_of_the_video` | 句子从 0.1 开始；句子在 duration-0.1 结束 | `edge`，time 为 0 和 duration |
| `test_missing_envelope_falls_back_to_timestamps` | `env=None` | `timestamp`，time 为两句时间戳中点 |
| `test_snap_prefers_a_frame_inside_the_pause` | Boundary(1.00, silence, 0.95, 1.06)，帧时间 0, 1/30, 2/30… | 返回 30/30 = 1.0 |
| `test_snap_falls_back_to_the_nearest_frame` | Boundary(1.01, valley, 1.005, 1.015)，同上帧 | 返回 1.0 |
