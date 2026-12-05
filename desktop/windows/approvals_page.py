"""Native Desktop Tool Approvals page for the Windows tray."""
from tkinter import ttk

from .backend import BackendError, ScopeError, SettingError
from .presentation import plain
from .thread_pages import _apply_icon, _return_invokes, scrollable_list


def open_approvals(controller):
    """Review, approve (when desktop_approve is enabled), or deny pending tool requests."""
    backend = controller.backend
    key = "approvals"
    dialog = controller.dialog(key, "Approvals", scroll=False, close=lambda: controller.dismiss(key))
    status = dialog.text("Loading pending approvals…", style="Muted.TLabel", gap=6)
    dialog.theme.rule(dialog.body, pady=(0, dialog.px(6)))
    _host, _view, cards = scrollable_list(dialog, dialog.body)
    cards.columnconfigure(0, weight=1)
    busy = [False]
    latest = [None]

    def current():
        return controller.backend is backend and controller.windows.get(key) is dialog.window and dialog.window.winfo_exists()

    def clear_cards():
        for child in cards.winfo_children():
            child.destroy()

    def decide(req, decision):
        if busy[0] or not current():
            return
        req_id = req.get("id")
        if not isinstance(req_id, str) or not req_id:
            return
        summary = plain(req.get("title") or req.get("tool") or req.get("command") or req_id, 240)
        machine = plain(req.get("origin") or req.get("device") or "", 64)

        def submit():
            if busy[0] or not current():
                return
            busy[0] = True
            status.configure(text="Submitting decision…", style="Muted.TLabel")

            def ok(_res):
                busy[0] = False
                controller.refresh_pending_approvals()
                if current():
                    refresh(note="Approved." if decision == "approve" else "Denied.")

            def fail(exc):
                busy[0] = False
                if not current():
                    return
                if isinstance(exc, SettingError) and exc.status == 403:
                    refresh(note="Desktop approval requires desktop_approvals on the hub, or approve on iPhone.")
                elif isinstance(exc, SettingError) and exc.status == 409:
                    refresh(note="That approval request is already closed.")
                elif isinstance(exc, ScopeError):
                    refresh(note="This PC is not authorized to answer approvals.")
                else:
                    msg = str(exc) if isinstance(exc, BackendError) and getattr(exc, "args", None) else "Couldn't confirm decision."
                    refresh(note=msg)

            controller.submit(controller.control, lambda: backend.answer_approval(req_id, decision),
                              ok, fail, show_scope_notice=False)

        if decision == "approve":
            controller.ask(dialog.window, "Approve this action?",
                           f"{summary}" + (f"\n\nMachine: {machine}" if machine else ""),
                           yes=submit)
        else:
            submit()

    def refresh(note=""):
        if busy[0] or not current():
            return
        token = latest[0] = object()

        def show(payload):
            if not current() or latest[0] is not token:
                return
            clear_cards()
            requests = [r for r in (payload.get("requests") or []) if isinstance(r, dict)]
            can_approve = payload.get("desktop_approve") is True
            enabled = payload.get("enabled") is True
            wrap = max(dialog.px(160), dialog.width() - dialog.px(64))

            for idx, req in enumerate(requests):
                card = ttk.Frame(cards, style="Surface.TFrame", padding=(dialog.px(12), dialog.px(10)))
                card.grid(row=idx, column=0, sticky="ew", padx=(0, dialog.px(4)), pady=(0, dialog.px(8)))
                headline = plain(req.get("title") or req.get("tool") or "Permission request", 200)
                ttk.Label(card, text=headline, style="SurfaceHeading.TLabel",
                          justify="left", wraplength=wrap).pack(fill="x", anchor="w")
                meta_parts = [plain(req.get(k), 80) for k in ("origin", "project", "agent") if req.get(k)]
                if meta_parts:
                    ttk.Label(card, text=" · ".join(meta_parts), style="SurfaceMeta.TLabel",
                              justify="left", wraplength=wrap).pack(fill="x", anchor="w", pady=(dialog.px(2), 0))
                detail_text = plain(req.get("command") or req.get("description") or req.get("path") or "", 600, multiline=True)
                if detail_text:
                    ttk.Label(card, text=detail_text, style="SurfaceCopy.TLabel",
                              justify="left", wraplength=wrap).pack(fill="x", anchor="w", pady=(dialog.px(6), 0))
                row = ttk.Frame(card, style="Card.TFrame")
                row.pack(fill="x", pady=(dialog.px(8), 0))
                deny_btn = _return_invokes(ttk.Button(row, text="Deny", style="Dialog.TButton",
                                                      command=lambda r=req: decide(r, "deny")))
                _apply_icon(dialog, deny_btn, "Close", size=12, ink="muted", gap=4)
                deny_btn.pack(side="right")
                if can_approve:
                    app_btn = _return_invokes(ttk.Button(row, text="Approve", style="Primary.TButton",
                                                         command=lambda r=req: decide(r, "approve")))
                    _apply_icon(dialog, app_btn, "Check", size=12, ink="on_accent", gap=4)
                    app_btn.pack(side="right", padx=(0, dialog.px(6)))
                else:
                    ttk.Label(row, text="Approve on iPhone", style="SurfaceMeta.TLabel").pack(side="left")

            if note:
                status.configure(text=note, style="Muted.TLabel")
            elif not enabled:
                status.configure(text="Remote approvals are not enabled on the hub.", style="Muted.TLabel")
            elif requests:
                status.configure(text=f"{len(requests)} pending request{'s' if len(requests) != 1 else ''}.",
                                 style="Muted.TLabel")
            else:
                status.configure(text="No pending approvals.", style="Muted.TLabel")

        def failed(exc):
            if not current() or latest[0] is not token:
                return
            if isinstance(exc, ScopeError) or isinstance(exc, SettingError) and exc.status in (401, 403):
                clear_cards()
                status.configure(text="Desktop approvals are not enabled for this PC.", style="Error.TLabel")
            else:
                status.configure(text="Couldn't load pending approvals.", style="Error.TLabel")

        if backend is None or controller.reachable is not True:
            status.configure(text="Connect Hearwire before reviewing approvals.", style="Muted.TLabel")
            return
        controller.submit(controller.readers, backend.approvals, show, failed, show_scope_notice=False)

    controls = dialog.actions(("Refresh", lambda: refresh()))
    refresh_btn = controls["Refresh"]
    if _apply_icon(dialog, refresh_btn, "Refresh", icon_only=True, size=15, tooltip_text="Refresh"):
        refresh_btn.configure(style="BarIcon.Dialog.TButton", padding=(dialog.px(8), 0))
        refresh_btn.accessible_name = "Refresh approvals"
        dialog.layout_actions("Refresh")
    dialog.window.refresh_approvals = refresh
    refresh()
    return dialog.window
