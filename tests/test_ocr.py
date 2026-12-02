"""本地 OCR 封装：四边形校验、缺模型降级和单例缓存。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core import ocr
from app.core.ocr import OcrEngine, OcrLine


class FakeEngine(OcrEngine):
    def detect(self, bgr):
        return [OcrLine(quad=((0.0, 0.0), (10.0, 0.0), (10.0, 5.0), (0.0, 5.0)), text="", score=0.9)]

    def recognize(self, bgr, lines):
        return [OcrLine(quad=line.quad, text="99.9", score=0.8) for line in lines]


@pytest.fixture(autouse=True)
def _reset_engine():
    ocr.reset_engine()
    yield
    ocr.reset_engine()


def _write_models(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "ch_PP-OCRv4_det_infer.onnx").write_bytes(b"d" * 32)
    (folder / "ch_PP-OCRv4_rec_infer.onnx").write_bytes(b"r" * 16)


def test_line_normalizes_quad_and_score():
    line = OcrLine(quad=[(0, 0), (10, 0), (10, 5), (0, 5)], text="12.9", score=1.5)
    assert line.quad == ((0.0, 0.0), (10.0, 0.0), (10.0, 5.0), (0.0, 5.0))
    assert all(isinstance(value, float) for point in line.quad for value in point)
    assert line.score == 1.0
    assert OcrLine(quad=((0, 0), (1, 0), (1, 1), (0, 1)), text="", score=-0.5).score == 0.0


def test_line_requires_four_points():
    with pytest.raises(ValueError):
        OcrLine(quad=((0.0, 0.0), (10.0, 0.0), (10.0, 5.0)), text="", score=0.5)


def test_line_rejects_bad_numbers():
    with pytest.raises(ValueError):
        OcrLine(quad=((0.0, 0.0), (float("nan"), 0.0), (1.0, 1.0), (0.0, 1.0)), text="", score=0.5)
    with pytest.raises(ValueError):
        OcrLine(quad=((0.0, 0.0), (1.0,), (1.0, 1.0), (0.0, 1.0)), text="", score=0.5)
    with pytest.raises(ValueError):
        OcrLine(quad=((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)), text="", score=float("inf"))


def test_model_dir_honors_env(tmp_path, monkeypatch):
    folder = tmp_path / "models"
    monkeypatch.setenv("EVC_OCR_MODEL_DIR", str(folder))
    assert ocr.model_dir() == folder


def test_missing_models_not_available(tmp_path, monkeypatch):
    monkeypatch.setenv("EVC_OCR_MODEL_DIR", str(tmp_path / "none"))
    assert ocr.available() is False
    assert ocr.get_engine() is None
    assert ocr.model_signature() == "none"


def test_models_present_and_backend_available(tmp_path, monkeypatch):
    folder = tmp_path / "models"
    _write_models(folder)
    monkeypatch.setenv("EVC_OCR_MODEL_DIR", str(folder))
    monkeypatch.setattr(ocr, "_backend_name", lambda: "rapidocr")
    assert ocr.available() is True


def test_model_signature_changes_with_file_size(tmp_path, monkeypatch):
    folder = tmp_path / "models"
    _write_models(folder)
    monkeypatch.setenv("EVC_OCR_MODEL_DIR", str(folder))
    monkeypatch.setattr(ocr, "_backend_name", lambda: "rapidocr")
    first = ocr.model_signature()
    assert "rapidocr" in first
    (folder / "ch_PP-OCRv4_rec_infer.onnx").write_bytes(b"r" * 64)
    assert ocr.model_signature() != first


def test_engine_singleton_built_once(tmp_path, monkeypatch):
    monkeypatch.setenv("EVC_OCR_MODEL_DIR", str(tmp_path / "none"))
    calls = []
    fake = FakeEngine()

    def build():
        calls.append(1)
        return fake

    monkeypatch.setattr(ocr, "_build_engine", build)
    assert ocr.get_engine() is fake
    assert ocr.get_engine() is fake
    assert len(calls) == 1
    ocr.reset_engine()
    assert ocr.get_engine() is fake
    assert len(calls) == 2


def test_build_failure_cached_as_none(tmp_path, monkeypatch):
    monkeypatch.setenv("EVC_OCR_MODEL_DIR", str(tmp_path / "none"))
    calls = []

    def build():
        calls.append(1)
        raise RuntimeError("模型坏了")

    monkeypatch.setattr(ocr, "_build_engine", build)
    assert ocr.get_engine() is None
    assert ocr.get_engine() is None
    assert len(calls) == 1
    assert ocr.available() is False


def test_set_engine_overrides_singleton():
    fake = FakeEngine()
    ocr.set_engine(fake)
    assert ocr.get_engine() is fake
    assert ocr.available() is True
    ocr.set_engine(None)
    assert ocr.get_engine() is None
    assert ocr.available() is False


def test_fake_engine_detects_without_text():
    engine = FakeEngine()
    import numpy as np

    lines = engine.detect(np.zeros((8, 8, 3), dtype=np.uint8))
    assert len(lines) == 1
    assert lines[0].text == ""
