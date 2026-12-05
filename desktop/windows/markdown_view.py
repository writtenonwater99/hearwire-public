"""Structured Markdown rendering, code-block Copy buttons, photo compression, and Lightbox for Threads."""
import base64
from collections import OrderedDict
from io import BytesIO
import re
import webbrowser

from .backend import ScopeError


_MD_CACHE_MAX = 512
_MD_CACHE: OrderedDict[str, tuple] = OrderedDict()

_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})([^\n`]*)$")
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_QUOTE_RE = re.compile(r"^ {0,3}>\s?(.*)$")
_LIST_RE = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.+)$")
_HR_RE = re.compile(r"^ {0,3}(?:-\s*){3,}$|^ {0,3}(?:\*\s*){3,}$|^ {0,3}(?:_\s*){3,}$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")

_INLINE_TOKEN_RE = re.compile(
    r"(`+[^`\n]+`+)"
    r"|(\[[^\[\]\n]{1,240}\]\((?:https?://|file:///)[^()\s]{1,800}\))"
    r"|(\*\*[^*\n]+?\*\*|__[^_\n]+?__)"
    r"|((?<!\*)\*[^*\n]+?\*(?!\*)|(?<!_)_[^_\n]+?_(?!_))"
    r"|(~~[^~\n]+?~~)"
)


def parse_inline(text: str) -> tuple:
    """Split one line into ``(kind, text, url)`` spans in linear time."""
    if not text:
        return ()
    spans = []
    pos = 0
    for match in _INLINE_TOKEN_RE.finditer(text):
        start, end = match.span()
        if start > pos:
            spans.append(("plain", text[pos:start], ""))
        token = match.group(0)
        if match.group(1):
            ticks = len(token) - len(token.lstrip("`"))
            inner = token[ticks:-ticks] if ticks and token.endswith("`" * ticks) else token.strip("`")
            spans.append(("code", inner, ""))
        elif match.group(2):
            bracket = token.find("](")
            label = token[1:bracket]
            url = token[bracket + 2:-1]
            spans.append(("link", label, url))
        elif match.group(3):
            spans.append(("bold", token[2:-2], ""))
        elif match.group(4):
            spans.append(("italic", token[1:-1], ""))
        elif match.group(5):
            spans.append(("strike", token[2:-2], ""))
        pos = end
    if pos < len(text):
        spans.append(("plain", text[pos:], ""))
    return tuple(spans)


def _format_table(rows: list[str]) -> str:
    parsed = []
    for line in rows:
        stripped = line.strip()
        if _TABLE_SEP_RE.match(stripped):
            parsed.append(None)
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        parsed.append(cells)
    cols = max((len(r) for r in parsed if r is not None), default=0)
    if cols == 0:
        return "\n".join(rows)
    widths = [0] * cols
    for r in parsed:
        if r is not None:
            for idx, cell in enumerate(r):
                widths[idx] = min(42, max(widths[idx], len(cell)))
    out = []
    for r in parsed:
        if r is None:
            out.append("─┼─".join("─" * max(3, w) for w in widths))
        else:
            padded = [(r[idx] if idx < len(r) else "")[:42].ljust(widths[idx]) for idx in range(cols)]
            out.append(" │ ".join(padded).rstrip())
    return "\n".join(out)


def parse_markdown(text: str) -> tuple:
    """Memoized linear-time block + inline Markdown parser (bounded 512-entry LRU)."""
    if not text:
        return ()
    cached = _MD_CACHE.get(text)
    if cached is not None:
        _MD_CACHE.move_to_end(text)
        return cached

    lines = text.splitlines()
    blocks = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        fence = _FENCE_RE.match(line)
        if fence:
            marker = fence.group(1)
            lang = fence.group(2).strip()[:32]
            code_lines = []
            i += 1
            while i < n:
                closing = _FENCE_RE.match(lines[i])
                if closing and closing.group(1)[0] == marker[0] and len(closing.group(1)) >= len(marker) and not closing.group(2).strip():
                    i += 1
                    break
                code_lines.append(lines[i])
                i += 1
            blocks.append(("code_block", lang, "\n".join(code_lines)))
            continue
        if not line.strip():
            i += 1
            continue
        if _HR_RE.match(line):
            blocks.append(("hr", "", ""))
            i += 1
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            level = min(3, len(heading.group(1)))
            blocks.append((f"h{level}", "", parse_inline(heading.group(2))))
            i += 1
            continue
        if "|" in line and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]):
            table_lines = [line, lines[i + 1]]
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                table_lines.append(lines[i])
                i += 1
            blocks.append(("table", "", _format_table(table_lines)))
            continue
        quote = _QUOTE_RE.match(line)
        if quote:
            q_lines = [quote.group(1)]
            i += 1
            while i < n and (m := _QUOTE_RE.match(lines[i])):
                q_lines.append(m.group(1))
                i += 1
            blocks.append(("quote", "", parse_inline("\n".join(q_lines))))
            continue
        lst = _LIST_RE.match(line)
        if lst:
            indent_spaces, bullet, rest = lst.groups()
            depth = min(3, len(indent_spaces) // 2)
            prefix = "• " if bullet in ("-", "*", "+") else f"{bullet} "
            blocks.append(("list", (depth, prefix), parse_inline(rest)))
            i += 1
            continue
        para_lines = [line]
        i += 1
        while i < n and lines[i].strip():
            nxt = lines[i]
            if (_FENCE_RE.match(nxt) or _HEADING_RE.match(nxt) or _QUOTE_RE.match(nxt)
                    or _LIST_RE.match(nxt) or _HR_RE.match(nxt)
                    or ("|" in nxt and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]))):
                break
            para_lines.append(nxt)
            i += 1
        blocks.append(("para", "", parse_inline("\n".join(para_lines))))

    result = tuple(blocks)
    _MD_CACHE[text] = result
    if len(_MD_CACHE) > _MD_CACHE_MAX:
        _MD_CACHE.popitem(last=False)
    return result


def style_markdown_tags(read, theme):
    """Configure rich Markdown typography tags on a transcript ``tk.Text`` widget."""
    colors = theme.colors
    px = theme.px
    mono_family = "Cascadia Mono" if "Cascadia Mono" in _font_families(read) else "Consolas"
    code_bg = colors["bg"] if theme.contrast else ("#141820" if theme.mode == "dark" else "#EAEEF4")
    quote_fg = colors["fg"] if theme.contrast else colors["muted"]
    link_fg = colors["focus"] if theme.contrast else colors["accent_ink"]

    read.tag_configure("md_bold", font=theme.text_font(13, strong=True))
    read.tag_configure("md_italic", font=(theme.family, -px(13), "italic"))
    read.tag_configure("md_strike", overstrike=True, foreground=colors["muted"])
    read.tag_configure("md_code", font=(mono_family, -px(12)), background=code_bg)
    read.tag_configure("md_code_block", font=(mono_family, -px(12)), background=code_bg,
                       lmargin1=px(12), lmargin2=px(12), rmargin=px(10),
                       spacing1=px(4), spacing2=px(1), spacing3=px(6))
    read.tag_configure("md_code_header", font=theme.text_font(11, strong=True),
                       foreground=colors["muted"], background=code_bg,
                       lmargin1=px(12), lmargin2=px(12), rmargin=px(10), spacing1=px(6))
    read.tag_configure("md_h1", font=theme.text_font(16, strong=True), spacing1=px(6), spacing3=px(3))
    read.tag_configure("md_h2", font=theme.text_font(15, strong=True), spacing1=px(5), spacing3=px(2))
    read.tag_configure("md_h3", font=theme.text_font(14, strong=True), spacing1=px(4), spacing3=px(2))
    read.tag_configure("md_quote", foreground=quote_fg, lmargin1=px(16), lmargin2=px(16),
                       rmargin=px(8), spacing1=px(2), spacing3=px(3))
    for depth in range(4):
        indent = px(14 + depth * 12)
        read.tag_configure(f"md_list_{depth}", lmargin1=indent, lmargin2=indent + px(12),
                           rmargin=px(6), spacing1=px(1), spacing3=px(2))
    read.tag_configure("md_link", foreground=link_fg, underline=True)
    read.tag_configure("md_hr", foreground=colors["border"], spacing1=px(4), spacing3=px(4))


def _font_families(widget):
    from tkinter import font

    cached = getattr(widget.winfo_toplevel(), "_hw_font_families", None)
    if cached is None:
        try:
            cached = frozenset(font.families(widget))
            widget.winfo_toplevel()._hw_font_families = cached
        except Exception:
            cached = frozenset()
    return cached


def _insert_spans(read, spans, base_tags, link_counter):
    for kind, content, url in spans:
        if not content:
            continue
        tags = list(base_tags)
        if kind == "bold":
            tags.append("md_bold")
        elif kind == "italic":
            tags.append("md_italic")
        elif kind == "strike":
            tags.append("md_strike")
        elif kind == "code":
            tags.append("md_code")
        elif kind == "link" and url:
            link_tag = f"md_link_{link_counter[0]}"
            link_counter[0] += 1
            tags.extend(("md_link", link_tag))
            read.tag_bind(link_tag, "<Button-1>", lambda _e, target=url: _open_link(target))
            read.tag_bind(link_tag, "<Enter>", lambda _e: read.configure(cursor="hand2"))
            read.tag_bind(link_tag, "<Leave>", lambda _e: read.configure(cursor=""))
        read.insert("end", content, tuple(tags))


def _open_link(url: str):
    if isinstance(url, str) and url.startswith(("https://", "http://")):
        try:
            webbrowser.open(url)
        except Exception:
            pass


def insert_rich_transcript(read, transcript, dialog, *, controller=None, origin="", thread="",
                           image_cache=None, on_subagent_click=None, on_scope_error=None):
    """Render structured Markdown, code Copy buttons, clickable subagents, and inline images into ``read``.

    Also records ``frame['rich_start']`` and ``frame['rich_end']`` indices so scroll anchors and
    unread tracking stay accurate.
    """
    from tkinter import ttk

    theme = dialog.theme
    style_markdown_tags(read, theme)
    for child in list(read.winfo_children()):
        child.destroy()
    read._hw_images = []
    link_counter = [0]
    sub_counter = [0]
    first_frame = True

    for frame in transcript.frames:
        if not first_frame:
            read.insert("end", "\n\n")
        first_frame = False
        rich_start = read.index("end-1c")
        frame["rich_start"] = rich_start

        if frame.get("kind") == "activity":
            lines = frame.get("text", "").split("\n")
            heading_line = lines[0] if lines else "Delegated activity"
            act_tag = f"act_hdr_{frame.get('key', '')}"
            read.insert("end", heading_line, ("activity_heading", act_tag))
            children = frame.get("children") or ()
            if len(lines) > 1:
                for idx, child_line in enumerate(lines[1:]):
                    read.insert("end", "\n")
                    rec = children[idx] if idx < len(children) else None
                    child_tid = rec.get("thread") if isinstance(rec, dict) else None
                    if child_tid and on_subagent_click is not None:
                        stag = f"subagent_link_{sub_counter[0]}"
                        sub_counter[0] += 1
                        read.insert("end", "↗ " + child_line, ("activity_child", "md_link", stag))
                        read.tag_bind(stag, "<Button-1>", lambda _e, r=rec: (on_subagent_click(r), "break")[1])
                        read.tag_bind(stag, "<Enter>", lambda _e: read.configure(cursor="hand2"))
                        read.tag_bind(stag, "<Leave>", lambda _e: read.configure(cursor=""))
                    else:
                        read.insert("end", child_line, ("activity_child",))
            frame["rich_end"] = read.index("end-1c")
            continue

        raw_msg = frame.get("raw_message")
        text = frame.get("text", "")
        sep = text.find(": ")
        who = text[:sep].strip() if sep != -1 else "message"
        body_text = text[sep + 2:] if sep != -1 else text
        is_user = who.lower() in ("user", "you", "human")
        turn_tag = "turn_user" if is_user else "turn_assistant"
        speaker_tag = "speaker_user" if is_user else "speaker_assistant"

        read.insert("end", f"{who}: ", (turn_tag, speaker_tag))
        blocks = parse_markdown(body_text)
        if not blocks and body_text:
            read.insert("end", body_text, (turn_tag,))
        for b_idx, (b_kind, b_meta, b_content) in enumerate(blocks):
            if b_idx > 0:
                read.insert("end", "\n", (turn_tag,))
            if b_kind in ("h1", "h2", "h3"):
                if b_idx == 0:
                    read.insert("end", "\n", (turn_tag,))
                _insert_spans(read, b_content, (turn_tag, f"md_{b_kind}"), link_counter)
            elif b_kind == "para":
                _insert_spans(read, b_content, (turn_tag,), link_counter)
            elif b_kind == "quote":
                read.insert("end", "▎ ", (turn_tag, "md_quote"))
                _insert_spans(read, b_content, (turn_tag, "md_quote"), link_counter)
            elif b_kind == "list":
                depth, prefix = b_meta
                ltag = f"md_list_{depth}"
                read.insert("end", prefix, (turn_tag, ltag, "md_bold"))
                _insert_spans(read, b_content, (turn_tag, ltag), link_counter)
            elif b_kind == "hr":
                read.insert("end", "────────────────────────", (turn_tag, "md_hr"))
            elif b_kind == "table":
                if b_idx == 0:
                    read.insert("end", "\n", (turn_tag,))
                read.insert("end", b_content, (turn_tag, "md_code_block"))
            elif b_kind == "code_block":
                read.insert("end", "\n", (turn_tag,))
                lang_label = b_meta or "code"
                read.insert("end", f"{lang_label}  ", ("md_code_header",))
                copy_btn = ttk.Button(read, text="Copy", style="Quiet.TButton", cursor="hand2")
                copy_btn.configure(padding=(dialog.px(6), 0))
                copy_icon = dialog.theme.icon("Copy", size=12, ink="muted", gap=4) if hasattr(dialog.theme, "icon") else None
                check_icon = dialog.theme.icon("Check", size=12, ink="accent_ink", gap=4) if hasattr(dialog.theme, "icon") else None
                if copy_icon is not None:
                    copy_btn.configure(image=copy_icon, compound="left")

                def _cancel_reset(btn=copy_btn):
                    if btn.copy_reset is not None:
                        btn.after_cancel(btn.copy_reset)
                        btn.copy_reset = None

                def _reset_copy(btn=copy_btn, ico=copy_icon):
                    btn.copy_reset = None
                    btn.configure(text="Copy")
                    if ico is not None:
                        btn.configure(image=ico, compound="left")

                def _copy(code=b_content, btn=copy_btn, c_ico=check_icon, reset=_reset_copy, cancel=_cancel_reset):
                    try:
                        read.clipboard_clear()
                        read.clipboard_append(code)
                        btn.configure(text="Copied")
                        if c_ico is not None:
                            btn.configure(image=c_ico, compound="left")
                        cancel()
                        btn.copy_reset = btn.after(1400, reset)
                    except Exception:
                        pass

                copy_btn.copy_reset = None
                copy_btn.bind("<Destroy>", lambda _event, cancel=_cancel_reset: cancel(), add="+")
                copy_btn.configure(command=_copy)
                read.window_create("end", window=copy_btn, padx=dialog.px(4))
                read.insert("end", "\n" + b_content, ("md_code_block",))

        # Render inline message images / attachments if present on raw_message.
        content_blocks = raw_msg.get("content") if isinstance(raw_msg, dict) else None
        if isinstance(content_blocks, list):
            for cblock in content_blocks:
                if isinstance(cblock, dict) and cblock.get("type") == "image":
                    _insert_message_image(read, dialog, controller, origin, thread, cblock, turn_tag,
                                          image_cache, on_scope_error)

        frame["rich_end"] = read.index("end-1c")


def _insert_message_image(read, dialog, controller, origin, thread, cblock, turn_tag, image_cache, on_scope_error):
    from tkinter import Label

    encoded = cblock.get("bytes")
    ref = cblock.get("ref")
    cache = image_cache if isinstance(image_cache, dict) else {}
    raw_bytes = None
    if isinstance(encoded, str) and encoded:
        try:
            raw_bytes = base64.b64decode(encoded)
        except Exception:
            raw_bytes = None
    elif isinstance(ref, str) and ref and ref in cache:
        raw_bytes = cache[ref]

    max_thumb_w = max(140, min(280, dialog.width() - dialog.px(72)))
    max_thumb_h = dialog.px(180)

    if raw_bytes:
        photo, pil_img = _thumbnail_photo(read, raw_bytes, max_thumb_w, max_thumb_h)
        if photo is not None:
            read._hw_images.append(photo)
            read.insert("end", "\n", (turn_tag,))
            lbl = Label(read, image=photo, bd=1, relief="solid", cursor="hand2",
                        background=dialog.theme.colors["card"])
            lbl.bind("<Button-1>", lambda _e, img=pil_img, title=cblock.get("name") or "Photo": (
                open_lightbox(dialog, img, title=title), "break")[1])
            read.window_create("end", window=lbl, padx=dialog.px(6), pady=dialog.px(4))
            return

    if isinstance(ref, str) and ref and controller is not None and controller.backend is not None:
        read.insert("end", "\n", (turn_tag,))
        holder = Label(read, text=f"🖼 Loading {cblock.get('name') or 'image'}…",
                       font=dialog.theme.meta_font, foreground=dialog.theme.colors["muted"],
                       background=dialog.theme.colors["card"], padx=dialog.px(8), pady=dialog.px(4))
        read.window_create("end", window=holder, padx=dialog.px(6), pady=dialog.px(4))

        backend = controller.backend

        def fetch():
            return backend.t3_attachment(origin, thread, ref)

        def loaded(data):
            if not holder.winfo_exists():
                return
            cache[ref] = data
            photo, pil_img = _thumbnail_photo(read, data, max_thumb_w, max_thumb_h)
            if photo is not None:
                read._hw_images.append(photo)
                holder.configure(image=photo, text="", cursor="hand2", padx=0, pady=0, bd=1, relief="solid")
                holder.bind("<Button-1>", lambda _e, img=pil_img, title=cblock.get("name") or "Photo": (
                    open_lightbox(dialog, img, title=title), "break")[1])
            else:
                holder.configure(text="🖼 Image preview unavailable")

        def failed(exc):
            if isinstance(exc, ScopeError) and on_scope_error is not None:
                on_scope_error(exc)
            elif holder.winfo_exists():
                holder.configure(text="🖼 Image unavailable")

        controller.submit(controller.readers, fetch, loaded, failed, show_scope_notice=False)


def _thumbnail_photo(master, raw_bytes: bytes, max_w: int, max_h: int):
    try:
        from PIL import Image, ImageOps, ImageTk

        img = ImageOps.exif_transpose(Image.open(BytesIO(raw_bytes))).convert("RGBA")
        thumb = img.copy()
        thumb.thumbnail((max_w, max_h), Image.Resampling.LANCZOS)
        return ImageTk.PhotoImage(thumb, master=master), img
    except Exception:
        return None, None


def open_lightbox(dialog, pil_image, *, title="Image preview"):
    """Open a zoomable, pannable Toplevel lightbox for inspecting an image."""
    if pil_image is None:
        return
    try:
        import tkinter as tk
        from tkinter import ttk
        from PIL import Image, ImageTk
    except Exception:
        return

    theme = dialog.theme
    colors = theme.colors
    px = theme.px
    top = tk.Toplevel(dialog.window)
    top.title(title)
    top.configure(background=colors["bg"])
    sw, sh = top.winfo_screenwidth(), top.winfo_screenheight()
    win_w = min(max(px(520), pil_image.width + px(48)), int(sw * 0.82))
    win_h = min(max(px(420), pil_image.height + px(96)), int(sh * 0.82))
    pos_x = max(20, (sw - win_w) // 2)
    pos_y = max(20, (sh - win_h) // 2)
    top.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")
    top.attributes("-topmost", True)

    bar = ttk.Frame(top, padding=(px(12), px(8)))
    bar.pack(fill="x")
    ttk.Label(bar, text=title, style="Section.TLabel").pack(side="left")
    zoom_label = ttk.Label(bar, text="100%", style="Muted.TLabel")

    canvas = tk.Canvas(top, background=colors["scrim"], highlightthickness=0, bd=0)
    canvas.pack(fill="both", expand=True)

    state = {"scale": 1.0, "photo": None, "item": None, "fit": True}

    def render_zoom():
        if not canvas.winfo_exists():
            return
        cw, ch = max(80, canvas.winfo_width() - px(24)), max(80, canvas.winfo_height() - px(24))
        if state["fit"]:
            scale = min(1.0, cw / max(1, pil_image.width), ch / max(1, pil_image.height))
            state["scale"] = max(0.1, scale)
        scale = state["scale"]
        zoom_label.configure(text=f"{round(scale * 100)}%")
        rw = max(1, round(pil_image.width * scale))
        rh = max(1, round(pil_image.height * scale))
        resized = pil_image.resize((rw, rh), Image.Resampling.LANCZOS)
        photo = ImageTk.PhotoImage(resized, master=canvas)
        state["photo"] = photo
        canvas.delete("all")
        cx = max(cw // 2 + px(12), rw // 2 + px(12))
        cy = max(ch // 2 + px(12), rh // 2 + px(12))
        canvas.create_image(cx, cy, image=photo, anchor="center")
        canvas.configure(scrollregion=(0, 0, max(cw, rw) + px(24), max(ch, rh) + px(24)))

    def step_zoom(factor):
        state["fit"] = False
        state["scale"] = max(0.15, min(5.0, state["scale"] * factor))
        render_zoom()

    def set_fit(fit_mode):
        state["fit"] = fit_mode
        if not fit_mode:
            state["scale"] = 1.0
        render_zoom()

    ttk.Button(bar, text="Close", style="Quiet.TButton", command=top.destroy).pack(side="right")
    ttk.Button(bar, text="+", style="Quiet.TButton", command=lambda: step_zoom(1.25)).pack(side="right", padx=px(2))
    ttk.Button(bar, text="−", style="Quiet.TButton", command=lambda: step_zoom(0.8)).pack(side="right", padx=px(2))
    ttk.Button(bar, text="1:1", style="Quiet.TButton", command=lambda: set_fit(False)).pack(side="right", padx=px(2))
    ttk.Button(bar, text="Fit", style="Quiet.TButton", command=lambda: set_fit(True)).pack(side="right", padx=px(2))
    zoom_label.pack(side="right", padx=(0, px(8)))

    canvas.bind("<Configure>", lambda _e: render_zoom() if state["fit"] else None)
    canvas.bind("<MouseWheel>", lambda e: step_zoom(1.15 if e.delta > 0 else 1 / 1.15))
    canvas.bind("<ButtonPress-1>", lambda e: canvas.scan_mark(e.x, e.y))
    canvas.bind("<B1-Motion>", lambda e: canvas.scan_dragto(e.x, e.y, gain=1))
    top.bind("<Escape>", lambda _e: top.destroy())
    top.after_idle(render_zoom)
    top.focus_force()


MAX_TOTAL_PHOTO_BYTES = 71_000  # Strictly under t3_media.MAX_IMAGE (72 * 1024).


def compress_photos_for_t3(pil_images: list) -> list[str]:
    """Encode 1..4 PIL Images as baseline RGB JPEGs summing to <= 72 KiB raw bytes."""
    from PIL import Image, ImageOps

    count = len(pil_images)
    if not 1 <= count <= 4:
        raise ValueError("Choose between 1 and 4 photos.")
    normalized = [ImageOps.exif_transpose(img).convert("RGB") for img in pil_images]
    per_budget = MAX_TOTAL_PHOTO_BYTES // count

    for max_dim in (1280, 1024, 840, 680, 540, 420, 320):
        for quality in (82, 72, 62, 52, 42, 32):
            encoded_raw = []
            for src in normalized:
                copy = src.copy()
                copy.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
                buf = BytesIO()
                copy.save(buf, format="JPEG", quality=quality, optimize=True)
                encoded_raw.append(buf.getvalue())
            if sum(len(b) for b in encoded_raw) <= MAX_TOTAL_PHOTO_BYTES and all(len(b) <= max(per_budget * 2, MAX_TOTAL_PHOTO_BYTES) for b in encoded_raw):
                return [base64.b64encode(b).decode("ascii") for b in encoded_raw]

    # Ultra-small fallback so a valid image batch always fits.
    fallback = []
    for src in normalized:
        copy = src.copy()
        copy.thumbnail((240, 240), Image.Resampling.LANCZOS)
        buf = BytesIO()
        copy.save(buf, format="JPEG", quality=28, optimize=True)
        fallback.append(base64.b64encode(buf.getvalue()).decode("ascii"))
    return fallback
