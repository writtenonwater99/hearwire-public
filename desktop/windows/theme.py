"""Shared Windows palette and ttk styles. Imported only with a visible UI."""
import ctypes as c
from ctypes import wintypes as w
import struct
from math import ceil, floor
from tkinter import PhotoImage, TclError, font, ttk
import winreg

from .backdrop import KEYS as GLASS_KEYS, OUTER_LINES, Backdrop, glass_palette, is_glass
from .control_glyphs import CONTROL_GLYPHS, glyph_image, glyph_png
from .glass_text import edge_ink, outline_image, png, shadow_image, watch_caption, watch_label
from .glass_ink import GlassInk
from .design import DEFAULT_THEME, control_colours, glow_ink, mark_swatch
from .skin import CONTROL_ROW, PILL_RADIUS, accent_wave, hero_palette, resolve_skin, skin_key, skin_mode, skin_palette
from .press import held, keep_presses
from .playback_motion import _allows_motion
from .tray import _bind

ACCENT = dict(fill="#DB2B25", pressed="#B0201B", light_ink="#B0201B", dark_ink="#FF8078",
              light_wash="#FDEAE8", dark_wash="#2D1413", on_fill="#FFFFFF")

LIGHT = dict(bg="#FFFFFF", fg="#0D1420", muted="#4B5666", dim="#646F7F", border="#E6E9EE", scrim="#E4E7EC",
             talk_fill="#D6BFF0", talk_press="#C1A5DC", talk_ink="#362643", talk_hint="#C6AADF",
             signal_ink="#536515",
             notice_line="#C5E7E1",
             card_line="#EAECEF", control_line="#D0D6E0", field_line="#C4CCD7", outer_line=OUTER_LINES["light"],
             disabled_ink="#616C7B", disabled_line="#E6E9EE", pin_ink="#7756A2",
             chord="#BF221D", chord_line="#EC8A86",
             risk_line="#F3C2CE", recording_copy="#CBD2DC", recording_stop="#E11D48", recording_ink="#FFFFFF",
             card="#F4F5F7", hover="#ECEEF2", pressed="#E1E4EA", accent=ACCENT["fill"],
             accent_ink=ACCENT["light_ink"], accent_wash=ACCENT["light_wash"], accent_pressed=ACCENT["pressed"],
             on_accent=ACCENT["on_fill"], focus="#184F91", danger="#C81E4A", problem="#FBE7EC",
             work_bg="#E2F4F1", work_fg="#0B7468", need_fg="#774909")
DARK = dict(bg="#0F1217", fg="#F3F4F6", muted="#AAB2BE", dim="#8A94A2", border="#252B36", scrim="#07090C",
            talk_fill="#D6BFF0", talk_press="#C1A5DC", talk_ink="#362643", talk_hint="#C6AADF",
            signal_ink="#DBF67E",
            notice_line="#214A45",
            card_line="#262C37", control_line="#363E4B", field_line="#3D4655", outer_line=OUTER_LINES["dark"],
            disabled_ink="#8A94A2", disabled_line="#2A303A", pin_ink="#D4B9EB",
            risk_line="#612635", recording_copy="#4B5666", recording_stop="#C81E4A", recording_ink="#0D1420",
            chord="#BF221D", chord_line="#EC8A86",
            card="#181C23", hover="#20252E", pressed="#2A303A", accent=ACCENT["fill"],
            accent_ink=ACCENT["dark_ink"], accent_wash=ACCENT["dark_wash"], accent_pressed=ACCENT["pressed"],
            on_accent=ACCENT["on_fill"], focus="#9BCBFF", danger="#FF6482", problem="#3A1922",
            work_bg="#15302D", work_fg="#5FD6C7", need_fg="#FFD48A")

GLYPHS = {"Microphone": "\ue720",
          "Unavailable mic": "\ue720", "Wake mic": "\ue720",
          "Close": "\ue711", "Back": "\ue72b",
          "Warning": "\ue7ba", "Lock": "\ue72e", "Clock": "\ue823", "Transcribing": "\ue823",
          "Risk": "\ue7ba", "Problem": "\ue7ba", "Digest": "\ue8bc", "Notice": "\ue946",
          "Field chevron": "\ue70d", "Chevron up": "\ue70e", "Desktop": "\ue7f4", "Laptop": "\ue770", "Phone": "\ue8ea",
          "Tablet": "\ue70a", "Server": "\ue968", "Device": "\ue7f4", "Check": "\ue73e",
          "Play preview": "\ue768"}
ICON_STYLES = {
    "Settings": (19, "muted"), "Health": (19, "muted"),
    "Threads": (19, "muted"), "Needs attention": (19, "muted"),
    "Refresh": (15, "muted"), "New thread": (14, "on_accent"),
    "Questions": (14, "muted"), "Replay": (14, "muted"),
    "Dictate": (14, "muted"), "Send": (14, "on_accent"),
    "Pin panel": (17, "muted"),
    "Unpin panel": (17, "pin_ink"), "Close": (13, "dim"), "Back": (14, "dim"),
    "Speaker": (16, "muted"), "Muted": (16, "muted"), "Skip": (16, "muted"),
    "Talk mic": (24, "talk_ink"), "Talk well": (36, "talk_ink"),
    "Microphone": (16, "on_accent"), "Wake mic": (14, "accent_ink"),
    "Field chevron": (12, "dim"), "Chevron up": (11, "dim"),
    "Chevron down": (11, "dim"), "Chevron right": (11, "dim"),
    "More": (15, "muted"), "Stop": (13, "danger"), "Photo": (15, "muted"),
    "Copy": (13, "muted"), "Agents": (13, "muted"), "Search": (14, "dim"),
    "Older": (14, "muted"), "Snoozed": (14, "muted"), "Approvals": (14, "muted"),
    "Swap": (13, "accent_ink"), "Plus": (13, "muted"), "Minus": (13, "muted"),
    "Edit": (13, "muted"), "Archive": (13, "muted"), "Settle": (14, "muted"),
    "All devices": (13, "muted"),
    "Check": (14, "accent_ink"), "Play preview": (13, "fg"),
    "Lock": (14, "dim"), "Clock": (14, "dim"), "Warning": (14, "need_fg"),
    "Risk": (14, "danger"), "Problem": (11, "danger"), "Digest": (14, "dim"),
    "Notice": (15, "work_fg"), "Transcribing": (16, "muted"),
}


class _HighContrast(c.Structure):
    _fields_ = [("size", w.UINT), ("flags", w.DWORD), ("scheme", w.LPWSTR)]


def system_palette():
    user = c.windll.user32
    state = _HighContrast(c.sizeof(_HighContrast))
    if user.SystemParametersInfoW(0x42, state.size, c.byref(state), 0) and state.flags & 1:
        def system(index):
            bgr = user.GetSysColor(index)
            return f"#{bgr & 255:02x}{(bgr >> 8) & 255:02x}{(bgr >> 16) & 255:02x}"

        bg, fg, highlight, selected = map(system, (5, 8, 13, 14))
        palette = dict(bg=bg, fg=fg, muted=fg, dim=system(17), border=fg, card=system(15), scrim=bg,
                       hover=bg, pressed=highlight, accent=highlight, accent_pressed=highlight,
                       accent_ink=fg, accent_wash=system(15), on_accent=selected,
                       focus=highlight, danger=fg, problem=bg, work_bg=bg, work_fg=fg,
                       need_fg=fg, notice_line=fg)
        palette.update(dict.fromkeys(("card_line", "control_line", "field_line", "outer_line", "disabled_line",
                                      "risk_line", "chord_line"), fg))
        palette["chord"] = highlight
        palette.update(talk_fill=highlight, talk_press=highlight, talk_hint=highlight,
                       talk_ink=selected, signal_ink=fg, pin_ink=fg)
        palette.update(disabled_ink=system(17), recording_copy=bg, recording_ink=bg, recording_stop=bg)
        return "contrast", palette
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                           r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            light = winreg.QueryValueEx(key, "AppsUseLightTheme")[0]
    except OSError:
        light = True
    # With Windows transparency effects on, the panel surface becomes native acrylic.
    return ("light", glass_palette("light", LIGHT)) if light else ("dark", glass_palette("dark", DARK))


def text_faces(names):
    regular = next((name for name in ("Segoe UI Variable Text", "Segoe UI") if name in names), "TkDefaultFont")
    for face in ("Segoe UI Variable Text Semibold", "Segoe UI Semibold"):
        if face in names:
            return regular, face, "normal"
    return regular, "Segoe UI" if "Segoe UI" in names else regular, "bold"


UI_SCALE_MIN = 0.80
UI_SCALE_MAX = 1.35
UI_SCALE_STEP = 0.05


def normalize_ui_scale(value, default=1.0):
    if type(value) in (int, float) and not isinstance(value, bool):
        clamped = min(UI_SCALE_MAX, max(UI_SCALE_MIN, float(value)))
        return round(round(clamped / UI_SCALE_STEP) * UI_SCALE_STEP, 2)
    return default


_NEXT_THEME_ID = 0


class Theme:
    def __init__(self, root, read=system_palette, *, defer=None, preference="system", opacity=None, accent_colors=True, low_resource=False, greyscale_face=False,
                 hair_tint="Lilac", glow_colour="Lime", ui_scale=1.0, amp_hair_speaking=False, skin=None):
        global _NEXT_THEME_ID
        _NEXT_THEME_ID += 1
        self._theme_id = _NEXT_THEME_ID
        self.root = root
        self.defer = defer
        self.read = read
        self.preference = preference
        self.skin = skin_key(skin)
        self.accent_colors = accent_colors
        self.greyscale_face = greyscale_face
        self.amp_hair_speaking = bool(amp_hair_speaking)
        self.ui_scale = normalize_ui_scale(ui_scale)
        self.applied_art = None
        self.hair_tint, self.glow_colour = hair_tint, glow_colour
        self.applied_accent_colors = None
        self.low_resource_preference = low_resource
        self.low_resource = None
        self.style = ttk.Style(root)
        keep_presses(root)
        self.images = {}
        self.icons = {}
        self.alpha_icons = {}
        self.pending_annotations = set()
        self.scale_resources = {}
        self.accessibility = None
        self.backdrop = Backdrop(opacity)
        self.panel_styled = False
        self.capture_styled = False
        self.dialogs_styled = False
        self.forms_styled = False
        self.voice_styled = False
        self.dialog_field_font = None
        self.base_dpi = round(root.winfo_fpixels("1i"))
        self.dpi = max(48, round(self.base_dpi * self.ui_scale))
        self.scale_resources[self.dpi] = self.images, self.icons
        init_theme_name = f"Hearwire-{self._theme_id}-{self.dpi}"
        if init_theme_name not in self.style.theme_names():
            self.style.theme_create(init_theme_name, parent="clam")
        self.style.theme_use(init_theme_name)
        self.contrast = False
        self.resolve_fonts()
        self.mode = None
        self.refresh()

    @property
    def hero_colors(self):
        """The live palette plus the hero accents (lime, ring, waveform, chips, inbox tones)."""
        colours = hero_palette(getattr(self, "skin", None), self.mode, self.colors)
        glow = getattr(self, "glow_colour", "") or ""
        if (self.mode != "contrast" and getattr(self, "accent_colors", True) and glow.startswith("#")
                and glow.upper() != DEFAULT_THEME.upper()):
            # The owner's own theme colour (Settings > Design) drives the wave ribbon.
            colours.update(accent_wave(glow, self.mode, colours))
        return colours

    def mono_font(self, size, *, strong=True):
        """The site's JetBrains Mono role: Cascadia Mono, else Consolas, else Tk's fixed face."""
        names = getattr(self, "_mono_names", None)
        if names is None:
            names = self._mono_names = set(font.families(self.root))
        family = next((face for face in ("Cascadia Mono", "Consolas") if face in names), "TkFixedFont")
        return family, -self.px(size), "bold" if strong else "normal"

    def resolve_fonts(self):
        names = font.families(self.root)
        self.family, self.semibold, self.semibold_weight = text_faces(names)
        self.display_family = next((face for face in ("Bahnschrift SemiCondensed", "Bahnschrift")
                                    if face in names), None)
        self.icon_family = next((name for name in ("Segoe Fluent Icons", "Segoe MDL2 Assets") if name in names), None)

    def text_font(self, size, *, strong=False):
        return (self.semibold if strong else self.family, -self.px(size),
                self.semibold_weight if strong else "normal")

    def pixel_font(self, spec):
        """A named font exactly matching a ``text_font``/``display_font`` spec.

        ``font.Font(font=spec)`` round-trips through ``font actual``, which reports whole points on
        Windows: at 144 DPI an 18 px face (13.5 pt) comes back as 14 pt, about 19 px, so measurements
        ran ~5% wider than the widgets drawn with the same spec. Keeping the pixel size avoids that.
        """
        family, size, weight = spec
        return font.Font(self.root, family=family, size=size, weight=weight)

    def display_font(self, size):
        if self.display_family and not self.contrast:
            return self.display_family, -self.px(size), "bold"
        return self.text_font(size, strong=True)

    def refresh(self):
        mode, palette = self.read()
        chosen = skin_key(getattr(self, "skin", None))
        preference = skin_mode(chosen) or self.preference
        if mode != "contrast" and preference in ("light", "dark"):
            glass = palette.get("bg") == GLASS_KEYS.get(mode)
            mode = preference
            palette = LIGHT if mode == "light" else DARK
            if glass:  # The reader found transparency available; keep it for the chosen appearance.
                palette = glass_palette(mode, palette, lambda: True)
        if mode != "contrast":
            # Frosted dark / Frosted light / Clear glass (hearwire.com "Make it yours").
            palette = skin_palette(chosen, mode, palette, glass=palette.get("bg") == GLASS_KEYS.get(mode))
        self.applied_skin = resolve_skin(chosen, mode)
        # Only a chosen theme retints the acrylic; following Windows keeps the original frost.
        self.backdrop.set_skin(chosen if mode != "contrast" else None)
        if not self.accent_colors and mode != "contrast":
            palette = dict(palette, talk_fill=palette["card"], talk_press=palette["pressed"],
                           talk_ink=palette["fg"], talk_hint=palette["card"], signal_ink=palette["fg"],
                           pin_ink=palette["fg"])
        if self.glow_colour.startswith("#") and mode != "contrast":
            palette = dict(palette, **control_colours(self.glow_colour, mode, palette["card"]))
        if self.accent_colors and self.glow_colour != "Lime" and mode != "contrast":
            ink = glow_ink(self.glow_colour, mode)
            palette = dict(palette, signal_ink=ink, pin_ink=ink)
        art = self.greyscale_face, self.hair_tint, self.glow_colour, getattr(self, "amp_hair_speaking", False)
        low = self.low_resource_preference or not _allows_motion()
        if (mode == self.mode and palette == self.colors and self.applied_accent_colors == self.accent_colors
                and self.applied_art == art and self.low_resource == low):
            return False
        restyle = (mode != self.mode or self.applied_accent_colors != self.accent_colors
                   or any(self.colors.get(key) != value for key, value in palette.items() if key != "signal_ink"))
        self.styles_changed = restyle
        self.low_resource = low
        self.mode, self.colors = mode, palette
        self.applied_accent_colors = self.accent_colors
        self.applied_art = art
        self.contrast = mode == "contrast"
        if not restyle:
            return True  # Portrait, meter ink or motion changed; the native frame and widget styles did not.
        self.apply()
        if getattr(self.root, "is_tray_panel", False):
            self.frame(self.root)
        for window in self.root.winfo_children():
            if window.winfo_class() == "Toplevel":
                self.frame(window)
        return True

    def update_dpi(self, window):
        user = c.windll.user32
        if not hasattr(user, "GetDpiForWindow"):
            return False
        ancestor = _bind(user, "GetAncestor", w.HWND, w.HWND, w.UINT)
        measure = _bind(user, "GetDpiForWindow", w.UINT, w.HWND)
        return self.set_dpi(measure(ancestor(window.winfo_id(), 2)))

    def _activate_dpi_theme(self, effective):
        self.dpi = effective
        self.resolve_fonts()
        name = f"Hearwire-{self._theme_id}-{effective}"
        if name not in self.style.theme_names():
            self.style.theme_create(name, parent="clam")
        self.images, self.icons = self.scale_resources.setdefault(effective, ({}, {}))
        self.style.theme_use(name)
        self.apply()

    def set_dpi(self, dpi):
        if not dpi:
            return False
        self.base_dpi = dpi
        effective = max(48, round(self.base_dpi * self.ui_scale))
        if effective == self.dpi:
            return False
        self._activate_dpi_theme(effective)
        return True

    def set_ui_scale(self, scale):
        normalized = normalize_ui_scale(scale)
        if normalized == self.ui_scale:
            return False
        self.ui_scale = normalized
        effective = max(48, round(self.base_dpi * self.ui_scale))
        if effective == self.dpi:
            return True
        self._activate_dpi_theme(effective)
        return True

    def set_backdrop_opacity(self, value):
        solid = self.backdrop.opacity == 100
        using_masks = self.glass_text_active()
        self.backdrop.set_opacity(value)
        if solid != (self.backdrop.opacity == 100) or using_masks != self.glass_text_active():
            self.update_grounds(self.root)

    def glass_text_active(self):
        return self.backdrop.active and self.backdrop.opacity < 100 and self.mode != "contrast"

    @property
    def glass_ink(self):
        if not hasattr(self, "_glass_ink"):
            self._glass_ink = GlassInk(self)
            self.backdrop.on_position = self._glass_ink.queue
        return self._glass_ink

    def update_grounds(self, window):
        if window is self.root and getattr(self, "_glass_ink_state", None) != self.glass_text_active():
            self._glass_ink_state = self.glass_text_active()
            self.apply()
        pending = [window]
        while pending:
            widget = pending.pop()
            pending.extend(widget.winfo_children())
            if widget.winfo_class() in ("Label", "TLabel") and widget.winfo_toplevel() is self.root:
                watch_label(self, widget)
                widget.refresh_glass_label()
            elif (self.glass_text_active() and widget.winfo_class() in ("TButton", "TCheckbutton", "TRadiobutton")
                  and widget.winfo_toplevel() is self.root):
                watch_caption(self, widget)
            if ground := getattr(widget, "update_glass_ground", None):
                ground()

    def apply(self):
        p, s = self.colors, self.style
        self.alpha_icons.clear()
        body = self.text_font(14)
        semibold = self.text_font(14, strong=True)
        self.body_font = self.pixel_font(body)
        self.title_font = self.pixel_font(semibold)
        self.meta_font = self.pixel_font(self.text_font(12))
        self.caption_font = self.pixel_font(self.text_font(12, strong=True))
        self.output_title_font = self.pixel_font(self.text_font(16, strong=True))
        self.playback_title_font = self.pixel_font(self.display_font(23))
        # The bold thread title beside the hero portrait (Mac Build 46: crisp 15 px, not a display face).
        self.hero_title_font = self.pixel_font(self.text_font(15, strong=True))
        self.output_status_font = self.pixel_font(self.text_font(11))
        s.configure(".", background=p["bg"], foreground=p["fg"], font=body,
                    fieldbackground=p["bg"], bordercolor=p["border"], focuscolor=p["focus"],
                    lightcolor=p["border"], darkcolor=p["border"], insertcolor=p["fg"])
        s.configure("TLabel", background=p["bg"])
        s.configure("TCheckbutton", background=p["bg"])
        s.configure("TRadiobutton", background=p["bg"])
        s.configure("TButton", width=0, padding=(self.px(14), 0), borderwidth=1, anchor="center",
                    relief="flat", focuscolor=p["focus"], font=semibold)
        s.map("TButton", background=[], bordercolor=[("focus", p["focus"])],
              foreground=[("disabled", p["disabled_ink"])])
        for name, bg, fg in (("Primary", "accent", "on_accent"), ("Recording", "fg", "recording_ink")):
            style = name + ".TButton"
            s.configure(style, background=p["bg"], foreground=p[fg], padding=(self.px(14), 0),
                        font=semibold, bordercolor=p[bg], focuscolor=p[fg])
            s.map(style, background=[("active", p[bg]), ("disabled", p["card"])],
                  foreground=[("disabled", p["disabled_ink"])], bordercolor=[("focus", p["fg"])])
        s.configure("Quiet.TButton", borderwidth=0, padding=(5, 3))
        s.configure("Heading.TLabel", font=self.text_font(21, strong=True))
        s.configure("PageHeading.TLabel", font=self.text_font(18, strong=True))
        s.configure("Section.TLabel", font=semibold)
        s.configure("Muted.TLabel", foreground=p["muted"], font=self.text_font(12))
        s.configure("Note.TLabel", font=self.text_font(13, strong=True))
        s.configure("NoteMeta.TLabel", font=self.text_font(13), foreground=p["muted"])
        s.configure("Error.TLabel", font=self.text_font(12), foreground=p["danger"])
        s.configure("Card.TFrame", background=p["card"])
        s.configure("SheetContext.TFrame", background=p["scrim"])
        s.configure("SheetContext.TLabel", background=p["scrim"], foreground=p["dim"], font=semibold)
        s.configure("Tooltip.TFrame", background=p["control_line"])
        s.configure("Tooltip.TLabel", background=p["card"], foreground=p["fg"],
                    font=self.text_font(12), padding=(self.px(8), self.px(4)))
        s.configure("TEntry", padding=5)
        s.configure("Rule.TFrame", background=p["border"] if self.contrast else p.get("soft_rule", p.get("hairline", p["border"])))
        s.configure("Panel.TFrame", borderwidth=1, relief="solid", bordercolor=p["outer_line"])
        s.configure("Native.Panel.TFrame", borderwidth=0)
        for name, trough in (("Vertical.TScrollbar", "bg"), ("Card.Vertical.TScrollbar", "card")):
            s.layout(name, [("Vertical.Scrollbar.trough", {"sticky": "nswe", "children": [
                ("Vertical.Scrollbar.thumb", {"expand": True, "sticky": "nswe"})
            ]})])
            s.configure(name, width=self.px(10), arrowsize=self.px(10), borderwidth=0, troughborderwidth=0, gripcount=0,
                        troughrelief="flat", troughcolor=p[trough], background=p["control_line"],
                        bordercolor=p["control_line"], lightcolor=p["control_line"], darkcolor=p["control_line"])
            pressed = p["focus"] if self.contrast else (DARK if self.mode == "dark" else LIGHT)["muted"]
            s.map(name, **{option: [("pressed", pressed), ("active", p["disabled_ink"])]
                           for option in ("background", "bordercolor", "lightcolor", "darkcolor")})
        self.style_buttons()
        for name, radius, fill, line in (("Surface", 8, "card", "card_line"), ("URL", 6, "card", "card_line"),
                                         ("Risk", 8, "problem", "risk_line"),
                                         ("Notice", 8, "work_bg", "notice_line"),
                                         ("TipSurface", 6, "card", "control_line")):
            self.surface(name, radius, fill, line, 1)
        s.configure("RiskCopy.TLabel", font=self.text_font(13, strong=True), foreground=p["danger"],
                    background=p["problem"])
        s.configure("URLCopy.TLabel", font=self.text_font(13), background=p["card"])
        s.configure("SurfaceCopy.TLabel", background=p["card"])
        s.configure("SurfaceHeading.TLabel", background=p["card"], font=self.text_font(14, strong=True))
        s.configure("SurfaceMeta.TLabel", background=p["card"], foreground=p["muted"], font=self.text_font(13))
        s.configure("SurfaceError.TLabel", background=p["card"], foreground=p["danger"], font=self.text_font(12))
        s.configure("NoticeCopy.TLabel", background=p["work_bg"], foreground=p["work_fg"], font=self.text_font(13))
        problem = self.rounded("Problem", 11, p["problem"], p["problem"], 1)
        self.rounded_label("Problem", problem, 11, p["danger"], height=22)
        s.configure("Problem.TLabel", font=self.text_font(12, strong=True), padding=(self.px(8), 0))
        if self.panel_styled:
            self.style_panel()
        if self.capture_styled:
            self.style_capture()
        for label, image in self.icons.items():
            self.draw_icon(label, image)
        if self.dialogs_styled:
            self.style_dialogs()
        if self.forms_styled:
            self.style_forms()
        if getattr(self, "voice_styled", False):
            self.style_voice_preview()

    def surface(self, name, radius, fill, line, weight):
        p = self.colors
        self.rounded_label(name, self.rounded(name, radius, p[fill], p[line], weight), radius, p["fg"])
        self.style.layout(name + ".TFrame", [(name + ".rounded", {"sticky": "nswe"})])

    def style_buttons(self, *, panel=False, capture=False):
        p, s = self.colors, self.style
        button_layout = lambda element: [(element, {"sticky": "nswe", "children": [
            ("Button.padding", {"sticky": "nswe", "children": [("Button.label", {"sticky": "nswe"})]})
        ]})]
        shapes = {}
        actions = (("TButton", "bg", "fg", 6), ("Primary.TButton", "accent", "on_accent", 6),
                   ("Quiet.TButton", "bg", "fg", 6), ("SpeakerOutput.TButton", "bg", "muted", 6))
        panel_buttons = (
                         ("Portrait.TButton", "bg", "fg", 6),
                         ("CardIcon.TButton", "card", "fg", 6),
                         ("CardAction.TButton", "bg", "fg", 6))
        capture_buttons = (("Talk.TButton", "talk_fill", "talk_ink", 12),
                           ("Recording.TButton", "fg", "recording_ink", 12))
        if not (panel or capture):
            self.action_images = {}
        for name, bg, fg, radius in capture_buttons if capture else panel_buttons if panel else actions:
            portrait = name == "Portrait.TButton"
            quiet = portrait or name in ("Quiet.TButton", "SpeakerOutput.TButton", "CardIcon.TButton")
            primary = name in ("Primary.TButton", "Talk.TButton", "Recording.TButton")
            border = bg if quiet or primary else "control_line"
            if bg == "accent" and "accent_outline" in p:
                border = "accent_outline"
            active = bg if primary else "hover"
            pressed = {"accent": "accent_pressed", "talk_fill": "talk_press"}.get(bg, bg if primary else "pressed")
            pressed_border = border if border == "accent_outline" else pressed if primary else "field_line"
            imgs = []
            corner_specs = []
            for state, fill, line, weight in (
                    ("normal", bg, border, 1), ("hover", active, fg if primary else border, 1),
                    ("pressed", pressed, pressed_border, 1),
                    ("focus", bg, "focus", 2), ("disabled", "card", "disabled_line", 1)):
                inset = primary and state == "hover"
                gap = p["bg"] if primary and state == "focus" else None
                if name in ("Quiet.TButton", "SpeakerOutput.TButton") and is_glass(self.mode, p) and state != "focus":
                    fill = {"hover": "hover", "pressed": "pressed"}.get(state, "bg")
                    line = fill
                if name == "Talk.TButton" and not self.accent_colors and self.mode != "contrast" and state != "focus":
                    if self.glass_text_active() and state != "disabled":
                        fill = "bg"
                    line, weight, inset = fill, 1, False
                elif name == "Talk.TButton" and not self.accent_colors and self.glass_text_active():
                    fill = "bg"
                # ttk retains the PhotoImage assigned when the element is
                # created. Give states whose palette roles can change a stable key.
                key = ((name, state) if portrait or primary or inset or gap is not None
                       or name in ("Quiet.TButton", "SpeakerOutput.TButton")
                       else (radius, fill, line, weight))
                if key not in shapes:
                    shapes[key] = self.rounded(key, radius, p[fill], p[line], weight, gap=gap, inset=inset)
                imgs.append(shapes[key])
                if name == "Talk.TButton":
                    edge = self.px(weight)
                    if inset:
                        corner_specs.append(((0, p[fill]), (edge, p[line]), (edge * 2, p[fill])))
                    elif gap is not None:
                        corner_specs.append(((0, p[line]), (edge, (0, 0, 0, 0)), (edge * 2, p[fill])))
                    else:
                        corner_specs.append(((0, p[line]), (edge, p[fill])) if fill != line else ((0, p[fill]),))
            if name in ("TButton", "Primary.TButton"):
                self.action_images[name] = imgs
            element = name + ".rounded"
            focused_press = ()
            if name == "Talk.TButton":
                ground = p["bg"] if not self.accent_colors and self.glass_text_active() else p[pressed]
                image = self.rounded("Talk focused press", radius, ground, p["focus"], 2, gap=p["bg"])
                focused_press = (("pressed focus", image),)
                if self.accent_colors and self.glass_text_active():
                    edge = self.px(2)
                    corner_specs.append(((0, p["focus"]), (edge, (0, 0, 0, 0)), (edge * 2, ground)))
                    self.talk_corners(button_layout, imgs + [image], self.px(radius), corner_specs)
            if element not in s.element_names():
                edge = self.px(radius)
                small = name in ("Talk.TButton", "Recording.TButton")
                height = 2 * edge + 1 if small else self.px(32)
                if name == "SpeakerOutput.TButton":
                    height = self.px(23)
                width = self.px(60) if name == "CardAction.TButton" else 2 * edge + 1
                focus = "focus alternate" if name == "SpeakerOutput.TButton" else "focus"
                s.element_create(element, "image", imgs[0], ("disabled", imgs[4]), *focused_press, ("pressed", imgs[2]),
                                 (focus, imgs[3]), ("active", imgs[1]), border=edge, padding=0,
                                 width=width, height=height, sticky="nswe")
                s.layout(name, button_layout(element))
            surface = p["card"] if name == "CardIcon.TButton" else p["bg"]
            s.configure(name, background=surface, foreground=p[fg], width=0)
            s.map(name, background=[("active", surface), ("pressed", surface), ("disabled", surface)])
        if not (panel or capture):
            s.configure("Quiet.TButton", padding=(self.px(5), 0))
            s.layout("SectionToggle.TButton", s.layout("Quiet.TButton"))
            s.configure("SectionToggle.TButton", padding=(self.px(5), self.px(2)), anchor="w",
                        font=self.text_font(14, strong=True))
            s.configure("SpeakerOutput.TButton", padding=(self.px(4), 0), anchor="w",
                        foreground=p["muted"], font=self.text_font(12, strong=True))

    def talk_corners(self, layout, originals, radius, specs):
        style, element = "Glass.Talk.TButton", "Glass.Talk.surface"
        states = ("normal", "active", "pressed", "focus", "disabled", "pressed focus")
        self.talk_corner_specs = dict(zip(states, specs))
        images = {}
        for state, source in zip(states, originals):
            name = (element, state)
            photo = self.images.get(name)
            if photo is None:
                photo = self.images[name] = PhotoImage(master=self.root)
            width, height = source.width(), source.height()
            photo.configure(width=width, height=height)
            photo.blank()
            # Leave square cutouts for the four alpha corners. Preserve the
            # original state images along both axes and under the content.
            for x, y, right, bottom in ((radius, 0, width - radius, radius),
                                         (0, radius, width, height - radius),
                                         (radius, height - radius, width - radius, height)):
                photo.tk.call(str(photo), "copy", str(source), "-from", x, y, right, bottom, "-to", x, y)
            images[state] = photo
        if element not in self.style.element_names():
            order = ("disabled", "pressed focus", "focus", "pressed", "active")
            self.style.element_create(element, "image", images["normal"], *((state, images[state]) for state in order),
                                      border=radius, padding=0, width=radius*2+1, height=radius*2+1, sticky="nswe")
            self.style.layout(style, layout(element))

    def style_panel(self):
        p, s = self.colors, self.style
        self.style_buttons(panel=True)
        action = "OutputAction.surface"
        mute_states = {
            "normal": ("bg", "bg", 1), "active": ("hover", "hover", 1),
            "pressed": ("pressed", "field_line", 1), "focus": ("bg", "focus", 2),
            "selected": ("fg", "fg", 1), "selected active": ("fg", "dim", 1),
            "selected pressed": ("muted", "field_line", 1), "selected focus": ("fg", "focus", 2),
            "disabled": ("bg", "bg", 1),
        }
        if is_glass(self.mode, p):
            mute_states.update({
                "normal": ("bg", "bg", 1), "active": ("hover", "hover", 1),
                "pressed": ("pressed", "pressed", 1), "disabled": ("bg", "bg", 1),
                "selected": ("bg", "bg", 1), "selected active": ("hover", "hover", 1),
                "selected pressed": ("pressed", "pressed", 1), "selected focus": ("bg", "focus", 2),
            })
        glass_pills = "glass_fill" in p and not self.contrast
        if glass_pills:
            # Mute / Skip as translucent glass pills (Mac Build 45): fully rounded, anti-aliased,
            # a hairline edge, hover and press that only brighten the glass.
            radius = self.px(PILL_RADIUS)
            pill_states = {
                "normal": ("glass_fill", "glass_line", 1), "active": ("glass_hover", "glass_line", 1),
                "pressed": ("glass_pressed", "glass_line", 1), "focus": ("glass_fill", "focus", 2),
                "selected": ("glass_pressed", "glass_line", 1), "selected active": ("glass_hover", "glass_line", 1),
                "selected pressed": ("glass_pressed", "glass_line", 1), "selected focus": ("glass_pressed", "focus", 2),
                "disabled": ("card_fill", "card_fill", 1),
            }
            states = {state: self.smooth_surface(("mute-pill", state), radius, p[fill], p[line], weight)
                      for state, (fill, line, weight) in pill_states.items()}
        else:
            radius = self.px(6)
            states = {state: self.rounded(("mute", state), 6, p[fill], p[line], weight,
                                         gap=p["bg"] if state == "selected focus" else None)
                      for state, (fill, line, weight) in mute_states.items()}
        if action not in s.element_names():
            order = ("disabled", "selected pressed", "selected focus", "selected active", "selected",
                     "pressed", "focus", "active")
            s.element_create(action, "image", states["normal"], *((state, states[state]) for state in order),
                             border=radius, padding=0, width=2 * radius + 1, height=self.px(CONTROL_ROW),
                             sticky="nswe")
            s.layout("OutputAction.TCheckbutton", [(action, {"sticky": "nswe", "children": [
                ("Checkbutton.label", {"sticky": "nswe"})
            ]})])
            s.layout("OutputAction.TButton", [(action, {"sticky": "nswe", "children": [
                ("Button.padding", {"sticky": "nswe", "children": [("Button.label", {"sticky": "nswe"})]})
            ]})])
        s.configure("OutputAction.TButton", foreground=p["fg"], background=p["bg"], anchor="center",
                    font=self.text_font(12, strong=True), padding=(self.px(6), 0), width=0)
        s.map("OutputAction.TButton", foreground=[("disabled", p["disabled_ink"])])
        s.configure("OutputAction.TCheckbutton", foreground=p["fg"], background=p["bg"], anchor="center",
                    font=self.text_font(12, strong=True), padding=(self.px(6), 0))
        s.map("OutputAction.TCheckbutton", background=[("disabled", p["bg"]), ("active", p["bg"])],
              foreground=[("disabled", p["disabled_ink"]),
                          ("selected", p["fg"] if is_glass(self.mode, p) else p["recording_ink"])])
        footer = "GroupFooter.surface"
        radius = self.px(9)
        edge = self.px(1)
        foot = []
        for state, fill in (("normal", "card"), ("hover", "hover"), ("pressed", "pressed"), ("focus", "card")):
            image = self.rounded((footer, state), 9, p[fill], p["card_line"], 1)
            width, height = image.width(), image.height()
            image.put(p["card_line"], (0, 0, width, radius))
            image.put(p[fill], (edge, 0, width - edge, radius))
            if state == "focus":
                self.round_layer(image, width, height, radius, p["focus"], edge, False)
                self.round_layer(image, width, height, radius, p[fill], edge + self.px(2), False)
            foot.append(image)
        if footer not in s.element_names():
            s.element_create(footer, "image", foot[0], ("pressed", foot[2]), ("focus", foot[3]), ("active", foot[1]),
                             border=radius, padding=0, height=self.px(34), sticky="nswe")
            s.layout("GroupFooter.TButton", [(footer, {"sticky": "nswe", "children": [
                ("Button.label", {"sticky": "nswe"})
            ]})])
        s.configure("GroupFooter.TButton", background=p["bg"], font=self.text_font(13, strong=True))
        s.configure("Accent.TLabel", foreground=p["accent_ink"])
        for name in ("CardIcon.TButton",):
            s.configure(name, background=p["card"])
        for name in ("Quiet.TButton", "CardIcon.TButton"):
            s.configure(name, padding=(self.px(5), 0))
        if glass_pills:
            # The pin rests on bare glass and gets a soft round glass disc on hover / press.
            pin = [self.smooth_surface(("pin-disc", state), self.px(10), p[fill], p[edge], weight)
                   if fill != "bg" or edge != "bg" else self.rounded(("pin", state), 6, p["bg"], p["bg"], 1)
                   for state, fill, edge, weight in (("normal", "bg", "bg", 1),
                                                      ("active", "glass_hover", "glass_hover", 1),
                                                      ("focus", "glass_fill", "focus", 2),
                                                      ("pressed", "glass_pressed", "glass_pressed", 1))]
        else:
            pin = [self.rounded(("pin", state), 6, p[fill], p[edge], weight)
                   for state, fill, edge, weight in (("normal", "bg", "bg", 1), ("active", "hover", "hover", 1),
                                                      ("focus", "bg", "focus", 2), ("pressed", "pressed", "pressed", 1))]
        if "Pin.surface" not in s.element_names():
            s.element_create("Pin.surface", "image", pin[0], ("pressed", pin[3]), ("focus", pin[2]), ("active", pin[1]),
                             border=self.px(6), padding=0,
                             width=self.px(32), height=self.px(32), sticky="nswe")
            s.layout("Pin.TCheckbutton", [("Pin.surface", {"sticky": "nswe", "children": [
                ("Checkbutton.label", {"sticky": "nswe"})
            ]})])
        s.configure("Pin.TCheckbutton", background=p["bg"], anchor="center", padding=0)
        s.map("Pin.TCheckbutton", background=[("!disabled", p["bg"]), ("disabled", p["bg"])])
        self.draw_mark()
        self.draw_switch()
        self.style_output_rows()
        self.panel_styled = True

    def style_capture(self):
        p, s = self.colors, self.style
        self.style_buttons(capture=True)
        s.configure("Talk.TButton", padding=0, anchor="w")
        s.configure("Recording.TButton", padding=0, anchor="w")
        s.configure("Chord.TLabel", background=p["talk_fill"], foreground=p["talk_ink"],
                    font=(self.family, -self.px(11)), padding=(self.px(4), self.px(2)))
        chord = self.rounded("Chord", 5, p["talk_hint"], p["talk_hint"], 1)
        self.rounded_label("Chord", chord, 5, p["talk_ink"])
        s.configure("Chord.TLabel", font=self.text_font(11, strong=True), padding=(self.px(7), self.px(3)))
        pressed_chord = self.rounded("PressedChord", 5, p["talk_press"], p["talk_ink"], 1)
        self.rounded_label("PressedChord", pressed_chord, 5, p["talk_ink"])
        s.configure("PressedChord.TLabel", background=p["talk_press"], font=self.text_font(11, strong=True),
                    padding=(self.px(7), self.px(3)))
        self.capture_styled = True

    def style_output_rows(self):
        p, s = self.colors, self.style
        s.layout("Output.TRadiobutton", [("Radiobutton.label", {"sticky": "nswe"})])
        s.configure("Output.TRadiobutton", background=p["bg"], padding=0, width=0)
        s.map("Output.TRadiobutton", background=[("disabled", p["bg"]), ("!disabled", p["bg"])])

    def style_voice_preview(self):
        p, s = self.colors, self.style
        self.voice_styled = True
        for name, fill, border in (("Preview", "bg", "control_line"), ("PreviewActive", "accent_wash", "accent_ink")):
            element = name + ".surface"
            images = [self.rounded((name, state), 14, p[paint], p[line], weight, size=(29, 29))
                      for state, paint, line, weight in (("", fill, border, 1), ("hover", "hover", border, 1),
                          ("pressed", "pressed", "control_line", 1), ("focus", fill, "focus", 2))]
            if element not in s.element_names():
                s.element_create(element, "image", images[0], ("pressed", images[2]), ("focus", images[3]),
                                 ("active", images[1]), width=self.px(29), height=self.px(29), sticky="")
                s.layout(name + ".TButton", [(element, {"sticky": "nswe", "children": [
                    ("Button.label", {"sticky": "nswe"})
                ]})])
            s.configure(name + ".TButton", background=p["card"], foreground=p["fg"], padding=0, width=0,
                        anchor="center")
            s.map(name + ".TButton", background=[("active", p["card"]), ("disabled", p["card"])])
        row = "VoiceUse.surface"
        states = [self.rounded((row, i), 5, p[fill], p[line], weight)
                  for i, (fill, line, weight) in enumerate((("card", "card", 1), ("accent_wash", "accent_wash", 1),
                        ("hover", "hover", 1), ("pressed", "pressed", 1), ("card", "focus", 2),
                        ("accent_wash", "focus", 2)))]
        if row not in s.element_names():
            s.element_create(row, "image", states[0], ("pressed", states[3]), ("selected focus", states[5]),
                             ("focus", states[4]), ("selected", states[1]), ("active", states[2]),
                             border=self.px(5), padding=0, sticky="nswe")
            indicator = "VoiceUse.indicator"
            s.element_create(indicator, "image", self.choice_indicator(False, False),
                             ("selected", self.choice_indicator(True, False)))
            s.layout("VoiceUse.TRadiobutton", [(row, {"sticky": "nswe", "children": [
                ("Radiobutton.padding", {"sticky": "nswe", "children": [
                    (indicator, {"side": "left", "sticky": "w"}),
                    ("Radiobutton.label", {"sticky": "w"})
                ]})
            ]})])
        s.configure("VoiceUse.TRadiobutton", background=p["card"], foreground=p["fg"], anchor="w",
                    padding=(self.px(5), self.px(3)), font=self.text_font(13, strong=True))
        s.map("VoiceUse.TRadiobutton", background=[("disabled", p["card"]), ("!disabled", p["card"])])

    def prepare_panel(self):
        if not self.panel_styled:
            self.style_panel()

    def prepare_capture(self):
        if not self.capture_styled:
            self.style_capture()

    def style_dialogs(self):
        p, s, px = self.colors, self.style, self.px
        edge = px(6)
        for name in ("Dialog.TButton", "Primary.Dialog.TButton", "Ink.Dialog.TButton", "Bar.Dialog.TButton",
                     "Bar.Primary.Dialog.TButton", "Notice.Dialog.TButton"):
            primary = "Primary" in name
            surface = "card" if name.startswith("Bar") else "work_bg" if name.startswith("Notice") else "bg"
            neutral = name.startswith("Ink")
            if neutral:
                ink = "recording_ink"
                normal = self.rounded(("ink-action", "normal"), 6, p["fg"], p["fg"], 1)
                pressed = self.rounded(("ink-action", "pressed"), 6, p["muted"], p["field_line"], 1)
                disabled = self.action_images["TButton"][-1]
            else:
                ink = "on_accent" if primary else "fg"
                normal, hover, pressed, focus, disabled = self.action_images[
                    "Primary.TButton" if primary else "TButton"]
            if neutral or name == "Bar.Primary.Dialog.TButton":
                fill = p["accent" if primary else "fg"]
                focus = self.rounded((name, "focus"), 6, fill, p["focus"], 2, gap=p[surface])
            if neutral:
                hover = self.rounded((name, "hover"), 6, fill, p[ink], 1, inset=True)
            element = name + ".surface"
            if element not in s.element_names():
                s.element_create(element, "image", normal, ("disabled", disabled), ("pressed", pressed),
                                 ("focus", focus), ("active", hover),
                                 border=edge, padding=0, width=px(72), height=px(32), sticky="nswe")
                s.layout(name, [(element, {"sticky": "nswe", "children": [
                    ("Button.padding", {"sticky": "nswe", "children": [("Button.label", {"sticky": "nswe"})]})
                ]})])
            s.configure(name, padding=(px(14), 0), foreground=p[ink], background=p[surface], width=0, anchor="center",
                        font=self.text_font(14, strong=True))
            s.map(name, foreground=[("disabled", p["disabled_ink"])],
                  background=[("disabled", p[surface]), ("!disabled", p[surface])])
        heading = self.rounded("sheet-heading", 12, p["bg"], p["border"], 1, top_only=True)
        if "SheetHeading.surface" not in s.element_names():
            s.element_create("SheetHeading.surface", "image", heading, border=(px(12), px(12), px(12), 0),
                             padding=0, sticky="nswe")
            s.layout("SheetHeading.TFrame", [("SheetHeading.surface", {"sticky": "nswe"})])
        s.layout("ThreadCard.TButton", [("Button.label", {"sticky": "nswe"})])
        s.configure("ThreadCard.TButton", background=p["bg"], padding=0, width=0, borderwidth=0)
        s.map("ThreadCard.TButton", background=[("disabled", p["bg"]), ("!disabled", p["bg"])])
        icon_normal, icon_hover, icon_pressed, icon_focus, icon_disabled = self.action_images["TButton"]
        if "BarIcon.Dialog.TButton.surface" not in s.element_names():
            s.element_create("BarIcon.Dialog.TButton.surface", "image", icon_normal,
                             ("disabled", icon_disabled), ("pressed", icon_pressed),
                             ("focus", icon_focus), ("active", icon_hover),
                             border=edge, padding=0, width=px(34), height=px(32), sticky="nswe")
            s.layout("BarIcon.Dialog.TButton", [("BarIcon.Dialog.TButton.surface", {"sticky": "nswe", "children": [
                ("Button.padding", {"sticky": "nswe", "children": [("Button.label", {"sticky": "nswe"})]})
            ]})])
        s.configure("BarIcon.Dialog.TButton", padding=(px(8), 0), foreground=p["fg"], background=p["card"],
                    width=0, anchor="center")
        s.map("BarIcon.Dialog.TButton", foreground=[("disabled", p["disabled_ink"])],
              background=[("disabled", p["card"]), ("!disabled", p["card"])])
        self.dialogs_styled = True

    def style_forms(self):
        p, s, px = self.colors, self.style, self.px
        if not self.panel_styled:
            self.draw_switch()
        if self.dialog_field_font is None:
            self.dialog_field_font = font.Font(self.root, family=self.family, size=-px(14))
        else:
            self.dialog_field_font.configure(size=-px(14))
        edge = px(6)
        ground = "card" if self.glass_text_active() else "bg"
        field = [self.rounded(("field", state), 6, p[fill], p[line], weight)
                 for state, fill, line, weight in (("normal", ground, "field_line", 1),
                                                   ("disabled", "card", "disabled_line", 1),
                                                   ("focus", ground, "focus", 1.5))]
        arrow = [self.field_chevron(color) for color in ("muted", "dim")]
        if "Dialog.field" not in s.element_names():
            s.element_create("Dialog.field", "image", field[0], ("disabled", field[1]), ("focus", field[2]),
                             border=edge, padding=0, width=2 * edge + 1, height=px(36), sticky="nswe")
            s.element_create("Dialog.downarrow", "image", arrow[0], ("disabled", arrow[1]))
            s.layout("TCombobox", [("Dialog.field", {"sticky": "nswe", "children": [
                ("Dialog.downarrow", {"side": "right", "sticky": ""}),
                ("Combobox.padding", {"sticky": "nswe", "children": [("Combobox.textarea", {"sticky": "nswe"})]})
            ]})])
            s.layout("TEntry", [("Dialog.field", {"sticky": "nswe", "children": [
                ("Entry.padding", {"sticky": "nswe", "children": [("Entry.textarea", {"sticky": "nswe"})]})
            ]})])
        s.configure("TCombobox", padding=(px(10), 0, 0, 0), foreground=p["fg"], fieldbackground=p[ground],
                    selectbackground=p["accent"], selectforeground=p["on_accent"])
        s.layout("Card.TCombobox", s.layout("TCombobox"))
        s.configure("Card.TCombobox", background=p["card"])
        s.map("Card.TCombobox", background=[("disabled", p["card"]), ("!disabled", p["card"])])
        s.map("TCombobox", foreground=[("disabled", p["disabled_ink"]), ("alternate", p["dim"])])
        s.configure("TEntry", padding=(px(10), 0), font=self.dialog_field_font, fieldbackground=p[ground],
                    selectbackground=p["accent"], selectforeground=p["on_accent"])
        s.configure("ComboboxPopdownFrame", background=p["border"], borderwidth=0)
        s.configure("DialogRule.TFrame", background=p["border"])

        focus = self.rounded("Choice.focus", 5, p["bg"], p["focus"], 2)
        clear = self.rounded("Choice.clear", 5, p["bg"], p["bg"], 1)
        clear.blank()
        if "Choice.surface" not in s.element_names():
            s.element_create("Choice.surface", "image", clear, ("focus", focus),
                             border=px(5), padding=0, width=2 * px(5) + 1, height=px(36), sticky="nswe")
        for kind in ("Checkbutton", "Radiobutton"):
            element = "Dialog." + kind + ".indicator"
            check = kind == "Checkbutton"
            images = ([self.images["switch-False"], self.images["switch-True"]] if check else
                      [self.choice_indicator(selected, disabled) for selected, disabled in
                       ((False, False), (True, False), (False, True), (True, True))])
            if element not in s.element_names():
                states = [] if check else [("disabled selected", images[3]), ("disabled", images[2])]
                s.element_create(element, "image", images[0], *states, ("selected", images[1]), sticky="")
                s.layout("Dialog.T" + kind, [("Choice.surface", {"sticky": "nswe", "children": [
                    (kind + ".padding", {"sticky": "nswe", "children": [
                        (element, {"side": "right" if check else "left", "sticky": "e" if check else "w"}),
                        (kind + ".label", {"sticky": "nswe"})
                    ]})
                ]})])
            s.configure("Dialog.T" + kind, padding=(0, 0, px(4), 0), anchor="w")
            # The base theme lightens every hovered widget; a choice keeps the panel's ground.
            s.map("Dialog.T" + kind, foreground=[("disabled", p["dim"])],
                  background=[("disabled", p["bg"]), ("!disabled", p["bg"])])
        self.forms_styled = True

    def field_chevron(self, color):
        key = ("chevron", color)
        image = self.images.get(key)
        if image is None:
            image = self.images[key] = PhotoImage(master=self.root, width=self.px(28), height=self.px(12))
        image.blank()
        glyph = self.icon("Field chevron")
        if glyph is not None:
            image.tk.call(str(image), "copy", str(glyph), "-to", self.px(7), 0)
            return image
        half = self.px(4)
        center = image.width() // 2 - self.px(2)
        for offset in range(-half, half + 1):
            x = center + offset
            y = self.px(3) + half - abs(offset)
            image.put(self.colors[color], (x, y, x + 1, y + self.px(2)))
        return image

    def choice_indicator(self, selected, disabled):
        p, px = self.colors, self.px
        accent = p["accent_ink"] if self.mode == "dark" else p.get("accent_outline", p["accent"])
        ink = p["disabled_ink"] if disabled else accent
        image = self.rounded(("radio", selected, disabled), 8, p["bg"], ink if selected else p["dim"], 1.5,
                             size=16)
        if selected:
            self.disk(image, image.width() / 2, image.height() / 2, px(8) / 2, ink)
        image.configure(width=px(16) + px(10))
        return image

    def px(self, logical):
        return max(1, round(logical * self.dpi / 96))

    def rule(self, parent, **packing):
        # One physical pixel at any scale: a soft hairline, never a heavy 2 px bar at 192 DPI.
        line = ttk.Frame(parent, height=1, style="Rule.TFrame")
        line.pack(fill="x", **packing)
        return line

    def status(self, parent, text, tone):
        if tone == "Problem":
            icon = self.icon("Problem")
            return ttk.Label(parent, text=text, image=icon or "", compound="left", style="Problem.TLabel")
        fill, ink = ("work_bg", "work_fg") if tone == "Working" else ("card", "muted")
        return self.tile(parent, text, self.colors[fill], self.colors[ink],
                         dot=self.colors["work_fg"] if text == "Connected" else None)

    def trim(self, text, width, face=None, *, keep_tail=""):
        face = face or self.body_font
        maximum = self.px(width)
        if face.measure(text) <= maximum:
            return text
        low, high = 0, len(text) - len(keep_tail)
        while low + 1 < high:
            middle = (low + high) // 2
            if face.measure(text[:middle] + "…" + keep_tail) <= maximum:
                low = middle
            else:
                high = middle
        return text[:low].rstrip() + "…" + keep_tail

    def tile(self, parent, text, fill, ink, *, dot=None, on="bg"):
        surface = self.colors[on]
        padding = self.px(8)
        center = padding + self.px(3)
        text_left = center + self.px(3) + self.px(6) if dot else padding
        width = self.caption_font.measure(text) + text_left + padding
        height, radius = self.px(22), self.px(11)
        key = ("tile", width, height, radius, fill, surface, dot)
        image = self.images.get(key)
        if image is None:
            image = self.images[key] = PhotoImage(master=self.root, width=width, height=height)
            image.put(surface, (0, 0, width, height))
            image.put(fill, (radius, 0, width - radius, height))
            foreground, background = bytes.fromhex(fill[1:]), bytes.fromhex(surface[1:])
            for y in range(height):
                for x in range(radius):
                    coverage = sum((radius - x - dx) ** 2 + (height / 2 - y - dy) ** 2 <= radius ** 2
                                   for dx in (.125, .375, .625, .875) for dy in (.125, .375, .625, .875))
                    if coverage:
                        pixel = "#" + bytes((f * coverage + b * (16 - coverage)) // 16
                                             for f, b in zip(foreground, background)).hex()
                        image.put(pixel, (x, y))
                        image.put(pixel, (width - x - 1, y))
            if dot:
                dot_color = bytes.fromhex(dot[1:])
                size = self.px(3)
                for y in range(floor(height / 2 - size), ceil(height / 2 + size)):
                    for x in range(center - size, center + size):
                        cover = sum((x + dx - center) ** 2 + (y + dy - height / 2) ** 2 <= size ** 2
                                    for dx in (.125, .375, .625, .875) for dy in (.125, .375, .625, .875))
                        if cover:
                            pixel = bytes((fg * cover + bg * (16 - cover)) // 16
                                          for fg, bg in zip(dot_color, foreground))
                            image.put("#" + pixel.hex(), (x, y))
        style = f"Tile{ink[1:]}{surface[1:]}.TLabel"
        self.style.configure(style, background=surface, foreground=ink,
                             font=self.text_font(12, strong=True), padding=0, borderwidth=0, anchor="center")
        if dot:
            badge = ttk.Label(parent, image=image, style=style, takefocus=False)
            label_style = f"TileText{ink[1:]}{fill[1:]}.TLabel"
            self.style.configure(label_style, background=fill, foreground=ink, font=self.text_font(12, strong=True),
                                 padding=0, borderwidth=0)
            ttk.Label(badge, text=text, style=label_style, takefocus=False).place(x=text_left, rely=.5, anchor="w")
            return badge
        return ttk.Label(parent, text=text, image=image, compound="center", style=style, takefocus=False)

    def wire_mark(self):
        from .icon import panel_wire

        ink, ground = self.colors["accent_ink"], self.colors["bg"]
        key = "playback-wire", ink, ground
        if key not in self.images:
            size = self.px(16)
            img = self.images[key] = PhotoImage(master=self.root, width=size, height=size)
            bg = bytes.fromhex(ground[1:])
            for i, (r, g, b, a) in enumerate(struct.iter_unpack("BBBB", panel_wire(size, ink))):
                if a:
                    color = bytes((f * a + k * (255 - a)) // 255 for f, k in zip((r, g, b), bg))
                    img.put("#" + color.hex(), (i % size, i // size))
        return self.images[key]

    def rounded(self, name, radius, color, border, width, *, size=None, gap=None, inset=False, top_only=False):
        radius = self.px(radius)
        # Ttk tiles every slice of an image element. A single-pixel center
        # makes a large control perform one native image copy per pixel.
        if isinstance(size, tuple):
            w, h = map(self.px, size)
        else:
            w = h = self.px(size) if size is not None else radius * 2 + self.px(48)
        image = self.images.get(name)
        if image is None:
            image = self.images[name] = PhotoImage(master=self.root)
        edge = self.px(width)
        if gap is not None or inset or top_only:
            image.configure(width=w, height=h)
            image.blank()
            self.round_layer(image, w, h, radius, color if inset else border, 0, top_only)
            self.round_layer(image, w, h, radius, gap or (border if inset else color), edge, top_only)
            if inset or gap is not None:
                self.round_layer(image, w, h, radius, color, edge * 2, top_only)
        else:
            self.paint_round(image, w, h, radius, color, border, edge)
        return image

    def smooth_surface(self, name, radius, color, border, width):
        """A 4x supersampled, anti-aliased rounded tile for a ttk image element (2r+1 square).

        Edges blend over the panel ground, or over the glass tint with the colour key left in
        the untouched corners, so the acrylic shows through without a halo (`surfaces`)."""
        from .surfaces import grounds, surface

        side = 2 * radius + 1
        ground, key = grounds(self.colors)
        image = surface(side, side, radius + .5, color, ground, outline=border if border != color else None,
                        weight=self.px(width), key=key)
        photo = self.images.get(name)
        if photo is None:
            photo = self.images[name] = PhotoImage(master=self.root)
        from io import BytesIO

        encoded = BytesIO()
        image.save(encoded, format="PNG")
        fresh = PhotoImage(master=self.root, data=encoded.getvalue(), format="png")
        photo.configure(width=side, height=side)
        photo.blank()
        photo.tk.call(str(photo), "copy", str(fresh))
        return photo

    @staticmethod
    def round_layer(image, width, height, radius, color, inset, top_only):
        # Inset layers retain the outer arc's center and the large tiled center slice.
        bottom = height if top_only else height - inset
        image.put(color, (inset, radius, width - inset, bottom if top_only else height - radius))
        for y in range(inset, radius):
            span = max(0, (radius + .2 - inset) ** 2 - (y + .5 - radius) ** 2) ** .5
            left = max(inset, radius - int(span))
            image.put(color, (left, y, width - left, y + 1))
            if not top_only:
                image.put(color, (left, height - y - 1, width - left, height - y))

    @staticmethod
    def paint_round(image, width, height, radius, color, border, edge):
        radius = min(radius, (min(width, height) - 1) // 2)
        image.configure(width=width, height=height)
        image.blank()
        outer = radius + .2
        inner = outer - edge
        image.put(border, (0, radius, width, height - radius))
        image.put(color, (edge, radius, width - edge, height - radius))
        for y in range(radius):
            for extent, fill in ((outer, border), (inner, color)):
                line = extent ** 2 - (y - radius) ** 2
                if line >= 0:
                    inset = max(0, radius - int(line ** .5))
                    image.put(fill, (inset, y, width - inset, y + 1))
                    image.put(fill, (inset, height - y - 1, width - inset, height - y))

    @staticmethod
    def disk(image, cx, cy, radius, color):
        for y in range(floor(cy - radius), ceil(cy + radius)):
            span = max(0, radius * radius - (y + .5 - cy) ** 2) ** .5
            left, right = ceil(cx - span - .5), floor(cx + span - .5) + 1
            if left < right:
                image.put(color, (left, y, right, y + 1))

    def rounded_label(self, name, image, radius, foreground, *, height=None):
        style = name + ".TLabel"
        element = name + ".rounded"
        if element not in self.style.element_names():
            edge = self.px(radius)
            self.style.element_create(element, "image", image, border=edge, padding=0,
                                      width=2 * edge + 1, height=self.px(height) if height else 2 * edge + 1,
                                      sticky="nswe")
            self.style.layout(style, [(element, {"sticky": "nswe", "children": [
                ("Label.padding", {"sticky": "nswe", "children": [("Label.label", {"sticky": "nswe"})]})
            ]})])
        self.style.configure(style, foreground=foreground, font=(self.family, -self.px(12)), padding=(7, 3))

    def draw_mark(self):
        from .icon import silhouette_png

        colour = mark_swatch(self.glow_colour) if self.accent_colors and self.glow_colour.startswith("#") else None
        system_colours = (self.colors["fg"], self.colors["bg"]) if self.contrast else None
        data = silhouette_png(self.px(25), neutral=not self.accent_colors, colour=colour, system_colours=system_colours)
        if "Mark" not in self.images:
            self.images["Mark"] = PhotoImage(master=self.root, data=data, format="png")
        else:
            self.images["Mark"].configure(data=data, format="png")

    def portrait(self, dip, step):
        from .portrait import portrait_png

        size = self.px(dip)
        key = ("portrait", size, step)
        if key not in self.images:
            self.images[key] = PhotoImage(master=self.root, data=portrait_png(size, step), format="png")
        return self.images[key]

    def draw_switch(self):
        p = self.colors
        px = self.px
        width, height = px(32), px(18)
        images = []
        for on in (False, True):
            image = self.rounded(f"switch-{on}", 9, p["accent"] if on else p["bg"],
                                 p.get("accent_outline", p["accent"]) if on else p["dim"], 1, size=(32, 18))
            radius = px(10) / 2
            knob = px(4) + radius
            self.disk(image, width - knob if on else knob, height / 2, radius,
                      p["on_accent" if on else "muted"])
            images.append(image)
        wake_images = []
        for choice, switch in enumerate(images):
            key = ("wake-indicator", choice)
            img = self.images.get(key)
            if img is None:
                img = self.images[key] = PhotoImage(master=self.root, width=width + px(8), height=height)
            img.blank()
            img.tk.call(img, "copy", switch)
            wake_images.append(img)
        focus = self.rounded("wake-focus", 6, p["bg"], p["focus"], 2)
        clear = self.rounded("wake-clear", 6, p["bg"], p["bg"], 1)
        clear.blank()
        if "Wake.indicator" not in self.style.element_names():
            self.style.element_create("Wake.indicator", "image", wake_images[0], ("selected", wake_images[1]), sticky="w")
            self.style.element_create("Wake.surface", "image", clear, ("focus", focus),
                                      border=px(6), padding=0, width=px(16), height=px(26), sticky="nswe")
            self.style.layout("Wake.TCheckbutton", [("Wake.surface", {"sticky": "nswe", "children": [
                ("Checkbutton.padding", {"sticky": "nswe", "children": [
                    ("Wake.indicator", {"side": "left"}),
                    ("Checkbutton.label", {"side": "left", "sticky": "w"})
                ]})
            ]})])
        self.style.configure("Wake.TCheckbutton", padding=(px(4), px(3), px(6), px(3)), background=p["bg"])
        self.style.map("Wake.TCheckbutton", background=[("active", p["bg"]), ("!active", p["bg"])])

    def icon(self, label, *, hover=False, size=None, ink=None, gap=None):
        if label not in CONTROL_GLYPHS and label != "Stop square" and (not self.icon_family or label not in GLYPHS):
            return None
        key = (label, hover, size, ink) if gap is None else (label, hover, size, ink, gap)
        if key not in self.icons:
            self.icons[key] = PhotoImage(master=self.root)
            self.draw_icon(key, self.icons[key])
        return self.icons[key]

    def alpha_icon(self, label, *, hover=False, size=None, ink=None, gap=None):
        self.icon(label, hover=hover, size=size, ink=ink, gap=gap)
        key = (label, hover, size, ink) if gap is None else (label, hover, size, ink, gap)
        return self.alpha_icons.get(key)

    def remember_alpha_icon(self, key, glyph, *, pad=True):
        radius = max(1, self.px(1))
        soft = shadow_image(glyph, "#080808" if self.mode == "dark" else "#FFFFFF", radius)
        self.alpha_icons[key] = soft if pad else soft.crop((radius, radius, soft.width-radius, soft.height-radius))

    def draw_icon(self, key, image):
        if len(key) == 5:
            label, hover, size_override, ink_override, gap_override = key
        else:
            label, hover, size_override, ink_override = key
            gap_override = None
        if label == "Stop square":
            size = self.px(12)
            ink = self.colors["recording_stop"]
            self.paint_round(image, size, size, self.px(2), ink, ink, 1)
            return
        logical, color = ICON_STYLES.get(label, (16, "dim"))
        logical, color = size_override or logical, ink_override or color
        size = self.px(logical)
        if label in CONTROL_GLYPHS:
            ink = self.colors["fg" if hover and color in ("dim", "muted") else color]
            # ttk's compound label places its text directly after the image.
            if gap_override is not None:
                gap = self.px(gap_override) if gap_override else 0
            else:
                gap = self.px(3) if label in ("Speaker", "Muted", "Skip") else 0
            data = glyph_png(label, size, ink)
            if self.glass_text_active():
                outlined = label in (
                    "Health", "Settings", "Threads", "Needs attention",
                    "Refresh", "New thread", "Questions", "Replay", "Dictate", "Send",
                    "Talk mic", "Speaker", "Muted", "Skip", "Close", "Back",
                    "More", "Stop", "Photo", "Copy", "Agents", "Search", "Older",
                    "Snoozed", "Approvals", "Swap", "Plus", "Minus",
                )
                glyph = glyph_image(label, size, ink)
                self.remember_alpha_icon(key, glyph, pad=outlined)
                if outlined:
                    mark = outline_image(glyph, edge_ink(self.mode), max(1, self.px(1)))
                    data, size = png(mark), mark.width
            image.configure(data=data, format="png", width=size+gap, height=size)
            return
        image.configure(width=size, height=size)
        image.blank()
        gdi, user = c.windll.gdi32, c.windll.user32
        ptr = c.c_void_p
        new_dc = _bind(gdi, "CreateCompatibleDC", w.HDC, w.HDC)
        create = _bind(gdi, "CreateDIBSection", w.HBITMAP, w.HDC, ptr, w.UINT, c.POINTER(ptr), w.HANDLE, w.DWORD)
        select = _bind(gdi, "SelectObject", ptr, w.HDC, ptr)
        remove = _bind(gdi, "DeleteObject", w.BOOL, ptr)
        delete_dc = _bind(gdi, "DeleteDC", w.BOOL, w.HDC)
        make_font = _bind(gdi, "CreateFontW", w.HFONT, *([c.c_int] * 5 + [w.DWORD] * 8), w.LPCWSTR)
        draw = _bind(user, "DrawTextW", c.c_int, w.HDC, w.LPCWSTR, c.c_int, c.POINTER(w.RECT), w.UINT)
        dc, bits = new_dc(None), ptr()
        header = c.create_string_buffer(struct.pack("<IiiHHIIiiII", 40, size, -size, 1, 32, 0, 0, 0, 0, 0, 0))
        bmp = create(dc, header, 0, c.byref(bits), None, 0)
        face = make_font(-size, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 4, 0, self.icon_family)
        old_bmp, old_face = select(dc, bmp), select(dc, face)
        try:
            _bind(gdi, "SetTextColor", w.DWORD, w.HDC, w.DWORD)(dc, 0xffffff)
            _bind(gdi, "SetBkMode", c.c_int, w.HDC, c.c_int)(dc, 1)
            draw(dc, GLYPHS[label], 1, c.byref(w.RECT(0, 0, size, size)), 0x25)
            pixels = c.string_at(bits, size * size * 4)
            ink = self.colors["fg" if hover and color == "dim" else color]
            if self.glass_text_active():
                from PIL import Image

                mask = Image.frombytes("RGB", (size, size), pixels, "raw", "BGRX").convert("L")
                glyph = Image.new("RGBA", mask.size, ink)
                glyph.putalpha(mask)
                self.remember_alpha_icon(key, glyph)
                glyph = outline_image(glyph, edge_ink(self.mode), max(1, self.px(1)))
                image.configure(data=png(glyph), format="png", width=glyph.width, height=glyph.height)
                return
            for y in range(size):
                for x in range(size):
                    if pixels[(y * size + x) * 4] > 76:
                        image.put(ink, (x, y))
        finally:
            select(dc, old_bmp)
            select(dc, old_face)
            remove(bmp)
            remove(face)
            delete_dc(dc)

    def frame(self, window, *, annotate=True):
        if self.defer:
            self.defer(self._frame, window, annotate)
        else:
            self._frame(window, annotate)

    def _frame(self, window, annotate):
        if not window.winfo_exists():
            return
        window.configure(background=self.colors["bg"])
        pending = [window]
        while pending:
            parent = pending.pop()
            pending.extend(parent.winfo_children())
            for widget, surface, text in getattr(parent, "palette_fields", ()):
                if text:
                    widget.configure(background=self.colors[surface], foreground=self.colors["fg"],
                                     selectbackground=self.colors["accent"], selectforeground=self.colors["on_accent"])
                else:
                    widget.configure(background=self.colors[surface])
        hwnd = _bind(c.windll.user32, "GetAncestor", w.HWND, w.HWND, w.UINT)
        handle = hwnd(window.winfo_id(), 2)
        if not handle:
            return
        if getattr(window, "fixed_dialog", False):
            self.fixed_caption(handle)
        attribute = _bind(c.windll.dwmapi, "DwmSetWindowAttribute", c.c_long,
                          w.HWND, w.DWORD, c.c_void_p, w.DWORD)
        dark = c.c_int(self.mode == "dark")
        attribute(handle, 20, c.byref(dark), c.sizeof(dark))
        panel = getattr(window, "is_tray_panel", False)
        border = self.colors["outer_line"]
        if panel:
            # Native backdrop behind the glass palette's surface; a flat, opaque panel otherwise.
            if self.backdrop.apply(window, self.mode, self.colors):
                border = None
        native = self.native_border(attribute, handle, border)
        if panel:
            window.panel_style = "Native.Panel.TFrame" if native else "Panel.TFrame"
            for content in window.winfo_children():
                if content.winfo_class() == "TFrame":
                    content.configure(style=window.panel_style)
        self.update_grounds(window)
        if annotate:
            self.annotate(window)

    @staticmethod
    def native_border(attribute, handle, color):
        corners = c.c_int(2)  # DWMWCP_ROUND
        if attribute(handle, 33, c.byref(corners), c.sizeof(corners)) < 0:
            return False
        border = w.DWORD(int.from_bytes(bytes.fromhex(color[1:]), "little") if color else 0xFFFFFFFE)
        return attribute(handle, 34, c.byref(border), c.sizeof(border)) >= 0

    @staticmethod
    def fixed_caption(handle):
        user = c.windll.user32
        get = _bind(user, "GetWindowLongW", c.c_long, w.HWND, c.c_int)
        style = get(handle, -16)
        buttons = 0x30000  # Minimise and maximise share one Windows caption group.
        if style & buttons:
            set_style = _bind(user, "SetWindowLongW", c.c_long, w.HWND, c.c_int, c.c_long)
            position = _bind(user, "SetWindowPos", w.BOOL, w.HWND, w.HWND,
                             c.c_int, c.c_int, c.c_int, c.c_int, w.UINT)
            set_style(handle, -16, style & ~buttons)
            position(handle, None, 0, 0, 0, 0, 0x0037)  # Apply the new non-client frame.

    def annotate(self, window):
        if self.defer:
            if window not in self.pending_annotations:
                self.pending_annotations.add(window)
                self.defer(self.annotate_pending, window)
        else:
            self._annotate_tree(window)

    def annotate_pending(self, window):
        self.pending_annotations.discard(window)
        self._annotate_tree(window)

    def _annotate_tree(self, window):
        if not window.winfo_exists():
            return
        if self.glass_text_active():
            pending = [window]
            while pending:
                widget = pending.pop()
                pending.extend(widget.winfo_children())
                if widget.winfo_class() in ("Label", "TLabel") and widget.winfo_toplevel() is self.root:
                    watch_label(self, widget)
                elif (widget.winfo_class() in ("TButton", "TCheckbutton", "TRadiobutton")
                      and widget.winfo_toplevel() is self.root):
                    watch_caption(self, widget)
        if self.accessibility is None:
            from .accessibility import Accessibility

            self.accessibility = Accessibility(defer=self.defer)
        self.accessibility.tree(window)

    def control_state(self, widget, state):
        if str(widget.cget("state")) != state:
            widget.configure(state=state)
            if update := getattr(widget, "queue_glass_art", None):
                update()
            if self.accessibility is not None and (hasattr(widget, "_accessible_properties") or widget.winfo_ismapped()):
                self.accessibility.annotate(widget)

    def clear_annotations(self, window):
        if self.accessibility is not None:
            self.accessibility.clear_tree(window)

    def close(self):
        if hasattr(self, "_glass_ink"):
            self._glass_ink.close()
        if self.accessibility is not None:
            self.accessibility.close()
        self.backdrop.close()
        for caches in self.scale_resources.values():
            for cache in caches:
                for image in cache.values():
                    # Tcl may still have widget references. Remove the native image here
                    # and prevent PhotoImage.__del__ from calling Tcl later on another thread.
                    if image.name:
                        image.tk.call("image", "delete", image.name)
                        image.name = None
                cache.clear()


class Dialog:
    """Shared page content and fixed actions, including confirmations."""

    def __init__(self, window, theme, title, *, scroll_height=None, fixed_height=False, before_menu=None):
        from tkinter import Canvas

        self.window, self.theme = window, theme
        self.before_menu = before_menu
        self.fixed_height = fixed_height
        self._layout_metrics = None
        self._resize_view = None
        self._resize = []
        if not theme.dialogs_styled:
            theme.style_dialogs()
        window.palette_fields = []
        self.px = theme.px
        self.colors = theme.colors
        self.host = getattr(window, "host", None)
        self.middle = None
        self.scroll_body = None
        self.reveal = lambda _event: None
        if self.host:
            from .panel import icon_button, render_header

            window.dialog = self
            if window.key == "mic":
                render_header(self.host.tray, window, self.host.tray.controller.panel_data())
            elif window.key != "notice":
                sheet = window.key == "confirm"
                header_inset = (16, 18, 16, 12) if sheet else (12, 11, 12, 11)
                header = ttk.Frame(window, padding=tuple(map(self.px, header_inset)),
                                   style="SheetHeading.TFrame" if sheet else "TFrame")
                window.header = header
                header.pack(fill="x")
                self._resize.append(lambda: header.configure(padding=tuple(map(self.px, header_inset))))
                if window.key != "confirm":
                    first_pair = window.key == "pairing" and self.host.tray.controller.backend is None
                    tray = self.host.tray
                    if not first_pair:
                        back = icon_button(tray, header, "Back", lambda: tray._escape(None))
                        back.bind("<ButtonPress-1>", lambda _event: before_menu(), add="+")
                        back.pack(side="left", padx=(0, self.px(8)))
                    close = icon_button(tray, header, "Close", tray.close_panel)
                    close.bind("<ButtonPress-1>", lambda _event: before_menu(), add="+")
                    close.pack(side="right", padx=(self.px(8), 0))
                    self.header_focus = back if not first_pair else close
                    self.host.tray.drag_header(header)
                heading = ttk.Label(header, text=title,
                                    style="Heading.TLabel" if window.key == "confirm" else "PageHeading.TLabel",
                                    wraplength=self.px(280) if window.key != "confirm" else self.px(362))
                heading.pack(side="left", fill="x", expand=True)
                self._resize.append(lambda: heading.configure(wraplength=self.px(362 if sheet else 280)))
                self.host.tray.drag_header(heading)
                if not sheet:
                    window.header_rule = theme.rule(window)
        else:
            ttk.Label(window, text=title, style="Heading.TLabel").pack(
                anchor="w", padx=self.px(16), pady=(self.px(16), self.px(12)))
        self.commands = ttk.Frame(window, style="Card.TFrame" if self.host and window.key != "confirm" else "TFrame")
        inset = {
            "notice": (16, 0), "mic": (16, 12), "confirm": (16, 0, 16, 4),
            "threads": (14, 10, 14, 8), "thread": (14, 10, 14, 10),
            "attention_threads": (14, 10, 14, 8), "snoozed_threads": (14, 10, 14, 8),
        }.get(getattr(window, "key", ""), (16, 14))
        padding = tuple(map(self.px, inset))
        self._resize.append(lambda: self.body.configure(padding=tuple(map(self.px, inset))))
        self.scroller = None
        if scroll_height:
            middle = self.middle = ttk.Frame(window)
            middle.pack(fill="both", expand=True)
            view = Canvas(middle, borderwidth=0, highlightthickness=0, takefocus=False,
                          background=self.colors["bg"], height=1)
            window.palette_fields.append((view, "bg", False))
            view.pack(side="left", fill="both", expand=True)
            scroll = ttk.Scrollbar(middle, orient="vertical", command=view.yview)
            self.body = ttk.Frame(view, padding=padding)
            inner = view.create_window(0, 0, window=self.body, anchor="nw")

            last_view = None

            def viewport(event):
                if self.body.winfo_width() != event.width:
                    view.itemconfigure(inner, width=event.width)
                if self.host:
                    self.host.tray.close_scrolled_picker(self)

            view.bind("<Configure>", viewport)

            def yscroll(first, last):
                nonlocal last_view
                scroll.set(first, last)
                position = (first, last)
                if self.host and last_view is not None and last_view != position:
                    self.host.tray.close_scrolled_picker(self)
                    if hasattr(self.theme, "_glass_ink"):
                        self.theme.glass_ink.queue()
                last_view = position
                needed = float(first) > 0 or float(last) < 1
                if needed and not scroll.winfo_manager():
                    scroll.pack(side="right", fill="y", before=view)
                elif not needed and scroll.winfo_manager():
                    scroll.pack_forget()

            view.configure(yscrollcommand=yscroll)

            if not self.fixed_height:
                def resize_view():
                    limit = scroll_height() if callable(scroll_height) else scroll_height
                    height = min(limit, self.body.winfo_reqheight())
                    if int(view.cget("height")) != height:
                        view.configure(height=height)

                self._resize_view = resize_view

            def layout(event):
                if not self.fixed_height:
                    resize_view()
                view.configure(scrollregion=(0, 0, event.width, event.height))
                if self.host and not self.fixed_height:
                    self.host.schedule()

            def reveal(event):
                if (not str(event.widget).startswith(str(self.body) + ".")
                        or event.widget.focus_displayof() is not event.widget or event.widget.winfo_height() <= 1):
                    return
                if held(event.widget):
                    # A click focused it under the pointer; scrolling now would move it before the release.
                    return
                y = event.widget.winfo_rooty() - self.body.winfo_rooty()
                if y < view.canvasy(0) or y + event.widget.winfo_height() > view.canvasy(view.winfo_height()):
                    view.yview_moveto(max(0, y) / max(1, self.body.winfo_height()))

            self.body.bind("<Configure>", layout)
            self.reveal = reveal
            self.scroller = view
            self.scroll_body = self.body
        else:
            self.body = ttk.Frame(window, padding=padding)
            self.body.pack(fill="both", expand=True)
            self.scroll_body = self.body

    def update_dimensions(self):
        metrics = (self.theme.dpi, self.width())
        if metrics != self._layout_metrics:
            self._layout_metrics = metrics
            for resize in self._resize:
                resize()
        if self._resize_view is not None:
            self._resize_view()

    def width(self):
        if self.host:
            # Clamp the design width to the panel's actual available width, so a
            # narrow or scaled panel wraps labels instead of overflowing.
            try:
                dip_w = self.host.tray.current_width_dip() if hasattr(self.host.tray, "current_width_dip") else 408
                return min(self.px(dip_w), self.host.tray.panel_limits()[0])
            except Exception:
                return self.px(408)
        return self.px(408) if not hasattr(self.window, "minsize") else self.window.minsize()[0]

    def text(self, value, *, style="TLabel", gap=0, parent=None):
        label = ttk.Label(parent or self.body, text=value, style=style, justify="left")

        def resize():
            if label.winfo_exists():
                label.configure(wraplength=max(self.px(180), self.width() - self.px(52)))
                if label.winfo_manager() == "pack":
                    label.pack_configure(pady=(0, self.px(gap) if gap else 0))

        label.pack(fill="x", anchor="w")
        resize()
        self._resize.append(resize)
        return label

    def boxed(self, value, *, style="Surface", inset=(12, 10), gap=10, glyph=None):
        box = ttk.Frame(self.body, style=style + ".TFrame", padding=tuple(map(self.px, inset)))
        box.pack(fill="x", pady=(0, self.px(gap)))
        width = self.width() - self.px(52 + 2 * inset[0])
        if glyph and (icon := self.theme.icon(glyph)) is not None:
            ttk.Label(box, image=icon, style=style + "Copy.TLabel").pack(side="left", padx=(0, self.px(8)))
            width -= icon.width() + self.px(8)
        ttk.Label(box, text=value, style=style + "Copy.TLabel", justify="left",
                  wraplength=max(self.px(120), width)).pack(side="left", fill="x", expand=True)

    def choice(self, *, variable, value=None, parent=None, **options):
        if not self.theme.forms_styled:
            self.theme.style_forms()
        kind = ttk.Checkbutton if value is None else ttk.Radiobutton
        if value is not None:
            options["value"] = value
        widget = kind(parent or self.body, variable=variable, style="Dialog.T" + kind.__name__, **options)

        def checked(*_):
            def announce():
                if widget.winfo_exists() and self.theme.accessibility is not None:
                    self.theme.accessibility.annotate(widget)

            self.theme.root.after_idle(announce)

        trace = variable.trace_add("write", checked)
        widget.bind("<Destroy>", lambda _event: variable.trace_remove("write", trace), add="+")
        return widget

    def combobox(self, parent=None, **options):
        if not self.theme.forms_styled:
            self.theme.style_forms()
        widget = ttk.Combobox(self.body if parent is None else parent, font=self.theme.dialog_field_font, **options)
        if self.host:
            def select(index):
                if widget.winfo_exists() and not widget.instate(["disabled"]):
                    widget.current(index)
                    widget.event_generate("<<ComboboxSelected>>")

            def show_options(active_label=None):
                if widget.winfo_exists() and not widget.instate(["disabled"]):
                    if not self.host.tray.passive:
                        widget.focus_set()
                    entries = [(label, lambda index=i: select(index))
                               for i, label in enumerate(widget.cget("values"))]
                    if entries and (active_label is None or active_label in widget.cget("values")):
                        self.host.tray.dropdown(widget, entries, active_label=active_label)

            def open_menu(_event):
                show_options()
                return "break"

            def scroll_page(event):
                # Tk's TCombobox class binding steps the value on every wheel notch. A wheel over
                # a picker scrolls its page instead; choices change only through the list.
                self.host.wheel(event)
                return "break"

            widget.show_options = show_options
            for event in ("<ButtonPress-1>", "<KeyPress-Down>", "<Alt-KeyPress-Down>",
                          "<KeyPress-space>", "<KeyPress-Return>", "<KeyPress-F4>"):
                widget.bind(event, open_menu)
            widget.bind("<MouseWheel>", scroll_page)
            for event in ("<Shift-MouseWheel>", "<Alt-MouseWheel>", "<TouchpadScroll>"):
                try:
                    widget.bind(event, lambda _event: "break")
                except TclError:  # Tk 8.6 has no TouchpadScroll event.
                    pass
            widget.bind("<Destroy>", lambda _event: self.host.tray.close_dropdown(field=widget), add="+")
            return widget

        def style_list():
            if self.before_menu is not None:
                self.before_menu()
            colors = self.theme.colors
            popup = widget.tk.call("ttk::combobox::PopdownWindow", str(widget))
            widget.tk.call(popup + ".f.l", "configure", "-background", colors["bg"],
                           "-foreground", colors["fg"], "-selectbackground", colors["accent"],
                           "-selectforeground", colors["on_accent"], "-highlightthickness", 0,
                           "-borderwidth", 0, "-font", self.theme.dialog_field_font)

        widget.configure(postcommand=style_list)
        return widget

    def inline_button(self, command):
        return ttk.Button(self.body, style="Quiet.TButton", command=command)

    def reading_surface(self, value, *, lines=8, style="Surface.TFrame", glyph=None, inset=(12, 12)):
        from tkinter import Text

        px, p = self.px, self.colors
        area = ttk.Frame(self.body, padding=tuple(round(n * self.theme.dpi / 96) for n in inset), style=style)
        area.pack(fill="both", expand=True)
        width = max(px(140), self.width() - px(52 + 2 * inset[0]))
        if glyph and (icon := self.theme.icon(glyph)) is not None:
            ttk.Label(area, image=icon, style="SurfaceCopy.TLabel").pack(side="left", anchor="n",
                                                                      padx=(0, px(8)))
            width -= icon.width() + px(8)
        estimated = sum(max(1, (self.theme.body_font.measure(line) + width - 1) // width)
                        for line in value.split("\n"))
        read = Text(area, height=min(lines, estimated + int(estimated > 1)), width=1, wrap="word",
                    font=self.theme.body_font, relief="flat", borderwidth=0, highlightthickness=0, padx=0, pady=0,
                    background=p["card"] if style == "Surface.TFrame" else p["bg"], foreground=p["fg"],
                    selectbackground=p["accent"], selectforeground=p["on_accent"], takefocus=True)
        read.insert("1.0", value)
        read.configure(state="disabled")
        read.accessible_name = value
        self.window.palette_fields.append((read, "card" if style == "Surface.TFrame" else "bg", True))


        def tab(event):
            if self.host and self.host.sheet is self.window:
                return self.host.tab(event)
            next_control = read.tk_focusPrev() if event.state & 1 else read.tk_focusNext()
            if next_control is not None:
                next_control.focus_set()
            return "break"

        read.bind("<Tab>", tab)
        read.pack(side="left", fill="both", expand=True)
        if estimated >= lines:
            bar = ttk.Scrollbar(area, orient="vertical", command=read.yview,
                                style="Card.Vertical.TScrollbar" if style == "Surface.TFrame" else "Vertical.TScrollbar")
            read.configure(yscrollcommand=bar.set)
            bar.pack(side="right", fill="y", before=read)
        return read

    def actions(self, *items, primary=None, primary_style="Primary.Dialog.TButton", inline=False):
        parent = ttk.Frame(self.body, padding=(0, self.px(8))) if inline else self.commands
        page_actions = self.host and self.window.key != "confirm" and not inline
        if not inline:
            if page_actions:
                self.theme.rule(parent)
            parent = ttk.Frame(parent, style="Card.TFrame" if page_actions else "TFrame",
                               padding=(self.px(16), self.px(10), self.px(16), self.px(10)))
            parent.pack(fill="x")
        prefix = "Bar." if page_actions else ""
        controls = {item: ttk.Button(parent, text=item, command=callback,
                                     style=prefix + (primary_style if item == primary else "Dialog.TButton"))
                    for item, callback in items}
        rows = []
        visible_labels = tuple(controls)

        def layout(*visible):
            nonlocal visible_labels
            visible_labels = visible
            for control in controls.values():
                control.pack_forget()
            for row in rows:
                row.destroy()
            rows.clear()
            available = self.width()
            if self.host:
                available = min(available, self.host.tray.panel_limits()[0])
            available -= self.px(34)
            groups = [[]]
            remaining = available
            order = visible if inline else reversed(visible)
            for label in order:
                control = controls[label]
                gap = self.px(8) if groups[-1] else 0
                if groups[-1] and control.winfo_reqwidth() + gap > remaining:
                    groups.append([])
                    remaining, gap = available, 0
                groups[-1].append((control, gap))
                remaining -= control.winfo_reqwidth() + gap
            for group in groups if inline else reversed(groups):
                row = ttk.Frame(parent, style="Card.TFrame" if page_actions else "TFrame")
                row.pack(fill="x", pady=(self.px(8) if rows else 0, 0))
                rows.append(row)
                for control, gap in group:
                    control.pack(in_=row, side="left" if inline else "right",
                                 padx=(gap, 0) if inline else (0, gap))
                    control.lift()

        def resize_actions():
            if parent.winfo_exists():
                inset = (0, self.px(8)) if inline else (self.px(16), self.px(10), self.px(16), self.px(10))
                parent.configure(padding=inset)
                layout(*visible_labels)

        self._resize.append(resize_actions)
        self.layout_actions = layout
        for control in controls.values():
            if self.host and self.window.key == "echo" and control.cget("text") == "Cancel":
                control.bind("<ButtonPress-1>", lambda _event: self.before_menu(), add="+")
            def invoke(_event, control=control):
                control.invoke()
                return "break"

            control.bind("<Return>", invoke)
        layout(*controls)
        options = {} if inline else {"side": "bottom"}
        if not inline and (self.middle or self.body) is not None:
            options["before"] = self.middle or self.body
        (parent if inline else self.commands).pack(fill="x", **options)
        if self.host:
            self.host.schedule()
        return controls
