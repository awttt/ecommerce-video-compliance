"""口播整句删除段，以及按帧渲染后的音画。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app.core.editor import keeps_for, plan_speech_cuts, render_clean_video, snap_seconds
from app.core.ffmpeg import probe_frame_times, probe_video
from app.core.pipeline import manual_review_hit
from app.core.sentences import build_units
from app.core.speech_bounds import HOP, envelope_from_pcm
from app.core.transcript import SpeechSentence, SpeechWord
from app.schemas import Finding
from tests.media import ffmpeg_bin, has_encoder
from tests.speech_audio import make_sentence, make_speech_video

pytest.importorskip("numpy")


def _oral(**overrides) -> Finding:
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


def _three() -> list:
    return build_units(
        [
            make_sentence("大家好欢迎来到直播间。", 0),
            make_sentence("今天到手价九十九元。", 3.0),
            make_sentence("喜欢的点个关注。", 6.0),
        ]
    )


def _quote_bounds(unit, quote: str) -> tuple[float, float]:
    spoken = "".join(word.text for word in unit.words)
    at = spoken.find(quote)
    assert at >= 0
    words = unit.words[at : at + len(quote)]
    return words[0].start_sec, words[-1].end_sec


def test_plan_removes_the_whole_sentence():
    units = _three()
    start, end = _quote_bounds(units[1], "九十九元")
    planned = plan_speech_cuts(10, [_oral(start_sec=start, end_sec=end)], units, None, [])
    assert len(planned) == 1
    assert planned[0].start_sec == pytest.approx((units[0].end_sec + units[1].start_sec) / 2)
    assert planned[0].end_sec == pytest.approx((units[1].end_sec + units[2].start_sec) / 2)
    assert planned[0].method_start == "timestamp"
    assert planned[0].method_end == "timestamp"
    assert planned[0].unit_text == "今天到手价九十九元。"


def test_picture_findings_are_not_cut():
    picture = _oral(source="画面", text="¥199", position="画面右下角")
    assert plan_speech_cuts(10, [picture], _three(), None, []) == []


def test_manual_review_rows_are_not_cut():
    review = manual_review_hit(0, 1, "模型没有返回可解析的 JSON")
    from app.core.aggregate import aggregate

    findings = aggregate([review])
    assert plan_speech_cuts(10, findings, _three(), None, []) == []


def test_adjacent_sentences_become_one_cut():
    units = _three()
    first_start, first_end = _quote_bounds(units[1], "九十九元")
    second_start, second_end = _quote_bounds(units[2], "点个关注")
    planned = plan_speech_cuts(
        10,
        [
            _oral(text="九十九元", start_sec=first_start, end_sec=first_end),
            _oral(text="点个关注", start_sec=second_start, end_sec=second_end, category="品牌"),
        ],
        units,
        None,
        [],
    )
    assert len(planned) == 1
    assert planned[0].start_sec == pytest.approx(2.5)
    assert planned[0].end_sec == pytest.approx(units[2].end_sec + 0.05)


def test_two_findings_in_one_sentence_give_one_cut():
    units = _three()
    price_start, price_end = _quote_bounds(units[1], "九十九")
    tail_start, tail_end = _quote_bounds(units[1], "元")
    planned = plan_speech_cuts(
        10,
        [
            _oral(text="九十九", start_sec=price_start, end_sec=price_end),
            _oral(text="元", start_sec=tail_start, end_sec=tail_end),
        ],
        units,
        None,
        [],
    )
    assert len(planned) == 1


def test_quote_across_a_full_stop_cuts_both_sentences():
    units = _three()
    planned = plan_speech_cuts(
        10,
        [
            _oral(
                text="间今",
                start_sec=units[0].words[-1].start_sec,
                end_sec=units[1].words[0].end_sec,
            )
        ],
        units,
        None,
        [],
    )
    assert len(planned) == 1
    assert planned[0].start_sec <= units[0].start_sec
    assert planned[0].end_sec >= units[1].end_sec
    assert "大家好欢迎来到直播间。" in planned[0].unit_text
    assert "今天到手价九十九元。" in planned[0].unit_text


def test_old_jobs_without_transcript_use_the_saved_sentence():
    finding = _oral(
        text="今天到手价九十九元。",
        start_sec=3.4,
        end_sec=4.2,
        sentence_start=3.0,
        sentence_end=5.0,
        next_start=6.0,
    )
    planned = plan_speech_cuts(10, [finding], [], None, [])
    assert len(planned) == 1
    assert planned[0].start_sec <= 3.0
    assert planned[0].end_sec >= 5.0


def test_manual_seconds_snap_to_the_nearest_frame():
    frames = [index / 30 for index in range(90)]
    assert snap_seconds(1.01, frames, 3.0) == pytest.approx(1.0)
    assert snap_seconds(0, frames, 3.0) == pytest.approx(0)
    assert snap_seconds(3.0, frames, 3.0) == pytest.approx(3.0)


def test_rule_hits_do_not_cut():
    units = _three()
    start, end = _quote_bounds(units[1], "九十九元")
    planned = plan_speech_cuts(
        10,
        [_oral(origin="rule", start_sec=start, end_sec=end)],
        units,
        None,
        [],
    )
    assert planned == []


def test_rule_hits_are_ignored_when_a_model_hit_shares_the_sentence():
    units = _three()
    model_start, model_end = _quote_bounds(units[1], "九十九")
    rule_start, rule_end = _quote_bounds(units[1], "元")
    planned = plan_speech_cuts(
        10,
        [
            _oral(text="九十九", start_sec=model_start, end_sec=model_end),
            _oral(text="元", origin="rule", start_sec=rule_start, end_sec=rule_end),
        ],
        units,
        None,
        [],
    )
    assert len(planned) == 1
    assert planned[0].triggers == ["九十九"]


def test_sentences_one_second_apart_are_separate_cuts():
    # 无 envelope 时相邻句的删除段会在两句间隔的中点相接，并被重叠合并吃掉。
    # 真正会留下两段的是命中之间还隔着没有命中的句子。
    units = _three()
    first_start, first_end = _quote_bounds(units[0], "欢迎")
    second_start, second_end = _quote_bounds(units[2], "点个关注")
    planned = plan_speech_cuts(
        10,
        [
            _oral(text="欢迎", start_sec=first_start, end_sec=first_end),
            _oral(text="点个关注", start_sec=second_start, end_sec=second_end),
        ],
        units,
        None,
        [],
    )
    assert len(planned) == 2
    assert planned[1].start_sec > planned[0].end_sec


def test_touching_sentences_merge_into_one_cut():
    units = build_units(
        [
            make_sentence("大家好欢迎来到直播间。", 0),
            make_sentence("今天到手价九十九元。", 2.05),
        ]
    )
    assert units[1].start_sec - units[0].end_sec == pytest.approx(0.05)
    first_start, first_end = _quote_bounds(units[0], "欢迎")
    second_start, second_end = _quote_bounds(units[1], "九十九元")
    planned = plan_speech_cuts(
        10,
        [
            _oral(text="欢迎", start_sec=first_start, end_sec=first_end),
            _oral(text="九十九元", start_sec=second_start, end_sec=second_end),
        ],
        units,
        None,
        [],
    )
    assert len(planned) == 1


def test_triggers_list_the_model_hits():
    units = _three()
    price_start, price_end = _quote_bounds(units[1], "九十九")
    tail_start, tail_end = _quote_bounds(units[1], "元")
    planned = plan_speech_cuts(
        10,
        [
            _oral(text="九十九", start_sec=price_start, end_sec=price_end),
            _oral(text="元", start_sec=tail_start, end_sec=tail_end),
        ],
        units,
        None,
        [],
    )
    assert len(planned) == 1
    assert planned[0].triggers == ["九十九", "元"]


def _sentences_for(bounds: list[tuple[float, float]], counts: list[int]) -> list[SpeechSentence]:
    sentences: list[SpeechSentence] = []
    for (start, _end), count in zip(bounds, counts):
        words: list[SpeechWord] = []
        cursor = start
        for _ in range(count):
            words.append(SpeechWord("啊", cursor, cursor + 0.18))
            cursor += 0.18
        sentences.append(SpeechSentence("啊" * count + "。", start, cursor, words))
    return sentences


def _finding_for(sentence: SpeechSentence) -> Finding:
    return _oral(
        text=sentence.text,
        start_sec=sentence.start_sec + 0.02,
        end_sec=sentence.end_sec - 0.02,
        sentence_start=sentence.start_sec,
        sentence_end=sentence.end_sec,
    )


def _decode_pcm(path: Path) -> bytes:
    binary = shutil.which("ffmpeg")
    assert binary
    result = subprocess.run(
        [
            binary,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(path),
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "s16le",
            "-",
        ],
        check=True,
        capture_output=True,
    )
    return result.stdout


def _loud_runs(env) -> list[tuple[float, float]]:
    assert env is not None and env.threshold is not None
    runs: list[tuple[float, float]] = []
    begin: int | None = None
    last = len(env.db) - 1
    for index in range(last + 2):
        loud = index <= last and float(env.db[index]) > env.threshold
        if loud and begin is None:
            begin = index
        elif not loud and begin is not None:
            start = env.time_at(begin) - HOP / 2
            stop = env.time_at(index - 1) + HOP / 2
            if stop - start >= 0.05:
                runs.append((start, stop))
            begin = None
    return runs


def _read_frame_count(path: Path) -> int:
    binary = shutil.which("ffprobe")
    assert binary
    result = subprocess.run(
        [
            binary,
            "-v",
            "error",
            "-count_frames",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=nb_read_frames",
            "-of",
            "default=nokey=1:noprint_wrappers=1",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return int(result.stdout.strip())


def _stream_durations(path: Path) -> dict[str, float]:
    binary = shutil.which("ffprobe")
    assert binary
    result = subprocess.run(
        [
            binary,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,duration",
            "-of",
            "json",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    durations: dict[str, float] = {}
    for stream in json.loads(result.stdout).get("streams") or []:
        kind = str(stream.get("codec_type") or "")
        if kind in durations:
            continue
        try:
            durations[kind] = float(stream["duration"])
        except (KeyError, TypeError, ValueError):
            continue
    return durations


def _frames_inside(frame_times: list[float], keeps: list[tuple[float, float]], duration: float) -> int:
    count = 0
    for stamp in frame_times:
        for start, end in keeps:
            if abs(end - duration) <= 0.001:
                if start <= stamp <= duration + 1e-6:
                    count += 1
                    break
            elif start <= stamp < end:
                count += 1
                break
    return count


@pytest.mark.skipif(ffmpeg_bin() is None or not has_encoder("libx264"), reason="需要带 libx264 的 ffmpeg")
async def test_rendered_audio_keeps_the_neighbours_whole(tmp_path: Path):
    layout = [("gap", 1), ("say", 6), ("gap", 0.15), ("say", 5), ("gap", 0.15), ("say", 6), ("gap", 1)]
    source = tmp_path / "speech.mp4"
    bounds = make_speech_video(source, layout, music=True)
    counts = [6, 5, 6]
    sentences = _sentences_for(bounds, counts)
    units = build_units(sentences)
    probe = await probe_video(source)
    frames = await probe_frame_times(source, probe.start_time)
    from app.core.speech_bounds import load_envelope

    envelope = await load_envelope(source)
    planned = plan_speech_cuts(probe.duration, [_finding_for(sentences[1])], units, envelope, frames)
    assert len(planned) == 1
    keeps = keeps_for(probe.duration, [(planned[0].start_sec, planned[0].end_sec)])
    output = tmp_path / "clean.mp4"
    await render_clean_video(source, output, keeps, probe, frames)
    env = envelope_from_pcm(_decode_pcm(output))
    runs = _loud_runs(env)
    assert len(runs) == 2
    expected = [bounds[0][1] - bounds[0][0], bounds[2][1] - bounds[2][0]]
    for run, length in zip(runs, expected):
        assert run[1] - run[0] == pytest.approx(length, abs=0.03)


@pytest.mark.skipif(ffmpeg_bin() is None or not has_encoder("libx264"), reason="需要带 libx264 的 ffmpeg")
async def test_rendered_frame_count_matches_the_plan(tmp_path: Path):
    layout = [("gap", 1), ("say", 6), ("gap", 0.15), ("say", 5), ("gap", 0.15), ("say", 6), ("gap", 1)]
    source = tmp_path / "speech.mp4"
    bounds = make_speech_video(source, layout, music=True)
    sentences = _sentences_for(bounds, [6, 5, 6])
    units = build_units(sentences)
    probe = await probe_video(source)
    frames = await probe_frame_times(source, probe.start_time)
    from app.core.speech_bounds import load_envelope

    envelope = await load_envelope(source)
    planned = plan_speech_cuts(probe.duration, [_finding_for(sentences[1])], units, envelope, frames)
    keeps = keeps_for(probe.duration, [(item.start_sec, item.end_sec) for item in planned])
    output = tmp_path / "clean.mp4"
    await render_clean_video(source, output, keeps, probe, frames)
    assert _read_frame_count(output) == _frames_inside(frames, keeps, probe.duration)


@pytest.mark.skipif(ffmpeg_bin() is None or not has_encoder("libx264"), reason="需要带 libx264 的 ffmpeg")
async def test_rendered_audio_and_video_stay_in_sync(tmp_path: Path):
    layout: list[tuple[str, float]] = [("gap", 0.3)]
    counts: list[int] = []
    for index in range(9):
        layout.append(("say", 4))
        counts.append(4)
        layout.append(("gap", 0.15 if index < 8 else 0.3))
    source = tmp_path / "speech.mp4"
    bounds = make_speech_video(source, layout, music=True)
    sentences = _sentences_for(bounds, counts)
    units = build_units(sentences)
    findings = [_finding_for(sentences[index]) for index in range(0, 9, 2)]
    probe = await probe_video(source)
    frames = await probe_frame_times(source, probe.start_time)
    from app.core.speech_bounds import load_envelope

    envelope = await load_envelope(source)
    planned = plan_speech_cuts(probe.duration, findings, units, envelope, frames)
    assert len(planned) == 5
    keeps = keeps_for(probe.duration, [(item.start_sec, item.end_sec) for item in planned])
    output = tmp_path / "clean.mp4"
    await render_clean_video(source, output, keeps, probe, frames)
    durations = _stream_durations(output)
    assert abs(durations["audio"] - durations["video"]) < 0.05
