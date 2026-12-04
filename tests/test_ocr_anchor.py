from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.core.bbox import source_frame_box
from app.core.ffmpeg import Frame, VideoProbe
from app.core.ocr import OcrEngine, OcrLine
from app.core.ocr_anchor import (
    Anchor,
    AnchorBudget,
    _crop_rect,
    _select_frame_matches,
    anchor_times,
    anchors_for_finding,
    anchors_key,
    match_anchor_text,
)
from app.schemas import Finding


def _finding(
    start: float = 1.0,
    end: float = 9.0,
    *,
    text: str = "9.9元60张",
    boxes: list[dict] | None = None,
) -> Finding:
    return Finding(
        time_range="00:01-00:09",
        category="价格",
        source="画面",
        text=text,
        position="画面中",
        confidence="确定",
        reason="看见价格",
        start_sec=start,
        end_sec=end,
        boxes=boxes or [],
        id="f1",
    )


def _line(text: str, x: int, y: int, width: int, height: int, score: float = 0.9) -> OcrLine:
    return OcrLine(
        quad=((x, y), (x + width, y), (x + width, y + height), (x, y + height)),
        text=text,
        score=score,
    )


def test_anchor_times_are_evenly_spaced_and_bounded():
    got = anchor_times(_finding(1, 40), [], 50, max_anchors=6)
    assert got == pytest.approx([1, 8.8, 16.6, 24.4, 32.2, 39])
    assert len(got) <= 6


def test_short_finding_uses_only_start_and_end():
    got = anchor_times(_finding(1, 3.5), [], 10, max_anchors=6)
    assert got == [1.0, 3.5]


def test_corner_hint_expands_roi_to_the_actual_edge():
    finding = _finding(
        text="福利来袋",
        boxes=[{"t": 8, "x": 0.60, "y": 0.02, "w": 0.118, "h": 0.038}],
    ).model_copy(update={"category": "品牌", "position": "画面右上角水印文字"})
    left, top, right, bottom = _crop_rect(finding, 720, 1280, 0.6)
    assert left < 585 < 713 <= right
    assert top == 0 and bottom >= 67


def test_price_and_quantity_crops_include_the_entire_line_above_the_model_box():
    finding = _finding(
        text="60张",
        boxes=[{"t": 3, "x": 0.24, "y": 0.246, "w": 0.058, "h": 0.044}],
    ).model_copy(update={"category": "规格"})
    left, top, right, bottom = _crop_rect(finding, 720, 1280, 0.6)
    assert left <= 70 and top <= 227 and right >= 304 and bottom >= 293


def test_short_cover_finding_samples_while_the_label_is_moving():
    finding = _finding(65, 66).model_copy(update={"position": "封面中部黄色椭圆标签内"})
    assert anchor_times(finding, [], 67) == [65, 65.5, 66]


def test_tail_anchor_uses_last_model_observation_when_it_is_near_finding_end():
    finding = _finding(
        3,
        24,
        boxes=[{"t": 3, "x": 0.1, "y": 0.2, "w": 0.2, "h": 0.1}, {"t": 23, "x": 0.1, "y": 0.2, "w": 0.2, "h": 0.1}],
    )
    got = anchor_times(finding, [], 30, max_anchors=6)
    assert got == pytest.approx([3, 7.2, 11.4, 15.6, 19.8, 23.0])


def test_long_finding_samples_the_tail_before_its_end():
    got = anchor_times(_finding(29, 64), [], 70, max_anchors=6)
    assert got == pytest.approx([29, 36, 43, 50, 57, 63])
    assert anchor_times(_finding(29, 64), [], 70, max_anchors=1) == [29]


@pytest.mark.asyncio
@pytest.mark.skipif(not os.environ.get("EVC_OCR_SMOKE_VIDEO"), reason="设置 EVC_OCR_SMOKE_VIDEO 后运行真实模型冒烟")
async def test_real_ocr_smoke_finds_the_known_price_box():
    from app.core.bbox import iou
    from app.core import ocr
    from app.core.ffmpeg import probe_frame_times, probe_video
    from app.core.text_index import text_similarity

    video = Path(os.environ["EVC_OCR_SMOKE_VIDEO"])
    probe = await probe_video(video)
    finding = _finding(
        3.0,
        8.0,
        boxes=[
            {"t": 3.0, "x": 0.078, "y": 0.237, "w": 0.104, "h": 0.047},
            {"t": 7.0, "x": 0.11, "y": 0.178, "w": 0.148, "h": 0.054},
        ],
    )
    anchors = await anchors_for_finding(
        video,
        probe,
        finding,
        await probe_frame_times(video, probe.start_time),
        engine=ocr.get_engine(),
        job_id="ocr-smoke",
    )
    expected = {"x": 70 / 720, "y": 227 / 1280, "w": 234 / 720, "h": 66 / 1280}
    assert any(
        text_similarity(item.text, "9.9元60张") >= 0.6
        and iou(dict(zip(("x", "y", "w", "h"), item.box)), expected) >= 0.5
        for item in anchors
    )


def test_source_frame_box_expands_one_pixel_and_never_shrinks():
    assert source_frame_box(10.2, 20.8, 40.1, 50.2, width=100, height=80) == (
        9 / 100,
        19 / 80,
        33 / 100,
        33 / 80,
    )
    assert source_frame_box(0.2, 0.2, 1.2, 1.2, width=8, height=8, pad=1) == (0.0, 0.0, 3 / 8, 3 / 8)


def test_match_anchor_text_converts_crop_coordinates_to_frame_coordinates():
    got = match_anchor_text(
        "9.9元60张",
        [_line("9.9元60张", 10, 20, 80, 24)],
        t=3.0,
        frame_size=(400, 300),
        crop_origin=(50, 100),
    )
    assert len(got) == 1
    assert got[0].t == 3.0
    assert got[0].box == pytest.approx((59 / 400, 119 / 300, 82 / 400, 26 / 300))
    assert got[0].text == "9.9元60张"
    assert got[0].score == pytest.approx(0.9)


def test_match_anchor_text_accepts_containment_and_keeps_multiple_matches():
    got = match_anchor_text(
        "9.9元60张",
        [_line("促销9.9元60张", 10, 20, 80, 20), _line("9.9元60张", 160, 20, 80, 20)],
        frame_size=(300, 200),
    )
    assert len(got) == 2
    assert [item.text for item in got] == ["促销9.9元60张", "9.9元60张"]
    assert match_anchor_text("完全不同", [_line("无关文字", 0, 0, 30, 20)]) == []


def test_match_anchor_text_maps_resized_crop_coordinates():
    [anchor] = match_anchor_text(
        "9.9元60张",
        [_line("9.9元60张", 10, 20, 80, 24)],
        frame_size=(400, 300),
        crop_origin=(50, 100),
        crop_scale=(2.0, 1.5),
    )
    assert anchor.box == pytest.approx((69 / 400, 129 / 300, 162 / 400, 38 / 300))


def test_model_box_selects_nearest_match_and_unboxed_finding_keeps_all():
    matches = [
        Anchor(3, (0.1, 0.1, 0.1, 0.05), "9.9元60张", 0.9),
        Anchor(3, (0.7, 0.7, 0.1, 0.05), "9.9元60张", 0.8),
    ]
    finding = _finding(boxes=[{"t": 3, "x": 0.68, "y": 0.7, "w": 0.1, "h": 0.05}])
    assert _select_frame_matches(finding, 3, matches) == [matches[1]]
    assert _select_frame_matches(_finding(boxes=None), 3, matches) == matches


class _FakeEngine(OcrEngine):
    def __init__(self):
        self.detect_calls = 0
        self.recognize_calls = 0

    def detect(self, _bgr):
        self.detect_calls += 1
        return [_line("", 10, 20, 80, 24)]

    def recognize(self, _bgr, lines):
        self.recognize_calls += 1
        return [OcrLine(quad=line.quad, text="9.9元60张", score=0.95) for line in lines]


@pytest.mark.asyncio
async def test_anchor_cache_avoids_repeating_ocr_and_invalidates_with_file(monkeypatch, tmp_path):
    video = tmp_path / "video.mp4"
    video.write_bytes(b"original")
    cache = tmp_path / "anchors.json.gz"
    monkeypatch.setattr("app.core.ocr_anchor._cache_path", lambda _job_id: cache)
    monkeypatch.setattr("app.core.ocr_anchor.ocr.model_signature", lambda: "fake-model")
    monkeypatch.setattr("cv2.imread", lambda _path: __import__("numpy").zeros((200, 300, 3), dtype="uint8"))
    extracts = []

    async def fake_extract(_video, dest, **kwargs):
        extracts.append(kwargs["at_sec"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"frame")
        return Frame(index=0, start_sec=kwargs["at_sec"], end_sec=kwargs["at_sec"], path=str(dest))

    monkeypatch.setattr("app.core.ocr_anchor.extract_one_frame", fake_extract)
    engine = _FakeEngine()
    finding = _finding(1, 1, boxes=[{"t": 1, "x": 0.1, "y": 0.1, "w": 0.5, "h": 0.3}])
    probe = VideoProbe(3.0, True, False, 300, 200, 30)

    budget = AnchorBudget(remaining=1)
    first = await anchors_for_finding(video, probe, finding, [1.0], engine=engine, job_id="job", budget=budget)
    assert budget.remaining == 0
    second = await anchors_for_finding(video, probe, finding, [1.0], engine=engine, job_id="job", budget=budget)

    assert first == second
    assert len(first) == 1
    assert extracts == [1.0]
    assert engine.detect_calls == engine.recognize_calls == 1

    before = anchors_key(video, finding)
    video.write_bytes(b"changed source")
    os.utime(video, ns=(video.stat().st_atime_ns, video.stat().st_mtime_ns + 1_000_000))
    assert anchors_key(video, finding) != before
    assert await anchors_for_finding(video, probe, finding, [1.0], engine=engine, job_id="job", budget=budget) == []
    assert engine.detect_calls == 1
    video.write_bytes(b"original")
    monkeypatch.setattr("app.core.ocr_anchor.ocr.model_signature", lambda: "new-model")
    assert anchors_key(video, finding) != before
