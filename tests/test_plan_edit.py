"""剪辑方案接入文字索引：有 OCR 走 OCR，没有 OCR 保持原样。"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.text_index import TextFrame, TextTrack
from app.core.ocr import OcrEngine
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


class _NoAnchorEngine(OcrEngine):
    def detect(self, _bgr):
        return []

    def recognize(self, _bgr, _lines):
        return []


def _enable_full_scan(monkeypatch) -> None:
    monkeypatch.setattr("app.services.manager.ocr.get_engine", lambda: _NoAnchorEngine())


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


@pytest.mark.parametrize("fails", [False, True])
def test_background_plan_returns_before_work_and_reports_result(tmp_path, monkeypatch, fails):
    from app.services.manager import JobManager

    monkeypatch.setenv("EVC_INLINE_JOBS", "1")
    monkeypatch.setenv("EVC_MOCK", "1")
    monkeypatch.setattr("app.core.ocr.available", lambda: False)
    build = JobManager._build_edit_plan
    release = asyncio.Event()
    calls = []

    async def wait_then_build(manager, state, source, padding):
        calls.append(padding)
        await release.wait()
        if fails:
            raise RuntimeError("剪辑测试错误")
        return await build(manager, state, source, padding)

    monkeypatch.setattr(JobManager, "_build_edit_plan", wait_then_build)
    with TestClient(create_app()) as client:
        sign_in()
        job_id = _upload(client, tmp_path)["id"]
        url = f"/api/jobs/{job_id}/edit/plan/background"
        started = client.post(url, json={"padding_sec": 0.2})
        assert started.status_code == 202
        assert started.json()["status"] == "running"
        assert client.post(url, json={"padding_sec": 0.3}).status_code == 202
        assert client.get(url).json()["status"] == "running"
        assert client.get(f"/api/jobs/{job_id}").json()["has_edit_plan"] is False

        async def finish():
            release.set()
            await get_manager()._jobs[job_id].edit_plan_task

        client.portal.call(finish)
        status = client.get(url).json()
        if fails:
            assert status == {"status": "failed", "message": "剪辑测试错误"}
        else:
            assert status["status"] == "done"
            assert client.get(f"/api/jobs/{job_id}").json()["has_edit_plan"] is True
            assert _masks(client, job_id)
    assert calls == [0.2]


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
    _enable_full_scan(monkeypatch)
    monkeypatch.setattr("app.services.manager.load_index", lambda job_id, *, key: [CANNED])

    def forbidden(*_args, **_kwargs):
        raise AssertionError("缓存命中时不该重扫整片")

    monkeypatch.setattr("app.services.manager.build_index", forbidden)

    with TestClient(create_app()) as client:
        sign_in()
        body = _upload(client, tmp_path)
        get_manager()._settings["ocr_full_scan"] = True
        _plan(client, body["id"])
        masks = _masks(client, body["id"])

    assert masks
    assert {item["method"] for item in masks} == {"ocr"}
    assert masks[0]["pieces"]


def test_plan_edit_builds_and_saves_the_index_once(tmp_path, monkeypatch):
    monkeypatch.setenv("EVC_INLINE_JOBS", "1")
    monkeypatch.setenv("EVC_MOCK", "1")
    monkeypatch.setattr("app.core.ocr.available", lambda: True)
    _enable_full_scan(monkeypatch)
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
        get_manager()._settings["ocr_full_scan"] = True
        _plan(client, body["id"])
        masks = _masks(client, body["id"])
        state = get_manager()._jobs[body["id"]]
        message = state.message

    assert calls == [8.0]
    assert saved
    assert {item["method"] for item in masks} == {"ocr"}
    assert "已生成剪辑方案" in message


# --- 补坐标、覆盖率与完成门槛 ------------------------------------------------


import asyncio
from types import SimpleNamespace

from app.core.deepseek import MockRecognizer
from app.schemas import Finding, Frame

_PICTURE = dict(
    time_range="00:00-00:02",
    source="画面",
    position="右下角",
    confidence="确定",
    reason="看见价格",
)


def _picture(
    start: float = 0.5,
    end: float = 2.0,
    *,
    text: str = "¥199",
    category: str = "价格",
    boxes: list[dict] | None = None,
) -> Finding:
    return Finding(
        **_PICTURE,
        text=text,
        category=category,
        start_sec=start,
        end_sec=end,
        boxes=boxes,
    )


def _state(body: dict):
    return get_manager()._jobs[body["id"]]


def _replace_findings(body: dict, findings: list[Finding]) -> None:
    _state(body).findings = findings


def test_default_plan_uses_anchors_and_preserves_the_model_boxes(tmp_path, monkeypatch):
    from app.core.ocr_anchor import Anchor

    monkeypatch.setenv("EVC_INLINE_JOBS", "1")
    monkeypatch.setenv("EVC_MOCK", "1")
    monkeypatch.setattr("app.core.ocr.available", lambda: True)
    monkeypatch.setattr("app.core.ocr.get_engine", _NoAnchorEngine)
    original = {"t": 0.5, "x": 0.7, "y": 0.75, "w": 0.2, "h": 0.1}
    seen = []

    async def fake_anchors(_source, _probe, finding, _times, **_kwargs):
        seen.append(finding.boxes)
        return [Anchor(0.5, (0.1, 0.1, 0.2, 0.1), "¥199", 1.0)]

    async def forbidden(*_args, **_kwargs):
        pytest.fail("默认设置不应扫描整片文字")

    monkeypatch.setattr("app.services.manager.anchors_for_finding", fake_anchors)
    monkeypatch.setattr("app.services.manager.build_index", forbidden)
    with TestClient(create_app()) as client:
        sign_in()
        body = _upload(client, tmp_path)
        _replace_findings(body, [_picture(end=1.5, boxes=[original])])
        for _ in range(2):
            _plan(client, body["id"])
            _state(body).findings = client.portal.call(get_manager().db.get_findings, body["id"])
            [finding] = _state(body).findings
            assert finding.box_source == "ocr"
            assert finding.model_boxes == [original]
            assert finding.boxes[0]["y"] == 0.1
        [mask] = _masks(client, body["id"])
        assert mask["method"] == "ocr"
    assert seen == [[original], [original]]


def test_missing_box_is_located_by_the_text_index(tmp_path, monkeypatch):
    monkeypatch.setenv("EVC_INLINE_JOBS", "1")
    monkeypatch.setenv("EVC_MOCK", "1")
    monkeypatch.setattr("app.core.ocr.available", lambda: True)
    _enable_full_scan(monkeypatch)
    monkeypatch.setattr("app.services.manager.load_index", lambda job_id, *, key: [CANNED])

    with TestClient(create_app()) as client:
        sign_in()
        body = _upload(client, tmp_path)
        get_manager()._settings["ocr_full_scan"] = True
        _replace_findings(body, [_picture()])
        planned = _plan(client, body["id"])
        state = _state(body)
        masks = _masks(client, body["id"])
        coverage = state.edit_plan["coverage"]

    assert planned["mask_count"] >= 1
    finding = state.findings[0]
    assert finding.box_source == "ocr"
    assert finding.id
    assert coverage[0]["status"] == "covered"
    assert coverage[0]["finding_id"] == finding.id
    assert masks[0]["finding_ids"] == [finding.id]
    assert masks[0]["method"] == "ocr"


class _FakeRecognizer:
    def __init__(self, box):
        self.box = box
        self.calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def aclose(self):
        return None

    async def recognize(self, frame):
        return []

    async def judge_speech(self, sentences):
        return []

    async def locate(self, frame, text):
        self.calls += 1
        return self.box


def _fake_extract(monkeypatch):
    async def fake(video, dest, **kwargs):
        moment = float(kwargs["at_sec"])
        return Frame(index=1, start_sec=moment, end_sec=moment, path=str(dest))

    monkeypatch.setattr("app.services.manager.extract_one_frame", fake)


def test_box_retry_success_makes_the_finding_covered(tmp_path, monkeypatch):
    monkeypatch.setenv("EVC_INLINE_JOBS", "1")
    monkeypatch.setenv("EVC_MOCK", "1")
    monkeypatch.setattr("app.core.ocr.available", lambda: False)
    _fake_extract(monkeypatch)
    fake = _FakeRecognizer((0.1, 0.2, 0.3, 0.1))

    with TestClient(create_app()) as client:
        sign_in()
        body = _upload(client, tmp_path)
        state = _state(body)
        state.options.pop("mock", None)
        monkeypatch.setattr("app.services.manager.JobManager._mock_enabled", lambda self: False)
        monkeypatch.setattr("app.services.manager.build_recognizer", lambda config, route=None: fake)
        _replace_findings(body, [_picture(end=1.5)])
        _plan(client, body["id"])
        state = _state(body)
        coverage = state.edit_plan["coverage"]

    assert fake.calls == 1
    finding = state.findings[0]
    assert finding.box_source == "retry"
    assert finding.boxes
    assert coverage[0]["status"] == "covered"
    assert coverage[0]["boxes"] == finding.boxes


def test_box_retry_failure_leaves_the_finding_uncovered(tmp_path, monkeypatch):
    monkeypatch.setenv("EVC_INLINE_JOBS", "1")
    monkeypatch.setenv("EVC_MOCK", "1")
    monkeypatch.setattr("app.core.ocr.available", lambda: False)
    _fake_extract(monkeypatch)
    fake = _FakeRecognizer(None)

    with TestClient(create_app()) as client:
        sign_in()
        body = _upload(client, tmp_path)
        _state(body).options.pop("mock", None)
        monkeypatch.setattr("app.services.manager.JobManager._mock_enabled", lambda self: False)
        monkeypatch.setattr("app.services.manager.build_recognizer", lambda config, route=None: fake)
        _replace_findings(body, [_picture()])
        _plan(client, body["id"])
        state = _state(body)

    assert fake.calls == 1
    assert not state.findings[0].boxes
    assert state.findings[0].box_source == ""
    assert state.edit_plan["coverage"][0]["status"] == "uncovered"
    assert state.edit_plan["unlocated"][0]["reason"] == "没有坐标"


async def test_box_retry_stops_at_the_job_limit(tmp_path, monkeypatch):
    from app.services.manager import BOX_RETRY_LIMIT, _locate_missing_boxes

    _fake_extract(monkeypatch)
    fake = _FakeRecognizer((0.1, 0.2, 0.3, 0.1))
    findings = [_picture(start=float(index), end=float(index) + 0.5) for index in range(BOX_RETRY_LIMIT + 5)]
    probe = SimpleNamespace(duration=100.0)
    found = await _locate_missing_boxes(
        tmp_path / "a.mp4",
        probe,
        findings,
        fake,
        max_width=640,
        jpeg_q=5,
        job_id="job",
    )
    assert BOX_RETRY_LIMIT == 20
    assert fake.calls == BOX_RETRY_LIMIT
    assert found == BOX_RETRY_LIMIT
    assert sum(1 for item in findings if item.boxes) == BOX_RETRY_LIMIT


def test_mock_recognizer_is_never_used_for_box_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("EVC_INLINE_JOBS", "1")
    monkeypatch.setenv("EVC_MOCK", "1")
    monkeypatch.setattr("app.core.ocr.available", lambda: False)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("模拟识别不该请求补坐标")

    with TestClient(create_app()) as client:
        sign_in()
        body = _upload(client, tmp_path)
        monkeypatch.setattr("app.services.manager.build_recognizer", forbidden)
        _replace_findings(body, [_picture()])
        planned = _plan(client, body["id"])
        state = _state(body)

    assert planned["mask_count"] == 0
    assert state.edit_plan["unlocated"][0]["reason"] == "没有坐标"
    assert state.edit_plan["coverage"][0]["status"] == "uncovered"


def test_render_refuses_uncovered_and_accepts_the_override(tmp_path, monkeypatch):
    monkeypatch.setenv("EVC_INLINE_JOBS", "1")
    monkeypatch.setenv("EVC_MOCK", "1")
    monkeypatch.setattr("app.core.ocr.available", lambda: False)

    with TestClient(create_app()) as client:
        sign_in()
        body = _upload(client, tmp_path)
        extra = _picture(start=0.0, end=1.0, text="CR VideoMate", category="品牌")
        box = {"t": 1.0, "x": 0.7, "y": 0.8, "w": 0.25, "h": 0.1}
        _replace_findings(body, [_picture(end=1.5, boxes=[box]), extra])
        _plan(client, body["id"])
        state = _state(body)
        assert {item["status"] for item in state.edit_plan["coverage"]} == {"covered", "uncovered"}

        refused = client.post(f"/api/jobs/{body['id']}/cut/render")
        assert refused.status_code == 400, refused.text
        assert "没有遮盖" in refused.text
        assert "CR VideoMate" in refused.text
        assert _state(body).edit_plan["rendered"] is False

        allowed = client.post(
            f"/api/jobs/{body['id']}/cut/render",
            json={"allow_uncovered": True},
        )
        assert allowed.status_code == 200, allowed.text

    assert allowed.json()["edit_rendered"] is True


def test_render_refuses_an_uncalibrated_mask(tmp_path, monkeypatch):
    monkeypatch.setenv("EVC_INLINE_JOBS", "1")
    monkeypatch.setenv("EVC_MOCK", "1")
    monkeypatch.setattr("app.core.ocr.available", lambda: False)
    box = {"t": 1.0, "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.1}

    with TestClient(create_app()) as client:
        sign_in()
        body = _upload(client, tmp_path)
        finding = _picture(end=1.5, boxes=[box])
        _replace_findings(body, [finding])
        _plan(client, body["id"])
        state = _state(body)
        mask = next(item for item in state.edit_plan["masks"] if finding.id in item["finding_ids"])
        mask["calibrated"] = False

        refused = client.post(f"/api/jobs/{body['id']}/cut/render")
        assert refused.status_code == 400
        assert finding.text in refused.text

    assert state.edit_plan["rendered"] is False


def test_ocr_located_finding_gets_coordinates(tmp_path, monkeypatch):
    monkeypatch.setenv("EVC_INLINE_JOBS", "1")
    monkeypatch.setenv("EVC_MOCK", "1")
    monkeypatch.setattr("app.core.ocr.available", lambda: True)
    _enable_full_scan(monkeypatch)
    monkeypatch.setattr("app.services.manager.load_index", lambda job_id, *, key: [CANNED])

    with TestClient(create_app()) as client:
        sign_in()
        body = _upload(client, tmp_path)
        get_manager()._settings["ocr_full_scan"] = True
        # 模拟「审核有命中、但没有坐标」：清掉模型框后重新生成方案
        state = get_manager()._jobs[body["id"]]
        for item in state.findings:
            if item.source == "画面":
                item.boxes = None
                item.box_source = ""
        _plan(client, body["id"])
        state = get_manager()._jobs[body["id"]]

    pictured = [item for item in state.findings if item.source == "画面"]
    assert any(item.box_source == "ocr" and item.boxes for item in pictured)
    coverage = state.edit_plan["coverage"]
    assert any(item["status"] == "covered" and item["boxes"] for item in coverage)
