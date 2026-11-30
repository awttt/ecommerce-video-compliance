"""画面命中的坐标框：归一化、解析、聚合和落库。"""

from __future__ import annotations

import json

from app.core.aggregate import aggregate, refold_findings
from app.core.bbox import jpeg_size, normalize_box
from app.core.deepseek import MockRecognizer
from app.core.parsing import parse_frame_result
from app.core.prompts import SYSTEM_PROMPT
from app.core.rules import apply_rules
from app.db import Database
from app.schemas import DetectionRules, Finding, Frame, RawHit


def _frame(start: float = 3.0) -> Frame:
    return Frame(index=1, start_sec=start, end_sec=start + 1, path="frame.jpg")


def _hit(
    start: float,
    end: float,
    text: str = "¥99",
    box: tuple[float, float, float, float] | None = None,
    category: str = "价格",
) -> RawHit:
    boxes: list[dict] = []
    if box is not None:
        x, y, width, height = box
        boxes = [{"t": round(start, 3), "x": x, "y": y, "w": width, "h": height}]
    return RawHit(
        start_sec=start,
        end_sec=end,
        category=category,
        text=text,
        position="画面中可见",
        confidence="确定",
        reason="画面中可见对应文字",
        source="画面",
        boxes=boxes,
    )


def test_prompt_asks_for_a_box_in_thousandths():
    assert "框" in SYSTEM_PROMPT
    assert "0 到 1000" in SYSTEM_PROMPT
    assert "禁止" in SYSTEM_PROMPT
    assert "推测" in SYSTEM_PROMPT


def test_normalize_box_reads_thousandths():
    assert normalize_box([100, 200, 300, 400], model="glm-5.3-flash") == (0.1, 0.2, 0.2, 0.2)


def test_normalize_box_guesses_unknown_models():
    assert normalize_box([0.1, 0.2, 0.3, 0.4], model="other") == (0.1, 0.2, 0.2, 0.2)
    assert normalize_box([100, 200, 300, 400], model="other") == (0.1, 0.2, 0.2, 0.2)
    assert normalize_box([1200, 100, 1600, 300], model="other", image_size=(1920, 1080)) == (
        0.625,
        0.0926,
        0.2083,
        0.1852,
    )


def test_normalize_box_swaps_clamps_and_rejects():
    assert normalize_box([300, 400, 100, 200], model="glm-5.3-flash") == (0.1, 0.2, 0.2, 0.2)
    clamped = normalize_box([-0.5, 0.1, 0.4, 0.5])
    assert clamped == (0.0, 0.1, 0.4, 0.4)
    assert normalize_box([0, 0, 1, 1], model="glm-5.3-flash") is None
    assert normalize_box([0, 0, 900, 900], model="glm-5.3-flash") is None
    assert normalize_box([1, 2, 3]) is None
    assert normalize_box("100,200,300,400") is None


def test_flash_crop_maps_back_to_the_full_frame():
    assert normalize_box(
        [0, 0, 1000, 1000],
        model="glm-5.3-flash",
        crop=(0.5, 0.5, 0.25, 0.25),
    ) == (0.5, 0.5, 0.25, 0.25)


def test_jpeg_size_reads_the_header(tmp_path):
    payload = bytearray(b"\xff\xd8\xff\xe0\x00\x02\xff\xc0\x00\x08\x08")
    payload += (360).to_bytes(2, "big")
    payload += (640).to_bytes(2, "big")
    payload += b"\x00"
    path = tmp_path / "frame.jpg"
    path.write_bytes(payload)
    assert jpeg_size(path) == (640, 360)
    other = tmp_path / "note.txt"
    other.write_bytes(b"not a jpeg")
    assert jpeg_size(other) is None


def test_parse_frame_result_keeps_the_box():
    content = json.dumps(
        {
            "items": [
                {
                    "类别": "价格",
                    "原文": "¥199",
                    "位置": "画面右下角价格贴纸",
                    "框": [712, 815, 948, 902],
                    "置信度": "确定",
                    "判定理由": "带货币符号且位于商品旁价格标签",
                    "备注": "",
                }
            ]
        },
        ensure_ascii=False,
    )
    hits = parse_frame_result(content, _frame(3.0), model="glm-5.3-flash")
    assert hits[0].boxes == [{"t": 3.0, "x": 0.712, "y": 0.815, "w": 0.236, "h": 0.087}]


def test_parse_frame_result_keeps_hits_without_a_box():
    content = json.dumps(
        {
            "items": [
                {
                    "类别": "价格",
                    "原文": "¥199",
                    "位置": "画面右下角价格贴纸",
                    "置信度": "确定",
                    "判定理由": "带货币符号且位于商品旁价格标签",
                }
            ]
        },
        ensure_ascii=False,
    )
    hits = parse_frame_result(content, _frame())
    assert len(hits) == 1
    assert hits[0].boxes == []


def test_parse_frame_result_keeps_the_same_text_at_two_places():
    def content(second: list[int]) -> str:
        return json.dumps(
            {
                "items": [
                    {
                        "类别": "价格",
                        "原文": "¥99",
                        "位置": "左上",
                        "框": [100, 100, 220, 200],
                        "置信度": "确定",
                        "判定理由": "看见价格",
                    },
                    {
                        "类别": "价格",
                        "原文": "¥99",
                        "位置": "右下",
                        "框": second,
                        "置信度": "确定",
                        "判定理由": "看见价格",
                    },
                ]
            },
            ensure_ascii=False,
        )

    apart = parse_frame_result(content([700, 700, 850, 820]), _frame(), model="glm-5.3-flash")
    assert len(apart) == 2
    overlap = parse_frame_result(content([120, 120, 240, 220]), _frame(), model="glm-5.3-flash")
    assert len(overlap) == 1


def test_aggregate_splits_two_price_tags_with_the_same_text():
    hits: list[RawHit] = []
    for start in (0, 1, 2):
        hits.append(_hit(start, start + 1, box=(0.05, 0.05, 0.12, 0.08)))
        hits.append(_hit(start, start + 1, box=(0.70, 0.75, 0.12, 0.08)))
    findings = aggregate(hits)
    assert len(findings) == 2
    assert all(len(item.boxes or []) == 3 for item in findings)
    assert {item.boxes[0]["x"] for item in findings} == {0.05, 0.70}


def test_aggregate_keeps_a_moving_text_together():
    hits = [
        _hit(0, 1, box=(0.1, 0.2, 0.15, 0.08)),
        _hit(1, 2, box=(0.2, 0.2, 0.15, 0.08)),
        _hit(2, 3, box=(0.3, 0.2, 0.15, 0.08)),
    ]
    findings = aggregate(hits)
    assert len(findings) == 1
    assert len(findings[0].boxes or []) == 3


def test_aggregate_without_boxes_is_unchanged():
    reason = "带货币符号且位于商品旁价格标签"

    def hit(start: float, end: float, category: str, text: str, position: str, confidence: str, why: str) -> RawHit:
        return RawHit(
            start_sec=start,
            end_sec=end,
            category=category,
            text=text,
            position=position,
            confidence=confidence,
            reason=why,
        )

    hits = [
        hit(12, 13, "价格", "¥199", "画面右下角价格贴纸", "确定", reason),
        hit(13, 14, "价格", "¥199", "画面右下角价格贴纸", "确定", reason),
        hit(14, 15, "价格", "¥199", "画面右下角价格贴纸", "疑似", "数字略微模糊"),
        hit(20, 21, "价格", "¥199", "画面右下角价格贴纸", "确定", reason),
        hit(12, 13, "规格", "500ml", "瓶身标签", "确定", "瓶身可见容量文字"),
    ]
    findings = aggregate(hits)
    assert len(findings) == 3
    assert findings[0].time_range == "00:12-00:15"
    assert findings[0].category == "价格"
    assert findings[0].text == "¥199"
    assert findings[1].category == "规格"
    assert findings[1].time_range == "00:12-00:13"
    assert findings[2].time_range == "00:20-00:21"
    assert findings[2].confidence == "确定"


def test_refold_keeps_boxes():
    first = Finding(
        time_range="00:00-00:01",
        category="价格",
        source="画面",
        text="¥99",
        position="左上",
        confidence="确定",
        reason="看见价格",
        start_sec=0,
        end_sec=1,
        boxes=[{"t": 0.0, "x": 0.05, "y": 0.05, "w": 0.12, "h": 0.08}],
    )
    second = Finding(
        time_range="00:10-00:11",
        category="规格",
        source="画面",
        text="500ml",
        position="瓶身",
        confidence="确定",
        reason="看见规格",
        start_sec=10,
        end_sec=11,
        boxes=[{"t": 10.0, "x": 0.4, "y": 0.4, "w": 0.1, "h": 0.08}],
    )
    folded = refold_findings([first, second])
    assert [item.boxes for item in folded] == [first.boxes, second.boxes]


def test_boxes_stay_out_of_export_and_api():
    finding = Finding(
        time_range="00:01-00:02",
        category="价格",
        source="画面",
        text="¥99",
        position="左上",
        confidence="确定",
        reason="看见价格",
        start_sec=1,
        end_sec=2,
        boxes=[{"t": 1.0, "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.1}],
    )
    assert list(finding.export_dict()) == ["时间点", "类别", "来源", "原文", "位置", "置信度", "判定理由", "备注"]
    assert "boxes" not in finding.model_dump(by_alias=True)


async def test_boxes_survive_the_database(tmp_path):
    database = Database(tmp_path / "box.db")
    await database.connect()
    try:
        await database.conn.execute(
            """
            INSERT INTO jobs (
                id, filename, source_path, status, stage, fps, concurrency, created_at, updated_at
            ) VALUES ('job', 'a.mp4', 'a.mp4', 'done', 'done', 1, 1, 't', 't')
            """
        )
        await database.conn.commit()
        boxed = Finding(
            time_range="00:01-00:02",
            category="价格",
            source="画面",
            text="¥99",
            position="左上",
            confidence="确定",
            reason="看见价格",
            start_sec=1,
            end_sec=2,
            boxes=[{"t": 1.0, "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.1}],
        )
        plain = Finding(
            time_range="00:03-00:04",
            category="规格",
            source="画面",
            text="500ml",
            position="瓶身",
            confidence="确定",
            reason="看见规格",
            start_sec=3,
            end_sec=4,
        )
        await database.replace_findings("job", [boxed, plain])
        loaded = await database.get_findings("job")
        assert loaded[0].boxes == boxed.boxes
        assert loaded[1].boxes is None
    finally:
        await database.close()


async def test_mock_recognizer_returns_a_box():
    recognizer = MockRecognizer()
    hits = await recognizer.recognize(Frame(index=1, start_sec=1.25, end_sec=2.25, path="a.jpg"))
    assert hits[0].boxes == [{"t": 1.25, "x": 0.7, "y": 0.8, "w": 0.25, "h": 0.1}]


def test_rules_keep_the_box():
    hit = _hit(1, 2, box=(0.1, 0.2, 0.3, 0.1))
    kept = apply_rules([hit], DetectionRules())
    assert kept[0].boxes == hit.boxes
