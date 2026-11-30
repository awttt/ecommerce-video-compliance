"""测试用合成口播：音节、停顿，以及可选的背景音乐。"""

from __future__ import annotations


def synth_speech(
    layout: list[tuple[str, float]],
    *,
    music: bool = False,
    sr: int = 16000,
    seed: int = 0,
) -> tuple[bytes, list[tuple[float, float]]]:
    """layout 例：[("say", 5), ("gap", 0.15), ("say", 4)]。say 的值是音节数，每个音节 0.18 秒。

    返回 s16le 单声道 PCM 和每句真实起止秒。
    """
    import numpy as np

    syllable = round(0.18 * sr)
    pieces: list[np.ndarray] = []
    bounds: list[tuple[float, float]] = []
    cursor = 0
    syllable_index = 0
    syllable_t = np.arange(syllable) / sr
    for kind, value in layout:
        if kind == "gap":
            length = int(round(float(value) * sr))
            pieces.append(np.zeros(length, dtype=np.float64))
            cursor += length
            continue
        if kind != "say":
            raise ValueError(f"未知的合成段：{kind}")
        count = int(value)
        start = cursor / sr
        chunks: list[np.ndarray] = []
        for _ in range(count):
            f0 = 160 + 15 * ((syllable_index * 7) % 5)
            tone = np.zeros(syllable, dtype=np.float64)
            for harmonic in range(1, 6):
                tone += np.sin(2 * np.pi * f0 * harmonic * syllable_t) / harmonic
            envelope = 0.4 + 0.6 * np.sin(np.pi * syllable_t / 0.18)
            chunks.append(tone * envelope * 0.3)
            syllable_index += 1
        sentence = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float64)
        pieces.append(sentence)
        cursor += int(sentence.size)
        bounds.append((start, cursor / sr))
    audio = np.concatenate(pieces) if pieces else np.zeros(0, dtype=np.float64)
    if music and audio.size:
        timeline = np.arange(audio.size) / sr
        tones = (
            np.sin(2 * np.pi * 220 * timeline)
            + np.sin(2 * np.pi * 277.2 * timeline)
            + np.sin(2 * np.pi * 329.6 * timeline)
        ) / 3
        audio = audio + tones * (10 ** (-18 / 20))
        noise = np.random.default_rng(seed).normal(0.0, 10 ** (-40 / 20), size=audio.size)
        audio = audio + noise
    audio = np.clip(audio, -1.0, 1.0)
    pcm = (audio * 32767).astype("<i2").tobytes()
    return pcm, bounds
