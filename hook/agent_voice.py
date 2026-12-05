"""Native output-only hooks. Send only public reply text or a fixed Aider notice."""
import json
import os
from pathlib import Path
import sys


def payload(agent, data):
    if agent == "gemini" and data.get("hook_event_name") == "AfterAgent":
        text = data.get("prompt_response")
    elif agent == "opencode":
        text = data.get("text")
    elif agent == "aider":
        text = "Aider is ready."
    else:
        return None
    if not isinstance(text, str) or not text.strip():
        return None
    cwd = data.get("cwd") or os.getcwd()
    return dict(version=1, agent=agent, project=Path(cwd).name[:120], text=text[:16384],
                kind="notify" if agent == "aider" else "speak")


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import hearwire

    with hearwire.speak.db_budget.event(hearwire.speak.log):
        deliver(hearwire)


def deliver(hearwire):
    if os.environ.get(hearwire.speak.GUARD_ENV) or os.path.exists(hearwire.speak.OFF):
        return
    agent = sys.argv[1] if len(sys.argv) > 1 else "gemini"
    data = {} if agent == "aider" else json.loads(sys.stdin.buffer.read(1024 * 1024 + 1))
    thread, is_t3 = hearwire.speak._thread_key({"session_id": data.get("session_id")})
    if is_t3 and hearwire.routing.settings.get("t3_watch", "auto") != "off":
        return  # T3 owns speech for these providers.
    event = payload(agent, data)
    quiet_agents = hearwire.routing.settings.get("quiet_agent_threads", True) is not False
    if event and is_t3 and hearwire.speak.quiet.silent(thread, quiet_agents):
        hearwire.speak.quiet.record_quiet(thread, hearwire.speak._t3_title(thread) or "")
        return
    if event:
        hearwire.deliver(hearwire.speak.t3_event_text(event))


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except Exception:
        pass
