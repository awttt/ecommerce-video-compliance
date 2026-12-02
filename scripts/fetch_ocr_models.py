"""把 rapidocr 自带的 PP-OCR 模型复制到 app/assets/ocr/。

模型随安装包分发，运行时不再联网下载。构建前先 `pip install -r requirements.txt`，
再跑本脚本；目标文件已存在时默认跳过，`--force` 覆盖。
"""

from __future__ import annotations

import argparse
import importlib.util
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "app" / "assets" / "ocr"
KINDS = ("det", "rec", "cls")


def _package_models() -> list[Path]:
    """在已安装的 rapidocr 包里找 det / rec / cls 的 ONNX 模型。"""
    for name in ("rapidocr", "rapidocr_onnxruntime"):
        try:
            spec = importlib.util.find_spec(name)
        except (ImportError, ValueError):
            continue
        if spec is None or not spec.submodule_search_locations:
            continue
        found: list[Path] = []
        for location in spec.submodule_search_locations:
            for path in Path(location).rglob("*.onnx"):
                if path.is_file() and any(kind in path.stem.lower() for kind in KINDS):
                    found.append(path)
        if found:
            return sorted(found)
    return []


def main() -> int:
    parser = argparse.ArgumentParser(description="复制本地 OCR 模型到 app/assets/ocr/")
    parser.add_argument("--force", action="store_true", help="覆盖已经存在的模型")
    args = parser.parse_args()

    models = _package_models()
    if not models:
        print(
            "没有找到 rapidocr 的模型文件。先执行 pip install -r requirements.txt，"
            "或把 det / rec / cls 三个 ONNX 手动放进 app/assets/ocr/。",
            file=sys.stderr,
        )
        return 1

    TARGET.mkdir(parents=True, exist_ok=True)
    copied = 0
    for source in models:
        target = TARGET / source.name
        if target.exists() and not args.force:
            continue
        shutil.copy2(source, target)
        copied += 1
    print(f"模型目录：{TARGET}，复制 {copied} 个文件。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
