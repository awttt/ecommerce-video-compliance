"""命中来源标记：模型判定记 model，词表命中记 rule。导入原路径另测。"""

from app.core.aggregate import aggregate
from app.core.rules import apply_rules
from app.core.transcript import SpeechSentence, SpeechWord
from app.schemas import DetectionRules, Finding, PhraseRule, RawHit

MODEL_COLUMNS = ["时间点", "类别", "来源", "原文", "位置", "置信度", "判定理由", "备注"]


def _speech_hit(text: str, start: float, end: float, origin: str = "model") -> RawHit:
    return RawHit(
        start_sec=start,
        end_sec=end,
        category="价格",
        text=text,
        position="口播内容",
        confidence="确定",
        reason="口播中明确提及价格",
        source="口播",
        origin=origin,
    )


def test_phrase_hits_are_marked_rule():
    sentence = SpeechSentence(
        "这款九十九元到手赶紧抢",
        1.0,
        3.0,
        words=[
            SpeechWord("这款", 1.0, 1.5),
            SpeechWord("九十九元", 1.5, 2.2),
            SpeechWord("到手", 2.2, 2.5),
            SpeechWord("赶紧抢", 2.5, 3.0),
        ],
    )
    rules = DetectionRules(
        extra_phrases=[PhraseRule(text="到手", category="价格", source="口播")],
        categories=["价格", "规格", "品牌", "夸大宣传"],
    )
    result = apply_rules([_speech_hit("九十九元", 1.5, 2.2)], rules, [sentence])
    by_text = {item.text: item for item in result}
    assert by_text["九十九元"].origin == "model"
    assert by_text["到手"].origin == "rule"


def test_aggregate_keeps_model_origin():
    findings = aggregate(
        [
            _speech_hit("九十九元", 0, 1, origin="model"),
            _speech_hit("九十九元", 1.01, 2, origin="rule"),
        ]
    )
    assert len(findings) == 1
    assert findings[0].origin == "model"


def test_aggregate_rule_only_stays_rule():
    findings = aggregate(
        [
            _speech_hit("九十九元", 0, 1, origin="rule"),
            _speech_hit("九十九元", 1.01, 2, origin="rule"),
        ]
    )
    assert len(findings) == 1
    assert findings[0].origin == "rule"


def test_export_columns_unchanged():
    finding = Finding(
        time_range="00:00-00:01",
        category="价格",
        text="九十九元",
        position="口播内容",
        confidence="确定",
        reason="口播中明确提及价格",
        origin="rule",
    )
    exported = finding.export_dict()
    assert list(exported.keys()) == MODEL_COLUMNS
    assert "origin" not in exported


from pathlib import Path

from app.core.origin import consume_drop_records, expand_import_paths, remember_origin


def test_remember_origin_keeps_the_matching_file_outside_data(tmp_path, monkeypatch):
    monkeypatch.setenv("EVC_DATA_DIR", str(tmp_path / "data"))
    from app.paths import reset_paths_cache

    reset_paths_cache()
    original = tmp_path / "导入" / "片子.mp4"
    original.parent.mkdir()
    original.write_bytes(b"x")
    assert remember_origin("片子.mp4", str(original)) == str(original.resolve())
    assert remember_origin("另一段.mp4", str(original)) == ""
    inside = tmp_path / "data" / "videos" / "job" / "片子.mp4"
    inside.parent.mkdir(parents=True)
    inside.write_bytes(b"x")
    assert remember_origin("片子.mp4", str(inside)) == ""
    assert remember_origin("片子.mp4", "") == ""


def test_expand_import_paths_walks_a_folder_and_skips_hidden(tmp_path, monkeypatch):
    monkeypatch.setenv("EVC_DATA_DIR", str(tmp_path / "data"))
    from app.paths import reset_paths_cache

    reset_paths_cache()
    root = tmp_path / "素材"
    nested = root / "子目录"
    nested.mkdir(parents=True)
    (root / "封面.mp4").write_bytes(b"a")
    (nested / "口播.mov").write_bytes(b"b")
    (root / ".hidden.mp4").write_bytes(b"c")
    (root / "说明.txt").write_bytes(b"d")
    (root / "__MACOSX").mkdir()
    (root / "__MACOSX" / "封面.mp4").write_bytes(b"e")
    found, error = expand_import_paths([str(root), str(root / "封面.mp4")])
    assert error == ""
    assert {label for _path, label in found} == {"素材/封面.mp4", "素材/子目录/口播.mov"}
    assert len(found) == 2


def test_consume_drop_records_normalizes_file_urls(tmp_path):
    video = tmp_path / "片子.mp4"
    video.write_bytes(b"x")
    folder = tmp_path / "素材"
    folder.mkdir()
    records = [
        ("片子.mp4", video.as_uri()),
        ("素材", str(folder)),
        ("gone.mp4", str(tmp_path / "gone.mp4")),
    ]
    found = consume_drop_records(records)
    assert found == [
        {"path": str(video), "kind": "file"},
        {"path": str(folder), "kind": "dir"},
    ]
