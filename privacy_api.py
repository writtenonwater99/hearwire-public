"""Paired-device privacy review and origin-bound purge commands."""

from dataclasses import dataclass
import json
import sqlite3
import time
from urllib.parse import urlsplit
import uuid

import hub_store as store
import privacy

KIND = "privacy_purge"
BASE = "/v1/privacy/purge"
TTL = 120
MAX_REVIEWS = 128


def categories(value):
    if (type(value) is not list or not 1 <= len(value) <= len(privacy.CATEGORIES)
            or not all(type(item) is str and item in privacy.CATEGORIES for item in value)
            or len(set(value)) != len(value)):
        raise ValueError("invalid categories")
    return value


def valid_report(data, selected, remove):
    keys = {"count", "bytes", "failed"} if remove else {"count", "bytes"}
    return (type(data) is dict and data.keys() == set(selected)
            and all(type(row) is dict and row.keys() == keys
                    and all(type(n) is int and 0 <= n < 2**63 for n in row.values()) for row in data.values()))


def receive(record):
    """A relay only executes commands from its assigned hub, for its own storage."""
    try:
        selected = categories(record.get("categories"))
        remove = record.get("remove")
        if type(remove) is not bool or (remove and record.get("confirmed") is not True):
            raise ValueError("invalid confirmation")
        return True, privacy.selected_storage(selected, remove=remove)
    except (ValueError, OSError, sqlite3.Error, TypeError):
        return False, "privacy operation failed"


def origins(hub):
    return [None, *(d["id"] for d in store.records(hub.root)
                    if d.get("transport") == "ssh" and d["id"] != hub.machine)]


def outcome(hub, origin, selected, remove):
    if origin not in origins(hub):
        return 404, "not_found"
    if origin is None:
        data = privacy.selected_storage(selected, remove=remove, hub_root=hub.root)
        if remove:
            with hub.lock, hub.inbox.lock:
                if {"events", "inbox", "sessions", "kept_audio"}.intersection(selected):
                    hub.clear_event_history()
                if "events" in selected:
                    hub.recent.clear()
                    hub.recent_origins.clear()
                    hub.policy.last = None
                if "kept_audio" in selected:
                    hub.inbox.lines.clear()
                if "inbox" in selected or "sessions" in selected:
                    hub.inbox.records.clear()
                    hub.inbox.next_scan = 0
        return 200, data
    # Receipts are hub-only. Older relays reject the entire command if this
    # category is present, including a purge of otherwise supported categories.
    remote_categories = [item for item in selected if item != "delivery_receipts"]
    data = {}
    if remote_categories:
        reply = hub.command(origin, KIND, dict(categories=remote_categories, remove=remove, confirmed=remove, private=True))
        if reply.get("status") in ("queued", "expired"):
            return 504, "machine_timeout"
        data = reply.get("data")
        if reply.get("status") != "ok" or not valid_report(data, remote_categories, remove):
            return 502, "machine_failed"
    if "delivery_receipts" in selected:
        row = {"count": 0, "bytes": 0, "status": "not_supported"}
        data["delivery_receipts"] = dict(row, failed=0) if remove else row
    return 200, data


@dataclass
class Review:
    device: str
    origin: str | None
    categories: list
    deadline: float
    running: bool = False
    result: dict | None = None


def error(handler, status, code):
    return handler.reply(dict(error=code, code=code), status)


class Purges:
    def __init__(self, hub):
        self.hub = hub
        self.reviews = {}

    def preview(self, handler, body):
        if body.keys() != {"origin", "categories"}:
            raise ValueError("invalid preview")
        origin, selected = body["origin"], categories(body["categories"])
        if origin is not None and (not isinstance(origin, str) or not store.ID.fullmatch(origin)):
            raise ValueError("invalid origin")
        status, data = outcome(self.hub, origin, selected, False)
        if status != 200:
            return error(handler, status, data)
        key = uuid.uuid4().hex
        now = time.monotonic()
        with self.hub.lock:
            self.reviews = {k: r for k, r in self.reviews.items() if r.running or r.deadline > now}
            if len(self.reviews) >= MAX_REVIEWS:
                return error(handler, 409, "purge_in_progress")
            self.reviews[key] = Review(handler.device, origin, selected, now + TTL)
        return handler.reply(dict(origin=origin, reviewId=key, expiresIn=TTL, categories=data))

    def audit(self, review, key, result):
        store.talk(self.hub.root, "log", json.dumps(dict(id=key, mic=review.device, origin=review.origin,
                       verdict="privacy_purge", categories=review.categories, outcome=result)))

    def apply(self, handler, body):
        key = body.get("reviewId")
        if body.keys() - {"reviewId", "confirmed"} or not isinstance(key, str) or not store.GROUP_ID.fullmatch(key):
            raise ValueError("invalid review")
        with self.hub.lock:
            review = self.reviews.get(key)
            if not review or review.device != handler.device or review.deadline <= time.monotonic():
                return error(handler, 404, "not_found")
            if body.get("confirmed") is not True:
                return error(handler, 409, "confirmation_required")
            if review.running:
                return error(handler, 409, "purge_in_progress")
            if review.result is not None:
                return handler.reply(review.result)
            review.running = True
        result = None
        try:
            self.audit(review, key, "requested")
            status, data = outcome(self.hub, review.origin, review.categories, True)
            if status == 200:
                result = dict(origin=review.origin, categories=data)
                self.audit(review, key, "partial" if any(row["failed"] for row in data.values()) else "completed")
            else:
                self.audit(review, key, data)
        finally:
            with self.hub.lock:
                review.running = False
                review.result = result
                if result is None:
                    self.reviews.pop(key, None)
        return handler.reply(result) if status == 200 else error(handler, status, data)


def dispatch(handler):
    if handler.device_form not in ("phone", "tablet"):
        return error(handler, 403, "forbidden")
    target = urlsplit(handler.path)
    try:
        if target.query or target.fragment:
            raise ValueError("unexpected query")
        if handler.command == "GET":
            return handler.reply(dict(origins=origins(handler.hub), categories=privacy.CATEGORIES))
        body = handler.body(4096)
        if target.path == BASE:
            return handler.hub.purges.apply(handler, body)
        return handler.hub.purges.preview(handler, body)
    except (ValueError, TypeError):
        return error(handler, 400, "invalid_input")
    except (OSError, sqlite3.Error):
        return error(handler, 502, "machine_failed")
