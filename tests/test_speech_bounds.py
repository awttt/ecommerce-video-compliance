"""口播切点落在句间停顿、能量谷，或退回时间戳。"""

from __future__ import annotations

import pytest

pytest.importorskip("numpy")
import numpy as np

from app.core.speech_bounds import (
    Boundary,
    end_boundary,
    envelope_from_pcm,
    snap_to_frame,
    start_boundary,
)
from tests.speech_audio import synth_speech

SAMPLE_RATE = 16000


def _layout(gap: float, gap2: float | None = None) -> list[tuple[str, float]]:
    second = gap if gap2 is None else gap2
    items: list[tuple[str, float]] = [("gap", 1.0), ("say", 6)]
    if gap > 0:
        items.append(("gap", gap))
    items.append(("say", 5))
    if second > 0:
        items.append(("gap", second))
    items.extend([("say", 6), ("gap", 1.0)])
    return items


def _envelope(layout: list[tuple[str, float]], *, music: bool = False):
    pcm, bounds = synth_speech(layout, music=music)
    env = envelope_from_pcm(pcm)
    assert env is not None
    return env, bounds


def _median_db(env, start: float, end: float) -> float:
    first = max(0, env.index_at(start))
    last = min(len(env.db) - 1, env.index_at(end))
    return float(np.median(np.asarray(env.db[first : last + 1])))


def test_envelope_threshold_sits_between_music_and_speech():
    env, bounds = _envelope(_layout(0.4), music=True)
    assert env.threshold is not None
    gap_db = _median_db(env, 0.25, 0.75)
    speech_start, speech_end = bounds[0]
    speech_db = _median_db(env, speech_start + 0.05, speech_end - 0.05)
    assert gap_db < env.threshold < speech_db


def test_envelope_without_dynamics_has_no_threshold():
    env, _bounds = _envelope([("gap", 3.0)], music=True)
    assert env.threshold is None


@pytest.mark.parametrize("gap", [0.08, 0.15, 0.4])
@pytest.mark.parametrize("music", [False, True])
def test_boundaries_land_inside_the_gaps(gap: float, music: bool):
    env, bounds = _envelope(_layout(gap), music=music)
    assert env.threshold is not None
    opening = start_boundary(env, bounds[1][0], bounds[0][1])
    closing = end_boundary(env, bounds[1][1], bounds[2][0], env.duration)
    assert opening.method == "silence"
    assert bounds[0][1] <= opening.time <= bounds[1][0]
    assert closing.method == "silence"
    assert bounds[1][1] <= closing.time <= bounds[2][0]


@pytest.mark.parametrize("gap", [0.15, 0.4])
@pytest.mark.parametrize("shift", [0.1, -0.1])
def test_boundaries_survive_shifted_timestamps(gap: float, shift: float):
    env, bounds = _envelope(_layout(gap), music=False)
    assert env.threshold is not None
    opening = start_boundary(env, bounds[1][0] + shift, bounds[0][1] + shift)
    closing = end_boundary(env, bounds[1][1] + shift, bounds[2][0] + shift, env.duration)
    assert opening.method == "silence"
    assert bounds[0][1] <= opening.time <= bounds[1][0]
    assert closing.method == "silence"
    assert bounds[1][1] <= closing.time <= bounds[2][0]


def test_long_gap_keeps_a_natural_pause():
    env, bounds = _envelope(_layout(0.4), music=False)
    opening = start_boundary(env, bounds[1][0], bounds[0][1])
    closing = end_boundary(env, bounds[1][1], bounds[2][0], env.duration)
    assert opening.time == pytest.approx(bounds[0][1] + 0.08, abs=0.015)
    assert closing.time == pytest.approx(bounds[2][0] - 0.08, abs=0.015)


def test_touching_sentences_use_the_valley():
    env, bounds = _envelope(_layout(0.0, 0.15), music=False)
    opening = start_boundary(env, bounds[1][0], bounds[0][1])
    assert opening.method == "valley"
    assert opening.time == pytest.approx(bounds[1][0], abs=0.015)


def test_edges_snap_to_the_start_and_end_of_the_video():
    env, bounds = _envelope([("gap", 0.1), ("say", 4), ("gap", 0.2), ("say", 4), ("gap", 0.1)])
    opening = start_boundary(env, bounds[0][0], None)
    closing = end_boundary(env, bounds[-1][1], None, env.duration)
    assert opening.method == "edge"
    assert opening.time == pytest.approx(0.0)
    assert closing.method == "edge"
    assert closing.time == pytest.approx(env.duration)


def test_missing_envelope_falls_back_to_timestamps():
    opening = start_boundary(None, 2.0, 1.5)
    closing = end_boundary(None, 3.0, 3.4, 10.0)
    assert opening.method == "timestamp"
    assert opening.time == pytest.approx((1.5 + 2.0) / 2)
    assert closing.method == "timestamp"
    assert closing.time == pytest.approx((3.0 + 3.4) / 2)


def test_snap_prefers_a_frame_inside_the_pause():
    frames = [index / 30 for index in range(90)]
    snapped = snap_to_frame(Boundary(1.00, "silence", 0.95, 1.06), frames)
    assert snapped == pytest.approx(1.0)


def test_snap_falls_back_to_the_nearest_frame():
    frames = [index / 30 for index in range(90)]
    snapped = snap_to_frame(Boundary(1.01, "valley", 1.005, 1.015), frames)
    assert snapped == pytest.approx(1.0)
