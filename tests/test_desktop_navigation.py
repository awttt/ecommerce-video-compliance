from app.core.desktop_navigation import is_playback_navigation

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


def test_guard_failure_does_not_stop_startup(monkeypatch):
    from app.core import desktop_navigation

    def boom():
        raise AttributeError("pywebview 换了内部结构")

    monkeypatch.setattr(desktop_navigation.sys, "platform", "darwin")
    monkeypatch.setattr(desktop_navigation, "_install", boom)

    desktop_navigation.install_playback_navigation_guard()
