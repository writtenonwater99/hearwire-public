"""Hub state for playback acknowledgments and one-shot reply captures."""
from collections import deque
import json
import time
import uuid

import hub_store as store


DEFAULT_SETTINGS = {"enabled": False, "window_s": 6}
PLAYBACK_TTL = 120
CAPTURE_TTL = 60
OFFER_LIMIT = 512


class ReplyWindows:
    """The hub calls these methods under its lock."""

    def __init__(self, root):
        self.path = root / "reply-window.json"
        self.settings = dict(DEFAULT_SETTINGS)
        try:
            self.settings = self.validate(json.loads(self.path.read_text(encoding="utf8")))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError):
            # A broken preference must never arm capture or prevent the hub from starting.
            pass
        self.offers = {}
        self.receipts = deque(maxlen=512)
        self.window = None
        self.claims = {}
        self.uploads = {}
        self.generation = 0

    @staticmethod
    def validate(obj):
        enabled, seconds = obj.get("enabled"), obj.get("window_s")
        if type(enabled) is not bool or type(seconds) not in (int, float) or not 3 <= seconds <= 12:
            raise ValueError("expected boolean enabled and window_s between 3 and 12")
        return {"enabled": enabled, "window_s": seconds}

    def update(self, obj):
        settings = self.validate(obj)
        store.write(self.path, json.dumps(settings))
        self.settings = settings
        if not settings["enabled"]:
            self.window = None
            self.claims.clear()
            self.uploads.clear()
            self.generation += 1
        return settings

    def reset(self):
        self.offers.clear()
        self.window = None
        self.claims.clear()
        self.uploads.clear()
        self.generation += 1

    def prune(self, now):
        self.offers = {key: offer for key, offer in self.offers.items() if offer[0] > now}
        self.claims = {key: claim for key, claim in self.claims.items() if claim[0] > now}
        self.uploads = {key: claim for key, claim in self.uploads.items() if claim[0] > now}

    def offer(self, line, device, origin, thread, card=None):
        now = time.monotonic()
        self.prune(now)
        self.offers.setdefault((line, device), (now + PLAYBACK_TTL, origin, thread, card))
        while len(self.offers) > OFFER_LIMIT:
            del self.offers[next(iter(self.offers))]

    def take_offer(self, line, device, target=None):
        self.prune(time.monotonic())
        key = (line, device)
        offer = self.offers.get(key)
        if offer and (target is None or offer[1:3] == target):
            del self.offers[key]
            return offer[1:]
        return None

    def offer_desktop(self, event, device):
        kind = event.get("hook_event_name")
        if kind not in ("Stop", "PlaybackOffer") and not (event.get("version") == 1 and event.get("_mcp") is True):
            return
        line, origin, thread = (event.get(key) for key in ("_reply_line", "_origin", "_thread"))
        if all(isinstance(value, str) and pattern.fullmatch(value) for value, pattern in
               ((line, store.GROUP_ID), (origin, store.ID), (thread, store.THREAD))):
            card = event.get("_mcp_card")
            self.offer(line, device, origin, thread, card if event.get("_mcp") is True else None)

    def complete(self, line, device, target, title, can_reply):
        key = (device, line)
        if key in self.receipts:
            return None
        self.receipts.append(key)
        now = time.monotonic()
        self.prune(now)
        spoken = dict(line=line, device=device, origin=target["origin"], thread=target["thread"], title=title)
        if not (can_reply and self.settings["enabled"]):
            self.window = None
            return spoken, None
        seconds = self.settings["window_s"]
        window = dict(spoken, id=uuid.uuid4().hex, window_s=seconds, expires_at=store.iso(time.time() + seconds))
        self.window = (now + seconds, window)
        return spoken, window

    def claim(self, key, device, *, wake=False):
        now = time.monotonic()
        if self.window is None:
            return None
        deadline, window = self.window
        if deadline <= now or window["id"] != key or window["device"] != device:
            return None
        self.window = None
        self.prune(now)
        self.claims[key] = (now + CAPTURE_TTL, device, window["origin"], window["thread"], wake)
        return {"origin": window["origin"], "thread": window["thread"], "upload_within_s": CAPTURE_TTL}

    def take_claim(self, key, device, thread):
        self.prune(time.monotonic())
        claim = self.claims.get(key)
        if claim and claim[1] == device and claim[3] == thread:
            del self.claims[key]
            self.uploads[key] = (time.monotonic() + CAPTURE_TTL, *claim[1:])
            return claim[2]
        return None

    def finish_upload(self, key, device):
        claim = self.uploads.get(key)
        if claim and claim[1] == device:
            del self.uploads[key]
            return True
        return False

    def cancel(self, key, device, permits):
        if self.window:
            _, window = self.window
            if window["id"] == key and window["device"] == device and permits(window["origin"]):
                self.window = None
                return True
        for pending in (self.claims, self.uploads):
            claim = pending.get(key)
            if claim and claim[1] == device and permits(claim[2]):
                del pending[key]
                return True
        return False

    def is_wake_claim(self, key, device, thread):
        claim = self.claims.get(key)
        return bool(claim and claim[0] > time.monotonic() and claim[1] == device
                    and claim[3] == thread and claim[4])
