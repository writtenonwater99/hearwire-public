"""The Settings sliders (backdrop opacity, the sound mix): a drawn, keyboard-operable control."""
import tkinter as tk

from .backdrop import OPACITY_DEFAULT, OPACITY_STEP, opacity_value

PAGE = 25  # Page Up and Page Down move a quarter of the range.


def opacity_text(value):
    value = opacity_value(value)
    return f"{value}% (default)" if value == OPACITY_DEFAULT else f"{value}%"


class OpacitySlider:
    """A drawn slider with a Tk IntVar holding the value.
    `default` is marked on the track; `text` voices the value for screen readers."""

    def __init__(self, parent, theme, variable, *, name="Backdrop opacity", text=opacity_text,
                 default=OPACITY_DEFAULT, low=0, high=100, step=OPACITY_STEP, track=None):
        self.theme, self.variable = theme, variable
        self.text, self.default = text, default
        self.low, self.high, self.step, self.track = low, high, step, track
        px = theme.px
        self.canvas = canvas = tk.Canvas(parent, height=px(32), highlightthickness=0, borderwidth=0,
                                         takefocus=1, background=theme.colors["bg"], cursor="hand2")
        canvas.accessible_kind = "Slider"
        canvas.accessible_name = name
        canvas.accessible_value = text(variable.get())
        for sequence, change in (("<Left>", -step), ("<Down>", -step),
                                 ("<Right>", step), ("<Up>", step),
                                 ("<Next>", -PAGE), ("<Prior>", PAGE)):
            canvas.bind(sequence, lambda _event, change=change: self.nudge(change))
        canvas.bind("<Home>", lambda _event: self.set(self.low))
        canvas.bind("<End>", lambda _event: self.set(self.high))
        canvas.bind("<ButtonPress-1>", self.press)
        canvas.bind("<B1-Motion>", self.drag)
        for sequence in ("<Configure>", "<FocusIn>", "<FocusOut>"):
            canvas.bind(sequence, lambda _event: self.draw(), add="+")
        self.trace = variable.trace_add("write", lambda *_: self.changed())
        canvas.bind("<Destroy>", lambda event: self.destroyed(event), add="+")

    def destroyed(self, event):
        if event.widget is self.canvas and self.trace is not None:
            self.variable.trace_remove("write", self.trace)
            self.trace = None

    def value(self):
        return max(self.low, min(self.high, opacity_value(self.variable.get())))

    def set(self, value):
        value = max(self.low, min(self.high, self.step * round(value / self.step)))
        if value != self.value():
            self.variable.set(value)
        return "break"

    def nudge(self, change):
        return self.set(self.value() + change)

    def geometry(self):
        width, radius = self.canvas.winfo_width(), self.theme.px(9)
        left = radius + self.theme.px(4)
        return left, max(left + 1, width - left), self.canvas.winfo_height() / 2, radius

    def at(self, x):
        left, right, _middle, _radius = self.geometry()
        start = self.low if self.track is not None else 0
        return start + (self.high - start) * (x - left) / (right - left)

    def press(self, event):
        self.canvas.focus_set()
        return self.set(self.at(event.x))

    def drag(self, event):
        return self.set(self.at(event.x))

    def changed(self):
        self.canvas.accessible_value = self.text(self.value())
        self.draw()
        accessibility = self.theme.accessibility
        if accessibility is not None and self.canvas.winfo_exists():
            accessibility.annotate(self.canvas)

    def draw(self):
        canvas, p, px = self.canvas, self.theme.colors, self.theme.px
        if not canvas.winfo_exists():
            return
        canvas.delete("all")
        canvas.configure(background=p["bg"])
        left, right, middle, radius = self.geometry()
        start = self.low if self.track is not None else 0
        x = left + (right - left) * (self.value() - start) / (self.high - start)
        weight = px(4)
        canvas.create_line(left, middle, right, middle, fill=p["control_line"], width=weight, capstyle="round")
        if self.track is not None and not self.theme.contrast:
            colours = self.track()
            segment = (right - left) / len(colours)
            for index, colour in enumerate(colours):
                start = left + index * segment
                canvas.create_line(start, middle, start + segment + .5, middle, fill=colour, width=weight)
        elif x > left:
            canvas.create_line(left, middle, x, middle, fill=p["accent"], width=weight, capstyle="round")
        if self.default is not None:
            mark = left + (right - left) * (self.default - start) / (self.high - start)
            canvas.create_line(mark, middle - px(7), mark, middle + px(7), fill=p["dim"], width=px(1))
        canvas.create_oval(x - radius, middle - radius, x + radius, middle + radius,
                           fill=p["card"], outline=p.get("accent_outline", p["accent"]), width=px(2))
        if canvas.focus_displayof() is canvas:
            ring = radius + px(4)
            canvas.create_oval(x - ring, middle - ring, x + ring, middle + ring, outline=p["focus"], width=px(2))
