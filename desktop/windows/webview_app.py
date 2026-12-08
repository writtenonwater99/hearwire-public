"""Hearwire for Windows with the Mac panel's interface, in a WebView2 window.

Run: ``pythonw desktop\\windows\\webview_app.py [--config PATH] [--debug]``

The page is the local ``webview_ui/assets/index.html`` (loaded from disk, no web server and no
network requests of its own). It talks to ``webview_ui.bridge.WebViewBridge`` through
``window.pywebview.api`` and is kept live through ``window.__hwPush``. The window is frameless,
transparent and topmost; ``webview_ui.win32_window`` adds the DWM glass, rounded corners, pinned
click-through and the notification-area icon.
"""
import argparse
import os
from pathlib import Path
import sys

if __package__ in (None, ""):
    # Started as a script (the update relauncher does this): anchor imports to this checkout.
    _root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(_root))
    sys.path.insert(0, str(_root / "core"))
    __package__ = "desktop.windows"

TITLE = "Hearwire"
MISSING_WEBVIEW = ("Hearwire's new panel needs pywebview with the Microsoft Edge WebView2 runtime.\n\n"
                   "Install it into Hearwire's Python with:\n    python -m pip install pywebview\n\n"
                   "Hearwire Tray (the classic panel) keeps working without it.")


def _notice(message):
    """Tell the owner, with a Windows message box when there is no console."""
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, message, TITLE, 0x40)  # MB_ICONINFORMATION
            return
        except Exception:  # noqa: BLE001 - fall back to stderr
            pass
    print(message, file=sys.stderr)


def default_config():
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return (Path(base) / "Hearwire" / "tray.json").resolve()
    return (Path.home() / ".hearwire" / "tray.json").resolve()


def window_options(bridge_api, prefs, index):
    """The pywebview window: frameless, transparent, topmost, the saved size, the local page."""
    from .webview_ui.bridge import COMPACT_HEIGHT, HOME_SIZE, WINDOW_MIN

    height = COMPACT_HEIGHT if prefs.get("compact") else HOME_SIZE[1]
    return dict(title=TITLE, url=index.as_uri(), js_api=bridge_api, width=HOME_SIZE[0], height=height,
                min_size=WINDOW_MIN, frameless=True, easy_drag=False, transparent=True, on_top=True,
                resizable=True, focus=True, background_color="#000000", text_select=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Hearwire's WebView2 panel for Windows")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--debug", action="store_true", help="Open the WebView developer tools.")
    args = parser.parse_args(argv)

    from .webview_ui import INDEX

    try:
        import webview
    except ImportError:
        _notice(MISSING_WEBVIEW)
        return 2
    if not INDEX.is_file():
        _notice(f"Hearwire's panel files are missing ({INDEX}). Reinstall or update Hearwire.")
        return 2

    from .webview_ui.bridge import JsApi, WebViewBridge
    from .webview_ui.win32_window import Win32WindowController

    config = (args.config or default_config()).resolve()
    bridge = WebViewBridge.from_profile(config)
    controller = Win32WindowController()
    prefs = bridge.prefs()
    window = webview.create_window(**window_options(JsApi(bridge), prefs, INDEX))

    def shown():
        hwnd = controller.handle_of(window, TITLE)
        if hwnd:
            controller.attach(hwnd, dark=prefs["theme"] != "light", backdrop=prefs["glass"])
        bridge.attach_window(window, controller)
        controller.start_tray(on_toggle=bridge.toggle_window, on_pin=bridge.toggle_pin, on_quit=bridge.quit_app)

    def closing():
        bridge.close()
        controller.close()

    window.events.shown += shown
    window.events.closing += closing
    # The caption reader and live pump start with the app, before the page asks for anything.
    bridge.start()
    storage = config.parent / "webview"
    try:
        webview.start(gui="edgechromium", debug=args.debug, private_mode=True, storage_path=str(storage),
                      http_server=False)
    finally:
        closing()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
