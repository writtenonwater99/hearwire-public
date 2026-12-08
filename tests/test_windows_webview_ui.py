"""Headless checks for the WebView2 panel's bridge, native window layer and entry point."""
import inspect
import json
import struct
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from desktop.windows import backend as backend_module
from desktop.windows import webview_app
from desktop.windows.webview_ui import bridge as bridge_module
from desktop.windows.webview_ui import win32_window
from desktop.windows.webview_ui.bridge import (API_METHODS, CaptionFeed, JsApi, LocalMeter, WebViewBridge,
                                               clean_caption, levels, partition_inbox, read_mac_playback)
from desktop.windows.webview_ui.win32_window import (Win32WindowController, pass_through, point_in_rects,
                                                     sanitize_rects, scale_rects)

SNAPSHOT_KEYS = {"connected", "status_text", "you", "speaker", "devices", "muted", "speaking", "captions",
                 "home_inbox", "attention_count", "health", "prefs", "sound_mix", "voices", "update"}
WAIT = 3.0


def wait_for(predicate, timeout=WAIT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# ------------------------------------------------------------------------------------------ fakes

class NoMeter:
    def __init__(self, frame=None):
        self.frame = frame
        self.closed = False

    def read(self):
        return self.frame

    def close(self):
        self.closed = True


@dataclass(frozen=True)
class Cap:
    pid: int
    utterance: int
    piece: int
    text: str


class FakeCaptionReader:
    def __init__(self, frames=()):
        self.frames = list(frames)
        self.closed = False
        self.reads = 0

    def read(self):
        self.reads += 1
        return self.frames.pop(0) if self.frames else None

    def close(self):
        self.closed = True


STATE = {
    "you": "pc1", "speaker": "pc1", "muted": False,
    "devices": [{"id": "pc1", "name": "Desk PC", "form": "desktop", "online": True},
                {"id": "mac1", "name": "MacBook", "platform": "macos", "online": False}],
    "recent": [{"device": "pc1", "text": "Fix the flaky test", "agent": "codex"}],
}

INBOX = {"projects": [{"threads": [
    {"origin": "pc1", "thread": "t-needs", "title": "Needs a decision", "phase": "needs",
     "status": "needs_approval", "pinned": False, "at": 30},
    {"origin": "pc1", "thread": "t-pin", "title": "Pinned plan", "phase": "finished", "status": "done",
     "pinned": True, "at": 10},
    {"origin": "mac1", "thread": "t-work", "title": "Busy build", "phase": "working", "status": "working",
     "pinned": False, "at": 20,
     "children": [{"origin": "mac1", "thread": "thread:subagent:1", "title": "Helper", "phase": "working",
                   "subagent": True, "at": 21}]},
    {"origin": "pc1", "thread": "t-done", "title": "Old thread", "phase": "finished", "status": "done",
     "pinned": False, "at": 5},
]}], "issues": []}


class FakeBackend(backend_module.RemoteBackend):
    def __init__(self, state=None, inbox=None):
        super().__init__("https://hub.example.ts.net", "fixture-token")
        self.hub_state = dict(state or STATE)
        self.inbox = inbox or INBOX
        self.paths = []
        self.calls = []
        self.streams = []
        self.lock = threading.Lock()

    def _json(self, path, obj=None, **options):
        with self.lock:
            self.paths.append(path)
        if path.startswith("/v1/inbox"):
            return self.inbox
        raise AssertionError(f"unexpected hub path {path}")

    def state(self):
        self.calls.append(("state",))
        return dict(self.hub_state)

    def approvals(self):
        return {"requests": [{"id": "ap1", "origin": "pc1", "thread": "t-needs", "tool": "Bash"}]}

    def attention_threads(self, *, snoozed=False):
        rows, issues = self._inbox_rows(self.inbox)
        return [row for row in rows if row.get("phase") == "needs"], issues

    def answer_approval(self, approval_id, decision):
        self.calls.append(("answer", approval_id, decision))
        return {"ok": True}

    def speaker(self, id):
        self.calls.append(("speaker", id))
        self.hub_state["speaker"] = id
        return dict(self.hub_state)

    def mute(self, muted):
        self.calls.append(("mute", muted))
        self.hub_state["muted"] = muted
        return {"ok": True}

    def skip(self):
        self.calls.append(("skip",))
        return {"ok": True}

    def voice_catalog(self):
        voice = dict(accent="US", source="kokoro", license="apache", status="ready", installed=True)
        return {"default": "bella", "by_agent": {},
                "voices": [dict(voice, id="bella", name="Bella"), dict(voice, id="adam", name="Adam")]}

    def select_voice(self, voice, agent=None):
        self.calls.append(("voice", voice))
        return {"ok": True}

    def inbox_count(self):
        return sum(1 for path in self.paths if path.startswith("/v1/inbox"))

    def events(self, stop):
        script = self.streams.pop(0) if self.streams else None
        if script is None:
            stop.wait(10)
            return
        for item in script:
            if isinstance(item, BaseException):
                raise item
            yield item


def make_bridge(tmp_path, *, backend=None, meter=None, captions=None, settings=None, pushes=None, **options):
    pushes = [] if pushes is None else pushes
    caption_feed = captions or CaptionFeed(tmp_path, opener=lambda root, changed: FakeCaptionReader())
    return WebViewBridge(tmp_path / "tray.json", settings=settings or {}, backend=backend,
                         device="pc1", speaker_root=tmp_path, meter=meter or NoMeter(), captions=caption_feed,
                         push=lambda kind, payload: pushes.append((kind, payload)), debounce=0.02,
                         sound_root=tmp_path, update_root=tmp_path, **options)


# ---------------------------------------------------------------------------------- local playback

def write_mac_v2(root, *, active=1, lease=None, accepted=None, bands=(0.5, 0.4, 0.3, 0.2), flags=0,
                 voice="bella", title="Fix the build", agent="claudeAgent", origin="pc1", rev=2):
    name, size, frame, magic = bridge_module.MAC_V2
    now = time.monotonic()
    data = bytearray(size)
    struct.pack_into("<I", data, 0, rev)
    frame.pack_into(data, 4, magic, active, now if lease is None else lease, now if accepted is None else accepted,
                    *bands, flags, voice.encode(), title.encode(), agent.encode(), origin.encode(), b"thread-1")
    struct.pack_into("<I", data, size - 4, rev)
    (Path(root) / name).write_bytes(bytes(data))


def test_mac_meter_layout_matches_the_speaker_writer():
    import mac_playback_meter

    assert bridge_module.MAC_V1[:2] == (mac_playback_meter.NAME, mac_playback_meter.SIZE)
    assert bridge_module.MAC_V2[:2] == (mac_playback_meter.NAME_V2, mac_playback_meter.SIZE_V2)
    assert bridge_module.MAC_V1[2].format == mac_playback_meter.FRAME.format
    assert bridge_module.MAC_V2[2].format == mac_playback_meter.FRAME_V2.format
    assert bridge_module.FLAG_OPENING == mac_playback_meter.FLAG_OPENING


def test_reads_a_live_mac_playback_v2_frame(tmp_path):
    write_mac_v2(tmp_path, flags=bridge_module.FLAG_OPENING)
    frame = read_mac_playback(tmp_path)
    assert frame["title"] == "Fix the build" and frame["agent"] == "claudeAgent" and frame["voice"] == "bella"
    assert frame["opening"] is True and frame["source"] == "mac-playback-v2"
    assert frame["bands"] == pytest.approx((0.5, 0.4, 0.3, 0.2))


def test_stale_levels_are_silence_and_an_expired_lease_is_idle(tmp_path):
    now = time.monotonic()
    write_mac_v2(tmp_path, accepted=now - 1)
    assert read_mac_playback(tmp_path)["bands"] == (0.0, 0.0, 0.0, 0.0)
    write_mac_v2(tmp_path, lease=now - 5)
    assert read_mac_playback(tmp_path) is None
    write_mac_v2(tmp_path, active=0)
    assert read_mac_playback(tmp_path) is None


def test_a_torn_frame_is_skipped(tmp_path):
    write_mac_v2(tmp_path, rev=3)  # odd revision: the writer was mid-update
    assert read_mac_playback(tmp_path) is None


def test_reads_the_real_mac_meter_writer(tmp_path):
    np = pytest.importorskip("numpy")
    from mac_playback_meter import PlaybackMeter

    class Stream:
        def write(self, part):
            return False

    meter = PlaybackMeter(str(tmp_path))
    try:
        meter.describe({"title": "Ship it", "source": "codex"}, "bella")
        meter.write(Stream(), np.full(1920, 0.2, dtype=np.float32))
        assert wait_for(lambda: (read_mac_playback(tmp_path) or {}).get("title") == "Ship it")
        frame = read_mac_playback(tmp_path)
        assert frame["agent"] == "codex" and frame["voice"] == "bella"
    finally:
        meter.close()
    assert read_mac_playback(tmp_path) is None


def test_local_meter_prefers_the_windows_speaker_mapping(tmp_path):
    @dataclass(frozen=True)
    class Frame:
        bands: tuple = (0.9, 0.1, 0.1, 0.1)
        title: str = "From Windows"
        agent: str = "codex"
        voice: str = "bella"
        thread: bytes = b""
        opening: bool = False
        origin: str = "pc1"

    class Reader:
        def __init__(self, frame):
            self.frame = frame

        def read(self):
            return self.frame

    write_mac_v2(tmp_path, title="From the file")
    assert LocalMeter(tmp_path, windows_reader=Reader(Frame())).read()["title"] == "From Windows"
    assert LocalMeter(tmp_path, windows_reader=Reader(None)).read()["title"] == "From the file"


def test_levels_are_rounded_rms_and_peak():
    assert levels((0.0, 0.0, 0.0, 0.0)) == (0.0, 0.0)
    rms, peak = levels((1.0, 0.0, 0.0, 0.0))
    assert rms == 0.5 and peak == 1.0


def test_speaking_checks_the_local_meter_before_the_hub(tmp_path):
    hub = FakeBackend(dict(STATE, speaking={"active": True, "until": time.time() + 60, "title": "Hub line"}))
    local = {"bands": (0.6, 0.6, 0.6, 0.6), "voice": "bella", "title": "Local line", "agent": "codex",
             "origin": "pc1", "opening": False, "source": "mac-playback-v2"}
    bridge = make_bridge(tmp_path, backend=hub, meter=NoMeter(local))
    bridge.refresh()
    speaking = bridge.snapshot()["speaking"]
    assert speaking["status_label"] == "Now speaking" and speaking["title"] == "Local line"
    assert speaking["source"] == "local" and speaking["rms"] == 0.6 and speaking["platform"] == "desktop"

    bridge.meter = NoMeter(None)
    speaking = bridge.snapshot()["speaking"]
    assert (speaking["status_label"], speaking["title"], speaking["source"]) == ("Now speaking", "Hub line", "hub")

    hub.hub_state.pop("speaking")
    bridge.refresh()
    speaking = bridge.snapshot()["speaking"]
    assert (speaking["status_label"], speaking["title"], speaking["active"]) == (
        "Last routed", "Fix the flaky test", False)

    hub.hub_state["recent"] = []
    bridge.refresh()
    assert bridge.snapshot()["speaking"]["status_label"] == "Idle"


def test_opening_frames_read_as_thinking(tmp_path):
    local = {"bands": (0.1,) * 4, "voice": "", "title": "Plan", "agent": "", "origin": "", "opening": True,
             "source": "windows-playback"}
    assert make_bridge(tmp_path, meter=NoMeter(local)).snapshot()["speaking"]["status_label"] == "Thinking"


# -------------------------------------------------------------------------------------- captions

def test_caption_reader_opens_at_start_and_stays_open_until_close(tmp_path):
    reader = FakeCaptionReader([Cap(1, 7, 0, "Hello **there**"), None, None])
    opened = []
    feed = CaptionFeed(tmp_path, opener=lambda root, changed: opened.append(root) or reader)
    bridge = make_bridge(tmp_path, captions=feed)
    assert not feed.open
    bridge.start()
    try:
        assert feed.open and opened == [tmp_path]          # before the page asks for anything
        assert wait_for(lambda: reader.reads >= 3)          # silence between lines never closes it
        assert feed.open and not reader.closed and len(opened) == 1
    finally:
        bridge.close()
    assert reader.closed and not feed.open


def test_caption_history_follows_one_utterance(tmp_path):
    reader = FakeCaptionReader([Cap(1, 7, 0, "First [piece](https://x.test)."), Cap(1, 7, 1, "Second piece."),
                                Cap(1, 8, 0, "# New line"), None])
    feed = CaptionFeed(tmp_path, opener=lambda root, changed: reader)
    assert feed.read() == ["First piece."]
    assert feed.read() == ["First piece.", "Second piece."]
    assert feed.read() == ["New line"]
    assert feed.read() == []
    assert feed.open


def test_caption_open_failures_retry_later(tmp_path):
    clock = [100.0]
    attempts = []

    def opener(root, changed):
        attempts.append(clock[0])
        if len(attempts) == 1:
            raise OSError("speaker not running yet")
        return FakeCaptionReader([Cap(2, 1, 0, "Back")])

    feed = CaptionFeed(tmp_path, opener=opener, clock=lambda: clock[0])
    assert feed.read() == [] and not feed.open
    assert feed.read() == [] and len(attempts) == 1        # no tight retry loop
    clock[0] += bridge_module.CAPTION_RETRY_S
    assert feed.read() == ["Back"] and feed.open


def test_a_failing_reader_is_reopened(tmp_path):
    class Broken(FakeCaptionReader):
        def read(self):
            raise OSError("gone")

    clock = [0.0]
    readers = [Broken(), FakeCaptionReader([Cap(3, 1, 0, "Again")])]
    feed = CaptionFeed(tmp_path, opener=lambda root, changed: readers.pop(0), clock=lambda: clock[0])
    assert feed.read() == [] and not feed.open
    clock[0] += bridge_module.CAPTION_RETRY_S
    assert feed.read() == ["Again"]


def test_clean_caption_strips_markdown():
    assert clean_caption("## Title with `code` and [a link](https://example.com)") == "Title with code and a link"
    assert clean_caption(None) == ""


# ----------------------------------------------------------------------------------- home activity

def test_inbox_partition_matches_home_sections():
    rows, _ = backend_module.RemoteBackend._inbox_rows(INBOX)
    groups = partition_inbox(rows)
    assert [row["thread"] for row in groups["needs_you"]] == ["t-needs"]
    assert [row["thread"] for row in groups["pinned"]] == ["t-pin"]
    assert [row["thread"] for row in groups["working"]] == ["t-work"]   # the subagent child stays hidden
    assert [row["thread"] for row in groups["recent"]] == ["t-done"]
    item = groups["needs_you"][0]
    assert (item["phase"], item["status"], item["pinned"], item["needs_you"]) == ("needs", "needs_approval",
                                                                                  False, True)
    json.dumps(groups)


def test_delegated_rows_never_land_on_needs_you():
    rows = [{"origin": "pc1", "thread": "t-child", "phase": "needs", "status": "needs_input",
             "parent": "t-parent", "at": 1}]
    groups = partition_inbox(rows)
    assert all(group == [] for group in groups.values())       # it shows on its parent instead


def test_home_reads_the_unsnoozed_unsettled_inbox(tmp_path):
    hub = FakeBackend()
    bridge = make_bridge(tmp_path, backend=hub)
    state = bridge.get_state()
    assert "/v1/inbox?snoozed=false&settled=false" in hub.paths
    assert [row["thread"] for row in state["home_inbox"]["needs_you"]] == ["t-needs"]
    assert state["attention_count"] == 2                   # one thread plus one approval


def test_hub_event_bursts_coalesce_into_one_refresh(tmp_path):
    hub = FakeBackend()
    pushes = []
    bridge = make_bridge(tmp_path, backend=hub, pushes=pushes)
    bridge._events_mode = "streaming"
    bridge._hub_state = dict(STATE)
    bridge._connected = True
    worker = threading.Thread(target=bridge._refresh_loop, daemon=True)
    worker.start()
    try:
        for _ in range(10):
            bridge.handle_event("inbox", {"origin": "pc1"})
        assert wait_for(lambda: any(kind == "state" for kind, _ in pushes))
        time.sleep(0.1)
        assert hub.inbox_count() == 1
        assert sum(1 for kind, _ in pushes if kind == "state") == 1
        assert ("state",) not in hub.calls                  # streaming: the event carried the state
        bridge.handle_event("state", dict(STATE, muted=True))
        assert wait_for(lambda: hub.inbox_count() == 2)
        assert wait_for(lambda: pushes[-1][1]["muted"] is True)
    finally:
        bridge.close()


def test_reconnect_reads_state_and_inbox_again(tmp_path):
    hub = FakeBackend()
    hub.streams = [[("state", dict(STATE)), OSError("dropped")], [("state", dict(STATE))]]
    pushes = []
    bridge = make_bridge(tmp_path, backend=hub, pushes=pushes)
    bridge.start()
    try:
        assert wait_for(lambda: bridge._reconnects >= 1, timeout=5)
        assert wait_for(lambda: hub.inbox_count() >= 2, timeout=5)
        assert ("state",) in hub.calls
        assert bridge.snapshot()["connected"] is True
    finally:
        bridge.close()


# ----------------------------------------------------------------------------------------- snapshot

def test_state_snapshot_has_the_page_contract(tmp_path):
    hub = FakeBackend()
    bridge = make_bridge(tmp_path, backend=hub)
    state = bridge.get_state()
    assert SNAPSHOT_KEYS | {"portrait_data_uri"} == set(state)
    assert state["portrait_data_uri"].startswith("data:image/png;base64,")
    assert state["connected"] is True and state["status_text"] == "Connected"
    assert state["you"] == "pc1" and state["speaker"] == "pc1" and state["muted"] is False
    assert state["devices"][0] == {"id": "pc1", "name": "Desk PC", "platform": "desktop", "online": True,
                                   "active": True, "here": True}
    assert state["devices"][1]["platform"] == "macos" and state["devices"][1]["active"] is False
    assert set(state["speaking"]) >= {"active", "status_label", "title", "agent", "platform", "rms", "peak",
                                      "voice_name"}
    assert set(state["home_inbox"]) >= {"pinned", "working", "needs_you"}
    assert set(state["prefs"]) == {"theme", "accent", "glass", "glow", "pinned", "compact", "opacity", "force_glow"}
    assert set(state["update"]) >= {"state", "installed", "latest", "has_artifact", "busy", "stage", "progress",
                                    "error"}
    assert [v["id"] for v in state["voices"]] == ["bella", "adam"] and state["voices"][0]["selected"]
    json.dumps(state, allow_nan=False)
    assert "portrait_data_uri" not in bridge.snapshot()


def test_unpaired_state_is_honest(tmp_path):
    state = make_bridge(tmp_path, status="").get_state()
    assert state["connected"] is False and state["status_text"] == "Not paired" and state["devices"] == []


def test_controls_reach_the_hub(tmp_path):
    hub = FakeBackend()
    bridge = make_bridge(tmp_path, backend=hub)
    bridge.get_state()
    assert bridge.set_speaker("mac1")["speaker"] == "mac1"
    assert bridge.toggle_mute()["ok"] is True and ("mute", True) in hub.calls
    assert bridge.skip() == {"ok": True}
    assert bridge.decide_approval("ap1", "approve")["ok"] and ("answer", "ap1", "approve") in hub.calls
    assert bridge.set_voice("adam")["ok"] and ("voice", "adam") in hub.calls
    assert bridge.set_voice("Not a voice!")["ok"] is False


def test_attention_lists_threads_and_approvals(tmp_path):
    result = make_bridge(tmp_path, backend=FakeBackend()).get_attention()
    assert [t["thread"] for t in result["threads"]] == ["t-needs"]
    assert [a["id"] for a in result["approvals"]] == ["ap1"] and result["attention_count"] == 2


def test_send_reply_uses_a_receipt_and_reports_the_outcome(tmp_path, monkeypatch):
    seen = {}

    def deliver(backend, target, text, *, receipt_key=None, **_):
        seen.update(target=target, text=text, key=receipt_key)
        from desktop.windows.delivery import DeliveryResult

        return DeliveryResult("delivered")

    monkeypatch.setattr(bridge_module, "deliver_text", deliver)
    bridge = make_bridge(tmp_path, backend=FakeBackend())
    assert bridge.send_reply("pc1", "t-needs", "Ship it") == {"ok": True, "status": "delivered", "code": ""}
    assert seen["target"] == {"origin": "pc1", "thread": "t-needs", "via": "text"} and len(seen["key"]) == 32
    assert bridge.send_reply("pc1", "t-needs", "   ")["ok"] is False


def test_api_failures_come_back_as_dicts(tmp_path):
    bridge = make_bridge(tmp_path)
    assert bridge.set_speaker("pc1") == {"ok": False, "error": "Pair this PC with your hub first."}
    assert bridge.get_threads()["ok"] is False
    assert bridge.open_url("javascript:alert(1)")["ok"] is False
    assert bridge.open_url("http://example.com")["ok"] is False
    opened = []
    bridge.open_external = opened.append
    assert bridge.open_url("https://hearwire.com/#apps") == {"ok": True} and opened == ["https://hearwire.com/#apps"]


# ---------------------------------------------------------------------------------------- live pump

def test_pump_pushes_only_changes_and_slows_down_when_idle(tmp_path):
    pushes = []
    meter = NoMeter(None)
    bridge = make_bridge(tmp_path, meter=meter, pushes=pushes)
    assert bridge.pump_once() == 1 / bridge_module.IDLE_HZ
    assert bridge.pump_once() == 1 / bridge_module.IDLE_HZ
    assert len(pushes) == 1 and pushes[0][0] == "meter" and pushes[0][1]["status_label"] == "Idle"
    meter.frame = {"bands": (0.5, 0.5, 0.5, 0.5), "voice": "bella", "title": "Line", "agent": "codex",
                   "origin": "pc1", "opening": False, "source": "mac-playback-v2"}
    assert bridge.pump_once() == 1 / bridge_module.ACTIVE_HZ
    payload = pushes[-1][1]
    assert payload["active"] is True and payload["rms"] == 0.5 and payload["status_label"] == "Now speaking"
    assert set(payload) >= {"active", "rms", "peak", "captions", "status_label", "title", "agent"}


def test_push_reaches_the_page_through_hw_push(tmp_path):
    class Window:
        def __init__(self):
            self.scripts = []

        def run_js(self, script):
            self.scripts.append(script)

    window = Window()
    bridge = WebViewBridge(None, meter=NoMeter(), captions=CaptionFeed(None, opener=None), window=window,
                           sound_root=tmp_path, update_root=tmp_path)
    bridge.push("meter", {"title": "Ünïcode \"quoted\""})
    assert window.scripts == ['window.__hwPush && window.__hwPush("meter", {"title": "Ünïcode \\"quoted\\""})']


# ------------------------------------------------------------------------------------------- prefs

def test_save_prefs_keeps_every_other_tray_json_key(tmp_path):
    config = tmp_path / "tray.json"
    backend_module.save_settings(config, {"url": "https://hub.example.ts.net", "talk_key": "F8",
                                          "appearance": "light", "update_later": "0.1.0+3"})
    bridge = make_bridge(tmp_path, settings=backend_module.load_settings(config))
    result = bridge.save_prefs({"theme": "dark", "pinned": True, "accent": "#a1b2c3", "opacity": 64.4})
    assert result["ok"] and result["persisted"]
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert saved["appearance"] == "dark" and saved["tray_pinned"] is True and saved["theme_colour"] == "#A1B2C3"
    assert saved["backdrop_opacity"] == 64
    assert saved["url"] == "https://hub.example.ts.net" and saved["talk_key"] == "F8"
    assert saved["update_later"] == "0.1.0+3"
    assert result["prefs"]["theme"] == "dark" and bridge.prefs()["pinned"] is True


def test_save_prefs_rereads_tray_json_before_writing(tmp_path):
    config = tmp_path / "tray.json"
    backend_module.save_settings(config, {"talk_key": "F8"})
    bridge = make_bridge(tmp_path, settings={"talk_key": "F8"})
    backend_module.save_settings(config, {"talk_key": "F8", "show_captions": False})  # the Tk tray wrote meanwhile
    bridge.save_prefs({"glass": "mica"})
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert saved == {"talk_key": "F8", "show_captions": False, "webview_glass": "mica"}


@pytest.mark.parametrize("patch", [{"theme": "neon"}, {"pinned": "yes"}, {"accent": "red"}, {"unknown": 1},
                                   {"opacity": float("nan")}, {}, ["theme"]])
def test_invalid_prefs_change_nothing(tmp_path, patch):
    config = tmp_path / "tray.json"
    backend_module.save_settings(config, {"appearance": "light"})
    before = config.read_bytes()
    result = make_bridge(tmp_path, settings={"appearance": "light"}).save_prefs(patch)
    assert result["ok"] is False and config.read_bytes() == before


def test_an_unread_profile_is_never_overwritten(tmp_path):
    config = tmp_path / "tray.json"
    config.write_text("{damaged", encoding="utf-8")
    bridge = make_bridge(tmp_path, profile_refused=True)
    result = bridge.save_prefs({"theme": "dark"})
    assert result["ok"] and result["persisted"] is False and bridge.prefs()["theme"] == "dark"
    assert config.read_text(encoding="utf-8") == "{damaged"


def test_pin_and_compact_drive_the_window(tmp_path):
    class Controller:
        def __init__(self):
            self.pinned, self.glass, self.rects = [], [], None

        def set_pinned(self, on):
            self.pinned.append(on)

        def apply_glass(self, *, dark, backdrop):
            self.glass.append((dark, backdrop))

        def set_hotspots(self, rects):
            self.rects = sanitize_rects(rects)
            return self.rects

    class Window:
        def __init__(self):
            self.sizes = []

        def resize(self, width, height):
            self.sizes.append((width, height))

    controller, window = Controller(), Window()
    bridge = make_bridge(tmp_path, controller=controller, window=window)
    assert bridge.toggle_pin()["prefs"]["pinned"] is True and controller.pinned == [True]
    assert bridge.toggle_pin()["prefs"]["pinned"] is False and controller.pinned == [True, False]
    assert bridge.toggle_compact()["prefs"]["compact"] is True and window.sizes[-1] == (408, 104)
    assert bridge.toggle_compact()["prefs"]["compact"] is False and window.sizes[-1] == (408, 560)
    bridge.save_prefs({"theme": "light", "glass": "mica"})
    assert controller.glass[-1] == (False, "mica")
    assert bridge.report_hotspots([{"x": 1, "y": 2, "w": 30, "h": 30}, {"x": "bad"}]) == {"ok": True, "count": 1}
    assert bridge.resize_window(5000, 10) == {"ok": True, "width": 1200, "height": 56}
    assert window.sizes[-1] == (1200, 56)


# ------------------------------------------------------------------------------------------ updates

FEED = {"schema": 1, "releases": {"windows": {
    "version": "0.1.0", "build": 99, "url": "https://hearwire.com/downloads/windows/hearwire-core-99.zip",
    "sha256": "a" * 64, "size": 1234}}}


def test_update_check_then_install_with_progress_and_relaunch(tmp_path, monkeypatch):
    pushes = []
    relaunched = []
    destroyed = []

    class Window:
        def destroy(self):
            destroyed.append(True)

    bridge = make_bridge(tmp_path, pushes=pushes, window=Window(),
                         fetch=lambda: json.dumps(FEED).encode(), relaunch=lambda: relaunched.append(True))
    backend_module.save_settings(tmp_path / "tray.json", {"talk_key": "F8"})
    checked = bridge.check_updates()
    assert checked["ok"] and checked["state"] == "newer" and checked["available"] and checked["has_artifact"]
    assert checked["latest"] == "0.1.0 (build 99)" and checked["busy"] is False
    saved = json.loads((tmp_path / "tray.json").read_text(encoding="utf-8"))
    assert saved["update_state"] == "newer" and saved["talk_key"] == "F8" and saved["update_artifact"]["size"] == 1234

    feed = bridge._feed
    monkeypatch.setattr(feed, "install_blocker", lambda root=None: None)

    def install(target, *, root=None, on_progress=None, fetch_bytes=None, clock=None):
        assert target.state == feed.NEWER and target.latest.build == 99
        on_progress("downloading", 0.5)
        on_progress("verifying", None)
        on_progress("installing", 1.0)
        return type("Done", (), {"release": target.latest})()

    monkeypatch.setattr(feed, "download_and_install", install)
    started = bridge.install_update()
    assert started["ok"] and started["busy"] is True
    assert wait_for(lambda: relaunched and destroyed)
    stages = [payload["stage"] for kind, payload in pushes if kind == "update"]
    assert "downloading" in stages and "verifying" in stages and "installing" in stages and "restarting" in stages
    assert any(payload["progress"] == 0.5 for kind, payload in pushes if kind == "update")


def test_a_failed_install_keeps_the_current_version(tmp_path, monkeypatch):
    pushes = []
    bridge = make_bridge(tmp_path, pushes=pushes, fetch=lambda: json.dumps(FEED).encode(),
                         relaunch=lambda: pytest.fail("must not relaunch"))
    bridge.check_updates()
    feed = bridge._feed
    monkeypatch.setattr(feed, "install_blocker", lambda root=None: None)

    def fail(target, **_):
        raise feed.InstallError("verifying", "the download did not match its checksum")

    monkeypatch.setattr(feed, "download_and_install", fail)
    assert bridge.install_update()["ok"]
    assert wait_for(lambda: bridge._update["busy"] is False)
    status = bridge.snapshot()["update"]
    assert status["error"] == "the download did not match its checksum" and status["stage"] is None


def test_install_without_a_package_offers_the_download_page(tmp_path):
    result = make_bridge(tmp_path).install_update()
    assert result["ok"] is False and result["download_page"].startswith("https://hearwire.com/")


def test_relaunch_reopens_the_webview_app(tmp_path):
    argv = make_bridge(tmp_path).relaunch_argv(pid=1234)
    plan = json.loads(argv[-1])
    assert plan["pid"] == 1234 and plan["tray"][1].endswith(str(Path("desktop") / "windows" / "webview_app.py"))
    assert plan["tray"][-2:] == ["--config", str(tmp_path / "tray.json")]


# ------------------------------------------------------------------------------------------- pairing

def test_pairing_asks_for_review_before_anything_is_sent(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(bridge_module, "make_backend", lambda *a, **k: sent.append(a) or pytest.fail("sent"))
    link = "hearwire://pair?url=https%3A%2F%2F192.168.1.20%3A8765&token=" + "A" * 43
    result = make_bridge(tmp_path).pair(link)
    assert result["ok"] is False and result["review"] is True and result["url"] == "https://192.168.1.20:8765"
    assert result["prompts"][0]["title"] == "Review hub address" and not sent


def test_confirmed_pairing_saves_and_connects(tmp_path, monkeypatch):
    hub = FakeBackend()
    hub.check_pairing = lambda: dict(STATE, device_form="desktop")
    saved = []
    monkeypatch.setattr(bridge_module, "make_backend", lambda prefs, token, device, root: hub)
    monkeypatch.setattr(bridge_module, "save_pairing", lambda path, prefs, token: saved.append((prefs, token)))
    link = "hearwire://pair?url=https%3A%2F%2F192.168.1.20%3A8765&token=" + "A" * 43
    result = make_bridge(tmp_path).pair(link, "", True)
    assert result["ok"] and result["connected"] and saved[0][0]["url"] == "https://192.168.1.20:8765"
    assert saved[0][0]["device"] == "pc1" and saved[0][1] == "A" * 43


# ------------------------------------------------------------------------------------- page facade

def test_js_api_exposes_exactly_the_page_methods(tmp_path):
    api = JsApi(make_bridge(tmp_path))
    public = {name for name in dir(api) if not name.startswith("_")}
    assert public == set(API_METHODS)
    for name in API_METHODS:
        facade = list(inspect.signature(getattr(JsApi, name)).parameters)[1:]
        real = list(inspect.signature(getattr(WebViewBridge, name)).parameters)[1:]
        assert facade == real, name
    assert set(API_METHODS) >= {
        "get_state", "set_speaker", "toggle_mute", "skip", "toggle_pin", "toggle_compact", "get_threads",
        "get_thread", "send_reply", "get_attention", "decide_approval", "save_prefs", "save_sound_mix",
        "preview_sound_mix", "set_voice", "check_updates", "install_update", "pair", "report_hotspots",
        "start_drag", "resize_window", "hide_window", "quit_app", "open_url"}


def test_sound_mix_round_trip(tmp_path):
    bridge = make_bridge(tmp_path)
    mix = bridge.snapshot()["sound_mix"]
    assert mix["available"] and {"voice_volume", "background_level", "muffle"} <= set(mix)
    saved = bridge.save_sound_mix({"voice_volume": 80, "muffle": 3})
    assert saved["ok"] and saved["voice_volume"] == 80 and saved["muffle"] == 3
    assert json.loads((tmp_path / "sound-mix.json").read_text())["voice_volume"] == 80
    assert bridge.save_sound_mix({"bass": 1})["ok"] is False
    if sys.platform != "win32":
        assert bridge.preview_sound_mix()["ok"] is False


# ------------------------------------------------------------------------------------- win32 layer

def test_hotspot_geometry():
    rects = sanitize_rects([{"x": 10, "y": 10, "w": 20, "h": 20}, {"x": 0, "y": 0, "w": -1, "h": 5},
                            {"x": float("inf"), "y": 0, "w": 1, "h": 1}, "nope", {"x": True, "y": 0, "w": 1, "h": 1}])
    assert rects == [{"x": 10.0, "y": 10.0, "w": 20.0, "h": 20.0}]
    assert sanitize_rects("nope") == [] and len(sanitize_rects([{"x": 0, "y": 0, "w": 1, "h": 1}] * 99)) == 32
    physical = scale_rects(rects, 1.5)
    assert physical == [(15.0, 15.0, 45.0, 45.0)]
    assert point_in_rects(20, 20, physical) and not point_in_rects(45, 45, physical)
    assert pass_through(False, (0, 0), physical) is False
    assert pass_through(True, (0, 0), physical) is True
    assert pass_through(True, (20, 20), physical) is False
    assert pass_through(True, None, physical) is True


def test_win32_controller_is_a_safe_no_op_off_windows():
    controller = Win32WindowController(enabled=False)
    assert controller.attach(1234) is False
    assert controller.apply_glass(dark=False, backdrop="mica") is False and controller.dark is False
    assert controller.set_topmost(True) is False and controller.start_drag() is False
    assert controller.hide_from_taskbar() is False and controller.dpi_scale() == 1.0
    assert controller.set_hotspots([{"x": 0, "y": 0, "w": 10, "h": 10}]) == [{"x": 0.0, "y": 0.0, "w": 10.0,
                                                                               "h": 10.0}]
    assert controller.set_pinned(True) is True and controller._watcher is None
    assert controller.set_pinned(False) is False and controller.transparent is False
    assert controller.start_tray(on_quit=lambda: None) is None and controller.visible() is False
    controller.close()
    controller.close()


@pytest.mark.skipif(sys.platform == "win32", reason="checks the non-Windows default")
def test_win32_layer_disables_itself_on_linux():
    assert win32_window.IS_WINDOWS is False and win32_window._load() is None
    controller = Win32WindowController()
    assert controller.enabled is False and controller.attach(1) is False
    assert Win32WindowController.handle_of(object(), "Hearwire") is None


def test_handle_of_reads_the_winforms_handle():
    class IntPtr:
        def ToInt64(self):
            return 0x1234

    class Native:
        Handle = IntPtr()

    class Window:
        native = Native()

    assert Win32WindowController.handle_of(Window()) == 0x1234


# ------------------------------------------------------------------------------------------ entry

def test_missing_pywebview_is_explained(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "webview", None)
    assert webview_app.main([]) == 2
    assert "pywebview" in capsys.readouterr().err


def test_window_is_frameless_transparent_topmost_and_local(tmp_path):
    index = tmp_path / "index.html"
    options = webview_app.window_options(object(), {"compact": False}, index)
    assert options["frameless"] is True and options["easy_drag"] is False
    assert options["transparent"] is True and options["on_top"] is True
    assert options["url"].startswith("file://") and (options["width"], options["height"]) == (408, 560)
    assert webview_app.window_options(object(), {"compact": True}, index)["height"] == 104
