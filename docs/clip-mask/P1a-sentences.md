# P1a：口播句子单元

先读 `README.md`。本步只新增一个纯函数模块和它的测试，不接入任何流程。

## 改动清单

- [ ] 新增 `app/core/sentences.py`
- [ ] 新增 `tests/test_sentences.py`

不改其他文件。

## 背景

腾讯云 `ResultDetail` 的一「句」是按停顿切的，常常一段里有好几句话，或者一句话被切成两段。剪辑要的是「从上一个句号后到这个句号」的整句。转写已经存在任务的 `speech_transcript`（`load_sentences` 读成 `list[SpeechSentence]`），每段有 `text`（带标点）和 `words`（词级时间，词文本可能不带标点）。

## 参考实现 `app/core/sentences.py`

签名、常量、字段名不许改。

```python
"""剪辑用的口播句子：按终止标点切开，被停顿拆开的半句接回去。"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from app.core.parsing import locate_quote
from app.core.transcript import SpeechSentence, SpeechWord
from app.schemas import Finding

log = logging.getLogger(__name__)

TERMINALS = frozenset("。！？!?；;…")
CLOSERS = frozenset("”’」』）)】]\"'")
MERGE_GAP = 0.6
MAX_UNIT_SEC = 20.0
_MARK = re.compile(r"[\s，。！？、,.!?;；:：\"'“”‘’（）()【】\[\]…·「」『』《》]")


@dataclass
class SpeechUnit:
    text: str
    start_sec: float
    end_sec: float
    words: list[SpeechWord] = field(default_factory=list)
    terminal: bool = True
    prev_end: float | None = None
    next_start: float | None = None
    index: int = 0


def _is_mark(char: str) -> bool:
    return bool(_MARK.fullmatch(char))


def _owners(sentence: SpeechSentence) -> list[int | None] | None:
    """句子文本每个字符属于第几个词。标点归前一个词。对不上返回 None。"""
    word_chars: list[tuple[str, int]] = []
    for word_index, word in enumerate(sentence.words):
        for char in word.text:
            if not _is_mark(char):
                word_chars.append((char.casefold(), word_index))
    owners: list[int | None] = []
    cursor = 0
    last: int | None = None
    for char in sentence.text:
        if _is_mark(char):
            owners.append(last)
            continue
        if cursor >= len(word_chars) or word_chars[cursor][0] != char.casefold():
            return None
        last = word_chars[cursor][1]
        owners.append(last)
        cursor += 1
    if cursor != len(word_chars):
        return None
    return owners


def _ends_terminal(text: str) -> bool:
    stripped = text.rstrip()
    while stripped and (stripped[-1] in CLOSERS):
        stripped = stripped[:-1].rstrip()
    return bool(stripped) and stripped[-1] in TERMINALS


def _split_segment(sentence: SpeechSentence) -> list[SpeechUnit]:
    text = sentence.text
    whole = SpeechUnit(
        text=text.strip(),
        start_sec=sentence.start_sec,
        end_sec=sentence.end_sec,
        words=list(sentence.words),
        terminal=_ends_terminal(text),
    )
    if not sentence.words:
        return [whole]
    whole.start_sec = sentence.words[0].start_sec
    whole.end_sec = sentence.words[-1].end_sec
    owners = _owners(sentence)
    if owners is None:
        log.warning("口播文字和词级时间对不上，这一段按整段处理")
        return [whole]
    spans: list[tuple[int, int, bool]] = []
    begin = 0
    index = 0
    while index < len(text):
        if text[index] in TERMINALS:
            stop = index + 1
            while stop < len(text) and (text[stop] in TERMINALS or text[stop] in CLOSERS or text[stop].isspace()):
                stop += 1
            spans.append((begin, stop, True))
            begin = stop
            index = stop
            continue
        index += 1
    if begin < len(text):
        spans.append((begin, len(text), False))
    units: list[SpeechUnit] = []
    taken = -1
    for begin, stop, terminal in spans:
        indexes = [owners[k] for k in range(begin, stop) if not _is_mark(text[k]) and owners[k] is not None]
        first = max(indexes[0], taken + 1) if indexes else None
        last = indexes[-1] if indexes else None
        if first is None or last is None or first > last:
            if units:
                units[-1].text += text[begin:stop].strip()
                units[-1].terminal = terminal
            continue
        words = sentence.words[first : last + 1]
        units.append(
            SpeechUnit(
                text=text[begin:stop].strip(),
                start_sec=words[0].start_sec,
                end_sec=words[-1].end_sec,
                words=list(words),
                terminal=terminal,
            )
        )
        taken = last
    return units or [whole]


def _join(head: SpeechUnit, tail: SpeechUnit) -> SpeechUnit:
    return SpeechUnit(
        text=head.text + tail.text,
        start_sec=head.start_sec,
        end_sec=max(head.end_sec, tail.end_sec),
        words=head.words + tail.words,
        terminal=tail.terminal,
    )


def build_units(sentences: list[SpeechSentence]) -> list[SpeechUnit]:
    ordered = sorted((item for item in sentences if item.text.strip()), key=lambda item: (item.start_sec, item.end_sec))
    units: list[SpeechUnit] = []
    for sentence in ordered:
        pieces = _split_segment(sentence)
        if units and pieces:
            prev = units[-1]
            head = pieces[0]
            gap = head.start_sec - prev.end_sec
            if not prev.terminal and gap < MERGE_GAP and head.end_sec - prev.start_sec <= MAX_UNIT_SEC:
                units[-1] = _join(prev, head)
                pieces = pieces[1:]
        units.extend(pieces)
    for index, unit in enumerate(units):
        unit.index = index
        unit.prev_end = units[index - 1].end_sec if index > 0 else None
        unit.next_start = units[index + 1].start_sec if index + 1 < len(units) else None
    return units


def units_for_finding(finding: Finding, units: list[SpeechUnit]) -> list[SpeechUnit]:
    """口播命中落在哪几句。先按时间重叠，对不上再按原文找最近的一句。"""
    hit = [
        unit
        for unit in units
        if finding.start_sec < unit.end_sec - 0.02 and finding.end_sec > unit.start_sec + 0.02
    ]
    if hit:
        return hit
    candidates = [unit for unit in units if locate_quote(unit.text, finding.text)]
    if not candidates:
        return []
    return [min(candidates, key=lambda unit: abs(unit.start_sec - finding.start_sec))]


def fallback_unit(finding: Finding) -> SpeechUnit:
    """旧任务没存转写时，用命中自带的整句时间。"""
    start = finding.sentence_start if finding.sentence_start is not None else finding.start_sec
    end = finding.sentence_end if finding.sentence_end is not None else finding.end_sec
    return SpeechUnit(text=finding.text, start_sec=start, end_sec=end, next_start=finding.next_start, index=-1)
```

## 测试 `tests/test_sentences.py`

测试里写一个造句子的帮助函数：每个非标点字符一个词，每字 0.2 秒，从 `start` 开始连续排；`text` 原样带标点。

```python
def make_sentence(text: str, start: float, per_char: float = 0.2) -> SpeechSentence: ...
```

| 测试名 | 输入 | 断言 |
| --- | --- | --- |
| `test_units_split_on_terminal_punctuation` | `make_sentence("今天特价。九十九元一件！", 0)` | 2 个单元；文字 `"今天特价。"`、`"九十九元一件！"`；第 1 个 0.0–0.8，第 2 个 0.8–2.0 |
| `test_units_keep_commas_inside_one_sentence` | `"家人们，今天到手价九十九。"` | 1 个单元，文字整句 |
| `test_units_merge_segments_without_terminal` | `"这款面霜，"` 从 0 开始；`"到手只要九十九元。"` 从 1.1 开始 | 1 个单元，0.0 到 2.7，`terminal` 为 True |
| `test_units_do_not_merge_across_a_long_gap` | 同上，第二段从 1.6 开始（间隔 0.8） | 2 个单元 |
| `test_units_stop_merging_after_twenty_seconds` | 3 段都不带终止标点，每段 9 秒，间隔 0.1 | 第三段不再并入，得到 2 个单元 |
| `test_units_without_words_use_segment_times` | `SpeechSentence("你好。再见。", 1.0, 3.0)`，`words=[]` | 1 个单元，1.0–3.0 |
| `test_units_fall_back_when_words_do_not_match_text` | 文本 `"九十九元。好。"`，词文本故意写成 `"99元好"` | 1 个单元，起止等于第一个词起点和最后一个词终点 |
| `test_units_fill_prev_end_and_next_start` | 3 句 | 中间一句的 `prev_end`、`next_start` 等于邻句起止；首句 `prev_end is None`；末句 `next_start is None`；`index` 是 0、1、2 |
| `test_units_attach_trailing_punctuation` | `"好的。」"` | 1 个单元，文字 `"好的。」"` |
| `test_units_for_finding_picks_the_overlapping_sentence` | 两句 0–0.8、0.8–2.0；命中 1.0–1.4 | 只返回第 2 句 |
| `test_units_for_finding_returns_both_sentences_across_a_full_stop` | 命中 0.6–1.0 | 返回 2 句 |
| `test_units_for_finding_falls_back_to_the_quote` | 命中时间 50–51（对不上），原文 `"九十九元"` | 返回含这四个字的那句 |
| `test_fallback_unit_uses_the_saved_sentence_bounds` | `Finding(sentence_start=2, sentence_end=4, next_start=4.3, ...)` | 2–4，`next_start == 4.3` |
