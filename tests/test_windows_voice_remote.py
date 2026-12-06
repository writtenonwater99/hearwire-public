"""Output acknowledgement and capability boundaries for the voice remote."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sys
from threading import Event, Thread
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from desktop.windows.app import App
from desktop.windows.backend import BackendError, PairingRejected, RemoteBackend, ScopeError, SettingError
from desktop.windows.output import outputs, playing_until, shortlist
from desktop.windows.voice_settings import VoiceRecovery, VoiceSettings, agent_entries, voice_entries


def device(id, online=True, name=None):
    return dict(id=id, name=name or id, form="desktop", online=online)


def voice_row(id, name=None, *, status="installed", **fields):
    return dict(id=id, name=name or id.title(), accent="", source="fixture", license="fixture",
                status=status, installed=status == "installed", **fields)


def test_output_shortlist_keeps_selected_and_this_computer_with_stable_order():
    entries = [device(str(i)) for i in range(8)]
    entries[0], entries[1] = device("0", None, "Studio"), device("1", False, "Studio")
    speaker, rows = outputs(dict(devices=entries, speaker="6"), "5")
    collapsed = shortlist(rows, speaker)
    assert [r.id for r in collapsed] == ["6", "5", "0"]
    assert [r.presence for r in rows[:2]] == ["Status unknown", "Offline"]
    assert [r.name for r in rows[:2]] == ["Studio (0)", "Studio (1)"]
    assert collapsed[1].here and not collapsed[0].here
    order = tuple(row.id for row in collapsed)
    assert [r.id for r in shortlist(rows, "0", order=order)] == list(order)
    changed = shortlist(rows, "7", order=order)
    assert {r.id for r in changed[:2]} == {"5", "7"}
    assert len(shortlist(rows, "7", expanded=True, order=order)) == 8
    focused = shortlist(rows, "7", order=order, focus=order[2])
    assert {r.id for r in focused} == {"5", "7", order[2]}


def test_selected_unavailable_device_stays_checked_until_hub_changes_it():
    speaker, rows = outputs(dict(speaker="missing", devices=[device("pc")]), "pc", "Saved name")
    first = shortlist(rows, speaker)[0]
    assert (first.id, first.name, first.presence) == ("missing", "Saved name", "Unavailable")


@pytest.mark.parametrize(("lease", "muted", "expected"), [
    ({"active": True, "until": 120}, False, 120),
    ({"active": True, "until": 90}, False, 0),
    ({"active": True, "until": 120, "reason": "no_playback_report"}, False, 0),
    ({"active": True, "until": 120}, True, 0),
    ({"active": True, "until": float("inf")}, False, 0),
    ({"active": True, "until": {}}, False, 0),
])
def test_playback_requires_valid_current_lease(lease, muted, expected):
    assert playing_until({"speaking": lease, "muted": muted}, 100) == expected


def test_output_commands_are_serial_and_keep_authoritative_selection():
    app = App.__new__(App)
    app.backend, app.device, app.reachable = Mock(), "pc", True
    app.tray, app.talk, app.windows = Mock(), Mock(capture=None, pending=None), {}
    app.state = dict(speaker="pc", muted=False, devices=[device("pc"), device("other"), device("offline", False)])
    app.output_revision, app.output_pending = 0, None
    app.output_notes, app.output_checks = {}, {}
    app.submit, app.control, app.snapshot, app.refresh_outputs = Mock(), Mock(), Mock(), Mock()
    app.backend.speaker.return_value = dict(app.state, speaker="other")
    app.output_action("speaker", "offline")
    app.output_action("skip")
    app.submit.assert_not_called()
    app.output_action("speaker", "other")
    _, write, done, failed = app.submit.call_args.args
    app.output_action("mute", True)
    assert app.submit.call_count == 1 and app.state["speaker"] == "pc"
    result = write()
    app.backend.speaker.assert_called_once_with("other")
    app.output_revision += 1  # A newer state was delivered over the stream.
    done(result)
    app.snapshot.assert_not_called()
    app.refresh_outputs.assert_called_once()
    assert app.output_pending is None and not app.output_notes


@pytest.mark.parametrize("reply", [{"ok": True}, {"ok": 1}, {}, OSError()])
def test_skip_uses_playback_and_only_its_own_request_and_cooldown(monkeypatch, reply):
    from desktop.windows import app as module

    now = [100]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    app = App.__new__(App)
    app.backend, app.device, app.reachable = Mock(), "pc", True
    app.root, app.tray, app.windows = Mock(), Mock(), {}
    speaking = {"active": True, "until": time.time() + 100}
    app.state = dict(speaker="other-machine", devices=[], speaking=speaking)
    app.output_pending = ("mute", False)
    app.output_notes, app.output_checks = {"mute": "Prior mute feedback"}, {}
    app.submit, app.control = Mock(), Mock()
    assert app.can_skip()
    app.output_action("skip")
    _, write, done, failed = app.submit.call_args.args
    app.output_action("skip")
    app.submit.assert_called_once()
    write()
    if isinstance(reply, Exception):
        failed(reply)
    else:
        done(reply)
    app.backend.skip.assert_called_once_with()
    assert app.output_notes.get("skip", "") == ("" if reply == {"ok": True} and type(reply["ok"]) is bool
                                              else "Couldn't confirm the skip.")
    assert app.output_notes["mute"] == "Prior mute feedback"
    assert app.playback() and app.state["speaking"] is speaking
    assert not app.can_skip()
    _, reenable = app.root.after.call_args.args
    now[0] += 0.99
    reenable()
    assert 1 <= app.root.after.call_args.args[0] <= 11
    assert not app.can_skip()
    now[0] = 101
    reenable()
    assert app.can_skip()
    app.output_action("skip")
    assert app.submit.call_count == 2 and "skip" not in app.output_notes
    app.reachable = False
    assert not app.can_skip()


@pytest.mark.parametrize(("operation", "value", "old", "changed"), [
    ("speaker", "other", {"speaker": "pc"}, {"speaker": "other"}),
    ("mute", True, {"muted": False}, {"muted": True}),
])
def test_output_requires_requested_value_and_later_state_is_reported_as_observed(
        monkeypatch, tmp_path, operation, value, old, changed):
    from test_windows_tray import make_tray

    _, root, _ = make_tray(monkeypatch)
    app = App(root, tmp_path / "tray.json", {}, Mock(), "pc", "", smoke=True)
    app.tray.popup = object()
    app.tray.refresh_top = Mock()
    app.submit, app.refresh_outputs = Mock(), Mock()
    original = dict(dict(you="pc", speaker="pc", muted=False, devices=[device("pc"), device("other")]), **old)
    app.state, app.reachable = original, True
    try:
        app.output_action(operation, value)
        app.submit.call_args.args[2](original)
        assert not app.output_notes
        assert app.state is original
        assert app.submit.call_count == 2
        app.submit.call_args.args[2](original)
        assert app.output_notes[operation] == "Couldn't confirm. Showing what the hub reports."
        app.snapshot(dict(original, **changed))
        assert not app.output_feedback and app.state == dict(original, **changed)
        assert not app.output_notes
    finally:
        app.tray.popup = None
        app.quit()


@pytest.mark.parametrize("newer_mute", [False, True])
def test_mute_readback_is_superseded_only_by_mute(monkeypatch, tmp_path, newer_mute):
    from test_windows_tray import make_tray

    _, root, _ = make_tray(monkeypatch)
    app = App(root, tmp_path / "tray.json", {}, Mock(), "pc", "", smoke=True)
    original = dict(you="pc", speaker="pc", muted=False, devices=[device("pc"), device("other")])
    app.snapshot(original)
    app.submit = Mock()
    try:
        app.output_action("mute", True)
        app.submit.call_args.args[3](BackendError())
        read, loaded = app.submit.call_args.args[1:3]
        assert read == app.backend.state
        app.output_action("speaker", "other")
        assert app.output_pending == ("speaker", "other")
        if newer_mute:
            app.event("state", dict(original, muted=True))
            app.event("state", dict(original, muted=False))
        loaded(dict(original, muted=True, speaker="stale"))
        assert app.state["speaker"] == "pc" and app.state["muted"] is not newer_mute
        assert ("mute" in app.output_notes) is not newer_mute
        assert app.output_pending == ("speaker", "other")
    finally:
        app.quit()


def test_catalogue_keeps_installed_status_and_validates_preview_paths():
    entries = voice_entries({"voices": [
        dict(id="bella", name="Bella", status="installed", preview="/v1/voices/bella/preview.m4a"),
        dict(id="other", status="downloadable", preview="https://example.test/v1/voices/other/preview.m4a"),
        dict(id="missing", status="unavailable"),
    ]})
    assert entries["bella"].preview and entries["bella"].installed
    assert entries["other"].detail == "Not downloaded" and not entries["other"].preview
    assert entries["missing"].detail == "Unavailable"
    assert "claudeAgent" in agent_entries({"t3Remote": {"models": [{"instance": "claudeAgent"}]}}, {})


def test_settings_refresh_when_capabilities_did_not_change_during_reconnect():
    app = App.__new__(App)
    app.state, app.reachable = {"desktop_voice_settings": True, "language": "en"}, False
    voice = Mock()
    app.windows = {"settings": SimpleNamespace(voice=voice)}
    app.output_names, app.tray, app.icon = {}, Mock(popup=None), Mock()
    app.output_notes = {}
    app.talk = Mock(delivery_phase="")
    app.snapshot(dict(app.state))
    voice.state_changed.assert_called_once_with({"desktop_voice_settings": True, "language": "en"})
    voice.refresh.assert_called_once_with()


def test_voice_preview_is_bounded_and_writes_use_the_contract():
    backend = RemoteBackend("https://hub.example.test", "fixture")
    backend._json = Mock()
    backend.select_voice("bella", "claudeAgent")
    backend._json.assert_called_once_with("/v1/voices", {"voice": "bella", "agent": "claudeAgent"},
                                         setting=True, acknowledgement=True)
    backend.select_language("es")
    backend._json.assert_called_with("/v1/settings/language", {"language": "es"}, method="PUT", setting=True,
                                     acknowledgement=True)
    backend.select_summary("pc", "local", "model")
    backend._json.assert_called_with("/v1/machines/pc/summary", {"mode": "local", "model": "model"},
                                    method="PUT", setting=True, acknowledgement=True)
    response = Mock()

    @contextmanager
    def request(_path, setting=False):
        assert setting
        yield response

    backend._response = Mock(side_effect=request)
    for path in ("https://example.test/preview.m4a", "/v1/voices/other/preview.m4a", "/v1/voices/bella/preview.m4a?foo"):
        with pytest.raises(BackendError, match="address"):
            backend.voice_preview("bella", path)
    backend._response.assert_not_called()
    response.read.return_value = b"\0\0\0\x18ftypM4A "
    assert backend.voice_preview("bella", "/v1/voices/bella/preview.m4a") == response.read.return_value
    response.read.assert_called_once_with(4 * 1024 * 1024 + 1)


@pytest.mark.parametrize("capability", [None, False, "true", True])
def test_voice_writes_require_literal_capability_and_refusal_preserves_other_edits(capability):
    voice = VoiceSettings.__new__(VoiceSettings)
    voice.folded = set()
    voice.app = SimpleNamespace(state={"desktop_voice_settings": capability, "installed_languages": ["en", "es"]},
                                submit=Mock(), control=object(), reachable=True, voice_catalogue_revision=0)
    voice.backend, voice.alive, voice.paint, voice.refresh = Mock(voice_enabled=True), lambda: True, Mock(), Mock()
    voice.denied = set()
    voice.recovery = VoiceRecovery()
    voice.voice_recovery = set()
    voice.unconfirmed = {}
    voice.dialog = SimpleNamespace(scroller=None)
    voice.conflicts = set()
    voice.catalog_revision = voice.language_revision = 0
    voice.retry_timer = None
    voice.pref = {"voices": [{"id": "bella", "status": "installed"}]}
    voice.changes = {("voice", None): "bella", ("summary", None): ("off", None)}
    local = Mock()
    voice.save_next(local)
    if capability is True:
        _, run, _, fail = voice.app.submit.call_args.args
        run()
        voice.backend.select_voice.assert_called_once_with("bella", None)
        fail(SettingError(403))
    else:
        voice.app.submit.assert_not_called()
        voice.backend.select_voice.assert_not_called()
    assert not voice.can("voice") and not voice.can("language")
    assert voice.changes == {("voice", None): "bella", ("summary", None): ("off", None)}
    local.assert_not_called()


def renamed_catalogue(voice_id, default="bella", by_agent=None):
    """A hub catalogue listing Bella and the renamed voice under voice_id (diana on a newer hub, biana on an older one)."""
    return {"default": default, "by_agent": dict(by_agent or {}), "voices": [
        voice_row("bella", preview="/v1/voices/bella/preview.m4a"),
        voice_row(voice_id, preview=f"/v1/voices/{voice_id}/preview.m4a")]}


def staged_voice_settings(pref, changes):
    voice = VoiceSettings.__new__(VoiceSettings)
    voice.app = Mock(state={"desktop_voice_settings": True}, control=object(), reachable=True,
                     voice_catalogue_revision=0)
    voice.backend, voice.device = Mock(voice_enabled=True), "pc"
    voice.alive, voice.paint = lambda: True, Mock()
    voice.folded, voice.denied, voice.voice_recovery, voice.conflicts = set(), set(), set(), set()
    voice.recovery = VoiceRecovery()
    voice.unconfirmed, voice.saved = {}, []
    voice.saving, voice.hub_error, voice.failed_field = True, "", None
    voice.revealed_failure, voice.pairing_required = None, False
    voice.catalog_revision = 0
    voice.pref, voice.changes = pref, dict(changes)
    return voice


def save_with_reply(voice, reply):
    """Run the staged saves; the hub answers each voice write with reply(body voice, agent)."""
    local = Mock()
    voice.save_next(local)
    sent = []
    while voice.app.submit.call_args is not None and len(sent) < 4:
        _, run, done, _ = voice.app.submit.call_args.args
        voice.app.submit.reset_mock()
        run()
        args = voice.backend.select_voice.call_args.args
        sent.append(args)
        done(reply(*args))
    return sent, local


def test_staged_retired_id_follows_a_refreshed_catalogue_that_lists_its_replacement():
    voice = staged_voice_settings(renamed_catalogue("biana"), {("voice", None): "biana", ("voice", "codex"): "biana"})
    voice.accept_catalog(renamed_catalogue("diana"))
    assert voice.changes == {("voice", None): "diana", ("voice", "codex"): "diana"}
    hub = renamed_catalogue("diana")

    def reply(name, agent):
        if agent is None:
            hub["default"] = name
        else:
            hub["by_agent"][agent] = name
        return dict(hub, by_agent=dict(hub["by_agent"]))

    sent, local = save_with_reply(voice, reply)
    assert sent == [("diana", None), ("diana", "codex")]
    assert voice.changes == {} and voice.saved == ["Default voice: Diana", "codex voice: Diana"]
    local.assert_called_once()


def test_save_acknowledged_under_the_current_id_confirms_a_retired_id():
    """A tray that staged biana from an older catalogue saves to a hub that already stores diana."""
    voice = staged_voice_settings(renamed_catalogue("biana"), {("voice", None): "biana"})
    sent, local = save_with_reply(voice, lambda name, agent: renamed_catalogue("diana", default="diana"))
    assert sent == [("biana", None)]
    assert voice.changes == {} and voice.unconfirmed == {} and voice.saved == ["Default voice: Diana"]
    assert voice.pref["default"] == "diana"
    local.assert_called_once()


def test_an_alias_only_catalogue_change_is_not_an_external_change():
    def hub(voice_id, current=None):
        current = current or voice_id
        return renamed_catalogue(voice_id, default=current, by_agent={"codex": current})

    keys = (("voice", None), ("voice", "codex"))
    voice = staged_voice_settings(hub("biana"), {key: "bella" for key in keys})
    note = "Couldn't confirm. The hub reports: Biana."
    voice.unconfirmed = {("voice", None): note}
    voice.accept_catalog(hub("diana"))
    assert voice.conflicts == set() and voice.unconfirmed == {("voice", None): note}
    assert voice.changes == {key: "bella" for key in keys}
    # A real change still counts as one, and the hub coming back to the staged voice clears it.
    voice = staged_voice_settings(hub("diana"), {key: "biana" for key in keys})
    voice.accept_catalog(hub("diana", "bella"))
    assert voice.conflicts == set(keys)
    voice.accept_catalog(hub("diana"))
    assert voice.conflicts == set()


def test_a_save_confirmed_after_an_alias_only_refresh_is_named_by_the_acknowledged_voice():
    voice = staged_voice_settings(renamed_catalogue("biana"), {("voice", None): "biana"})
    local = Mock()
    voice.save_next(local)
    _, run, done, _ = voice.app.submit.call_args.args
    run()
    voice.backend.select_voice.assert_called_once_with("biana", None)
    voice.catalog_revision += 1  # a catalogue event arrives while the write is in flight
    voice.accept_catalog(renamed_catalogue("diana"))
    done(renamed_catalogue("diana", default="diana"))
    assert voice.changes == {} and voice.saved == ["Default voice: Diana"]
    local.assert_called_once()


def test_an_older_hub_keeps_receiving_the_id_it_advertises():
    voice = staged_voice_settings(renamed_catalogue("biana"), {("voice", None): "diana"})
    sent, _local = save_with_reply(voice, lambda name, agent: renamed_catalogue(name, default=name))
    assert sent == [("biana", None)] and voice.changes == {}
    assert voice_entries(voice.pref)["biana"].preview == "/v1/voices/biana/preview.m4a"


def test_catalogue_event_during_read_supersedes_the_older_result():
    voice = VoiceSettings.__new__(VoiceSettings)
    backend = voice.backend = Mock(voice_enabled=True)
    voice.device = "pc"
    voice.alive, voice.paint = lambda: True, Mock()
    app = voice.app = App.__new__(App)
    app.backend, app.reachable, app.readers = backend, True, object()
    app.submit, app.accept_voice_identity = Mock(), Mock()
    app.voice_catalogue_revision = 0
    app.voice_catalogue_request = app.voice_recovery = None
    app.windows = {"settings": SimpleNamespace(voice=voice)}
    voice.reading = False
    voice.read_error = ""
    voice.catalogue_pairing_required = False
    voice.voice_recovery = set()
    voice.catalog_revision = 0
    voice.pref, voice.catalog = {"default": "bella"}, {}
    voice.changes = {("voice", None): "heart"}
    voice.conflicts = set()
    voice.unconfirmed = {}
    app.refresh_voice_identity()
    _, _, loaded, _ = app.submit.call_args.args
    app.voice_catalogue_revision += 1
    app.refresh_voice_identity()  # A voices event while the server's earlier reply is in flight.
    assert app.submit.call_count == 1
    loaded({"default": "stale"})
    assert voice.pref["default"] == "bella"
    assert voice.app.submit.call_count == 2
    _, read, fresh, _ = app.submit.call_args.args
    backend.voice_catalog.return_value = {"default": "clara", "by_agent": {}, "voices": [voice_row("clara")]}
    fresh(read())
    assert voice.pref["default"] == "clara"
    assert voice.changes == {("voice", None): "heart"}
    assert voice.conflicts == {("voice", None)}


@pytest.fixture
def voice_hub():
    catalogue = {"default": "bella", "by_agent": {"codex": "heart"}, "voices": [
        voice_row("bella", preview="/v1/voices/bella/preview.m4a"),
        voice_row("heart"), voice_row("clara"), voice_row("missing", status="downloadable"),
    ]}
    hub = SimpleNamespace(state=dict(you="pc", device_form="desktop", speaker="pc", muted=False, devices=[device("pc")]),
                          catalogue=catalogue,
                          events=[], writes=[], reads=[], errors={}, read_errors={}, write_replies={},
                          summary={"origin": "pc", "mode": "off", "model": None, "local_models": ["fixture-model"]},
                          hold_stream=False, stream_open=Event(), release_stream=Event())

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def reply(self, data, status=200):
            body = data if isinstance(data, bytes) else json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            hub.reads.append(self.path)
            if self.headers.get("Authorization") != "Bearer fixture":
                return self.reply({}, 401)
            if self.path in hub.read_errors:
                return self.reply({}, hub.read_errors.pop(self.path))
            if self.path == "/v1/state":
                return self.reply(hub.state)
            if self.path == "/v1/voices":
                return self.reply(hub.catalogue)
            if self.path == "/v1/machines/pc/catalog":
                return self.reply({"summary": hub.summary})
            if self.path == "/v1/events":
                if hub.hold_stream:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(f"event: state\ndata: {json.dumps(hub.state)}\n\n".encode())
                    self.wfile.flush()
                    hub.stream_open.set()
                    hub.release_stream.wait(5)
                    return
                body = "".join(f"event: {kind}\ndata: {json.dumps(data)}\n\n" for kind, data in hub.events)
                return self.reply(body.encode())
            if self.path == "/v1/voices/bella/preview.m4a":
                return self.reply(b"\0\0\0\x18ftypM4A ")
            return self.reply({}, 404)

        def write(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            hub.writes.append((self.command, self.path, body))
            if self.headers.get("Authorization") != "Bearer fixture":
                return self.reply({}, 401)
            if hub.state.get("desktop_voice_settings") is not True:
                return self.reply({"code": "forbidden"}, 403)
            if self.path in hub.errors:
                status, code = hub.errors.pop(self.path)
                return self.reply({"code": code}, status)
            if self.path in hub.write_replies:
                return self.reply(hub.write_replies.pop(self.path))
            if self.path == "/v1/voices":
                agent = body.get("agent")
                if not agent:
                    hub.catalogue["default"] = body["voice"]
                elif body["voice"] == "default":
                    hub.catalogue["by_agent"].pop(agent, None)
                else:
                    hub.catalogue["by_agent"][agent] = body["voice"]
                return self.reply(hub.catalogue)
            if self.path == "/v1/settings/language":
                hub.state.update(body)
                return self.reply(body)
            if self.path == "/v1/machines/pc/summary":
                hub.summary.update(origin="pc", mode=body["mode"], model=body.get("model"))
                return self.reply(hub.summary)
            return self.reply({}, 404)

        do_POST = do_PUT = write

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        hub.backend = RemoteBackend(f"http://127.0.0.1:{server.server_port}", "fixture", local=True)
        try:
            yield hub
        finally:
            hub.release_stream.set()
            server.shutdown()
            thread.join()


@pytest.fixture
def voice_page(tk_root, voice_hub, monkeypatch, tmp_path):
    from tkinter import ttk

    from desktop.windows.theme import Dialog, LIGHT, Theme
    from tools.perf.windows_tray_evidence import descendants
    from test_windows_tray import make_tray

    _, root, _ = make_tray(monkeypatch)
    root.hotkeys = {}
    app = App(root, tmp_path / "tray.json", {}, voice_hub.backend, "pc", "", smoke=True)
    styles = Theme(tk_root, read=lambda: ("light", LIGHT))
    local = Mock()
    page = SimpleNamespace(app=app, local=local)

    def reopen(scroll_height=None):
        old = app.windows.pop("settings", None)
        if old is not None:
            old.destroy()
        holder = ttk.Frame(tk_root)
        app.windows["settings"] = holder
        if scroll_height is not None:
            holder.pack(fill="both", expand=True)
        voice = page.voice = holder.voice = VoiceSettings(app, Dialog(holder, styles, "Settings", scroll_height=scroll_height))
        voice.save_button = ttk.Button(holder, command=lambda: voice.save(local), text="Save")
        return voice

    def submit(_pool, work, loaded, failed):
        try:
            value = work()
        except BackendError as exc:
            failed(exc)
        else:
            loaded(value)

    app.submit = submit
    reopen()

    def deliver_events(*events):
        voice_hub.events = events
        for kind, data in voice_hub.backend.events(Event()):
            app.event(kind, data)

    try:
        page.reopen, page.deliver = reopen, deliver_events
        page.widgets = lambda: list(descendants(page.voice.frame))
        yield page
    finally:
        holder = app.windows.pop("settings", None)
        if holder is not None:
            holder.destroy()
        styles.close()
        app.quit()


def control(page, name, cls):
    return next((w for w in page.widgets() if w.winfo_class() == cls and getattr(w, "accessible_name", None) == name),
                None)


def copy_shows(page, words):
    return any(w.winfo_class() == "TLabel" and words in w.cget("text") for w in page.widgets())


def test_settings_sections_start_collapsed_and_keep_clicks_through_refresh(voice_page, voice_hub):
    page, hub = voice_page, voice_hub
    hub.state.update(desktop_voice_settings=True, language="en", installed_languages=["en", "es"])
    sections = ("Default voice", "Agents", "Speech")
    page.deliver(("state", hub.state))
    for name in sections:
        assert control(page, "Expand " + name, "TButton") is not None
    for name in sections:
        control(page, "Expand " + name, "TButton").invoke()
        page.deliver(("voices", {}), ("state", hub.state))
        for other in sections:
            verb = "Collapse " if other == name else "Expand "
            assert control(page, verb + other, "TButton") is not None
        control(page, "Collapse " + name, "TButton").invoke()
    control(page, "Expand Agents", "TButton").invoke()
    page.reopen().mapped()
    for name in sections:
        assert control(page, "Expand " + name, "TButton") is not None


def test_open_settings_updates_current_voice_and_bounds_hostile_names(voice_page, voice_hub):
    page, hub = voice_page, voice_hub
    page.deliver(("state", hub.state))
    control(page, "Expand Default voice", "TButton").invoke()
    heading = page.voice.current_name
    assert heading.cget("text") == "Current voice: Bella"
    hub.catalogue["default"] = "clara"
    page.deliver(("voices", {"default": "clara"}))
    assert page.voice.current_name is heading and heading.cget("text") == "Current voice: Clara"
    row = next(voice for voice in hub.catalogue["voices"] if voice["id"] == "clara")
    row["name"] = "C\u202e\0\n" + "W" * 200
    page.deliver(("voices", {"default": "clara"}))
    sanitized = page.app.default_voice_name
    assert sanitized == "C   " + "W" * 36
    assert heading.cget("text").startswith("Current voice: C   W")
    assert heading.cget("text").endswith("…")
    assert control(page, sanitized + ", selected default", "TLabel") is not None


@pytest.mark.parametrize(("agent", "reply", "label", "observed"), [
    (None, {"default": "heart"}, "Heart · Unsaved", "Bella"),
    ("codex", {"by_agent": {}}, "Codex · Unsaved", "Heart"),
])
def test_incomplete_voice_write_does_not_clear_the_staged_choice(voice_page, voice_hub, agent, reply, label, observed):
    page, hub = voice_page, voice_hub
    hub.state.update(desktop_voice_settings=True, language="en", installed_languages=["en", "es"])
    page.deliver(("state", hub.state))
    key = ("voice", agent)
    voice = page.voice
    value, before = ("heart", "bella") if agent is None else ("default", "heart")
    voice.set(key, value, before)
    section = "Default voice" if agent is None else "Agents"
    voice.folded.add(section)
    voice.paint()
    assert key not in voice.field_anchors
    hub.write_replies["/v1/voices"] = reply
    hub.reads.clear()
    voice.save_button.invoke()
    assert voice.changes == {key: value} and not voice.saved and voice.pref == hub.catalogue
    assert hub.reads == ["/v1/voices"]
    assert copy_shows(page, f"Couldn't confirm. The hub reports: {observed}.")
    assert section not in voice.folded
    assert any("text" in widget.keys() and label in widget.cget("text") for widget in page.widgets())
    if agent is None:
        hub.catalogue["default"] = "clara"
    else:
        hub.catalogue["by_agent"][agent] = "clara"
    page.deliver(("voices", {}))
    assert key not in voice.unconfirmed and voice.changes == {key: value}


def test_staged_voice_follows_a_hub_rename_and_saves_under_the_listed_id(voice_page, voice_hub):
    page, hub = voice_page, voice_hub
    hub.state.update(desktop_voice_settings=True, language="en", installed_languages=["en", "es"])
    hub.catalogue["voices"].append(voice_row("biana", preview="/v1/voices/biana/preview.m4a"))
    page.deliver(("state", hub.state), ("voices", {}))
    voice, key = page.voice, ("voice", None)
    voice.set(key, "biana", "bella")
    row = next(row for row in hub.catalogue["voices"] if row["id"] == "biana")
    row.update(id="diana", name="Diana", preview="/v1/voices/diana/preview.m4a")
    page.deliver(("voices", {}))
    assert voice.changes == {key: "diana"}
    assert not copy_shows(page, "Your unsaved default voice is unavailable.")
    voice.save_button.invoke()
    assert hub.writes[-1][2] == {"voice": "diana"}
    assert voice.changes == {} and hub.catalogue["default"] == "diana"


def test_failed_save_scrolls_to_its_staged_language_and_readback(voice_page, voice_hub, tk_root):
    page, hub = voice_page, voice_hub
    hub.state.update(desktop_voice_settings=True, language="en", installed_languages=["en", "es"])
    page.deliver(("state", hub.state))
    voice = page.reopen(scroll_height=125)
    voice.refresh()
    tk_root.geometry("408x300")
    tk_root.deiconify()
    scroller = voice.dialog.scroller
    voice.set(("language", None), "es", "en")
    voice.folded.add("Speech")
    voice.paint()
    assert ("language", None) not in voice.field_anchors
    hub.write_replies["/v1/settings/language"] = {"language": "en"}
    tk_root.update_idletasks()
    scroller.yview_moveto(0)
    voice.save_button.invoke()
    tk_root.update_idletasks()
    field, note = voice.field_anchors[("language", None)]
    assert copy_shows(page, "Couldn't confirm. The hub reports: English.")
    assert scroller.canvasy(0) > 0, (scroller.cget("scrollregion"), scroller.winfo_geometry(),
                                     field.winfo_geometry(), note.winfo_geometry(), voice.failed_field)
    top = scroller.winfo_rooty()
    assert top <= field.winfo_rooty() < note.winfo_rooty() < top + scroller.winfo_height()


@pytest.mark.parametrize("newer_language", [False, True])
def test_language_readback_keeps_its_value_across_unrelated_state_events(voice_page, voice_hub, newer_language):
    page, hub = voice_page, voice_hub
    hub.state.update(desktop_voice_settings=True, language="en", installed_languages=["en", "es", "ja"])
    page.deliver(("state", hub.state))
    voice = page.voice
    key = ("language", None)
    voice.set(key, "es", "en")
    page.app.submit = Mock()
    voice.failed(key, BackendError())
    _, read, loaded, _ = page.app.submit.call_args.args
    assert read == hub.backend.voice_state
    event = dict(hub.state, speaker="other", language="ja" if newer_language else "en")
    page.app.event("state", event)
    loaded(dict(hub.state))
    assert page.app.state["speaker"] == "other"
    assert page.app.state["language"] == ("ja" if newer_language else "en")
    assert voice.changes[key] == "es" and not voice.recovery.language_needs_state
    assert copy_shows(page, f"The hub reports: {'Japanese' if newer_language else 'English'}.")
    assert not copy_shows(page, "Couldn't reach the hub.")


@pytest.mark.parametrize("mode", ["old", "denied", "granted"])
def test_voice_page_follows_paired_http_state_and_sse(voice_page, voice_hub, mode):
    page, hub = voice_page, voice_hub
    if mode != "old":
        hub.state.update(desktop_voice_settings=mode == "granted", language="en")
    if mode == "granted":
        hub.state["installed_languages"] = ["en", "es"]
    page.app.snapshot(hub.backend.state())
    page.deliver(("state", hub.state))
    control(page, "Expand Default voice", "TButton").invoke()
    control(page, "Expand Agents", "TButton").invoke()
    if mode == "granted":
        control(page, "Expand Speech", "TButton").invoke()
    assert control(page, "Preview Bella", "TButton") is not None
    preview = page.voice.pref["voices"][0]["preview"]
    assert hub.backend.voice_preview("bella", preview)[4:8] == b"ftyp"
    if mode == "granted":
        assert control(page, "Use Bella", "TRadiobutton").instate(["selected"])
    else:
        assert control(page, "Bella, selected default", "TLabel") is not None
    if mode != "granted":
        assert control(page, "Speech language", "TCombobox") is None
        assert control(page, "Codex", "TCombobox") is None
        assert copy_shows(page, "Voice selection is read-only on this PC. Use Play to preview a voice.")
        hub.catalogue["default"] = "clara"
        page.deliver(("voices", {"default": "clara", "by_agent": {"codex": "heart"}}))
        assert control(page, "Clara, selected default", "TLabel") is not None
        assert not hub.writes
        return

    assert tuple(control(page, "Speech language", "TCombobox").cget("values")) == ("English", "Spanish")
    assert control(page, "Use Missing", "TRadiobutton") is None
    page.voice.set(("voice", None), "heart", "bella")
    page.voice.set(("voice", "codex"), "default", "heart")
    page.voice.set(("language", None), "es", "en")
    hub.catalogue["default"] = "clara"
    hub.state["language"] = "ja"
    hub.state["installed_languages"] = ["en", "es", "ja"]
    page.deliver(("voices", {"default": "clara", "by_agent": {"codex": "heart"}}), ("state", hub.state))
    assert page.voice.pref["default"] == "clara"
    assert page.app.state["language"] == "ja"
    assert control(page, "Use Heart · Unsaved", "TRadiobutton").instate(["selected"])
    assert control(page, "Speech language · Unsaved", "TCombobox").get() == "Spanish"
    assert copy_shows(page, "Your unsaved choice is still here")
    assert page.voice.conflicts == {("voice", None), ("language", None)}
    page.voice.save_button.invoke()
    assert hub.writes == [
        ("POST", "/v1/voices", {"voice": "heart"}),
        ("POST", "/v1/voices", {"agent": "codex", "voice": "default"}),
        ("PUT", "/v1/settings/language", {"language": "es"}),
    ]
    page.local.assert_called_once()


@pytest.mark.parametrize(("status", "code", "message"), [
    (409, "settings_busy", "retry after 10 seconds"),
    (409, "language_not_installed", "Install or repair this language on the hub"),
    (503, "language_unavailable", "temporarily unavailable"),
    (503, "voice_unavailable", "Retry once it’s installed"),
])
def test_retry_keeps_staged_preference_and_reloads_affected_setting(voice_page, voice_hub, monkeypatch,
                                                                 status, code, message):
    page, hub = voice_page, voice_hub
    hub.state.update(desktop_voice_settings=True, language="en", installed_languages=["en", "es"])
    page.deliver(("state", hub.state))
    voice = page.voice
    is_voice = code == "voice_unavailable"
    key, value, previous, path = (("voice", None), "heart", "bella", "/v1/voices") if is_voice else (
        ("language", None), "es", "en", "/v1/settings/language")
    voice.set(key, value, previous)
    hub.errors[path] = status, code
    if is_voice:
        hub.catalogue["voices"][1].update(status="downloadable", installed=False)
    hub.reads.clear()
    now = [100]
    monkeypatch.setattr("desktop.windows.voice_settings.time", SimpleNamespace(monotonic=lambda: now[0]))
    voice.save_button.invoke()
    assert voice.changes == {key: value}
    assert copy_shows(page, message) and voice.save_button.cget("text") == "Save"
    assert ("/v1/voices" if is_voice else "/v1/state") in hub.reads
    if code in ("settings_busy", "language_unavailable"):
        assert voice.save_button.instate(["disabled"])
        voice.save_button.invoke()
        assert len(hub.writes) == 1
        now[0] += 10
        voice.paint_save()
    if is_voice:
        assert voice.save_button.instate(["disabled"])
        voice.save_button.invoke()
        assert len(hub.writes) == 1
        hub.catalogue["voices"][1].update(status="installed", installed=True)
        page.deliver(("voices", {"default": "bella"}))
    assert voice.save_button.instate(["!disabled"])
    voice.save_button.invoke()
    assert len(hub.writes) == 2 and not voice.changes
    page.local.assert_called_once()


def test_http_refusal_reverts_editors_and_keeps_other_unsaved_choices(voice_page, voice_hub):
    page, hub = voice_page, voice_hub
    hub.state.update(desktop_voice_settings=True, language="en", installed_languages=["en", "es"])
    page.app.snapshot(hub.backend.state())
    control(page, "Expand Speech", "TButton").invoke()
    voice = page.voice
    voice.set(("voice", None), "heart", "bella")
    voice.set(("language", None), "es", "en")
    hub.state["desktop_voice_settings"] = False  # Revoked between the state snapshot and write.
    voice.save_button.invoke()
    assert len(hub.writes) == 1
    assert voice.changes == {("voice", None): "heart", ("language", None): "es"}
    assert control(page, "Codex", "TCombobox") is None and control(page, "Speech language", "TCombobox") is None
    assert control(page, "Preview Bella", "TButton") is not None
    page.local.assert_not_called()
    page.deliver(("state", hub.state))
    hub.state["desktop_voice_settings"] = True
    page.deliver(("state", hub.state))
    assert control(page, "Speech language · Unsaved", "TCombobox").get() == "Spanish"


def test_retry_waits_for_fresh_catalogue_and_current_language(voice_page, voice_hub, monkeypatch):
    page, hub = voice_page, voice_hub
    hub.state.update(desktop_voice_settings=True, language="en", installed_languages=["en", "es"])
    page.deliver(("state", hub.state))
    voice = page.voice
    voice.set(("voice", None), "heart", "bella")
    hub.errors["/v1/voices"] = 503, "voice_unavailable"
    hub.read_errors["/v1/voices"] = 503
    voice.save_button.invoke()
    assert voice.save_button.instate(["disabled"]) and len(hub.writes) == 1
    page.deliver(("voices", {}))
    assert voice.save_button.instate(["!disabled"])
    voice.save_button.invoke()
    voice.set(("language", None), "es", "en")
    now = [100]
    monkeypatch.setattr("desktop.windows.voice_settings.time", SimpleNamespace(monotonic=lambda: now[0]))
    hub.errors["/v1/settings/language"] = 409, "settings_busy"
    hub.read_errors["/v1/state"] = 503
    voice.save_button.invoke()
    now[0] += 10
    voice.paint_save()
    assert voice.save_button.instate(["!disabled"]) and len(hub.writes) == 3
    hub.state["language"] = "es"  # Another device applied the desired value during the wait.
    voice.save_button.invoke()
    assert voice.changes == {("language", None): "es"} and len(hub.writes) == 3
    voice.save_button.invoke()
    assert len(hub.writes) == 4 and not voice.changes


def test_catalogue_read_401_shows_pairing_action(voice_page, voice_hub):
    page, hub = voice_page, voice_hub
    hub.read_errors["/v1/voices"] = 401
    page.deliver(("state", hub.state))
    assert any(widget.winfo_class() == "TButton" and widget.cget("text") == "Pair this PC again…"
               for widget in page.widgets())


@pytest.mark.parametrize(("kind", "agent", "desired", "path"), [
    ("voice", None, "heart", "/v1/voices"),
    ("voice", "codex", "default", "/v1/voices"),
    ("language", None, "es", "/v1/settings/language"),
])
def test_settings_stale_200_keeps_the_edit_and_matching_read_reports_observed(
        voice_page, voice_hub, kind, agent, desired, path):
    page, hub = voice_page, voice_hub
    hub.state.update(desktop_voice_settings=True, language="en", installed_languages=["en", "es"])
    page.deliver(("state", hub.state))
    voice = page.voice
    key = (kind, agent)
    previous = "en" if kind == "language" else "heart" if agent else "bella"
    voice.set(key, desired, previous)
    hub.write_replies[path] = {"language": "en"} if kind == "language" else hub.catalogue
    voice.save_button.invoke()
    assert voice.changes == {key: desired} and voice.saved == []
    assert copy_shows(page, "Couldn't confirm")
    page.local.assert_not_called()
    if kind == "language":
        hub.state["language"] = "es"
        page.deliver(("state", hub.state))
    else:
        if agent:
            hub.catalogue["by_agent"].pop(agent)
        else:
            hub.catalogue["default"] = desired
        page.deliver(("voices", {}))
    assert not copy_shows(page, "The hub now shows ")
    assert voice.changes == {key: desired} and voice.saved == [] and len(hub.writes) == 1
    page.local.assert_not_called()


@pytest.mark.parametrize("wrong", [
    {}, {"origin": "other", "mode": "local", "model": "fixture-model"},
    {"origin": "pc", "mode": "off", "model": None}, {"origin": "pc", "mode": "local", "model": "old-model"},
])
def test_summary_stale_http_200_retains_staged_change(voice_page, voice_hub, wrong):
    page, hub = voice_page, voice_hub
    hub.state["desktop_voice_settings"] = True
    page.deliver(("state", hub.state))
    voice = page.voice
    key, value = ("summary", None), ("local", "fixture-model")
    voice.set(key, value, ("off", None))
    path = "/v1/machines/pc/summary"
    hub.write_replies[path] = wrong
    hub.reads.clear()
    voice.save_button.invoke()
    assert voice.changes == {key: value} and not voice.saved
    assert copy_shows(page, "Couldn't confirm")
    assert hub.reads == ["/v1/machines/pc/catalog"]
    page.local.assert_not_called()
    voice.save_button.invoke()
    assert not voice.changes and len(hub.writes) == 2
    page.local.assert_called_once()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows socket interruption and tray thread shutdown timing")
def test_write_401_stops_bound_pairing_but_403_keeps_the_connection(voice_hub, monkeypatch, tmp_path):
    from test_windows_tray import make_tray

    hub = voice_hub
    _, root, _ = make_tray(monkeypatch)
    root.call_soon.side_effect = lambda work: work()
    app = App(root, tmp_path / "tray.json", {}, hub.backend, "pc", "", smoke=True)
    app.event("state", hub.state)
    app.local_timer, app.recipient_timer = 11, 12
    hub.hold_stream = True
    follower = Thread(target=app.follow, args=(hub.backend, app.stop, app.epoch))
    follower.start()
    try:
        assert hub.stream_open.wait(2)
        hub.read_errors["/v1/state"] = 403
        with pytest.raises(ScopeError):
            hub.backend.state()
        assert app.reachable and not app.stop.is_set()
        hub.state["desktop_voice_settings"] = True
        hub.errors["/v1/skip"] = (401, "unauthorized")
        with pytest.raises(PairingRejected):
            hub.backend.skip()
        assert app.stop.is_set() and app.pairing_rejected and not app.reachable
        assert app.local_timer is None and app.recipient_timer is None
        assert "Pair this PC again" in app.status
        follower.join(2)
        assert not follower.is_alive()
        with pytest.raises(PairingRejected):
            hub.backend.state()
        assert hub.reads == ["/v1/events", "/v1/state"]
        app.event("state", hub.state)  # Already queued before the rejection.
        assert not app.reachable
    finally:
        hub.release_stream.set()
        app.quit()
        follower.join(5)


@pytest.mark.parametrize("busy", [False, True])
def test_language_write_floor_survives_reopening_settings(voice_page, voice_hub, monkeypatch, busy):
    page, hub = voice_page, voice_hub
    hub.state.update(desktop_voice_settings=True, language="en", installed_languages=["en", "es", "ja"])
    page.deliver(("state", hub.state))
    now = [100]
    monkeypatch.setattr("desktop.windows.voice_settings.time", SimpleNamespace(monotonic=lambda: now[0]))
    path = "/v1/settings/language"
    if busy:
        hub.errors[path] = 409, "settings_busy"
    page.voice.set(("language", None), "es", "en")
    page.voice.save_button.invoke()
    assert len(hub.writes) == 1
    for elapsed in (1, 3, 9):
        now[0] = 100 + elapsed
        voice = page.reopen()
        page.deliver(("state", hub.state))
        voice.set(("language", None), "ja", "en")
        assert voice.save_button.instate(["disabled"])
        voice.save_button.invoke()
        assert len(hub.writes) == 1
    now[0] = 110
    voice.paint_save()
    voice.save_button.invoke()
    assert hub.writes[-1] == ("PUT", path, {"language": "ja"})


def test_failed_preview_blocks_saved_choice_until_catalogue_confirms_it(voice_page, voice_hub):
    page, hub = voice_page, voice_hub
    hub.state["desktop_voice_settings"] = True
    page.deliver(("state", hub.state))
    voice = page.voice
    voice.set(("voice", None), "heart", "bella")
    submit, reads = page.app.submit, []
    page.app.submit = lambda _pool, work, done, fail: reads.append((_pool, work, done, fail))
    voice.preview_failed(voice_entries(voice.pref)["heart"], SettingError(503, "voice_unavailable"))
    assert voice.save_button.instate(["disabled"])
    voice.save_button.invoke()
    assert not hub.writes
    page.app.submit = submit
    for read in reads:
        submit(*read)
    assert voice.save_button.instate(["!disabled"])


def test_voice_event_updates_persona_after_settings_closes_during_refresh(voice_page, voice_hub):
    page, hub = voice_page, voice_hub
    page.deliver(("state", hub.state))
    pending = []
    submit = page.app.submit
    page.app.submit = lambda *args: pending.append(args)
    hub.catalogue["default"] = "heart"
    page.deliver(("voices", {"default": "heart"}))
    page.app.windows.pop("settings").destroy()
    assert page.app.panel_data()["default_voice_name"] == "Bella"
    assert pending
    page.app.submit = submit
    for read in pending:
        submit(*read)
    assert page.app.panel_data()["default_voice_name"] == "Heart"


def test_voice_event_before_settings_maps_is_owned_by_the_pairing(voice_page, voice_hub):
    page, hub = voice_page, voice_hub
    page.deliver(("state", hub.state))
    page.voice.ready = False
    requests = []
    submit = page.app.submit
    page.app.submit = lambda *args: requests.append(args)
    hub.catalogue["default"] = "heart"
    page.deliver(("voices", {"default": "heart"}))
    page.app.windows.pop("settings").destroy()
    assert len(requests) == 1
    submit(*requests.pop())
    assert page.app.default_voice_name == "Heart"


def test_voice_grant_restored_with_settings_closed(voice_page, voice_hub):
    page, hub = voice_page, voice_hub
    hub.state.update(desktop_voice_settings=True, language="en", installed_languages=["en", "es"])
    page.deliver(("state", hub.state))
    page.voice.recovery.denied.update(("voice", "language"))
    page.app.windows.pop("settings").destroy()
    for granted in (False, True):
        hub.state["desktop_voice_settings"] = granted
        page.deliver(("state", hub.state))
    voice = page.reopen()
    voice.mapped()
    assert voice.can("voice") and voice.can("language")


def test_language_recovery_prioritises_pairing_on_401(voice_page, voice_hub):
    page, hub = voice_page, voice_hub
    hub.state.update(desktop_voice_settings=True, language="en", installed_languages=["en", "es"])
    page.deliver(("state", hub.state))
    voice = page.voice
    voice.set(("language", None), "es", "en")
    hub.errors["/v1/settings/language"] = 409, "settings_busy"
    hub.read_errors["/v1/state"] = 401
    voice.save_button.invoke()
    assert copy_shows(page, "Pair")
    assert not copy_shows(page, "busy")
    assert voice.save_button.instate(["disabled"])
    assert voice.changes == {("language", None): "es"}


def test_partial_save_keeps_page_and_reports_what_remains(voice_page, voice_hub):
    page, hub = voice_page, voice_hub
    hub.state.update(desktop_voice_settings=True, language="en", installed_languages=["en", "es"])
    page.deliver(("state", hub.state))
    voice = page.voice
    voice.set(("voice", None), "heart", "bella")
    voice.set(("language", None), "es", "en")
    hub.errors["/v1/voices"] = 403, "forbidden"
    voice.save_button.invoke()
    page.local.assert_not_called()
    assert voice.save_button.instate(["disabled"])
    assert copy_shows(page, "Still unsaved: Default voice: Heart, Speech language: Spanish")
    voice.local_pending = lambda: True
    voice.paint_save()
    assert voice.save_button.cget("text") == "Save local changes"
    page.local.return_value = True
    voice.save_button.invoke()
    page.local.assert_called_once_with(keep_open=True)
    assert copy_shows(page, "Saved: Local settings")
    assert voice.alive() and len(voice.changes) == 2 and len(hub.writes) == 1


def test_language_write_ack_does_not_replace_a_newer_stream_update(voice_page, voice_hub):
    page, hub = voice_page, voice_hub
    hub.state.update(desktop_voice_settings=True, language="en", installed_languages=["en", "es", "ja"])
    page.app.snapshot(hub.backend.state())
    page.deliver(("state", hub.state))
    voice = page.voice
    voice.set(("language", None), "es", "en")
    completed = []

    def defer(_pool, write, done, _failed):
        result = write()
        completed.append(lambda: done(result))

    page.app.submit = defer
    voice.save_button.invoke()
    hub.state["language"] = "ja"
    page.deliver(("state", hub.state))
    assert copy_shows(page, "The hub changed a setting you edited")
    completed[0]()
    assert page.app.state["language"] == "ja"
    page.local.assert_called_once()


def test_confirmed_state_read_is_not_reported_as_hub_unreachable(voice_page, voice_hub):
    page, service = voice_page, voice_hub
    service.state.update(desktop_voice_settings=True, language="en", installed_languages=["en", "es"])
    page.deliver(("state", service.state))
    voice = page.voice
    key = ("language", None)
    voice.set(key, "es", service.state["language"])
    service.write_replies["/v1/settings/language"] = {"language": service.state["language"]}
    original = page.app.submit

    def interleave(pool, work, loaded, failed):
        if work == service.backend.voice_state:
            def raced(value):
                # Hub publishes global state on output changes. Here the language value
                # remains unchanged, but a speaker/mute state event wins the UI queue.
                service.state["muted"] = True
                page.deliver(("state", service.state))
                loaded(value)
            return original(pool, work, raced, failed)
        return original(pool, work, loaded, failed)

    page.app.submit = interleave
    voice.save(page.local)
    assert service.writes[-1] == ("PUT", "/v1/settings/language", {"language": "es"})
    assert service.reads.count("/v1/state") == 1 and page.app.reachable
    assert voice.changes[key] == "es"
    assert copy_shows(page, "Couldn't confirm. The hub reports: English."), voice.unconfirmed


def test_lost_language_reply_then_successful_read_with_mute_event(voice_page, voice_hub):
    from test_windows_voice_confirmation import loopback

    page, service = voice_page, voice_hub
    service.state.update(desktop_voice_settings=True, language="en", installed_languages=["en", "es"])
    page.deliver(("state", service.state))
    key = ("language", None)

    def dispatch(method, path, _key, _body):
        if method == "PUT":
            return None  # Peer closes after receiving the PUT without replying.
        return 200, service.state

    with loopback(dispatch) as (backend, log):
        voice = page.voice
        page.app.backend = voice.backend = backend
        voice.set(key, "es", "en")
        original = page.app.submit

        def interleave(pool, work, loaded, failed):
            if work == backend.voice_state:
                def raced(value):
                    assert value["language"] == "en"
                    service.state["muted"] = True
                    page.deliver(("state", service.state))
                    loaded(value)
                return original(pool, work, raced, failed)
            return original(pool, work, loaded, failed)

        page.app.submit = interleave
        voice.save(page.local)
        assert [(method, path) for method, path, _, _ in log] == [
            ("PUT", "/v1/settings/language"), ("GET", "/v1/state")]
        assert page.app.reachable and voice.changes[key] == "es"
        assert copy_shows(page, "Couldn't confirm. The hub reports: English."), voice.unconfirmed
