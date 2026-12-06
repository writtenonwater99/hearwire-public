"""Desktop speaker completion messages over the configured hub event spool."""
from collections import OrderedDict, deque
import json
import ssh_spool
import subprocess
import threading
import time
from pathlib import Path

from hook import routing
import relay_client
from hub_store import GROUP_ID


# The existing speaker heartbeat carries a bounded set of drained offer IDs.
# The audio thread only appends to memory, even if the hub is down.
DRAINED = deque(maxlen=64)


def remember_drain(lines):
    if lines:
        DRAINED.append((time.time(), tuple(lines)))


def heartbeat(now):
    done = {}
    for at, lines in DRAINED.copy():
        if now - at <= 30:
            done.update(dict.fromkeys(lines, at))
    return json.dumps(dict(at=now, done=dict(list(done.items())[-64:])))


def publish(job, log):
    event = dict(hook_event_name="PlaybackComplete", device=routing.device, line=job["reply_line"],
                 thread=job["session"], origin=job["reply_origin"], _spooled_at=time.time())
    if "_mcp_card" in job:
        event["_mcp_card"] = job["_mcp_card"]
    _publish(event, log)


def policy_complete(player, job, log):
    line = job.get("_policy_line")
    if job.get("_policy_replay") is False or not isinstance(line, str) or not GROUP_ID.fullmatch(line):
        return
    spoken = job.get("_policy_spoken", "")
    heads = player.__dict__.setdefault("_policy_drained_heads", OrderedDict())
    stage = job.get("reply_stage")
    if stage == "head":
        heads[line] = spoken
        if len(heads) > 128:
            heads.popitem(last=False)
        return
    if stage == "tail":
        head = heads.pop(line, None)
        if head is None:
            return
        spoken = f"{head} {spoken}".strip()
    _publish(dict(hook_event_name="PolicyPlayed", device=routing.device, line=line,
                  text=spoken[:16384], _spooled_at=time.time()), log)


def _publish(event, log):
    data = (json.dumps(event, separators=(",", ":")) + "\n").encode()

    def append():
        try:
            if routing.settings.get("hub_serve"):
                root = Path.home() / routing.directory
                if routing.hub_speaker(routing.settings) or relay_client.enabled():
                    from relay_writes import dispatch
                    dispatch(root, routing.device, "receipt", event, local=True)
                    return
                from hub_store import append_event_record, locked

                with locked(root):
                    append_event_record(root, data)
            elif routing.host:
                ssh = [*relay_client.SSH, routing.host]
                if relay_client.enabled():
                    relay_client.request(ssh, "receipt", event, timeout=6)
                    return
                ssh_spool.send_report(ssh, routing.directory, 'receipt', data, timeout=6)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            log(f"playback receipt: {exc!r}")

    threading.Thread(target=append, name="playback-receipt", daemon=True).start()
