"""Audit hub delivery paths outside the normal machine inbox."""
import json
import threading
import time
import uuid

import hub_store as store


class PreAuthRefusals:
    """Count refused credentials without writing on the request thread."""

    INTERVAL = 300
    PEERS = 64
    MAX_COUNT = 2**31 - 1

    def __init__(self):
        self.lock = threading.Lock()
        self.peers = {}
        self.overflow = 0
        self.deadline = None

    def note(self, address):
        # Use only the socket peer. A client can forge forwarding headers.
        peer = address[0] if isinstance(address, tuple) and address else None
        with self.lock:
            if self.deadline is None:
                self.deadline = time.monotonic() + self.INTERVAL
            if peer in self.peers or len(self.peers) < self.PEERS:
                self.peers[peer] = min(self.MAX_COUNT, self.peers.get(peer, 0) + 1)
            else:
                self.overflow = min(self.MAX_COUNT, self.overflow + 1)

    def flush(self, root):
        with self.lock:
            if self.deadline is None or time.monotonic() < self.deadline:
                return
            record = dict(id=uuid.uuid4().hex, verdict="preauth_refusals",
                          refusals=sum(self.peers.values()) + self.overflow,
                          tracked_peers=len(self.peers), overflow=self.overflow)
            self.peers.clear()
            self.overflow = 0
            self.deadline = None
        store.talk(root, "log", json.dumps(record))


def note_preauth_refusal(handler):
    handler.hub.preauth_refusals.note(getattr(handler, "client_address", None))


def delivery(root, key, device, target, text, *, via, verdict):
    store.talk(root, "log", json.dumps(dict(
        id=key, mic=device, origin=target["origin"], thread=target["thread"],
        text=text[:4000], verdict=verdict, via=via)))
