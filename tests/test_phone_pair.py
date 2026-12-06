"""Tests for GUI & zero-flag CLI phone pairing, Tailscale HTTPS setup, security gates, and first-connect speaker switch."""
import hashlib
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

import hub
import hub_store as store
import phone_pair


def test_phone_pairing_status_matrix(tmp_path):
    # 1. Already configured HTTPS hub_url -> ready immediately.
    st = phone_pair.phone_pairing_status({"hub_url": "https://hub.example.ts.net:8443"}, local_owner=False)
    assert st["ready"] is True
    assert st["hub_url"] == "https://hub.example.ts.net:8443"

    # 2. Local single-machine hub, Tailscale not installed.
    st_missing = phone_pair.phone_pairing_status(
        {}, local_owner=True, probe_fn=lambda: {"state": "missing", "dns_name": None, "cli": None}
    )
    assert st_missing["ready"] is False
    assert st_missing["reason"] == "tailscale_missing"
    assert st_missing["can_enable_https"] is False

    # 3. Local single-machine hub, Tailscale logged out.
    st_off = phone_pair.phone_pairing_status(
        {}, local_owner=True, probe_fn=lambda: {"state": "offline", "dns_name": None, "cli": "/usr/bin/tailscale"}
    )
    assert st_off["ready"] is False
    assert st_off["reason"] == "tailscale_offline"

    # 4. Local single-machine hub, Tailscale running -> offers 1-click enable_https.
    st_ready_to_enable = phone_pair.phone_pairing_status(
        {},
        local_owner=True,
        probe_fn=lambda: {"state": "running", "dns_name": "macbook.example.ts.net", "cli": "/usr/bin/tailscale"},
    )
    assert st_ready_to_enable["ready"] is False
    assert st_ready_to_enable["can_enable_https"] is True
    assert st_ready_to_enable["proposed_url"] == "https://macbook.example.ts.net:8443"


def test_enable_tailscale_https_persists_hub_url_and_surfaces_cert_hint(tmp_path):
    cfg_path = tmp_path / "config.local.json"
    cfg_path.write_text(json.dumps({"hub_serve": True, "device": "mac"}), encoding="utf-8")
    calls = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="Available within your tailnet", stderr="")

    url = phone_pair.enable_tailscale_https(
        hub_port=3790,
        https_port=8443,
        config_path=cfg_path,
        probe_fn=lambda: {"state": "running", "dns_name": "macbook.example.ts.net", "cli": "/usr/bin/tailscale"},
        run_fn=fake_run,
    )
    assert url == "https://macbook.example.ts.net:8443"
    assert calls == [["/usr/bin/tailscale", "serve", "--bg", "--https=8443", "http://127.0.0.1:3790"]]
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["hub_url"] == "https://macbook.example.ts.net:8443"
    assert saved["hub_serve"] is True

    def fake_cert_disabled(_cmd, **_kwargs):
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="HTTPS must be enabled: https://login.tailscale.com/f/serve?node=n123",
        )

    with pytest.raises(ValueError, match=r"https://login\.tailscale\.com/f/serve\?node=n123"):
        phone_pair.enable_tailscale_https(
            config_path=cfg_path,
            probe_fn=lambda: {"state": "running", "dns_name": "macbook.example.ts.net", "cli": "/usr/bin/tailscale"},
            run_fn=fake_cert_disabled,
        )


def test_mint_reuses_existing_phone_slot_adds_secondary_and_auto_switches_speaker(tmp_path):
    root = tmp_path / "spool"
    store.initialize(root)
    with store.locked(root):
        store.register(root, "laptop", "Windows laptop", "windows", "laptop", "ssh")
        store.register(root, "phone", "Phone", "ios", "phone", "app")
        desk_digest = hashlib.sha256(b"desk-secret").hexdigest()
        old_phone_digest = hashlib.sha256(b"old-phone-secret").hexdigest()
        store.write(
            root / "tokens.json",
            json.dumps(
                {
                    desk_digest: {"name": "Windows tray", "device": "laptop", "form": "laptop", "created": "2026-11-30T00:00:00Z"},
                    old_phone_digest: {"name": "Phone", "device": "phone", "form": "phone", "created": "2026-11-26T00:00:00Z"},
                }
            ),
        )
    store.change(root, "switch", "laptop")

    # Default replace=True reuses existing single "phone" slot cleanly and revokes old phone token while keeping laptop token!
    minted = phone_pair.mint_phone_pairing(root, hub_url="https://hub.example.ts.net:8443")
    assert minted["ready"] is True
    assert minted["device"] == "phone"
    assert len(minted["qr_rows"]) >= 21
    assert all(set(r) <= {"0", "1"} for r in minted["qr_rows"])

    parsed = urlsplit(minted["link"])
    assert parsed.scheme == "hearwire" and parsed.netloc == "pair"
    qs = parse_qs(parsed.query)
    assert qs["url"] == ["https://hub.example.ts.net:8443"]
    new_token = qs["token"][0]

    entries = store.token_registry(root / "tokens.json")
    assert desk_digest in entries
    assert old_phone_digest not in entries
    new_digest = hashlib.sha256(new_token.encode("utf-8")).hexdigest()
    assert entries[new_digest]["select_on_first_connect"] is True

    # Before phone connects, speaker is still laptop.
    assert store.state(root)["speaker"] == "laptop"

    # First connection from the newly paired phone switches speaker to "phone" once, then clears the flag!
    assert phone_pair.consume_first_connect_switch(root, f"Bearer {new_token}") is True
    assert store.state(root)["speaker"] == "phone"
    assert phone_pair.consume_first_connect_switch(root, f"Bearer {new_token}") is False

    # Adding a second phone (`replace=False`) allocates a fresh non-colliding slot ("iphone").
    second = phone_pair.mint_phone_pairing(root, hub_url="https://hub.example.ts.net:8443", replace=False)
    assert second["device"] == "iphone"
    third = phone_pair.mint_phone_pairing(root, hub_url="https://hub.example.ts.net:8443", replace=False)
    assert third["device"] == "iphone-2"
    assert third["name"] == "iPhone 2"


def test_hub_endpoint_requires_phone_pairing_grant(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.local.json"
    cfg_file.write_text(
        json.dumps(
            {
                "hub_serve": True,
                "desktop_phone_pairing": ["mac"],
                "desktop_cross_machine": ["laptop"],
                "hub_url": "https://hub.example.ts.net:8443",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HEARWIRE_CONFIG", str(cfg_file))

    root = tmp_path / "spool"
    service = hub.Hub(root, machine="hub")
    with store.locked(root):
        store.register(root, "laptop", "Laptop", "windows", "laptop", "ssh")
        store.register(root, "mac", "MacBook", "macos", "laptop", "ssh")
        store.register(root, "phone", "Phone", "ios", "phone", "app")
        store.register(root, "ipad", "iPad", "ios", "tablet", "app")

    def call(method, device, form, headers=None, body=None):
        captured = {}
        raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
        hdrs = {"Host": "hub.example.ts.net:8443", "Content-Length": str(len(raw_body))}
        if headers:
            hdrs.update(headers)
        handler = SimpleNamespace(
            hub=service,
            device=device,
            device_form=form,
            control_only=form in ("desktop", "laptop"),
            headers=hdrs,
            server=SimpleNamespace(server_port=3790),
            body=lambda _cap=4096: json.loads(raw_body.decode("utf-8")) if raw_body else {},
            reply=lambda data, status=200: captured.update(status=status, data=data),
        )
        if method == "GET":
            phone_pair.handle_get(handler)
        else:
            phone_pair.handle_post(handler)
        return captured["status"], captured["data"]

    # Phone & tablet tokens -> 403 forbidden
    st, _ = call("POST", "phone", "phone", body={"action": "mint"})
    assert st == 403
    st2, _ = call("POST", "ipad", "tablet", body={"action": "mint"})
    assert st2 == 403

    # Remote paired desktop cannot run enable_https remotely -> 403 forbidden
    st3, _ = call("POST", "mac", "laptop", body={"action": "enable_https"})
    assert st3 == 403

    import hub_routes

    desktop = SimpleNamespace(control_only=True, device="laptop", device_form="laptop")
    status_route, match = hub_routes.find("GET", phone_pair.ENDPOINT)
    assert hub_routes.permits(desktop, status_route, match, "")
    mint_route, match = hub_routes.find("POST", phone_pair.ENDPOINT)
    assert not hub_routes.permits(desktop, mint_route, match, "")
    assert hub_routes.permits(SimpleNamespace(control_only=True, device="mac"), mint_route, match, "")

    status, data = call("GET", "laptop", "laptop")
    assert status == 200 and data["ready"] is True
    for replace in (True, False):
        status, data = call("POST", "laptop", "laptop", body={"action": "mint", "replace": replace})
        assert status == 403 and data["code"] == "forbidden"
    status, data = call("POST", "mac", "laptop", body={"action": "mint"})
    assert status == 200 and data["ready"] is True and data["link"].startswith("hearwire://pair?")


def test_windows_local_backend_pair_phone_roundtrip(tmp_path, monkeypatch):
    from desktop.windows.backend import LocalBackend

    cfg_file = tmp_path / "config.local.json"
    cfg_file.write_text(
        json.dumps({"hub_serve": True, "hub_url": "https://pc.example.ts.net:8443"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("HEARWIRE_CONFIG", str(cfg_file))
    root = tmp_path / "spool"
    store.initialize(root)
    with store.locked(root):
        store.register(root, "laptop", "Laptop", "windows", "laptop", "local")
    lb = LocalBackend(root, "laptop", None, None, voice_settings={})
    status = lb.pair_phone_status()
    assert status["ready"] is True
    minted = lb.pair_phone()
    assert minted["ready"] is True
    assert minted["link"].startswith("hearwire://pair?")
    assert len(minted["qr_rows"]) >= 21



def test_ungranted_local_desktop_cannot_replace_existing_phone(tmp_path, monkeypatch):
    config = tmp_path / "config.local.json"
    config.write_text(json.dumps({"hub_serve": True, "hub_url": "https://hub.example.ts.net:8443"}))
    monkeypatch.setenv("HEARWIRE_CONFIG", str(config))
    root = tmp_path / "spool"
    service = hub.Hub(root, machine="hub")
    phone_pair.mint_phone_pairing(root, hub_url="https://hub.example.ts.net:8443")
    registry = (root / "tokens.json").read_bytes()
    responses = []
    handler = SimpleNamespace(hub=service, device="hub", device_form="desktop", control_only=True,
                              headers={"Host": "localhost:3790", "Content-Length": "17"},
                              body=lambda _: {"action": "mint"},
                              reply=lambda data, status=200: responses.append((status, data)))
    phone_pair.handle_get(handler)
    phone_pair.handle_post(handler)
    assert [status for status, _ in responses] == [200, 403]
    assert (root / "tokens.json").read_bytes() == registry


def test_pairing_mint_quota_is_reserved_before_minting(tmp_path, monkeypatch):
    from collections import deque
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    service = hub.Hub(tmp_path, machine="hub")
    started, release = Event(), Event()

    def mint(*_args, **_kwargs):
        started.set()
        assert release.wait(5)
        return {"device": "iphone"}

    def request():
        replies = []
        handler = SimpleNamespace(hub=service, device="desktop", device_form="desktop", control_only=True,
                                  headers={"Host": "hub.example.ts.net", "Content-Length": "17"},
                                  body=lambda _: {"action": "mint"},
                                  reply=lambda data, status=200: replies.append(status))
        phone_pair.handle_post(handler)
        return replies[0]

    monkeypatch.setattr(phone_pair, "_MINT_TIMES", deque())
    monkeypatch.setattr(phone_pair, "MAX_MINTS_PER_MINUTE", 1)
    monkeypatch.setattr(phone_pair, "may_pair", lambda _: True)
    monkeypatch.setattr(phone_pair, "phone_pairing_status",
                        lambda **_: {"ready": True, "hub_url": "https://hub.example.ts.net:8443"})
    monkeypatch.setattr(phone_pair, "mint_phone_pairing", mint)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(request)
        try:
            assert started.wait(5)
            assert pool.submit(request).result(timeout=3) == 429
        finally:
            release.set()
        assert first.result(timeout=5) == 200
