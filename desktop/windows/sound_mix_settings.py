"""Settings > Sound mix: Bella's volume, the background level while she speaks, and muffle.

The sliders change nothing until Save, like the backdrop opacity. Preview plays the same short
line over a made-up music bed with the values on screen, on the physical output Bella uses (not
through the cable, so nothing is filtered or lowered twice), and moving a slider while it plays
restarts it with the new values. It stops for real speech, a route change or a lost device. Save writes sound_mix.FILE next to the speaker, which the
speaker and bgfx follow without a restart. The section only edits a speaker on this PC; the
three numbers are the whole contract if a hub route carries them later.
"""
from pathlib import Path
from tkinter import ttk

import audio_route
import sound_mix

from .opacity_slider import OpacitySlider

PREVIEW_ID = "sound-mix"
RESTART_MS = 300


def voice_text(value):
    return "100% (default)" if value >= 100 else f"{value}%"


def background_text(value):
    return "Silent" if value <= 0 else "Unchanged" if value >= 100 else f"{value}% of normal"


def muffle_text(value):
    return "Off" if value <= 0 else f"{value}%"


def sample_note(root, config):
    """The preview line is stock Kokoro af_bella. Say so when Bella speaks in another voice."""
    engine = str(config.get("engine") or "pocket").lower()
    if engine == "pocket" and (Path(root) / str(config.get("pocket_voice") or "voices/bella.safetensors")).is_file():
        return "The sample is stock Kokoro Bella, not your Pocket voice. The levels carry over."
    voice = str(config.get("voice") or "af_bella")
    if voice != "af_bella":
        return f"The sample is stock Kokoro Bella, not {voice}. The levels carry over."
    return None


class SoundMix:
    def __init__(self, app, dialog, root):
        import tkinter as tk

        self.app, self.dialog, self.root = app, dialog, root
        self.window, body, px = dialog.window, dialog.body, dialog.px
        self.config = sound_mix.read_config(root)
        self.filtered = sound_mix.filter_available(root, self.config)
        live = self.filter_live()
        self.saved = sound_mix.load(root, self.config, live if self.filtered else None)
        self.error = None
        self.restart_job = None
        self.vars = {key: tk.IntVar(master=self.window, value=value)
                     for key, value in self.saved.as_dict().items()}
        before = sound_mix.legacy(self.config, live if self.filtered else None)   # where this PC started
        rows = [("voice_volume", "Bella volume", voice_text, 100, sound_mix.VOICE_MIN),
                ("background_level", "Background while speaking", background_text, before.background_level, 0)]
        if self.filtered:
            rows.append(("muffle", "Muffle", muffle_text, before.muffle, 0))
        self.sliders, self.amounts = {}, {}
        for key, label, text, default, low in rows:
            heading = ttk.Frame(body)
            heading.pack(fill="x", pady=(px(6), px(2)))
            ttk.Label(heading, text=label).pack(side="left")
            amount = ttk.Label(heading, text=text(self.vars[key].get()), style="Muted.TLabel")
            amount.pack(side="right")
            slider = OpacitySlider(body, dialog.theme, self.vars[key], name=label, text=text,
                                   default=default, low=low)
            slider.canvas.pack(fill="x")
            self.sliders[key], self.amounts[key] = slider, (amount, text)
        # Live Sound mix EQ (hearwire.com "Make it yours"): music bars duck under Bella and the lime
        # low-pass line follows Background while speaking and Muffle as the sliders move.
        from .hero import MixEQ

        theme = dialog.theme
        self.eq_readout = ttk.Label(body, style="Muted.TLabel")

        def readout(text):
            if self.eq_readout.winfo_exists():
                self.eq_readout.configure(text=text)
            if getattr(self, "eq", None) is not None:
                self.eq.canvas.accessible_value = text

        self.eq = MixEQ(body, theme.hero_colors,
                        level=lambda: self.vars["background_level"].get(),
                        muffle=lambda: self.vars["muffle"].get() if self.filter_live() and "muffle" in self.vars else 0,
                        width=px(300), height=px(72), font=theme.mono_font(10), on_readout=readout,
                        motion=lambda: not getattr(theme, "low_resource", False) and theme.mode != "contrast")
        self.eq.canvas.accessible_name = "Sound mix preview"
        self.eq.canvas.pack(fill="x", pady=(px(8), px(2)))
        self.eq_readout.configure(text=self.eq.readout)
        self.eq.canvas.accessible_value = self.eq.readout
        self.eq_readout.pack(anchor="w", pady=(0, px(4)))
        if not self.filtered:
            dialog.text("Muffle needs the background filter, which is off on this PC. "
                        "Volume and level still apply.", style="Muted.TLabel", gap=4)
        elif not live:
            dialog.text("The background filter isn't running now, so Bella lowers other apps instead. "
                        "Muffle applies when it's back.", style="Muted.TLabel", gap=4)
        note = sample_note(root, self.config)
        if note:
            dialog.text(note, style="Muted.TLabel", gap=4)
        row = ttk.Frame(body)
        row.pack(fill="x", pady=(px(8), 0))
        self.button = ttk.Button(row, style="Dialog.TButton", command=self.toggle)
        self.button.pack(side="left")
        reset = ttk.Button(row, text="Reset", style="Quiet.TButton", command=self.reset)
        reset.accessible_name = "Reset the sound mix to this PC's original levels"
        reset.pack(side="left", padx=(px(8), 0))
        for button in (self.button, reset):              # Enter works like Space, as on the voice Play buttons
            button.bind("<Return>", lambda _event, button=button: button.invoke())
        self.route = ttk.Label(body, style="Muted.TLabel", wraplength=dialog.px(300),
                               text="Plays where Bella speaks, not through the background filter.")
        self.route.pack(fill="x", pady=(px(4), 0))
        self.problem = ttk.Label(body, style="Error.TLabel", wraplength=dialog.px(300))
        self.traces = [(var, var.trace_add("write", lambda *_, key=key: self.changed(key)))
                       for key, var in self.vars.items()]
        row.bind("<Destroy>", self.destroyed, add="+")
        self.preview_changed()

    # ------------------------------------------------------------------ values

    def mix(self):
        values = {key: var.get() for key, var in self.vars.items()}
        return sound_mix.parse(values, sound_mix.Mix())

    def pending(self):
        return self.mix().as_dict() != self.saved.as_dict()

    def save(self):
        """Write the mix if it changed. OSError propagates so Settings can say so and stay open."""
        if self.pending():
            self.saved = sound_mix.save(self.root, self.mix())
        return self.saved

    def reset(self):
        defaults = sound_mix.legacy(self.config)
        for key, value in dict(defaults.as_dict(), voice_volume=100).items():
            self.vars[key].set(value)

    def changed(self, key):
        amount, text = self.amounts.get(key, (None, None))
        if amount is not None and amount.winfo_exists():
            amount.configure(text=text(self.vars[key].get()))
        eq = getattr(self, "eq", None)
        if eq is not None and eq.canvas.winfo_exists():
            eq.settle()
        if self.app.preview_id == PREVIEW_ID:
            if self.restart_job is not None:
                self.window.after_cancel(self.restart_job)
            self.restart_job = self.window.after(RESTART_MS, self.restart)
        paint = getattr(getattr(self.window, "voice", None), "paint_save", None)
        if paint is not None:
            paint()

    # ------------------------------------------------------------------ preview

    def alive(self):
        return self.app.windows.get("settings") is self.window and self.button.winfo_exists()

    def toggle(self):
        if self.app.preview_id == PREVIEW_ID:
            self.app.stop_preview()
        else:
            self.play()

    def restart(self):
        self.restart_job = None
        if self.alive() and self.app.preview_id == PREVIEW_ID:
            self.play()

    def filter_live(self):
        """Whether muffle applies now (built-in win_tap runs on-demand; legacy bgfx uses a daemon)."""
        if not self.filtered:
            return False
        if sound_mix.win_tap_available(self.config):
            return True
        return audio_route.live(self.root)

    def play(self):
        from . import mix_route
        from .mix_preview import SR, render

        self.show_problem(None)
        mix, filtered, config, root = self.mix(), self.filter_live(), dict(self.config), self.root

        def play(stop, may_refresh, on_route):
            samples = render(mix, filtered=filtered, config=config)[0]
            mix_route.play(samples, SR, root, stop, may_refresh=may_refresh, on_route=on_route)

        self.app.preview_mix(self, play)

    def preview_changed(self):
        if not self.button.winfo_exists():
            return
        active = self.app.preview_id == PREVIEW_ID
        self.button.configure(text="Stop preview" if active else "Preview mix")
        self.button.accessible_name = "Stop the sound mix preview" if active else "Preview the sound mix"

    def route_shown(self, route):
        if self.route.winfo_exists():
            self.route.configure(text=route.describe(),
                                 style="Muted.TLabel" if route.honored else "Error.TLabel")

    def preview_failed(self, exc):
        from .mix_route import PreviewStopped

        if isinstance(exc, PreviewStopped):
            self.show_problem(str(exc), quiet=exc.quiet)
        else:
            self.show_problem("Windows could not play this preview.")

    def show_problem(self, message, quiet=False):
        if not self.problem.winfo_exists():
            return
        if message:
            self.problem.configure(text=message, style="Muted.TLabel" if quiet else "Error.TLabel")
            self.problem.pack(fill="x", pady=(self.dialog.px(4), 0))
        else:
            self.problem.pack_forget()

    def destroyed(self, _event):
        if self.restart_job is not None:
            try:
                self.window.after_cancel(self.restart_job)
            except Exception:
                pass
            self.restart_job = None
        for var, trace in self.traces:
            try:
                var.trace_remove("write", trace)
            except Exception:
                pass
        self.traces = []
        if self.app.preview_id == PREVIEW_ID:
            self.app.stop_preview()
