"""按命中时间段切除画面并重新拼接。

这是「一键生成无违规视频」的剪辑入口。检测结果只提供时间区间，
真正的编码放在这里，避免和识别流水线缠在一起。
"""

from __future__ import annotations

import asyncio
import logging
import statistics
from bisect import bisect_left
from dataclasses import dataclass, field
from pathlib import Path

from app.core.ffmpeg import (
    FFmpegError,
    VideoProbe,
    decode_bytes,
    ffmpeg_slot,
    filter_script_args,
    has_filter,
    resolve_bin,
    spawn_process,
    thread_args,
)
from app.core.mask_render import build_mask_chain
from app.core.sentences import SpeechUnit, fallback_unit, units_for_finding
from app.core.speech_bounds import Envelope, end_boundary, snap_to_frame, start_boundary
from app.schemas import Finding, is_manual_review

log = logging.getLogger(__name__)


class EditorError(RuntimeError):
    pass


_MIN_CUT = 0.05
_MAX_CUTS = 200
UNIT_MERGE_GAP = 0.15
_MAX_TRIGGERS = 5


@dataclass
class PlannedCut:
    start_sec: float
    end_sec: float
    method_start: str
    method_end: str
    unit_text: str
    triggers: list[str] = field(default_factory=list)


def merge_intervals(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged: list[tuple[float, float]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end + 1e-3:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def keeps_for(
    duration: float,
    cuts: list[tuple[float, float]],
    min_keep: float = 0.12,
) -> list[tuple[float, float]]:
    """由已经合并、按时间排好的删除段得到保留段。"""
    keeps: list[tuple[float, float]] = []
    cursor = 0.0
    for start, end in cuts:
        if start - cursor >= min_keep:
            keeps.append((round(cursor, 3), round(start, 3)))
        cursor = max(cursor, end)
    if duration - cursor >= min_keep:
        keeps.append((round(cursor, 3), round(duration, 3)))
    return keeps


def normalize_cuts(
    duration: float,
    cuts: list[tuple[float, float]],
    min_keep: float = 0.12,
    *,
    require_keep: bool = True,
) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """收动手改的删除段。只夹取、合并，不再加画面边距或口播句尾。"""
    if duration <= 0:
        raise EditorError("视频时长无效，无法剪辑")
    if len(cuts) > _MAX_CUTS:
        raise EditorError("删除段不能超过 200 条")
    cleaned: list[tuple[float, float]] = []
    for start, end in cuts:
        start = max(0.0, min(float(start), duration))
        end = max(0.0, min(float(end), duration))
        if end < start:
            start, end = end, start
        if end - start < _MIN_CUT:
            continue
        cleaned.append((round(start, 3), round(end, 3)))
    merged = merge_intervals(cleaned)
    keeps = keeps_for(duration, merged, min_keep)
    if require_keep and not keeps:
        raise EditorError("删除段盖住了整段视频，没有可保留的画面")
    return merged, keeps


def cuttable_findings(findings: list[Finding]) -> list[Finding]:
    """解析失败的托底行只给人工看，不参与删除段。"""
    return [item for item in findings if not is_manual_review(item.category)]


def _merge_triggers(first: list[str], second: list[str]) -> list[str]:
    """合并触发命中原文，去重按出现顺序，最多 5 条。"""
    texts: list[str] = []
    for text in [*first, *second]:
        if not text or text in texts:
            continue
        texts.append(text)
        if len(texts) >= _MAX_TRIGGERS:
            break
    return texts


def _group_triggers(group: list[SpeechUnit], speech: list[Finding]) -> list[str]:
    """该组时间区间内的模型命中原文，去重按时间顺序，最多 5 条。"""
    start, end = group[0].start_sec, group[-1].end_sec
    inside = sorted(
        (
            item
            for item in speech
            if item.start_sec >= start - 1e-3 and item.end_sec <= end + 1e-3
        ),
        key=lambda item: item.start_sec,
    )
    return _merge_triggers([item.text for item in inside], [])


def plan_speech_cuts(
    duration: float,
    findings: list[Finding],
    units: list[SpeechUnit],
    envelope: Envelope | None,
    frame_times: list[float],
) -> list[PlannedCut]:
    """口播命中删掉所在的整句。画面命中不产生删除段。词表命中只标记，不剪。"""
    speech = [
        item
        for item in cuttable_findings(findings)
        if item.source == "口播" and item.origin != "rule"
    ]
    chosen: dict[int, SpeechUnit] = {}
    extra: list[SpeechUnit] = []
    for finding in speech:
        hit = units_for_finding(finding, units) if units else []
        if hit:
            for unit in hit:
                chosen[unit.index] = unit
        else:
            extra.append(fallback_unit(finding))
    groups: list[list[SpeechUnit]] = []
    current: list[SpeechUnit] = []
    for index in sorted(chosen):
        unit = chosen[index]
        if current and (
            unit.index != current[-1].index + 1
            or unit.start_sec - current[-1].end_sec > UNIT_MERGE_GAP
        ):
            groups.append(current)
            current = []
        current.append(unit)
    if current:
        groups.append(current)
    groups.extend([unit] for unit in extra)
    planned: list[PlannedCut] = []
    for group in groups:
        first, last = group[0], group[-1]
        opening = start_boundary(envelope, first.start_sec, first.prev_end)
        closing = end_boundary(envelope, last.end_sec, last.next_start, duration)
        start = min(max(snap_to_frame(opening, frame_times), 0.0), duration)
        end = min(max(snap_to_frame(closing, frame_times), 0.0), duration)
        method_start = opening.method
        method_end = closing.method
        if end - start < _MIN_CUT:
            start, end = first.start_sec, last.end_sec
            method_start = "timestamp"
            method_end = "timestamp"
        planned.append(
            PlannedCut(
                start_sec=start,
                end_sec=end,
                method_start=method_start,
                method_end=method_end,
                unit_text="".join(unit.text for unit in group)[:200],
                triggers=_group_triggers(group, speech),
            )
        )
    planned.sort(key=lambda item: item.start_sec)
    merged: list[PlannedCut] = []
    for item in planned:
        if merged and item.start_sec <= merged[-1].end_sec + 1e-3:
            previous = merged[-1]
            merged[-1] = PlannedCut(
                start_sec=previous.start_sec,
                end_sec=max(previous.end_sec, item.end_sec),
                method_start=previous.method_start,
                method_end=item.method_end,
                unit_text=previous.unit_text + item.unit_text,
                triggers=_merge_triggers(previous.triggers, item.triggers),
            )
            continue
        merged.append(item)
    rounded = [
        PlannedCut(
            start_sec=round(item.start_sec, 3),
            end_sec=round(item.end_sec, 3),
            method_start=item.method_start,
            method_end=item.method_end,
            unit_text=item.unit_text,
            triggers=item.triggers,
        )
        for item in merged
    ]
    if len(rounded) > _MAX_CUTS:
        raise EditorError("删除段不能超过 200 条")
    return rounded


def snap_seconds(sec: float, frame_times: list[float], duration: float) -> float:
    """手改的秒数吸附到最近的帧起点。0 和片尾保持原样。frame_times 为空时原样返回。"""
    if not frame_times or sec <= 0 or sec >= duration:
        return sec
    at = bisect_left(frame_times, sec)
    near = frame_times[max(0, at - 1) : at + 1]
    if not near:
        return sec
    return min(near, key=lambda item: (abs(item - sec), item))


def _half_frame(frame_times: list[float]) -> float:
    if len(frame_times) < 2:
        return 0.5 / 30
    gaps = [frame_times[index + 1] - frame_times[index] for index in range(len(frame_times) - 1)]
    return 0.5 * statistics.median(gaps)


def _video_start(sec: float, frame_times: list[float], half: float) -> float:
    """保留段起点换成视频 trim。正好落在帧上时等于该帧再往前半帧。"""
    later = [item for item in frame_times if item >= sec - 1e-4]
    if not later:
        return sec - half
    return later[0] - half


def _video_end(sec: float, frame_times: list[float], half: float) -> float:
    """保留段终点换成视频 trim。正好落在帧上时等于该帧再往前半帧。"""
    earlier = [item for item in frame_times if item < sec - 1e-4]
    if not earlier:
        return sec - half
    return earlier[-1] + half


def _filter_graph(
    keeps: list[tuple[float, float]],
    has_audio: bool,
    *,
    start_time: float,
    frame_times: list[float],
    duration: float,
    display_width: int,
    display_height: int,
    masks: list[dict] | tuple = (),
    sticker_inputs: dict[str, int] | None = None,
    has_gblur: bool = False,
) -> str:
    half = _half_frame(frame_times)
    mask_parts, label = build_mask_chain(
        list(masks),
        display_w=display_width,
        display_h=display_height,
        start_time=start_time,
        half=half,
        has_gblur=has_gblur,
        sticker_inputs=sticker_inputs or {},
    )
    parts: list[str] = list(mask_parts)
    if label != "0:v" and len(keeps) > 1:
        parts.append(f"[{label}]split={len(keeps)}" + "".join(f"[vk{index}]" for index in range(len(keeps))))
    video_labels: list[str] = []
    audio_labels: list[str] = []
    for index, (start, end) in enumerate(keeps):
        # 视频按保留段原来的起止决定哪一帧还在段内。先吸附再减半帧时，
        # 毫秒取整会把刚好落在段内的边界帧排除。
        video_start = start
        video_end = end
        start = snap_seconds(start, frame_times, duration)
        end = snap_seconds(end, frame_times, duration)
        # 音画用同一组秒数：音频也按视频 trim 的半帧补偿取，避免每段差半帧并累积
        a_start = _video_start(video_start, frame_times, half) if video_start > 0 else 0.0
        a_end = _video_end(video_end, frame_times, half) if video_end < duration else duration
        if label == "0:v":
            source_label = "0:v"
        elif len(keeps) == 1:
            source_label = label
        else:
            source_label = f"vk{index}"
        video = f"[{source_label}]trim"
        video_bits: list[str] = []
        if video_start > 0:
            video_bits.append(f"start={a_start + start_time:.6f}")
        if video_end < duration:
            video_bits.append(f"end={a_end + start_time:.6f}")
        if video_bits:
            video += "=" + ":".join(video_bits)
        video += f",setpts=PTS-STARTPTS[v{index}]"
        parts.append(video)
        video_labels.append(f"[v{index}]")
        if has_audio:
            audio = (
                f"[0:a]atrim=start={a_start + start_time:.6f}:end={a_end + start_time:.6f},"
                "asetpts=PTS-STARTPTS"
            )
            if a_start > 0:
                audio += ",afade=t=in:st=0:d=0.008"
            if a_end < duration:
                audio += f",afade=t=out:st={a_end - a_start - 0.008:.6f}:d=0.008"
            audio += f"[a{index}]"
            parts.append(audio)
            audio_labels.append(f"[a{index}]")
    if has_audio:
        paired = "".join(video + audio for video, audio in zip(video_labels, audio_labels))
        parts.append(f"{paired}concat=n={len(keeps)}:v=1:a=1[outv][outa]")
    else:
        parts.append(f"{''.join(video_labels)}concat=n={len(keeps)}:v=1:a=0[outv]")
    return ";".join(parts)


async def render_clean_video(
    source: Path,
    output: Path,
    keeps: list[tuple[float, float]],
    probe: VideoProbe,
    frame_times: list[float],
    *,
    masks=(),
    sticker_paths: dict[str, Path] | None = None,
) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    blur = await has_filter("gblur")
    try:
        await _render(
            source,
            output,
            keeps,
            has_audio=probe.has_audio,
            start_time=probe.start_time,
            frame_times=frame_times,
            duration=probe.duration,
            display_width=probe.display_width,
            display_height=probe.display_height,
            masks=masks,
            sticker_paths=sticker_paths,
            has_gblur=blur,
        )
    except FFmpegError:
        if not probe.has_audio:
            raise
        await _render(
            source,
            output,
            keeps,
            has_audio=False,
            start_time=probe.start_time,
            frame_times=frame_times,
            duration=probe.duration,
            display_width=probe.display_width,
            display_height=probe.display_height,
            masks=masks,
            sticker_paths=sticker_paths,
            has_gblur=blur,
        )


def _sticker_inputs(masks, sticker_paths: dict[str, Path] | None) -> tuple[dict[str, int], list[Path]]:
    paths = sticker_paths or {}
    inputs: dict[str, int] = {}
    files: list[Path] = []
    next_index = 1
    for mask in masks:
        if not mask.get("enabled", True) or mask.get("style") != "sticker":
            continue
        sticker = str(mask.get("sticker") or "")
        if not sticker or sticker.startswith("builtin:"):
            continue
        path = paths.get(sticker)
        if path is None:
            continue
        inputs[str(mask.get("id"))] = next_index
        files.append(Path(path))
        next_index += 1
    return inputs, files


async def _render(
    source: Path,
    output: Path,
    keeps: list[tuple[float, float]],
    *,
    has_audio: bool,
    start_time: float,
    frame_times: list[float],
    duration: float,
    display_width: int = 0,
    display_height: int = 0,
    masks=(),
    sticker_paths: dict[str, Path] | None = None,
    has_gblur: bool = False,
) -> None:
    sticker_inputs, sticker_files = _sticker_inputs(masks, sticker_paths)
    graph = _filter_graph(
        keeps,
        has_audio,
        start_time=start_time,
        frame_times=frame_times,
        duration=duration,
        display_width=display_width,
        display_height=display_height,
        masks=list(masks),
        sticker_inputs=sticker_inputs,
        has_gblur=has_gblur,
    )
    script = output.with_suffix(".filter.txt")
    script.write_text(graph, encoding="utf-8")
    try:
        await _encode(
            source,
            output,
            script,
            has_audio=has_audio,
            sticker_files=sticker_files,
        )
    finally:
        script.unlink(missing_ok=True)


async def _encode(
    source: Path,
    output: Path,
    script: Path,
    *,
    has_audio: bool,
    sticker_files: list[Path],
) -> None:
    cmd = [
        resolve_bin("ffmpeg"),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        *thread_args(),
        "-i",
        str(source),
    ]
    for path in sticker_files:
        cmd.extend(["-loop", "1", "-i", str(path)])
    cmd.extend(
        [
            *(await filter_script_args(script)),
            "-map",
            "[outv]",
        ]
    )
    if has_audio:
        cmd.extend(["-map", "[outa]", "-c:a", "aac"])
    cmd.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "22",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            *thread_args(),
            str(output),
        ]
    )
    async with ffmpeg_slot():
        proc = await spawn_process(*cmd, stdout=asyncio.subprocess.DEVNULL)
        _, stderr = await proc.communicate()
    if proc.returncode != 0:
        detail = decode_bytes(stderr).strip()
        raise FFmpegError(detail or f"ffmpeg 剪辑失败，退出码 {proc.returncode}")
