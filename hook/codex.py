#!/usr/bin/env python3
"""Codex CLI -> voice hook. Thin adapter over speak.py; stdlib only.

Codex has no MessageDisplay event, so nothing streams: the whole turn arrives at
Stop as last_assistant_message. It uses Claude's final-reply path for the speech
budget, fence stripping, summary tail and playback receipt.

Wired in ~/.codex/hooks.json:
  Stop               speaks the turn's last assistant message
  PermissionRequest  priority line and optional phone decision
  UserPromptSubmit   owner-authored voice commands in T3

Same kill switch as speak.py: touch ~/.hearwire/tts-off.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import speak  # noqa: E402


def main():
    with speak.db_budget.event(speak.log):
        _main()


def _main():
    if os.environ.get(speak.GUARD_ENV):
        return
    speak.hook_storage.sweep_approval_notices()
    try:
        d = speak.read_event()
    except Exception:
        return
    if not isinstance(d, dict):
        return
    speak.mark_wrapped_provider(d)
    d = speak.t3_event_text(d)
    phone_approvals = speak.routing.settings.get("phone_approvals") is True
    if phone_approvals:
        import approval_hook
        if approval_hook.handle(speak, d, "codex"):
            return
    speak.permission_speech.observe(speak, d, "codex")
    ev = d.get("hook_event_name")
    if ev in ("PostToolUse", "SubagentStop"):
        if ev == "PostToolUse":
            speak.capture_tool_milestone(d, "codex")
        return
    speak.inbox_hook.capture(d, "codex", speak.STATE, speak._thread_key)
    if ev == "Interrupt":
        return
    if os.path.exists(speak.OFF):
        return
    if ev == "UserPromptSubmit" and not os.environ.get("HEARWIRE_FROM_RELAY"):
        # The shared app-server lacks a thread environment variable. Require a
        # known T3 session before acting, including when its projection is down.
        if speak._thread_key(d)[1]:
            speak.on_user_prompt(d)
        return
    if ev not in ("Stop", "PermissionRequest"):
        return
    if ev == "PermissionRequest" and not phone_approvals and speak.permission_speech.intercept(
            speak, d, "codex", __file__):
        return
    if ev == "Stop" and speak._muted(d.get("session_id")):
        return
    if speak._quiet(d, ev, "codex"):
        return
    # Codex waits for its hooks: the hub round trip happens in a detached child
    if speak.defer(d, __file__):
        return
    if ev == "Stop" and speak.shape_event_if_enabled(d, "codex") is False:
        return
    if speak.forward_if_owned_elsewhere(d, source="codex"):
        return
    if ev == "Stop":
        speak._speak_final(d, "codex")
    elif ev == "PermissionRequest":
        speak.permission_speech.render(speak, d, "codex")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except Exception as e:
        speak.log(f"codex hook: ERROR {e!r}")
    # A verified native permission decision is the only optional stdout.
    sys.exit(0)
