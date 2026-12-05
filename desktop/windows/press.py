"""One press, one action, for every ttk button, check and radio control in the tray.

Over the frosted glass, Windows does not hit-test colour-keyed pixels, so a click
there reaches Tk through the backdrop's input catcher. Tk takes the mouse capture
on the press and then asks Windows which window lies under the pointer for every
later pointer message. Over glass that is the catcher, which is not a Tk window,
so Tk reports that the pointer left the control. The control drops its pressed
state and the release does nothing: the first click is lost.

`keep_presses` makes the release follow the control's geometry instead: a press
that began on an enabled control and is released inside its bounds invokes it
exactly once, as a native button would. A release outside still cancels.

`pressed_control` and `after_press` let a page that rebuilds its widgets wait
for the release, so a repaint never destroys the control under a press.
"""

PRESS_POLL_MS = 40
# A Talk press held at least this long is a hold: release stops and opens review.
# Anything shorter is a tap that leaves the microphone listening (Mac Build 40 parity:
# 0.4 s caught relaxed taps and stopped them on release).
HOLD_AFTER_S = 0.55
HOLD_AFTER_MS = round(HOLD_AFTER_S * 1000)
_CLASSES = ("TButton", "TCheckbutton", "TRadiobutton")
_PRESS = """
namespace eval ::hearwire::press { variable start "" }
proc ::hearwire::press::inside {w x y} {
    expr {[winfo exists $w] && $x >= 0 && $y >= 0 && $x < [winfo width $w] && $y < [winfo height $w]}
}
proc ::hearwire::press::begin {w} {
    variable start
    set start [expr {[$w instate disabled] ? "" : $w}]
}
proc ::hearwire::press::leave {w x y} {
    variable start
    # A pointer still inside the control only left Tk's view of it, onto the glass catcher.
    expr {$start eq $w && [inside $w $x $y]}
}
proc ::hearwire::press::finish {w x y} {
    variable start
    set began $start
    set start ""
    if {$began eq $w && ![$w instate disabled] && [inside $w $x $y]} {
        $w state pressed
    } else {
        $w state !pressed
    }
}
"""


def keep_presses(root):
    """Install the release guard once per Tcl interpreter; class bindings are shared by every window."""
    tk = root.tk
    if tk.call("info", "commands", "::hearwire::press::finish"):
        return
    tk.eval(_PRESS)
    for name in _CLASSES:
        press = root.bind_class(name, "<Button-1>")
        leave = root.bind_class(name, "<B1-Leave>")
        release = root.bind_class(name, "<ButtonRelease-1>")
        if not (press and leave and release):
            continue  # Tk loads ttk with the interpreter; never replace bindings that are not there.
        root.bind_class(name, "<Button-1>", "::hearwire::press::begin %W\n" + press)
        root.bind_class(name, "<B1-Leave>", "if {![::hearwire::press::leave %W %x %y]} {" + leave + "}")
        root.bind_class(name, "<ButtonRelease-1>", "::hearwire::press::finish %W %x %y\n" + release)


def held(widget):
    """True while the pointer press that began on `widget` is still down."""
    try:
        return bool(widget.tk.call("info", "exists", "::hearwire::press::start")) and str(
            widget.tk.globalgetvar("::hearwire::press::start")) == str(widget)
    except Exception:
        return False


def pressed_control(parent):
    """The enabled ttk control inside `parent` that is held down right now, or None."""
    if parent is None or not parent.winfo_exists():
        return None
    queue = [parent]
    while queue:
        widget = queue.pop()
        instate = getattr(widget, "instate", None)
        if instate is not None and widget is not parent:
            try:
                if instate(["pressed"]):
                    return widget
            except Exception:  # Not a ttk widget after all.
                pass
        queue.extend(widget.winfo_children())
    return None


def after_press(parent, callback, timers):
    """Run `callback` once no control in `parent` is held; True when it had to wait.

    `timers` is a dict the caller owns, so repeated requests share one wait.
    """
    if pressed_control(parent) is None:
        return False
    if timers.get(parent) is None:
        def check():
            timers[parent] = None
            if not parent.winfo_exists():
                return
            if pressed_control(parent) is not None:
                timers[parent] = parent.after(PRESS_POLL_MS, check)
            else:
                callback()

        timers[parent] = parent.after(PRESS_POLL_MS, check)
    return True
