"""遮挡轨迹：收紧、跟踪和压成分段。"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")

from app.core.ffmpeg import VideoProbe, probe_frame_times, probe_video
from app.core.mask_track import (
    EDGE_FRAMES,
    PAD_MIN_PX,
    PAD_RATIO,
    MaskTrack,
    build_track,
    compress,
    compress_within_limit,
    model_only_track,
    refine_box,
)
from app.schemas import Finding
from tests.mask_video import FPS, SIZE, make_text_video, model_samples, render_frame
from tests.media import has_encoder

VISIBLE = 0.25


def _finding(boxes) -> Finding:
    return Finding(
        time_range="00:00-00:01",
        category="价格",
        source="画面",
        text="99.9",
        position="画面中",
        confidence="确定",
        reason="看见价格",
        start_sec=0,
        end_sec=1,
        boxes=boxes,
    )


def _encoder_or_skip() -> None:
    if not has_encoder("libx264"):
        pytest.skip("没有 libx264")


def _contains(outer: tuple[int, int, int, int], inner: tuple[int, int, int, int]) -> bool:
    return outer[0] <= inner[0] and outer[1] <= inner[1] and outer[2] >= inner[2] and outer[3] >= inner[3]


def _padded(box: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    x, y, w, h = box
    pad_x = max(PAD_RATIO * w, PAD_MIN_PX)
    pad_y = max(PAD_RATIO * h, PAD_MIN_PX)
    return (
        math.floor(x - pad_x),
        math.floor(y - pad_y),
        math.ceil(x + w + pad_x),
        math.ceil(y + h + pad_y),
    )


def _piece_pixels(piece, width: int, height: int) -> tuple[int, int, int, int]:
    return (
        math.floor(piece.x * width),
        math.floor(piece.y * height),
        math.ceil((piece.x + piece.w) * width),
        math.ceil((piece.y + piece.h) * height),
    )


def _covers(track: MaskTrack, moment: float) -> bool:
    return any(piece.start_sec - 1e-4 <= moment < piece.end_sec - 1e-6 for piece in track.pieces)


def _assert_covers(track: MaskTrack, truth, frame_times: list[float]) -> None:
    width, height = SIZE
    for index, (box, opacity) in enumerate(truth):
        if box is None or opacity < VISIBLE or index >= len(frame_times):
            continue
        moment = frame_times[index]
        owners = [piece for piece in track.pieces if piece.start_sec - 1e-4 <= moment < piece.end_sec - 1e-6]
        assert owners, f"第 {index} 帧没有遮挡"
        assert any(_contains(_piece_pixels(piece, width, height), box) for piece in owners)


def _nearest_index(frame_times: list[float], moment: float) -> int:
    return min(range(len(frame_times)), key=lambda index: abs(frame_times[index] - moment))


async def _tracked(tmp_path: Path, kind: str, **sample):
    _encoder_or_skip()
    path = tmp_path / f"{kind}.mp4"
    truth = make_text_video(path, kind)
    probe = await probe_video(path)
    frame_times = await probe_frame_times(path, probe.start_time)
    margin = sample.pop("margin_sec", 0.0)
    boxes = model_samples(truth, **sample)
    track = await build_track(
        path,
        _finding(boxes),
        probe=probe,
        frame_times=frame_times,
        sample_fps=sample.get("fps", 1.0),
        margin_sec=margin,
    )
    assert track is not None
    return track, truth, frame_times, probe, boxes


def test_refine_box_tightens_a_shifted_model_box():
    image, truth, opacity = render_frame(90, "static")
    assert truth is not None and opacity == 1
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    x0, y0, x1, y1 = truth
    width = x1 - x0
    height = y1 - y0
    truth_area = width * height
    shifts = (
        (int(round(0.08 * SIZE[0])), 0),
        (-int(round(0.08 * SIZE[0])), 0),
        (20, 12),
    )
    for dx, dy in shifts:
        model = (x0 + dx, y0 + dy, width, height)
        refined, ok = refine_box(gray, model)
        assert ok
        assert _contains(_padded(refined), truth)
        assert 0.8 * truth_area <= refined[2] * refined[3] <= 2 * truth_area


def test_refine_box_gives_up_on_a_flat_image():
    gray = np.full((SIZE[1], SIZE[0]), 128, dtype=np.uint8)
    box = (100, 100, 80, 40)
    refined, ok = refine_box(gray, box)
    assert ok is False
    assert refined == box


def test_compress_keeps_still_frames_in_one_piece():
    box = (5, 5, 15, 12)
    frames = [(index, box) for index in range(10)]
    assert len(compress(frames, 3)) == 1


def test_compress_splits_on_a_jump():
    still = (0, 0, 10, 10)
    jumped = (10, 0, 20, 10)
    frames = [(index, still if index < 5 else jumped) for index in range(10)]
    assert len(compress(frames, 3)) == 2


def test_compress_union_covers_jitter():
    base = (100, 80, 160, 120)
    offsets = [0, 2, -2, 1, -1, 2, 0, -2, 1, 0]
    frames = [
        (index, (base[0] + off, base[1] + off, base[2] + off, base[3] + off))
        for index, off in enumerate(offsets)
    ]
    pieces = compress(frames, 3)
    assert len(pieces) == 1
    union = pieces[0][2]
    assert all(_contains(union, box) for _, box in frames)


def test_compress_stays_under_the_piece_limit():
    frames = [(index, (index, 10, index + 20, 30)) for index in range(1000)]
    pieces = compress_within_limit(frames)
    assert len(pieces) <= 300
    for index, box in frames:
        owner = next(piece for piece in pieces if piece[0] <= index <= piece[1])
        assert _contains(owner[2], box)


async def test_track_covers_static_text_on_every_frame(tmp_path):
    track, truth, frame_times, _probe, _boxes = await _tracked(tmp_path, "static", fps=1.0, shifted=1)
    assert track.method == "tracked"
    _assert_covers(track, truth, frame_times)


async def test_track_is_tight_in_time(tmp_path):
    track, _truth, frame_times, _probe, _boxes = await _tracked(tmp_path, "static", fps=1.0, shifted=1)
    start = _nearest_index(frame_times, track.pieces[0].start_sec)
    end = _nearest_index(frame_times, track.pieces[-1].end_sec)
    assert start >= 60 - EDGE_FRAMES - 1
    assert end <= 150 + EDGE_FRAMES + 1


async def test_track_covers_fading_text(tmp_path):
    track, truth, frame_times, _probe, _boxes = await _tracked(tmp_path, "fade", fps=1.0, shifted=1)
    _assert_covers(track, truth, frame_times)


async def test_track_follows_moving_text(tmp_path):
    track, truth, frame_times, probe, _boxes = await _tracked(tmp_path, "move", fps=1.0, shifted=1)
    _assert_covers(track, truth, frame_times)
    truth_area = max(
        (box[2] - box[0]) * (box[3] - box[1])
        for box, opacity in truth
        if box is not None and opacity >= VISIBLE
    )
    widest = max(piece.w * probe.display_width * piece.h * probe.display_height for piece in track.pieces)
    assert widest <= truth_area * 4


async def test_track_covers_a_two_frame_flash(tmp_path):
    track, truth, frame_times, _probe, boxes = await _tracked(tmp_path, "flash", fps=1.0, shifted=None)
    assert [box["t"] for box in boxes] == [3.0]
    for index in (90, 91):
        assert _covers(track, frame_times[index])
        assert any(
            _contains(_piece_pixels(piece, *SIZE), truth[index][0])
            for piece in track.pieces
            if piece.start_sec - 1e-4 <= frame_times[index] < piece.end_sec - 1e-6
        )
    assert sum(piece.end_sec - piece.start_sec for piece in track.pieces) <= (2 + 2 * EDGE_FRAMES + 1) / FPS


async def test_track_breaks_when_the_text_is_gone_for_a_while(tmp_path):
    track, truth, frame_times, _probe, boxes = await _tracked(tmp_path, "gap", fps=1.0, shifted=None)
    assert [box["t"] for box in boxes] == [1.0, 2.0, 4.0, 5.0]
    _assert_covers(track, truth, frame_times)
    assert not any(piece.start_sec < 3.3 - 1e-3 and piece.end_sec > 2.6 + 1e-3 for piece in track.pieces)


async def test_margin_extends_both_ends(tmp_path):
    plain, _truth, frame_times, _probe, _boxes = await _tracked(tmp_path, "static", fps=1.0, shifted=1)
    wider, *_rest = await _tracked(tmp_path, "static", fps=1.0, shifted=1, margin_sec=0.2)
    start_delta = _nearest_index(frame_times, plain.pieces[0].start_sec) - _nearest_index(
        frame_times, wider.pieces[0].start_sec
    )
    end_delta = _nearest_index(frame_times, wider.pieces[-1].end_sec) - _nearest_index(
        frame_times, plain.pieces[-1].end_sec
    )
    assert abs(start_delta - 6) <= 1
    assert abs(end_delta - 6) <= 1


async def test_track_falls_back_without_opencv(monkeypatch):
    monkeypatch.setattr("app.core.mask_track._cv_available", lambda: False)
    probe = VideoProbe(6.0, True, False, 640, 360, 30)
    frame_times = [index / FPS for index in range(FPS * 6)]
    boxes = [
        {"t": 2.0, "x": 0.2, "y": 0.2, "w": 0.1, "h": 0.1},
        {"t": 4.0, "x": 0.2, "y": 0.2, "w": 0.1, "h": 0.1},
    ]
    track = await build_track(
        Path("missing.mp4"),
        _finding(boxes),
        probe=probe,
        frame_times=frame_times,
        sample_fps=1.0,
    )
    assert track is not None
    assert track.method == "model_only"
    assert track.pieces[0].start_sec <= 1.0 + 1e-3
    assert track.pieces[-1].end_sec >= 5.0 - 1e-3


def test_model_only_pieces_do_not_overlap():
    boxes = [
        {"t": 1.0, "x": 0.1, "y": 0.1, "w": 0.1, "h": 0.08},
        {"t": 2.0, "x": 0.2, "y": 0.1, "w": 0.1, "h": 0.08},
        {"t": 4.0, "x": 0.4, "y": 0.2, "w": 0.12, "h": 0.08},
    ]
    frame_times = [index / FPS for index in range(FPS * 6)]
    track = model_only_track(
        boxes,
        interval=1.0,
        frame_times=frame_times,
        duration=6.0,
        display_size=SIZE,
        margin_sec=0.0,
    )
    starts = [piece.start_sec for piece in track.pieces]
    assert starts == sorted(starts)
    for previous, current in zip(track.pieces, track.pieces[1:]):
        assert previous.end_sec <= current.start_sec + 1e-9


async def test_no_boxes_gives_no_track():
    probe = VideoProbe(6.0, True, False, 640, 360, 30)
    track = await build_track(
        Path("missing.mp4"),
        _finding(None),
        probe=probe,
        frame_times=[0.0, 1.0],
        sample_fps=1.0,
    )
    assert track is None


async def test_rotation_swaps_the_display_size(monkeypatch):
    payload = {
        "format": {"duration": "1.0", "start_time": "0"},
        "streams": [
            {
                "codec_type": "video",
                "width": 1920,
                "height": 1080,
                "avg_frame_rate": "30/1",
                "codec_name": "h264",
                "pix_fmt": "yuv420p",
                "side_data_list": [{"rotation": -90}],
            }
        ],
    }

    async def fake_run(cmd, *, slot=False):
        return 0, json.dumps(payload)

    monkeypatch.setattr("app.core.ffmpeg._run", fake_run)
    probe = await probe_video(Path("rotated.mp4"))
    assert probe.rotation == 270
    assert probe.display_width == 1080
    assert probe.display_height == 1920
