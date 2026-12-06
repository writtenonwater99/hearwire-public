"""Windows playback policy shared by the speaker, doctor and background effect."""
import json
import os
from pathlib import Path
import time

ROOT = Path(__file__).resolve().parents[1]


def is_virtual(name):
    name = (name or "").lower()
    return "vb-audio" in name or name.startswith("cable ")


def follows(config, key):
    value = (config.get(key) or "").strip().lower()
    return value == "auto" or (not value and bool(config.get("bgfx")))


def read_target(root=None):
    try:
        record = json.loads((Path(root or ROOT) / "bgfx-target").read_text(encoding="utf-8"))
        return record if isinstance(record, dict) else {}
    except (ValueError, OSError):
        return {}


def write_target(endpoint, name, preferred):
    path = ROOT / "bgfx-target"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(id=endpoint, name=name, preferred=preferred)), encoding="utf-8")
    os.replace(tmp, path)


def live(root=None):
    root = Path(root or ROOT)
    try:
        return (root / "bgfx-ready").exists() and time.time() - (root / "bgfx-heartbeat").stat().st_mtime < 3
    except OSError:
        return False


def wanted_output(config, root=None):
    """Return the output selector (empty for the Windows default) and bgfx follow flag."""
    want = (config.get("output_device") or "").strip()
    follow = follows(config, "output_device")
    if follow:
        target = read_target(root) if live(root) else {}
        want = f"endpoint:{target['id']}" if target.get("id") else target.get("name") or ""
    return want, follow


class OutputSelectionError(RuntimeError):
    pass


def _endpoint_ids(sd, rows):
    try:
        from desktop.windows.core_audio import wasapi_endpoint_ids
        return wasapi_endpoint_ids(sd, rows)
    except (ImportError, OSError, AttributeError) as exc:
        raise OutputSelectionError("Windows playback endpoint IDs are unavailable.") from exc


def _selected(sd, real, wasapi, want, follow):
    # WASAPI opens a fixed endpoint. The MME view can truncate its name and
    # renumber devices independently, so don't use those rows to break a tie.
    endpoints = [(i, d) for i, d in real if d["hostapi"] == wasapi]
    if want.startswith("endpoint:"):
        if not endpoints:
            return None
        ids = _endpoint_ids(sd, [i for i, _ in endpoints])
        matches = [i for i, eid in ids.items() if eid.casefold() == want.removeprefix("endpoint:")]
        if len(matches) > 1:
            raise OutputSelectionError(f"Multiple playback rows report {want!r}.")
        return matches[0] if matches else None

    # Use the full WASAPI endpoint names when available. In the older host
    # views a single output may appear once per host with the same name.
    candidates = endpoints or real
    matches = [(i, d) for i, d in candidates if d["name"].casefold() == want]
    if not matches and not follow:
        matches = [(i, d) for i, d in candidates if want in d["name"].casefold()]
    if not matches:
        return None
    names = {d["name"].casefold() for _, d in matches}
    hosts = {d["hostapi"] for _, d in matches}
    if len(names) == 1 and len(hosts) == len(matches):
        return matches[0][0]
    message = f"Multiple playback outputs match {want!r}."
    if endpoints:
        try:
            ids = _endpoint_ids(sd, [i for i, _ in matches])
        except OutputSelectionError:
            ids = {}
        if ids:
            message += " Set output_device to one of: " + ", ".join(f"endpoint:{v}" for v in ids.values())
    raise OutputSelectionError(message)


def resolve_output(sd, config, refresh=None, log=lambda msg: None, root=None):
    """Resolve to an explicit physical endpoint, even when the Windows default is a cable.
    `root` is the speaker folder whose bgfx state applies (this checkout by default)."""
    want, follow = wanted_output(config, root)

    want = want.casefold()
    for attempt in range(2):
        hosts = sd.query_hostapis()
        wasapi = next((i for i, h in enumerate(hosts) if "WASAPI" in h["name"]), None)
        rows = [(i, d) for i, d in enumerate(sd.query_devices()) if d["max_output_channels"]]
        rows.sort(key=lambda row: (row[1]["hostapi"] != wasapi, row[1]["hostapi"] != sd.default.hostapi))
        # MME and DirectSound expose aliases that redirect to the default at open time.
        real = [(i, d) for i, d in rows if not is_virtual(d["name"]) and
                d["name"].lower() not in ("microsoft sound mapper - output", "primary sound driver")]
        if want:
            index = _selected(sd, real, wasapi, want, follow)
            if index is not None:
                return index
        if not refresh or attempt or (not want and real):
            break
        refresh()
    if want:
        raise OutputSelectionError(f"Selected playback output {want!r} is unavailable.")
    host = wasapi if wasapi is not None else sd.default.hostapi
    default = hosts[host]["default_output_device"]
    if any(i == default for i, _ in real):
        return default
    if any(i == default and is_virtual(d["name"]) for i, d in rows):
        log("out: ignoring virtual Windows default")
    if real:
        return real[0][0]
    raise RuntimeError("no real playback device available")
