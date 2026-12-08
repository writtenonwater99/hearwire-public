"""Hearwire's WebView2 panel for Windows: the Mac panel's HTML interface in a native glass window.

- ``bridge.WebViewBridge``: the Python side of ``window.pywebview.api`` and the live push pump.
- ``win32_window.Win32WindowController``: frameless glass, topmost, pinned click-through and the tray icon.
- ``desktop.windows.webview_app``: the entry point that starts pywebview with the local ``assets/``.

Nothing here imports Tk, and everything imports on Linux so the bridge can be tested headless.
"""
from pathlib import Path

ASSETS = Path(__file__).resolve().with_name("assets")
INDEX = ASSETS / "index.html"
