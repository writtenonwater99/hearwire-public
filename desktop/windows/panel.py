"""Presentation for the tray panel. No Tk or Windows imports in the state model."""
import time
from pathlib import Path

from .output import outputs, shortlist
from .presentation import DEFAULT_VOICE_NAME, WAKE_PHRASE, plain
from .skin import CONTROL_ROW, PANEL_MARGIN, WAVE_ROW


def panel_model(*, paired, reachable, state, device, status="", counts=None,
                talk=False, wake=False, mic=False, has_connected=False, last_name="", playing=False,
                default_voice_name=DEFAULT_VOICE_NAME, playback_voice_name=None):
    connected = paired and reachable is True
    connection = ("Not paired" if not paired else "Connected" if connected else
                  "Hub unavailable" if status and not status.endswith("Reconnecting…") else
                  "Reconnecting" if has_connected or reachable is False else "Connecting")
    speaker, devices = outputs(state, device, last_name) if connected else ("", ())
    pending, pending_icons = [], []
    if connected:
        for key, title in (("pending_approvals", "approval"), ("pending_secret_requests", "secret request")):
            count = (counts or {}).get(key)
            if type(count) is int and count > 0:
                pending.append(f"{count} pending {title}{'s' if count != 1 else ''} · Open on iPhone")
                pending_icons.append("Warning" if key == "pending_approvals" else "Lock")
    return dict(connection=connection, connected=connected, devices=devices, speaker_id=speaker,
                playing=connected and playing,
                default_voice_name=default_voice_name, playback_voice_name=playback_voice_name or default_voice_name,
                muted=connected and state.get("muted") is True, mic=bool(mic), talk=connected and talk,
                wake=wake, pending=tuple(pending), pending_icons=tuple(pending_icons))


def button(parent, text, action, style="TButton"):
    from tkinter import ttk

    return ttk.Button(parent, text=text, command=action, style=style)

def own_selection(widget, variable):
    widget.selection = variable
    widget.bind("<Destroy>", lambda event: setattr(event.widget, "selection", None), add="+")


def icon_button(tray, parent, name, action, glyph=None, style="Quiet.TButton", *, size=None):
    from .glass_ink import watch_control_art

    theme = tray.root.theme
    control = button(parent, name, action, style)
    glyph = glyph or name
    icon = theme.icon(glyph, size=size, gap=0)
    if icon is not None:
        def native():
            control.configure(image=(icon, "disabled", theme.icon(glyph, size=size, ink="disabled_ink", gap=0),
                                     "active", theme.icon(glyph, hover=True, size=size, gap=0)), compound="image")

        def alpha():
            if control.instate(["disabled"]):
                return theme.alpha_icon(glyph, size=size, ink="disabled_ink", gap=0)
            return theme.alpha_icon(glyph, hover=control.instate(["active"]), size=size, gap=0)

        native()
        watch_control_art(theme, control, alpha, native)
        tray.tooltip(control, name)

    def enter(_event):
        control.invoke()
        return "break"

    control.bind("<Return>", enter)
    return control


def named_label(theme, widget, text, accessible=None):
    """Keep visible and accessible names in sync without disrupting keyboard focus."""
    accessible = accessible or text
    if widget.cget("text") != text:
        widget.configure(text=text)
    if getattr(widget, "accessible_name", None) != accessible:
        widget.accessible_name = accessible
        if theme.accessibility is not None:
            theme.accessibility.annotate(widget)


# The strip's full inner height, so the face can centre in it.
COMPACT_COLUMN_DIP = (88, 96)
# With the portrait hidden, the strip's Talk column only needs room for the microphone.
COMPACT_MIC_COLUMN_DIP = (44, 96)


def portrait_shown(tray):
    """Settings → Design → Show Bella portrait (default on)."""
    return getattr(tray.root, "show_portrait", True) is not False


def hero_motion(theme):
    """Hero rings, waveforms and word captions move only when Windows and Low resource allow it."""
    return lambda: not getattr(theme, "low_resource", False) and getattr(theme, "mode", "") != "contrast"


def glass_hook(theme):
    """A hero.TextHook that layers glass ink over canvas text while the acrylic is live."""
    from .glass_ink import canvas_position
    from .glass_text import text_image
    from .hero import TextHook

    class GlassHook(TextHook):
        def __init__(self):
            super().__init__(self.layer)
            self.markers = []

        def reset(self, canvas):
            if hasattr(theme, "_glass_ink"):
                for owner, marker in self.markers:
                    if owner is canvas:
                        theme.glass_ink.clear(canvas, marker)
            self.markers = [(owner, marker) for owner, marker in self.markers if owner is not canvas]

        def layer(self, canvas, item, text, font, ink):
            if not theme.glass_text_active():
                return
            try:
                image = text_image(theme, text, font, ink, smooth=True, cache=False)
            except (OSError, ValueError, KeyError):
                return
            x, y = canvas.coords(item)
            marker = canvas.create_image(x, y, anchor=canvas.itemcget(item, "anchor"))
            self.markers.append((canvas, marker))
            theme.glass_ink.set(canvas, marker, image,
                                lambda bitmap, marker=marker: canvas_position(canvas, marker, bitmap),
                                lambda visible, item=item: canvas.itemconfigure(
                                    item, state="hidden" if visible else "normal"))

    return GlassHook()


def hero_face(heading, *, compact):
    """Host the Talk portrait as a clean circle: no voice ring, no name badge."""
    from .hero import VoiceFace

    theme, model = heading.theme, heading.model
    heading.portrait.update_idletasks()
    size = max(heading.portrait.winfo_reqwidth(), heading.portrait.winfo_reqheight())
    voice = model.get("playback_voice_name") or model.get("default_voice_name") or DEFAULT_VOICE_NAME
    return VoiceFace(heading.portrait_column if compact else heading.surface, theme.hero_colors, size=size,
                     voice=voice, margin=theme.px(1))


LAYOUT_GLYPHS = {"portrait": "portrait", "text": "text", "pill": "pill"}


def layout_switcher(tray, parent):
    """Portrait / Text only / Pill strip as a compact icon-only pill in the header bar, just left of
    the Pin (Mac Build 46). No words: a circular face, caption lines and a capsule, each with its
    own hover tooltip. Unpinned only; a pinned panel keeps just its pin. The hero, wave and
    captions below run on uninterrupted. A pick saves the layout and rebuilds the panel once,
    after the click finishes."""
    from tkinter import StringVar
    from .hero import IconSegmented
    from .skin import LAYOUT_ORDER, LAYOUTS

    app, theme = getattr(tray, "controller", None), tray.root.theme
    if getattr(tray, "pinned", False) or not hasattr(app, "set_panel_layout"):
        return None
    px = theme.px
    current = app.panel_layout() if hasattr(app, "panel_layout") else "portrait"
    choice = StringVar(master=parent, value=current)

    def pick(key):
        if key != current:
            tray._select(lambda: app.set_panel_layout(key))

    switcher = IconSegmented(parent, theme.hero_colors,
                             [(key, LAYOUTS[key], LAYOUT_GLYPHS[key]) for key in LAYOUT_ORDER], choice,
                             cell=px(24), height=px(22), glyph=px(14), on_pick=pick, name="Layout",
                             motion=hero_motion(theme), theme=theme, tooltip=tray.tooltip)
    switcher.frame.focus_key = "panel-layout"
    switcher.frame.switcher = switcher
    return switcher.frame


def inbox_preview(tray, body, model):
    """PINNED & ACTIVE / WORKING / NEEDS YOU beneath a hairline, from the cached thread list.

    Rows open their thread. A first Home after connecting loads the list once in the background."""
    from .brand_icons import brand_photo
    from .hero import InboxPreview

    app, theme = tray.controller, tray.root.theme
    if not model.get("connected") or getattr(tray, "pinned", False) or not hasattr(app, "open_thread"):
        return None
    px = theme.px
    rule = theme.rule(body, pady=(px(12), px(10)))
    width = px(352)

    def open_row(row):
        tray._select(lambda: app.open_thread(row["origin"], row["thread"]))

    preview = InboxPreview(body, theme.hero_colors, getattr(app, "thread_recents", None) or (), width=width,
                           on_open=open_row,
                           icon_for=lambda row: brand_photo(theme, row.get("agent") or "", row.get("model") or "",
                                                            size=13),
                           font=theme.text_font(12), mono_font=theme.mono_font(10),
                           row_height=px(30), gap=px(4), motion=hero_motion(theme), text_hook=glass_hook(theme),
                           trim=lambda text, room: theme.trim(text, room * 96 // theme.dpi, theme.meta_font))
    preview.canvas.accessible_name = "Inbox"

    def show(rows):
        if not preview.canvas.winfo_exists():
            return
        visible = preview.update(rows or ())
        for widget, pady in ((rule, (px(12), px(10))), (preview.canvas, (0, px(4)))):
            if visible and not widget.winfo_manager():
                widget.pack(fill="x", anchor="w", pady=pady)
            elif not visible and widget.winfo_manager():
                widget.pack_forget()

    show(getattr(app, "thread_recents", None))
    if (getattr(app, "thread_recents", None) is None and not getattr(app, "smoke", True)
            and getattr(app, "backend", None) is not None and getattr(app, "reachable", None) is True
            and getattr(app, "thread_recents_request", None) is None and hasattr(app, "load_thread_recents")):
        app.load_thread_recents(lambda: show(app.thread_recents))
    return preview
# A microphone that opens sooner goes straight to Listening; the face's pose is the instant feedback.
PREPARING_AFTER = .35
# Placeholder words that are never a thread title (the heading stays blank instead).
IDLE_WORDS = frozenset({"ready"})


def thread_title(value):
    """A routed thread title, or "" when it is only an idle placeholder word."""
    value = (value or "").strip()
    return "" if value.lower() in IDLE_WORDS else value


def set_badge(theme, label, photo):
    """Show a brand or OS PNG in a hero label. On clear glass the icon is layered with its own
    alpha, so its antialiased edge never blends into a dark matte (no black fringe)."""
    label.badge_photo = photo
    refresh = getattr(label, "badge_refresh", None)
    if refresh is None and photo is not None and hasattr(theme, "glass_text_active"):
        from base64 import b64decode
        from io import BytesIO
        from PIL import Image
        from .glass_ink import watch_control_art

        art = {}

        def resolve():
            current = getattr(label, "badge_photo", None)
            if current is None:
                return None
            name = str(current)
            if name not in art:
                try:
                    data = label.tk.call(name, "data", "-format", "png")
                    image = Image.open(BytesIO(data if isinstance(data, bytes) else b64decode(data)))
                except Exception:
                    return None
                art.clear()
                art[name] = image.convert("RGBA")
            return art[name]

        label.configure(image=photo)
        label.badge_refresh = watch_control_art(
            theme, label, resolve, lambda: label.configure(image=getattr(label, "badge_photo", None) or ""))
        return
    if refresh is not None and theme.glass_text_active():
        refresh()
    else:
        label.configure(image=photo or "")


def recipient_line(model, displayed=None):
    capture = model.get("capture_target")
    if capture:
        return capture
    reply_thread = model.get("reply_thread")
    if displayed is not None and reply_thread and displayed.thread == reply_thread:
        return ""
    return model.get("target", "")


def os_device_name(model, selected=""):
    """The first device name that maps to a real OS icon: the heading's device, then the selected
    speaker, then its id and form, so "Mac mini" still shows mac.png when the heading carries an
    unrecognised hostname."""
    from .brand_icons import resolve_os

    form = next((getattr(row, "form", "") or "" for row in model.get("devices", ())
                 if getattr(row, "id", None) == model.get("speaker_id")), "")
    candidates = (model.get("heading_device") or "", selected or "", model.get("speaker_id") or "", form)
    for name in candidates:
        if name and resolve_os(name=name):
            return name
    return model.get("heading_device") or selected or ""


class PlaybackHeading:
    portrait_dip = 60
    compact_portrait_dip = 74

    def __init__(self, tray, body, model, *, compact=False):
        from tkinter import ttk

        self.tray, self.theme, self.model = tray, tray.root.theme, model
        self.frame = self.lights = self.mark = None
        self.captions = None
        self.compact = compact
        self.show_portrait = portrait_shown(tray)
        self.grip = self.cue_timer = self.face = None
        px = self.theme.px
        self.surface = ttk.Frame(body)
        self.surface.pack(fill="x")
        # What sits beneath the hero row (the full-width wave, or the row itself): the layout
        # switcher, output notes and capture actions all follow it.
        self.anchor = self.surface
        self.surface.bind("<Destroy>", lambda _event: self.cancel_cue_timer(), add="+")
        if self.compact:
            # The grip owns window movement; the face stays a pure Talk target.
            self.grip = compact_grip(tray, self.surface)
            self.grip.pack(side="left", anchor="n", pady=(px(2), 0))
            width, height = COMPACT_COLUMN_DIP if self.show_portrait else COMPACT_MIC_COLUMN_DIP
            self.portrait_column = ttk.Frame(self.surface, width=px(width), height=px(height))
            self.portrait_column.pack(side="left", padx=(0, px(5)))
            self.portrait_column.pack_propagate(False)
        else:
            self.portrait_column = self.surface
        # Text only (Mac Build 46): no left column at all. The eyebrow, title and icon row start
        # flush at the 16 px margin, and a compact icon-only Mic sits beside Mute and Skip.
        self.inline_mic = not compact and not self.show_portrait
        if not self.inline_mic:
            self.build_talk(self.portrait_column)
        if self.compact:
            self.place_face()
        elif self.face is not None:
            # Centred against the eyebrow / title / icon stack beside it (Mac Build 46 hero).
            self.face.canvas.pack(side="left", anchor="w", padx=(0, px(10)))
            self.face.host(self.portrait)
        text = ttk.Frame(self.surface)
        text.pack(side="left", fill="x", expand=True)
        self.tag = ttk.Frame(text)
        self.tag.pack(fill="x")
        self.signal_area = self.tag
        if self.compact:
            self.tools = ttk.Frame(self.tag)
            self.tools.pack(side="right")
            self.signal_area = ttk.Frame(self.tag)
            self.signal_area.pack(side="left", fill="both", expand=True)
        self.status = caption(self.theme, self.signal_area, size=11 if not compact else 12, bold=compact,
                              ink="muted")
        self.status.pack(side="left")
        if not self.compact:
            # A fixed eyebrow line: the live waveform mark appearing beside it never nudges the title.
            spec = self.theme.text_font(11)
            status_h = self.theme.pixel_font(spec).metrics("linespace") if hasattr(self.theme, "pixel_font") else px(16)
            self.tag.configure(height=max(status_h, px(16)))
            self.tag.pack_propagate(False)
        self.title_row = ttk.Frame(text)
        self.title_row.pack(fill="x", pady=(px(1), 0))
        title_font = self.theme.playback_title_font if compact else self.theme.hero_title_font
        if not compact:
            # Reserve the bold thread-title line beside the portrait.
            self.title_row.configure(height=title_font.metrics("linespace"))
            self.title_row.pack_propagate(False)
        self.title = caption(self.theme, self.title_row, font=title_font, anchor="w")
        self.title.pack(side="left")
        line = ttk.Frame(text)
        line.pack(fill="x", pady=(px(1), 0))
        if not compact:
            # The control row keeps its height whether Mute and Skip show, hide (pinned rest) or change.
            line.configure(height=px(CONTROL_ROW))
            line.pack_propagate(False)
        self.control_row = line
        self.actions = ttk.Frame(line)
        self.actions.pack(side="right")
        if self.inline_mic:
            self.build_talk(self.actions)
            # Last in the row, after Mute (column 0) and Skip (column 1), on the same pill size.
            self.portrait.grid(row=0, column=2, sticky="ew", padx=(px(6), 0))
        self.detail_row = ttk.Frame(line)
        self.detail_row.pack(side="left", fill="x", expand=True)
        self.brand_badge = caption(self.theme, self.detail_row)
        self.os_badge = caption(self.theme, self.detail_row)
        self.detail = caption(self.theme, self.detail_row, size=12, ink="muted", anchor="w", justify="left")
        self.detail.pack(side="left")
        self.detail_row.bind("<Configure>", lambda _event: self.update_text())
        self.title_row.bind("<Configure>", lambda _event: self.update_text())
        if not self.compact:
            self.destination = ""
            # Shown only while it names a destination (talking or transcribing), so an idle hero
            # is just the eyebrow, title and icon row beside the portrait.
            recipient_row = self.recipient_row = ttk.Frame(
                text, width=px(252), height=self.theme.meta_font.metrics("linespace") + 2 * px(1))
            recipient_row.pack_propagate(False)
            self.recipient = caption(self.theme, recipient_row, ink="muted", anchor="w", height=1)
            self.recipient.pack(fill="both", expand=True)
            self.recipient.bind("<Configure>", lambda event: self.fit_recipient(event.width), add="+")
            self.hint = caption(self.theme, self.tag, ink="muted", takefocus=False)
            self.hint.pack(side="right")
            from .hero import WaveRibbon
            from .portrait import EYE_STEPS

            # Mac Build 46: a smooth full-width ribbon in the theme's wave colour beneath the hero
            # row, on the same 16 px margins as the captions. A fixed-height row: speech swells the
            # ribbon inside it, never the layout around it; it follows the panel width on resize.
            self.wave = WaveRibbon(body, self.theme.hero_colors, width=px(80), height=px(WAVE_ROW),
                                   line_width=max(2, px(2)), motion=hero_motion(self.theme),
                                   level=lambda: (self.lights.eye_step / EYE_STEPS) if self.lights is not None else None)
            self.wave_pady = (px(8), 0)
            self.wave.canvas.pack(fill="x", after=self.surface, pady=self.wave_pady)
            self.anchor = self.wave.canvas
            self.capture_actions = ttk.Frame(body)
            self.capture_prompt = caption(self.theme, self.capture_actions, bold=True)
            self.capture_prompt.pack(side="left")
            self.elapsed = tray.elapsed_label = caption(self.theme, self.capture_actions, ink="muted")
            self.elapsed.pack(side="left", padx=px(8))
            button(self.capture_actions, "Cancel", tray.controller.cancel_talk, "Quiet.TButton").pack(side="right")
            self.escape_hint = caption(self.theme, self.capture_actions, "Esc cancels", ink="muted")
            self.escape_hint.pack(side="right")
            if not getattr(tray, "pinned", False):
                # Nothing sits below a pinned panel's heading, so it ends without a closing rule.
                self.theme.rule(body, pady=(px(12), px(10)))
        else:
            self.wave = None
        self.paint_talk(model)
        if self.compact:
            if not self.portrait.instate(["disabled"]):
                tray.pages.home.preferred_focus = self.portrait

    def build_talk(self, parent):
        """The Talk control: the portrait face, or (portrait hidden) one clean microphone. Either
        way it is the same tap-to-talk / hold-to-talk button and the panel's talk face."""
        from .portrait_player import MicFace, PortraitPlayer

        tray, px, compact = self.tray, self.theme.px, self.compact
        style = "OutputAction.TButton" if self.inline_mic else "Portrait.TButton"
        self.portrait = button(parent, "Talk", tray.controller.invoke_talk, style)
        if self.inline_mic:
            padding = None
        else:
            padding = (px(2), 0) if self.show_portrait else (px(6), px(6))
        self.portrait.configure(compound="image", takefocus=True)
        if padding is not None:
            self.portrait.configure(padding=padding)
        if not compact or not self.show_portrait:
            self.portrait.configure(cursor="hand2")
        self.portrait.portrait_hidden = not self.show_portrait
        self.portrait.inline_mic = self.inline_mic
        self.portrait.focus_key = "compact-talk" if compact else "expanded-talk"
        self.portrait.talk_control = self.portrait
        tray.controller.bind_tap(self.portrait, on_disabled=tray.controller.portrait_unavailable)
        tray.talk_button, tray.paint_talk = self.portrait, self.paint_talk
        if self.show_portrait:
            dip = self.compact_portrait_dip if compact else self.portrait_dip
            self.portrait_player = PortraitPlayer(self.portrait, self.theme, dip, self.model)
        else:
            # A clean microphone takes the face's place; it is still the Talk button.
            self.portrait_player = MicFace(self.portrait, self.theme, compact, self.model,
                                           inline=self.inline_mic)
            tray.tooltip(self.portrait, "Talk")
        self.portrait_player.show_still()
        # Portrait layout: a clean circular face, with no ring or name badge around it.
        self.face = hero_face(self, compact=compact) if self.show_portrait else None

    collapsed = False

    def collapse_idle(self, blank):
        """No thread has ever been routed: fold the empty eyebrow and title lines away, so the
        icon row sits centred against the portrait with no dead band above it."""
        if self.compact or blank == self.collapsed:
            return
        self.collapsed = blank
        if blank:
            self.tag.pack_forget()
            self.title_row.pack_forget()
        else:
            self.tag.pack(fill="x", before=self.control_row)
            self.title_row.pack(fill="x", pady=(self.theme.px(1), 0), before=self.control_row)

    def place_face(self):
        column = self.theme.px((COMPACT_COLUMN_DIP if self.show_portrait else COMPACT_MIC_COLUMN_DIP)[1])
        face = getattr(self, "face", None)
        if face is not None:
            top = max(0, column - face.height) // 2
            face.canvas.place(relx=.5, y=top, anchor="n")
            face.host(self.portrait)
            return
        top = max(0, column - self.portrait.winfo_reqheight()) // 2
        self.portrait.place(relx=.5, y=top, anchor="n")

    def fit_recipient(self, width):
        theme = self.theme
        row = getattr(self, "recipient_row", None)
        if row is not None:
            if self.destination and not row.winfo_manager():
                row.pack(fill="x", pady=(theme.px(3), 0))
            elif not self.destination and row.winfo_manager():
                row.pack_forget()
        dip = width * 96 // theme.dpi if width > 1 else 252
        named_label(theme, self.recipient, theme.trim(self.destination, dip, theme.meta_font), self.destination)

    def paint_talk(self, model):
        active = model["mic"] or model["opening"]
        can_talk = (active or model["talk"]) and not model["transcribing"]
        if model["mic"]:
            name = "Stop and review"
        elif model["opening"]:
            name = "Opening microphone…"
        elif model["transcribing"]:
            name = "Transcribing…"
        else:
            name = "Tap to talk" if can_talk else "Talk unavailable"
        target_dest = recipient_line(model) if can_talk and not active and not model["transcribing"] else ""
        accessible = f"{name} · {target_dest}" if target_dest else name
        named_label(self.theme, self.portrait, name, accessible)
        self.theme.control_state(self.portrait, "normal" if can_talk else "disabled")
        if not self.compact:
            self.hint.configure(text="")
            if active or model["transcribing"]:
                self.destination = recipient_line(model)
                self.fit_recipient(self.recipient.winfo_width())
                self.capture_actions.pack(fill="x", after=self.anchor, pady=(self.theme.px(3), 0))
                self.capture_prompt.configure(text="Tap to stop and review" if model["mic"] else "")
                if model["mic"] and "elapsed" in model:
                    self.tray.update_elapsed(model["elapsed"])
                if not model["mic"]:
                    self.elapsed.configure(text="")
                self.escape_hint.configure(text="Esc cancels" if model.get("escape_registered") else "")
            else:
                self.capture_actions.pack_forget()

    def permit_meter(self):
        m, tray = self.model, self.tray
        return (m["connected"] and m["speaker_id"] == tray.controller.device and not m["muted"]
                and not getattr(tray.controller, "suspended", False)
                and not (m["mic"] or m["opening"] or m["transcribing"])
                and tray.popup is not None and tray.pages.sheet is None)

    def attach(self, content):
        from .playback_meter import PlaybackFrame, PlaybackReader
        from .playback_motion import EdgeLights

        content.portrait_player = self.portrait_player
        content.refresh_playback_text = self.update_text
        # The controls a pinned, click-through panel still lets the pointer reach.
        content.pinned_actions = getattr(self, "pinned_actions", ())
        # Smoke fixtures use in-memory state and must not open the real speaker's mapping.
        reader = None if self.tray.controller.smoke else PlaybackReader(Path(__file__).resolve().parents[2])
        self.caption_playing = lambda: reader is not None and reader.read(speaking_only=True) is not None
        def static_frame():
            if not self.model["playing"]:
                return None
            latest = reader.read() if reader else None
            return latest or PlaybackFrame((.5,) * 4, "Voice playback", "", self.model["playback_voice_name"])

        self.lights = EdgeLights(content, self.theme, read=reader.read if reader else lambda: None,
                                 static_read=static_frame,
                                 allowed=self.permit_meter, on_change=self.on_playback,
                                 on_eye_change=self.paint_eyes,
                                 on_close=reader.close if reader else None,
                                 outer_host=getattr(self.tray, "panel", None))
        self.mark = self.lights.waveform(self.signal_area)
        self.tray.playback_lights = self.lights
        # A Home rebuild can happen during speech. Paint the current title on the
        # first layout, before the mapped animation starts polling again.
        if reader is not None and self.permit_meter():
            self.frame = reader.read()
        self.update_text()

    def paint_eyes(self, step):
        self.portrait_player.update(self.model, step)

    def on_playback(self, frame):
        if frame is not None:
            self.tray.last_spoken_frame = None
        elif self.lights.ended_naturally:
            if self.frame is not None and self.frame.title.strip():
                self.tray.last_spoken_frame = self.frame
        elif self.frame is not None or not self.permit_meter():
            self.tray.last_spoken_frame = None
        self.frame = frame
        self.update_text()

    def update_text(self):
        model, theme = self.model, self.theme
        selected = next((row.name for row in model["devices"] if row.id == model["speaker_id"]), "")
        local = self.permit_meter()
        if not local:
            self.tray.last_spoken_frame = None
        active = self.frame if local else None
        displayed = active or self.tray.last_spoken_frame
        speaking = (bool(active and not (self.lights and self.lights.releasing)) if displayed else
                    model["playing"] and not model["muted"])
        default = model["default_voice_name"]
        # The detail row shows the brand and OS icons; never a voice or device name (Mac parity).
        detail = ""
        self.cancel_cue_timer()
        now = time.monotonic()
        preparing = model["opening"] and not model["mic"]
        since = model.get("opening_since")
        waited = PREPARING_AFTER if since is None else now - since
        failure = model.get("voice_failure") or ()
        if failure and failure[2] <= now:
            failure = ()
        cue = None
        brand_agent = ""
        brand_model = ""
        os_origin = ""
        os_name = ""
        if model["mic"] or model["transcribing"] or (preparing and waited >= PREPARING_AFTER):
            status = "Voice input"
            # Listening only once the microphone is really open.
            title = cue = "Listening" if model["mic"] else "Transcribing…" if model["transcribing"] else "Preparing mic"
            detail = model["capture_label"]
            if model["mic"] and self.compact:
                detail = "\n".join(filter(None, ("Tap to stop", detail)))
            elif not self.compact:
                destination = model.get("capture_target") or model.get("target", "")
                if detail in (destination, destination.removeprefix("To ")):
                    detail = ""  # The permanent recipient row already shows this.
            speaking = False
        elif failure and not preparing:
            status, title, detail = "Voice input", failure[0], failure[1]
            cue = title
            speaking = False
            self.cue_timer = self.surface.after(max(1, round((failure[2] - now) * 1000)), self.update_text)
        elif model["muted"]:
            status, title = "Audio output", "Speaker muted"
        elif displayed:
            status = ("Thinking" if getattr(displayed, "opening", False) else "Now speaking") if speaking else "Last spoken"
            title = thread_title(plain(displayed.title, 160)) or "Voice playback"
            agent = plain(displayed.agent, 48).strip()
            brand_agent = agent
            os_origin = getattr(displayed, "origin", "") or getattr(self.tray.controller, "device", "")
            os_name = os_device_name(model, selected)
            detail = ""
        elif speaking:
            status, title = "Now speaking", thread_title(model.get("routed_title")) or "Voice playback"
            brand_agent = model.get("heading_agent") or ""
            brand_model = model.get("heading_model") or ""
            os_origin = model.get("heading_origin") or model.get("speaker_id") or ""
            os_name = os_device_name(model, selected)
        elif not model["connected"]:
            status, title = "Audio output", "Waiting for the hub…"
        else:
            status, title = "Audio output", "" if selected else "Choose a speaker"
            brand_agent = model.get("heading_agent") or ""
            brand_model = model.get("heading_model") or ""
            os_origin = model.get("heading_origin") or model.get("speaker_id") or ""
            os_name = os_device_name(model, selected)
            routed = thread_title(model.get("routed_title"))
            if selected and not self.compact:
                # Idle and connected: the last routed thread stays named beside the portrait;
                # only with no thread ever routed is the heading blank.
                status, title = ("Last routed", routed) if routed else ("", "")
            elif selected and self.compact:
                status = ""
                title = routed or f"Speaking on {selected}"
        if not self.compact:
            self.collapse_idle(not status and not title)
        if preparing and waited < PREPARING_AFTER:
            # Most microphones open before this; repaint only if this one has not.
            self.cue_timer = self.surface.after(max(1, round((PREPARING_AFTER - waited) * 1000)),
                                                self.update_text)
        if self.compact and model["connected"] and cue is None:
            notes = model.get("output_notes", {})
            detail = notes.get("mute") or notes.get("skip") or detail
        if not self.compact:
            self.destination = recipient_line(model, displayed)
            self.fit_recipient(self.recipient.winfo_width())
        if self.mark is not None:
            if active and not self.mark.winfo_manager():
                self.mark.pack(side="left", padx=(theme.px(6), 0))
            elif not active and self.mark.winfo_manager():
                self.mark.pack_forget()
        if (getattr(self, "brand_badge", None) is not None
                and type(self.brand_badge).__module__.startswith("tkinter")
                and not theme.contrast):
            from .brand_icons import brand_photo, os_photo

            show_badges = cue is None and model["connected"] and not model["muted"]
            badge_img = brand_photo(theme, brand_agent, brand_model, size=13) if (show_badges and (brand_agent or brand_model)) else None
            dev_img = os_photo(theme, name=os_name, origin=os_origin, size=13) if (show_badges and (os_name or os_origin)) else None
            if dev_img is not None:
                set_badge(theme, self.os_badge, dev_img)
                if not self.os_badge.winfo_manager():
                    self.os_badge.pack(side="left", padx=(0, theme.px(5)), before=self.detail)
            elif self.os_badge.winfo_manager():
                set_badge(theme, self.os_badge, None)
                self.os_badge.pack_forget()
            if badge_img is not None:
                set_badge(theme, self.brand_badge, badge_img)
                before_target = self.os_badge if self.os_badge.winfo_manager() else self.detail
                self.brand_badge.pack_forget()
                self.brand_badge.pack(side="left", padx=(0, theme.px(4 if dev_img is not None else 5)), before=before_target)
            elif self.brand_badge.winfo_manager():
                set_badge(theme, self.brand_badge, None)
                self.brand_badge.pack_forget()
        self.status.configure(foreground=theme.colors["signal_ink" if speaking else "muted"])
        named_label(theme, self.status, status)
        for widget, row, value, font, fallback in (
                (self.title, self.title_row, title,
                 theme.playback_title_font if self.compact else theme.hero_title_font, 294),
                (self.detail, self.detail_row, detail, theme.meta_font, 183)):
            width = row.winfo_width()
            width = (width * 96 // theme.dpi) if width > 1 else fallback
            lines = value.split("\n") if widget is self.detail and self.compact and model["mic"] else (value,)
            fitted = "\n".join(theme.trim(line, width - 2, font) for line in lines)
            named_label(theme, widget, fitted, value)
        if cue is not None and cue != self.cue and hasattr(self.tray, "announce_output"):
            self.tray.announce_output(self.title, cue)
        self.cue = cue
        hero_speaking = bool(speaking) and cue is None and not model["muted"]
        if getattr(self, "wave", None) is not None:
            self.wave.set_speaking(hero_speaking)
        if getattr(self, "face", None) is not None:
            voice_name = model.get("playback_voice_name") or default
            self.face.set_voice(voice_name.split()[0] if voice_name else default)
            self.face.set_speaking(hero_speaking)

    cue = None

    def cancel_cue_timer(self):
        if self.cue_timer is not None:
            try:
                self.surface.after_cancel(self.cue_timer)
            except Exception:
                pass
            self.cue_timer = None

    def update(self, model):
        if model["playing"] and not self.model["playing"] and self.frame is None:
            self.tray.last_spoken_frame = None
        self.model = model
        if self.captions is not None:
            self.captions.refresh()
        self.paint_talk(model)
        self.portrait_player.update(model, self.lights.eye_step if self.lights is not None else 0)
        if self.lights is not None:
            self.lights.refresh()
        self.update_text()


def speaker_bar_button(tray, footer, content, model):
    """Bottom-bar leading Speaker control + upward floating device picker with auto-collapse."""
    from tkinter import StringVar, ttk

    theme = tray.root.theme
    px = theme.px
    speaker, devices = model["speaker_id"], model["devices"]
    blocked = bool(model["output_pending"] or model["mic"] or model["opening"] or model["transcribing"])
    controls = {}
    available = []
    selected_row = next((row for row in devices if row.id == speaker), None)
    selected_name = selected_row.name if selected_row is not None else ("Waiting…" if not model["connected"] else "No speaker")
    opened = bool(tray.speaker_output_open and not getattr(tray, "pinned", False))

    def _button_icon():
        if not model["connected"] or model["muted"] or selected_row is None or selected_row.presence != "Online":
            return theme.icon("Muted", size=14, ink="muted", gap=5)
        if not theme.contrast:
            from .brand_icons import os_photo

            dev_icon = os_photo(theme, name=selected_row.name, origin=selected_row.id, size=13)
            if dev_icon is not None:
                return dev_icon
        return theme.icon("Speaker", size=14, ink="accent_ink" if theme.accent_colors else "fg", gap=5)

    def _paint_pill():
        is_open = bool(tray.speaker_output_open and not getattr(tray, "pinned", False))
        switching = model.get("output_feedback") if model["connected"] else ""
        shown_text = switching if switching else selected_name
        arrow = " ▾" if is_open else " ▴"
        trimmed = theme.trim(shown_text, 136, theme.caption_font) + arrow
        pill.accessible_expanded = is_open
        accessible = f"Speaker output · {shown_text}"
        named_label(theme, pill, trimmed, accessible)
        icon_img = _button_icon()
        if icon_img is not None:
            pill.configure(image=icon_img, compound="left")

    def toggle_popup():
        tray.toggle_speaker_output()

    pill = button(footer, selected_name, toggle_popup, "TButton")
    pill.configure(padding=(px(9), 0))
    pill.focus_key = "speaker-output"
    pill.redraw_output_focus = lambda: pill.state(["alternate" if tray.keyboard_focus else "!alternate"])
    pill.grid(row=0, column=0, sticky="w")
    pill.bind("<Return>", lambda _event: (pill.invoke(), "break")[1])
    pill.bind("<FocusIn>", lambda _event: pill.redraw_output_focus(), add="+")
    tray.tooltip(pill, "Fold speakers" if opened else "Show speakers")
    _paint_pill()

    popup = ttk.Frame(content, style="Surface.TFrame", padding=(px(10), px(8)))
    popup.accessible_name = "Speaker output"
    content.speaker_popup = popup
    content.speaker_button = pill
    hdr = ttk.Label(popup, text="Speaker output", style="SurfaceMeta.TLabel")
    hdr.pack(anchor="w", padx=px(4), pady=(0, px(4)))
    group = ttk.Frame(popup, style="Card.TFrame")
    group.pack(fill="x")
    group.accessible_name = "Speaker list"
    tray.pages.home.speaker_list = group

    if model["connected"] and devices:
        rows = shortlist(devices, speaker, tray.output_expanded, tray.output_order, model.get("focus_output"))
        tray.output_order = tuple(row.id for row in rows)
        selection = StringVar(master=group, value=speaker)
        own_selection(group, selection)

        def navigate(event, move):
            if event.widget in available:
                index = available.index(event.widget)
                widget = available[(index + move) % len(available)]
                for row in available:
                    row.configure(takefocus=int(row is widget))
                tray.keyboard_focus = True
                widget.focus_set()
            return "break"

        for row in rows:
            active = row.id == speaker
            control = output_row(tray, group, row, active, selection, speaker, blocked, on_card=True)
            controls[control] = row.presence == "Online"
            if row.presence == "Online":
                if not blocked:
                    available.append(control)
                control.bind("<Up>", lambda event: navigate(event, -1))
                control.bind("<Down>", lambda event: navigate(event, 1))
        entry = next((row for row in available if str(row.cget("value")) == speaker), None)
        if entry is None and available:
            entry = available[0]
        if entry is not None and opened:
            entry.configure(takefocus=1)
            tray.pages.home.preferred_focus = entry
        if len(devices) > 3:
            extra = len(devices) - 3
            theme.rule(group, pady=(px(3), px(2)))
            disclosure = button(group, "Show fewer" if tray.output_expanded else
                                f"Show {extra} more {'device' if extra == 1 else 'devices'}",
                                tray.toggle_outputs, "GroupFooter.TButton")
            chevron = theme.icon("Chevron up" if tray.output_expanded else "Chevron down")
            if chevron is not None:
                disclosure.configure(image=chevron, compound="right")
            disclosure.focus_key = "output-disclosure"
            disclosure.pack(fill="x")
            disclosure.bind("<Return>", lambda _event: disclosure.invoke())
    else:
        caption(theme, group, "No speakers connected" if model["connected"] else "Waiting for the hub…",
                surface="card", size=13, bold=True).pack(anchor="w", padx=px(4), pady=px(4))

    def place_popup(*_args):
        if not popup.winfo_exists():
            return
        if not (tray.speaker_output_open and not getattr(tray, "pinned", False)):
            if popup.winfo_manager():
                popup.place_forget()
            return
        panel_w = content.winfo_width()
        if panel_w <= 2:
            raw_w = tray.current_width_dip() if hasattr(tray, "current_width_dip") else 408
            panel_w = px(raw_w if isinstance(raw_w, (int, float)) else 408)
        footer_h = max(px(42), footer.winfo_height() if footer.winfo_height() > 2 else footer.winfo_reqheight())
        pop_w = min(px(284), max(px(180), panel_w - px(24)))
        popup.place(x=px(12), rely=1.0, y=-(footer_h + px(6)), anchor="sw", width=pop_w)
        popup.lift()

    if opened:
        content.bind("<Configure>", place_popup, add="+")
        footer.bind("<Configure>", place_popup, add="+")
        place_popup()

    def update(is_blocked):
        _paint_pill()
        theme.control_state(pill, "disabled" if is_blocked or not model["connected"] else "normal")
        available[:] = [control for control, online in controls.items() if online and not is_blocked]
        focused = content.focus_displayof()
        entry = focused if focused in available else next((
            row for row in available if str(row.cget("value")) == speaker), next(iter(available), None))
        for control, online in controls.items():
            theme.control_state(control, "normal" if online and not is_blocked else "disabled")
            control.configure(takefocus=int(control is entry))
            control.redraw_output_focus()
        place_popup()

    return pill, popup, update


def output_controls(tray, body, model, *, compact=False):
    from tkinter import StringVar, ttk
    from .glass_ink import watch_control_art
    from .glass_text import png

    app, theme = tray.controller, tray.root.theme
    px = theme.px
    playback = PlaybackHeading(tray, body, model, compact=compact)
    playback.layout_row = None  # The layout switcher lives in the header bar now (Build 12).
    if not compact:
        speaker_note = ttk.Label(body, style="NoteMeta.TLabel", wraplength=px(350))
        mute_note = ttk.Label(body, style="NoteMeta.TLabel", wraplength=px(350))
        skip_note = ttk.Label(body, style="NoteMeta.TLabel", wraplength=px(350))
    last_action_note = ""
    actions = playback.actions
    # Mute and Skip stay on a pinned panel (Mac Build 37 parity): the pin layer gives each
    # its own never-activated hotspot, so they take one click while the rest passes through.
    muted = model["muted"]
    checked = StringVar(master=actions, value="yes" if muted else "no")
    def change_mute():
        mute.selection.set("yes" if muted else "no")
        app.output_action("mute", not muted)

    mute = ttk.Checkbutton(actions, variable=checked,
                           onvalue="yes", offvalue="no", style="OutputAction.TCheckbutton", command=change_mute)
    own_selection(mute, checked)
    mute.focus_key = "mute"
    mute.bind("<Return>", lambda _event: mute.invoke())
    mute_glyph = "Muted" if muted else "Speaker"
    mute_icon = theme.icon(mute_glyph, gap=0)
    if mute_icon is not None:
        mute.configure(image=(mute_icon, "disabled", theme.icon(mute_glyph, ink="disabled_ink", gap=0),
                              "selected", theme.icon(mute_glyph, ink="recording_ink", gap=0)), compound="image")
    if compact:
        mute.configure(padding=(px(4), 0))
    mute.grid(row=0, column=0, sticky="ew")
    skip = button(actions, "Skip", lambda: app.output_action("skip"), "OutputAction.TButton")
    skip.bind("<Return>", lambda _event: skip.invoke())
    skip_image = theme.icon("Skip", gap=0)
    if skip_image is not None:
        skip.configure(image=(skip_image, "disabled", theme.icon("Skip", ink="disabled_ink", gap=0)), compound="image")
    if compact:
        skip.configure(padding=(px(4), 0))
    skip.grid(row=0, column=1, sticky="ew", padx=(px(2 if compact else 6), 0))
    mute.pinned_action = skip.pinned_action = True
    playback.pinned_actions = (mute, skip)

    def pinned_reveal(visible):
        """A pinned panel at rest is only the calm companion view; Mute and Skip return on hover.

        Hidden controls lose their pin-layer hotspots, so a resting pinned panel takes no clicks;
        the control row keeps its height, so nothing moves when they come back."""
        for control in (mute, skip):
            try:
                if visible and not control.winfo_manager():
                    control.grid()
                elif not visible and control.winfo_manager():
                    control.grid_remove()
            except Exception:
                pass

    playback.hover_reveal = pinned_reveal if getattr(tray, "pinned", False) else None

    def watch_action(control, name, glyph):
        if theme.icon(glyph, gap=0) is not None:
            def ink():
                if control.instate(["disabled"]):
                    return "disabled_ink"
                return "fg" if theme.glass_text_active() or control.instate(["active"]) else "muted"

            def native():
                selected_ink = "fg" if theme.glass_text_active() else "recording_ink"
                control.configure(image=(theme.icon(glyph, gap=0),
                                         "disabled", theme.icon(glyph, ink="disabled_ink", gap=0),
                                         "selected", theme.icon(glyph, ink=selected_ink, gap=0),
                                         "active", theme.icon(glyph, ink="fg", gap=0)), compound="image")

            native()
            control.accessible_name = name
            tray.tooltip(control, name)
            watch_control_art(theme, control, lambda: theme.alpha_icon(glyph, ink=ink(), gap=0), native)
            return
        from tkinter import PhotoImage

        original = control.cget("image"), control.cget("compound")
        cached = {}
        palette = None

        def render(ink):
            nonlocal palette
            signature = theme.mode, theme.dpi, theme.colors["fg"], theme.colors["dim"]
            if signature != palette:
                palette = signature
                cached.clear()
            if ink not in cached:
                # Icon only, as on the Mac; the name stays in the tooltip and accessible name.
                mark = theme.alpha_icon(glyph, size=16, ink=ink)
                if mark is None:
                    return None
                cached[ink] = mark
            return cached[ink]

        def native():
            if theme.glass_text_active() and (normal := render("fg")) and (disabled := render("dim")):
                control.action_art = tuple(PhotoImage(master=control, data=png(image), format="png")
                                           for image in (normal, disabled))
                control.configure(image=(control.action_art[0], "disabled", control.action_art[1]), compound="image")
            else:
                control.configure(image=original[0], compound=original[1])
                control.action_art = ()

        native()
        control.accessible_name = name
        tray.tooltip(control, name)
        control.bind("<Destroy>", lambda _event: setattr(control, "action_art", ()), add="+")
        watch_control_art(theme, control, lambda: render("dim" if control.instate(["disabled"]) else "fg"), native)

    watch_action(mute, "Unmute" if muted else "Mute", mute_glyph)
    watch_action(skip, "Skip", "Skip")

    def update(current):
        nonlocal last_action_note
        playback.update(current)
        named_label(theme, mute, "Unmute" if muted else "Mute")
        blocked = bool(current["output_pending"] or current["mic"] or current["opening"] or current["transcribing"])
        theme.control_state(mute, "disabled" if blocked or not current["connected"] else "normal")
        can_skip = current.get("can_skip", current["playing"])
        theme.control_state(skip, "normal" if can_skip else "disabled")
        notes = current.get("output_notes", {}) if current["connected"] else {}
        if compact:
            action_note = notes.get("mute") or notes.get("skip") or ""
            if action_note and action_note != last_action_note:
                tray.announce_output(playback.detail, action_note)
            last_action_note = action_note
            return
        speaker_updater = getattr(playback, "update_speaker_bar", None)
        if speaker_updater is not None:
            speaker_updater(blocked)
        feedback = current.get("output_feedback") if current["connected"] else ""
        for index, (widget, message) in enumerate((
                (speaker_note, notes.get("speaker")), (mute_note, notes.get("mute")),
                (skip_note, notes.get("skip")))):
            text = message or ""
            changed = widget.cget("text") != text
            if changed:
                widget.configure(text=text)
            if not text:
                widget.pack_forget()
            else:
                widget.pack(anchor="w", pady=(px(5), 0), after=playback.anchor)
            if changed and text and not (index == 0 and feedback):
                tray.announce_output(widget, text)

    tray.patch_outputs = update
    update(model)
    return playback


def rounded_box(canvas, x1, y1, x2, y2, radius, *, top=True, bottom=True, **options):
    upper, lower = radius if top else 0, radius if bottom else 0
    return canvas.create_polygon(
        x1, y1+upper, x1, y1+upper, x1, y1, x1+upper, y1, x1+upper, y1,
        x2-upper, y1, x2-upper, y1, x2, y1, x2, y1+upper, x2, y1+upper,
        x2, y2-lower, x2, y2-lower, x2, y2, x2-lower, y2, x2-lower, y2,
        x1+lower, y2, x1+lower, y2, x1, y2, x1, y2-lower, x1, y2-lower,
        smooth=True, **options)


def output_row(tray, group, row, active, selection, speaker, blocked, *, on_card=False):
    from tkinter import Canvas, PhotoImage, ttk
    from .glass_ink import watch_canvas_art
    from .glass_text import edge_ink, watch_canvas_text

    theme = tray.root.theme
    px, colors = theme.px, theme.colors
    ground = colors["card" if on_card else "bg"]

    def select():
        group.selection.set(speaker)
        if hasattr(tray, "collapse_speaker_output"):
            tray.collapse_speaker_output()
        tray.controller.output_action("speaker", row.id)

    control = ttk.Radiobutton(group, variable=selection, value=row.id, style="Output.TRadiobutton",
                              command=select, takefocus=False)
    control.accessible_name = f"{row.name}, {row.location}, {row.presence}"
    control.focus_key = ("output", row.id)
    control.pack(fill="x")
    art = Canvas(control, bd=0, highlightthickness=0, takefocus=False, background=ground)
    art.place(x=0, y=0, relwidth=1.0, relheight=1.0)
    copy_x = px(30)
    title = art.create_text(copy_x, 0, text=row.name, anchor="nw",
                            width=px(155 if row.presence == "Status unknown" else 178),
                            font=theme.title_font if active else theme.body_font,
                            fill=colors["fg" if row.presence == "Online" else "muted"])
    _, title_top, _, title_bottom = art.bbox(title)
    text_h = title_bottom - title_top
    height = max(px(34), text_h + px(10))
    top = (height - text_h) // 2
    art.coords(title, copy_x, top)
    height_key = ("output-height", height)
    if height_key not in theme.images:
        theme.images[height_key] = PhotoImage(master=theme.root, width=1, height=height)
    control.configure(image=theme.images[height_key], compound="image")
    middle = height / 2
    os_glyph = None
    if not theme.contrast:
        from .brand_icons import os_photo

        os_glyph = os_photo(theme, name=row.name, origin=row.id, size=14)
    glyph = os_glyph or theme.icon(row.form, size=16, ink="muted") or theme.icon("Speaker", size=15, ink="muted")
    fallback_glyph = None
    refresh_glyph = None
    if glyph is not None:
        art._os_glyph = glyph
        item = art.create_image(px(13), middle, image=glyph)
        if os_glyph is None:
            refresh_glyph = watch_canvas_art(theme, art, item, lambda: theme.alpha_icon(row.form, size=16, ink="muted"))
    else:
        fallback_glyph = art.create_text(px(13), middle, text=row.form[:1], fill=colors["muted"])
    status = art.create_text(0, middle, text="Selected" if active and row.presence == "Online" else row.presence,
                             anchor="e", font=theme.output_status_font,
                             fill=colors["muted"])
    check = art.create_line(0, 0, 0, 0, 0, 0, fill=colors["fg"], width=px(2),
                            capstyle="round", joinstyle="round") if active else None
    checked_edge = art.create_line(0, 0, 0, 0, 0, 0, fill=edge_ink(theme.mode),
                                  width=px(4), capstyle="round", joinstyle="round", state="hidden") if active else None
    glass_text = watch_canvas_text(theme, art, tuple(item for item in (title, status, fallback_glyph) if item))

    def paint(*_):
        width, actual_height = art.winfo_width(), art.winfo_height()
        if width <= 1 or actual_height <= 1:
            return
        art.coords(status, width - px(29 if active else 10), middle)
        if check is not None:
            x = width - px(8)
            points = x - px(12), middle, x - px(8), middle + px(4), x, middle - px(4)
            art.coords(check, *points)
            art.coords(checked_edge, *points)
            art.itemconfigure(checked_edge, state="normal" if theme.glass_text_active() else "hidden")
            art.tag_lower(checked_edge, check)
        glass_text()
        art.delete("row-surface")
        if not control.instate(["disabled"]) and (control.instate(["active"]) or control.instate(["pressed"])):
            fill = colors["pressed" if control.instate(["pressed"]) else "hover"]
            rounded_box(art, 0, 0, width, actual_height, px(7), fill=fill, tags="row-surface")
        art.tag_lower("row-surface")
        art.delete("row-focus")
        if getattr(tray, "keyboard_focus", False) and control.focus_displayof() is control:
            gap = px(5 if active else 3)
            rounded_box(art, gap, px(3), width-px(3), actual_height-px(3), px(6),
                        fill="", outline=colors["focus"], width=px(2), tags="row-focus")

    art.bind("<Configure>", paint)
    def update_ground():
        if refresh_glyph:
            refresh_glyph()
        paint()

    art.update_glass_ground = update_ground
    control.redraw_output_focus = paint
    control.bind("<Destroy>", lambda _event: setattr(control, "redraw_output_focus", None), add="+")
    control.bind("<FocusIn>", paint, add="+")
    control.bind("<FocusOut>", lambda _event: art.delete("row-focus"), add="+")
    if row.presence == "Online":
        control.bind("<Return>", lambda _event: control.invoke())

        def press(_event):
            if control.instate(["disabled"]):
                return "break"
            tray.keyboard_focus = False
            control.focus_set()
            control.state(["pressed"])
            paint()
            return "break"

        def release(event):
            if control.instate(["pressed"]):
                control.state(["!pressed"])
                inside = 0 <= event.x < art.winfo_width() and 0 <= event.y < art.winfo_height()
                paint()
                if inside:
                    control.invoke()
            return "break"

        art.bind("<ButtonPress-1>", press)
        art.bind("<ButtonRelease-1>", release)
        def hover(_event, state):
            control.state([state])
            paint()

        art.bind("<Enter>", lambda event: hover(event, "active"))
        art.bind("<Leave>", lambda event: hover(event, "!active"))
    if blocked or row.presence != "Online":
        theme.control_state(control, "disabled")
    return control


def talk_control(tray, parent, model):
    from tkinter import Canvas, Label, PhotoImage, ttk
    from .glass_ink import rounded_corners
    from .outer_glow import LayeredImage

    app = tray.controller
    theme = tray.root.theme
    theme.prepare_capture()
    px = theme.px
    frame = ttk.Frame(parent)
    frame.pack(fill="x", pady=(px(10), 0))
    talk = button(frame, "", app.invoke_talk, "Talk.TButton")
    spacer = theme.images.get("Talk.spacer")
    if spacer is None:
        spacer = theme.images["Talk.spacer"] = PhotoImage(master=theme.root, width=1, height=px(58))
    talk.configure(image=spacer, compound="image")
    talk.pack(fill="x")
    diameter = px(36)
    icon = Canvas(talk, width=diameter, height=diameter, bd=0, highlightthickness=0, takefocus=False)
    well = icon.create_image(diameter / 2, diameter / 2)
    symbol = icon.create_image(diameter / 2, diameter / 2)
    headline = Label(talk, bd=0, padx=0, pady=0, font=theme.display_font(17))
    subtitle = Label(talk, bd=0, padx=0, pady=0, justify="left", font=theme.text_font(12))
    elapsed = Label(talk, bd=0, padx=0, pady=0, font=("Consolas", -px(14), "bold"))
    chord = ttk.Label(talk, style="Chord.TLabel")
    cancel = ttk.Frame(parent)
    escape_hint = ttk.Label(cancel, text="Esc cancels", style="Muted.TLabel")
    button(cancel, "Cancel", app.cancel_talk).pack(side="left")
    shown = model
    tint_layer = LayeredImage()
    action_tint = None
    tint_key = None
    corner_keys = tuple(("corner", index) for index in range(4))
    corners_registered = False

    def native_style(layered):
        style = ("Recording.TButton" if shown["mic"] else
                 "Glass.Talk.TButton" if layered else "Talk.TButton")
        if talk.cget("style") != style:
            talk.configure(style=style)

    def corner(index):
        if not corners_registered:
            return None
        state = next((value for value in ("disabled", "pressed focus", "focus", "pressed", "active")
                      if talk.instate(value.split())), "normal")
        return rounded_corners(px(12), theme.talk_corner_specs[state])[index]

    def corner_position(index, image):
        return (talk.winfo_rootx() + (talk.winfo_width() - image.width if index % 2 else 0),
                talk.winfo_rooty() + (talk.winfo_height() - image.height if index >= 2 else 0))

    def sync_corners():
        nonlocal corners_registered
        enabled = (theme.accent_colors and theme.glass_text_active()
                   and bool(getattr(theme, "talk_corner_specs", None)) and not shown["mic"])
        if enabled != corners_registered:
            corners_registered = enabled
            for index, key in enumerate(corner_keys):
                if enabled:
                    theme.glass_ink.set(talk, key, lambda index=index: corner(index),
                                        lambda image, index=index: corner_position(index, image),
                                        native_style if index == 0 else lambda _visible: None)
                else:
                    theme.glass_ink.clear(talk, key)
            if not enabled:
                native_style(False)
        elif enabled:
            theme.glass_ink.queue()

    def paint_tint(*_):
        nonlocal action_tint, tint_key
        if not talk.winfo_exists():
            return
        clear = (not theme.accent_colors and theme.glass_text_active()
                 and talk.instate(["!disabled"]) and talk.cget("style") == "Talk.TButton"
                 and talk.winfo_viewable())
        width, height = talk.winfo_width(), talk.winfo_height()
        if not clear or min(width, height) < 2:
            tint_layer.close()
            return
        from PIL import Image, ImageDraw

        alpha = 44 if talk.instate(["pressed"]) else 26
        color = (216, 218, 224) if theme.mode == "dark" else (36, 40, 50)
        key = width, height, color, alpha, theme.px(12)
        if key != tint_key:
            scale = 4
            mask = Image.new("L", (width * scale, height * scale))
            ImageDraw.Draw(mask).rounded_rectangle(
                (0, 0, mask.width - 1, mask.height - 1), radius=key[-1] * scale, fill=alpha,
            )
            action_tint = Image.new("RGBA", (width, height), color)
            action_tint.putalpha(mask.resize((width, height), Image.Resampling.LANCZOS))
            tint_key = key
        tint_layer.paint(theme.backdrop.hwnd, action_tint, talk.winfo_rootx(), talk.winfo_rooty())

    for event in ("<Map>", "<Configure>"):
        talk.bind(event, paint_tint, add="+")
    for event in ("<Unmap>", "<Destroy>"):
        talk.bind(event, lambda _event: tint_layer.close(), add="+")
    for event in ("<Enter>", "<Leave>", "<FocusIn>", "<FocusOut>"):
        talk.bind(event, lambda _event: sync_corners(), add="+")
    talk.update_glass_ground = lambda: paint_state(shown["mic"], talk.instate(["disabled"]))

    def paint(current):
        nonlocal shown
        shown = current
        active, opening, pending = current["mic"], current["opening"], current["transcribing"]
        can_talk = current["talk"]
        if active:
            title = "Stop and review"
            detail = " · ".join(filter(None, ("Microphone open", current["capture_label"])))
        elif opening:
            title, detail = "Opening microphone…", current["capture_label"]
        elif pending:
            title, detail = "Transcribing…", current["capture_label"]
        elif not can_talk:
            title = "Talk unavailable"
            detail = ("Connect to a hub or use local Hearwire" if current["connection"] == "Not paired" else
                      "Waiting for the hub" if not current["connected"] else
                      "No agents available for voice messages" if current.get("no_recipients") else
                      "Voice input unavailable")
        else:
            title, detail = "Tap to talk", current["target"]
        disabled = not (active or opening or can_talk) or pending
        shortcut = current["talk_key"] if can_talk and not (active or opening or pending) else None
        available = round(talk.winfo_width() * 96 / theme.dpi)
        if 1 < available < 342:
            shortcut = None
        native_style(corners_registered and (talk, corner_keys[0]) in theme.glass_ink.shown)
        named_label(theme, talk, title + "\n" + detail)
        theme.control_state(talk, "disabled" if disabled else "normal")
        paint_state(active, disabled)
        if active:
            image = theme.icon("Stop square")
        elif pending:
            image = theme.icon("Transcribing", size=21, ink="muted")
        else:
            ink = "disabled_ink" if disabled else ("talk_fill" if theme.accent_colors else "talk_ink")
            image = theme.icon("Talk mic", size=24, ink=ink)
        icon.itemconfigure(symbol, image=image or "")
        if image:
            icon.place(x=px(11), rely=.5, anchor="w")
        else:
            icon.place_forget()
        left = 58 if image else 14
        headline.configure(text=title)
        full_width = available if available > 1 else 374
        reserve = 60 if active else 12
        if shortcut:
            chord.configure(text=shortcut)
            reserve = round(chord.winfo_reqwidth() * 96 / theme.dpi) + 20
        available_text = max(16, full_width - left - reserve)
        subtitle.configure(text=theme.trim(detail, available_text, theme.meta_font))
        headline.place(x=px(left), rely=.5, anchor="sw")
        subtitle.place(x=px(left), rely=.5, y=px(1), anchor="nw")
        if active:
            elapsed.place(relx=1, rely=.5, x=-px(12), anchor="e")
            update_elapsed(current["elapsed"])
        else:
            elapsed.place_forget()
        if shortcut:
            chord.place(relx=1, rely=.5, x=-px(12), anchor="e")
        else:
            chord.place_forget()
        if active or opening or pending:
            if current.get("escape_registered"):
                escape_hint.pack(side="right")
            else:
                escape_hint.pack_forget()
            cancel.pack(fill="x", after=frame, pady=(px(8), px(4)))
        else:
            cancel.pack_forget()

    def paint_state(active, disabled):
        colors = theme.colors
        pressed = talk.instate(["pressed"])
        chord.configure(style="PressedChord.TLabel" if pressed else "Chord.TLabel")
        if active:
            bg, fg = colors["fg"], colors["recording_ink"]
            well_ink = "fg" if theme.mode == "contrast" else "recording_ink"  # Never the glass colour key.
        elif disabled:
            bg, fg = colors["card"], colors["muted"]
            well_ink = "card" if theme.mode == "contrast" else "disabled_line"
        else:
            bg, fg = colors["talk_press" if pressed else "talk_fill"], colors["talk_ink"]
            if not theme.accent_colors and theme.glass_text_active():
                bg = colors["bg"]
            well_ink = "talk_ink" if theme.accent_colors else "bg"
        icon.configure(background=bg)
        icon.itemconfigure(well, image=(theme.icon("Talk well", size=36, ink=well_ink) or "") if well_ink != "bg" else "")
        for label in (headline, subtitle, elapsed):
            label.configure(background=bg, foreground=fg)
        if active:
            subtitle.configure(foreground=colors["recording_copy"])
        paint_tint()
        sync_corners()

    def update_elapsed(seconds):
        text = f"{seconds // 60}:{seconds % 60:02d}"
        if elapsed.cget("text") != text:
            elapsed.configure(text=text)

    talk.repaint_press = lambda: paint_state(talk.cget("style") == "Recording.TButton", talk.instate(["disabled"]))
    previous_width = 0

    def resize(event):
        nonlocal previous_width
        if previous_width != event.width:
            previous_width = event.width
            paint(shown)

    talk.bind("<Configure>", resize)
    app.bind_tap(talk)
    for label in (icon, headline, subtitle, elapsed, chord):
        app.bind_tap(label, control=talk)
    paint(model)
    return talk, paint, update_elapsed


def caption(theme, parent, text="", *, size=12, bold=False, surface="bg", ink="fg", font=None, **options):
    from tkinter import Label

    return Label(parent, text=text, bd=0, padx=0, pady=0, background=theme.colors[surface],
                 foreground=theme.colors[ink], font=font or theme.text_font(size, strong=bold), **options)


def pinned_debloat(tray, content, playback):
    """Install the pinned panel's hover reveal: at rest only the calm companion view shows
    (portrait, title, wave, captions, the PINNED note); hovering brings back the brand, Pin,
    Mute and Skip. Every hidden piece keeps its space, so the frame never changes height."""
    if not getattr(tray, "pinned", False) or playback is None:
        return None
    brand = getattr(content, "header_brand", None)

    def hover_reveal(visible):
        action = getattr(playback, "hover_reveal", None)
        if action is not None:
            action(visible)
        try:
            if brand is not None and brand.winfo_exists():
                want = "Hearwire" if visible else ""
                if brand.cget("text") != want:
                    brand.configure(text=want)
        except Exception:
            pass

    content.hover_reveal = hover_reveal
    hover_reveal(bool(getattr(content.window_tools, "revealed", False)))
    return hover_reveal


def pinned_note(tray, content, *, before):
    """The pinned panel's bottom bar: one quiet PINNED note on the 16 px margin, nothing else."""
    from tkinter import ttk
    from .hero import Pill

    theme = tray.root.theme
    px = theme.px
    footer = ttk.Frame(content, padding=(px(PANEL_MARGIN), px(4), px(PANEL_MARGIN), px(8)))
    footer.pack(side="bottom", fill="x", before=before)
    # A quiet note, not a shouty tag: regular 10 px muted text with gentle spacing.
    note = Pill(footer, theme.hero_colors, "PINNED", fill="bg", ink="muted",
                font=theme.text_font(10), pad=(px(6), px(2)), text_hook=glass_hook(theme))
    note.canvas.accessible_name = "Pinned: Mute and Skip stay clickable"
    note.canvas.pack(side="left")
    content.pinned_note = note
    return note


def size_button(tray, parent, *, compact):
    mode = icon_button(tray, parent, "Compact view" if compact else "Expand view",
                       lambda: tray.set_compact(compact))
    mode.focus_key = "panel-size"
    return mode


def pin_button(tray, parent):
    from tkinter import BooleanVar, ttk
    from .glass_ink import watch_control_art

    theme = tray.root.theme
    name = "Unpin panel" if tray.pinned else "Pin panel"
    state = BooleanVar(master=parent, value=tray.pinned)
    pin = ttk.Checkbutton(parent, text=name, command=tray.toggle_pin, variable=state, style="Pin.TCheckbutton")
    pin.focus_key = "panel-pin"
    own_selection(pin, state)
    icon = theme.icon(name)
    if icon is not None:
        def native():
            pin.configure(image=(icon, "active", theme.icon(name, hover=True)), compound="image")
        native()
        watch_control_art(theme, pin, lambda: theme.alpha_icon(name, hover=pin.instate(["active"])), native)
        tray.tooltip(pin, name)

    def enter(_event):
        pin.invoke()
        return "break"

    pin.bind("<Return>", enter)
    return pin


def render_header(tray, content, model, *, before=None, home=False):
    from tkinter import ttk

    theme = tray.root.theme
    theme.prepare_panel()
    px = theme.px
    pinned = bool(getattr(tray, "pinned", False))
    # A compact top bar (Mac Build 46): about 24 px, so the hero portrait starts near the top.
    header = ttk.Frame(content, padding=(px(PANEL_MARGIN), px(4), px(PANEL_MARGIN), 0))
    content.header = header
    header.pack(fill="x", **({"before": before} if before is not None else {}))
    header.columnconfigure(1, weight=1)
    brand = caption(theme, header, "Hearwire", font=theme.text_font(13, strong=True),
                    ink="muted" if pinned else "fg")
    brand.grid(row=0, column=0, sticky="w")
    content.header_brand = brand
    if not pinned:
        tray.drag_header(header)
        tray.drag_header(brand)
        if model["connection"] in ("Connected", "Local"):
            # A clean header: no online dot. The brand still names the connection on hover.
            brand.accessible_name = f"Hearwire · {model['connection']}"
            tray.tooltip(brand, model["connection"])
        else:
            tone = "Problem" if model["connection"] == "Hub unavailable" else "Finished"
            state = theme.status(header, model["connection"], tone)
            state.configure(cursor="hand2")
            state.bind("<ButtonRelease-1>", lambda _e: (tray._select(tray.controller.show_health), "break")[1])
            state.grid(row=0, column=1, sticky="e", padx=px(6))
    if home and model["connection"] != "Not paired":
        slot = ttk.Frame(header)
        slot.grid(row=0, column=2, sticky="e")
        if not pinned:
            tray.drag_header(slot)
        window_tools(tray, content, slot, compact=False,
                     can_resize=not (model["mic"] or model["opening"] or model["transcribing"]))
    else:
        pin_button(tray, header).grid(row=0, column=2, sticky="e")
        if not pinned and home:
            icon_button(tray, header, "Close", tray.close_panel).grid(row=0, column=3, padx=(px(4), 0))
    if before is None:
        # The notice host needs an anchor beneath the header, even on the flat home surface.
        content.header_rule = ttk.Frame(content, height=px(1))
        content.header_rule.pack(fill="x")
    return header


def window_tools(tray, content, slot, *, compact, can_resize=True):
    from tkinter import EventType, ttk
    from .pages import inside

    bar = ttk.Frame(slot)
    # Build 12: the compact icon-only layout switcher sits just left of the Pin, unpinned only.
    bar.layouts = None if compact else layout_switcher(tray, bar)
    bar.pin = pin_button(tray, bar)
    controls = [bar.layouts] if bar.layouts is not None else []
    controls.append(bar.pin)
    # A pinned panel passes clicks through to the apps beneath it; only the pin still takes one,
    # so it is the only control shown, anchored cleanly on the far right.
    if not tray.pinned:
        if can_resize:
            controls.append(size_button(tray, bar, compact=not compact))
        controls.append(icon_button(tray, bar, "Close", tray.close_panel))
    gap = tray.root.theme.px(2 if compact else 4)
    for index, control in enumerate(controls):
        control.pack(side="left", padx=(gap if index else 0, 0))
    def req(btn, axis):
        # The switcher is a frame of canvases; its request settles only after idle, so use its own size.
        switcher = getattr(btn, "switcher", None)
        if switcher is not None:
            return switcher.width if axis == "w" else switcher.height
        return btn.winfo_reqwidth() if axis == "w" else btn.winfo_reqheight()

    slot.configure(width=sum(req(btn, "w") for btn in controls) + (len(controls) - 1) * gap,
                   height=max(req(btn, "h") for btn in controls))
    hovered = bool(tray.pin_layer.inside)
    grip = getattr(content, "compact_grip", None)

    def reveal(visible):
        # Mac Build 45: the Pin (and the window rail with it) shows only while the pointer is over
        # the panel or the keyboard is in it, in the expanded panel and the Pill strip alike. The
        # slot keeps its size, so revealing never moves anything.
        visible = bool(visible or tray.pin_hint_active())
        bar.revealed = visible
        if visible and not bar.winfo_manager():
            bar.place(relx=1, rely=.5, anchor="e")
        elif not visible and bar.winfo_manager():
            bar.place_forget()
        hook = getattr(content, "hover_reveal", None)
        if hook is not None:
            hook(visible)
        if grip is not None and grip.winfo_exists():
            grip.reveal(bool((hovered or keyboard()) and not tray.pinned))
        tray.pin_layer.queue_hotspot()

    def keyboard():
        focus = content.focus_displayof()
        return tray.keyboard_focus and (inside(focus, content) or focus is tray.popup)

    def update(event):
        nonlocal hovered
        if event.type == EventType.KeyPress:
            reveal(True)
            bar.update_idletasks()
            return
        if event.type in (EventType.Map, EventType.Enter, EventType.Leave, EventType.ButtonPress):
            x, y = content.winfo_pointerxy() if event.type == EventType.Map else (event.x_root, event.y_root)
            hovered = (0 <= x - content.winfo_rootx() < content.winfo_width()
                       and 0 <= y - content.winfo_rooty() < content.winfo_height())
        reveal(hovered or keyboard() or tray.pin_layer.hovered())

    def pointer(inside_window=None):
        """The hover poll's verdict; Tk sees no pointer over a panel that passes clicks through."""
        nonlocal hovered
        if inside_window is not None:
            hovered = inside_window
        reveal(hovered or keyboard() or tray.pin_layer.hovered())

    slot.bind("<Map>", update, add="+")
    bar.revealed = False
    content.window_tools = bar
    bar.handle_input = update
    bar.pointer = pointer
    reveal(hovered or (tray.keyboard_focus and tray.focus_in_panel()))


def render_compact(tray, content, model):
    from tkinter import ttk

    theme = tray.root.theme
    theme.prepare_panel()
    px = theme.px
    body = ttk.Frame(content, padding=(px(3), px(4), px(12), px(4)))
    body.pack(fill="both", expand=True)
    content.header = content.header_rule = body
    content.output_viewport = None
    playback = output_controls(tray, body, model, compact=True)
    content.talk_face = playback.portrait
    playback.surface.pack_configure(expand=True)
    content.compact_grip = playback.grip
    if getattr(tray, "pinned", False):
        # On Pinned Compact Strip, Pin sits cleanly at the far right vertically centered while all other buttons disappear.
        pin_slot = ttk.Frame(playback.surface)
        pin_slot.pack(side="right", padx=(px(6), 0))
        window_tools(tray, content, pin_slot, compact=True)
        pinned_debloat(tray, content, playback)
    else:
        window_tools(tray, content, playback.tools, compact=True)
        app = tray.controller
        sep = ttk.Frame(playback.actions, width=px(1), height=px(16), style="Rule.TFrame")
        sep.grid(row=0, column=2, padx=(px(4), px(4)))
        threads_btn = icon_button(tray, playback.actions, "Threads", lambda: tray._select(app.open_threads),
                                  style="OutputAction.TButton", size=16)
        threads_btn.configure(padding=(px(4), 0))
        threads_btn.grid(row=0, column=3)
        attention_btn = icon_button(tray, playback.actions, "Needs attention", lambda: tray._select(app.open_attention),
                                    style="OutputAction.TButton", size=16)
        attention_btn.configure(padding=(px(4), 0))
        attention_btn.grid(row=0, column=4, padx=(px(2), 0))
    playback.attach(content)


GRIP_DIP = (12, 28)


def grip_image(theme, state):
    """A two-by-three dot grip, drawn supersampled so the dots stay round at every scale."""
    from tkinter import PhotoImage

    colors = theme.colors
    size = tuple(theme.px(value) for value in GRIP_DIP)
    plate = {"hover": colors["hover"], "pressed": colors["pressed"]}.get(state)
    ink = None if state == "hidden" else colors["muted" if state == "rest" else "fg"]
    key = ("compact-grip", size, plate, ink)
    image = theme.images.get(key)
    if image is None:
        from io import BytesIO
        from PIL import Image, ImageDraw

        scale = 4
        width, height = (value * scale for value in size)
        unit = theme.dpi / 96 * scale
        art = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(art)
        if plate:
            draw.rounded_rectangle((0, 0, width - 1, height - 1), radius=5 * unit, fill=plate)
        radius = 1.3 * unit
        for column in (-2.25, 2.25) if ink else ():
            for row in (-5, 0, 5):
                x, y = width / 2 + column * unit, height / 2 + row * unit
                draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=ink)
        buffer = BytesIO()
        art.resize(size, Image.Resampling.LANCZOS).save(buffer, format="PNG")
        image = theme.images[key] = PhotoImage(master=theme.root, data=buffer.getvalue(), format="png")
    return image


def compact_grip(tray, parent):
    """The compact strip's only move handle. Press, drag and release move the window once.

    It shows only while the window is hovered or keyboard focus is inside it, and never on a
    pinned strip, which passes clicks through and does not move. It keeps its place when hidden,
    so revealing it never shifts the face or text.
    """
    from tkinter import Label

    theme = tray.root.theme
    grip = Label(parent, image=grip_image(theme, "hidden"), bd=0, padx=0, pady=0,
                 cursor="" if tray.pinned else "fleur", background=theme.colors["bg"], takefocus=False)
    grip.accessible_name = "Move Hearwire"
    grip.accessible_role = 0x04  # ROLE_SYSTEM_GRIP
    hovered = False
    revealed = False

    def paint():
        dragging = tray.compact_drag is not None and tray.compact_drag[0].widget is grip
        if tray.pinned and not dragging:
            state = "hidden"
        else:
            state = "pressed" if dragging else "hover" if hovered else "rest" if revealed else "hidden"
        grip.configure(image=grip_image(theme, state))

    def hover(inside):
        nonlocal hovered
        hovered = inside
        if inside:
            reveal(True)  # The pointer is on the grip, so it is over the window.
        paint()

    def reveal(visible):
        nonlocal revealed
        if revealed != visible:
            revealed = visible
            paint()

    grip.reveal = reveal

    def press(event):
        hide_tip()  # A tooltip shown mid-drag would travel with the window.
        if tray.pinned:
            return "break"
        tray.start_compact_drag(event)
        paint()
        return "break"

    def release(event):
        nonlocal hovered
        hovered = 0 <= event.x < grip.winfo_width() and 0 <= event.y < grip.winfo_height()
        tray.finish_compact_drag(event)
        if grip.winfo_exists():
            paint()
        return "break"

    grip.bind("<Enter>", lambda _event: hover(True), add="+")
    grip.bind("<Leave>", lambda _event: hover(False), add="+")
    grip.bind("<ButtonPress-1>", press)
    grip.bind("<B1-Motion>", tray.move_compact_drag)
    grip.bind("<ButtonRelease-1>", release)
    grip.bind("<Unmap>", tray.finish_compact_drag, add="+")
    hide_tip = tray.tooltip(grip, "Drag to move")
    if theme.accessibility is not None:
        theme.accessibility.annotate(grip)
    return grip


def render(tray, content, model):
    from functools import partial
    from tkinter import BooleanVar, Canvas, ttk

    app, theme = tray.controller, tray.root.theme
    px = theme.px
    label = partial(caption, theme)
    content.compact_view = getattr(tray, "compact", False) is True and model["connection"] != "Not paired"
    content.window_tools = content.talk_face = None
    content.hover_reveal = content.header_brand = None
    content.speaker_list = None
    if content.compact_view:
        render_compact(tray, content, model)
        return
    render_header(tray, content, model, home=True)
    playback = None

    middle = ttk.Frame(content)
    middle.pack(fill="both", expand=True, padx=(0, px(7)))
    raw_w = tray.current_width_dip() if hasattr(tray, "current_width_dip") else 408
    width_dip = raw_w if isinstance(raw_w, (int, float)) else 408
    viewport = Canvas(middle, highlightthickness=0, borderwidth=0, background=theme.colors["bg"],
                      width=px(width_dip - 2) - px(7), height=1, takefocus=False)
    viewport.pack(side="left", fill="both", expand=True)
    content.output_viewport = viewport
    body = ttk.Frame(viewport, padding=(px(PANEL_MARGIN), px(4), px(PANEL_MARGIN - 7), px(PANEL_MARGIN)))
    content.output_body = body
    body_id = viewport.create_window(0, 0, window=body, anchor="nw", width=px(width_dip - 2) - px(7))

    if model["connection"] == "Not paired":
        tray.last_spoken_frame = None
        rejected = model.get("pairing_rejected")
        label(body, "Pair Hearwire again" if rejected else "Set up Hearwire", size=16, bold=True).pack(anchor="w")
        ttk.Label(body, text=model["status"] if rejected else "Connect this PC to choose a speaker and talk back.",
                  wraplength=px(374)).pack(anchor="w", pady=(px(6), px(8)))
        actions = ttk.Frame(body)
        actions.pack(fill="x")
        button(actions, "Pair this PC\u2026", lambda: tray._select(app.open_pairing),
               "Primary.TButton").pack(side="left")
        if model["local"]:
            button(actions, "Use local Hearwire", app.use_local).pack(side="left", padx=(px(8), 0))
    else:
        playback = output_controls(tray, body, model)
        pinned_debloat(tray, content, playback)
    if playback is not None:
        content.talk_face = playback.portrait
    if model["wake"] and model["connected"]:
        row = ttk.Frame(body)
        row.pack(fill="x", pady=(px(6), 0))
        selected = BooleanVar(value=app.wake_enabled)

        def toggle_wake():
            wake.selection.set(app.wake_enabled)
            app.toggle_wake()

        wake = ttk.Checkbutton(row, text=f"Wake phrase: “{WAKE_PHRASE}”", variable=selected, style="Wake.TCheckbutton",
                               command=toggle_wake)
        wake.pack(side="left")
        own_selection(wake, selected)
        if model["wake_mic"]:
            ttk.Label(row, text="Microphone open", style="NoteMeta.TLabel").pack(side="left", padx=(px(8), 0))
        if model.get("wake_error"):
            ttk.Label(body, text=model["wake_error"], style="NoteMeta.TLabel", wraplength=px(350)).pack(anchor="w")
    if model["pending"] and not getattr(tray, "pinned", False):
        theme.rule(body, pady=(px(5), 0))
        note = ttk.Frame(body, padding=(0, px(8), 0, 0))
        note.pack(fill="x")
        counts = " \u00b7 ".join(item.partition(" \u00b7 ")[0].replace(" pending ", " ")
                            for item in model["pending"])
        ttk.Label(note, text=counts, style="Muted.TLabel", wraplength=px(240)).pack(side="left")
        has_approvals = any("approval" in item for item in model["pending"])
        if has_approvals and hasattr(app, "open_approvals"):
            review_btn = button(note, "Review\u2026", lambda: tray._select(app.open_approvals), "Quiet.TButton")
            review_btn.accessible_name = "Review pending approvals"
            review_btn.pack(side="right")
        else:
            icon_button(tray, note, "Open on iPhone",
                        lambda: tray._select(lambda: app.notice(
                            "Confirm pending secret requests from Hearwire on your iPhone.",
                            show=True))).pack(side="right")
    if model["connected"] and app.status and tray.pages.notice is None and not (model["opening"] or model["transcribing"]):
        ttk.Label(body, text=plain(app.status, 120), style="Muted.TLabel", wraplength=px(370)).pack(anchor="w")

    content.speaker_popup = None
    content.speaker_button = None
    content.pinned_note = None
    if getattr(tray, "pinned", False):
        if playback is not None:
            pinned_note(tray, content, before=middle)
    else:
        footer = ttk.Frame(content, padding=(px(12), px(6), px(12), px(9)))
        # Pack the permanent controls before the elastic body so Tk always allocates their space.
        footer.pack(side="bottom", fill="x", before=middle)
        footer.columnconfigure(0, weight=1)
        if playback is not None:
            _pill, _popup, update_speaker_bar = speaker_bar_button(tray, footer, content, model)
            playback.update_speaker_bar = update_speaker_bar
        elif model.get("update_badge"):
            badge = ttk.Frame(footer)
            badge.grid(row=0, column=0, sticky="w")
            review = button(badge, "Update available", lambda: tray._select(app.updates.open_from_badge),
                            "Quiet.TButton")
            review.accessible_name = f"{model['update_badge']}. Review it in Settings"
            review.pack(side="left")
            later = button(badge, "Later", lambda: tray._select(app.updates.later), "Quiet.TButton")
            later.accessible_name = "Later: hide this update until a newer build"
            later.pack(side="left")
        # Cohesive right-aligned 19px vector icon rail: Threads, Needs attention, Health, Settings.
        footer_actions = (("Threads", app.open_threads), ("Needs attention", app.open_attention),
                          ("Health", app.show_health),
                          ("Settings", app.open_settings if app.backend else app.open_pairing))
        attention_pending = bool(model.get("attention_count") or model.get("pending"))
        for column, (name, action) in enumerate(footer_actions, 1):
            command = icon_button(tray, footer, name, lambda action=action: tray._select(action))
            if name == "Needs attention" and attention_pending:
                amber = theme.icon("Needs attention", ink="need_fg", gap=0)
                if amber is not None:
                    command.configure(image=amber, compound="image")
            command.configure(padding=(px(6), 0))
            command.grid(row=0, column=column, padx=(px(2), 0))

    def resize_body(event):
        if float(viewport.itemcget(body_id, "width")) != event.width:
            viewport.itemconfigure(body_id, width=event.width)
        layout()

    def layout(_event=None):
        content_height = body.winfo_reqheight()
        if not viewport.winfo_ismapped():
            return
        if playback is not None and playback.captions is not None:
            cap_canvas = playback.captions.canvas
            cur_cap_h = int(float(cap_canvas.cget("height"))) if cap_canvas.winfo_exists() else px(playback.captions.base_height_dip)
            non_caption_h = max(0, content_height - cur_cap_h)
            target_h = max(px(playback.captions.base_height_dip), viewport.winfo_height() - non_caption_h - px(4))
            if abs(target_h - cur_cap_h) > px(3):
                playback.captions.set_target_height(target_h)
                content_height = body.winfo_reqheight()
        region = f"0 0 {body.winfo_width()} {content_height}"
        if viewport.cget("scrollregion") != region:
            viewport.configure(scrollregion=region)

    def focus(event):
        if body.winfo_reqheight() > viewport.winfo_height():
            y = event.widget.winfo_rooty() - body.winfo_rooty()
            if y < viewport.canvasy(0) or y + event.widget.winfo_height() > viewport.canvasy(viewport.winfo_height()):
                viewport.yview_moveto(max(0, y) / body.winfo_reqheight())

    wheel_delta = 0

    def wheel(event):
        nonlocal wheel_delta
        if body.winfo_reqheight() > viewport.winfo_height():
            wheel_delta += event.delta
            steps = int(wheel_delta / 120)
            if steps:
                viewport.yview_scroll(-steps, "units")
                wheel_delta -= steps * 120
            return "break"
        wheel_delta = 0

    queue = [body]
    while queue:
        widget = queue.pop()
        widget.bind("<FocusIn>", focus, add="+")
        widget.bind("<MouseWheel>", wheel, add="+")
        queue.extend(widget.winfo_children())
    viewport.bind("<Configure>", resize_body)
    viewport.bind("<MouseWheel>", wheel)
    body.bind("<Configure>", layout)
    layout()
    if playback is not None:
        playback.attach(content)
        if model.get("show_captions", True):
            from .captions import Captions

            speaker_root = None if app.smoke else Path(__file__).resolve().parents[2]
            playback.captions = Captions(tray, body, middle, speaker_root,
                                         lambda: playback.permit_meter() and
                                         playback.model.get("output_pending") != ("mute", True),
                                         playing=playback.caption_playing,
                                         heading=playback.anchor)
            layout()
            if content.speaker_popup is not None and content.speaker_popup.winfo_manager():
                content.speaker_popup.lift()
        # Portrait / Text only: the inline inbox preview under a hairline (Pill strip has none).
        content.inbox = inbox_preview(tray, body, model)
        if content.inbox is not None:
            content.inbox.canvas.bind("<MouseWheel>", wheel, add="+")
        layout()
        if content.speaker_popup is not None and content.speaker_popup.winfo_manager():
            content.speaker_popup.lift()
