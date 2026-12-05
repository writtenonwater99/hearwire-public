"""Capability-gated Voice controls on the single Settings page."""
from dataclasses import dataclass, field
import re
import time

from .backend import BackendError, PAIRING_REJECTED, SettingError, valid_output_state, valid_voice_catalogue
from .presentation import objects, plain, voice_display_name
from .press import after_press


LANGUAGES = {"en": "English", "es": "Spanish", "ja": "Japanese", "zh": "Chinese"}
VOICE_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")
AGENT_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,63}")
SUMMARY_MODES = {"off": "Off", "cloud": "Cloud", "local": "Local"}
BUSY_RETRY_SECONDS = 10
LANGUAGE_CHANGE_SECONDS = 2
UNCONFIRMED = "Couldn't confirm. Showing what the hub reports."
UNREACHABLE = "Couldn't confirm. Couldn't reach the hub."


def voice_cooldown(value, default=2.0):
    """Validate the tray override or hub-supplied countdown in seconds."""
    return float(value) if type(value) in (int, float) and 1.5 <= value <= 3.0 else default


@dataclass(frozen=True)
class Voice:
    id: str
    display_name: str
    detail: str
    installed: bool
    preview: str

    @property
    def name(self):
        return self.display_name or voice_display_name(self.id)


@dataclass
class VoiceRecovery:
    language_change_after: float = 0
    language_verify_after: float = 0
    language_needs_state: bool = False
    language_writing: bool = False
    language_revision: int = 0
    language_read: object = None
    revoked: bool = False
    unavailable: set = field(default_factory=set)
    denied: set = field(default_factory=set)

    @property
    def language_deadline(self):
        return max(self.language_change_after, self.language_verify_after)


def voice_entries(data):
    result = {}
    for row in objects(data.get("voices")):
        key, status = row.get("id"), row.get("status")
        if not isinstance(key, str) or not VOICE_ID.fullmatch(key) or key in result:
            continue
        installed = row.get("installed") is True if "installed" in row else status == "installed"
        name = voice_display_name(row.get("name"))
        locale = plain(row.get("accent") or row.get("locale") or row.get("language"), 60)
        detail = " · ".join(filter(None, (locale, "" if installed else
                             "Not downloaded" if status == "downloadable" else "Unavailable")))
        path = f"/v1/voices/{key}/preview.m4a"
        result[key] = Voice(key, name, detail, installed, path if installed and row.get("preview") == path else "")
    return result


def listed_voice(value, voices):
    """The ID the latest catalogue lists for a staged voice choice.

    A staged ID the catalogue lists only under another spelling of the same voice (a renamed voice on a
    newer hub, or its retired ID on an older hub) becomes the listed ID, so the tray sends what the hub
    advertises. Anything else is returned as given."""
    if not isinstance(value, str) or value == "default" or value in voices:
        return value
    from voices import canonical_voice

    wanted = canonical_voice(value)
    return next((key for key in voices if canonical_voice(key) == wanted), value)


def same_voice(first, second):
    """True when two voice IDs name the same voice, counting a retired spelling as its replacement."""
    if first == second:
        return True
    from voices import canonical_voice

    return isinstance(first, str) and isinstance(second, str) and canonical_voice(first) == canonical_voice(second)


def agent_entries(catalog, overrides):
    entries = {"claude": "Claude", "codex": "Codex"}
    for data, key_name in ((catalog.get("found"), "id"), (catalog.get("agents"), "instance"),
                           ((catalog.get("t3Remote") or {}).get("models")
                            if isinstance(catalog.get("t3Remote"), dict) else None, "instance")):
        for row in objects(data):
            key = row.get(key_name)
            if isinstance(key, str) and AGENT_ID.fullmatch(key):
                entries[key] = plain(row.get("name") or row.get("label"), 72).strip() or key
    for key in overrides:
        if isinstance(key, str) and AGENT_ID.fullmatch(key):
            entries.setdefault(key, key)
    return entries


def description(exc):
    if isinstance(exc, SettingError):
        if exc.status == 401:
            return PAIRING_REJECTED
        if exc.status == 403:
            return "The hub refused this change. Your other edits are still here."
        if exc.status == 400:
            return "The hub did not accept this setting. Review your choice."
        if exc.status == 413:
            return "This setting exceeds the hub’s size limit. Choose a shorter value."
        if exc.code == "language_not_installed":
            return "Install or repair this language on the hub, then try again."
        if exc.code == "settings_busy":
            return "The hub is busy. Review the current setting and retry after 10 seconds."
        if exc.code == "voice_unavailable":
            return "This voice is unavailable. Retry once it’s installed on the hub."
        if exc.code == "language_unavailable":
            return "Speech language is temporarily unavailable. Try again."
    return UNCONFIRMED


class VoiceSettings:
    def __init__(self, app, dialog, *, wait_for_map=False):
        from tkinter import ttk

        self.app, self.dialog = app, dialog
        self.backend, self.device = app.backend, app.device
        self.window = dialog.window
        self.pref = app.voice_catalogue or {}
        self.catalog = {}
        self.changes = {}
        self.saved = []
        self.unconfirmed = {}
        self.field_anchors = {}
        self.failed_field = None
        self.revealed_failure = None
        self.local_pending = lambda: False
        self.conflicts = set()
        if app.voice_recovery is None:
            app.voice_recovery = VoiceRecovery()
        self.recovery = app.voice_recovery
        self.denied = self.recovery.denied
        self.voice_recovery = self.recovery.unavailable
        self.folded = {"Default voice", "Agents", "Speech"}
        self.reading = self.reading_state = self.saving = False
        self.catalog_revision = 0
        self.retry_timer = None
        self.save_button = None
        self.hub_error = ""
        self.read_error = ""
        self.pairing_required = False
        self.catalogue_pairing_required = False
        self.status = {}
        self.preview_controls = {}
        self.press_timers = {}
        self.pressed_row = None
        self.deferred_focus = None
        self.ready = not wait_for_map
        self.heading = ttk.Frame(dialog.body)
        self.heading.pack(fill="x")
        ttk.Label(self.heading, text="Voice", style="Heading.TLabel").pack(side="left")
        self.current_name = ttk.Label(self.heading, style="Muted.TLabel")
        self.current_name.pack(side="right")
        self.update_current_name()
        self.frame = ttk.Frame(dialog.body)
        self.frame.pack(fill="x", pady=(dialog.px(8), 0))
        self.frame.bind("<Destroy>", lambda _event: self.cancel_retry_timer(), add="+")
        if self.ready:
            self.paint()
        else:
            self.line(self.frame, "Loading voices…")

    def mapped(self):
        if self.alive():
            self.ready = True
            self.paint()
            if self.recovery.language_needs_state and not self.recovery.revoked and not self.reading_state:
                self.reload_state()
            self.refresh()

    def alive(self):
        return self.app.windows.get("settings") is self.window and self.app.backend is self.backend

    def can(self, kind, state=None):
        state = self.app.state if state is None else state
        return (not self.recovery.revoked and kind not in self.denied and self.app.reachable is True
                and bool(self.backend and self.backend.voice_enabled)
                and (kind == "summary" or state.get("desktop_voice_settings") is True))

    def refresh(self):
        if (not getattr(self, "ready", True) or not self.alive() or not self.backend
                or not self.backend.voice_enabled or not self.app.reachable):
            return
        self.app.voice_catalogue_revision += 1
        self.app.refresh_voice_identity()
        self.refresh_machine()

    def refresh_machine(self):
        if self.reading:
            return
        self.reading = True

        def loaded(catalogue):
            self.reading = False
            if self.alive() and isinstance(catalogue, dict):
                key = ("summary", None)
                previous = self.catalog.get("summary")
                previous = dict(previous, origin=self.device) if isinstance(previous, dict) else None
                current = catalogue.get("summary")
                current = dict(current, origin=self.device) if isinstance(current, dict) else None
                self.observe_field(key, self.reported_choice(key, previous), self.reported_choice(key, current))
                self.catalog = catalogue
                self.paint()
            elif self.alive():
                self.unreachable_fields("summary")
                self.paint()

        self.app.submit(self.app.readers, lambda: self.backend.machine_catalog(self.device), loaded,
                        lambda _: loaded(None))

    def catalogue_changed(self, catalogue, error):
        message = description(error) if error else ""
        pairing_required = isinstance(error, SettingError) and error.status == 401
        changed = (message != self.read_error or pairing_required != self.catalogue_pairing_required
                   or isinstance(catalogue, dict) and catalogue != self.pref)
        self.read_error, self.catalogue_pairing_required = message, pairing_required
        if isinstance(catalogue, dict):
            self.catalog_revision += 1
            notes = self.unconfirmed.copy()
            self.accept_catalog(catalogue)
            changed |= notes != self.unconfirmed
        elif error:
            changed |= self.unreachable_fields("voice")
        if changed:
            self.paint()
        elif self.ready:
            self.update_current_name()
            self.paint_save()
            self.preview_changed()

    @staticmethod
    def hub_value_changed(key, previous, current):
        """True when the hub's value for key really changed. A voice listed under a new spelling has not."""
        return not same_voice(previous, current) if key[0] == "voice" else previous != current

    def note_external(self, key, previous, current):
        if key in self.changes and self.hub_value_changed(key, previous, current):
            if self.changes[key] == current or key[0] == "voice" and same_voice(self.changes[key], current):
                self.conflicts.discard(key)
            else:
                self.conflicts.add(key)

    def observe_field(self, key, previous, current):
        if key not in self.unconfirmed:
            return
        if self.unconfirmed[key] is None:
            if current is None:
                self.unconfirmed[key] = UNREACHABLE
            else:
                kind, _ = key
                if kind == "language":
                    label = LANGUAGES.get(current, plain(current, 32))
                elif kind == "summary":
                    _, mode, model = current
                    label = SUMMARY_MODES[mode] + (" · " + plain(model, 50) if model else "")
                else:
                    voice = voice_entries(self.pref).get(current)
                    label = voice.name if voice else "Default" if current == "default" else plain(current, 64)
                self.unconfirmed[key] = f"Couldn't confirm. The hub reports: {label}."
        elif self.hub_value_changed(key, previous, current):
            if self.unconfirmed.pop(key) == self.hub_error:
                self.hub_error = ""
            if self.failed_field == key:
                self.failed_field = None

    def unreachable_fields(self, kind):
        pending = [key for key, note in self.unconfirmed.items() if key[0] == kind and note is None]
        for key in pending:
            self.unconfirmed[key] = UNREACHABLE
        return bool(pending)

    def accept_catalog(self, prefs):
        prior = self.pref
        self.pref = prefs
        listed = voice_entries(prefs)
        for key, value in list(self.changes.items()):
            if key[0] == "voice":
                self.changes[key] = listed_voice(value, listed)
        old_agents, agents = prior.get("by_agent"), prefs.get("by_agent")
        old_agents = old_agents if isinstance(old_agents, dict) else {}
        agents = agents if isinstance(agents, dict) else {}
        for key in self.changes:
            kind, agent = key
            if kind == "voice":
                before, now = ((prior.get("default"), prefs.get("default")) if agent is None else
                               (old_agents.get(agent, "default"), agents.get(agent, "default")))
                self.note_external(key, before, now)
                self.observe_field(key, before, now)

    def update_current_name(self):
        theme = self.dialog.theme
        name = self.app.default_voice_name
        label = "Current voice: " if self.app.reachable else "Voice: "
        self.current_name.configure(text=label + theme.trim(name, 170))
        self.current_name.accessible_name = label + name

    def state_changed(self, previous):
        current = self.app.state
        if previous.get("language") != current.get("language"):
            key = ("language", None)
            self.note_external(key, previous.get("language"), current.get("language"))
            self.observe_field(key, previous.get("language"), current.get("language"))
        self.paint()

    @staticmethod
    def reported_choice(key, data):
        if not isinstance(data, dict):
            return None
        kind, agent = key
        if kind == "language":
            return data.get("language")
        if kind == "summary":
            mode = data.get("mode")
            if ("model" not in data or mode not in ("off", "cloud", "local")
                    or mode == "local" and not isinstance(data["model"], str)
                    or mode != "local" and data["model"] is not None):
                return None
            return data.get("origin"), mode, data["model"]
        if not valid_voice_catalogue(data):
            return None
        if agent is None:
            return data.get("default")
        assignments = data.get("by_agent")
        if not isinstance(assignments, dict):
            return None
        if agent not in assignments:
            return "default"
        return assignments[agent] if assignments[agent] != "default" else None

    def disconnected(self):
        self.unconfirmed.clear()
        self.saved.clear()
        self.hub_error = self.read_error = ""
        self.status.clear()
        self.failed_field = None
        self.reading_state = False
        self.paint()

    def reload_state(self):
        if self.reading_state or self.recovery.revoked or not self.app.reachable or not self.backend:
            return
        self.reading_state = True
        request = self.recovery.language_read = object()
        revision = self.recovery.language_revision
        installed_before = self.app.state.get("installed_languages")

        def has_language(state):
            return isinstance(state.get("language"), str) and isinstance(state.get("installed_languages"), list)

        def loaded(state, error=None):
            if self.recovery.language_read is not request or self.app.backend is not self.backend:
                return
            self.reading_state = False
            self.recovery.language_read = None
            if isinstance(error, SettingError) and error.status == 401:
                self.recovery.revoked = True
            elif revision != self.recovery.language_revision:
                self.recovery.language_needs_state = not has_language(self.app.state)
            elif valid_output_state(state) and state.get("you") == self.device and has_language(state):
                current = self.app.state
                language = state["language"]
                if language == current.get("language"):
                    self.observe_field(("language", None), language, language)
                installed = current.get("installed_languages")
                self.recovery.language_needs_state = False
                self.app.snapshot(dict(current, language=language, installed_languages=(
                    state["installed_languages"] if installed == installed_before else installed)), clear_skip=False)
            else:
                self.unreachable_fields("language")
            current = getattr(self.app.windows.get("settings"), "voice", None)
            if current is not None:
                current.paint()

        self.app.submit(self.app.readers, self.backend.voice_state, loaded, lambda exc: loaded(None, exc))

    def line(self, parent, text, style="Muted.TLabel"):
        from tkinter import ttk

        label = ttk.Label(parent, text=text, style=style, wraplength=self.dialog.px(330))
        label.pack(anchor="w", pady=(self.dialog.px(4), self.dialog.px(4)))
        return label

    def group(self, name):
        from tkinter import ttk

        from .panel import button

        closed = name in self.folded

        def toggle():
            if closed:
                self.folded.discard(name)
            else:
                self.folded.add(name)
            self.paint(focus=name)

        label = button(self.frame, name, toggle, "SectionToggle.TButton")
        chevron = self.dialog.theme.icon("Field chevron" if closed else "Chevron up")
        if chevron is not None:
            label.configure(image=chevron, compound="right")
        label.accessible_name = ("Expand " if closed else "Collapse ") + name
        label.voice_focus = name
        label.bind("<Return>", lambda _event: label.invoke())
        label.pack(fill="x", pady=(self.dialog.px(5), 0))
        if closed:
            return None
        group = ttk.Frame(self.frame, style="Surface.TFrame", padding=(self.dialog.px(12), self.dialog.px(4)))
        group.pack(fill="x", pady=(0, self.dialog.px(4)))
        return group

    def choose(self, parent, label, entries, selected, stage, *, key):
        from tkinter import ttk

        row = ttk.Frame(parent, style="Card.TFrame", padding=(0, self.dialog.px(4)))
        row.pack(fill="x")
        if key in self.changes:
            label += " · Unsaved"
        ttk.Label(row, text=label, style="SurfaceCopy.TLabel", wraplength=self.dialog.px(180)).pack(side="left")
        options = list(entries)
        # Key every item by index. Identical names remain separate choices.
        titles = [entries[key] for key in options]
        field = self.dialog.combobox(row, values=titles, state="readonly", width=15, style="Card.TCombobox")
        field.accessible_name = label
        field.voice_focus = key
        field.pack(side="right")
        if selected in options:
            field.current(options.index(selected))
        else:
            field.set(plain(selected, 64) + " · Unavailable" if isinstance(selected, str) and selected
                      else "Unavailable")
        field.bind("<<ComboboxSelected>>", lambda _event: stage(options[field.current()]) if field.current() >= 0 else None)
        if self.saving:
            self.dialog.theme.control_state(field, "disabled")
        self.field_feedback(parent, key, row)
        return field

    def field_feedback(self, parent, key, anchor):
        note = self.unconfirmed.get(key)
        tail = self.line(parent, note, "SurfaceMeta.TLabel") if note else anchor
        self.field_anchors[key] = (anchor, tail)
        if self.failed_field == key and self.dialog.scroller is not None:
            tail.bind("<Map>", lambda _event: self.window.after_idle(self.reveal_failure, key), add="+")

    def reveal_failure(self, key):
        if not self.alive() or self.failed_field != key:
            return
        scroller = self.dialog.scroller
        anchors = self.field_anchors.get(key)
        if scroller is None or anchors is None or any(not widget.winfo_exists() for widget in anchors):
            return
        anchor, tail = anchors
        feedback = key, self.unconfirmed.get(key)
        if self.revealed_failure == feedback or not tail.winfo_ismapped() or tail.winfo_height() <= 1:
            return
        self.revealed_failure = feedback
        start = anchor.winfo_rooty() - self.dialog.body.winfo_rooty()
        end = tail.winfo_rooty() - self.dialog.body.winfo_rooty() + tail.winfo_height()
        top, height = scroller.canvasy(0), scroller.winfo_height()
        if start < top or end > top + height:
            padding = self.dialog.px(10)
            offset = start - padding if start < top else min(start, end - height + padding)
            scroller.yview_moveto(max(0, offset) / max(1, self.dialog.body.winfo_height()))

    def set(self, key, value, previous):
        self.saved.clear()
        self.unconfirmed.pop(key, None)
        if self.failed_field == key:
            self.failed_field = None
        self.conflicts.discard(key)
        if value == previous:
            self.changes.pop(key, None)
        else:
            self.changes[key] = value
        self.paint(focus=("default-voice", value) if key == ("voice", None) else key)

    def apply_inline(self):
        """Apply staged Voice / Speech changes immediately while keeping Settings open."""
        self.save(lambda **_kw: True)

    def retry_blocked(self):
        if self.saving or self.reading_state:
            return True
        voices = voice_entries(self.pref)
        installed = self.app.state.get("installed_languages")
        for (kind, _), value in self.changes.items():
            if kind in self.denied:
                continue
            if kind == "voice":
                selected = self.pref.get("default") if value == "default" else value
                if selected in self.voice_recovery or value != "default" and self.hub_error and (
                        selected not in voices or not voices[selected].installed):
                    return True
            if kind == "language":
                if self.recovery.revoked or not isinstance(installed, list) or value not in installed:
                    return True
                if self.recovery.language_writing or time.monotonic() < self.recovery.language_deadline:
                    return True
        return False

    def blocked_changes(self):
        return {key: value for key, value in self.changes.items() if not self.can(key[0])}

    def describe_change(self, key, value, catalogue=None):
        """A line for a staged or saved change. A voice is named from catalogue (default: the latest one),
        under whichever spelling of it that catalogue lists."""
        kind, agent = key
        if kind == "language":
            return "Speech language: " + LANGUAGES.get(value, "Unavailable")
        if kind == "voice":
            entries = voice_entries(self.pref if catalogue is None else catalogue)
            voice = entries.get(listed_voice(value, entries))
            return ("Default voice" if agent is None else plain(agent, 40) + " voice") + ": " + (
                voice.name if voice else "Default" if value == "default" else "Unavailable")
        return "Long replies"

    def paint_save(self):
        if self.save_button is not None:
            all_blocked = bool(self.changes) and len(self.blocked_changes()) == len(self.changes)
            text = ("Saving…" if self.saving else "Save local changes" if all_blocked and self.local_pending() else
                    "Save")
            self.save_button.configure(text=text)
            disabled = self.saving or (not self.local_pending() if all_blocked else self.retry_blocked())
            self.dialog.theme.control_state(self.save_button, "disabled" if disabled else "normal")
        left = self.recovery.language_deadline - time.monotonic()
        if left > 0 and ("language", None) in self.changes and self.retry_timer is None:
            self.retry_timer = self.app.root.after(int(left * 1000) + 1, self.refresh_retry)

    def cancel_retry_timer(self):
        if self.retry_timer is not None:
            self.app.root.after_cancel(self.retry_timer)
            self.retry_timer = None

    def refresh_retry(self):
        self.retry_timer = None
        if self.alive():
            self.paint()

    def paint(self, focus=None):
        from tkinter import ttk

        if not self.ready or not self.alive():
            return
        # A rebuild would destroy the control under a press and lose its release.
        self.deferred_focus = focus or self.deferred_focus
        if after_press(self.frame, self.paint, self.press_timers):
            return
        focus, self.deferred_focus = self.deferred_focus, None
        self.update_current_name()
        self.paint_save()
        focused = self.frame.focus_displayof()
        key = focus or getattr(focused, "voice_focus", None)
        overlay = getattr(self.app.tray, "choice_overlay", None)
        picker_label = None
        if isinstance(overlay, tuple):
            from .pages import inside

            popup, opener = overlay
            if inside(opener, self.frame):
                key = getattr(opener, "voice_focus", key)
                picker_label = popup.option_labels[popup.picker.index("active")]
        for widget in self.frame.winfo_children():
            self.dialog.theme.clear_annotations(widget)
            widget.destroy()
        self.preview_controls.clear()
        self.field_anchors.clear()
        voices = voice_entries(self.pref)
        if not self.backend or not self.backend.voice_enabled:
            self.line(self.frame, "Pair with a hub to see the voice catalogue.")
            return
        if not self.app.reachable:
            self.line(self.frame, PAIRING_REJECTED if self.recovery.revoked else
                      "Voice settings are available when the hub reconnects.")
            if self.recovery.revoked:
                ttk.Button(self.frame, text="Pair this PC again…", style="Quiet.TButton",
                           command=self.app.open_pairing).pack(anchor="w")
            return
        if self.conflicts:
            self.line(self.frame, "The hub changed a setting you edited. Your unsaved choice is still here. "
                     "Review it before saving.")
        blocked = self.blocked_changes()
        error = description(SettingError(401)) if self.recovery.revoked else self.hub_error
        if not blocked and error == self.unconfirmed.get(self.failed_field):
            error = ""
        if blocked and error == description(SettingError(403)):
            error = ("This PC can’t change the speech language." if set(blocked) == {("language", None)}
                     else "This PC can’t apply these staged settings.")
        if blocked or error and self.changes:
            unsaved = ", ".join(self.describe_change(key, value) for key, value in self.changes.items())
            error = (error or "This PC can’t apply all of these changes.") + " Still unsaved: " + unsaved + "."
        if self.saved:
            self.line(self.frame, "Saved: " + ", ".join(self.saved) + ".")
        if (self.changes and not self.saving and not self.retry_blocked() and not self.blocked_changes()):
            apply_bar = ttk.Frame(self.frame, style="Surface.TFrame",
                                  padding=(self.dialog.px(10), self.dialog.px(6)))
            apply_bar.pack(fill="x", pady=(0, self.dialog.px(6)))
            staged_summary = ", ".join(self.describe_change(k, v) for k, v in self.changes.items())
            ttk.Label(apply_bar, text=staged_summary, style="SurfaceCopy.TLabel",
                      wraplength=self.dialog.px(220), justify="left").pack(side="left", fill="x", expand=True)
            apply_btn = ttk.Button(apply_bar, text="Apply", style="Primary.TButton",
                                   command=self.apply_inline)
            apply_btn.accessible_name = "Apply voice settings"
            apply_btn.bind("<Return>", lambda _event: (apply_btn.invoke(), "break")[1])
            apply_btn.pack(side="right", padx=(self.dialog.px(8), 0))
        if (not error and ("language", None) in self.changes and ("language", None) not in self.unconfirmed
                and time.monotonic() < self.recovery.language_deadline):
            error = "Wait before applying another speech language change. Your choice is still here."
        if error:
            alert = ttk.Frame(self.frame, style="Risk.TFrame", padding=(self.dialog.px(10), self.dialog.px(6)))
            alert.pack(fill="x", pady=(0, self.dialog.px(6)))
            self.line(alert, error, "RiskCopy.TLabel")
        if self.pairing_required or self.catalogue_pairing_required or self.recovery.revoked:
            ttk.Button(self.frame, text="Pair this PC again…", style="Quiet.TButton",
                       command=self.app.open_pairing).pack(anchor="w")
        if self.read_error:
            self.line(self.frame, self.read_error, "Error.TLabel")
        if voices:
            self.render_voices(voices)
        elif not self.read_error:
            self.line(self.frame, "Loading voices…")
        self.render_speech()
        if self.failed_field is not None and (focus is None or focus == self.failed_field):
            self.window.after_idle(self.reveal_failure, self.failed_field)
        if self.dialog.scroller is not None:
            self.window.after_idle(self.app.tray.annotate_panel, self.app.tray.popup)
        pages = self.app.tray.pages
        if key and pages and pages.current is self.window and pages.sheet is None and not self.app.tray.passive:
            controls = self.frame.winfo_children()
            while controls:
                widget = controls.pop()
                if getattr(widget, "voice_focus", None) == key:
                    widget.focus_set()
                    if picker_label is not None and hasattr(widget, "show_options"):
                        self.app.root.after_idle(widget.show_options, picker_label)
                    break
                controls.extend(widget.winfo_children())

    def render_voices(self, voices):
        from tkinter import StringVar
        from tkinter import ttk

        from .panel import button, own_selection

        theme, px = self.dialog.theme, self.dialog.px
        if not getattr(theme, "voice_styled", False):
            theme.style_voice_preview()
        editable = self.can("voice")
        installed = {voice.id: voice.name for voice in voices.values() if voice.installed}
        default = self.pref.get("default")
        if not isinstance(default, str):
            default = ""
        current = self.changes.get(("voice", None), default) if editable else default
        if editable:
            self.line(self.frame, "Choose a voice, then Save.")
        else:
            self.line(self.frame, "Voice selection is read-only on this PC. Use Play to preview a voice.")
        group = self.group("Default voice")
        if group:
            selection = StringVar(master=group, value=current)
            own_selection(group, selection)
            staged = editable and ("voice", None) in self.changes
            if staged and current not in installed:
                self.line(group, "Your unsaved default voice is unavailable.")
            for index, voice in enumerate(voices.values()):
                if index:
                    theme.rule(group)
                row = ttk.Frame(group, style="Card.TFrame", padding=(0, px(5)))
                row.pack(fill="x")
                copy = ttk.Frame(row, style="Card.TFrame")
                copy.pack(side="left", anchor="w", fill="x", expand=True)
                unsaved = staged and voice.id == current
                title = theme.trim(voice.name, 154 if unsaved else 214, theme.title_font)
                if unsaved:
                    title += " · Unsaved"
                if editable and voice.installed:
                    label = title if not voice.detail else title + "\n" + voice.detail
                    name = ttk.Radiobutton(copy, text=label, variable=selection, value=voice.id,
                                           command=lambda voice=voice: self.select_default(voice, default),
                                           style="VoiceUse.TRadiobutton")
                    name.accessible_name = "Use " + voice.name + (" · Unsaved" if unsaved else "")
                    name.voice_focus = ("default-voice", voice.id)
                    name.pack(fill="x")
                    name.bind("<Return>", lambda _event, name=name: name.invoke())
                    # The whole row is the target: a press and release on its blank area choose it once.
                    for area in (row, copy):
                        area.bind("<ButtonPress-1>", lambda event, name=name: self.row_press(event, name))
                        area.bind("<ButtonRelease-1>", lambda event, name=name: self.row_release(event, name))
                    if self.saving:
                        theme.control_state(name, "disabled")
                else:
                    name = ttk.Label(copy, text=title,
                                     style="SurfaceHeading.TLabel" if voice.installed else "SurfaceMeta.TLabel")
                    name.accessible_name = voice.name + (" · Unsaved" if unsaved else
                                                         ", selected default" if voice.id == current else "")
                    name.pack(anchor="w")
                    if voice.detail:
                        if voice.installed:
                            ttk.Label(copy, text=voice.detail, style="SurfaceMeta.TLabel").pack(anchor="w")
                        else:
                            locale, sep, status = voice.detail.rpartition(" · ")
                            if sep:
                                ttk.Label(copy, text=locale, style="SurfaceMeta.TLabel").pack(anchor="w")
                            theme.tile(copy, status, theme.colors["bg"], theme.colors["muted"],
                                       on="card").pack(anchor="w", pady=(px(2), 0))
                if voice.preview:
                    preview = button(row, "Play", lambda voice=voice: self.audition(voice), "Preview.TButton")
                    preview.voice_focus = ("preview", voice.id)
                    preview.bind("<Return>", lambda _event, preview=preview: preview.invoke())
                    preview.pack(side="right", padx=(px(5), 0))
                    self.preview_controls[voice.id] = (preview, voice.name)
                if voice.id == current and not (editable and voice.installed):
                    mark = theme.icon("Check")
                    ttk.Label(row, text="" if mark else "✓", image=mark or "",
                              style="SurfaceCopy.TLabel").pack(side="right", padx=(0, px(5)))
                if voice.id in self.status:
                    self.line(group, self.status[voice.id], "SurfaceError.TLabel")
                if voice.id == current:
                    self.field_feedback(group, ("voice", None), row)
        overrides = self.pref.get("by_agent")
        overrides = overrides if isinstance(overrides, dict) else {}
        group = self.group("Agents")
        if group:
            default_name = voices[current].name if current != default and current in voices else self.app.default_voice_name
            choices = {"default": f"Default ({default_name})", **installed}
            for index, (key, name) in enumerate(agent_entries(self.catalog, overrides).items()):
                previous = overrides.get(key, "default")
                if not isinstance(previous, str):
                    previous = "default"
                selected = self.changes.get(("voice", key), previous) if editable else previous
                if editable:
                    self.choose(group, name, choices, selected,
                                lambda value, key=key, previous=previous: self.set(("voice", key), value, previous),
                                key=("voice", key))
                else:
                    if index:
                        theme.rule(group)
                    shown = choices.get(selected, plain(selected, 64) + " · Unavailable")
                    row = ttk.Frame(group, style="Card.TFrame", padding=(0, px(5)))
                    row.pack(fill="x")
                    ttk.Label(row, text=name, style="SurfaceCopy.TLabel", wraplength=px(144)).pack(side="left")
                    ttk.Label(row, text=theme.trim(shown, 150, theme.meta_font),
                              style="SurfaceMeta.TLabel").pack(side="right")
        self.preview_changed()

    def row_press(self, event, name):
        if not name.instate(["disabled"]):
            self.pressed_row = (event.widget, name)
            name.state(["pressed"])

    def row_release(self, event, name):
        area = event.widget
        press, self.pressed_row = self.pressed_row, None
        if press is None:
            return
        _, previous = press
        if previous.winfo_exists():
            previous.state(["!pressed"])
        if (press == (area, name) and name.winfo_exists() and not name.instate(["disabled"])
                and 0 <= event.x < area.winfo_width() and 0 <= event.y < area.winfo_height()):
            name.invoke()

    def select_default(self, voice, previous):
        self.set(("voice", None), voice.id, previous)

    def render_speech(self):
        language = self.app.state.get("language")
        installed = self.app.state.get("installed_languages")
        allowed = {code: label for code, label in LANGUAGES.items() if isinstance(installed, list) and code in installed}
        summary = self.catalog.get("summary")
        mode = summary.get("mode") if isinstance(summary, dict) else None
        if mode == "claude":
            mode = "cloud"
        show_lang = bool((allowed or ("language", None) in self.changes) and self.can("language"))
        show_summary = isinstance(mode, str) and mode in SUMMARY_MODES and self.can("summary")
        if not (show_lang or show_summary):
            return
        group = self.group("Speech")
        if group and show_lang:
            self.choose(group, "Speech language", allowed, self.changes.get(("language", None), language),
                        lambda value: self.set(("language", None), value, language), key=("language", None))
            if self.app.state.get("stt_language_detection") is not True:
                self.line(self.frame, "This language applies to everyone’s voice input while language detection is off.")
        if group and show_summary:
            models = summary.get("local_models")
            models = [item for item in models if isinstance(item, str)] if isinstance(models, list) else []
            current_model = summary.get("model") if mode == "local" else None
            if not isinstance(current_model, str):
                current_model = None
            previous = mode, current_model
            available = {("off", None): "Off", ("cloud", None): "Cloud"}
            for item in models:
                available["local", item] = "Local · " + plain(item, 50)
            available.setdefault(previous, SUMMARY_MODES[mode])
            label = "Long replies" if ("summary", None) in self.changes else "Long replies · This computer"
            self.choose(group, label, available, self.changes.get(("summary", None), previous),
                        lambda value: self.set(("summary", None), value, previous), key=("summary", None))

    def audition(self, voice):
        if not self.alive() or self.saving or not self.app.reachable or voice.id in self.voice_recovery:
            return
        if self.status.pop(voice.id, None) is not None:
            self.paint(focus=("preview", voice.id))
        self.app.preview_voice(self, voice)

    def preview_changed(self):
        theme = self.dialog.theme
        for id, (control, name) in self.preview_controls.items():
            active = self.app.preview_id == id
            image = theme.icon("Stop square" if active else "Play preview")
            control.accessible_name = ("Stop preview " if active else "Preview ") + name
            control.configure(style="PreviewActive.TButton" if active else "Preview.TButton",
                              image=image or "", compound="image" if image else "none",
                              text="Stop" if active else "Play")
            theme.control_state(control, "disabled" if id in self.voice_recovery else "normal")
            if theme.accessibility is not None:
                theme.accessibility.annotate(control)

    def route_shown(self, voice, route):
        """Say so only when Bella's chosen output is missing and the preview plays elsewhere."""
        if self.alive() and not route.honored:
            self.status[voice.id] = route.describe()
            self.paint(focus=("preview", voice.id))

    def preview_failed(self, voice, exc):
        from .clip_decode import DecodeError
        from .mix_route import PreviewStopped

        if isinstance(exc, SettingError) and exc.status == 401:
            message = PAIRING_REJECTED
        elif isinstance(exc, SettingError) and exc.status == 404:
            message = "The hub didn’t find this voice. Refreshing the voice list."
        elif isinstance(exc, SettingError) and exc.code == "voice_unavailable":
            message = "The hub could not render this voice preview."
        elif isinstance(exc, BackendError):
            message = "Couldn’t load this voice preview from the hub. Try Play again."
        elif isinstance(exc, PreviewStopped):
            message = str(exc)
        elif isinstance(exc, DecodeError):
            message = "Windows could not decode this voice preview."
        else:
            message = "Windows could not play this preview."
        self.status[voice.id] = message
        if isinstance(exc, SettingError):
            self.pairing_required = exc.status == 401
            if exc.status in (404, 503):
                # The catalogue said installed; until it confirms again, neither Play nor Save uses it.
                self.voice_recovery.add(voice.id)
                self.refresh()
        self.paint(focus=("preview", voice.id))

    def save(self, local):
        all_blocked = bool(self.changes) and len(self.blocked_changes()) == len(self.changes)
        if self.saving or (not all_blocked and self.retry_blocked()):
            return
        if not self.changes:
            local()
            return
        if not all_blocked and ("language", None) in self.changes and self.recovery.language_needs_state:
            self.reload_state()
            return
        if all_blocked:
            if self.local_pending() and local(keep_open=True):
                self.saved.append("Local settings")
                self.paint()
            return
        self.app.stop_preview()
        self.saving = True
        self.failed_field = None
        self.hub_error = ""
        self.pairing_required = False
        self.paint()
        self.save_next(local)

    def save_next(self, local):
        if not self.alive():
            return
        pending = next((item for item in self.changes.items()
                        if item[0][0] not in self.denied and not self.recovery.revoked), None)
        if pending is None:
            self.saving = False
            if not self.changes:
                local()
            else:
                if self.local_pending() and local(keep_open=True):
                    self.saved.append("Local settings")
                self.paint()
            return
        key, value = pending
        kind, agent = key
        catalog_revision = self.catalog_revision
        identity_revision = self.app.voice_catalogue_revision
        if not self.can(kind):
            self.failed(key, SettingError(403))
            return
        if kind == "voice":
            value = self.changes[key] = listed_voice(value, voice_entries(self.pref))
            selected = self.pref.get("default") if value == "default" else value
            voice = voice_entries(self.pref).get(selected)
            if selected in self.voice_recovery or value != "default" and (not voice or not voice.installed):
                self.failed(key, SettingError(503, "voice_unavailable"))
                return
        if kind == "language":
            installed = self.app.state.get("installed_languages")
            if value not in LANGUAGES or not isinstance(installed, list) or value not in installed:
                self.failed(key, SettingError(409, "language_not_installed"))
                return
            now = time.monotonic()
            if (self.recovery.language_writing or self.recovery.language_needs_state
                    or now < self.recovery.language_deadline):
                self.saving = False
                self.paint()
                return
            self.recovery.language_writing = True
            self.recovery.language_revision += 1
            self.recovery.language_change_after = now + LANGUAGE_CHANGE_SECONDS
            # The hub does not advertise verification-cache validity, so an installed pack may need verification.
            self.recovery.language_verify_after = now + BUSY_RETRY_SECONDS
        language_revision = self.recovery.language_revision

        def write():
            if not self.can(kind):
                raise SettingError(403)
            if kind == "voice":
                current_voice = self.pref.get("default") if value == "default" else value
                if current_voice in self.voice_recovery:
                    raise SettingError(503, "voice_unavailable")
                return self.backend.select_voice(value, agent)
            if kind == "language":
                return self.backend.select_language(value)
            return self.backend.select_summary(self.device, *value)

        def done(result):
            expected = (self.device, *value) if kind == "summary" else value
            observed = self.reported_choice(key, result)
            replaced = False
            if kind == "voice" and same_voice(observed, expected):
                expected = observed  # a hub that stores a retired spelling under its current ID
            if kind == "voice" and observed == "bella" and observed != expected:
                from voices import RETIRED_VOICES

                rows = voice_entries(result)
                replaced = expected in RETIRED_VOICES and "bella" in rows and expected not in rows
            if observed != expected and not replaced:
                self.failed(key, BackendError(UNCONFIRMED))
                return
            if replaced:
                self.app.notice(f"{value.title()} is no longer in the catalog. Using Bella.")
            if kind == "language":
                self.recovery.language_writing = False
                self.recovery.language_change_after = time.monotonic() + LANGUAGE_CHANGE_SECONDS
            if kind == "voice" and identity_revision == self.app.voice_catalogue_revision:
                self.app.voice_catalogue_revision += 1
                self.app.publish_voice_catalogue(result)
            if self.alive():
                self.unconfirmed.pop(key, None)
                if kind == "voice":  # named as the hub acknowledged it, from the catalogue it returned
                    self.saved.append(self.describe_change(key, observed, result))
                else:
                    self.saved.append(self.describe_change(key, value))
                self.changes.pop(key, None)
                self.conflicts.discard(key)
                if kind == "voice":
                    if self.catalog_revision == catalog_revision:
                        self.accept_catalog(result)
                if kind == "summary":
                    self.catalog = dict(self.catalog, summary=result)
                if kind == "language" and self.recovery.language_revision == language_revision:
                    self.app.state = dict(self.app.state, language=result.get("language"))
                self.save_next(local)
            elif kind == "voice":
                self.app.refresh_voice_identity()

        self.app.submit(self.app.control, write, done, lambda exc: self.failed(key, exc))

    def failed(self, key, exc):
        uncertain = not isinstance(exc, SettingError)
        if uncertain and key in self.changes:
            self.unconfirmed[key] = None
        if key[0] == "language":
            self.recovery.language_writing = False
            if isinstance(exc, SettingError) and exc.code == "settings_busy":
                self.recovery.language_verify_after = time.monotonic() + BUSY_RETRY_SECONDS
            elif isinstance(exc, SettingError) and exc.code == "language_not_installed":
                # This response precedes the verification and change gates on the hub.
                self.recovery.language_change_after = self.recovery.language_verify_after = 0
            if uncertain or isinstance(exc, SettingError) and exc.status in (409, 503):
                self.recovery.language_needs_state = True
            if isinstance(exc, SettingError) and exc.status == 401:
                self.recovery.revoked = True
        if isinstance(exc, SettingError) and exc.status == 403:
            self.denied.update({"summary"} if key[0] == "summary" else {"voice", "language"})
        if not self.alive():
            return
        self.saving = False
        self.failed_field = key
        self.folded.discard(("Default voice" if key[1] is None else "Agents") if key[0] == "voice" else "Speech")
        self.revealed_failure = None
        self.hub_error = "" if uncertain else description(exc)
        if isinstance(exc, SettingError):
            self.pairing_required = exc.status == 401
            if exc.status == 400:
                field = "speech language" if key[0] == "language" else "voice" if key[0] == "voice" else "summary"
                self.hub_error = f"The hub rejected the {field} choice. Review it and try again."
            if self.can(key[0]) and key in self.changes:
                self.unconfirmed[key] = self.hub_error
        if key[0] == "language" and self.recovery.language_needs_state:
            self.reload_state()
        if key[0] == "voice" and isinstance(exc, SettingError) and exc.code == "voice_unavailable":
            failed_voice = self.changes.get(key)
            if failed_voice and failed_voice != "default":
                self.voice_recovery.add(failed_voice)
        self.paint()
        if key[0] == "voice" and (uncertain or isinstance(exc, SettingError) and exc.code == "voice_unavailable"):
            self.app.voice_catalogue_revision += 1
            self.app.refresh_voice_identity()
        elif key[0] == "summary" and uncertain:
            self.refresh_machine()
