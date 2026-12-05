"""Isolated Windows smoke check for the app and all modeless windows."""
import time

from .app import App
from .capture import FRAME_BYTES


class FakeBackend:
    voice_enabled = False
    push_enabled = True

    def sessions(self):
        return [TARGET]

    def interrupt_events(self):
        pass

    def listening(self, _enabled):
        pass

    def utterance(self, wav):
        if not wav.startswith(b"RIFF"):
            raise RuntimeError("Smoke audio did not produce a WAV")
        return dict(verdict="send", transcript="Example voice draft", address="", message="Example voice draft",
                    candidates=[TARGET], sessions=[], echo="Example voice draft", auto_send_voice=False,
                    risky=False, verification="off")


TARGET = dict(origin="smoke", thread="smoke-thread", label="Example thread", name="Example thread",
              agent="Example agent", machine="This computer", route="local", ago=0,
              online=True, readable=True, last=None)


def check(root, config):
    app = App(root, config, {}, FakeBackend(), "smoke", "Smoke test", smoke=True)
    failure = []
    mic_closed = []

    class FakeMicrophone:
        def drain(self):
            return [bytes(FRAME_BYTES)]

        def close(self):
            mic_closed.append(True)

    def fake_key(key, _modifiers=0, _code=0, callback=None):
        if callback is None:
            root.hotkeys.pop(key, None)
        else:
            root.hotkeys[key] = callback
        return True

    def pairing_review():
        app.open_pairing()
        app.ask(app.windows["pairing"], "Review hub address", "Hub address: https://example.test",
                yes=lambda: None)

    def find_control(window, kind, text=None):
        widgets = list(window.winfo_children())
        while widgets:
            widget = widgets.pop()
            widgets.extend(widget.winfo_children())
            if widget.winfo_class() == kind and (text is None or widget.cget("text") == text):
                return widget
        return None

    def flagged_review():
        app.echo({"message": "Example voice draft", "candidates": [TARGET], "tripwire_risky": True})
        chooser = find_control(app.windows["echo"], "TCombobox")
        if chooser is None or chooser.get() != "Choose a recipient" or chooser.current() != -1:
            raise RuntimeError("Flagged draft did not require recipient selection")

    steps = iter([
        ("pairing", app.open_pairing),
        ("confirm", pairing_review),
        ("settings", app.open_settings),
        ("health", app.show_health),
        ("notice", lambda: app.notice("Smoke notice", show=True)),
        ("mic", app.show_push),
        ("echo", lambda: app.echo({"message": "Example voice draft", "candidates": [TARGET]})),
        ("echo", flagged_review),
    ])

    def advance():
        try:
            if not app.tray.added:
                raise RuntimeError("Windows notification area did not accept the smoke icon")
            key, open_window = next(steps)
            open_window()
            window = app.windows[key]
            if window.winfo_viewable():
                check_window(key, window)
            else:
                binding = window.bind("<Map>", lambda event: check_window(key, window, binding)
                                      if event.widget is window else None, add="+")
        except StopIteration:
            app.quit()
        except Exception as exc:
            failure.append(str(exc))
            app.quit()

    def check_window(key, window, binding=None):
        if binding is not None:
            window.unbind("<Map>", binding)
        if not window.winfo_viewable() or window.winfo_toplevel() is not app.tray.panel:
            failure.append(f"{key} did not map in the tray window")
            app.quit()
            return
        root.after(60, lambda: close(key))

    def close(key):
        if key == "confirm":
            window = app.windows[key]
            no = find_control(window, "TButton", "No")
            yes = find_control(window, "TButton", "Yes")
            if (no is None or yes is None or window.focus_displayof() is not no
                    or no.cget("style") != "Ink.Dialog.TButton" or yes.cget("style") != "Dialog.TButton"):
                failure.append("Pairing confirmation did not present and focus the safe default")
                app.quit()
                return
        app.dismiss(key)
        if key == "notice" and (app.tray.pages.notice is not None or app.status == "Smoke notice"):
            failure.append("Closing the banner left the notice visible")
            app.quit()
            return
        if key == "confirm":
            app.dismiss("pairing")
        advance()

    def wait_for_draft(deadline):
        if "echo" in app.windows and app.talk.draft and mic_closed:
            app.cancel_talk()
            app.tray._dismiss()
            advance()
        elif time.monotonic() >= deadline:
            failure.append("Tap to talk did not close the fixture mic and show a draft")
            app.quit()
        else:
            root.after(60, lambda: wait_for_draft(deadline))

    def stop_tap():
        if not app.mic_active or app.tray.popup is None:
            failure.append("Tap did not keep the fixture microphone and panel open")
            app.quit()
            return
        stop = app.tray.talk_button
        if stop is None or stop.cget("text") != "Stop and review" or stop.instate(["disabled"]):
            failure.append("The Talk control did not offer Stop and review")
            app.quit()
            return
        stop.invoke()
        wait_for_draft(time.monotonic() + 4)

    def start():
        try:
            if root.tk is not None:
                raise RuntimeError("Tk loaded before the first window")
            root.key = fake_key
            app.reachable = True
            app.talk.mic = FakeMicrophone
            app.tray._open()
            root.after_idle(check_panel)
        except Exception as exc:
            failure.append(str(exc))
            app.quit()

    def check_panel():
        try:
            if not app.tray.popup.winfo_viewable():
                raise RuntimeError("Tray flyout did not map")
            app.tray.toggle_pin()
            if not app.tray.pinned or not app.tray.popup.attributes("-topmost"):
                raise RuntimeError("Pinned tray panel did not stay on top")
            app.tray.toggle_pin()
            if app.tray.pinned:
                raise RuntimeError("Tray panel did not unpin")
            app.tray.talk_button.invoke()
            root.after(350, stop_tap)
        except Exception as exc:
            failure.append(str(exc))
            app.quit()

    root.after(100, start)
    def timeout():
        failure.append("Smoke test did not complete its map and capture steps")
        app.quit()

    root.after(8000, timeout)
    root.run()
    if failure:
        print("Smoke failed: " + failure[0])
        return 1
    print("Smoke passed: notification icon, tray panel, pinned mode, tap-to-talk draft, eight window cases, and clean shutdown")
    return 0
