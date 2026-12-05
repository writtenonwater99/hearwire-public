"""Windows tray pages for scoped inbox records, multi-select T3 questions, and quick actions."""
from secrets import token_hex
import time
import uuid
from tkinter import BooleanVar, StringVar, ttk

from hub_store import NATIVE_THREAD

from . import threads
from .backend import BackendError, ScopeError
from .presentation import plain
from .thread_pages import _apply_icon, _entry_hint, scrollable_list, thread_card


def _reason(row):
    """Human-readable status, including the older hub's phase labels."""
    status_text = plain(row.get("status_text"), 100)
    if status_text:
        return status_text
    request = row.get("pending_request")
    kind = request.get("kind") if isinstance(request, dict) else None
    if kind == "approval":
        return "Needs approval"
    if kind == "user_input":
        return "Needs your input"
    key = row.get("status_detail")
    detail = {
        "needs_approval": "Needs approval", "needs_input": "Needs your input",
        "waiting": "Waiting on helpers", "working": "In progress", "limited": "Limited",
        "failed": "Failed", "stopped": "Stopped", "done": "Done", "ready": "Ready",
    }.get(key) if isinstance(key, str) else None
    if detail:
        return detail
    if row.get("status") == "new_reply":
        return "New reply"
    return {"needs": "Needs reply", "working": "In progress", "idle": "Idle",
            "finished": "Done"}.get(row.get("phase"), "")


def _return_invokes(button):
    def invoke(_event):
        button.invoke()
        return "break"

    button.bind("<Return>", invoke)
    return button


def open_questions(controller, origin, thread, session=None):
    backend = controller.backend
    key = "thread_questions"
    dialog = controller.dialog(key, "Questions", scroll=True)
    named = isinstance(session, dict) and any(session.get(k) for k in ("name", "label", "title"))
    subtitle = threads.thread_title(session) if named else f"{origin} / {thread}"
    if isinstance(session, dict) and (session.get("machine") or session.get("origin")):
        subtitle = f"{subtitle} · {session.get('machine') or session.get('origin')}"
    dialog.text(subtitle, style="Muted.TLabel", gap=6)
    status = dialog.text("Loading…", style="Muted.TLabel", gap=6)
    cards = ttk.Frame(dialog.body)
    cards.pack(fill="x")
    visible = {}
    t3_frames = []
    t3_attempts = {}
    busy = False
    latest = None

    def current():
        return controller.backend is backend and controller.windows.get(key) is dialog.window

    def review(question, index):
        if busy or not current():
            return
        option = question["options"][index]

        def submit():
            nonlocal busy, latest
            if busy or not current():
                return
            shown = visible.get(question["id"])
            if shown is None or shown[0] != question:
                status.configure(text="The question changed. Review its current state.")
                return
            busy = True
            latest = None
            request = token_hex(16)
            status.configure(text="Checking the question…")

            def finish(note):
                nonlocal busy
                busy = False
                if current():
                    refresh(note)

            def answer_failed(exc):
                if isinstance(exc, ScopeError):
                    finish("This PC does not have access to answer that question.")
                else:
                    finish("Couldn’t confirm your answer. Check the question’s current state.")

            controller.submit(controller.control, lambda: backend.answer_question(question, index, request),
                              lambda _state: finish(""), answer_failed, show_scope_notice=False)

        controller.ask(dialog.window, "Send this answer?",
                       f"{subtitle}\n\n{question['question']}\n\n{option}", yes=submit)

    def submit_t3_request(req, getters):
        nonlocal busy, latest
        if busy or not current():
            return
        answers = {}
        summary_lines = []
        for q, get_vals in getters:
            chosen = [v.strip() for v in get_vals() if isinstance(v, str) and v.strip()]
            if q.get("required", True) and not chosen:
                status.configure(text=f"Choose an answer for: {q.get('header') or q.get('question') or 'question'}")
                return
            if chosen:
                answers[q["id"]] = chosen
                summary_lines.append(f"• {q.get('header') or q['question']}: {', '.join(chosen)}")
        if not answers:
            status.configure(text="Choose at least one answer before submitting.")
            return

        req_id = req["requestId"]
        revision = req.get("revision")
        sig = (req_id, revision, tuple(sorted((k, tuple(v)) for k, v in answers.items())))
        attempt = t3_attempts.get(sig)
        if not attempt:
            attempt = str(uuid.uuid4())
            t3_attempts[sig] = attempt

        def do_send():
            nonlocal busy, latest
            if busy or not current():
                return
            busy = True
            latest = None
            status.configure(text="Sending answer…")

            def ok(_reply):
                nonlocal busy
                busy = False
                t3_attempts.pop(sig, None)
                if current():
                    refresh("Answer sent.")

            def err(exc):
                nonlocal busy
                busy = False
                if not current():
                    return
                if isinstance(exc, ScopeError):
                    refresh("This PC does not have access to answer that question.")
                elif isinstance(exc, BackendError) and getattr(exc, "args", None):
                    refresh(str(exc))
                else:
                    refresh("Couldn’t confirm your answer. Check the question’s current state.")

            controller.submit(
                controller.control,
                lambda: backend.t3_action(
                    origin, thread, "answer",
                    requestId=req_id, answers=answers, revision=revision, attempt=attempt,
                ),
                ok, err, show_scope_notice=False,
            )

        controller.ask(dialog.window, "Send these answers?",
                       f"{subtitle}\n\n" + "\n".join(summary_lines), yes=do_send)

    def _render_t3_requests(requests_list, start_row, wrap):
        for old in t3_frames:
            if old.winfo_exists():
                old.destroy()
        t3_frames.clear()
        row = start_row
        for req in requests_list:
            if not isinstance(req, dict) or not isinstance(req.get("requestId"), str):
                continue
            q_items = [q for q in (req.get("questions") or []) if isinstance(q, dict) and isinstance(q.get("id"), str)]
            if not q_items:
                continue
            frame = ttk.Frame(cards, style="Surface.TFrame", padding=(dialog.px(12), dialog.px(10)))
            frame.grid(row=row, column=0, sticky="ew", pady=(0, dialog.px(8)))
            t3_frames.append(frame)
            row += 1
            getters = []
            for q_idx, q in enumerate(q_items):
                if q_idx > 0:
                    dialog.theme.rule(frame, pady=(dialog.px(6), dialog.px(6)))
                hdr = q.get("header") or ""
                prompt = q.get("question") or hdr or "Question"
                title_text = f"{hdr} — {prompt}" if hdr and hdr != prompt else prompt
                ttk.Label(frame, text=title_text, style="SurfaceHeading.TLabel",
                          justify="left", wraplength=wrap).pack(fill="x", anchor="w", pady=(0, dialog.px(6)))
                opts = [o for o in (q.get("options") or []) if isinstance(o, dict) and isinstance(o.get("label"), str)]
                multi = q.get("multiSelect") is True
                allow_custom = q.get("allowCustomAnswer") is True

                if multi:
                    vars_for_q = []
                    for opt in opts:
                        lbl = opt["label"]
                        desc = opt.get("description") or ""
                        bvar = BooleanVar(master=frame, value=False)
                        text = f"{lbl}\n{desc}" if desc else lbl
                        chk = dialog.choice(parent=frame, variable=bvar, text=text)
                        chk.pack(fill="x", anchor="w", pady=(0, dialog.px(4)))
                        vars_for_q.append((lbl, bvar))
                    custom_var = StringVar(master=frame, value="") if allow_custom else None
                    if custom_var is not None:
                        ent = ttk.Entry(frame, textvariable=custom_var, font=dialog.theme.dialog_field_font)
                        ent.accessible_name = f"Custom answer for {prompt}"
                        ent.pack(fill="x", pady=(dialog.px(2), dialog.px(4)))
                        _entry_hint(dialog, ent, custom_var, "Other / custom answer…")

                    def _collect_multi(vlist=vars_for_q, cvar=custom_var):
                        picked = [label for label, v in vlist if v.get()]
                        if cvar is not None and cvar.get().strip():
                            picked.append(cvar.get().strip())
                        return picked

                    getters.append((q, _collect_multi))
                else:
                    sel_var = StringVar(master=frame, value="")
                    for opt in opts:
                        lbl = opt["label"]
                        desc = opt.get("description") or ""
                        text = f"{lbl} — {desc}" if desc else lbl
                        rb = ttk.Radiobutton(frame, text=text, variable=sel_var, value=lbl)
                        rb.pack(fill="x", anchor="w", pady=(0, dialog.px(4)))
                    custom_var = StringVar(master=frame, value="") if allow_custom or not opts else None
                    if custom_var is not None:
                        ent = ttk.Entry(frame, textvariable=custom_var, font=dialog.theme.dialog_field_font)
                        ent.accessible_name = f"Custom answer for {prompt}"
                        ent.pack(fill="x", pady=(dialog.px(2), dialog.px(4)))
                        _entry_hint(dialog, ent, custom_var, "Custom answer…")

                    def _collect_single(svar=sel_var, cvar=custom_var):
                        if cvar is not None and cvar.get().strip():
                            return [cvar.get().strip()]
                        return [svar.get()] if svar.get() else []

                    getters.append((q, _collect_single))

            send_btn = ttk.Button(frame, text="Submit answer", style="Primary.TButton",
                                  command=lambda r=req, g=getters: submit_t3_request(r, g))
            _apply_icon(dialog, send_btn, "Send", size=13, ink="on_accent", gap=5)
            _return_invokes(send_btn)
            send_btn.pack(anchor="e", pady=(dialog.px(6), 0))
        return row

    def refresh(note=""):
        nonlocal latest
        if busy or not current():
            return
        request = latest = object()

        def load_both():
            legacy_err = None
            legacy = []
            try:
                legacy = backend.thread_questions(origin, thread)
            except Exception as exc:
                legacy_err = exc
            t3_reqs = []
            t3_fn = getattr(backend, "t3_questions", None)
            if callable(t3_fn):
                try:
                    t3_payload = t3_fn(origin, thread)
                    if isinstance(t3_payload, dict) and isinstance(t3_payload.get("requests"), list):
                        t3_reqs = t3_payload["requests"]
                except ScopeError as exc:
                    if legacy_err is not None:
                        raise exc
                except Exception:
                    pass
            if legacy_err is not None and not t3_reqs:
                raise legacy_err
            return legacy, t3_reqs

        def show(combined):
            if not current() or latest is not request:
                return
            questions, t3_reqs = combined
            wanted = {q["id"] for q in questions}
            for card in visible.keys() - wanted:
                visible.pop(card)[1].destroy()
            wrap = max(dialog.px(160), dialog.width() - dialog.px(64))
            next_row = 0
            for row, question in enumerate(questions):
                next_row = row + 1
                card = question["id"]
                previous = visible.get(card)
                if previous is not None and previous[0] == question:
                    previous[1].grid_configure(row=row)
                    continue
                if previous is not None:
                    previous[1].destroy()
                frame = ttk.Frame(cards, style="Surface.TFrame",
                                  padding=(dialog.px(12), dialog.px(10)))
                frame.grid(row=row, column=0, sticky="ew", pady=(0, dialog.px(8)))
                visible[card] = (question, frame)
                ttk.Label(frame, text=question["question"], style="SurfaceHeading.TLabel",
                          justify="left", wraplength=wrap).pack(fill="x", anchor="w", pady=(0, dialog.px(8)))
                if question["state"] == "pending":
                    for index, option in enumerate(question["options"]):
                        button = ttk.Button(frame, text=option, style="Bar.Dialog.TButton",
                                            command=lambda q=question, i=index: review(q, i))
                        button.accessible_name = f"{question['question']} — {option}"
                        _return_invokes(button)
                        button.pack(fill="x", pady=(0, dialog.px(4)))
                else:
                    state = question["state"].capitalize()
                    index = question.get("index")
                    if state == "Answered" and type(index) is int and 0 <= index < len(question["options"]):
                        state += f" · {question['options'][index]}"
                    ttk.Label(frame, text=state, style="SurfaceMeta.TLabel",
                              justify="left", wraplength=wrap).pack(fill="x", anchor="w")
            total_rows = _render_t3_requests(t3_reqs, next_row, wrap)
            has_any = bool(questions) or total_rows > next_row
            status.configure(text=note or ("" if has_any else "No questions in this thread."))

        def failed(exc):
            if not current() or latest is not request:
                return
            if isinstance(exc, ScopeError):
                for _, frame in visible.values():
                    frame.destroy()
                visible.clear()
                for old in t3_frames:
                    if old.winfo_exists():
                        old.destroy()
                t3_frames.clear()
                status.configure(text="This PC does not have access to these questions.")
            else:
                status.configure(text=(note + " Couldn’t refresh questions for this thread.").strip())

        if backend is None:
            failed(None)
            return
        controller.submit(controller.readers, load_both, show, failed, show_scope_notice=False)

    cards.columnconfigure(0, weight=1)
    controls = dialog.actions(("Refresh", refresh))
    refresh_button = controls["Refresh"]
    if _apply_icon(dialog, refresh_button, "Refresh", icon_only=True, size=15, tooltip_text="Refresh"):
        refresh_button.configure(style="BarIcon.Dialog.TButton", padding=(dialog.px(8), 0))
        refresh_button.accessible_name = "Refresh questions"
        dialog.layout_actions("Refresh")
    refresh()
    return dialog.window


def open_attention(controller, *, snoozed=False):
    backend = controller.backend
    key = "snoozed_threads" if snoozed else "attention_threads"
    dialog = controller.dialog(key, "Snoozed threads" if snoozed else "Needs attention", scroll=False)
    status = dialog.text("Loading…", style="Muted.TLabel", gap=6)
    dialog.theme.rule(dialog.body, pady=(0, dialog.px(6)))
    _list_host, _list_view, results = scrollable_list(dialog, dialog.body)
    row_holders = {}
    loading = refresh_queued = False
    snooze_timer = None

    def open_row(row, button, *, back_to=None):
        detail = controller.open_thread(row["origin"], row["thread"], session=row, back_to=back_to)
        detail.opener = button

    def run_inbox_op(fn, ok_note):
        if backend is None:
            return

        def ok(_res):
            if controller.windows.get(key) is dialog.window:
                status.configure(text=ok_note, style="Muted.TLabel")
                controller.refresh_open_inbox()

        def err(exc):
            if controller.windows.get(key) is dialog.window:
                msg = str(exc) if isinstance(exc, BackendError) and getattr(exc, "args", None) else "Action failed."
                status.configure(text=msg, style="Error.TLabel")

        controller.submit(controller.control, fn, ok, err, show_scope_notice=False)

    def show_row_actions(row, btn):
        origin, tid = row["origin"], row["thread"]
        pinned = row.get("pinned") is True
        entries = []
        if hasattr(backend, "inbox_pin"):
            entries.append((
                "Unpin thread" if pinned else "Pin thread",
                lambda: run_inbox_op(lambda: backend.inbox_pin(origin, tid, not pinned),
                                     "Unpinned." if pinned else "Pinned."),
            ))
        child = row.get("child_request")
        child_id = child.get("child_id") if isinstance(child, dict) else None
        if isinstance(child_id, str) and NATIVE_THREAD.fullmatch(child_id):
            child_session = {"origin": origin, "thread": child_id, "title": child.get("child_title")}
            entries.insert(0, ("Open helper’s thread",
                               lambda: open_row(child_session, btn, back_to=(origin, tid, row, None))))
        if hasattr(backend, "inbox_settle"):
            settled = row.get("settled") is True
            entries.append((
                "Unsettle" if settled else "Settle",
                lambda: run_inbox_op(lambda: backend.inbox_settle(origin, tid, not settled),
                                     "Unsettled." if settled else "Settled."),
            ))
        if hasattr(backend, "inbox_snooze"):
            entries.append((
                "Snooze 2 hours",
                lambda: run_inbox_op(lambda: backend.inbox_snooze(origin, tid, int(time.time()) + 7200),
                                     "Snoozed for 2 hours."),
            ))
            entries.append((
                "Snooze until tomorrow",
                lambda: run_inbox_op(lambda: backend.inbox_snooze(origin, tid, int(time.time()) + 86400),
                                     "Snoozed until tomorrow."),
            ))
        if entries:
            controller.tray.dropdown(btn, entries)

    def current():
        return controller.backend is backend and controller.windows.get(key) is dialog.window

    def cancel_expiry():
        nonlocal snooze_timer
        if snooze_timer is not None:
            dialog.window.after_cancel(snooze_timer)
            snooze_timer = None

    def schedule_expiry(rows, requested_at):
        nonlocal snooze_timer
        cancel_expiry()
        expiry = min((until for row in rows if type(until := row.get("snoozed_until")) in (int, float)
                      and requested_at < until < float("inf")), default=None)
        if expiry is not None:
            def expired():
                nonlocal snooze_timer
                snooze_timer = None
                refresh()

            seconds = max(.05, min(86400, expiry - time.time()))
            snooze_timer = dialog.window.after(round(seconds * 1000), expired)

    def refresh():
        nonlocal loading, refresh_queued
        if not current():
            return
        if loading:
            refresh_queued = True
            return
        loading = True
        requested_at = time.time()

        def load():
            rows, issues = backend.attention_threads(snoozed=snoozed)
            if snoozed:
                return rows, issues, rows
            try:
                snoozes, _ = backend.attention_threads(snoozed=True)
            except BackendError:
                snoozes = []
            return rows, issues, snoozes

        def finish():
            nonlocal loading, refresh_queued
            loading = False
            if refresh_queued:
                refresh_queued = False
                refresh()

        def show(reply):
            if not current():
                return
            rows, issues, snoozes = reply
            schedule_expiry(snoozes, requested_at)
            # Delegated/subagent threads stay in Threads but never ask for the owner here
            # (Mac Build 41 parity); approvals from them leave the badge as well.
            note = getattr(controller, "note_attention_rows", None)
            if note is not None and not snoozed:
                note(rows)
                sync_approvals_badge()
            rows = threads.label_rows(threads.needs_you_rows(rows), show_machine=True)
            wanted = {threads.thread_key(row) for row in rows}
            for identity in row_holders.keys() - wanted:
                holder, _card, _menu = row_holders.pop(identity)
                holder.destroy()
            for index, row in enumerate(rows):
                identity = threads.thread_key(row)
                entry = row_holders.get(identity)
                if entry is None:
                    holder = ttk.Frame(results)
                    holder.columnconfigure(0, weight=1)
                    card = thread_card(dialog, holder, command=None)
                    card.grid(row=0, column=0, sticky="ew")
                    menu_btn = ttk.Button(holder, text="•••", style="Quiet.TButton")
                    menu_btn.configure(padding=(dialog.px(6), 0))
                    _apply_icon(dialog, menu_btn, "More", icon_only=True, size=15,
                                tooltip_text="Thread actions", on_glass=True)
                    menu_btn.grid(row=0, column=1, sticky="ns", padx=(dialog.px(4), 0))
                    _return_invokes(menu_btn)
                    entry = row_holders[identity] = (holder, card, menu_btn)
                holder, card, menu_btn = entry
                reason = _reason(row)
                accessible = f"{row['accessible']} · {reason}" if reason else row["accessible"]
                card.update_card(row, command=lambda r=row, b=card: open_row(r, b),
                                 badge=reason, show_age=not reason, accessible=accessible)
                menu_btn.accessible_name = f"Actions for {row.get('title') or row['thread']}"
                menu_btn.configure(command=lambda r=row, b=menu_btn: show_row_actions(r, b))
                holder.grid(row=index, column=0, sticky="ew", padx=(0, dialog.px(4)), pady=(0, dialog.px(5)))
            if issues:
                message, style = "Some inbox records are unavailable.", "Error.TLabel"
            elif rows:
                if snoozed:
                    message = f"{len(rows)} snoozed thread{'s' if len(rows) != 1 else ''}."
                else:
                    message = f"{len(rows)} thread{'s' if len(rows) != 1 else ''} need attention."
                style = "Muted.TLabel"
            else:
                message = "No snoozed threads." if snoozed else "No threads need attention."
                style = "Muted.TLabel"
            status.configure(text=message, style=style)
            finish()

        def failed(exc):
            if not current():
                return
            if isinstance(exc, ScopeError):
                cancel_expiry()
                for holder, _c, _m in row_holders.values():
                    holder.destroy()
                row_holders.clear()
                status.configure(text="This PC does not have access to this inbox.", style="Error.TLabel")
            else:
                status.configure(text="Couldn’t refresh the inbox.", style="Error.TLabel")
            finish()

        if backend is None:
            failed(None)
            return
        controller.submit(controller.readers, load, show, failed, show_scope_notice=False)

    results.columnconfigure(0, weight=1)
    actions = [("Refresh", refresh)]
    if not snoozed:
        actions.append(("Snoozed", lambda: open_attention(controller, snoozed=True)))
        if hasattr(controller, "open_approvals"):
            actions.append(("Approvals", controller.open_approvals))
    controls = dialog.actions(*actions)
    refresh_button = controls["Refresh"]
    if _apply_icon(dialog, refresh_button, "Refresh", icon_only=True, size=15, tooltip_text="Refresh"):
        refresh_button.configure(style="BarIcon.Dialog.TButton", padding=(dialog.px(8), 0))
        refresh_button.accessible_name = "Refresh inbox"
    if "Snoozed" in controls:
        _apply_icon(dialog, controls["Snoozed"], "Snoozed", size=13, ink="muted", gap=4)
    dialog.layout_actions(*controls)

    def sync_approvals_badge():
        btn = controls.get("Approvals")
        if btn is None or not btn.winfo_exists():
            return
        counted = getattr(controller, "needs_you_approvals", None)
        pending = len(counted() if counted is not None else getattr(controller, "approval_requests", None) or ())
        btn.configure(
            text=f"Approvals ({pending})" if pending else "Approvals",
            style="Primary.TButton" if pending else "Bar.Dialog.TButton",
        )
        _apply_icon(dialog, btn, "Approvals", size=13,
                    ink="on_accent" if pending else "muted", gap=4)
        dialog.layout_actions(*controls)

    sync_approvals_badge()
    dialog.window.refresh_approvals = sync_approvals_badge
    dialog.window.refresh_inbox = refresh
    dialog.window.bind("<Destroy>", lambda event: cancel_expiry() if event.widget is dialog.window else None,
                       add="+")
    refresh()
    return dialog.window
