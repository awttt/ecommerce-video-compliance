from pathlib import Path

from app.core.windows_webview import (
    NETFX_CONFIG,
    install_netfx_configs,
    prepare_install_tree,
    prepare_windows_webview,
    unblock_mark_of_the_web,
)

ROOT = Path(__file__).resolve().parents[1]


def test_packaged_config_matches_the_runtime_copy():
    packaged = (ROOT / "packaging" / "VideoCompliance.exe.config").read_text(encoding="utf-8")
    assert packaged == NETFX_CONFIG
    assert 'loadFromRemoteSources enabled="true"' in NETFX_CONFIG


def test_unblock_removes_only_the_zone_stream(tmp_path):
    dll = tmp_path / "pythonnet" / "runtime" / "Python.Runtime.dll"
    dll.parent.mkdir(parents=True)
    dll.write_bytes(b"MZ")
    mark = Path(str(dll) + ":Zone.Identifier")
    mark.write_text("[ZoneTransfer]\nZoneId=3\n", encoding="utf-8")
    note = tmp_path / "readme.txt"
    note.write_text("keep", encoding="utf-8")
    note_mark = Path(str(note) + ":Zone.Identifier")
    note_mark.write_text("ZoneId=3", encoding="utf-8")

    assert unblock_mark_of_the_web(tmp_path) == 1
    assert dll.read_bytes() == b"MZ"
    assert not mark.exists()
    assert note_mark.read_text(encoding="utf-8") == "ZoneId=3"
    assert unblock_mark_of_the_web(tmp_path) == 0


def test_install_tree_writes_configs_beside_the_host_and_clr_loader(tmp_path):
    exe = tmp_path / "VideoCompliance.exe"
    exe.write_bytes(b"MZ")
    clr = tmp_path / "_internal" / "clr_loader" / "ffi" / "dlls" / "amd64" / "ClrLoader.dll"
    clr.parent.mkdir(parents=True)
    clr.write_bytes(b"MZ")
    runtime = tmp_path / "_internal" / "pythonnet" / "runtime" / "Python.Runtime.dll"
    runtime.parent.mkdir(parents=True)
    runtime.write_bytes(b"MZ")
    mark = Path(str(runtime) + ":Zone.Identifier")
    mark.write_text("ZoneId=3", encoding="utf-8")

    prepare_install_tree(tmp_path, exe)

    assert not mark.exists()
    assert (tmp_path / "VideoCompliance.exe.config").read_text(encoding="utf-8") == NETFX_CONFIG
    assert (clr.parent / "ClrLoader.dll.config").read_text(encoding="utf-8") == NETFX_CONFIG
    again = install_netfx_configs(tmp_path, exe)
    assert again
    assert (tmp_path / "VideoCompliance.exe.config").read_text(encoding="utf-8") == NETFX_CONFIG


def test_prepare_skips_an_unfrozen_process():
    prepare_windows_webview()


def test_desktop_checks_webview_before_opening_a_window():
    desktop = (ROOT / "app" / "desktop.py").read_text(encoding="utf-8")
    assert "--check-webview" in desktop
    assert "prepare_windows_webview()" in desktop
    assert "import webview.platforms.winforms" in desktop
