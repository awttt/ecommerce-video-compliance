"""文本索引：流式扫描、串轨、按文本切分和缓存。全部离线，用假引擎。"""

from __future__ import annotations

import math
import subprocess
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
cv2 = pytest.importorskip("cv2")

from app import paths
from app.core import ocr
from app.core.ffmpeg import probe_video, resolve_bin
from app.core.ocr import OcrEngine, OcrLine
from app.core.text_index import (
    TextFrame,
    TextTrack,
    build_index,
    index_key,
    load_index,
    normalize_text,
    save_index,
    text_similarity,
)
from tests.media import ffmpeg_bin, has_encoder

if ffmpeg_bin() is None:
    pytest.skip("没有 ffmpeg", allow_module_level=True)
if not has_encoder("libx264"):
    pytest.skip("没有 libx264", allow_module_level=True)

SIZE = (640, 360)
SRC_FPS = 24
SCAN_FPS = 8.0
RED = (0, 0, 220)
BLUE = (220, 0, 0)
BOX = (200, 120, 340, 200)


class ColorEngine(OcrEngine):
    """按已知颜色找文字块，识别时把裁剪区的中位色映射回文字。"""

    def __init__(self, table: list[tuple[tuple[int, int, int], str]]):
        self.table = table
        self.detect_calls = 0

    def detect(self, bgr):
        self.detect_calls += 1
        found: list[OcrLine] = []
        image = bgr.astype(np.int16)
        for color, _text in self.table:
            delta = np.abs(image - np.array(color, dtype=np.int16))
            mask = np.all(delta <= 40, axis=2).astype(np.uint8)
            count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(mask, connectivity=8)
            for index in range(1, count):
                x, y, w, h, area = (int(v) for v in stats[index])
                if area < 400 or w < 8 or h < 8:
                    continue
                found.append(
                    OcrLine(
                        quad=((x, y), (x + w, y), (x + w, y + h), (x, y + h)),
                        text="",
                        score=0.95,
                    )
                )
        return found

    def recognize(self, bgr, lines):
        mean = np.median(bgr.reshape(-1, 3), axis=0)
        best_text, best_dist = "", float("inf")
        for color, text in self.table:
            dist = float(np.linalg.norm(mean - np.array(color, dtype=np.float64)))
            if dist < best_dist:
                best_text, best_dist = text, dist
        return [OcrLine(quad=line.quad, text=best_text, score=0.9) for line in lines]


def _draw(frame, box: tuple[int, int, int, int], color: tuple[int, int, int], glyph: str) -> None:
    x0, y0, x1, y1 = box
    cv2.rectangle(frame, (x0, y0), (x1, y1), color, -1)
    cv2.putText(
        frame,
        glyph,
        (x0 + 12, y1 - 14),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.1,
        (255, 255, 255),
        3,
        cv2.LINE_AA,
    )


def _make_video(path: Path, painter, seconds: float = 3.0) -> None:
    """painter(秒) 返回 [(框, 颜色, 字符)]。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    count = int(round(seconds * SRC_FPS))
    blobs: list[bytes] = []
    for index in range(count):
        frame = np.full((SIZE[1], SIZE[0], 3), 60, dtype=np.uint8)
        for box, color, glyph in painter(index / SRC_FPS):
            _draw(frame, box, color, glyph)
        blobs.append(frame.tobytes())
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
            str(SRC_FPS),
            "-i",
            "-",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-g",
            str(SRC_FPS),
            "-an",
            str(path),
        ],
        input=b"".join(blobs),
        check=True,
    )


def _static(_t: float):
    return [(BOX, RED, "A")]


def _moving(t: float):
    x = int(round(120 + t * 120))
    return [((x, 130, x + 120, 200), RED, "A")]


def _changing(t: float):
    return [(BOX, RED if t < 1.5 else BLUE, "A" if t < 1.5 else "B")]


def _twice(_t: float):
    return [((80, 100, 200, 180), RED, "A"), ((400, 180, 520, 260), RED, "A")]


async def test_static_text_is_one_track(tmp_path):
    video = tmp_path / "static.mp4"
    _make_video(video, _static)
    probe = await probe_video(video)
    engine = ColorEngine([(RED, "A")])
    seen: list[tuple[int, int]] = []
    tracks = await build_index(
        video, probe, fps=SCAN_FPS, progress=lambda done, total: seen.append((done, total)), engine=engine
    )
    total = math.ceil(probe.duration * SCAN_FPS)
    assert tracks, "应该至少有一条轨"
    assert len(tracks) == 1
    track = tracks[0]
    assert track.text == "A"
    assert len(track.frames) == total
    assert seen[-1][0] == total
    assert all(total == item[1] for item in seen)
    xs = {round(frame.box[0], 2) for frame in track.frames}
    assert len(xs) == 1


async def test_moving_text_is_one_track(tmp_path):
    video = tmp_path / "moving.mp4"
    _make_video(video, _moving)
    probe = await probe_video(video)
    tracks = await build_index(video, probe, fps=SCAN_FPS, engine=ColorEngine([(RED, "A")]))
    assert len(tracks) == 1
    track = tracks[0]
    assert track.text == "A"
    first, last = track.frames[0].box[0], track.frames[-1].box[0]
    assert last > first
    middle = track.frames[len(track.frames) // 2].box[0]
    assert first < middle < last


async def test_text_change_splits_track(tmp_path):
    video = tmp_path / "change.mp4"
    _make_video(video, _changing)
    probe = await probe_video(video)
    tracks = await build_index(video, probe, fps=SCAN_FPS, engine=ColorEngine([(RED, "A"), (BLUE, "B")]))
    assert len(tracks) == 2
    ordered = sorted(tracks, key=lambda item: item.frames[0].t)
    assert [track.text for track in ordered] == ["A", "B"]
    assert ordered[0].frames[-1].t < ordered[1].frames[0].t


async def test_same_text_in_two_places_is_two_tracks(tmp_path):
    video = tmp_path / "twice.mp4"
    _make_video(video, _twice)
    probe = await probe_video(video)
    tracks = await build_index(video, probe, fps=SCAN_FPS, engine=ColorEngine([(RED, "A")]))
    assert len(tracks) == 2
    assert {track.text for track in tracks} == {"A"}
    lefts = sorted(track.frames[0].box[0] for track in tracks)
    assert lefts[1] - lefts[0] > 0.2


async def test_no_engine_returns_empty(tmp_path, monkeypatch):
    video = tmp_path / "none.mp4"
    _make_video(video, _static, seconds=1.0)
    probe = await probe_video(video)
    monkeypatch.setattr(ocr, "get_engine", lambda: None)
    assert await build_index(video, probe) == []


def test_cache_round_trip_and_key(tmp_path):
    video = tmp_path / "cache.mp4"
    video.write_bytes(b"not a real video")
    job_id = "a" * 32
    key = index_key(video, 8.0)
    tracks = [
        TextTrack(
            text="99.9",
            score=0.9,
            frames=[
                TextFrame(t=0.0, box=(0.1, 0.2, 0.3, 0.4), score=0.8),
                TextFrame(t=0.25, box=(0.1, 0.2, 0.3, 0.4), score=0.85),
            ],
        )
    ]
    save_index(job_id, tracks, key=key)
    path = paths.data_dir() / "text_index" / f"{job_id}.json.gz"
    assert path.is_file()
    assert load_index(job_id, key=key) == tracks
    assert load_index(job_id, key=index_key(video, 9.0)) is None
    assert load_index("b" * 32, key=key) is None


def test_index_key_follows_source_and_model(tmp_path, monkeypatch):
    video = tmp_path / "key.mp4"
    video.write_bytes(b"x" * 10)
    monkeypatch.setattr(ocr, "model_signature", lambda: "model-1")
    base = index_key(video, 8.0)
    assert index_key(video, 8.0) == base
    assert index_key(video, 9.0) != base
    monkeypatch.setattr(ocr, "model_signature", lambda: "model-2")
    assert index_key(video, 8.0) != base
    video.write_bytes(b"x" * 20)
    assert index_key(video, 8.0) != base


def test_normalize_and_similarity():
    assert normalize_text(" ９９.９元 ") == "999元"
    assert normalize_text("ＡＢＣ") == "abc"
    assert text_similarity("99", "99.") == 1.0
    assert text_similarity("99", "129") < 0.5
    assert text_similarity("", "a") == 0.0
    assert text_similarity("", "") == 0.0
