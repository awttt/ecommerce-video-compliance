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
LONG_UNIT_SEC = 10.0
LONG_UNIT_CHARS = 30
CLAUSE_MARKS = frozenset("，、：")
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


def _split_long(unit: SpeechUnit) -> list[SpeechUnit]:
    """一口气念太久、又只有逗号的长单元，在逗号处再切细。"""
    if not unit.words:
        return [unit]
    if unit.end_sec - unit.start_sec <= LONG_UNIT_SEC and len(_MARK.sub("", unit.text)) <= LONG_UNIT_CHARS:
        return [unit]
    text = unit.text
    owners = _owners(
        SpeechSentence(text=text, start_sec=unit.start_sec, end_sec=unit.end_sec, words=list(unit.words))
    )
    if owners is None:
        return [unit]
    cuts: list[int] = []
    spoken = False
    for index, char in enumerate(text):
        if char in CLAUSE_MARKS:
            if spoken:
                cuts.append(index + 1)
            continue
        if not _is_mark(char) and owners[index] is not None:
            spoken = True
    if not cuts:
        return [unit]
    spans: list[tuple[int, int]] = []
    begin = 0
    for stop in cuts:
        spans.append((begin, stop))
        begin = stop
    if begin < len(text):
        spans.append((begin, len(text)))
    pieces: list[SpeechUnit] = []
    for begin, stop in spans:
        indexes = [owners[k] for k in range(begin, stop) if not _is_mark(text[k]) and owners[k] is not None]
        if not indexes:
            continue
        words = unit.words[indexes[0] : indexes[-1] + 1]
        pieces.append(
            SpeechUnit(
                text=text[begin:stop].strip(),
                start_sec=words[0].start_sec,
                end_sec=words[-1].end_sec,
                words=list(words),
                terminal=False,
            )
        )
    if len(pieces) <= 1:
        return [unit]
    pieces[-1].terminal = unit.terminal
    return pieces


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
    units = [piece for unit in units for piece in _split_long(unit)]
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
