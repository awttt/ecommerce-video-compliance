"""本地 OCR 整片读字基准：打印检测、识别的毫秒数和整片耗时。

用法：.venv/bin/python scripts/ocr_bench.py 视频.mp4 [--fps 8]
没装依赖或没有模型时只打印提示，不抛异常。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import ocr  # noqa: E402
from app.core.ffmpeg import FFmpegError, probe_video  # noqa: E402
from app.core.ocr import OcrEngine  # noqa: E402
from app.core.text_index import build_index  # noqa: E402


class TimingEngine(OcrEngine):
    """给真实引擎包一层计时。"""

    def __init__(self, inner: OcrEngine):
        self.inner = inner
        self.detect_sec = 0.0
        self.detect_calls = 0
        self.recognize_sec = 0.0
        self.recognize_calls = 0

    def detect(self, bgr):
        started = time.perf_counter()
        try:
            return self.inner.detect(bgr)
        finally:
            self.detect_sec += time.perf_counter() - started
            self.detect_calls += 1

    def recognize(self, bgr, lines):
        started = time.perf_counter()
        try:
            return self.inner.recognize(bgr, lines)
        finally:
            self.recognize_sec += time.perf_counter() - started
            self.recognize_calls += 1


def _average(total: float, count: int) -> float:
    return total / count * 1000.0 if count else 0.0


def main() -> int:
    parser = argparse.ArgumentParser(description="本地 OCR 整片读字基准")
    parser.add_argument("video", help="视频文件路径")
    parser.add_argument("--fps", type=float, default=8.0, help="扫描帧率，默认 8")
    args = parser.parse_args()

    path = Path(args.video)
    if not path.is_file():
        print(f"找不到视频：{path}")
        return 2

    engine = ocr.get_engine()
    if engine is None:
        print("本地 OCR 不可用。请安装 rapidocr 和 onnxruntime，并把模型放进模型目录。")
        print(f"模型目录：{ocr.model_dir()}")
        print(f"模型签名：{ocr.model_signature()}")
        return 1

    try:
        probe = asyncio.run(probe_video(path))
    except FFmpegError as exc:
        print(f"读不了这个视频：{exc}")
        return 2

    timed = TimingEngine(engine)
    started = time.perf_counter()
    tracks = asyncio.run(build_index(path, probe, fps=args.fps, engine=timed))
    elapsed = time.perf_counter() - started

    print(f"视频：{path.name}，{probe.display_width}x{probe.display_height}，{probe.duration:.1f} 秒")
    print(f"扫描：{args.fps:g} fps，模型签名 {ocr.model_signature()}")
    print(f"检测：{timed.detect_calls} 帧，平均 {_average(timed.detect_sec, timed.detect_calls):.1f} ms")
    if timed.recognize_calls:
        print(f"识别：{timed.recognize_calls} 次，平均 {_average(timed.recognize_sec, timed.recognize_calls):.1f} ms")
    else:
        print("识别：没有采样")
    print(f"总耗时：{elapsed:.1f} 秒，文字轨 {len(tracks)} 条")
    for track in tracks[:10]:
        if not track.frames:
            continue
        first, last = track.frames[0].t, track.frames[-1].t
        print(f"  {first:6.2f}-{last:6.2f} 秒  {track.text or '（未读出）'}  置信度 {track.score:.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
