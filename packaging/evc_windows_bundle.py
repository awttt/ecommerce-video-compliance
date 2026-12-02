"""Windows system DLLs that must stay out of the PyInstaller directory.

``python312.dll`` is loaded from ``_internal``. Windows then looks for its
dependencies in that directory first. API-set stubs (``api-ms-win-*.dll``,
``ext-ms-win-*.dll``) and ``ucrtbase.dll`` belong to the OS. Copies taken from
the build machine fail on another Windows build, and the bootloader reports
that as ``Failed to load Python DLL`` / ``LoadLibrary`` error 126 before any
application code runs. The VC runtime DLLs stay; they are the redistributable
Python actually needs.
"""

from __future__ import annotations

from pathlib import Path

_OS_DLL_NAMES = frozenset({"ucrtbase.dll"})


def is_windows_os_dll(name: str) -> bool:
    """True when ``name`` is an OS API set or the Universal CRT."""
    base = Path(str(name).replace("\\", "/")).name.lower()
    return (
        base in _OS_DLL_NAMES
        or base.startswith("api-ms-win-")
        or base.startswith("ext-ms-win-")
    )


def drop_windows_os_dlls(entries):
    """Return TOC entries that are not Windows OS DLLs."""
    kept = []
    for entry in entries:
        if any(is_windows_os_dll(str(field)) for field in entry[:2]):
            continue
        kept.append(entry)
    return kept
