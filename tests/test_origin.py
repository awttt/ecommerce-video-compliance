"""命中来源标记：模型判定记 model，词表命中记 rule。"""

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
