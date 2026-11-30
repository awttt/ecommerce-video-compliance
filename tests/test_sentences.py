"""口播句子单元：按终止标点切开，半句再接回去。"""

from __future__ import annotations

import pytest

from app.core.sentences import build_units, fallback_unit, units_for_finding
from app.core.transcript import SpeechSentence, SpeechWord
from app.schemas import Finding
from tests.speech_audio import make_sentence


def _finding(**overrides) -> Finding:
    payload = {
        "time_range": "00:00-00:01",
        "category": "价格",
        "source": "口播",
        "text": "九十九元",
        "position": "口播内容",
        "confidence": "确定",
        "reason": "口播中明确提及价格",
        "start_sec": 0.0,
        "end_sec": 1.0,
    }
    payload.update(overrides)
    return Finding(**payload)


def test_units_split_on_terminal_punctuation():
    units = build_units([make_sentence("今天特价。九十九元一件！", 0)])
    assert len(units) == 2
    assert units[0].text == "今天特价。"
    assert units[1].text == "九十九元一件！"
    assert units[0].start_sec == pytest.approx(0.0)
    assert units[0].end_sec == pytest.approx(0.8)
    assert units[1].start_sec == pytest.approx(0.8)
    assert units[1].end_sec == pytest.approx(2.0)


def test_units_keep_commas_inside_one_sentence():
    text = "家人们，今天到手价九十九。"
    units = build_units([make_sentence(text, 0)])
    assert len(units) == 1
    assert units[0].text == text


def test_units_merge_segments_without_terminal():
    units = build_units(
        [
            make_sentence("这款面霜，", 0),
            make_sentence("到手只要九十九元。", 1.1),
        ]
    )
    assert len(units) == 1
    assert units[0].start_sec == pytest.approx(0.0)
    assert units[0].end_sec == pytest.approx(2.7)
    assert units[0].terminal is True


def test_units_do_not_merge_across_a_long_gap():
    units = build_units(
        [
            make_sentence("这款面霜，", 0),
            make_sentence("到手只要九十九元。", 1.6),
        ]
    )
    assert len(units) == 2


def test_units_stop_merging_after_twenty_seconds():
    segments = [
        SpeechSentence(
            text="第一段没有句号",
            start_sec=0.0,
            end_sec=9.0,
            words=[SpeechWord(text="第一段没有句号", start_sec=0.0, end_sec=9.0)],
        ),
        SpeechSentence(
            text="第二段没有句号",
            start_sec=9.1,
            end_sec=18.1,
            words=[SpeechWord(text="第二段没有句号", start_sec=9.1, end_sec=18.1)],
        ),
        SpeechSentence(
            text="第三段没有句号",
            start_sec=18.2,
            end_sec=27.2,
            words=[SpeechWord(text="第三段没有句号", start_sec=18.2, end_sec=27.2)],
        ),
    ]
    units = build_units(segments)
    assert len(units) == 2
    assert units[1].text == "第三段没有句号"
    assert units[1].start_sec == pytest.approx(18.2)


def test_units_without_words_use_segment_times():
    units = build_units([SpeechSentence("你好。再见。", 1.0, 3.0, words=[])])
    assert len(units) == 1
    assert units[0].start_sec == pytest.approx(1.0)
    assert units[0].end_sec == pytest.approx(3.0)


def test_units_fall_back_when_words_do_not_match_text():
    sentence = SpeechSentence(
        text="九十九元。好。",
        start_sec=0.0,
        end_sec=5.0,
        words=[
            SpeechWord("99", 0.5, 1.2),
            SpeechWord("元", 1.2, 1.6),
            SpeechWord("好", 1.6, 2.0),
        ],
    )
    units = build_units([sentence])
    assert len(units) == 1
    assert units[0].start_sec == pytest.approx(sentence.words[0].start_sec)
    assert units[0].end_sec == pytest.approx(sentence.words[-1].end_sec)


def test_units_fill_prev_end_and_next_start():
    units = build_units(
        [
            make_sentence("今天特价。", 0),
            make_sentence("九十九元。", 1.0),
            make_sentence("好的。", 3.0),
        ]
    )
    assert [unit.index for unit in units] == [0, 1, 2]
    assert units[0].prev_end is None
    assert units[0].next_start == pytest.approx(units[1].start_sec)
    assert units[1].prev_end == pytest.approx(units[0].end_sec)
    assert units[1].next_start == pytest.approx(units[2].start_sec)
    assert units[2].prev_end == pytest.approx(units[1].end_sec)
    assert units[2].next_start is None


def test_units_attach_trailing_punctuation():
    units = build_units([make_sentence("好的。」", 0)])
    assert len(units) == 1
    assert units[0].text == "好的。」"


def test_long_run_on_sentence_is_split_at_commas():
    text = "老公，你赶紧打开抖音被子固定器双十一送福利，个位数到手一大盒，多少个位数到手一大盒被子固定器上次我就没抢到，领导说双十一名额有限，晚了可就没有了。"
    units = build_units([make_sentence(text, 0)])
    assert len(units) >= 2
    assert "".join(unit.text for unit in units) == text
    for unit in units[:-1]:
        assert unit.text.endswith("，")
    for unit in units:
        assert unit.end_sec > unit.start_sec
    assert [unit.index for unit in units] == list(range(len(units)))
    assert units[0].prev_end is None
    assert units[-1].next_start is None
    for before, after in zip(units, units[1:]):
        assert after.prev_end == pytest.approx(before.end_sec)
        assert before.next_start == pytest.approx(after.start_sec)
    assert units[0].start_sec == pytest.approx(0.0)
    assert units[-1].terminal is True


def test_short_sentence_is_not_split():
    units = build_units([make_sentence("家人们，今天到手价九十。", 0, per_char=0.5)])
    assert len(units) == 1
    assert units[0].end_sec - units[0].start_sec == pytest.approx(5.0)


def test_long_unit_without_words_is_not_split():
    sentence = SpeechSentence("老公，你赶紧打开抖音被子固定器双十一送福利，个位数到手一大盒。", 0.0, 12.0, words=[])
    units = build_units([sentence])
    assert len(units) == 1
    assert units[0].start_sec == pytest.approx(0.0)
    assert units[0].end_sec == pytest.approx(12.0)


def test_long_unit_without_commas_is_not_split():
    units = build_units([make_sentence("好" * 61, 0, per_char=0.2)])
    assert len(units) == 1
    assert units[0].end_sec - units[0].start_sec == pytest.approx(12.2)


def test_units_for_finding_picks_the_overlapping_sentence():
    units = build_units([make_sentence("今天特价。九十九元一件！", 0)])
    found = units_for_finding(_finding(text="九十九元", start_sec=1.0, end_sec=1.4), units)
    assert len(found) == 1
    assert found[0].text == "九十九元一件！"


def test_units_for_finding_returns_both_sentences_across_a_full_stop():
    units = build_units([make_sentence("今天特价。九十九元一件！", 0)])
    found = units_for_finding(_finding(text="特价九十九", start_sec=0.6, end_sec=1.0), units)
    assert [unit.text for unit in found] == ["今天特价。", "九十九元一件！"]


def test_units_for_finding_falls_back_to_the_quote():
    units = build_units([make_sentence("今天特价。九十九元一件！", 0)])
    found = units_for_finding(_finding(text="九十九元", start_sec=50, end_sec=51), units)
    assert len(found) == 1
    assert "九十九元" in found[0].text


def test_fallback_unit_uses_the_saved_sentence_bounds():
    unit = fallback_unit(
        _finding(
            text="这款只要九十九元",
            start_sec=2.2,
            end_sec=3.0,
            sentence_start=2,
            sentence_end=4,
            next_start=4.3,
        )
    )
    assert unit.start_sec == pytest.approx(2)
    assert unit.end_sec == pytest.approx(4)
    assert unit.next_start == pytest.approx(4.3)
