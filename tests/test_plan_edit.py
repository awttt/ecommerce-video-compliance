"""剪辑方案接入文字索引：有 OCR 走 OCR，没有 OCR 保持原样。"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.text_index import TextFrame, TextTrack
from app.factory import create_app
from app.services.manager import get_manager
from tests.media import ffmpeg_bin, has_encoder, make_video
from tests.test_api import sign_in

pytestmark = pytest.mark.skipif(
    ffmpeg_bin() is None or not has_encoder("libx264"), reason="需要带 libx264 的 ffmpeg"
)

CANNED = TextTrack(
    text="¥199",
    score=0.9,
    frames=[
        TextFrame(t=0.5, box=(0.70, 0.80, 0.25, 0.10), score=0.9),
        TextFrame(t=2.0, box=(0.70, 0.80, 0.25, 0.10), score=0.9),
    ],
)


def _upload(client: TestClient, tmp_path: Path) -> dict:
    video = tmp_path / "素材.mp4"
    make_video(video, 2)
    with video.open("rb") as handle:
        response = client.post(
            "/api/jobs",
            files={"file": ("素材.mp4", handle, "video/mp4")},
            data={"fps": "1", "concurrency": "1"},
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "done", body
    return body


def _plan(client: TestClient, job_id: str) -> dict:
    response = client.post(f"/api/jobs/{job_id}/edit/plan", json={"padding_sec": 0.2})
    assert response.status_code == 200, response.text
    return response.json()


def _masks(client: TestClient, job_id: str) -> list[dict]:
    response = client.get(f"/api/jobs/{job_id}/masks")
    assert response.status_code == 200, response.text
    return response.json()["masks"]


def test_plan_edit_without_ocr_keeps_the_old_path(tmp_path, monkeypatch):
    monkeypatch.setenv("EVC_INLINE_JOBS", "1")
    monkeypatch.setenv("EVC_MOCK", "1")
    monkeypatch.setattr("app.core.ocr.available", lambda: False)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("没有 OCR 时不该读文字索引")

    monkeypatch.setattr("app.services.manager.load_index", forbidden)
    monkeypatch.setattr("app.services.manager.build_index", forbidden)

    with TestClient(create_app()) as client:
        sign_in()
        body = _upload(client, tmp_path)
        planned = _plan(client, body["id"])
        assert planned["mask_count"] >= 1
        masks = _masks(client, body["id"])

    assert masks
    assert "ocr" not in {item["method"] for item in masks}
    assert "已生成剪辑方案" in planned["message"]


def test_plan_edit_uses_a_cached_text_index(tmp_path, monkeypatch):
    monkeypatch.setenv("EVC_INLINE_JOBS", "1")
    monkeypatch.setenv("EVC_MOCK", "1")
    monkeypatch.setattr("app.core.ocr.available", lambda: True)
    monkeypatch.setattr("app.services.manager.load_index", lambda job_id, *, key: [CANNED])

    def forbidden(*_args, **_kwargs):
        raise AssertionError("缓存命中时不该重扫整片")

    monkeypatch.setattr("app.services.manager.build_index", forbidden)

    with TestClient(create_app()) as client:
        sign_in()
        body = _upload(client, tmp_path)
        _plan(client, body["id"])
        masks = _masks(client, body["id"])

    assert masks
    assert {item["method"] for item in masks} == {"ocr"}
    assert masks[0]["pieces"]


def test_plan_edit_builds_and_saves_the_index_once(tmp_path, monkeypatch):
    monkeypatch.setenv("EVC_INLINE_JOBS", "1")
    monkeypatch.setenv("EVC_MOCK", "1")
    monkeypatch.setattr("app.core.ocr.available", lambda: True)
    monkeypatch.setattr("app.services.manager.load_index", lambda job_id, *, key: None)
    saved: list[str] = []
    calls: list[float] = []

    async def fake_build(video, probe, *, fps=8.0, progress=None, engine=None):
        calls.append(fps)
        if progress is not None:
            progress(1, 2)
        return [CANNED]

    def fake_save(job_id, tracks, *, key):
        saved.append(key)

    monkeypatch.setattr("app.services.manager.build_index", fake_build)
    monkeypatch.setattr("app.services.manager.save_index", fake_save)

    with TestClient(create_app()) as client:
        sign_in()
        body = _upload(client, tmp_path)
        _plan(client, body["id"])
        masks = _masks(client, body["id"])
        state = get_manager()._jobs[body["id"]]
        message = state.message

    assert calls == [8.0]
    assert saved
    assert {item["method"] for item in masks} == {"ocr"}
    assert "已生成剪辑方案" in message
