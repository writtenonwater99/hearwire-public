"""Navigation and modal focus inside the tray's single Tk window."""
from tkinter import ttk


def inside(widget, page):
    return widget is not None and (widget is page or str(widget).startswith(f"{page}."))


class Pages:
    def __init__(self, tray, window):
        self.tray, self.window = tray, window
        self.container = ttk.Frame(window, style=window.panel_style)
        self.container.pack(fill="both", expand=True)
        self.home = ttk.Frame(self.container)
        self.home.bind("<Map>", self.mapped, add="+")
        self.home.pack(fill="both", expand=True)
        self.stack = [self.home]
        self.sheet = None
        self.notice = None
        self.voice_preview = None
        self.job = None
        self.focus = None
        self.wheel_page = None
        self.wheel_remainder = 0
        window.bind("<Tab>", self.tab)
        window.bind("<Shift-Tab>", self.tab)
        window.bind("<FocusIn>", self.reveal)
        window.bind("<MouseWheel>", self.wheel)

    @property
    def current(self):
        return self.stack[-1]

    def reveal(self, event):
        self.tray.activated = True
        dialog = getattr(self.sheet or self.current, "dialog", None)
        if dialog:
            dialog.reveal(event)

    def wheel(self, event):
        dialog = getattr(self.sheet or self.current, "dialog", None)
        scroll_body = (getattr(dialog, "scroll_body", None) or dialog.body) if dialog else None
        if dialog and dialog.scroller and (inside(event.widget, scroll_body) or event.widget is dialog.scroller):
            if self.wheel_page != str(dialog.scroller):
                self.wheel_page = str(dialog.scroller)
                self.wheel_remainder = 0
            total = self.wheel_remainder + event.delta
            steps = int(total / 120)
            self.wheel_remainder = total - 120 * steps
            if steps:
                dialog.scroller.yview_scroll(-steps, "units")

    def show_voice_preview(self, capture):
        composer = getattr(self.current, "voice_composer", None)
        if composer:
            composer.voice_recording(bool(capture and capture.dictation is not None
                                          and capture.target == (composer.origin, composer.thread)))
        if not capture or not capture.ready:
            if self.voice_preview is not None:
                self.voice_preview[0].destroy()
                self.voice_preview = None
            return
        if self.voice_preview is None:
            px = self.tray.root.theme.px
            strip = ttk.Frame(self.window, padding=(px(12), px(6)))
            level = ttk.Progressbar(strip, maximum=100, mode="determinate", length=px(40))
            level.pack(side="left", padx=(0, px(8)))
            label = ttk.Label(strip, style="Muted.TLabel", anchor="w", wraplength=px(220))
            label.pack(side="left", fill="x", expand=True)
            strip.pack(side="bottom", fill="x", before=self.container)
            self.voice_preview = strip, level, label
        _, level, label = self.voice_preview
        level.configure(value=round(100 * capture.level))
        label.configure(text=capture.partial or "Listening...")

    def mapped(self, event):
        if event.widget is self.focus:
            self.schedule()

    def create(self, key, title, close, *, staged=False):
        if not staged and key != "notice":
            self.tray.controller.suspend_wake()
        opener = self.window.focus_displayof()
        parent = self.container
        if key == "confirm":
            theme = self.tray.root.theme
            self.context_height = theme.px(54)
            self.scrim = ttk.Frame(parent, style="SheetContext.TFrame", takefocus=False)
            self.scrim.place(relwidth=1, relheight=1)
            self.scrim.lift()
            ttk.Label(self.scrim, text=getattr(self.current, "title_text", "Hearwire"),
                      anchor="w", style="SheetContext.TLabel", takefocus=False).place(
                          x=theme.px(16), height=self.context_height)
            self.current.pack_forget()
            parent = self.scrim
        page = ttk.Frame(parent, style="SheetContext.TFrame" if key == "confirm" else "TFrame")
        page.host, page.key, page.title_text, page.on_back = self, key, title, close
        page.opener, page.preferred_focus = opener, None
        page.bind("<Map>", self.mapped, add="+")
        if key != "notice":
            page.bind("<Configure>", lambda event: self.schedule() if event.widget is page else None)
        if staged:
            return page
        if key == "confirm":
            self.sheet = page
            page.place(relx=0, rely=1, relwidth=1, anchor="sw")
        elif key == "notice":
            self.notice = page
            self.place_notice()
        else:
            self.show(page)
            return page
        self.tray.root.after_idle(self.tray.update_window_mode)
        self.schedule(key != "notice")
        return page

    def show(self, page):
        page.opener = self.window.focus_displayof()
        self.current.pack_forget()
        self.stack.append(page)
        page.pack(fill="both", expand=True)
        self.place_notice()
        self.tray.root.after_idle(self.tray.update_window_mode)
        self.schedule(True)

    def schedule(self, focus=False):
        if focus:
            self.focus = self.sheet or self.current
        if self.job is None:
            self.job = self.window.after_idle(self.flush)

    def flush(self):
        self.job = None
        if self.tray.closed or self.tray.popup is None:
            return
        page = self.sheet or self.current
        if page is self.home:
            self.tray.controller.watch_recipients()
        self.place_notice()
        self.tray.fit_panel()
        title = "Hearwire" if page is self.home else f"Hearwire — {page.title_text}"
        if self.window.title() != title:
            self.window.title(title)
        self.tray.root.theme.annotate(page)
        if self.notice is not None:
            self.tray.root.theme.annotate(self.notice)
        if not self.tray.passive and self.focus is page and page.winfo_viewable() and not (getattr(page, "key", None) == "mic"
                                       and self.tray.controller.talk_press is not None):
            self.focus = None
            preferred = getattr(page, "preferred_focus", None)
            page.preferred_focus = None
            if preferred is not None and preferred.winfo_exists() and inside(preferred, page):
                if self.sheet is page:
                    preferred.focus_force()
                else:
                    preferred.focus_set()
            elif self.sheet is not None:
                self.tab()
            else:
                start = getattr(page, "dialog", None)
                first = (start.body if start else page).tk_focusNext()
                if inside(first, page):
                    first.focus_set()

    def tab(self, event=None):
        if self.sheet is None:
            if event is not None:
                self.tray.output_focus_kind(event, True)
            return None
        page = self.sheet
        current = event.widget if event else page
        forward = not event or not (event.state & 1)
        seen = set()
        while current is not None and current not in seen:
            seen.add(current)
            current = current.tk_focusNext() if forward else current.tk_focusPrev()
            if inside(current, page):
                current.focus_set()
                break
        return "break"

    def drop(self, page):
        opener = page.opener
        visible = page is self.current or page is self.sheet
        restore_notice_focus = page is self.notice and inside(self.window.focus_displayof(), page)
        if page is self.sheet:
            self.sheet = None
            self.scrim.destroy()
        else:
            if page is self.notice:
                self.notice = None
            else:
                self.stack.remove(page)
            page.destroy()
        self.tray.root.after_idle(self.tray.update_window_mode)
        if visible or restore_notice_focus:
            current = self.current
            if not current.winfo_manager():
                current.pack(fill="both", expand=True)
            if opener is not None and opener.winfo_exists() and inside(opener, current):
                current.preferred_focus = opener
            self.schedule(True)
            self.tray.controller.schedule_tick()
        else:
            self.schedule()

    def place_notice(self):
        if self.notice is None:
            return
        header = getattr(self.current, "header_rule", None)
        if self.sheet is not None or header is None or not header.winfo_exists():
            self.notice.pack_forget()
        elif not self.notice.winfo_manager() or str(self.notice.pack_info()["in"]) != str(self.current):
            self.notice.pack_forget()
            self.notice.pack(in_=self.current, fill="x", after=header)
            self.notice.lift()
