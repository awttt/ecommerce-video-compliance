"""遮挡滤镜和先打码再剪的渲染。"""

from __future__ import annotations

import math
import random
from pathlib import Path

import pytest

from app.core.editor import normalize_cuts, render_clean_video
from app.core.ffmpeg import probe_frame_times, probe_video
from app.core.mask_render import build_mask_chain, effect_filter, layout_mask
from tests.mask_video import SIZE, make_text_video
from tests.media import has_encoder

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")


def _piece(start: float, end: float, box: tuple[int, int, int, int] | None = None) -> dict:
    if box is None:
        return {"start_sec": start, "end_sec": end, "x": 0.2, "y": 0.2, "w": 0.2, "h": 0.15}
    x0, y0, x1, y1 = box
    return {
        "start_sec": start,
        "end_sec": end,
        "x": x0 / SIZE[0],
        "y": y0 / SIZE[1],
        "w": (x1 - x0) / SIZE[0],
        "h": (y1 - y0) / SIZE[1],
    }


def _chain(masks) -> tuple[list[str], str]:
    return build_mask_chain(
        masks,
        display_w=SIZE[0],
        display_h=SIZE[1],
        start_time=0.0,
        half=0.0,
        has_gblur=False,
        sticker_inputs={},
    )


def test_layout_block_covers_every_piece():
    rng = random.Random(0)
    pieces = []
    for index in range(50):
        width = rng.uniform(0.05, 0.18)
        height = rng.uniform(0.05, 0.18)
        pieces.append(
            {
                "start_sec": float(index),
                "end_sec": index + 0.5,
                "x": rng.uniform(0.05, 0.75 - width),
                "y": rng.uniform(0.05, 0.75 - height),
                "w": width,
                "h": height,
            }
        )
    layout = layout_mask({"pieces": pieces}, SIZE[0], SIZE[1], 0.0, 0.0)
    assert layout is not None
    for piece, left, top in zip(pieces, layout.xs, layout.ys):
        x0 = math.floor(piece["x"] * SIZE[0])
        y0 = math.floor(piece["y"] * SIZE[1])
        x1 = min(SIZE[0], math.ceil((piece["x"] + piece["w"]) * SIZE[0]))
        y1 = min(SIZE[1], math.ceil((piece["y"] + piece["h"]) * SIZE[1]))
        assert left <= x0 and x1 <= left + layout.width
        assert top <= y0 and y1 <= top + layout.height


def test_layout_numbers_are_even():
    layout = layout_mask(
        {"pieces": [_piece(1.0, 2.0)]},
        641,
        361,
        0.0,
        0.0,
    )
    assert layout is not None
    assert layout.width % 2 == 0 and layout.height % 2 == 0
    assert all(value % 2 == 0 for value in [*layout.xs, *layout.ys])


def test_gates_are_shifted_by_half_a_frame():
    layout = layout_mask({"pieces": [_piece(2.0, 5.0)]}, SIZE[0], SIZE[1], 0.5, 1 / 60)
    assert layout is not None
    assert layout.gates[0] == pytest.approx((2.5 - 1 / 60, 5.5 - 1 / 60))


def test_disabled_and_empty_masks_pass_through():
    piece = _piece(0.0, 1.0)
    assert _chain([{"enabled": False, "pieces": [piece]}]) == ([], "0:v")
    assert _chain([{"enabled": True, "pieces": []}]) == ([], "0:v")


def test_effect_filters():
    assert "flags=neighbor" in effect_filter("mosaic", None, 80, 40, True)
    assert effect_filter("blur", None, 80, 40, False).startswith("boxblur")
    assert "lutyuv=y=16" in effect_filter("sticker", "builtin:black", 80, 40, True)


def _require_encoder() -> None:
    if not has_encoder("libx264"):
        pytest.skip("没有 libx264")


def _read_gray(path: Path):
    capture = cv2.VideoCapture(str(path))
    frames = []
    while True:
        ok, frame = capture.read()
        if not ok:
            break
        frames.append(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
    capture.release()
    return frames


def _read_color(path: Path):
    capture = cv2.VideoCapture(str(path))
    frames = []
    while True:
        ok, frame = capture.read()
        if not ok:
            break
        frames.append(frame)
    capture.release()
    return frames


def _mean_abs(left, right, rect=None) -> float:
    if rect is not None:
        x0, y0, x1, y1 = rect
        left = left[y0:y1, x0:x1]
        right = right[y0:y1, x0:x1]
    return float(np.mean(np.abs(left.astype(np.int16) - right.astype(np.int16))))


async def _render(tmp_path: Path, pieces: list[dict], *, style="mosaic", sticker=None, cuts=None, sticker_paths=None):
    _require_encoder()
    source = tmp_path / "source.mp4"
    truth = make_text_video(source, "static")
    probe = await probe_video(source)
    frame_times = await probe_frame_times(source, probe.start_time)
    output = tmp_path / "clean.mp4"
    if cuts:
        _removed, keeps = normalize_cuts(probe.duration, cuts)
    else:
        keeps = [(0.0, probe.duration)]
    await render_clean_video(
        source,
        output,
        keeps,
        probe,
        frame_times,
        masks=[
            {
                "id": "m1",
                "enabled": True,
                "style": style,
                "sticker": sticker,
                "pieces": pieces,
            }
        ],
        sticker_paths=sticker_paths,
    )
    assert not output.with_suffix(".filter.txt").exists()
    return source, output, truth, probe


def _truth_piece(truth) -> dict:
    return _piece(60 / 30, 150 / 30, truth[90][0])


def _block(piece: dict):
    layout = layout_mask({"pieces": [piece]}, SIZE[0], SIZE[1], 0.0, 0.0)
    assert layout is not None
    return layout.xs[0], layout.ys[0], layout.width, layout.height


def _assert_hidden(source_frames, output_frames, truth, piece: dict) -> None:
    box = truth[90][0]
    for index in range(60, 150):
        assert _mean_abs(source_frames[index], output_frames[index], box) > 10
    for index in (59, 150):
        assert _mean_abs(source_frames[index], output_frames[index], box) < 4
    left, top, width, height = _block(piece)
    for index, (before, after) in enumerate(zip(source_frames, output_frames)):
        outside = before.copy()
        outside[top : top + height, left : left + width] = after[top : top + height, left : left + width]
        assert _mean_abs(outside, after) < 4


async def test_mosaic_hides_the_text_on_every_frame(tmp_path):
    source = tmp_path / "source.mp4"
    truth = make_text_video(source, "static")
    piece = _truth_piece(truth)
    source, output, truth, _probe = await _render(tmp_path, [piece])
    original = _read_gray(source)
    rendered = _read_gray(output)
    assert len(original) == len(rendered)
    for index in range(60, 150):
        assert _mean_abs(original[index], rendered[index], truth[index][0]) > 10
    for index in (59, 150):
        assert _mean_abs(original[index], rendered[index], truth[90][0]) < 4


async def test_pixels_outside_the_block_are_untouched(tmp_path):
    source = tmp_path / "source.mp4"
    truth = make_text_video(source, "static")
    piece = _truth_piece(truth)
    source, output, truth, _probe = await _render(tmp_path, [piece])
    original = _read_gray(source)
    rendered = _read_gray(output)
    left, top, width, height = _block(piece)
    for before, after in zip(original, rendered):
        masked = before.copy()
        masked[top : top + height, left : left + width] = after[top : top + height, left : left + width]
        assert _mean_abs(masked, after) < 4


@pytest.mark.parametrize("style,sticker", [("blur", None), ("sticker", "builtin:gray")])
async def test_blur_and_builtin_sticker_hide_the_text(tmp_path, style, sticker):
    source = tmp_path / "source.mp4"
    truth = make_text_video(source, "static")
    piece = _truth_piece(truth)
    source, output, truth, _probe = await _render(tmp_path, [piece], style=style, sticker=sticker)
    original = _read_gray(source)
    rendered = _read_gray(output)
    for index in range(60, 150):
        assert _mean_abs(original[index], rendered[index], truth[index][0]) > 10
    for index in (59, 150):
        assert _mean_abs(original[index], rendered[index], truth[90][0]) < 4


async def test_user_sticker_has_a_mosaic_underneath(tmp_path):
    image = np.zeros((64, 64, 4), dtype=np.uint8)
    image[:, :32] = (0, 0, 255, 255)
    ok, encoded = cv2.imencode(".png", image)
    assert ok
    png = tmp_path / "sticker.png"
    png.write_bytes(encoded.tobytes())
    import hashlib

    digest = hashlib.sha1(png.read_bytes()).hexdigest()
    source = tmp_path / "source.mp4"
    truth = make_text_video(source, "static")
    piece = _truth_piece(truth)
    source, output, truth, _probe = await _render(
        tmp_path,
        [piece],
        style="sticker",
        sticker=digest,
        sticker_paths={digest: png},
    )
    original = _read_gray(source)
    rendered = _read_color(output)
    left, top, width, height = _block(piece)
    sample = rendered[90]
    block = sample[top : top + height, left : left + width]
    half = block.shape[1] // 2
    red = block[:, :half]
    assert float(red[:, :, 2].mean()) > 150
    assert float(red[:, :, 1].mean()) < 80
    assert float(red[:, :, 0].mean()) < 80
    right = cv2.cvtColor(block[:, half:], cv2.COLOR_BGR2GRAY)
    origin = original[90][top : top + height, left + half : left + width]
    assert _mean_abs(origin, right) > 10


async def test_masks_follow_the_cut_timeline(tmp_path):
    source = tmp_path / "source.mp4"
    truth = make_text_video(source, "static")
    piece = _truth_piece(truth)
    source, output, truth, _probe = await _render(tmp_path, [piece], cuts=[(1.0, 2.0)])
    original = _read_gray(source)
    rendered = _read_gray(output)
    box = truth[90][0]
    assert _mean_abs(original[29], rendered[29], box) < 4
    assert _mean_abs(original[60], rendered[30], box) > 10
    assert _mean_abs(original[149], rendered[119], box) > 10
    assert _mean_abs(original[150], rendered[120], box) < 4


async def test_three_hundred_pieces_render(tmp_path, monkeypatch):
    import app.core.editor as editor

    recorded: list[tuple] = []
    original = editor.spawn_process

    async def spy(*args, **kwargs):
        recorded.append(args)
        return await original(*args, **kwargs)

    monkeypatch.setattr(editor, "spawn_process", spy)
    pieces = [
        {
            "start_sec": index / 30,
            "end_sec": (index + 1) / 30,
            "x": min(0.9, index / SIZE[0]),
            "y": 0.3,
            "w": 0.08,
            "h": 0.08,
        }
        for index in range(300)
    ]
    _source, output, _truth, _probe = await _render(tmp_path, pieces)
    assert output.is_file()
    assert recorded
    assert all(len(str(part)) <= 2000 for cmd in recorded for part in cmd)
