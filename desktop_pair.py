"""Pair a desktop controller to the speaker already registered by its relay."""
import hub_store as store


def desktop_binding(args, root):
    form = getattr(args, "form", "phone")
    device = getattr(args, "device", None)
    if form not in ("laptop", "desktop"):
        if device is not None:
            raise ValueError("--device is available only for desktop or laptop pairing")
        return None
    if not device:
        raise ValueError("desktop pairing requires --device ID for an existing relay speaker")
    store.device_id(device)
    if not any(d["id"] == device and d["transport"] in store.DESKTOP_TRANSPORTS for d in store.records(root)):
        raise ValueError("desktop pairing requires an existing relay speaker")
    return device
