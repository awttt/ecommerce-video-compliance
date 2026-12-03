import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.factory import create_app
from app.paths import audio_dir, frames_dir, video_dir
from app.services.manager import JobState, _fold_pause, get_manager, reset_manager
from tests.media import ffmpeg_bin, has_encoder, make_video, probe_duration


def sign_in() -> None:
    manager = get_manager()
    manager._settings["relay_email"] = "user@example.com"
    manager._settings["relay_access_token"] = "access-token-for-tests"
    manager._settings["relay_refresh_token"] = "refresh-token-for-tests"


def test_windowed_mode_replaces_missing_stdio(monkeypatch, tmp_path):
    import sys

    from uvicorn.logging import ColourizedFormatter

    from app.logging_setup import ensure_stdio
    from app.paths import reset_paths_cache

    monkeypatch.setenv("EVC_DATA_DIR", str(tmp_path))
    reset_paths_cache()
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    ensure_stdio()
    assert sys.stdout is not None and sys.stderr is not None
    assert sys.stdout.isatty() is False
    ColourizedFormatter(use_colors=sys.stdout.isatty())
    sys.stdout.write("started\n")
    sys.stdout.flush()


def test_health_and_settings_do_not_leak_the_key(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-env-example-9876")
    with TestClient(create_app()) as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["ok"] is True
        hidden = client.get("/api/settings")
        assert hidden.status_code == 200
        body = hidden.json()
        assert body["api_key_source"] == "env"
        assert body["has_api_key"] is True
        assert "sk-env-example-9876" not in hidden.text
        assert body["api_key_masked"].endswith("9876")
        saved = client.put("/api/settings", json={"api_key": "sk-saved-4321", "fps": 0.5, "concurrency": 2})
        assert saved.status_code == 200
        assert "sk-saved-4321" not in saved.text
        assert saved.json()["api_key_source"] == "saved"
        assert saved.json()["fps"] == 0.5
        assert saved.json()["asr_enabled"] is True
        secret = "AKIDEXAMPLESECRET1234"
        key = "secretkey-example-5678"
        stored = client.put(
            "/api/settings",
            json={
                "tencent_secret_id": secret,
                "tencent_secret_key": key,
                "tencent_region": "ap-guangzhou",
                "asr_enabled": False,
            },
        )
        assert stored.status_code == 200
        assert secret not in stored.text
        assert key not in stored.text
        assert stored.json()["tencent_secret_source"] == "saved"
        assert stored.json()["tencent_secret_id_masked"].endswith("1234")
        assert stored.json()["asr_enabled"] is False
        assert stored.json()["tencent_region"] == "ap-shanghai"
        cleared_secret = client.put("/api/settings", json={"clear_tencent_secret": True, "asr_enabled": True})
        assert cleared_secret.json()["tencent_secret_source"] == "none"
        assert cleared_secret.json()["has_tencent_secret"] is False
        cleared = client.put("/api/settings", json={"clear_api_key": True})
        assert cleared.json()["api_key_source"] == "env"


def test_motion_scan_stays_off_until_turned_on(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-env-example-9876")
    with TestClient(create_app()) as client:
        assert client.get("/api/settings").json()["motion_enabled"] is False
        turned = client.put("/api/settings", json={"motion_enabled": True})
        assert turned.status_code == 200
        assert turned.json()["motion_enabled"] is True
        kept = client.put("/api/settings", json={"fps": 1})
        assert kept.json()["motion_enabled"] is True
        off = client.put("/api/settings", json={"motion_enabled": False})
        assert off.json()["motion_enabled"] is False


def test_concurrency_defaults_to_ten_and_caps_at_twenty(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-env-example-9876")
    with TestClient(create_app()) as client:
        assert client.get("/api/settings").json()["concurrency"] == 10
        kept = client.put("/api/settings", json={"concurrency": 20})
        assert kept.status_code == 200
        assert kept.json()["concurrency"] == 20
        rejected = client.put("/api/settings", json={"concurrency": 21})
        assert rejected.status_code == 422
        assert "并发数需要在 1 到 20 之间" in rejected.text
        assert client.get("/api/settings").json()["concurrency"] == 20
        sign_in()
        upload = client.post(
            "/api/jobs",
            files={"file": ("clip.mp4", b"not-a-video", "video/mp4")},
            data={"concurrency": "21"},
        )
        assert upload.status_code == 400
        assert upload.json()["detail"] == "并发数需要在 1 到 20 之间"


def test_custom_rules_roundtrip_and_reject_an_empty_rule(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-env-example-9876")
    with TestClient(create_app()) as client:
        saved = client.put(
            "/api/settings",
            json={
                "rules": {
                    "categories": ["规格", "规格"],
                    "extra_phrases": [{"text": "全网最低", "category": "价格"}],
                    "ignore_phrases": ["包邮"],
                    "note": "只看标签上的原字",
                }
            },
        )
        assert saved.status_code == 200, saved.text
        rules = saved.json()["rules"]
        assert rules["categories"] == ["规格"]
        assert rules["extra_phrases"] == [{"text": "全网最低", "category": "价格", "source": "口播"}]
        assert rules["ignore_phrases"] == ["包邮"]
        assert "sk-" not in saved.text
        again = client.get("/api/settings")
        assert again.json()["rules"]["note"] == "只看标签上的原字"
        empty = client.put(
            "/api/settings",
            json={"rules": {"categories": [], "extra_phrases": [], "ignore_phrases": [], "note": ""}},
        )
        assert empty.status_code == 422


def test_batch_upload_accepts_several_files(monkeypatch):
    monkeypatch.setenv("EVC_INLINE_JOBS", "1")
    with TestClient(create_app()) as client:
        sign_in()
        response = client.post(
            "/api/jobs/batch",
            files=[
                ("files", ("第一段.mp4", b"not a video", "video/mp4")),
                ("files", ("第二段.mp4", b"not a video", "video/mp4")),
                ("files", ("说明.txt", b"text", "text/plain")),
            ],
            data={"fps": "1", "concurrency": "1"},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert [item["filename"] for item in body["jobs"]] == ["第一段.mp4", "第二段.mp4"]
        assert {item["status"] for item in body["jobs"]} == {"failed"}
        assert all("API Key" in item["message"] for item in body["jobs"])
        assert body["errors"][0]["filename"] == "说明.txt"
        assert "不支持" in body["errors"][0]["detail"]
        listed = client.get("/api/jobs")
        assert len(listed.json()) == 2


def test_missing_api_key_fails_before_calling_ffmpeg(monkeypatch):
    monkeypatch.setenv("EVC_INLINE_JOBS", "1")
    with TestClient(create_app()) as client:
        sign_in()
        response = client.post(
            "/api/jobs",
            files={"file": ("空视频.mp4", b"not a video", "video/mp4")},
            data={"fps": "1", "concurrency": "1"},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "failed"
    assert "API Key" in body["message"]
    assert body["started_at"]
    assert body["finished_at"]
    assert body["started_at"] <= body["finished_at"]
    assert "sk-" not in response.text


@pytest.mark.skipif(ffmpeg_bin() is None or not has_encoder("libx264"), reason="需要带 libx264 的 ffmpeg")
def test_upload_mock_pipeline_export_and_cleanup(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("EVC_INLINE_JOBS", "1")
    monkeypatch.setenv("EVC_MOCK", "1")
    video = tmp_path / "素材 库" / "价格 演示.mp4"
    make_video(video, 2)
    with TestClient(create_app()) as client:
        sign_in()
        with video.open("rb") as handle:
            response = client.post(
                "/api/jobs",
                files={"file": ("价格 演示.mp4", handle, "video/mp4")},
                data={"fps": "1", "concurrency": "2"},
            )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "done", body
        assert body["mock"] is True
        assert body.get("asr_error") in (None, "")
        visual = next(item for item in body["findings"] if item["来源"] == "画面")
        oral = next(item for item in body["findings"] if item["来源"] == "口播")
        assert visual["原文"] == "¥199"
        assert visual["类别"] == "价格"
        assert oral["原文"] == "这款只要九十九元"
        assert oral["位置"] == "口播内容"
        assert oral["类别"] == "价格"
        assert oral["置信度"] == "确定"
        assert "时间点" in oral
        assert not frames_dir(body["id"]).exists()
        assert not audio_dir(body["id"]).exists()
        saved = video_dir(body["id"]) / "价格 演示.mp4"
        assert saved.is_file()

        exported = client.get(f"/api/jobs/{body['id']}/export", params={"fmt": "json"})
        assert exported.status_code == 200
        payload = json.loads(exported.content.decode("utf-8"))
        exported_visual = next(item for item in payload["结果"] if item["来源"] == "画面")
        exported_oral = next(item for item in payload["结果"] if item["来源"] == "口播")
        assert exported_visual["原文"] == "¥199"
        assert exported_oral["原文"] == "这款只要九十九元"
        assert set(exported_visual) == {"时间点", "类别", "来源", "原文", "位置", "置信度", "判定理由", "备注"}

        sheet = client.get(f"/api/jobs/{body['id']}/export", params={"fmt": "xlsx"})
        assert sheet.status_code == 200
        assert sheet.content[:2] == b"PK"
        from io import BytesIO

        from openpyxl import load_workbook

        book = load_workbook(BytesIO(sheet.content))
        header = [cell.value for cell in book.active[1]]
        assert header[:3] == ["时间点", "类别", "来源"]
        assert body["cuts"] == []
        assert body["has_edit_plan"] is False
        assert body["edit_rendered"] is False

        early = client.post(f"/api/jobs/{body['id']}/cut/render")
        assert early.status_code == 400
        assert "还没有剪辑方案" in early.text

        output = video_dir(body["id"]) / "clean.mp4"
        planned = client.post(f"/api/jobs/{body['id']}/edit/plan", json={"padding_sec": 0.2})
        assert planned.status_code == 200, planned.text
        assert planned.json()["has_edit_plan"] is True
        assert planned.json()["edit_rendered"] is False
        assert planned.json()["cuts"]
        assert planned.json()["mask_count"] >= 1
        assert not output.exists()
        assert "整句" not in planned.json()["message"]
        assert "已生成剪辑方案" in planned.json()["message"]
        assert "遮挡" in planned.json()["message"]

        masks = client.get(f"/api/jobs/{body['id']}/masks")
        assert masks.status_code == 200, masks.text
        assert masks.json()["masks"]
        assert masks.json()["masks"][0]["method"] == "model_only"
        overlapped = client.put(
            f"/api/jobs/{body['id']}/masks",
            json={
                "masks": [
                    {
                        "id": "hand",
                        "pieces": [
                            {"start_sec": 0.2, "end_sec": 1.0, "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2},
                            {"start_sec": 0.5, "end_sec": 1.4, "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2},
                        ],
                    }
                ]
            },
        )
        assert overlapped.status_code == 200, overlapped.text
        pieces = overlapped.json()["masks"][0]["pieces"]
        assert len(pieces) == 2
        assert pieces[0]["end_sec"] <= pieces[1]["start_sec"] + 1e-9
        missing_sticker = client.put(
            f"/api/jobs/{body['id']}/masks",
            json={
                "masks": [
                    {
                        "id": "stick",
                        "style": "sticker",
                        "pieces": [{"start_sec": 0.2, "end_sec": 0.8, "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2}],
                    }
                ]
            },
        )
        assert missing_sticker.status_code == 422

        strip = client.get(f"/api/jobs/{body['id']}/strip/0")
        assert strip.status_code == 200, strip.text
        assert strip.headers["content-type"].startswith("image/jpeg")
        assert strip.content[:2] == b"\xff\xd8"
        missing = client.get(f"/api/jobs/{body['id']}/strip/99")
        assert missing.status_code == 404

        saved = client.put(
            f"/api/jobs/{body['id']}/cuts",
            json={"cuts": [{"start_sec": 1.0, "end_sec": 0.4}]},
        )
        assert saved.status_code == 200, saved.text
        assert [(item["start_sec"], item["end_sec"]) for item in saved.json()["cuts"]] == [(0.4, 1.0)]
        assert saved.json()["cuts"][0]["method_start"] == "manual"
        assert saved.json()["edit_rendered"] is False
        assert not output.exists()

        rendered = client.post(
            f"/api/jobs/{body['id']}/cut/render", json={"allow_uncovered": True}
        )
        assert rendered.status_code == 200, rendered.text
        assert rendered.json()["edit_rendered"] is True
        assert [(item["start_sec"], item["end_sec"]) for item in rendered.json()["cuts"]] == [(0.4, 1.0)]
        assert rendered.json()["cuts"][0]["method_start"] == "manual"
        assert output.is_file()
        assert 1.1 < probe_duration(output) < 1.8

        cut = client.post(f"/api/jobs/{body['id']}/cut", json={"padding_sec": 0.1})
        assert cut.status_code == 200, cut.text
        assert cut.json()["output_ready"] is True
        output = video_dir(body["id"]) / "clean.mp4"
        assert output.is_file()
        assert 0.3 < probe_duration(output) < 2.2


def test_sticker_upload_rejects_bad_files_and_serves_png():
    cv2 = pytest.importorskip("cv2")
    numpy = pytest.importorskip("numpy")
    image = numpy.zeros((8, 8, 3), dtype=numpy.uint8)
    image[:, :] = (0, 0, 255)
    ok, encoded = cv2.imencode(".png", image)
    assert ok
    png = encoded.tobytes()
    with TestClient(create_app()) as client:
        sign_in()
        rejected = client.post("/api/stickers", files={"file": ("a.txt", b"hello", "text/plain")})
        assert rejected.status_code == 400
        huge = b"\x89PNG\r\n\x1a\n" + b"0" * (2 * 1024 * 1024)
        too_big = client.post("/api/stickers", files={"file": ("big.png", huge, "image/png")})
        assert too_big.status_code == 400
        uploaded = client.post("/api/stickers", files={"file": ("mark.png", png, "image/png")})
        assert uploaded.status_code == 200, uploaded.text
        sticker_id = uploaded.json()["id"]
        assert len(sticker_id) == 40 and sticker_id == sticker_id.lower()
        fetched = client.get(f"/api/stickers/{sticker_id}")
        assert fetched.status_code == 200
        assert fetched.headers["content-type"].startswith("image/png")
        assert fetched.content[:8] == b"\x89PNG\r\n\x1a\n"
        missing = client.get("/api/stickers/..%2F..%2Fapp.db")
        assert missing.status_code == 404


def _clock_job(status: str) -> JobState:
    return JobState(
        id="a" * 32,
        filename="计时.mp4",
        source_path="",
        status=status,
        stage="recognizing",
        message="",
        progress=10,
        fps=1,
        concurrency=1,
        duration_sec=10,
        frames_estimated=1,
        frames_extracted=1,
        frames_recognized=0,
        failed_frames=0,
        hit_count=0,
        error=None,
        speech_stage="",
        speech_message="",
        asr_error=None,
        options={},
        output_path=None,
        created_at="2026-11-13T00:00:00+00:00",
        updated_at="2026-11-13T00:00:00+00:00",
        finished_at=None,
    )


def test_fold_pause_removes_the_gap_from_a_running_job():
    state = _clock_job("paused")
    state.started_at = "2026-11-13T00:00:00+00:00"
    state.paused_at = "2026-11-13T00:00:10+00:00"
    _fold_pause(state, "2026-11-13T00:00:16+00:00")
    assert state.paused_total_sec == 6
    assert state.hold_sec == 6
    assert state.paused_at is None


def test_fold_pause_keeps_a_queued_job_timer_clear_until_it_starts():
    state = _clock_job("queued")
    state.paused_at = "2026-11-13T00:00:10+00:00"
    _fold_pause(state, "2026-11-13T00:00:16+00:00")
    assert state.paused_total_sec == 0
    assert state.hold_sec == 6
    assert state.paused_at is None


def test_pause_stamps_an_open_interval_until_resume():
    with TestClient(create_app()) as client:
        sign_in()
        state = _clock_job("running")
        state.started_at = "2026-11-13T00:00:00+00:00"
        get_manager()._jobs[state.id] = state
        assert client.post("/api/queue/pause").json()["paused"] is True
        paused = client.get(f"/api/jobs/{state.id}").json()
        assert paused["status"] == "paused"
        assert paused["paused_at"]
        assert paused["paused_total_sec"] == 0
        assert client.post("/api/queue/resume").json()["paused"] is False
        resumed = client.get(f"/api/jobs/{state.id}").json()
        assert resumed["status"] == "running"
        assert resumed["paused_at"] is None
        assert resumed["paused_total_sec"] >= 0
        assert resumed["hold_sec"] == resumed["paused_total_sec"]


def test_pause_resume_and_delete_history(monkeypatch):
    monkeypatch.setenv("EVC_INLINE_JOBS", "1")
    with TestClient(create_app()) as client:
        sign_in()
        created = client.post(
            "/api/jobs",
            files={"file": ("空视频.mp4", b"not a video", "video/mp4")},
            data={"fps": "1", "concurrency": "1"},
        )
        assert created.status_code == 200, created.text
        job_id = created.json()["id"]
        assert client.get("/api/queue").json() == {"paused": False}
        paused = client.post("/api/queue/pause")
        assert paused.status_code == 200, paused.text
        assert paused.json() == {"paused": True}
        assert client.get("/api/queue").json()["paused"] is True
        resumed = client.post("/api/queue/resume")
        assert resumed.json() == {"paused": False}
        cleared = client.delete("/api/jobs")
        assert cleared.status_code == 200, cleared.text
        assert cleared.json() == {"ok": True, "deleted": 1}
        assert client.get("/api/jobs").json() == []
        assert client.get(f"/api/jobs/{job_id}").status_code == 404
        assert not video_dir(job_id).exists()
        again = client.delete("/api/jobs")
        assert again.json()["deleted"] == 0


def test_clear_queue_keeps_finished_jobs(monkeypatch):
    monkeypatch.setenv("EVC_INLINE_JOBS", "1")
    with TestClient(create_app()) as client:
        sign_in()
        finished = client.post(
            "/api/jobs",
            files={"file": ("已结束.mp4", b"not a video", "video/mp4")},
            data={"fps": "1", "concurrency": "1"},
        )
        assert finished.status_code == 200, finished.text
        finished_id = finished.json()["id"]
        assert finished.json()["status"] in {"failed", "done"}
        assert client.post("/api/queue/pause").json()["paused"] is True
        waiting = client.post(
            "/api/jobs",
            files={"file": ("排队.mp4", b"not a video", "video/mp4")},
            data={"fps": "1", "concurrency": "1"},
        )
        assert waiting.status_code == 200, waiting.text
        waiting_id = waiting.json()["id"]
        assert waiting.json()["status"] == "queued"
        assert video_dir(waiting_id).exists()
        cleared = client.delete("/api/queue")
        assert cleared.status_code == 200, cleared.text
        assert cleared.json() == {"ok": True, "deleted": 1}
        assert client.get("/api/queue").json()["paused"] is True
        body = client.get("/api/jobs").json()
        ids = [item["id"] for item in body]
        assert waiting_id not in ids
        assert finished_id in ids
        assert not video_dir(waiting_id).exists()
        assert video_dir(finished_id).exists()
        assert client.delete("/api/queue").json()["deleted"] == 0


def test_queue_pause_survives_restart():
    with TestClient(create_app()) as client:
        sign_in()
        assert client.post("/api/queue/pause").json()["paused"] is True
        created = client.post(
            "/api/jobs",
            files={"file": ("排队.mp4", b"not a video", "video/mp4")},
            data={"fps": "1", "concurrency": "1"},
        )
        assert created.status_code == 200, created.text
        job_id = created.json()["id"]
        assert created.json()["status"] == "queued"
    reset_manager()
    with TestClient(create_app()) as client:
        sign_in()
        assert client.get("/api/queue").json()["paused"] is True
        time.sleep(0.3)
        held = client.get(f"/api/jobs/{job_id}")
        assert held.status_code == 200, held.text
        assert held.json()["status"] == "queued"


def test_pause_keeps_new_jobs_queued_until_resume():
    with TestClient(create_app()) as client:
        sign_in()
        assert client.post("/api/queue/pause").json()["paused"] is True
        created = client.post(
            "/api/jobs",
            files={"file": ("空视频.mp4", b"not a video", "video/mp4")},
            data={"fps": "1", "concurrency": "1"},
        )
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["status"] == "queued"
        time.sleep(0.3)
        held = client.get(f"/api/jobs/{body['id']}")
        assert held.json()["status"] == "queued"
        assert "API Key" not in held.json()["message"]
        assert client.post("/api/queue/resume").json()["paused"] is False
        deadline = time.time() + 5
        status = "queued"
        message = ""
        while time.time() < deadline:
            current = client.get(f"/api/jobs/{body['id']}").json()
            status = current["status"]
            message = current["message"]
            if status in {"failed", "done", "cancelled"}:
                break
            time.sleep(0.05)
        assert status == "failed"
        assert "API Key" in message


def test_feature_routes_require_login():
    with TestClient(create_app()) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/settings").status_code == 200
        listed = client.get("/api/jobs")
        assert listed.status_code == 401
        assert listed.json()["detail"] == "请先登录"
        created = client.post(
            "/api/jobs",
            files={"file": ("空视频.mp4", b"not a video", "video/mp4")},
        )
        assert created.status_code == 401
        assert created.json()["detail"] == "请先登录"
        batch = client.post(
            "/api/jobs/batch",
            files=[("files", ("第一段.mp4", b"not a video", "video/mp4"))],
        )
        assert batch.status_code == 401
        assert batch.json()["detail"] == "请先登录"
        opened = client.post("/api/system/open-dir", json={"target": "exports"})
        assert opened.status_code == 401
        assert opened.json()["detail"] == "请先登录"
        saved = client.post("/api/jobs/" + "a" * 32 + "/output/save")
        assert saved.status_code == 401
        assert saved.json()["detail"] == "请先登录"
        revealed = client.post(f"/api/jobs/{'a' * 32}/reveal")
        assert revealed.status_code == 401
        assert revealed.json()["detail"] == "请先登录"
        imported = client.post("/api/jobs/import", json={"paths": ["/tmp/none.mp4"]})
        assert imported.status_code == 401
        assert imported.json()["detail"] == "请先登录"
        dropped = client.post("/api/system/dropped-paths")
        assert dropped.status_code == 401
        assert dropped.json()["detail"] == "请先登录"
        choose = client.post("/api/system/choose-import")
        assert choose.status_code == 401
        assert choose.json()["detail"] == "请先登录"
        assert client.get("/api/queue").status_code == 401
        assert client.post("/api/queue/pause").status_code == 401
        assert client.post("/api/queue/resume").status_code == 401
        assert client.delete("/api/jobs").status_code == 401
        sign_in()
        assert client.get("/api/jobs").status_code == 200


def test_reveal_opens_the_import_folder_not_the_local_copy(monkeypatch, tmp_path):
    monkeypatch.setenv("EVC_INLINE_JOBS", "1")
    seen: list[Path] = []

    def fake_reveal(path: Path) -> None:
        seen.append(path)

    monkeypatch.setattr("app.api.routes.reveal_in_file_manager", fake_reveal)
    original = tmp_path / "导入" / "片子.mp4"
    original.parent.mkdir()
    original.write_bytes(b"original-bytes")
    with TestClient(create_app()) as client:
        sign_in()
        copied = client.post(
            "/api/jobs",
            files={"file": ("片子.mp4", b"not a video", "video/mp4")},
        )
        assert copied.status_code == 200, copied.text
        copied_id = copied.json()["id"]
        forgotten = client.post(f"/api/jobs/{copied_id}/reveal")
        assert forgotten.status_code == 404
        assert forgotten.json()["detail"] == "没有记下导入时的位置。重新导入后才能打开原来的文件夹"
        assert seen == []

        created = client.post(
            "/api/jobs",
            files={"file": ("片子.mp4", b"not a video", "video/mp4")},
            data={"origin_path": str(original)},
        )
        assert created.status_code == 200, created.text
        job_id = created.json()["id"]
        opened = client.post(f"/api/jobs/{job_id}/reveal")
        assert opened.status_code == 200, opened.text
        assert Path(opened.json()["path"]) == original.resolve()
        assert seen == [original.resolve()]
        assert "videos" in str(get_manager()._jobs[job_id].source_path)
        assert Path(get_manager()._jobs[job_id].source_path) != original.resolve()
        original.unlink()
        missing = client.post(f"/api/jobs/{job_id}/reveal")
        assert missing.status_code == 404
        assert missing.json()["detail"] == "原来的视频已经不在导入时的位置"
        assert seen == [original.resolve()]


def test_import_records_the_original_folder(monkeypatch, tmp_path):
    monkeypatch.setenv("EVC_INLINE_JOBS", "1")
    folder = tmp_path / "素材"
    folder.mkdir()
    video = folder / "口播.mp4"
    video.write_bytes(b"abc")
    seen: list[Path] = []
    monkeypatch.setattr("app.api.routes.reveal_in_file_manager", lambda path: seen.append(Path(path)))
    with TestClient(create_app()) as client:
        sign_in()
        created = client.post("/api/jobs/import", json={"paths": [str(folder)], "fps": 1, "concurrency": 1})
        assert created.status_code == 200, created.text
        body = created.json()
        assert [item["filename"] for item in body["jobs"]] == ["口播.mp4"]
        opened = client.post(f"/api/jobs/{body['jobs'][0]['id']}/reveal")
        assert opened.status_code == 200, opened.text
        assert Path(opened.json()["path"]) == video.resolve()
        assert seen == [video.resolve()]


def test_iframe_import_reads_paths_from_the_desktop_process(monkeypatch, tmp_path):
    folder = tmp_path / "素材"
    folder.mkdir()
    video = folder / "片子.mp4"
    video.write_bytes(b"abc")
    opened: list[str] = []

    monkeypatch.setattr(
        "app.api.routes.take_native_drop_paths",
        lambda: [{"path": str(video), "kind": "file"}, {"path": str(folder), "kind": "dir"}],
    )
    monkeypatch.setattr("app.api.routes.choose_import_paths", lambda: opened.append("panel") or [str(folder)])
    monkeypatch.setattr("app.api.routes.desktop_available", lambda: True)
    with TestClient(create_app()) as client:
        sign_in()
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["desktop"] is True
        dropped = client.post("/api/system/dropped-paths")
        assert dropped.status_code == 200, dropped.text
        assert dropped.json()["paths"][0]["path"] == str(video)
        picked = client.post("/api/system/choose-import")
        assert picked.status_code == 200, picked.text
        assert picked.json()["error"] == ""
        assert picked.json()["files"] == [{"path": str(video.resolve()), "label": "素材/片子.mp4"}]
        assert opened == ["panel"]
        monkeypatch.setattr("app.api.routes.desktop_available", lambda: False)
        closed = client.post("/api/system/choose-import")
        assert closed.status_code == 200, closed.text
        assert closed.json() == {"files": [], "error": ""}
        assert opened == ["panel"]
        assert client.get("/api/health").json()["desktop"] is False


def test_reveal_in_file_manager_selects_the_file(monkeypatch, tmp_path):
    from app.api import routes

    video = tmp_path / "片子.mp4"
    video.write_bytes(b"x")
    calls: list[list[str]] = []

    def fake_popen(command, **kwargs):
        calls.append(list(command))
        return None

    monkeypatch.setattr(routes.subprocess, "Popen", fake_popen)

    monkeypatch.setattr(routes.sys, "platform", "darwin")
    routes.reveal_in_file_manager(video)
    assert calls == [["open", "-R", str(video)]]

    calls.clear()
    monkeypatch.setattr(routes.sys, "platform", "win32")
    routes.reveal_in_file_manager(video)
    assert calls == [["explorer", f"/select,{video}"]]

    calls.clear()
    monkeypatch.setattr(routes.sys, "platform", "linux")
    routes.reveal_in_file_manager(video)
    assert calls == [["xdg-open", str(video.parent)]]

    missing = tmp_path / "gone.mp4"
    with pytest.raises(FileNotFoundError):
        routes.reveal_in_file_manager(missing)
    assert calls == [["xdg-open", str(video.parent)]]
