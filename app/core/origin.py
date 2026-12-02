"""导入时的原始路径。历史里打开的是这个位置，不是程序复制的那一份。"""

from __future__ import annotations

import os
import sys
import urllib.parse
from pathlib import Path

from app.paths import data_dir, video_dir

_VIDEO_SUFFIXES = {
    ".mp4",
    ".mov",
    ".mkv",
    ".avi",
    ".webm",
    ".m4v",
    ".flv",
    ".wmv",
    ".mpeg",
    ".mpg",
    ".ts",
}
_SKIP_DIRS = {"__MACOSX"}
_MAX_DEPTH = 32
_MAX_BYTES = 2 * 1024 * 1024 * 1024
_IMPORT_LIMIT = 20


def is_inside_data(path: Path) -> bool:
    try:
        path.resolve().relative_to(data_dir().resolve())
    except (OSError, ValueError):
        return False
    return True


def is_app_copy(path: Path, job_id: str) -> bool:
    if not job_id:
        return False
    try:
        path.resolve().relative_to(video_dir(job_id).resolve())
    except (OSError, ValueError):
        return False
    return True


def remember_origin(uploaded_name: str, candidate: str | None) -> str:
    """只收下和这次上传同名、并且不在程序数据目录里的原文件。"""
    if not candidate or not str(candidate).strip():
        return ""
    try:
        path = Path(str(candidate).strip()).expanduser()
    except OSError:
        return ""
    if not path.is_absolute() or not path.is_file():
        return ""
    try:
        resolved = path.resolve()
    except OSError:
        return ""
    names = {Path(uploaded_name).name, path.name, resolved.name}
    names.discard("")
    if path.name not in names or Path(uploaded_name).name not in {path.name, resolved.name}:
        return ""
    if is_inside_data(resolved):
        return ""
    return str(resolved)


def normalize_dropped_path(raw: str) -> str:
    text = urllib.parse.unquote(str(raw).strip())
    if text.lower().startswith("file://"):
        parsed = urllib.parse.urlparse(text)
        text = urllib.parse.unquote(parsed.path or "")
        if os.name == "nt" and len(text) >= 3 and text[0] == "/" and text[2] == ":":
            text = text[1:]
    return text


def consume_drop_records(records: list[tuple[str, str]]) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in records:
        raw = item[1] if len(item) > 1 else ""
        text = normalize_dropped_path(raw)
        if not text or text in seen:
            continue
        path = Path(text)
        if path.is_dir():
            kind = "dir"
        elif path.is_file():
            kind = "file"
        else:
            continue
        seen.add(text)
        found.append({"path": str(path), "kind": kind})
    return found


def desktop_available() -> bool:
    """审核页在控制台的 iframe 里，看不到 pywebview。有桌面窗口时改走本机接口。"""
    try:
        import webview
    except Exception:
        return False
    try:
        return bool(webview.windows)
    except Exception:
        return False


def enable_native_drop_paths() -> None:
    """让桌面窗口在拖放时记下原路径。页面再用 take_native_drop_paths 取走。"""
    from webview.dom import _dnd_state

    if _dnd_state.get("evc_listening"):
        return
    _dnd_state["num_listeners"] = int(_dnd_state.get("num_listeners") or 0) + 1
    _dnd_state["evc_listening"] = True


def take_native_drop_paths() -> list[dict[str, str]]:
    from webview.dom import _dnd_state

    records = [tuple(item) for item in list(_dnd_state.get("paths") or [])]
    _dnd_state["paths"] = []
    return consume_drop_records(records)  # type: ignore[arg-type]


def expand_import_paths(
    paths: list[str],
    *,
    limit: int = _IMPORT_LIMIT,
) -> tuple[list[tuple[Path, str]], str]:
    """把选中的文件和文件夹收成视频列表。标签带文件夹名，方便和拖放结果对齐。"""
    found: list[tuple[Path, str]] = []
    seen: set[Path] = set()
    overflow = 0

    def add(path: Path, label: str) -> None:
        nonlocal overflow
        if path.suffix.lower() not in _VIDEO_SUFFIXES:
            return
        try:
            resolved = path.resolve()
            size = resolved.stat().st_size
        except OSError:
            return
        if resolved in seen or not resolved.is_file() or is_inside_data(resolved):
            return
        if size <= 0 or size > _MAX_BYTES:
            return
        if len(found) >= limit:
            overflow += 1
            return
        seen.add(resolved)
        found.append((resolved, label))

    def walk(directory: Path, label_prefix: str, depth: int) -> None:
        if depth > _MAX_DEPTH:
            return
        try:
            root = directory.resolve()
            children = sorted(directory.iterdir(), key=lambda item: item.name)
        except OSError:
            return
        for child in children:
            name = child.name
            if not name or name.startswith(".") or name in _SKIP_DIRS:
                continue
            try:
                resolved = child.resolve()
            except OSError:
                continue
            if resolved.parent != root:
                continue
            label = f"{label_prefix}/{name}" if label_prefix else name
            if child.is_dir():
                walk(child, label, depth + 1)
            elif child.is_file():
                add(child, label)

    for raw in paths:
        if not str(raw).strip():
            continue
        try:
            path = Path(str(raw).strip()).expanduser()
        except OSError:
            continue
        if path.is_dir():
            walk(path, path.name, 1)
        elif path.is_file():
            add(path, path.name)

    error = f"一次最多 {limit} 个，还有 {overflow} 个没有加入" if overflow else ""
    return found, error


def choose_import_paths() -> list[str]:
    if sys.platform == "darwin":
        return _choose_mac_files_and_folders()
    return _choose_webview_files()


def _choose_webview_files() -> list[str]:
    import webview
    from webview import FileDialog

    if not webview.windows:
        return []
    chosen = webview.windows[0].create_file_dialog(FileDialog.OPEN, allow_multiple=True)
    if not chosen:
        return []
    return [str(item) for item in chosen]


def _choose_mac_files_and_folders() -> list[str]:
    from threading import Semaphore

    import AppKit
    from PyObjCTools import AppHelper

    box: dict[str, list[str]] = {"paths": []}
    done = Semaphore(0)

    def open_panel() -> None:
        panel = AppKit.NSOpenPanel.openPanel()
        panel.setCanChooseFiles_(True)
        panel.setCanChooseDirectories_(True)
        panel.setAllowsMultipleSelection_(True)
        panel.setTitle_("选择视频或文件夹")
        if panel.runModal() == AppKit.NSFileHandlingPanelOKButton:
            box["paths"] = [str(url.path()) for url in panel.URLs()]
        done.release()

    AppHelper.callAfter(open_panel)
    done.acquire()
    return box["paths"]
