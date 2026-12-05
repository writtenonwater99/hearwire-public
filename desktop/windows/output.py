"""The hub's output registry and playback evidence for the Windows remote."""
from dataclasses import dataclass
import math

from .presentation import objects, plain


FORMS = {"desktop": "Desktop", "laptop": "Laptop", "phone": "Phone", "tablet": "Tablet", "server": "Server"}


@dataclass(frozen=True)
class Output:
    id: str
    name: str
    form: str
    presence: str
    here: bool = False

    @property
    def location(self):
        return self.form + (" · This computer" if self.here else "")


def outputs(state, device, last_name=""):
    speaker = state.get("speaker")
    if not isinstance(speaker, str) or speaker in ("", "muted", "unassigned"):
        speaker = ""
    entries = {}
    for row in objects(state.get("devices")):
        key = row.get("id")
        if not isinstance(key, str) or not key or key in entries:
            continue
        name = plain(row.get("name"), 100).strip() or plain(key, 80)
        form = row.get("form")
        form = FORMS.get(form, "Device") if isinstance(form, str) else "Device"
        online = row.get("online")
        presence = "Online" if online is True else "Offline" if online is False else "Status unknown"
        entries[key] = Output(key, name, form, presence, key == device)
    if speaker and speaker not in entries:
        entries[speaker] = Output(speaker, last_name or plain(speaker, 80), "Device", "Unavailable", speaker == device)
    counts = {}
    for entry in entries.values():
        name = entry.name.casefold()
        counts[name] = counts.get(name, 0) + 1
    rows = tuple(Output(item.id, f"{item.name} ({plain(item.id, 80)})", item.form, item.presence, item.here)
                 if counts[item.name.casefold()] > 1 else item for item in entries.values())
    return speaker, rows


def shortlist(rows, speaker, expanded=False, order=(), focus=None):
    by_id = {row.id: row for row in rows}
    local = next((row.id for row in rows if row.here), "")
    if expanded:
        keys = dict.fromkeys((*order, speaker, local, *by_id))
        return tuple(by_id[key] for key in keys if key in by_id)
    required = {key for key in (speaker, local) if key in by_id}
    if focus in by_id:
        required.add(focus)
    keys = [key for key in dict.fromkeys(order) if key in by_id][:3]
    if not required.issubset(keys):
        keys = [key for key in keys if key in required]
    ordered = dict.fromkeys((*keys, speaker, local, focus, *by_id))
    return tuple(by_id[key] for key in ordered if key in by_id)[:3]


def playing_until(state, now):
    speaking = state.get("speaking")
    if state.get("muted") is True or not isinstance(speaking, dict) or speaking.get("active") is not True:
        return 0
    if speaking.get("reason"):
        # A fail-closed wake guard's lease can outlive playback or mean no report was available.
        return 0
    until = speaking.get("until")
    if type(until) not in (int, float) or not 0 < until <= 10**12 or not math.isfinite(until):
        return 0
    return until if now < until else 0
