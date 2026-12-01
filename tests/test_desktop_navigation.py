from app.core.desktop_navigation import is_playback_navigation, should_cancel_playback

JOB = "87ae4a29db664c83852052773a7b3d6b"


def test_playback_navigation_matches_preview_and_output_only():
    assert is_playback_navigation(f"http://127.0.0.1:8765/api/jobs/{JOB}/media")
    assert is_playback_navigation(f"http://127.0.0.1:8765/api/jobs/{JOB}/output")
    assert is_playback_navigation(f"/api/jobs/{JOB}/media")
    assert not is_playback_navigation(f"http://127.0.0.1:8765/api/jobs/{JOB}")
    assert not is_playback_navigation(f"http://127.0.0.1:8765/api/jobs/{JOB}/export")
    assert not is_playback_navigation(f"http://127.0.0.1:8765/api/jobs/{JOB}/strip/1")
    assert not is_playback_navigation("http://127.0.0.1:8780/tools")
    assert not is_playback_navigation(f"http://127.0.0.1:8765/api/jobs/{'g' * 32}/media")


def test_document_navigation_to_preview_is_cancelled():
    assert should_cancel_playback(f"http://127.0.0.1:8765/api/jobs/{JOB}/media", target_frame=True)
    assert should_cancel_playback(f"http://127.0.0.1:8765/api/jobs/{JOB}/output", target_frame=True)


def test_media_load_without_a_target_frame_is_not_cancelled():
    assert not should_cancel_playback(f"http://127.0.0.1:8765/api/jobs/{JOB}/output", target_frame=False)
    assert not should_cancel_playback(f"/api/jobs/{JOB}/media", target_frame=False)


def test_other_pages_are_not_cancelled():
    assert not should_cancel_playback("http://127.0.0.1:8780/tools", target_frame=True)
    assert not should_cancel_playback(f"http://127.0.0.1:8765/api/jobs/{JOB}/export", target_frame=True)


def test_guard_failure_does_not_stop_startup(monkeypatch):
    from app.core import desktop_navigation

    def boom():
        raise AttributeError("pywebview 换了内部结构")

    monkeypatch.setattr(desktop_navigation.sys, "platform", "darwin")
    monkeypatch.setattr(desktop_navigation, "_install", boom)

    desktop_navigation.install_playback_navigation_guard()
