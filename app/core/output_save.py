"""把已经生成的成片复制到用户选中的文件夹。"""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Callable
from pathlib import Path

_NAME_LIMIT = 80


def rendered_output_file(job_id: str, output_path: str | None, root: Path) -> Path | None:
    """只接受这个任务目录里的 clean.mp4。"""
    if not isinstance(output_path, str) or not output_path.strip():
        return None
    if not re.fullmatch(r"[0-9a-f]{32}", job_id or ""):
        return None
    try:
        resolved = Path(output_path).resolve()
        base = root.resolve()
    except OSError:
        return None
    if resolved.parent != base or resolved.name != "clean.mp4":
        return None
    if resolved.is_symlink() or not resolved.is_file():
        return None
    try:
        if resolved.stat().st_size <= 0:
            return None
    except OSError:
        return None
    return resolved


def download_name(filename: str) -> str:
    leaf = (filename or "").replace("\\", "/").split("/")[-1]
    leaf = re.sub(r"[\x00-\x1f<>:\"|?*]+", " ", leaf)
    stem = Path(leaf).stem
    stem = re.sub(r"\s+", " ", stem).strip().strip(".")[:_NAME_LIMIT]
    if not stem or stem in {".", ".."}:
        return "成片.mp4"
    return f"{stem}_成片.mp4"


def _result(ok: bool, message: str, *, cancelled: bool = False, filename: str = "") -> dict:
    return {"ok": ok, "cancelled": cancelled, "message": message, "filename": filename}


def _folder_choice(choice: object) -> Path | None:
    if choice is None or choice in ("", (), []):
        return None
    if isinstance(choice, (list, tuple)):
        if len(choice) != 1 or not isinstance(choice[0], str):
            raise ValueError("请只选择一个文件夹")
        text = choice[0]
    elif isinstance(choice, str):
        text = choice
    else:
        raise ValueError("保存位置无效")
    text = text.strip()
    if not text:
        return None
    path = Path(text)
    if not path.is_absolute() or path.is_symlink() or not path.is_dir():
        raise ValueError("保存位置无效")
    return path


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        return False
    return True


def _unique_file(folder: Path, name: str) -> Path:
    candidate = folder / name
    if not candidate.exists() and not candidate.is_symlink():
        return candidate
    stem = Path(name).stem
    for index in range(2, 100):
        candidate = folder / f"{stem} {index}.mp4"
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
    raise ValueError("所选文件夹里同名文件太多")


def _copy_verified(source: Path, destination: Path) -> None:
    temporary = destination.parent / f".{destination.name}.{os.getpid()}.part"
    try:
        with source.open("rb") as incoming, temporary.open("wb") as outgoing:
            shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)
            outgoing.flush()
            os.fsync(outgoing.fileno())
        if temporary.stat().st_size != source.stat().st_size:
            raise ValueError("保存后的文件和成片不一致")
        os.replace(temporary, destination)
    except Exception:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise
    if destination.stat().st_size != source.stat().st_size:
        try:
            destination.unlink()
        except OSError:
            pass
        raise ValueError("保存后的文件和成片不一致")


def save_rendered_video(
    source: Path,
    filename: str,
    *,
    choose_folder: Callable[[], object],
    blocked_roots: tuple[Path, ...] = (),
) -> dict:
    if source.is_symlink() or not source.is_file() or source.stat().st_size <= 0:
        return _result(False, "还没有成片")
    try:
        choice = choose_folder()
    except Exception:
        return _result(False, "保存对话框没有打开")
    try:
        folder = _folder_choice(choice)
    except ValueError as exc:
        return _result(False, str(exc))
    if folder is None:
        return _result(False, "", cancelled=True)
    for root in blocked_roots:
        if _inside(folder, root):
            return _result(False, "不能保存到程序数据目录")
    try:
        destination = _unique_file(folder, download_name(filename))
        _copy_verified(source, destination)
    except ValueError as exc:
        return _result(False, str(exc))
    except OSError:
        return _result(False, "没有写到所选文件夹")
    return _result(True, "", filename=destination.name)
