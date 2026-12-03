"""遮挡覆盖率：已遮、未遮、被剪掉，以及剪辑后的输出时间映射。"""

from __future__ import annotations

from app.core.coverage import build_coverage
from app.schemas import Finding


def _finding(
    start: float = 0.0,
    end: float = 10.0,
    *,
    finding_id: str = "f1",
    text: str = "¥99",
    category: str = "价格",
    boxes: list[dict] | None = None,
) -> Finding:
    return Finding(
        time_range="00:00-00:00",
        category=category,
        source="画面",
        text=text,
        position="画面中",
        confidence="确定",
        reason="看见文字",
        start_sec=start,
        end_sec=end,
        boxes=boxes or [],
        id=finding_id,
    )


def _mask(
    start: float,
    end: float,
    *,
    mask_id: str = "m1",
    text: str = "¥99",
    finding_ids: list[str] | None = None,
    enabled: bool = True,
) -> dict:
    mask: dict = {
        "id": mask_id,
        "enabled": enabled,
        "text": text,
        "pieces": [
            {"start_sec": start, "end_sec": end, "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.1}
        ],
    }
    if finding_ids is not None:
        mask["finding_ids"] = finding_ids
    return mask


def test_linked_mask_covers_the_whole_finding():
    [item] = build_coverage([_finding()], [_mask(0, 10, finding_ids=["f1"])], [], 10)
    assert item.status == "covered"
    assert item.output_start_sec == 0.0
    assert item.output_end_sec == 10.0
    assert item.mask_ids == ["m1"]


def test_short_mask_leaves_the_finding_uncovered():
    [item] = build_coverage([_finding()], [_mask(0, 5, finding_ids=["f1"])], [], 10)
    assert item.status == "uncovered"
    assert item.output_start_sec == 0.0
    assert item.output_end_sec == 10.0


def test_finding_cut_away_has_no_output_time():
    [item] = build_coverage([_finding(2, 8)], [], [(2.0, 8.0)], 10)
    assert item.status == "cut_away"
    assert item.output_start_sec is None
    assert item.output_end_sec is None
    assert item.mask_ids == []


def test_output_time_subtracts_every_cut_before_the_finding():
    finding = _finding(0, 12)
    mask = _mask(0, 12, finding_ids=["f1"])
    cuts = [{"start_sec": 2.0, "end_sec": 4.0}, {"start_sec": 8.0, "end_sec": 10.0}]
    [item] = build_coverage([finding], [mask], cuts, 20)
    # 去掉 2-4 和 8-10 之后，12 秒前一共删了 4 秒。
    assert item.status == "covered"
    assert item.output_start_sec == 0.0
    assert item.output_end_sec == 8.0


def test_mask_only_needs_to_cover_the_surviving_part():
    finding = _finding(0, 10)
    # 2-4 被剪掉，遮挡只盖剩下的 0-2 和 4-10 也算全覆盖。
    masks = [
        _mask(0, 2, mask_id="m1", finding_ids=["f1"]),
        _mask(4, 10, mask_id="m2", finding_ids=["f1"]),
    ]
    [item] = build_coverage([finding], masks, [(2.0, 4.0)], 10)
    assert item.status == "covered"
    assert item.mask_ids == ["m1", "m2"]
    assert item.output_start_sec == 0.0
    assert item.output_end_sec == 8.0


def test_zero_length_finding_needs_a_mask_at_that_moment():
    finding = _finding(5, 5)
    [covered] = build_coverage([finding], [_mask(4, 6, finding_ids=["f1"])], [], 10)
    assert covered.status == "covered"
    assert covered.output_start_sec == 5.0
    assert covered.output_end_sec == 5.0

    [missing] = build_coverage([finding], [], [], 10)
    assert missing.status == "uncovered"


def test_legacy_masks_match_by_text_and_time_overlap():
    finding = _finding(2, 6, text="CR VideoMate", category="品牌", finding_id="f9")
    [item] = build_coverage(
        [finding],
        [_mask(2, 6, text=" cr videomate ", finding_ids=None)],
        [],
        10,
    )
    assert item.status == "covered"
    assert item.mask_ids == ["m1"]

    [other] = build_coverage(
        [finding],
        [_mask(2, 6, text="VideoMate", finding_ids=None)],
        [],
        10,
    )
    assert other.status == "uncovered"


def test_disabled_masks_do_not_cover():
    [item] = build_coverage(
        [_finding()],
        [_mask(0, 10, finding_ids=["f1"], enabled=False)],
        [],
        10,
    )
    assert item.status == "uncovered"


def test_boxes_are_carried_for_the_audit_list():
    box = {"t": 1.0, "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.1}
    [item] = build_coverage([_finding(boxes=[box])], [_mask(0, 10, finding_ids=["f1"])], [], 10)
    assert item.boxes == [box]


def test_time_covered_mask_at_the_wrong_position_is_uncovered():
    finding = _finding(
        boxes=[{"t": 1.0, "x": 0.7, "y": 0.7, "w": 0.1, "h": 0.08}]
    )
    [item] = build_coverage([finding], [_mask(0, 10, finding_ids=["f1"])], [], 10)
    assert item.status == "uncovered"
    assert item.reason == "遮挡位置不对"
    assert item.misplaced is True
    assert item.mask_ids == ["m1"]


def test_spatially_aligned_mask_is_covered():
    finding = _finding(
        boxes=[{"t": 1.0, "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.1}]
    )
    [item] = build_coverage([finding], [_mask(0, 10, finding_ids=["f1"])], [], 10)
    assert item.status == "covered"
    assert item.misplaced is False


def test_uncalibrated_mask_does_not_count_as_spatial_coverage():
    finding = _finding(
        boxes=[{"t": 1.0, "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.1}]
    )
    mask = _mask(0, 10, finding_ids=["f1"])
    mask["calibrated"] = False
    [item] = build_coverage([finding], [mask], [], 10)
    assert item.status == "uncovered"
    assert item.reason == "遮挡位置不对"
