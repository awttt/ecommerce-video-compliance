"""让打包后的 Windows 桌面窗口能加载 pythonnet。

pywebview 在 Windows 上先导入 WinForms，这一步会通过 pythonnet 加载
``_internal/pythonnet/runtime/Python.Runtime.dll``。用户从下载页拿到的安装包带有
来源标记（Zone.Identifier）。.NET Framework 因此拒绝解析
``Python.Runtime.Loader.Initialize``，PyInstaller 就弹出「无法执行脚本 run」。

这里做两件事，都发生在 ``import clr`` 之前：

- 去掉安装目录里 dll/exe/pyd 上的 Zone.Identifier。
- 在程序和 ClrLoader.dll 旁边放上 ``loadFromRemoteSources``，让根应用程序域允许加载这些本机程序集。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

NETFX_CONFIG = """<?xml version="1.0" encoding="utf-8"?>
<configuration>
  <runtime>
    <loadFromRemoteSources enabled="true" />
  </runtime>
</configuration>
"""

_MARKED_SUFFIXES = {".dll", ".exe", ".pyd"}
_ZONE_STREAM = ":Zone.Identifier"


def unblock_mark_of_the_web(root: Path) -> int:
    """删掉下载标记。没有这条附加流时忽略，不删文件本身。"""
    removed = 0
    if not root.is_dir():
        return removed
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in _MARKED_SUFFIXES:
            continue
        try:
            os.remove(str(path) + _ZONE_STREAM)
        except OSError:
            continue
        removed += 1
    return removed


def _write_config(path: Path) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        current = path.read_text(encoding="utf-8") if path.is_file() else ""
        if current != NETFX_CONFIG:
            path.write_text(NETFX_CONFIG, encoding="utf-8")
    except OSError:
        return


def install_netfx_configs(root: Path, exe: Path) -> list[Path]:
    """配置写到 exe 旁边，也写到每个 ClrLoader.dll 旁边。"""
    written: list[Path] = []
    targets = [exe.with_name(exe.name + ".config")]
    if root.is_dir():
        targets.extend(path.with_name(path.name + ".config") for path in root.rglob("ClrLoader.dll"))
    seen: set[Path] = set()
    for target in targets:
        resolved = target.resolve() if target.parent.exists() else target
        if resolved in seen:
            continue
        seen.add(resolved)
        _write_config(target)
        written.append(target)
    return written


def prepare_install_tree(root: Path, exe: Path) -> None:
    unblock_mark_of_the_web(root)
    install_netfx_configs(root, exe)


def prepare_windows_webview() -> None:
    """只处理冻结后的 Windows 程序。开发时直接运行不需要这一步。"""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    exe = Path(sys.executable)
    prepare_install_tree(exe.resolve().parent, exe)
