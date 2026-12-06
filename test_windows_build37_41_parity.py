"""Windows tray parity with Mac Builds 37-41, runnable without a Windows desktop.

1. Settings -> Design -> Show Bella portrait (a compact microphone replaces the face).
2. Mute and Skip stay clickable on a pinned, click-through panel.
3. A soft, translucent-looking panel outline and a softer glass shadow and glow.
4. Delegated/subagent threads stay out of Needs attention ("Needs you").
5. Relaxed taps stay taps (0.55 s), and click transients never latch the tap VAD.
"""
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from desktop.windows import backdrop, design, outer_glow, panel, pin_layer, portrait_player, press, threads
from desktop.windows.capture import FRAME_BYTES, FRAME_SAMPLES, SAMPLE_RATE


# 1. Show Bella portrait -------------------------------------------------------------------


def test_show_portrait_defaults_on_and_only_an_explicit_false_hides_it():
    assert design.show_portrait({}) is True
    assert design.show_portrait({"show_portrait": True}) is True
    assert design.show_portrait({"show_portrait": "off"}) is True  # Only the saved boolean counts.
    assert design.show_portrait({"show_portrait": False}) is False
    assert panel.portrait_shown(SimpleNamespace(root=SimpleNamespace())) is True
    assert panel.portrait_shown(SimpleNamespace(root=SimpleNamespace(show_portrait=False))) is False
    assert panel.COMPACT_MIC_COLUMN_DIP[0] < panel.COMPACT_COLUMN_DIP[0]
    assert panel.COMPACT_MIC_COLUMN_DIP[1] == panel.COMPACT_COLUMN_DIP[1]  # Same strip height.


class _Label:
    def __init__(self):
        self.configured = []

    def configure(self, **options):
        self.configured.append(options)


class _Theme:
    mode, dpi = "dark", 96
    colors = {"fg": "#FFFFFF"}

    def __init__(self):
        self.calls = []

    def icon(self, label, *, hover=False, size=None, ink=None, gap=None):
        self.calls.append((label, size, ink, hover))
        return f"{label}:{size}:{ink}:{'hover' if hover else 'rest'}"


@pytest.mark.parametrize("compact", [False, True])
def test_mic_face_replaces_the_portrait_with_one_talk_microphone(compact):
    label, theme = _Label(), _Theme()
    model = dict(mic=False, opening=False)
    face = portrait_player.MicFace(label, theme, compact, model)
    assert label.update_glass_ground == face.sync  # Glass repaints reach it like the portrait.
    face.show_still()
    size = portrait_player.MIC_FACE_DIP[compact]
    image = label.configured[-1]["image"]
    assert image[0] == f"Talk mic:{size}:fg:rest"
    assert dict(zip(image[1::2], image[2::2])) == {
        "disabled": f"Talk mic:{size}:disabled_ink:rest", "active": f"Talk mic:{size}:fg:hover"}
    assert label.configured[-1]["compound"] == "image"
    # Unchanged state never reconfigures the button (no timers, no churn).
    face.update(dict(model), 3)
    assert len(label.configured) == 1
    # Listening lights the microphone; it is the same Talk control throughout.
    face.update(dict(model, mic=True), 0)
    assert label.configured[-1]["image"][0] == f"Talk mic:{size}:signal_ink:rest"
    face.update(dict(model, mic=False, opening=True), 0)
    assert len(label.configured) == 2  # Opening shares the live look.
    face.refresh_preferences()  # A theme change repaints.
    assert len(label.configured) == 3
    assert portrait_player.mic_face_ink({}) == "fg"


# 2. Pinned Mute and Skip -----------------------------------------------------------------


class _Widget:
    def __init__(self, name, *, disabled=False, viewable=True):
        self.accessible_name, self.disabled, self.viewable = name, disabled, viewable
        self.invoked = 0
        self.states = []

    def winfo_exists(self):
        return True

    def winfo_viewable(self):
        return self.viewable

    def instate(self, spec):
        return spec == ["disabled"] and self.disabled

    def invoke(self):
        self.invoked += 1

    def state(self, spec):
        self.states.append(tuple(spec))

    # show_hover reads geometry and posts Enter/Leave; nothing to do here.
    def winfo_rootx(self):
        return 0

    winfo_rooty = winfo_width = winfo_height = winfo_rootx

    def event_generate(self, *_args, **_kwargs):
        pass


class _Api:
    """Enough of the native surface for the hotspot window procedure."""

    def __init__(self):
        self.captured_by = None

    def message_time(self):
        return 0

    def capture(self, hwnd):
        self.captured_by = hwnd

    def captured(self):
        return self.captured_by

    def release(self):
        self.captured_by = None

    def rect(self, _hwnd, ref):
        box = ref._obj
        box.left, box.top, box.right, box.bottom = 100, 100, 130, 124
        return True

    def cursor_pos(self, _ref):
        return True

    def visible(self, _hwnd):
        return False  # The test hotspots are fake handles, never shown native windows.

    def setpos(self, *_args):
        return True


def _pinned_layer(mute, skip):
    queue = []
    home = SimpleNamespace(pinned_actions=(mute, skip))
    pages = SimpleNamespace(home=home, current=home, sheet=None, notice=None)
    tray = SimpleNamespace(popup=object(), pages=pages, presenting=False, restyling=False,
                           compact_drag=None, menu_open=False, pinned=True, toggle_pin=Mock(),
                           root=SimpleNamespace(after_idle=lambda fn, *args: queue.append((fn, args))))
    layer = pin_layer.PinLayer(tray, api=_Api())
    layer.through = 0x1234  # Passing input through, as a pinned Home does.
    return layer, queue


def _run(queue):
    while queue:
        fn, args = queue.pop(0)
        fn(*args)


def test_pinned_home_registers_mute_and_skip_as_the_only_extra_hit_regions():
    mute, skip = _Widget("Mute"), _Widget("Skip", disabled=True)
    layer, _queue = _pinned_layer(mute, skip)
    assert [spot.kind for spot in layer.spots()] == ["pin", "face", "mute", "skip"]
    assert layer.action_widgets() == (mute, skip)  # A disabled Skip keeps its region; a click is a no-op.
    assert layer.face_widget() is None  # The face still phases through.
    pages = layer.tray.pages
    pages.sheet = object()
    assert layer.action_widgets() == (None, None)  # Sheets take input back.
    pages.sheet = None
    skip.viewable = False
    assert layer.action_widgets() == (mute, None)
    layer.through = None  # Unpinned: Tk handles Mute and Skip itself.
    assert layer.action_widgets() == (None, None)


def test_a_click_on_a_pinned_action_hotspot_invokes_it_once_without_unpinning():
    mute, skip = _Widget("Mute"), _Widget("Skip", disabled=True)
    layer, queue = _pinned_layer(mute, skip)
    hwnds = (0x51, 0x52)
    for spot, hwnd, widget in zip(layer.actions, hwnds, (mute, skip)):
        spot.hwnd, spot.covering = hwnd, widget
    mute_hwnd, skip_hwnd = hwnds
    assert layer._input(mute_hwnd, 0x0084, 0, 0) == 1  # WM_NCHITTEST: HTCLIENT, so it takes the click.
    assert layer._input(mute_hwnd, 0x0021, 0, 0) == 3  # WM_MOUSEACTIVATE: MA_NOACTIVATE.
    inside = (5 << 16) | 5
    assert layer._input(mute_hwnd, 0x0201, 1, inside) == 0
    assert layer._input(mute_hwnd, 0x0202, 0, inside) == 0
    _run(queue)
    assert mute.invoked == 1 and not layer.tray.toggle_pin.called
    # A press released outside the control cancels, as on a native button.
    layer._input(mute_hwnd, 0x0201, 1, inside)
    layer._input(mute_hwnd, 0x0202, 0, (500 << 16) | 500)
    _run(queue)
    assert mute.invoked == 1
    # A disabled Skip takes the click but does nothing.
    layer._input(skip_hwnd, 0x0201, 1, inside)
    layer._input(skip_hwnd, 0x0202, 0, inside)
    _run(queue)
    assert skip.invoked == 0
    # A click queued for a control that the panel has since replaced is dropped.
    layer._input(mute_hwnd, 0x0201, 1, inside)
    layer._input(mute_hwnd, 0x0202, 0, inside)
    layer.actions[0].covering = _Widget("Unmute")
    _run(queue)
    assert mute.invoked == 1
    # The pin hotspot keeps toggling the pin.
    layer.pin.hwnd, layer.pin.covering = 0x50, _Widget("Unpin panel")
    layer._input(0x50, 0x0201, 1, inside)
    layer._input(0x50, 0x0202, 0, inside)
    _run(queue)
    layer.tray.toggle_pin.assert_called_once_with(pointer=True)


# 3. Soft outline -------------------------------------------------------------------------


def _distance(a, b):
    return sum(abs(x - y) for x, y in zip(bytes.fromhex(a[1:]), bytes.fromhex(b[1:])))


def test_the_panel_outline_is_a_soft_translucent_edge_not_a_hard_rim():
    assert backdrop.soft_line("#000000", "#FFFFFF", 0) == "#FFFFFF"
    assert backdrop.soft_line("#000000", "#FFFFFF", 1) == "#000000"
    assert backdrop.soft_line("#204060", "#FFFFFF", .5) == "#90A0B0"
    for mode, soft in backdrop.OUTER_LINES.items():
        hard, ground = backdrop.HARD_OUTER_LINES[mode], backdrop.OUTLINE_GROUNDS[mode]
        assert soft == backdrop.soft_line(hard, ground)
        assert 0 < _distance(soft, ground) < .6 * _distance(hard, ground)  # Visible, but gentle.
    assert 0 < backdrop.OUTLINE_OPACITY < .6
    assert 0 < backdrop.SHADOW_PEAK < 56  # The clear-glass shadow no longer reads as a dark outline.


def test_the_speaking_glow_is_softer_but_keeps_its_contour():
    import numpy as np

    assert .7 <= outer_glow.GLOW_PEAK < 1
    colors = outer_glow._colors(np, "dark")
    alpha = colors >> 24
    peak = int(alpha.max())
    assert peak <= round(255 * outer_glow.GLOW_PEAK) and peak > 150  # The halo test's visible rim.
    # Every channel stays premultiplied.
    for shift in (0, 8, 16):
        assert np.all(((colors >> shift) & 255) <= alpha)


# 4. Needs you without delegated threads ---------------------------------------------------


ROWS = [
    dict(origin="pc", thread="main", title="Main", phase="needs"),
    dict(origin="pc", thread="child", title="Child", parent="main", phase="needs"),
    dict(origin="pc", thread="helper", title="Helper", subagent=True, phase="needs"),
    dict(origin="mac", thread="explicit", title="Explicit", subagent=False, parent="", phase="needs"),
    dict(origin="mac", thread="camel", title="Camel", parentThreadId="main", phase="needs"),
]


def test_needs_you_drops_delegated_rows_but_threads_still_browses_them():
    kept = threads.needs_you_rows(ROWS)
    assert [row["thread"] for row in kept] == ["main", "explicit"]
    assert threads.delegated_keys(ROWS) == {("pc", "child"), ("pc", "helper"), ("mac", "camel")}
    assert not threads.is_delegated_row({"parent": "   "}) and not threads.is_delegated_row(None)
    # Threads keeps them one click away behind its Agents filter.
    pinned, regular, hidden = threads.partition_rows(ROWS, show_subagents=True)
    assert len(pinned) + len(regular) == len(ROWS) and hidden == 3


def test_approvals_from_delegated_threads_leave_the_needs_you_badge():
    requests = [dict(id="a", origin="pc", thread="main"), dict(id="b", origin="pc", thread="child"),
                dict(id="c", origin="pc", thread="other", subagent=True), "junk",
                dict(id="d", origin="mac", thread="x", parent="main")]
    kept = threads.needs_you_approvals(requests, threads.delegated_keys(ROWS))
    assert [request["id"] for request in kept] == ["a"]


def _app(**fields):
    from desktop.windows.app import App

    app = App.__new__(App)
    app.device = "pc"
    app.tray = SimpleNamespace(popup=None, refresh_top=Mock())
    app.counts = dict(pending_approvals=3, pending_secret_requests=0)
    app.approval_requests = (dict(id="a", origin="pc", thread="main"), dict(id="b", origin="pc", thread="child"),
                             dict(id="c", origin="pc", thread="helper", subagent=True))
    vars(app).update(fields)
    return app


def test_the_tray_counts_and_badges_only_owner_facing_approvals():
    app = _app()
    # Before the inbox is read, only a flagged request is known to be delegated.
    assert [r["id"] for r in app.needs_you_approvals()] == ["a", "b"]
    assert app.needs_you_counts()["pending_approvals"] == 2
    app.tray.popup = object()
    app.note_attention_rows(ROWS)
    app.tray.refresh_top.assert_called_once()  # Home repaints its badge.
    app.note_attention_rows(ROWS)
    app.tray.refresh_top.assert_called_once()  # Unchanged rows never repaint.
    assert [r["id"] for r in app.needs_you_approvals()] == ["a"]
    assert app.needs_you_counts() == dict(pending_approvals=1, pending_secret_requests=0)
    # Sessions from refresh_recipients mark delegates too.
    app.attention_delegates = set()
    app.session_delegates = {("pc", "child")}
    assert [r["id"] for r in app.needs_you_approvals()] == ["a"]
    # Nothing to subtract: the hub's counts pass through untouched.
    plain = _app(approval_requests=(dict(id="a", origin="pc", thread="main"),))
    assert plain.needs_you_counts() is plain.counts
    assert _app(counts={}).needs_you_counts() == {}


# 5. Tap-to-talk timing -------------------------------------------------------------------


def test_relaxed_taps_stay_taps_until_0_55_seconds():
    assert press.HOLD_AFTER_S == .55 and press.HOLD_AFTER_MS == 550


class _ScriptedVad:
    """Silero stand-in: frames carry their own verdict in the first byte."""

    def __init__(self, _threshold):
        pass

    def prob(self, samples):
        return 1.0 if samples[0] > 0 else 0.0


@pytest.fixture
def reply_vad(monkeypatch):
    listener = SimpleNamespace(DEFAULTS=dict(vad_threshold=.5, vad_start_frames=3, vad_silence_ms=700), Vad=_ScriptedVad)
    monkeypatch.setitem(sys.modules, "listener", listener)
    from desktop.windows.capture import ReplyVAD

    return lambda: ReplyVAD(silence_s=1.15)


SPEECH, QUIET = b"\xff\x3f" + bytes(FRAME_BYTES - 2), bytes(FRAME_BYTES)
SILENCE_FRAMES = -(-1.15 * SAMPLE_RATE // FRAME_SAMPLES)


def _feed(vad, frames):
    for frame in frames:
        vad.feed(frame)


def test_without_the_guard_a_three_frame_click_latches_and_auto_stops(reply_vad):
    vad = reply_vad()
    _feed(vad, [SPEECH] * 3 + [QUIET] * int(SILENCE_FRAMES))
    assert vad.started and vad.finished  # The defect: a click ended the tap at once.


def test_guarded_press_and_release_clicks_never_latch(reply_vad):
    vad = reply_vad()
    held = [SPEECH] * 3 + [QUIET] * 8 + [SPEECH] * 3  # Press click, a pause, release click.
    vad.guard_transients(len(held))
    _feed(vad, held + [QUIET] * 2 + [SPEECH] * 4 + [QUIET] * 60)  # A pop in the tail, then quiet.
    assert not vad.started and not vad.finished  # The microphone stays open for the owner to speak.
    assert vad.onset_frames() == 3  # The guard has expired.


def test_a_short_real_word_after_a_tap_still_auto_stops(reply_vad):
    vad = reply_vad()
    vad.guard_transients(4)
    word = [SPEECH] * 8  # About 0.26 s, right after release.
    _feed(vad, [QUIET] * 4 + word)
    assert vad.started and not vad.finished
    assert vad.frames[-len(word):] == word  # Nothing of the word is lost to the guard.
    _feed(vad, [QUIET] * int(SILENCE_FRAMES))
    assert vad.finished


def test_after_the_guard_a_normal_onset_latches(reply_vad):
    vad = reply_vad()
    vad.guard_transients(0)
    strict = vad.onset_frames()
    _feed(vad, [QUIET] * 20)
    assert strict == 6 and vad.onset_frames() == 3
    _feed(vad, [SPEECH] * 3)
    assert vad.started


def test_talk_guards_transients_once_when_hands_free_listening_begins(monkeypatch):
    from test_windows_talk import FakeDesk, hybrid_app

    guards = []

    class Desk(FakeDesk):
        def vad(self):
            class Vad:
                started = finished = False
                frames = []

                def guard_transients(self, buffered):
                    guards.append(buffered)

                def feed(self, frame):
                    self.frames.append(frame)
            return Vad()

    desk = Desk()
    app = hybrid_app(desk, monkeypatch)
    app.press_talk("pointer")
    capture = desk.talk.capture
    started = list(guards)  # The capture may first listen hands-free for a frame before the press lands.
    for when in (.1, .2, .3):  # Held: frames buffer with the press click, unchecked.
        desk.tick(when)
    assert guards == started and capture.hands_free is False
    desk.time = .45  # Released before 0.55 s: a tap that keeps listening.
    app.release_talk("pointer")
    assert desk.talk.capture is capture and capture.hands_free is True
    unchecked = len(capture.frames) - capture.checked_frames
    desk.tick(.5)
    # Re-armed for the whole hold plus this tick's frame, so the release click is covered.
    assert guards == [*started, unchecked + 1]
    desk.tick(.6)
    desk.tick(.7)
    assert guards == [*started, unchecked + 1]



def test_delegated_approval_identities_include_native_thread_and_session():
    requests = [
        {"id": "a", "thread": "t3:thread:subagent:one"},
        {"id": "b", "session": "thread:delegated-task:two"},
        {"id": "c", "origin": "pc", "session": "leaf"},
        {"id": "d", "origin": "other", "session": "leaf"},
        {"id": "e", "thread": "t3:normal"},
    ]
    assert threads.needs_you_approvals(requests, {("pc", "leaf")}) == tuple(requests[3:])


def test_inline_mic_uses_the_mute_and_skip_glyph_size():
    label, theme = _Label(), _Theme()
    face = portrait_player.MicFace(label, theme, False, dict(mic=False, opening=False), inline=True)
    face.show_still()
    assert label.configured[-1]["image"][0] == "Talk mic:None:fg:rest"
