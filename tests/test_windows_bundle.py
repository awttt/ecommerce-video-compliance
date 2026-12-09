import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "evc_windows_bundle",
    ROOT / "packaging" / "evc_windows_bundle.py",
)
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)
drop_windows_os_dlls = _MODULE.drop_windows_os_dlls
is_windows_os_dll = _MODULE.is_windows_os_dll


def test_os_dlls_match_and_python_runtime_does_not():
    assert is_windows_os_dll("ucrtbase.dll")
    assert is_windows_os_dll("UCRTBASE.DLL")
    assert is_windows_os_dll(r"C:\Windows\System32\ucrtbase.dll")
    assert is_windows_os_dll("api-ms-win-crt-runtime-l1-1-0.dll")
    assert is_windows_os_dll(r"_internal\api-ms-win-core-console-l1-1-0.dll")
    assert is_windows_os_dll("ext-ms-win-ntuser-window-l1-1-0.dll")

    assert not is_windows_os_dll("python312.dll")
    assert not is_windows_os_dll("python3.dll")
    assert not is_windows_os_dll("VCRUNTIME140.dll")
    assert not is_windows_os_dll("VCRUNTIME140_1.dll")
    assert not is_windows_os_dll("msvcp140.dll")
    assert not is_windows_os_dll(r"numpy.libs\msvcp140-a4c2229bdc2a2a630acdc095b4d86008.dll")
    assert not is_windows_os_dll("libcrypto-3.dll")


def test_drop_windows_os_dlls_keeps_the_python_runtime():
    entries = [
        ("python312.dll", r"C:\Python\python312.dll", "BINARY"),
        ("VCRUNTIME140.dll", r"C:\Python\VCRUNTIME140.dll", "BINARY"),
        ("VCRUNTIME140_1.dll", r"C:\Python\VCRUNTIME140_1.dll", "BINARY"),
        ("ucrtbase.dll", r"C:\Windows\System32\ucrtbase.dll", "BINARY"),
        ("api-ms-win-crt-runtime-l1-1-0.dll", r"C:\Windows\System32\api-ms-win-crt-runtime-l1-1-0.dll", "BINARY"),
        ("numpy.libs/msvcp140.dll", r"C:\site\numpy.libs\msvcp140.dll", "BINARY"),
    ]
    kept = drop_windows_os_dlls(entries)
    assert kept == [entries[0], entries[1], entries[2], entries[5]]


def test_packaging_drops_os_dlls_and_ci_starts_the_installed_exe():
    spec = (ROOT / "packaging" / "evc.spec").read_text(encoding="utf-8")
    workflow = (ROOT / ".github" / "workflows" / "windows-package.yml").read_text(encoding="utf-8")
    installer = (ROOT / "scripts" / "build_installer.ps1").read_text(encoding="utf-8")
    assert "drop_windows_os_dlls" in spec
    assert '_load_packaging("evc_windows_bundle")' in spec
    assert "check_windows_runtime.ps1" in installer
    assert workflow.count("check_windows_runtime.ps1") == 2
    assert 'Join-Path $env:LOCALAPPDATA "Programs\\VideoCompliance\\VideoCompliance.exe"' in workflow
    assert 'dist\\VideoCompliance\\VideoCompliance.exe' not in workflow
    assert "rthook_windows_webview.py" in spec
    assert "--check-webview" in workflow
    runtime = (ROOT / "scripts" / "check_windows_runtime.ps1").read_text(encoding="utf-8")
    assert "Python.Runtime.dll" in runtime
    assert "ClrLoader.dll" in runtime
    assert 'loadFromRemoteSources\\s+enabled="true"' in runtime
    build = (ROOT / "scripts" / "build_windows.ps1").read_text(encoding="utf-8")
    assert "VideoCompliance.exe.config" in build
    assert "VideoCompliance.exe.config" in installer
