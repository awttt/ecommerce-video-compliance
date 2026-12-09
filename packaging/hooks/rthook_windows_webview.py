"""PyInstaller 运行时钩子：在业务代码导入 clr 之前处理 pythonnet。"""

import sys

if sys.platform == "win32" and getattr(sys, "frozen", False):
    try:
        from app.core.windows_webview import prepare_windows_webview

        prepare_windows_webview()
    except Exception:
        pass
