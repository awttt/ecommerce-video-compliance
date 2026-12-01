"""桌面窗口里，点预览不能把整页导航到视频地址。

macOS 的 WKWebView 会把点在 <video> 上的动作当成一次文档跳转。
跳到 /media 或 /output 时，视频类型显示不出来，工具页就剩一块白的。
这种跳转带有目标 frame。画面自己换源拉流没有目标 frame，取消它会让
新地址加载失败，播放和暂停就点不了。响应阶段不再拦截，避免把已经放行的拉流掐掉。
"""

from __future__ import annotations

import logging
import re
import sys
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

_PLAYBACK = re.compile(r"/api/jobs/[0-9a-f]{32}/(?:media|output)$")


def is_playback_navigation(url: str) -> bool:
    path = urlsplit(url).path
    return _PLAYBACK.search(path) is not None


def should_cancel_playback(url: str, *, target_frame: bool) -> bool:
    """只取消会换掉当前页面的跳转。没有目标 frame 的请求是画面拉流。"""
    if not target_frame:
        return False
    try:
        return is_playback_navigation(url)
    except Exception:
        return False


def install_playback_navigation_guard() -> None:
    """装不上就算了。拦跳转只影响点画面后的表现，不该拖住整个窗口启动。"""
    if sys.platform != "darwin":
        return
    try:
        _install()
    except Exception:
        log.warning("桌面预览跳转拦截没有装上，点画面可能仍会被当成页面跳转", exc_info=True)
        return
    log.info("桌面预览跳转拦截已启用")


def _install() -> None:
    from webview.platforms.cocoa import BrowserView
    import WebKit

    parent = BrowserView.BrowserDelegate
    if getattr(parent, "_evc_playback_guard", False):
        return
    # 在类体里覆盖，PyObjC 才会带上原来的 block 签名。事后替换函数会丢掉这个签名，
    # WebKit 就认为完成回调没被调用，窗口起不来。
    # 调用父类时用当初的 Python 函数。选择器会按当前实现转发，装上子类后再调会绕回自己。
    original_action = parent.webView_decidePolicyForNavigationAction_decisionHandler_.callable
    cancel = getattr(WebKit, "WKNavigationActionPolicyCancel", 0)

    class PlaybackGuardDelegate(parent):
        def webView_decidePolicyForNavigationAction_decisionHandler_(self, webview, action, handler):
            if should_cancel_playback(_action_url(action), target_frame=_has_target_frame(action)):
                handler(cancel)
                return None
            return original_action(self, webview, action, handler)

    PlaybackGuardDelegate._evc_playback_guard = True
    BrowserView.BrowserDelegate = PlaybackGuardDelegate


def _action_url(action: object) -> str:
    try:
        return str(action.request().URL().absoluteString() or "")
    except Exception:
        return ""


def _has_target_frame(action: object) -> bool:
    try:
        return action.targetFrame() is not None
    except Exception:
        return True
