"""遮挡滤镜和先打码再剪的渲染。"""

from __future__ import annotations

import math
import random
from pathlib import Path

import pytest

from app.core.editor import normalize_cuts, render_clean_video
from app.core.ffmpeg import probe_frame_times, probe_video
from app.core.mask_render import build_mask_chain, build_pixelate_chain, effect_filter, layout_mask
from app.core.mask_track import build_track
from app.schemas import Finding
from tests.mask_video import SIZE, make_text_video, model_samples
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


def _assert_block_covers(pieces: list[dict], display_w: int, display_h: int) -> None:
    ordered = sorted(pieces, key=lambda item: item["start_sec"])
    blocks = {}
    for layout in layout_mask({"pieces": ordered}, display_w, display_h, 0.0, 0.0):
        assert layout.width % 2 == 0 and layout.height % 2 == 0
        for (start, _), left, top in zip(layout.gates, layout.xs, layout.ys):
            blocks[start] = left, top, layout.width, layout.height
    assert len(blocks) == len(ordered)
    for piece in ordered:
        left, top, width, height = blocks[piece["start_sec"]]
        x0 = math.floor(piece["x"] * display_w)
        y0 = math.floor(piece["y"] * display_h)
        x1 = min(display_w, math.ceil((piece["x"] + piece["w"]) * display_w))
        y1 = min(display_h, math.ceil((piece["y"] + piece["h"]) * display_h))
        assert left % 2 == 0 and top % 2 == 0
        assert left <= x0 and x1 <= left + width
        assert top <= y0 and y1 <= top + height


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
    # 贴边、奇数像素宽高。块取偶之后仍要盖住框。
    pieces.extend(
        [
            {"start_sec": 50, "end_sec": 50.5, "x": 0.0, "y": 0.0, "w": 15 / SIZE[0], "h": 13 / SIZE[1]},
            {"start_sec": 51, "end_sec": 51.5, "x": (SIZE[0] - 21) / SIZE[0], "y": (SIZE[1] - 17) / SIZE[1], "w": 21 / SIZE[0], "h": 17 / SIZE[1]},
            {"start_sec": 52, "end_sec": 52.5, "x": 10 / SIZE[0], "y": 7 / SIZE[1], "w": 15 / SIZE[0], "h": 13 / SIZE[1]},
        ]
    )
    _assert_block_covers(pieces, SIZE[0], SIZE[1])
    inset = [
        {"start_sec": 0, "end_sec": 0.5, "x": 3 / 641, "y": 3 / 361, "w": 15 / 641, "h": 13 / 361},
        {"start_sec": 1, "end_sec": 1.5, "x": 600 / 641, "y": 320 / 361, "w": 21 / 641, "h": 17 / 361},
    ]
    _assert_block_covers(inset, 641, 361)


def test_layout_numbers_are_even():
    [layout] = layout_mask(
        {"pieces": [_piece(1.0, 2.0)]},
        641,
        361,
        0.0,
        0.0,
    )
    assert layout.width % 2 == 0 and layout.height % 2 == 0
    assert all(value % 2 == 0 for value in [*layout.xs, *layout.ys])


def test_layout_splits_segments_into_size_clusters():
    pieces = [
        {"start_sec": 0, "end_sec": 1, "x": 0.1, "y": 0.1, "w": 30 / SIZE[0], "h": 16 / SIZE[1]},
        {"start_sec": 1, "end_sec": 2, "x": 0.5, "y": 0.5, "w": 100 / SIZE[0], "h": 50 / SIZE[1]},
    ]
    layouts = layout_mask({"pieces": pieces}, SIZE[0], SIZE[1], 0.0, 0.0)
    assert len(layouts) == 2
    assert layouts[0].width < layouts[1].width
    assert len(layout_mask({"pieces": [pieces[0]]}, SIZE[0], SIZE[1], 0.0, 0.0)) == 1


def test_clustered_sticker_mask_splits_sticker_input_per_cluster():
    pieces = [
        {"start_sec": 0, "end_sec": 1, "x": 0.1, "y": 0.1, "w": 30 / SIZE[0], "h": 16 / SIZE[1]},
        {"start_sec": 1, "end_sec": 2, "x": 0.5, "y": 0.5, "w": 100 / SIZE[0], "h": 50 / SIZE[1]},
    ]
    filters, _output = build_mask_chain(
        [{"id": "m1", "enabled": True, "style": "sticker", "pieces": pieces}],
        display_w=SIZE[0],
        display_h=SIZE[1],
        start_time=0.0,
        half=0.0,
        has_gblur=False,
        sticker_inputs={"m1": 1},
    )
    assert any("[1:v]split=2" in part for part in filters)
    assert sum("overlay=x=" in part for part in filters) == 2


def test_gates_are_shifted_by_half_a_frame():
    [layout] = layout_mask({"pieces": [_piece(2.0, 5.0)]}, SIZE[0], SIZE[1], 0.5, 1 / 60)
    assert layout.gates[0] == pytest.approx((2.5 - 1 / 60, 5.5 - 1 / 60))


def test_disabled_and_empty_masks_pass_through():
    piece = _piece(0.0, 1.0)
    assert _chain([{"enabled": False, "pieces": [piece]}]) == ([], "0:v")
    assert _chain([{"enabled": True, "pieces": []}]) == ([], "0:v")


def test_mosaic_uses_zhimeng_pixelate_chain():
    filters, output = build_pixelate_chain(
        [{"enabled": True, "style": "mosaic", "pieces": [_piece(1.0, 2.0)]}],
        display_w=SIZE[0],
        display_h=SIZE[1],
        start_time=0.0,
        half=0.0,
    )
    graph = ";".join(filters)
    assert output == "v1"
    assert graph.startswith("[0:v]split=2")
    assert "format=yuv444p" in graph
    assert "exact=1" in graph
    assert "flags=neighbor" in graph
    assert "enable=" in graph
    chain, label = build_mask_chain(
        [{"enabled": True, "style": "mosaic", "pieces": [_piece(1.0, 2.0)]}],
        display_w=SIZE[0],
        display_h=SIZE[1],
        start_time=0.0,
        half=0.0,
        has_gblur=False,
        sticker_inputs={},
    )
    assert label == "v1"
    assert chain == filters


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
    [layout] = layout_mask({"pieces": [piece]}, SIZE[0], SIZE[1], 0.0, 0.0)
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


async def test_tracked_mosaic_hides_shifted_moving_text(tmp_path):
    _require_encoder()
    source = tmp_path / "source.mp4"
    truth = make_text_video(source, "move")
    probe = await probe_video(source)
    frame_times = await probe_frame_times(source, probe.start_time)
    boxes = model_samples(truth, fps=1.0, shifted=1)
    track = await build_track(
        source,
        Finding(
            time_range="00:02-00:05",
            category="价格",
            source="画面",
            text="99.9",
            position="画面中",
            confidence="确定",
            reason="看见价格",
            start_sec=2,
            end_sec=5,
            boxes=boxes,
        ),
        probe=probe,
        frame_times=frame_times,
        sample_fps=1.0,
    )
    assert track is not None and track.method == "tracked"
    output = tmp_path / "clean.mp4"
    await render_clean_video(
        source,
        output,
        [(0.0, probe.duration)],
        probe,
        frame_times,
        masks=[
            {
                "id": "m1",
                "enabled": True,
                "style": "mosaic",
                "sticker": None,
                "pieces": [
                    {
                        "start_sec": piece.start_sec,
                        "end_sec": piece.end_sec,
                        "x": piece.x,
                        "y": piece.y,
                        "w": piece.w,
                        "h": piece.h,
                    }
                    for piece in track.pieces
                ],
            }
        ],
    )
    original = _read_gray(source)
    rendered = _read_gray(output)
    for index, (box, opacity) in enumerate(truth):
        if box is None or opacity < 0.6:
            continue
        assert _mean_abs(original[index], rendered[index], box) > 10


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


def test_merged_pieces_never_overlap():
    from app.core.mask_track import merge_mask_list

    def _box(x):
        return {"x": x, "y": 0.1, "w": 0.2, "h": 0.1}

    first = {
        "pieces": [
            dict(_box(0.1), start_sec=0.0, end_sec=2.0),
            dict(_box(0.1), start_sec=2.0, end_sec=4.0),
        ]
    }
    second = {
        "pieces": [
            dict(_box(0.1), start_sec=1.0, end_sec=3.0),
            dict(_box(0.1), start_sec=2.0, end_sec=4.0),
        ]
    }
    merged = merge_mask_list([first, second])
    assert len(merged) == 1
    pieces = sorted(merged[0]["pieces"], key=lambda item: item["start_sec"])
    for earlier, later in zip(pieces, pieces[1:]):
        assert later["start_sec"] >= earlier["end_sec"] - 1e-6


def test_layout_clamps_overlapping_gates():
    mask = {
        "pieces": [
            {"start_sec": 0.0, "end_sec": 2.0, "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.1},
            {"start_sec": 1.0, "end_sec": 3.0, "x": 0.5, "y": 0.5, "w": 0.2, "h": 0.1},
        ]
    }
    [layout] = layout_mask(mask, 640, 360, 0.0, 0.0)
    gates = sorted(layout.gates)
    for earlier, later in zip(gates, gates[1:]):
        assert later[0] >= earlier[1] - 1e-6
    assert gates[1][0] == pytest.approx(2.0)
