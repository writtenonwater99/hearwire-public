"""Tk pages for the recent-thread list, a thread's history and its composer.

All decision logic — labels, search, per-thread drafts, visible destination and
receipt-scoped sends — lives in ``.threads`` and ``.thread_presenter`` and is
covered by the GUI-free test suite. This module renders and dispatches: the
composer and the reply-refresh loop hand every decision to the presenters and
bind their own buttons, edit events and timers to those callbacks. Blocking I/O
runs on the app's background executors through ``controller.submit``, whose late
callbacks are already guarded against a pairing change; each page adds its own
destination and view-lifetime guard.
"""
from tkinter import ttk

from . import thread_presenter, threads
from .backend import BackendError, RemoteBackend, ScopeError, THREAD_HISTORY_LIMIT


def _alive(controller, key, dialog):
    try:
        return controller.windows.get(key) is dialog.window and dialog.window.winfo_exists()
    except Exception:
        return False


def _has_real_theme(dialog):
    theme = getattr(dialog, "theme", None)
    return theme is not None and isinstance(getattr(theme, "colors", None), dict)


def _return_invokes(button):
    """Make one button activate on Enter, matching the dialog action bar."""
    def invoke(_event):
        button.invoke()
        return "break"

    button.bind("<Return>", invoke)
    return button


def _trim_px(text, max_px, face, *, keep_tail=""):
    """Trim ``text`` to an exact pixel budget using ``face.measure``."""
    if not text or max_px <= 0:
        return ""
    if face.measure(text) <= max_px:
        return text
    if keep_tail:
        if face.measure("…" + keep_tail) > max_px:
            if face.measure(keep_tail) <= max_px:
                return keep_tail
            return _trim_px(keep_tail, max_px, face)
        low, high = 0, max(0, len(text) - len(keep_tail))
        while low + 1 < high:
            mid = (low + high) // 2
            if face.measure(text[:mid].rstrip() + "…" + keep_tail) <= max_px:
                low = mid
            else:
                high = mid
        prefix = text[:low].rstrip()
        return (prefix + "…" + keep_tail) if prefix else ("…" + keep_tail)
    low, high = 0, len(text)
    while low + 1 < high:
        mid = (low + high) // 2
        if face.measure(text[:mid].rstrip() + "…") <= max_px:
            low = mid
        else:
            high = mid
    prefix = text[:low].rstrip()
    return (prefix + "…") if prefix else "…"


def _pill_font(theme):
    """One cached 11-dip semibold font per DPI on ``theme`` for card pills."""
    from tkinter import font

    cached = getattr(theme, "_thread_pill_font", None)
    if cached is not None and getattr(theme, "_thread_pill_font_dpi", None) == theme.dpi:
        return cached
    family, size, weight = theme.text_font(11, strong=True)
    face = font.Font(theme.root, family=family, size=size, weight=weight)  # Exact px; see Theme.pixel_font.
    theme._thread_pill_font = face
    theme._thread_pill_font_dpi = theme.dpi
    return face


def _apply_icon(dialog, control, glyph, *, icon_only=False, size=None, ink=None,
                gap=5, tooltip_text=None, on_glass=False):
    """Attach a vector control glyph to a button while keeping ``cget('text')`` intact."""
    if not _has_real_theme(dialog):
        return False
    theme = dialog.theme
    icon_gap = 0 if icon_only else gap
    icon = theme.icon(glyph, size=size, ink=ink, gap=icon_gap)
    if icon is None:
        return False
    disabled = theme.icon(glyph, size=size, ink="disabled_ink", gap=icon_gap)
    if icon_only:
        hover = theme.icon(glyph, hover=True, size=size, ink=ink, gap=0)

        def native():
            control.configure(image=(icon, "disabled", disabled, "active", hover), compound="image")

        native()
        if on_glass:
            from .glass_ink import watch_control_art

            def alpha():
                if control.instate(["disabled"]):
                    return theme.alpha_icon(glyph, size=size, ink="disabled_ink", gap=0)
                return theme.alpha_icon(glyph, hover=control.instate(["active"]), size=size, ink=ink, gap=0)

            watch_control_art(theme, control, alpha, native)
        if dialog.host is not None:
            dialog.host.tray.tooltip(control, tooltip_text or control.cget("text"))
    else:
        control.configure(image=(icon, "disabled", disabled), compound="left")
    return True


def _entry_hint(dialog, entry, var, placeholder):
    """Non-intrusive placeholder overlay inside a ``ttk.Entry`` without mutating ``var``."""
    if not _has_real_theme(dialog):
        return None
    from tkinter import Label

    theme = dialog.theme

    def ground():
        return theme.colors["card" if theme.glass_text_active() else "bg"]

    hint = Label(entry, text=placeholder, font=theme.dialog_field_font,
                 foreground=theme.colors["dim"], background=ground(),
                 bd=0, padx=0, pady=0, cursor="xterm")

    def sync(*_args):
        try:
            if not entry.winfo_exists():
                return
            if var.get():
                hint.place_forget()
            else:
                hint.configure(foreground=theme.colors["dim"], background=ground())
                hint.place(x=dialog.px(11), rely=0.5, anchor="w")
        except Exception:
            pass

    hint.bind("<ButtonPress-1>", lambda _event: (entry.focus_set(), "break")[1])
    trace = var.trace_add("write", sync)
    entry.bind("<Destroy>", lambda _event: var.trace_remove("write", trace), add="+")
    entry.bind("<<ThemeChanged>>", sync, add="+")
    sync()
    return hint


def scrollable_list(dialog, parent):
    """Create an elastic inner scrollable Canvas list inside a fixed-height page.

    Registers ``dialog.scroller``, ``dialog.scroll_body`` and ``dialog.reveal`` so
    docked filter controls outside the list stay independent of list scrolling.
    """
    from tkinter import Canvas
    from .press import held

    theme = dialog.theme
    host = ttk.Frame(parent)
    host.pack(fill="both", expand=True)
    view = Canvas(host, borderwidth=0, highlightthickness=0, takefocus=False,
                  background=theme.colors["bg"], height=1)
    dialog.window.palette_fields.append((view, "bg", False))
    view.pack(side="left", fill="both", expand=True)
    scroll = ttk.Scrollbar(host, orient="vertical", command=view.yview)
    inner = ttk.Frame(view)
    inner_id = view.create_window(0, 0, window=inner, anchor="nw")
    last_view = None

    def viewport(event):
        if inner.winfo_width() != event.width:
            view.itemconfigure(inner_id, width=event.width)
        if dialog.host:
            dialog.host.tray.close_scrolled_picker(dialog)

    def layout(event):
        view.configure(scrollregion=(0, 0, event.width, event.height))

    def yscroll(first, last):
        nonlocal last_view
        scroll.set(first, last)
        position = (first, last)
        if dialog.host and last_view is not None and last_view != position:
            dialog.host.tray.close_scrolled_picker(dialog)
            if hasattr(theme, "_glass_ink"):
                theme.glass_ink.queue()
        last_view = position
        needed = float(first) > 0 or float(last) < 1
        if needed and not scroll.winfo_manager():
            scroll.pack(side="right", fill="y", before=view)
        elif not needed and scroll.winfo_manager():
            scroll.pack_forget()

    def reveal(event):
        if (not str(event.widget).startswith(str(inner) + ".")
                or event.widget.focus_displayof() is not event.widget
                or event.widget.winfo_height() <= 1):
            return
        if held(event.widget) or (hasattr(event.widget, "instate") and event.widget.instate(["pressed"])):
            return
        y = event.widget.winfo_rooty() - inner.winfo_rooty()
        if y < view.canvasy(0) or y + event.widget.winfo_height() > view.canvasy(view.winfo_height()):
            view.yview_moveto(max(0, y) / max(1, inner.winfo_height()))

    view.configure(yscrollcommand=yscroll)
    view.bind("<Configure>", viewport)
    inner.bind("<Configure>", layout)
    dialog.scroller = view
    dialog.scroll_body = inner
    dialog.reveal = reveal
    return host, view, inner


def thread_card(dialog, parent, command):
    """A left-aligned, scannable thread card backed by a real ``ttk.Button``.

    Preserves ``winfo_class() == 'TButton'``, ``.invoke()``, ``.cget('text')``,
    ``.accessible_name``, keyboard traversal (Tab / Return / Space + focus ring),
    High Contrast borders, and glass-safe opaque card surfaces.
    """
    from tkinter import Canvas, PhotoImage
    from .backdrop import is_glass
    from .panel import rounded_box
    from .theme import DARK, LIGHT

    theme = dialog.theme
    control = ttk.Button(parent, style="ThreadCard.TButton", command=command, cursor="hand2")
    art = Canvas(control, bd=0, highlightthickness=0, takefocus=False,
                 background=theme.colors["bg"], cursor="hand2")
    art.place(x=0, y=0, relwidth=1.0, relheight=1.0)
    state = {"row": {}, "badge": "", "show_age": True}
    mouse_pressed = False
    key_pressed = None

    def sync_height():
        px = theme.px
        title_h = theme.title_font.metrics("linespace")
        sub_h = theme.meta_font.metrics("linespace")
        height = max(px(56), title_h + sub_h + px(22))
        key = ("thread-card-height", height)
        if key not in theme.images:
            theme.images[key] = PhotoImage(master=theme.root, width=1, height=height)
        if str(control.cget("image")) != str(theme.images[key]):
            control.configure(image=theme.images[key], compound="image")
        return title_h, sub_h

    def pill_colors(badge):
        colors = theme.colors
        if theme.contrast:
            return colors["bg"], colors["fg"], colors["fg"]
        if badge in ("Needs reply", "New reply"):
            if theme.mode == "dark":
                return "#2E2414", "#5A4420", colors["need_fg"]
            return "#FDF2DC", "#E4C892", colors["need_fg"]
        if badge == "In progress":
            return colors["work_bg"], colors["notice_line"], colors["work_fg"]
        return colors["border"], colors["control_line"], colors["muted"]

    def paint(*_):
        if not art.winfo_exists():
            return
        title_h, sub_h = sync_height()
        width, height = art.winfo_width(), art.winfo_height()
        if width <= 2 or height <= 2:
            return
        colors = theme.colors
        px = theme.px
        row = state["row"]
        badge = state["badge"]
        show_age = state["show_age"]

        opaque = DARK if theme.mode == "dark" else LIGHT
        art.configure(background=opaque["bg"] if is_glass(theme.mode, colors) else colors["bg"])
        art.delete("all")

        pressed = control.instate(["pressed"])
        hovered = control.instate(["active"])
        focused = control.focus_displayof() is control
        fill = colors["pressed" if pressed else "hover" if hovered else "card"]
        press_ink = colors["on_accent"] if theme.contrast and pressed else None
        if theme.contrast:
            outline = press_ink or colors["focus" if focused or hovered else "fg"]
        elif focused:
            outline = colors["focus"]
        elif pressed:
            outline = colors["field_line"]
        elif hovered:
            outline = colors["control_line"]
        else:
            outline = colors["card_line"]
        border_w = px(2) if focused else px(1)
        ins = px(1)
        rounded_box(art, ins, ins, width - ins, height - ins, px(8),
                    fill=fill, outline=outline, width=border_w)

        pad_y = max(px(7), (height - title_h - sub_h - px(3)) // 2)
        row1_cy = pad_y + title_h / 2
        row2_cy = pad_y + title_h + px(3) + sub_h / 2

        # Left status dot aligned with the title baseline.
        dot_x = px(14)
        dot_r = max(2, round(px(3.5)))
        phase = row.get("phase")
        archived = bool(row.get("archived"))
        if phase == "working":
            art.create_oval(dot_x - dot_r, row1_cy - dot_r, dot_x + dot_r, row1_cy + dot_r,
                            fill=press_ink or colors["work_fg"], outline="")
        elif phase == "needs" or row.get("status") == "new_reply" or badge in ("Needs reply", "New reply"):
            art.create_oval(dot_x - dot_r, row1_cy - dot_r, dot_x + dot_r, row1_cy + dot_r,
                            fill=press_ink or colors["need_fg"], outline="")
        elif archived:
            art.create_oval(dot_x - dot_r, row1_cy - dot_r, dot_x + dot_r, row1_cy + dot_r,
                            fill="", outline=press_ink or colors["dim"], width=max(1, px(1.5)))
        else:
            art.create_oval(dot_x - dot_r, row1_cy - dot_r, dot_x + dot_r, row1_cy + dot_r,
                            fill=press_ink or colors["dim"], outline="")

        left_x = px(25)
        right_x = width - px(11)
        pfont = _pill_font(theme)

        # Row 1 right slot: tinted reason pill on Needs Attention, or subtle relative age + pin mark.
        row1_right_reserve = px(12)
        pinned = row.get("pinned") is True
        age = threads.relative_age(row) if (show_age and not badge) else ""
        if badge:
            pfill, pline, pfg = pill_colors(badge)
            max_pill_text = max(px(36), int(width * 0.36) - px(14))
            shown_badge = _trim_px(badge, max_pill_text, pfont)
            pill_w = pfont.measure(shown_badge) + px(14)
            pill_h = max(px(19), pfont.metrics("linespace") + px(4))
            px1, py1 = right_x - pill_w, row1_cy - pill_h / 2
            px2, py2 = right_x, row1_cy + pill_h / 2
            rounded_box(art, px1, py1, px2, py2, pill_h / 2,
                        fill=pfill, outline=pline, width=px(1))
            art.create_text(px1 + pill_w / 2, row1_cy, text=shown_badge,
                            anchor="center", font=pfont, fill=pfg)
            row1_right_reserve = pill_w + px(19)
        else:
            cursor_rx = right_x
            if age:
                age_w = theme.output_status_font.measure(age)
                art.create_text(cursor_rx, row1_cy, text=age, anchor="e",
                                font=theme.output_status_font, fill=press_ink or colors["dim"])
                cursor_rx -= age_w + px(6)
            if pinned:
                pin_txt = "Pinned"
                pin_w = pfont.measure(pin_txt) + px(10)
                pin_h = max(px(17), pfont.metrics("linespace") + px(2))
                px1, py1 = cursor_rx - pin_w, row1_cy - pin_h / 2
                px2, py2 = cursor_rx, row1_cy + pin_h / 2
                pfill = colors["bg"] if theme.contrast else colors["accent_wash"]
                pline = colors["fg"] if theme.contrast else colors["accent"]
                pfg = press_ink or (colors["fg"] if theme.contrast else colors["accent_ink"])
                rounded_box(art, px1, py1, px2, py2, pin_h / 2,
                            fill=pfill, outline=pline, width=px(1))
                art.create_text(px1 + pin_w / 2, row1_cy, text=pin_txt,
                                anchor="center", font=pfont, fill=pfg)
                cursor_rx = px1 - px(6)
            if cursor_rx < right_x:
                row1_right_reserve = (right_x - cursor_rx) + px(13)

        # Row 1 left: bold thread title trimmed cleanly to exact available pixels.
        title = row.get("title") or threads.thread_title(row)
        title_max = max(px(40), width - left_x - row1_right_reserve)
        shown_title = _trim_px(title, title_max, theme.title_font)
        art.create_text(left_x, row1_cy, text=shown_title, anchor="w",
                        font=theme.title_font, fill=press_ink or colors["fg"])

        # Row 2 right: subtle Archived badge when archived.
        row2_right_reserve = px(12)
        if archived:
            arch_text = "Archived"
            arch_w = pfont.measure(arch_text) + px(12)
            arch_h = max(px(16), pfont.metrics("linespace") + px(2))
            ax1, ay1 = right_x - arch_w, row2_cy - arch_h / 2
            ax2, ay2 = right_x, row2_cy + arch_h / 2
            arch_fill = colors["bg"] if theme.contrast else colors["border"]
            arch_line = colors["fg"] if theme.contrast else colors["control_line"]
            arch_fg = colors["fg"] if theme.contrast else colors["muted"]
            rounded_box(art, ax1, ay1, ax2, ay2, arch_h / 2,
                        fill=arch_fill, outline=arch_line, width=px(1))
            art.create_text(ax1 + arch_w / 2, row2_cy, text=arch_text,
                            anchor="center", font=pfont, fill=arch_fg)
            row2_right_reserve = arch_w + px(19)

        # Row 2 left: OS + Brand badges + human Machine · Agent subtitle + ID suffix.
        sub_x = left_x
        badge_refs = []
        if not theme.contrast:
            from .brand_icons import brand_photo, os_photo

            os_img = os_photo(theme, name=row.get("machine") or "", origin=row.get("origin") or "", size=12)
            brand_img = brand_photo(theme, agent=row.get("agent") or "", model=row.get("model") or "", size=12)
            for b_img in (os_img, brand_img):
                if b_img is not None:
                    badge_refs.append(b_img)
                    art.create_image(sub_x, row2_cy, image=b_img, anchor="w")
                    sub_x += b_img.width() + px(4)
        art._badge_refs = badge_refs

        base_meta, id_suffix = threads.card_subtitle(row)
        sub_max = max(px(40), width - sub_x - row2_right_reserve)
        if base_meta and id_suffix:
            tail = " · " + id_suffix
            full_sub = base_meta + tail
            if theme.meta_font.measure(full_sub) <= sub_max:
                shown_sub = full_sub
            elif theme.meta_font.measure("…" + tail) <= sub_max:
                shown_sub = _trim_px(full_sub, sub_max, theme.meta_font, keep_tail=tail)
            else:
                shown_sub = _trim_px(id_suffix, sub_max, theme.meta_font)
        else:
            shown_sub = _trim_px(base_meta or id_suffix, sub_max, theme.meta_font)
        if shown_sub:
            art.create_text(sub_x, row2_cy, text=shown_sub, anchor="w",
                            font=theme.meta_font, fill=press_ink or colors["muted"])

    def sync_press():
        control.state(["pressed" if mouse_pressed or key_pressed else "!pressed"])
        paint()

    def hit(event):
        return 0 <= event.x < art.winfo_width() and 0 <= event.y < art.winfo_height()

    def press(_event):
        nonlocal mouse_pressed
        if control.instate(["!disabled"]) and key_pressed is None:
            mouse_pressed = True
            sync_press()
            control.focus_set()
        return "break"

    def release(event):
        nonlocal mouse_pressed
        invoke = mouse_pressed and hit(event)
        mouse_pressed = False
        sync_press()
        if invoke:
            control.invoke()
        return "break"

    def hover(active):
        control.state(["active" if active else "!active"])
        paint()

    def leave(event):
        nonlocal mouse_pressed
        if mouse_pressed and not hit(event):
            mouse_pressed = False
            sync_press()
        hover(False)

    def key_down(event):
        nonlocal key_pressed
        if control.instate(["!disabled"]) and not mouse_pressed and key_pressed is None:
            key_pressed = event.keysym
            sync_press()
        return "break"

    def key_up(event):
        nonlocal key_pressed
        if key_pressed == event.keysym:
            key_pressed = None
            sync_press()
            control.invoke()
        return "break"

    def blur(_event):
        nonlocal key_pressed, mouse_pressed
        key_pressed = None
        mouse_pressed = False
        sync_press()

    art.bind("<Configure>", paint)
    art.bind("<ButtonPress-1>", press)
    art.bind("<ButtonRelease-1>", release)
    art.bind("<Enter>", lambda _event: hover(True))
    art.bind("<Leave>", leave)
    art.bind("<B1-Motion>", lambda event: None if hit(event) else leave(event))
    art.update_glass_ground = paint
    control.bind("<FocusIn>", paint, add="+")
    control.bind("<FocusOut>", blur, add="+")
    for key in ("space", "Return"):
        control.bind(f"<KeyPress-{key}>", key_down)
        control.bind(f"<KeyRelease-{key}>", key_up)
    control.bind("<<ThemeChanged>>", paint, add="+")

    def update_card(row, *, command=None, badge="", show_age=True, accessible=None):
        state["row"] = row
        state["badge"] = badge
        state["show_age"] = show_age
        display = row.get("display") or row.get("title") or threads.thread_title(row)
        options = {"text": display}
        if command is not None:
            options["command"] = command
        control.configure(**options)
        control.accessible_name = accessible if accessible is not None else row.get("accessible", display)
        sync_height()
        paint()

    control.update_card = update_card
    sync_height()
    return control


def open_threads(controller):
    """Open the searchable recent-thread list from the tray's Threads entry.

    The list shows Recents first, then the "Older" full-history pages for one
    selected origin and archive filter. The origin picker is the hub's permitted
    set independent of start eligibility (read-only machines included); each
    ``(origin, filter)`` keeps its own rows, cursor and exhausted/loading/error
    state, so switching either never mixes rows across selections.
    """
    key = "threads"

    def close():
        if controller.thread_recents_render is render:
            controller.thread_recents_render = None
        controller.dismiss(key)

    dialog = controller.dialog(key, "Threads", scroll=False, close=close)

    from tkinter import StringVar

    # Docked compact filter header: search field + single-row machine & archive pickers.
    header = ttk.Frame(dialog.body)
    header.pack(fill="x")

    query = StringVar(master=dialog.body, value=controller.thread_query)
    if _has_real_theme(dialog):
        search_row = ttk.Frame(header)
        search_row.pack(fill="x", pady=(0, dialog.px(6)))
        search_icon = dialog.theme.icon("Search", size=14, ink="muted", gap=0)
        if search_icon is not None:
            search_lbl = ttk.Label(search_row, image=search_icon)
            search_lbl.image = search_icon
            search_lbl.pack(side="left", padx=(0, dialog.px(6)))
        search = ttk.Entry(search_row, textvariable=query, font=dialog.theme.dialog_field_font)
        search.accessible_name = "Search threads"
        clear_btn = ttk.Button(search_row, text="Clear search", style="Quiet.TButton",
                               command=lambda: (query.set(""), search.focus_set()))
        clear_btn.configure(padding=(dialog.px(5), 0))
        _apply_icon(dialog, clear_btn, "Close", icon_only=True, size=12,
                    tooltip_text="Clear search", on_glass=True)
        clear_btn.accessible_name = "Clear search"
        search.pack(side="left", fill="x", expand=True)
    else:
        search = ttk.Entry(header, textvariable=query, font=dialog.theme.dialog_field_font)
        search.accessible_name = "Search threads"
        search.pack(fill="x", pady=(0, dialog.px(6)))
        clear_btn = None
    _entry_hint(dialog, search, query, "Search threads…")

    pickers = ttk.Frame(header)
    pickers.pack(fill="x", pady=(0, dialog.px(8)))
    pickers.columnconfigure(0, weight=3)
    pickers.columnconfigure(1, weight=2)
    pickers.columnconfigure(2, weight=0)

    # Preserve creation order (origin_box, then filter_box) for accessibility and audits.
    origin_box = dialog.combobox(parent=pickers, state="readonly")
    origin_box.accessible_name = "Browse older threads from"
    origin_box.grid(row=0, column=0, sticky="ew", padx=(0, dialog.px(6)))

    filters = threads.ARCHIVE_FILTERS
    filter_box = dialog.combobox(parent=pickers, state="readonly")
    filter_box.accessible_name = "Archive filter"
    filter_box.configure(values=[label for label, _ in filters])
    filter_box.current(next(i for i, (_, value) in enumerate(filters)
                            if value == controller.thread_history_archived))
    filter_box.grid(row=0, column=1, sticky="ew")

    def toggle_subagents():
        controller.thread_show_subagents = not getattr(controller, "thread_show_subagents", False)
        render()

    agents_button = ttk.Button(pickers, text="Agents", style="TButton", command=toggle_subagents)
    agents_button.configure(padding=(dialog.px(8), 0))
    agents_button.accessible_name = "Show subagent threads"
    _return_invokes(agents_button)
    agents_button.grid(row=0, column=2, sticky="ns", padx=(dialog.px(6), 0))

    dialog.theme.rule(dialog.body, pady=(0, dialog.px(6)))

    def _picker_origins():
        return threads.picker_origins(controller.thread_history_origins)

    def _filter_value():
        index = filter_box.current()
        return filters[index][1] if 0 <= index < len(filters) else "active"

    def _selected_origin():
        index = origin_box.current()
        origins = _picker_origins()
        return origins[index]["origin"] if 0 <= index < len(origins) else None

    def filter_changed(_event):
        controller.select_thread_history_filter(_filter_value())
        load_scope()

    def origin_changed(_event):
        origin = _selected_origin()
        if origin:
            controller.select_thread_history_origin(origin)
            load_scope()

    filter_box.bind("<<ComboboxSelected>>", filter_changed)
    origin_box.bind("<<ComboboxSelected>>", origin_changed)

    # Elastic scrollable ThreadCard list consuming the rest of the fixed workspace height.
    _list_host, _list_view, rows_frame = scrollable_list(dialog, dialog.body)

    def alive():
        return _alive(controller, key, dialog)

    def _is_scope_loading():
        origin = controller.thread_history_origin or controller.device
        archived = controller.thread_history_archived
        if origin == threads.ALL_DEVICES_ORIGIN:
            machines = [m["origin"] for m in (controller.thread_history_origins or []) if m.get("origin")]
            return any(controller.thread_history.loading(m, archived) for m in machines)
        return controller.thread_history.loading(origin, archived)

    def empty_message():
        if controller.thread_history_scoped or controller.thread_history_origin == threads.ALL_DEVICES_ORIGIN:
            archived = controller.thread_history_archived
            if _is_scope_loading():
                return "Loading threads…"
            if archived != "active" or not controller.thread_recents_error:
                return ("No threads match your search." if controller.thread_query.strip()
                        else "No archived threads." if archived == "archived" else "No threads.")
        if controller.thread_recents_error:
            return controller.thread_recents_error
        if controller.thread_query.strip():
            return "No recent threads match your search."
        return "No recent threads."

    buttons = {}
    pinned_header = ttk.Label(rows_frame, text="Pinned", style="Section.TLabel")
    recent_header = ttk.Label(rows_frame, text="Recent", style="Section.TLabel")
    status = dialog.text("Loading…", style="Muted.TLabel", gap=6, parent=rows_frame)
    status.pack_forget()
    status.grid(row=0, column=0, sticky="w", pady=dialog.px(8))

    # A hint line that explains why full history is unavailable on older hubs.
    history_note = dialog.text("", style="Muted.TLabel", gap=2)
    history_note.pack_forget()

    def render_note():
        note = controller.thread_history_note()
        if note:
            history_note.configure(text=note)
            if not history_note.winfo_manager():
                history_note.pack(fill="x", anchor="w", pady=(dialog.px(4), 0))
        else:
            history_note.pack_forget()

    def open_row(row, button):
        origin, thread = threads.thread_key(row)
        detail = controller.open_thread(origin, thread, session=row)
        detail.opener = button

    def sync_origin_box():
        origins = _picker_origins()
        labels = [threads.machine_label(machine) for machine in origins]
        origin_box.configure(values=labels)
        if not origins:
            return
        selected = controller.thread_history_origin
        index = next((i for i, machine in enumerate(origins) if machine["origin"] == selected), 0)
        if origin_box.current() != index:
            origin_box.current(index)

    def render():
        if not alive():
            return
        sync_origin_box()
        searched = threads.search_rows(controller.thread_rows(), controller.thread_query)
        show_subs = getattr(controller, "thread_show_subagents", False)
        pinned_rows, regular_rows, sub_count = threads.partition_rows(searched, show_subagents=show_subs)
        agents_button.configure(
            text=f"Agents {sub_count}" if sub_count else "Agents",
            style="Primary.TButton" if show_subs else "TButton",
        )
        _apply_icon(dialog, agents_button, "Agents", size=13,
                    ink="on_accent" if show_subs else "muted", gap=4)
        agents_button.accessible_name = (
            f"Hide {sub_count} subagent threads" if show_subs else f"Show {sub_count} subagent threads"
        )
        labelled = pinned_rows + regular_rows
        visible = {threads.thread_key(row) for row in labelled}
        for destination in buttons.keys() - visible:
            obsolete = buttons.pop(destination)
            detail = controller.windows.get("thread")
            if detail is not None and detail.opener is obsolete:
                detail.opener = search
            obsolete.destroy()
        older_button.configure(state="normal" if controller.thread_history_older_enabled() else "disabled")
        if not labelled:
            pinned_header.grid_remove()
            recent_header.grid_remove()
            msg = (f"{sub_count} subagent thread{'s' if sub_count != 1 else ''} hidden. Click Agents to show."
                   if sub_count and not show_subs else empty_message())
            status.configure(text=msg)
            status.grid(row=0, column=0, sticky="w", pady=dialog.px(8))
            render_note()
            return
        status.grid_remove()
        grid_row = 0
        if pinned_rows:
            pinned_header.grid(row=grid_row, column=0, sticky="w", pady=(0, dialog.px(4)))
            grid_row += 1
            for row in pinned_rows:
                destination = threads.thread_key(row)
                button = buttons.get(destination)
                if button is None:
                    button = buttons[destination] = thread_card(dialog, rows_frame, command=None)
                button.update_card(row, command=lambda r=row, b=button: open_row(r, b),
                                   show_age=True, accessible=row["accessible"])
                button.grid(row=grid_row, column=0, sticky="ew", padx=(0, dialog.px(4)), pady=(0, dialog.px(5)))
                grid_row += 1
        else:
            pinned_header.grid_remove()

        if pinned_rows and regular_rows:
            recent_header.grid(row=grid_row, column=0, sticky="w", pady=(dialog.px(4), dialog.px(4)))
            grid_row += 1
        else:
            recent_header.grid_remove()

        for row in regular_rows:
            destination = threads.thread_key(row)
            button = buttons.get(destination)
            if button is None:
                button = buttons[destination] = thread_card(dialog, rows_frame, command=None)
            button.update_card(row, command=lambda r=row, b=button: open_row(r, b),
                               show_age=True, accessible=row["accessible"])
            button.grid(row=grid_row, column=0, sticky="ew", padx=(0, dialog.px(4)), pady=(0, dialog.px(5)))
            grid_row += 1
        render_note()

    rows_frame.columnconfigure(0, weight=1)

    def on_search(*_args):
        val = query.get()
        controller.thread_query = val
        if clear_btn is not None:
            if val and not clear_btn.winfo_manager():
                clear_btn.pack(side="right", padx=(dialog.px(4), 0))
            elif not val and clear_btn.winfo_manager():
                clear_btn.pack_forget()
        render()

    if clear_btn is not None and query.get():
        clear_btn.pack(side="right", padx=(dialog.px(4), 0))

    trace = query.trace_add("write", on_search)
    search.bind("<Destroy>", lambda _event: query.trace_remove("write", trace), add="+")

    def refresh():
        controller.refresh_thread_recents(render, keep_scope=True)
        controller.load_thread_history_origins(load_scope)

    def older():
        origin = controller.thread_history_origin or controller.device
        controller.load_thread_history(render, origin=origin, archived=_filter_value())

    def load_scope():
        if not alive():
            return
        origin = controller.thread_history_origin or controller.device
        archived = controller.thread_history_archived
        if controller.thread_history_older_enabled():
            if origin == threads.ALL_DEVICES_ORIGIN:
                machines = [m["origin"] for m in (controller.thread_history_origins or []) if m.get("origin")]
                needs_initial = any(
                    controller.thread_history.snapshot(m, archived)["cursor"] is None
                    and not controller.thread_history.rows(m, archived)
                    for m in machines
                )
            else:
                needs_initial = (
                    controller.thread_history.snapshot(origin, archived)["cursor"] is None
                    and not controller.thread_history.rows(origin, archived)
                )
            if needs_initial:
                older()
        render()

    controls = dialog.actions(("Older", older), ("Refresh", refresh),
                              ("New thread", lambda: controller.open_new_thread()),
                              primary="New thread")
    older_button = controls["Older"]
    refresh_button = controls["Refresh"]
    new_button = controls["New thread"]
    _apply_icon(dialog, older_button, "Older", size=13, ink="muted", gap=4)
    if _apply_icon(dialog, refresh_button, "Refresh", icon_only=True, size=15, tooltip_text="Refresh"):
        refresh_button.configure(style="BarIcon.Dialog.TButton", padding=(dialog.px(8), 0))
        refresh_button.accessible_name = "Refresh threads"
    _apply_icon(dialog, new_button, "New thread", size=13, ink="on_accent", gap=5)
    dialog.layout_actions("Older", "Refresh", "New thread")
    dialog.window.preferred_focus = search
    dialog.window.refresh_threads = refresh
    controller.thread_recents_render = render
    controller.load_thread_recents(render)
    controller.load_thread_history_origins(load_scope)
    return dialog.window


def _ensure_scrollbar(read, *, max_lines=10, on_scroll=None):
    """Attach an auto-hiding vertical scrollbar without altering elastic height."""
    try:
        if read.cget("yscrollcommand"):
            return
    except Exception:
        return
    bar = ttk.Scrollbar(read.master, orient="vertical", command=read.yview,
                        style="Card.Vertical.TScrollbar")

    def command(first, last):
        bar.set(first, last)
        needed = float(first) > 0 or float(last) < 1
        if needed and not bar.winfo_manager():
            bar.pack(side="right", fill="y", before=read)
        elif not needed and bar.winfo_manager():
            bar.pack_forget()
        if on_scroll is not None:
            on_scroll()

    read.configure(yscrollcommand=command)


def _style_transcript_tags(read, theme):
    """Configure zero-offset conversation tags on the transcript ``tk.Text`` widget."""
    colors = theme.colors
    px = theme.px
    read.configure(font=theme.text_font(13))
    user_bg = "" if theme.contrast else ("#202837" if theme.mode == "dark" else "#E8EEF7")
    if theme.contrast:
        user_speaker = assistant_speaker = activity_ink = colors["fg"]
    elif theme.mode == "dark":
        user_speaker, assistant_speaker, activity_ink = "#7CC4FA", "#D4B9EB", colors["work_fg"]
    else:
        user_speaker, assistant_speaker, activity_ink = "#184F91", "#6D4C96", colors["work_fg"]
    read.tag_configure("turn_user", background=user_bg,
                       lmargin1=px(6), lmargin2=px(6), rmargin=px(6),
                       spacing1=px(5), spacing2=px(2), spacing3=px(5))
    read.tag_configure("turn_assistant",
                       lmargin1=px(6), lmargin2=px(6), rmargin=px(6),
                       spacing1=px(3), spacing2=px(2), spacing3=px(5))
    read.tag_configure("speaker_user", font=theme.text_font(12, strong=True), foreground=user_speaker)
    read.tag_configure("speaker_assistant", font=theme.text_font(12, strong=True), foreground=assistant_speaker)
    read.tag_configure("activity_heading", font=theme.text_font(12, strong=True),
                       foreground=activity_ink, underline=True,
                       lmargin1=px(6), lmargin2=px(6), spacing1=px(4), spacing3=px(2))
    read.tag_configure("activity_child", font=theme.text_font(12), foreground=colors["muted"],
                       lmargin1=px(16), lmargin2=px(20), rmargin=px(6),
                       spacing1=px(1), spacing3=px(2))


def _apply_transcript_tags(read, transcript):
    """Apply zero-offset conversation and activity tags without altering body offsets."""
    for tag in ("turn_user", "turn_assistant", "speaker_user", "speaker_assistant",
                "activity_heading", "activity_child"):
        read.tag_remove(tag, "1.0", "end")
    body_len = len(transcript.body)
    for frame in transcript.frames:
        start = f"1.0 + {frame['start']} chars"
        end = f"1.0 + {frame['end']} chars"
        if frame.get("kind") == "activity":
            read.tag_add("activity_heading", start, start + " lineend")
            nl = frame["text"].find("\n")
            if nl != -1:
                child_start = f"1.0 + {frame['start'] + nl + 1} chars"
                read.tag_add("activity_child", child_start, end)
            continue
        text = frame.get("text", "")
        sep = text.find(": ")
        who = text[:sep].strip().lower() if sep != -1 else ""
        is_user = who in ("user", "you", "human")
        # Include the frame's own trailing newline on user turns so the subtle tint spans full width.
        block_end = (f"1.0 + {frame['end'] + 1} chars"
                     if is_user and frame["end"] < body_len else end)
        read.tag_add("turn_user" if is_user else "turn_assistant", start, block_end)
        if sep != -1:
            speaker_end = f"1.0 + {frame['start'] + sep + 1} chars"
            read.tag_add("speaker_user" if is_user else "speaker_assistant", start, speaker_end)


def open_thread(controller, origin, thread, *, session=None, back_to=None):
    """Open one thread's history, Markdown/photo viewer, T3 controls, and text/photo composer."""
    import time
    from tkinter import StringVar, Toplevel

    controller.thread_selection = (origin, thread)
    key = "thread"
    backend = controller.backend          # capture the paired backend on entry
    surface = [None]
    displayed = None
    scope_denied = False
    refresher = [None]
    replay = [None]
    pill = [None]
    retry = [None]
    loaded = [False]
    unread_total = [0]
    image_cache = {}
    detail_state = {
        "pinned": bool(session.get("pinned")) if isinstance(session, dict) else False,
        "settled": isinstance(session, dict) and session.get("settled") is True,
        "settled_changed": False,
        "archived": bool(session.get("archived")) if isinstance(session, dict) else False,
        "actions": [],
        "status": session.get("phase") or "" if isinstance(session, dict) else "",
    }

    def _capture_anchor(trans, read):
        if read.yview()[1] >= 0.999:
            return ("bottom",)
        if _has_real_theme(dialog) and type(read).__module__.startswith("tkinter"):
            for frame in trans.frames:
                rend = frame.get("rich_end")
                if rend and read.compare("@0,0", "<", rend):
                    return ("message", frame["kind"], frame["key"], 0)
        return trans.view_anchor(read)

    def _restore_anchor(trans, read, anchor):
        if not anchor or anchor[0] == "bottom":
            read.yview_moveto(1.0)
            return
        if _has_real_theme(dialog) and type(read).__module__.startswith("tkinter"):
            _, kind, fkey, _within = anchor
            for frame in trans.frames:
                if frame["kind"] == kind and frame["key"] == fkey and frame.get("rich_start"):
                    read.yview(frame["rich_start"])
                    return
            if trans.frames and trans.frames[0].get("rich_start"):
                read.yview(trans.frames[0]["rich_start"])
                return
        trans.restore_view(read, anchor)

    def _teardown():
        read = surface[0]
        if read is not None and displayed is not None and controller.backend is backend:
            controller.thread_scroll[(origin, thread)] = _capture_anchor(displayed, read)
        if refresher[0] is not None:
            refresher[0].stop()
        if replay[0] is not None:
            replay[0].close()
        controller.dismiss(key)

    def close():
        _teardown()
        if back_to is not None and controller.backend is backend:
            p_origin, p_thread, p_session, p_prev = back_to
            controller.open_thread(p_origin, p_thread, session=p_session, back_to=p_prev)

    dialog = controller.dialog(key, "Thread", scroll=False, close=close)

    title = threads.thread_title(session) if session else "Thread"
    from .attention_pages import open_questions

    # Docked compact header: optional parent breadcrumb, bold title, Agent · Machine subtitle, toolbar.
    heading = ttk.Frame(dialog.body)
    heading.pack(fill="x", pady=(0, dialog.px(4)))
    if back_to is not None:
        parent_title = threads.thread_title(back_to[2]) if isinstance(back_to[2], dict) else back_to[1]
        back_crumb = ttk.Button(heading, text=f"← {parent_title}", style="Quiet.TButton", command=close)
        _return_invokes(back_crumb)
        back_crumb.pack(anchor="w", pady=(0, dialog.px(2)))

    title_label = ttk.Label(heading, text=title, style="Section.TLabel", anchor="w", justify="left",
                            wraplength=max(dialog.px(180), dialog.width() - dialog.px(32)))
    title_label.pack(fill="x", anchor="w")

    meta_row = ttk.Frame(heading)
    meta_row.pack(fill="x", pady=(dialog.px(2), 0))
    meta_text = ""
    if session:
        meta_text = " · ".join(part for part in (session.get("agent"), session.get("machine") or session.get("origin"))
                               if part)
        if _has_real_theme(dialog):
            from .brand_icons import brand_photo, os_photo

            b_img = brand_photo(dialog.theme, session.get("agent") or session.get("provider"),
                                session.get("model"), size=13)
            if b_img is not None:
                b_lbl = ttk.Label(meta_row, image=b_img)
                b_lbl.image = b_img
                b_lbl.pack(side="left", padx=(0, dialog.px(4)))
            o_img = os_photo(dialog.theme, name=session.get("machine") or "",
                             origin=session.get("origin") or origin, size=12, ink_role="muted")
            if o_img is not None:
                o_lbl = ttk.Label(meta_row, image=o_img)
                o_lbl.image = o_img
                o_lbl.pack(side="left", padx=(0, dialog.px(5)))
    meta_label = ttk.Label(meta_row, text=meta_text, style="Muted.TLabel", anchor="w")
    if meta_text:
        meta_label.pack(side="left")
    status_badge = ttk.Label(meta_row, text="", style="Muted.TLabel", anchor="e")

    rename_bar = ttk.Frame(heading)
    rename_var = StringVar(master=heading, value=title)
    rename_entry = ttk.Entry(rename_bar, textvariable=rename_var, font=dialog.theme.dialog_field_font)
    rename_entry.accessible_name = "Thread title"

    toolbar = ttk.Frame(heading)
    toolbar.pack(fill="x", pady=(dialog.px(6), 0))
    questions = ttk.Button(toolbar, text="Questions",
                           command=lambda: open_questions(controller, origin, thread, session=session))
    questions.configure(padding=(dialog.px(10), 0))
    _apply_icon(dialog, questions, "Questions", size=13, ink="muted", gap=4)
    questions.pack(side="left")
    replay_button = ttk.Button(toolbar, text="Replay", state="disabled")
    replay_button.configure(padding=(dialog.px(10), 0))
    _apply_icon(dialog, replay_button, "Replay", size=13, ink="muted", gap=4)
    replay_button.pack(side="left", padx=(dialog.px(6), 0))
    stop_button = ttk.Button(toolbar, text="Stop", style="TButton")
    stop_button.configure(padding=(dialog.px(10), 0))
    _apply_icon(dialog, stop_button, "Stop", size=12, ink="danger", gap=4)
    stop_button.accessible_name = "Stop active run"
    more_button = ttk.Button(toolbar, text="•••", style="Quiet.TButton")
    more_button.configure(padding=(dialog.px(6), 0))
    _apply_icon(dialog, more_button, "More", icon_only=True, size=15,
                tooltip_text="Thread actions", on_glass=True)
    more_button.accessible_name = "Thread actions"
    more_button.pack(side="right")

    _return_invokes(questions)
    _return_invokes(replay_button)
    _return_invokes(stop_button)
    _return_invokes(more_button)
    action_note = dialog.text("", style="Muted.TLabel")
    action_note.pack_forget()
    replay_note = dialog.text("", style="Muted.TLabel")
    replay_note.pack_forget()
    history_note = dialog.text(f"Recent history · up to {THREAD_HISTORY_LIMIT} messages",
                               style="Muted.TLabel", gap=4)
    if _has_real_theme(dialog):
        history_note.pack_forget()
    error_label = ttk.Label(dialog.body, text="", style="Error.TLabel", justify="left",
                            wraplength=max(dialog.px(180), dialog.width() - dialog.px(32)))

    def alive():
        return _alive(controller, key, dialog) and controller.backend is backend

    def _show_action_note(text, *, is_error=False):
        if not alive():
            return
        action_note.configure(text=text, style="Error.TLabel" if is_error else "Muted.TLabel")
        if text and not action_note.winfo_manager():
            action_note.pack(fill="x", anchor="w", pady=(0, dialog.px(4)), after=heading)
        elif not text and action_note.winfo_manager():
            action_note.pack_forget()

    def _run_thread_mutation(fn, ok_msg, *, after_ok=None):
        if backend is None or not alive() or scope_denied:
            return
        _show_action_note("Working…")

        def ok(res):
            if not alive() or scope_denied:
                return
            _show_action_note(ok_msg)
            if after_ok is not None:
                after_ok(res)
            refresh_after_send()
            controller.refresh_open_inbox()

        def err(exc):
            if not alive():
                return
            msg = str(exc) if isinstance(exc, BackendError) and getattr(exc, "args", None) else "Action failed."
            _show_action_note(msg, is_error=True)

        controller.submit(controller.control, fn, ok, err, show_scope_notice=False)

    def _stop_clicked():
        if not alive() or scope_denied or backend is None:
            return
        controller.ask(
            dialog.window,
            "Stop this run?",
            f"Interrupt the running turn in {title_label.cget('text')}?",
            yes=lambda: _run_thread_mutation(
                lambda: backend.t3_action(origin, thread, "interrupt"),
                "Interrupt sent.",
            ),
        )

    stop_button.configure(command=_stop_clicked)

    def _open_rename():
        rename_var.set(title_label.cget("text"))
        if not rename_bar.winfo_manager():
            rename_bar.pack(fill="x", pady=(dialog.px(4), 0), after=title_label)
        rename_entry.focus_set()
        rename_entry.selection_range(0, "end")

    def _close_rename():
        if rename_bar.winfo_manager():
            rename_bar.pack_forget()

    def _save_rename():
        new_name = rename_var.get().strip()
        if not new_name:
            _show_action_note("Enter a non-empty title.", is_error=True)
            return
        _close_rename()

        def _applied(_res):
            title_label.configure(text=new_name)
            if isinstance(session, dict):
                session["name"] = session["title"] = new_name

        _run_thread_mutation(
            lambda: backend.t3_action(origin, thread, "rename", text=new_name),
            "Thread renamed.",
            after_ok=_applied,
        )

    rename_entry.pack(side="left", fill="x", expand=True, padx=(0, dialog.px(4)))
    rename_save = ttk.Button(rename_bar, text="Save", style="Primary.TButton", command=_save_rename)
    rename_cancel = ttk.Button(rename_bar, text="Cancel", style="Quiet.TButton", command=_close_rename)
    rename_cancel.pack(side="right")
    rename_save.pack(side="right", padx=(0, dialog.px(4)))
    rename_entry.bind("<Return>", lambda _e: (_save_rename(), "break")[1])
    rename_entry.bind("<Escape>", lambda _e: (_close_rename(), "break")[1])

    def _show_more_menu():
        if not alive() or scope_denied or backend is None:
            return
        entries = []
        pinned = detail_state["pinned"]
        archived = detail_state["archived"]
        actions = set(detail_state["actions"] or ())
        if hasattr(backend, "inbox_pin"):
            entries.append((
                "Unpin thread" if pinned else "Pin thread",
                lambda: _run_thread_mutation(
                    lambda: backend.inbox_pin(origin, thread, not pinned),
                    "Unpinned." if pinned else "Pinned.",
                    after_ok=lambda _r: detail_state.__setitem__("pinned", not pinned),
                ),
            ))
        if hasattr(backend, "inbox_settle"):
            settled = detail_state["settled"]

            def update_settled(_reply):
                detail_state.update(settled=not settled, settled_changed=True)

            entries.append((
                "Unsettle" if settled else "Settle",
                lambda: _run_thread_mutation(
                    lambda: backend.inbox_settle(origin, thread, not settled),
                    "Unsettled." if settled else "Settled.",
                    after_ok=update_settled,
                ),
            ))
        if hasattr(backend, "inbox_snooze"):
            entries.append((
                "Snooze 2 hours",
                lambda: _run_thread_mutation(
                    lambda: backend.inbox_snooze(origin, thread, int(time.time()) + 7200),
                    "Snoozed for 2 hours.",
                ),
            ))
            entries.append((
                "Snooze until tomorrow",
                lambda: _run_thread_mutation(
                    lambda: backend.inbox_snooze(origin, thread, int(time.time()) + 86400),
                    "Snoozed until tomorrow.",
                ),
            ))
        if not actions or "rename" in actions:
            entries.append(("Rename thread…", _open_rename))
        if "unarchive" in actions or archived:
            entries.append((
                "Unarchive thread",
                lambda: _run_thread_mutation(
                    lambda: backend.t3_action(origin, thread, "unarchive"),
                    "Thread unarchived.",
                    after_ok=lambda _r: detail_state.__setitem__("archived", False),
                ),
            ))
        elif not actions or "archive" in actions:
            entries.append((
                "Archive thread",
                lambda: _run_thread_mutation(
                    lambda: backend.t3_action(origin, thread, "archive"),
                    "Thread archived.",
                    after_ok=lambda _r: detail_state.__setitem__("archived", True),
                ),
            ))
        if entries and dialog.host is not None:
            dialog.host.tray.dropdown(more_button, entries)

    more_button.configure(command=_show_more_menu)

    def saved_anchor():
        saved = controller.thread_scroll.get((origin, thread))
        if isinstance(saved, tuple) and saved and saved[0] in ("bottom", "message"):
            return saved
        return None

    def open_subagent(record):
        if not alive() or not isinstance(record, dict):
            return
        child_tid = record.get("thread")
        if not isinstance(child_tid, str) or not child_tid:
            return
        remote_child = record.get("remoteChild")
        child_origin = (remote_child.get("origin")
                        if isinstance(remote_child, dict) and isinstance(remote_child.get("origin"), str)
                        else record.get("origin") or origin)
        child_session = {
            "origin": child_origin,
            "thread": child_tid,
            "name": record.get("title") or record.get("prompt") or child_tid,
            "agent": record.get("provider") or record.get("agent") or (session.get("agent") if isinstance(session, dict) else None),
            "machine": session.get("machine") if isinstance(session, dict) and child_origin == origin else child_origin,
        }
        _teardown()
        controller.open_thread(child_origin, child_tid, session=child_session,
                               back_to=(origin, thread, session, back_to))

    def click_activity(event):
        if displayed is None:
            return
        try:
            tags = event.widget.tag_names(f"@{event.x},{event.y}")
            for tag in tags:
                if tag.startswith("act_hdr_"):
                    toggle_activity(tag[len("act_hdr_"):])
                    return "break"
        except Exception:
            pass
        offset = len(event.widget.get("1.0", f"@{event.x},{event.y}"))
        for frame in displayed.frames:
            if frame["kind"] == "activity" and frame["start"] <= offset < frame["end"]:
                toggle_activity(frame["key"])
                return "break"

    def reached_bottom():
        unread_total[0] = 0
        if pill[0] is not None and pill[0].winfo_manager():
            pill[0].place_forget()

    def jump_to_bottom():
        read = surface[0]
        if read is not None:
            read.yview_moveto(1.0)
        reached_bottom()

    def update_pill(unread, scrolled_up):
        if not unread or not scrolled_up:
            if pill[0] is not None and pill[0].winfo_manager():
                pill[0].place_forget()
            return
        read = surface[0]
        if read is None:
            return
        if pill[0] is None:
            pill[0] = ttk.Button(read.master, text="", style="Primary.TButton", command=jump_to_bottom)
            pill[0].configure(padding=(dialog.px(12), 0))
            _return_invokes(pill[0])
        pill[0].configure(text=f"↓ {unread} new message{'s' if unread != 1 else ''}")
        pill[0].place(relx=0.5, rely=1.0, y=-dialog.px(8), anchor="s")
        pill[0].lift()

    def on_scroll():
        read = surface[0]
        if read is not None and read.yview()[1] >= 0.999:
            reached_bottom()

    def _populate_read(read, transcript):
        if _has_real_theme(dialog) and type(read).__module__.startswith("tkinter"):
            from .markdown_view import insert_rich_transcript

            insert_rich_transcript(
                read, transcript, dialog,
                controller=controller, origin=origin, thread=thread,
                image_cache=image_cache, on_subagent_click=open_subagent, on_scope_error=show_unavailable,
            )
        else:
            read.insert("1.0", transcript.body)
            _apply_transcript_tags(read, transcript)

    def apply_transcript(transcript):
        nonlocal displayed, scope_denied
        if not alive():
            return
        if scope_denied:
            scope_denied = False
            composer.set_access_denied(False)
            for button in (questions, stop_button, more_button):
                button.configure(state="normal")
            controller.thread_replay = replay[0]
            replay[0].load()
            refresh_activity_now()
        body = transcript.body
        read = surface[0]
        if read is None:
            return
        loaded[0] = True
        if error_label.winfo_manager():
            error_label.pack_forget()
        if retry[0] is not None:
            retry[0].destroy()
            retry[0] = None
        if displayed is None:
            read.configure(state="normal")
            read.delete("1.0", "end")
            _populate_read(read, transcript)
            read.configure(state="disabled")
            read.accessible_name = body
            read.update_idletasks()
            anchor = saved_anchor()
            if anchor is None:
                read.yview_moveto(1.0)     # a fresh open starts at the newest reply
            else:
                _restore_anchor(transcript, read, anchor)
        elif body != displayed.body:
            was_following = read.yview()[1] >= 0.999
            new = thread_presenter.unread_count(displayed, transcript)
            anchor = _capture_anchor(displayed, read)
            read.configure(state="normal")
            read.delete("1.0", "end")
            _populate_read(read, transcript)
            read.configure(state="disabled")
            read.accessible_name = body
            read.update_idletasks()
            _restore_anchor(transcript, read, anchor)
            if was_following:
                unread_total[0] = 0
            else:
                unread_total[0] += new
            update_pill(unread_total[0], read.yview()[1] < 0.999)
        elif not (_has_real_theme(dialog) and type(read).__module__.startswith("tkinter")):
            _apply_transcript_tags(read, transcript)
        displayed = transcript

    def retry_now():
        if refresher[0] is not None:
            refresher[0].refresh_now()

    def show_unavailable(exc):
        nonlocal displayed, scope_denied
        denied = isinstance(exc, ScopeError)
        if not alive() or (loaded[0] or scope_denied) and not denied:
            return
        read = surface[0]
        if read is not None:
            read.configure(state="normal")
            read.delete("1.0", "end")
            read.configure(state="disabled")
            read.accessible_name = ""
        if denied and not scope_denied:
            scope_denied = True
            loaded[0] = False
            displayed = None
            image_cache.clear()
            if read is not None and hasattr(read, "_hw_images"):
                for child in read.winfo_children():
                    child.destroy()
                read._hw_images.clear()
            reached_bottom()
            clear_activity()
            for child in dialog.window.winfo_children():
                if isinstance(child, Toplevel):
                    child.destroy()
            controller.thread_scroll.pop((origin, thread), None)
            composer.set_access_denied(True)
            replay[0].close()
            replay[0].clip = None
            replay_note.pack_forget()
            action_note.pack_forget()
            composer._notice("")
            status_badge.pack_forget()
            _close_rename()
            for button in (questions, stop_button, more_button, replay_button):
                button.configure(state="disabled")

        note = str(exc) if isinstance(exc, BackendError) and getattr(exc, "args", None) else (
            "This thread is unavailable on this PC.")
        error_label.configure(text=note)
        if not error_label.winfo_manager():
            error_label.pack(fill="x", anchor="w", pady=(dialog.px(2), 0), after=heading)
        if retry[0] is None:
            retry[0] = ttk.Button(dialog.body, text="Retry", command=retry_now)
            _return_invokes(retry[0])
            retry[0].pack(anchor="w", pady=(dialog.px(4), 0), after=error_label)

    def start_refresh():
        if refresher[0] is not None:
            return
        if backend is None:
            show_unavailable(BackendError("Connect Hearwire before reading a thread."))
            return
        refresher[0] = thread_presenter.ThreadRefresher(
            backend, origin, thread,
            schedule=lambda delay, fn: controller.root.after(int(delay * 1000), fn),
            cancel=controller.root.after_cancel,
            submit=lambda fn, ok, fail: controller.submit(controller.readers, fn, ok, fail, show_scope_notice=False),
            alive=alive,
            render=set_history,
            on_error=show_unavailable,
        )
        refresher[0].start(immediate=True)

        dialog.window.resume_thread_refresh = lambda: refresher[0].start(immediate=True)
        dialog.window.pause_thread_refresh = refresher[0].pause

        def mapped(event):
            if event.widget is dialog.window:
                dialog.window.resume_thread_refresh()

        def unmapped(event):
            if event.widget is dialog.window:
                refresher[0].pause()

        def destroyed(event):
            if event.widget is dialog.window:
                refresher[0].stop()

        dialog.window.bind("<Map>", mapped, add="+")
        dialog.window.bind("<Unmap>", unmapped, add="+")
        dialog.window.bind("<Destroy>", destroyed, add="+")

    def refresh_after_send():
        if refresher[0] is not None:
            refresher[0].refresh_now()
        refresh_activity_now()

    read = dialog.reading_surface("Loading…", lines=6, inset=(10, 10))
    surface[0] = read
    _style_transcript_tags(read, dialog.theme)
    read.tag_bind("activity_heading", "<Button-1>", click_activity)
    read.tag_bind("activity_heading", "<Enter>", lambda _event: read.configure(cursor="hand2"))
    read.tag_bind("activity_heading", "<Leave>", lambda _event: read.configure(cursor=""))

    def _on_theme_changed(_event):
        _style_transcript_tags(read, dialog.theme)
        if _has_real_theme(dialog) and type(read).__module__.startswith("tkinter"):
            from .markdown_view import style_markdown_tags

            style_markdown_tags(read, dialog.theme)

    read.bind("<<ThemeChanged>>", _on_theme_changed, add="+")
    _ensure_scrollbar(read, on_scroll=on_scroll)

    def reveal_activity(akey):
        read = surface[0]
        if read is None or displayed is None:
            return
        for frame in displayed.frames:
            if frame.get("kind") == "activity" and frame.get("key") == akey:
                target_idx = frame.get("rich_start") or f"1.0 + {frame['start']} chars"
                read.yview(target_idx)
                break

    bottom = ttk.Frame(dialog.body)
    bottom.pack(side="bottom", fill="x", before=read.master)

    replay[0] = ReplayControl(dialog, controller, backend, origin, thread,
                              lambda: alive() and not scope_denied, replay_button, replay_note)

    composer_ref = [None]

    def on_t3_detail(payload):
        if not alive() or not isinstance(payload, dict):
            return
        actions = [a for a in (payload.get("actions") or []) if isinstance(a, str)]
        detail_state["actions"] = actions
        status_raw = str(payload.get("status") or "").lower()
        detail_state["status"] = status_raw
        if payload.get("title") and title_label.cget("text") in ("Thread", "Untitled thread"):
            title_label.configure(text=payload["title"])
        badge_map = {
            "preparing": "In progress",
            "queued": "Queued",
            "starting": "Starting",
            "running": "In progress",
            "waiting": "Waiting",
            "completed": "Idle",
            "idle": "Idle",
            "failed": "Failed",
        }
        badge_txt = badge_map.get(status_raw, "")
        prs = payload.get("pullRequests") or []
        if isinstance(prs, list) and prs and isinstance(prs[0], dict) and prs[0].get("number"):
            pr_part = f"PR #{prs[0]['number']}"
            badge_txt = f"{badge_txt} · {pr_part}" if badge_txt else pr_part
        if badge_txt:
            status_badge.configure(text=badge_txt)
            if not status_badge.winfo_manager():
                status_badge.pack(side="right")
        elif status_badge.winfo_manager():
            status_badge.pack_forget()

        can_stop = "interrupt" in actions or status_raw in ("preparing", "queued", "starting", "running", "waiting")
        if can_stop and "interrupt" in actions:
            if not stop_button.winfo_manager():
                stop_button.pack(side="left", padx=(dialog.px(6), 0))
        elif stop_button.winfo_manager():
            stop_button.pack_forget()

        if composer_ref[0] is not None:
            composer_ref[0].set_t3_actions(actions)

    set_history, toggle_activity, refresh_activity_now, clear_activity = _activity_section(
        dialog, controller, origin, thread, apply_transcript,
        parent=bottom, reveal=reveal_activity,
        on_subagent_click=open_subagent, on_detail=on_t3_detail, permitted=lambda: not scope_denied,
    )
    composer = ComposerRow(dialog, controller, origin, thread, session=session,
                           on_outcome=refresh_after_send, parent=bottom)
    composer_ref[0] = composer
    if detail_state["actions"]:
        composer.set_t3_actions(detail_state["actions"])
    dialog.window.voice_composer = composer
    start_refresh()

    def probe_access():
        return thread_presenter.access_note(backend, origin, thread) if backend is not None else ""

    def access_note(note):
        if note and alive() and not scope_denied:
            composer.set_access_note(note)

    def probe_questions():
        pending = 0
        try:
            items = backend.thread_questions(origin, thread)
            pending += sum(1 for item in (items or []) if isinstance(item, dict) and item.get("state") == "pending")
        except Exception:
            pass
        t3_fn = getattr(backend, "t3_questions", None)
        if callable(t3_fn):
            try:
                t3_q = t3_fn(origin, thread)
                if isinstance(t3_q, dict) and isinstance(t3_q.get("requests"), list):
                    pending += len(t3_q["requests"])
            except Exception:
                pass
        return pending

    def show_question_accent(pending):
        if not alive() or scope_denied:
            return
        if pending:
            questions.configure(style="Primary.TButton", text=f"Questions ({pending})")
            _apply_icon(dialog, questions, "Questions", size=13, ink="on_accent", gap=4)
            questions.accessible_name = f"Questions ({pending} pending)"
        else:
            questions.configure(style="TButton", text="Questions")
            _apply_icon(dialog, questions, "Questions", size=13, ink="muted", gap=4)
            questions.accessible_name = "Questions"

    def inbox_state(row):
        if alive() and not scope_denied and not detail_state["settled_changed"] and isinstance(row, dict):
            detail_state["settled"] = row.get("settled") is True

    if isinstance(backend, RemoteBackend) and "settled" not in (session or {}):
        controller.submit(controller.readers, lambda: backend.inbox_thread_state(origin, thread),
                          inbox_state, lambda _exc: None, show_scope_notice=False)

    if backend is not None:
        controller.submit(controller.readers, probe_access, access_note, lambda _exc: None,
                          show_scope_notice=False)
        controller.submit(controller.readers, probe_questions, show_question_accent, lambda _exc: None,
                          show_scope_notice=False)

    dialog.window.preferred_focus = composer.entry
    return dialog.window


def _activity_section(dialog, controller, origin, thread, apply_transcript, *, parent=None,
                      reveal=None, on_subagent_click=None, on_detail=None, permitted=lambda: True):
    """The read-only delegated-activity section of one thread window.

    History and detail can arrive in either order. Both views share expansion
    state keyed by parent run. A matching group expands in the transcript, and
    groups outside the visible history expand in the bounded activity drawer.
    The section sits behind a single-row inline header with an icon Refresh
    button so it never crowds the transcript or triggers window resizes.
    """
    from tkinter import Canvas
    from . import thread_activity

    backend = controller.backend
    frame = ttk.Frame(parent if parent is not None else dialog.body)
    frame.pack(fill="x", pady=(dialog.px(6), 0))

    header_row = ttk.Frame(frame)
    header_row.pack(fill="x")

    disclosure = ttk.Button(header_row, text="▸ Delegated activity", style="SpeakerOutput.TButton", command=None)
    disclosure.pack(side="left", fill="x", expand=True)
    disclosure.bind("<FocusIn>", lambda _event: disclosure.state(["alternate"]), add="+")
    disclosure.bind("<FocusOut>", lambda _event: disclosure.state(["!alternate"]), add="+")
    _return_invokes(disclosure)

    refresh_button = ttk.Button(header_row, text="Refresh activity", style="Quiet.TButton")
    refresh_button.configure(padding=(dialog.px(5), 0))
    _apply_icon(dialog, refresh_button, "Refresh", icon_only=True, size=14,
                tooltip_text="Refresh activity", on_glass=True)
    refresh_button.accessible_name = "Refresh activity"
    refresh_button.pack(side="right", padx=(dialog.px(4), 0))
    _return_invokes(refresh_button)

    # Bounded scrollable drawer opened below header_row on click.
    section = ttk.Frame(frame)
    summary_gap = dialog.px(4)
    status = dialog.text("Loading…", style="Muted.TLabel", gap=4, parent=section)
    drawer_host = ttk.Frame(section)
    drawer_host.pack(fill="x")
    max_drawer_h = dialog.px(126)
    drawer_canvas = Canvas(drawer_host, borderwidth=0, highlightthickness=0, takefocus=False,
                           background=dialog.theme.colors["bg"], height=1)
    dialog.window.palette_fields.append((drawer_canvas, "bg", False))
    drawer_canvas.pack(side="left", fill="x", expand=True)
    drawer_scroll = ttk.Scrollbar(drawer_host, orient="vertical", command=drawer_canvas.yview)
    container = ttk.Frame(drawer_canvas)
    drawer_inner_id = drawer_canvas.create_window(0, 0, window=container, anchor="nw")
    indent = dialog.px(12)
    reveal_key = None
    list_size = (0, 0)
    wrap_width = 0

    def _child_wrap(width):
        # Canvas width already excludes the packed scrollbar.
        return max(1, width - 2 * indent - dialog.px(2))

    def _reveal_child(key):
        holder = child_frames.get(key)
        if holder is None or not drawer_canvas.winfo_ismapped():
            return
        drawer_canvas.update_idletasks()
        if not holder.winfo_exists():
            return
        bounds = drawer_canvas.bbox(drawer_inner_id)
        if not bounds:
            return
        top = bounds[1] + holder.winfo_y()
        bottom = top + holder.winfo_height()
        visible_h = drawer_canvas.winfo_height()
        if bounds[3] - bounds[1] > visible_h:
            # Keep the group's header in view whenever it fits with the child.
            # Scroll to that row boundary, even near the end of the drawer.
            header_y = bounds[1] + group_buttons[key].winfo_y()
            offset = header_y if bottom - header_y <= visible_h else top
            end = max(bounds[3], offset + visible_h)
            drawer_canvas.configure(scrollregion=(*bounds[:3], end))
            drawer_canvas.yview_moveto((offset - bounds[1]) / max(1, end - bounds[1]))

    def _drawer_viewport(event):
        nonlocal wrap_width
        if event.width == wrap_width:
            return
        wrap_width = event.width
        if container.winfo_width() != event.width:
            drawer_canvas.itemconfigure(drawer_inner_id, width=event.width)
        for holder in child_frames.values():
            for child in holder.winfo_children():
                if "wraplength" in child.keys():
                    child.configure(wraplength=_child_wrap(event.width))
        if reveal_key is not None:
            drawer_canvas.after_idle(_reveal_child, reveal_key)

    def _drawer_height():
        budget = max(1, max_drawer_h - status.winfo_reqheight() - summary_gap)
        target_h = max(1, min(budget, container.winfo_reqheight()))
        if int(drawer_canvas.cget("height")) != target_h:
            drawer_canvas.configure(height=target_h)

    def _drawer_layout(event):
        nonlocal list_size
        size = event.width, event.height
        if size != list_size:
            list_size = size
            drawer_canvas.configure(scrollregion=(0, 0, *size))
        _drawer_height()

    def _summary_layout(event):
        status.configure(wraplength=max(1, event.width - dialog.px(2)))
        _drawer_height()

    def _drawer_yscroll(first, last):
        drawer_scroll.set(first, last)
        needed = float(first) > 0 or float(last) < 1
        if needed and not drawer_scroll.winfo_manager():
            drawer_scroll.pack(side="right", fill="y", before=drawer_canvas)
        elif not needed and drawer_scroll.winfo_manager():
            drawer_scroll.pack_forget()

    def _drawer_wheel(event):
        nonlocal reveal_key
        if container.winfo_reqheight() > drawer_canvas.winfo_height():
            reveal_key = None
            steps = int(event.delta / 120) or (-1 if event.delta < 0 else 1)
            drawer_canvas.yview_scroll(-steps, "units")
            return "break"

    drawer_canvas.configure(yscrollcommand=_drawer_yscroll)
    drawer_canvas.bind("<Configure>", _drawer_viewport)
    container.bind("<Configure>", _drawer_layout)
    status.bind("<Configure>", _summary_layout)
    drawer_canvas.bind("<MouseWheel>", _drawer_wheel)
    container.bind("<MouseWheel>", _drawer_wheel)
    status.bind("<MouseWheel>", _drawer_wheel, add="+")

    def alive():
        return _alive(controller, "thread", dialog) and controller.backend is backend

    section_open = [False]
    expanded = set()
    last_model = None
    history = None
    visible_runs = set()
    group_buttons = {}
    child_frames = {}
    detail_request = None

    def clear():
        nonlocal history, last_model, visible_runs, reveal_key, detail_request
        detail_request = None
        history = last_model = reveal_key = None
        visible_runs = set()
        expanded.clear()
        for widget in (*group_buttons.values(), *child_frames.values()):
            widget.destroy()
        group_buttons.clear()
        child_frames.clear()
        status.configure(text="")
        if section_open[0]:
            toggle_section()

    def set_history(transcript):
        nonlocal history, visible_runs
        history = transcript
        runs = {frame["run"] for frame in history.frames if frame.get("run")}
        changed = runs != visible_runs
        visible_runs = runs
        if last_model is None:
            apply_transcript(history)
        elif changed:
            render(last_model)
        else:
            apply_transcript(thread_presenter.place_activity(history, last_model["groups"], expanded))

    def toggle(key):
        nonlocal reveal_key
        if key in expanded:
            expanded.discard(key)
            if reveal_key == key:
                reveal_key = None
        else:
            expanded.add(key)
        if last_model is not None:
            render(last_model)
            if key in expanded:
                if key in visible_runs and reveal is not None:
                    reveal(key)
                elif key in child_frames:
                    reveal_key = key
                    _reveal_child(key)

    def _disclosure_text():
        arrow = "▾" if section_open[0] else "▸"
        model = last_model
        if not model or not model["count"]:
            return f"{arrow} Delegated activity"
        turns = len(model["groups"])
        return (f"{arrow} {model['count']} delegated run{'s' if model['count'] != 1 else ''}"
                f" · {turns} turn{'s' if turns != 1 else ''}")

    def toggle_section():
        nonlocal reveal_key
        section_open[0] = not section_open[0]
        disclosure.configure(text=_disclosure_text())
        if section_open[0]:
            section.pack(fill="x", pady=(dialog.px(4), 0))
        else:
            section.pack_forget()
            reveal_key = None

    def render(model):
        nonlocal expanded, last_model
        if not alive():
            return
        last_model = model
        expanded = thread_activity.reconcile_expansion(expanded, model["groups"])
        if history is not None:
            apply_transcript(thread_presenter.place_activity(history, model["groups"], expanded))
        status.configure(text=model["note"])
        _drawer_height()
        disclosure.configure(text=_disclosure_text())
        # Update in place: reconfiguring a group button and packing/hiding its child
        # frame keeps keyboard focus on the toggled button instead of destroying it.
        for key in group_buttons.keys() - {g["key"] for g in model["groups"]}:
            group_buttons.pop(key).destroy()
            if key in child_frames:
                child_frames.pop(key).destroy()
        for group in model["groups"]:
            key = group["key"]
            count = len(group["children"])
            action = "Collapse" if key in expanded else "Expand"
            location = " in transcript" if key in visible_runs else " here"
            label = f"{action} {group['label']} · {count} run{'s' if count != 1 else ''}{location}"
            header = group_buttons.get(key)
            if header is None:
                header = group_buttons[key] = ttk.Button(container, text=label,
                                                         style="SpeakerOutput.TButton",
                                                         command=lambda k=key: toggle(k))
                header.bind("<FocusIn>", lambda _event, b=header: b.state(["alternate"]), add="+")
                header.bind("<FocusOut>", lambda _event, b=header: b.state(["!alternate"]), add="+")
                header.bind("<MouseWheel>", _drawer_wheel, add="+")
                _return_invokes(header)
                header.pack(fill="x", pady=dialog.px(1))
            else:
                header.configure(text=label)
            if key in expanded and key not in visible_runs:
                holder = child_frames.get(key)
                if holder is None:
                    holder = child_frames[key] = ttk.Frame(container)
                    holder.bind("<MouseWheel>", _drawer_wheel, add="+")
                    # Pack the child frame directly after its own header so an
                    # expanded group never renders below a later group's button.
                    holder.pack(fill="x", after=header)
                for child in holder.winfo_children():
                    child.destroy()
                avail = drawer_canvas.winfo_width()
                wrap = _child_wrap(avail if avail > 1 else dialog.width() - dialog.px(44))
                for record in group["children"]:
                    line_txt = thread_activity.child_line(record)
                    if isinstance(record, dict) and record.get("thread") and on_subagent_click is not None:
                        row_btn = ttk.Button(
                            holder, text="↗ " + line_txt, style="Quiet.TButton",
                            command=lambda r=record: on_subagent_click(r),
                        )
                        _return_invokes(row_btn)
                        row_btn.bind("<MouseWheel>", _drawer_wheel, add="+")
                        row_btn.pack(fill="x", anchor="w", padx=indent, pady=dialog.px(1))
                    else:
                        row_lbl = ttk.Label(holder, text=line_txt,
                                            style="Muted.TLabel", wraplength=wrap, justify="left")
                        row_lbl.bind("<MouseWheel>", _drawer_wheel, add="+")
                        row_lbl.pack(anchor="w", padx=indent, pady=dialog.px(1))
            elif key in child_frames:
                child_frames.pop(key).destroy()

    def refresh():
        nonlocal detail_request
        if not alive() or not permitted():
            return
        if backend is None:
            render(thread_activity.build([], unavailable=True))
            return
        request = detail_request = object()

        def show(payload):
            if not alive() or not permitted() or request is not detail_request:
                return
            if on_detail is not None:
                on_detail(payload)
            subagents = thread_activity.parse_subagents(payload, origin, thread)
            render(thread_activity.build(subagents, unavailable=(subagents is None)))

        def failed(_exc):
            if not alive() or not permitted() or request is not detail_request:
                return
            render(thread_activity.build([], unavailable=True))

        controller.submit(controller.readers, lambda: backend.t3_detail(origin, thread),
                          show, failed, show_scope_notice=False)

    disclosure.configure(command=toggle_section)
    refresh_button.configure(command=refresh)
    refresh()
    return set_history, toggle, refresh, clear


class ComposerRow:
    """The per-thread draft field and Send control.

    The draft and destination come from a ``threads.Composer`` backed by the
    controller's shared drafts and pending-send registries, so switching away to
    another thread leaves this thread's text, target and unresolved idempotency
    key intact. The send flow is delegated to ``thread_presenter.SendController``:
    the exact text, target and revision are frozen when Send is clicked, so an
    edit (typed or pasted) during the asynchronous access check neither changes
    what is sent nor gets erased by a late acknowledgment.
    """

    def __init__(self, dialog, controller, origin, thread, *, session=None, on_outcome=None, parent=None):
        self.dialog = dialog
        self.controller = controller
        self.origin, self.thread = origin, thread
        self.session = session
        composer = threads.Composer(controller.backend, origin, thread,
                                    drafts=controller.thread_drafts,
                                    receipts=bool(controller.state.get("delivery_receipts")),
                                    pending=controller.thread_sends)
        self.presenter = thread_presenter.SendController(controller.backend, origin, thread,
                                                         composer=composer)
        self.on_outcome = on_outcome
        self.busy = False
        self.access_denied = False
        self.real_theme = _has_real_theme(dialog)
        self.photos = []            # list of (filename, pil_image, thumb_photo)
        self.photo_attempt = None   # frozen UUID v4 across uncertain photo retries
        self.send_mode = "queue"
        self.available_modes = ["queue"]

        destination = controller.full_recipient(controller.dictation_card(origin, thread, session))
        bar = ttk.Frame(parent if parent is not None else dialog.body)
        bar.pack(fill="x", pady=(dialog.px(6), 0))
        real_theme = self.real_theme
        if real_theme:
            dialog.theme.rule(bar, pady=(0, dialog.px(6)))
        full_dest = "To " + destination
        if real_theme:
            dest_label = ttk.Label(bar, text=full_dest, style="Muted.TLabel", anchor="w")
            dest_label.accessible_name = full_dest
            dest_label.pack(fill="x", anchor="w")
            if dialog.host is not None:
                dialog.host.tray.tooltip(dest_label, full_dest)

            def _fit_dest(event=None):
                width = dest_label.winfo_width()
                if width <= 1:
                    width = max(dialog.px(180), dialog.width() - dialog.px(32))
                trimmed = _trim_px(full_dest, max(dialog.px(60), width - dialog.px(2)), dialog.theme.meta_font)
                if dest_label.cget("text") != trimmed:
                    dest_label.configure(text=trimmed)

            dest_label.bind("<Configure>", _fit_dest, add="+")
            _fit_dest()
        else:
            dialog.text(full_dest, style="Muted.TLabel", parent=bar)
        from tkinter import StringVar

        self.photo_strip = ttk.Frame(bar) if real_theme else None

        # The field sits on its own full-width row, and Dictate/Send on a second
        # row, so neither button is ever crushed to a single letter on a narrow or
        # scaled panel. Dictate precedes Send in widget creation (Tab) order.
        self.draft_value = StringVar(master=bar, value=self.presenter.text)
        self.entry = ttk.Entry(bar, textvariable=self.draft_value,
                               font=dialog.theme.dialog_field_font)
        self.entry.accessible_name = f"Reply to {destination}"
        self.entry.pack(fill="x", pady=(dialog.px(4), 0))
        _entry_hint(dialog, self.entry, self.draft_value, "Write a message…")

        buttons = ttk.Frame(bar)
        buttons.pack(fill="x", pady=(dialog.px(6), 0))
        self.feedback = ttk.Label(buttons, text="", style="Muted.TLabel", anchor="w")
        self.attach_button = None
        self.mode_button = None
        if real_theme:
            self.attach_button = ttk.Button(buttons, text="+ Photo", style="Quiet.TButton",
                                            command=self.attach_clicked)
            self.attach_button.configure(padding=(dialog.px(6), 0))
            _apply_icon(dialog, self.attach_button, "Photo", icon_only=True, size=15,
                        tooltip_text="Attach photos (up to 4)", on_glass=True)
            self.attach_button.accessible_name = "Attach photo"
            self.attach_button.pack(side="left")
            _return_invokes(self.attach_button)
            self.mode_button = ttk.Button(buttons, text="Queue ▾", style="Quiet.TButton",
                                          command=self._choose_mode)
            self.mode_button.configure(padding=(dialog.px(8), 0))
            self.mode_button.accessible_name = "Send mode"
            _return_invokes(self.mode_button)
            self.entry.bind("<Control-v>", self._on_paste)
            self.entry.bind("<Control-V>", self._on_paste)

        self.dictate_button = ttk.Button(buttons, text="Dictate", command=self.dictate_clicked)
        self.dictate_button.accessible_name = f"Dictate to {destination}"
        self.send_button = ttk.Button(buttons, text="Send", command=self.send_clicked,
                                      style="Primary.TButton")
        self.send_button.accessible_name = f"Send to {destination}"
        if real_theme:
            self.dictate_button.configure(padding=(dialog.px(10), 0))
            self.send_button.configure(padding=(dialog.px(12), 0))
            _apply_icon(dialog, self.dictate_button, "Dictate", size=14, ink="muted", gap=4)
            _apply_icon(dialog, self.send_button, "Send", size=14, ink="on_accent", gap=5)
        self.send_button.pack(side="right", padx=(dialog.px(6), 0))
        self.dictate_button.pack(side="right")
        _return_invokes(self.send_button)
        _return_invokes(self.dictate_button)
        self.entry.bind("<Return>", lambda _event: self.send_clicked() or "break")
        try:
            access_wrap = max(dialog.px(180), dialog.width() - dialog.px(32))
        except Exception:
            access_wrap = dialog.px(356)
        self.access_note_label = ttk.Label(bar, text="", style="Error.TLabel", justify="left",
                                           wraplength=access_wrap)

        def draft_changed(*_args):
            self.photo_attempt = None
            self.presenter.edit(self.draft_value.get())

        trace = self.draft_value.trace_add("write", draft_changed)
        self.entry.bind("<Destroy>", lambda _event: self.draft_value.trace_remove("write", trace), add="+")

    def _alive(self):
        return _alive(self.controller, "thread", self.dialog)

    def set_access_denied(self, denied):
        self.access_denied = denied
        for widget in (self.entry, self.attach_button, self.mode_button, self.dictate_button, self.send_button):
            if widget is not None:
                widget.configure(state="disabled" if denied or widget is self.send_button and self.busy else "normal")

    def _notice(self, message):
        if not self._alive():
            return
        self.feedback.configure(text=message)
        if message and not self.feedback.winfo_manager():
            self.feedback.pack(side="left", fill="x", expand=True, padx=(0, self.dialog.px(6)))
        elif not message and self.feedback.winfo_manager():
            self.feedback.pack_forget()

    def set_access_note(self, note):
        """Show a persistent read-only/unavailable note probed on open.

        Rendered in the prominent error style — not the faint muted feedback line —
        so a read-only thread is not mistaken for an ordinary send confirmation.
        """
        if not note:
            return
        self.access_note_label.configure(text=note)
        if not self.access_note_label.winfo_manager():
            self.access_note_label.pack(fill="x", anchor="w", pady=(self.dialog.px(4), 0))

    def voice_recording(self, active):
        label = "Stop" if active else "Dictate"
        if self.dictate_button.cget("text") != label:
            self.dictate_button.configure(text=label)
            if self.real_theme:
                _apply_icon(self.dialog, self.dictate_button, "Stop" if active else "Dictate",
                            size=14, ink="danger" if active else "muted", gap=4)
            target = self.controller.full_recipient(
                self.controller.dictation_card(self.origin, self.thread, self.session))
            self.dictate_button.accessible_name = "Stop dictation" if active else f"Dictate to {target}"

    def set_t3_actions(self, actions):
        if not self.real_theme or self.mode_button is None:
            return
        modes = [m for m in ("queue", "steer", "restart") if m in (actions or ())]
        self.available_modes = modes or ["queue"]
        if self.send_mode not in self.available_modes:
            self.send_mode = "queue"
        self._sync_mode_ui()

    def _sync_mode_ui(self):
        if not self.real_theme or self.mode_button is None:
            return
        labels = {"queue": "Queue", "steer": "Steer", "restart": "Restart"}
        if len(self.available_modes) > 1 and not self.photos:
            self.mode_button.configure(text=f"{labels.get(self.send_mode, 'Queue')} ▾")
            if not self.mode_button.winfo_manager():
                self.mode_button.pack(side="left", padx=(self.dialog.px(4), 0))
        elif self.mode_button.winfo_manager():
            self.mode_button.pack_forget()
        send_text = {"steer": "Steer", "restart": "Restart"}.get(self.send_mode, "Send")
        if self.photos:
            send_text = "Send photo" if len(self.photos) == 1 else f"Send ({len(self.photos)})"
        self.send_button.configure(text=send_text)

    def _choose_mode(self):
        if self.access_denied or not self.real_theme or self.dialog.host is None or len(self.available_modes) <= 1:
            return
        labels = {"queue": "Queue (send after turn)", "steer": "Steer (mid-turn update)", "restart": "Restart turn"}
        entries = []
        for m in self.available_modes:
            def _pick(chosen=m):
                self.send_mode = chosen
                self._sync_mode_ui()
            entries.append((labels[m], _pick))
        self.dialog.host.tray.dropdown(self.mode_button, entries, active_label=labels.get(self.send_mode))

    def _add_pil_image(self, img, name="Photo"):
        if len(self.photos) >= 4:
            self._notice("Up to 4 photos can be sent at once.")
            return False
        try:
            from PIL import Image, ImageOps, ImageTk

            clean = ImageOps.exif_transpose(img).convert("RGBA")
            thumb = clean.copy()
            side = self.dialog.px(44)
            thumb.thumbnail((side, side), Image.Resampling.LANCZOS)
            photo = ImageTk.PhotoImage(thumb, master=self.photo_strip)
            self.photos.append((name, clean, photo))
            self.photo_attempt = None
            self._render_photos()
            return True
        except Exception:
            self._notice("Couldn’t read that image.")
            return False

    def _render_photos(self):
        if self.photo_strip is None:
            return
        from tkinter import Label
        from .markdown_view import open_lightbox

        for child in self.photo_strip.winfo_children():
            child.destroy()
        if not self.photos:
            if self.photo_strip.winfo_manager():
                self.photo_strip.pack_forget()
            self._sync_mode_ui()
            return
        if not self.photo_strip.winfo_manager():
            self.photo_strip.pack(fill="x", pady=(self.dialog.px(4), 0), before=self.entry)
        for idx, (name, pil_img, thumb_photo) in enumerate(self.photos):
            cell = ttk.Frame(self.photo_strip, style="Surface.TFrame", padding=self.dialog.px(2))
            cell.pack(side="left", padx=(0, self.dialog.px(6)))
            lbl = Label(cell, image=thumb_photo, bd=0, cursor="hand2",
                        background=self.dialog.theme.colors["card"])
            lbl.bind("<Button-1>", lambda _e, im=pil_img, n=name: open_lightbox(self.dialog, im, title=n))
            lbl.pack(side="left")
            rm = ttk.Button(cell, text="×", style="Quiet.TButton",
                            command=lambda i=idx: self._remove_photo(i))
            rm.configure(padding=(self.dialog.px(3), 0))
            rm.accessible_name = f"Remove {name}"
            rm.pack(side="left")
        ttk.Label(self.photo_strip, text=f"{len(self.photos)}/4", style="Muted.TLabel").pack(side="left", padx=self.dialog.px(4))
        self._sync_mode_ui()

    def _remove_photo(self, index):
        if not self.busy and not self.access_denied and 0 <= index < len(self.photos):
            self.photos.pop(index)
            self.photo_attempt = None
            self._render_photos()

    def attach_clicked(self):
        if not self.real_theme or self.busy or self.access_denied:
            return
        if len(self.photos) >= 4:
            self._notice("Up to 4 photos can be sent at once.")
            return
        from pathlib import Path
        from tkinter import filedialog
        from PIL import Image

        paths = filedialog.askopenfilenames(
            parent=self.dialog.window,
            title="Attach photos",
            filetypes=[("Images", "*.png *.jpg *.jpeg *.webp *.bmp *.gif"), ("All files", "*.*")],
        )
        for raw_path in (paths or ())[: 4 - len(self.photos)]:
            try:
                p = Path(raw_path)
                with Image.open(p) as opened:
                    self._add_pil_image(opened.copy(), name=p.name)
            except Exception:
                self._notice("One or more selected files could not be opened as an image.")

    def _on_paste(self, _event=None):
        if not self.real_theme or self.busy or self.access_denied:
            return None
        try:
            from pathlib import Path
            from PIL import Image, ImageGrab

            clip = ImageGrab.grabclipboard()
        except Exception:
            return None
        if clip is None:
            return None
        if hasattr(clip, "size") and hasattr(clip, "convert"):
            self._add_pil_image(clip, name="Clipboard image")
            return "break"
        if isinstance(clip, list):
            added = False
            for item in clip:
                p = Path(str(item))
                if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif") and p.is_file():
                    try:
                        with Image.open(p) as opened:
                            if self._add_pil_image(opened.copy(), name=p.name):
                                added = True
                    except Exception:
                        pass
            if added:
                return "break"
        return None

    def dictate_clicked(self):
        if self.access_denied:
            return
        # Keep the typed draft while the shared voice review handles this thread.
        self.controller.dictate_to_thread(self.origin, self.thread, session=self.session,
                                          alive=self._alive)

    def send_clicked(self):
        if self.busy or self.access_denied:
            return
        controller = self.controller
        backend = controller.backend
        if self.photos:
            if backend is None or controller.reachable is not True:
                self._notice("Connect Hearwire before sending.")
                return
            import uuid
            from .markdown_view import compress_photos_for_t3

            pil_list = [img for _, img, _ in self.photos]
            caption = self.entry.get().strip()
            revision = self.presenter.revision
            if self.photo_attempt is None:
                self.photo_attempt = str(uuid.uuid4())
            attempt = self.photo_attempt
            self.busy = True
            self.send_button.configure(state="disabled")

            def send_photos():
                jpegs = compress_photos_for_t3(pil_list)
                return backend.t3_photo(self.origin, self.thread, jpegs, caption=caption, attempt=attempt)

            def photos_done(_res):
                self.busy = False
                if not self._alive():
                    return
                self.send_button.configure(state="disabled" if self.access_denied else "normal")
                self.photos.clear()
                self.photo_attempt = None
                self._render_photos()
                if self.presenter.revision == revision:
                    self.draft_value.set("")
                self._notice("Photo sent." if len(pil_list) == 1 else f"{len(pil_list)} photos sent.")
                if self.on_outcome is not None:
                    self.on_outcome()

            def photos_failed(exc):
                self.busy = False
                if not self._alive():
                    return
                self.send_button.configure(state="disabled" if self.access_denied else "normal")
                self._notice(str(exc) if isinstance(exc, BackendError) and getattr(exc, "args", None)
                             else "Couldn’t send photo. Try again.")

            controller.submit(controller.control, send_photos, photos_done, photos_failed)
            return

        if self.real_theme and self.send_mode in ("steer", "restart"):
            text = self.entry.get().strip()
            if not text:
                self._notice("Type a message first.")
                return
            if backend is None or controller.reachable is not True:
                self._notice("Connect Hearwire before sending.")
                return
            mode = self.send_mode
            self.busy = True
            self.send_button.configure(state="disabled")

            def mode_done(_res):
                self.busy = False
                if not self._alive():
                    return
                self.send_button.configure(state="disabled" if self.access_denied else "normal")
                if self.entry.get().strip() == text:
                    self.entry.delete(0, "end")
                self.send_mode = "queue"
                self._sync_mode_ui()
                self._notice("Steered." if mode == "steer" else "Turn restarted.")
                if self.on_outcome is not None:
                    self.on_outcome()

            def mode_failed(exc):
                self.busy = False
                if not self._alive():
                    return
                self.send_button.configure(state="disabled" if self.access_denied else "normal")
                self._notice(str(exc) if isinstance(exc, BackendError) and getattr(exc, "args", None)
                             else "The action could not be sent.")

            controller.submit(
                controller.control,
                lambda: backend.t3_action(self.origin, self.thread, mode, text=text),
                mode_done, mode_failed,
            )
            return

        activation = self.presenter.activate(self.entry.get())
        if activation is None:
            self._notice("Type a message first.")
            return
        if backend is None or controller.reachable is not True:
            self._notice("Connect Hearwire before sending.")
            return
        self.busy = True
        self.send_button.configure(state="disabled")

        def done(outcome):
            self.busy = False
            if not self._alive():
                return
            self.send_button.configure(state="disabled" if self.access_denied else "normal")
            message, clear = self.presenter.finish(activation, outcome,
                                                   entry_text=self.entry.get())
            if clear:
                self.entry.delete(0, "end")
            self._notice(message)
            if outcome.status != "refused" and self.on_outcome is not None:
                self.on_outcome()

        def failed(exc):
            self.busy = False
            if not self._alive():
                return
            self.send_button.configure(state="disabled" if self.access_denied else "normal")
            self._notice(str(exc) if isinstance(exc, BackendError) and getattr(exc, "args", None)
                         else "The message could not be sent.")

        controller.submit(controller.readers, lambda: self.presenter.run(activation), done, failed)


class ReplayControl:
    """The Replay/Stop control on one thread's detail page.

    It loads the thread's available spoken replies once on entry and, on the user's
    explicit click, plays the latest one on this PC — never on opening, refresh,
    switching or reconnect. It holds the paired backend and the reviewed identity
    captured on entry, freezes the exact clip id at the click, and hands it to the
    app's single audition worker, so Stop, a window close and a pairing replacement
    all silence it. The widget wiring is a static check on this host; the download,
    validation and playback decision live in ``thread_presenter.ReplayController``
    and ``backend`` and are driven by the GUI-free suite.
    """

    def __init__(self, dialog, controller, backend, origin, thread, alive, button, note):
        self.dialog = dialog
        self.controller = controller
        self.backend = backend
        self.origin = origin
        self.thread = thread
        self.alive = alive
        self.button = button
        self.note = note
        self.clip = None
        self.controller.thread_replay = self
        button.configure(command=self.click)
        self.load()

    def _note(self, message):
        if not self.alive():
            return
        self.note.configure(text=message)
        if message and not self.note.winfo_manager():
            self.note.pack(fill="x", anchor="w", pady=(0, self.dialog.px(4)))
        elif not message and self.note.winfo_manager():
            self.note.pack_forget()

    def _button(self, *, text, enabled, name):
        self.button.configure(state="normal" if enabled else "disabled", text=text)
        _apply_icon(self.dialog, self.button, "Stop" if text == "Stop" else "Replay",
                    size=13, ink="danger" if text == "Stop" else "muted", gap=4)
        self.button.accessible_name = name

    def load(self):
        if self.backend is None:
            self._note("Connect Hearwire before replaying a spoken reply.")
            return

        def run():
            return thread_presenter.available_reply(self.backend, self.origin, self.thread)

        def done(clip):
            if not self.alive():
                return
            self.clip = clip
            if clip is None:
                self._note("No spoken reply is available to replay on this PC.")
                self._button(text="Replay", enabled=False,
                             name="No spoken reply to replay on this PC")
            else:
                self._note("")
                self._button(text="Replay on this PC", enabled=True,
                             name=f"Replay the spoken reply for {self.thread} on this PC")

        def failed(_exc):
            if not self.alive():
                return
            self.clip = None
            self._note("Couldn't load the reply to replay on this PC.")
            self._button(text="Replay", enabled=False,
                         name="Couldn't load the spoken reply to replay on this PC")

        self.controller.submit(self.controller.readers, run, done, failed, show_scope_notice=False)

    def click(self):
        if self.clip is None or not self.alive():
            return
        self.controller.replay_reply(self)

    def preview_changed(self):
        if not self.alive() or self.clip is None:
            return
        playing = self.controller.preview_id == self.clip["id"]
        self._button(text="Stop" if playing else "Replay on this PC", enabled=True,
                     name=("Stop the spoken reply" if playing else
                           f"Replay the spoken reply for {self.thread} on this PC"))

    def preview_failed(self, error):
        if not self.alive():
            return
        message = str(error) if getattr(error, "args", None) else "The reply could not be played on this PC."
        self._note(message)
        self._button(text="Replay on this PC", enabled=True,
                     name=f"Replay the spoken reply for {self.thread} on this PC")

    def close(self):
        if self.controller.thread_replay is self:
            self.controller.thread_replay = None
        if self.clip is not None and self.controller.preview_id == self.clip["id"]:
            self.controller.stop_preview()


def open_new_thread(controller):
    """Start a thread on a permitted machine with a reviewed project/agent/model.

    The machine picker is the hub's permitted set (``/v1/machines``); the project,
    agent and model pickers come from the selected machine's catalog. ``Start`` is
    disabled until a valid selection is loaded, and the returned identity is bound
    to the selected origin so the new thread opens with its real title and machine.
    """
    key = "new_thread"
    dialog = controller.dialog(key, "New thread", scroll=True, close=lambda: controller.dismiss(key))

    from tkinter import StringVar

    dialog.text("Start a thread with the first message as its title.", style="Muted.TLabel", gap=6)
    first_msg = StringVar(master=dialog.body, value="")
    entry = ttk.Entry(dialog.body, textvariable=first_msg, font=dialog.theme.dialog_field_font)
    entry.accessible_name = "First message"
    entry.pack(fill="x", pady=(0, dialog.px(10)))
    _entry_hint(dialog, entry, first_msg, "What would you like to work on?")

    dialog.text("Machine", style="Section.TLabel", gap=2)
    machine_box = dialog.combobox(state="readonly")
    machine_box.accessible_name = "Machine"
    machine_box.pack(fill="x", pady=(0, dialog.px(8)))
    dialog.text("Project", style="Section.TLabel", gap=2)
    project_box = dialog.combobox(state="readonly")
    project_box.accessible_name = "Project"
    project_box.pack(fill="x", pady=(0, dialog.px(8)))
    dialog.text("Agent", style="Section.TLabel", gap=2)
    agent_box = dialog.combobox(state="readonly")
    agent_box.accessible_name = "Agent"
    agent_box.pack(fill="x", pady=(0, dialog.px(8)))
    dialog.text("Model", style="Section.TLabel", gap=2)
    model_box = dialog.combobox(state="readonly")
    model_box.accessible_name = "Model"
    model_box.pack(fill="x", pady=(0, dialog.px(10)))

    summary_box = ttk.Frame(dialog.body, style="Surface.TFrame", padding=(dialog.px(12), dialog.px(9)))
    summary_box.pack(fill="x", pady=(0, dialog.px(4)))
    review = ttk.Label(summary_box, text="Checking what this PC can start…", style="SurfaceMeta.TLabel",
                       justify="left", wraplength=max(dialog.px(160), dialog.width() - dialog.px(68)))
    review.pack(fill="x", anchor="w")

    state = {"machines": None, "machine": None, "catalog": None, "options": None,
             "selection": None, "attempt": None, "busy": False,
             "machine_entries": [], "project_entries": [], "agent_entries": [],
             "model_entries": [], "models_by_agent": {}}

    def alive():
        return _alive(controller, key, dialog)

    def _choice_name(d):
        return (d.get("name") or d.get("id") or d.get("instance") or "") if isinstance(d, dict) else str(d)

    def _entries(rows, label):
        return [(label(row), row) for row in rows]

    def _set_box(box, entries):
        box.configure(values=[label for label, _ in entries])
        box.set(entries[0][0] if entries else "")
        return entries

    def _set_start(enabled):
        start_button.configure(state="normal" if enabled else "disabled")

    def review_selection():
        selection = state["selection"]
        if selection is None:
            review.configure(text="This machine cannot start a thread from this PC.")
            return
        project, agent, model = selection
        review.configure(text=" · ".join(part for part in (
            threads.machine_label(state["machine"]), _choice_name(project),
            _choice_name(agent), _choice_name(model)) if part))

    def _selected_by_label(entries, box):
        label = box.get()
        for entry_label, obj in entries:
            if entry_label == label:
                return obj
        return entries[0][1] if entries else None

    def _select_choice():
        project = _selected_by_label(state["project_entries"], project_box)
        agent = _selected_by_label(state["agent_entries"], agent_box)
        model = _selected_by_label(state["model_entries"], model_box)
        state["selection"] = (project, agent, model) if (project and agent and model) else None
        review_selection()
        _set_start(state["selection"] is not None)

    def populate_choices():
        projects, agents, models_by_agent = threads.picker_options(state["options"] or [])
        state["models_by_agent"] = models_by_agent
        state["project_entries"] = _set_box(project_box, _entries(projects, _choice_name))
        state["agent_entries"] = _set_box(agent_box, _entries(agents, _choice_name))
        state["model_entries"] = _set_box(model_box,
                                          _entries(models_by_agent.get(agents[0].get("instance"), []) if agents else [],
                                                   _choice_name))
        if not agents or not state["model_entries"]:
            state["selection"] = None
            review.configure(text="This machine cannot start a thread from this PC.")
            _set_start(False)
            return
        _select_choice()

    def agent_changed(_event):
        agent = _selected_by_label(state["agent_entries"], agent_box)
        state["model_entries"] = _set_box(
            model_box, _entries(state["models_by_agent"].get(agent.get("instance"), []) if agent else [],
                                _choice_name))
        _select_choice()

    def choice_changed(_event):
        _select_choice()

    def machine_changed(_event):
        machine = _selected_by_label(state["machine_entries"], machine_box)
        if machine is None or machine is state["machine"]:
            return
        state["machine"] = machine
        state["catalog"] = None
        state["options"] = None
        state["selection"] = None
        state["attempt"] = None
        _set_start(False)
        review.configure(text="Checking what this machine can start…")
        load_catalog(machine)

    machine_box.bind("<<ComboboxSelected>>", machine_changed)
    project_box.bind("<<ComboboxSelected>>", choice_changed)
    agent_box.bind("<<ComboboxSelected>>", agent_changed)
    model_box.bind("<<ComboboxSelected>>", choice_changed)

    def load_catalog(machine):
        backend = controller.backend
        if backend is None or controller.reachable is not True:
            review.configure(text="Connect Hearwire before starting a thread.")
            _set_start(False)
            return

        def run():
            return backend.machine_catalog(machine["origin"])

        def loaded(catalog):
            if not alive() or state["machine"] is not machine:
                return
            state["catalog"] = catalog
            try:
                state["options"] = threads.catalog_options(catalog)
            except BackendError as exc:
                state["options"] = None
                state["selection"] = None
                review.configure(text=str(exc))
                _set_start(False)
                return
            populate_choices()

        def failed(exc):
            if not alive() or state["machine"] is not machine:
                return
            state["catalog"] = None
            state["options"] = None
            state["selection"] = None
            review.configure(text=str(exc) if isinstance(exc, BackendError) and getattr(exc, "args", None)
                             else "This machine cannot start a thread.")
            _set_start(False)

        controller.submit(controller.readers, run, loaded, failed)

    def load_machines():
        backend = controller.backend
        if backend is None or controller.reachable is not True:
            review.configure(text="Connect Hearwire before starting a thread.")
            _set_start(False)
            return

        def run():
            return backend.machines()

        def loaded(machines):
            if not alive():
                return
            startable = threads.startable_machines(machines, controller.device)
            state["machines"] = startable
            state["machine_entries"] = _set_box(machine_box, _entries(startable, threads.machine_label))
            if not startable:
                review.configure(text="No machine on this hub can start a thread.")
                _set_start(False)
                return
            default = next((m for m in startable if m.get("origin") == controller.device), startable[0])
            state["machine"] = default
            labels = [entry_label for entry_label, _ in state["machine_entries"]]
            machine_box.current(labels.index(threads.machine_label(default)))
            load_catalog(default)

        def failed(exc):
            if not alive():
                return
            state["machines"] = None
            review.configure(text=str(exc) if isinstance(exc, BackendError) and getattr(exc, "args", None)
                             else "No machine on this hub can start a thread.")
            _set_start(False)

        controller.submit(controller.readers, run, loaded, failed)

    def start():
        if state["busy"] or state["selection"] is None:
            return
        message = entry.get().strip()
        if not message:
            review.configure(text="Type a first message.")
            return
        backend = controller.backend
        catalog = state["catalog"]
        machine = state["machine"]
        if backend is None or catalog is None or machine is None:
            review.configure(text="Connect Hearwire before starting a thread.")
            return
        try:
            fields = threads.start_request(catalog, machine["origin"], message,
                                           selection=state["selection"])
        except BackendError as exc:
            review.configure(text=str(exc))
            return
        # Reuse the unresolved attempt so a repeat never starts a second thread.
        attempt = state["attempt"]
        if attempt is None or attempt.fields != fields:
            attempt = threads.StartAttempt(backend, fields)
            state["attempt"] = attempt
        state["busy"] = True
        review.configure(text="Starting…")
        _set_start(False)

        def run():
            return attempt.start()

        def done(result):
            state["busy"] = False
            if not alive():
                return
            kind, value = result
            if kind == "created":
                project, agent, model = state["selection"]
                controller.dismiss(key)
                session = threads.started_session(value, message=message,
                                                  agent=_choice_name(agent),
                                                  machine=threads.machine_label(machine))
                controller.open_thread(value.get("origin", machine["origin"]), value.get("thread"),
                                       session=session)
            elif kind == "refused":
                state["attempt"] = None
                review.configure(text=value)
                _set_start(True)
            else:
                review.configure(text="Start unconfirmed. Check the agent before trying again.")
                _set_start(True)

        def failed_start(exc):
            state["busy"] = False
            if not alive():
                return
            review.configure(text=str(exc) if isinstance(exc, BackendError) and getattr(exc, "args", None)
                             else "The thread could not be started.")
            _set_start(True)

        controller.submit(controller.readers, run, done, failed_start)

    controls = dialog.actions(("Start", start), primary="Start")
    start_button = controls["Start"]
    _apply_icon(dialog, start_button, "New thread", size=13, ink="on_accent", gap=5)
    dialog.layout_actions("Start")
    start_button.configure(state="disabled")
    entry.bind("<Return>", lambda _event: start() or "break")
    dialog.window.preferred_focus = entry
    load_machines()
    return dialog.window
