import io
import json
import os
import secrets
import time
import uuid
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest

import conversation_grants as grants
import hub
import mcp_backend
import mcp_cli
from test_delivery_receipts import request, running, token_registry
from test_standalone_roundtrip import swatches


def test_issue_install_and_pin_without_exposing_or_replacing_legacy(tmp_path, monkeypatch, capsys):
    spool, home, transfer = tmp_path / "spool", tmp_path / "origin", tmp_path / "transfer"
    spool.mkdir()
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    args = ["enrollment", "issue", "--hub-spool", str(spool), "--origin", "desk", "--hub-url",
            "http://127.0.0.1:3790", "--output", str(transfer)]
    assert mcp_cli.cli(args) == 0
    grant = next(iter(hub.store.token_registry(spool / grants.REGISTRY).values()))["grant"]
    assert mcp_cli.cli(["enrollment", "install", "--file", str(transfer)]) == 0
    legacy = home / ".hearwire/mcp-relay.json"
    limited = legacy.with_name(grants.LOCAL)
    config = mcp_backend._private_json(limited)
    def verify_private(path, owner_only):
        if os.name == "nt":
            from windows_acl import check_open_file
            with path.open("rb") as stream:
                assert check_open_file(path, stream, owner_only=owner_only)
        else:
            assert path.stat().st_uid == os.getuid() and path.stat().st_mode & 0o077 == 0
    for path in (limited, transfer):
        verify_private(path, True)
    verify_private(spool / grants.REGISTRY, False)
    assert grants.TOKEN.fullmatch(config["token"]) and not legacy.exists()
    broad = dict(config, token=secrets.token_urlsafe(32))
    grants.write_new(legacy, json.dumps(broad).encode())
    assert grants.selected(legacy) == limited
    assert grants.selected(legacy, mcp_backend.enrollment_fingerprint(broad)) == legacy
    capsys.readouterr()
    assert mcp_cli.cli(["bind","--conversation-only","--title","Generic editor","--agent","Other MCP client",
                        "--artifacts",str(home)]) == 0
    generic_path = Path(capsys.readouterr().out.strip())
    generic = mcp_backend.load(generic_path, legacy)
    assert generic.bound and generic.binding.agent == "Other MCP client" and not generic.secret_tool_available
    binding = mcp_backend.create_binding("Managed scope", "codex", home, limited, conversation_only=True)
    def server_name(path):
        command = mcp_cli._provider_command("claude", "claude", path, None)
        return next(iter(json.loads(command[2])["mcpServers"]))
    assert server_name(binding) != server_name(generic_path)
    assert mcp_backend.load(binding, legacy).bound
    assert mcp_backend._private_json(binding)["thread"].startswith("mcp:" + sha256(config["token"].encode()).hexdigest()[:12])
    limited.unlink()
    assert not mcp_backend.load(binding, legacy).bound
    with pytest.raises(SystemExit):
        mcp_cli.cli(["enrollment", "install", "--file", str(legacy)])
    with pytest.raises(SystemExit):
        mcp_cli.cli(args)
    assert mcp_cli.cli(["enrollment","revoke","--id",grant,"--hub-spool",str(spool)]) == 0
    printed = capsys.readouterr()
    assert config["token"] not in printed.out + printed.err
    assert broad["token"] not in printed.out + printed.err
    assert hub.store.token_registry(spool / grants.REGISTRY) == {}
    verify_private(spool / grants.REGISTRY, False)
    assert not (spool / "rich-relays.json").exists() and mcp_backend._private_json(legacy) == broad


def test_conversation_grant_exact_ownership_and_revocation(tmp_path, monkeypatch):
    image = pytest.importorskip("PIL.Image")
    service = hub.Hub(tmp_path / "spool", verification=Mock(), render_phone=False)
    monkeypatch.setattr(hub.device_scope, "settings", lambda: {})
    phone, broad = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    token_registry(service.root, {phone: {"device": "phone", "form": "phone"}})
    hub.store.write(service.root / "rich-relays.json", json.dumps({sha256(broad.encode()).hexdigest(): {"origin":"desk"}}))
    with running(service) as server:
        def enrollment(machine):
            path = tmp_path / uuid.uuid4().hex
            grant = grants.issue(service.root, machine, f"http://127.0.0.1:{server.server_port}", path)
            token = mcp_backend._private_json(path)["token"]
            return grant, token, "mcp:" + grants.session_id(path.with_name(grants.LOCAL), token)
        def req(method, path, data=None, token=phone, **kwargs):
            return request(server, method, "/v1/" + path, data, token=token, **kwargs)

        grant, token, thread = enrollment("desk")
        _, peer, peer_thread = enrollment("desk")
        _, other, other_thread = enrollment("not-desk")
        session = dict(title="Same title", agent="codex", thread=thread)
        real = dict(origin="desk", thread=thread)
        # A preexisting full-scope session is protected even if its ID matches this namespace.
        collision = "mcp:" + grants.session_id(tmp_path / grants.LOCAL, token)
        assert req("POST","relay/session",dict(session,thread=collision),broad)[0] == 200
        assert req("POST","relay/session",dict(session,thread=collision),token)[0] == 403
        for auth, dest in ((token,thread),(peer,peer_thread),(other,other_thread)):
            assert req("POST","relay/session",dict(session,thread=dest),auth)[0] == 200
        for dest in (collision,peer_thread,other_thread,"raw-native-thread"):
            for op, body in (("session",dict(session,thread=dest)),("speak",dict(thread=dest,text="hello")),
                             ("photo-inbox",dict(thread=dest,proof="a"*43,until=time.time()+30))):
                assert req("POST","relay/"+op,body,token)[0] in (400,403)
            assert req("GET","relay/inbox?thread="+dest,token=token)[0] in (400,403)
        assert req("POST","tell",dict(real,text="Read",via="text",confirmed=True))[0] == 202
        assert req("GET","relay/inbox?thread="+thread,token=token)[1]["messages"][0]["text"] == "Read"
        assert req("POST","relay/speak",dict(thread=thread,text="Agent reply"),token)[0] == 200
        question = dict(id=uuid.uuid4().hex, thread=thread, content=dict(type="ask",question="Which?",options=["A","B"]))
        assert req("POST","relay/cards",question,token)[0] == 201
        card = "relay/cards/" + question["id"]
        for stranger in (peer,other):
            assert req("GET",card,token=stranger)[0] in (403,404)
            assert req("POST",card+"/cancel",{},stranger)[0] in (403,404)
        assert req("POST","cards/"+question["id"]+"/answer",dict(real,index=1,requestId="test"))[0] == 200
        assert req("GET",card,token=token)[1]["answer"] == "B"
        preview = dict(thread=thread, id=uuid.uuid4().hex, content=dict(type="html",html="<button>Open</button>"))
        assert req("POST","relay/cards",preview,token)[0] == 201
        data = io.BytesIO()
        image.new("RGB",(4,4),"green").save(data,format="PNG")
        for dest, expected in ((peer_thread,403),(thread,201)):
            assert req("POST","relay/assets",data.getvalue(),token,media="image/png",
                       extra={"X-Hearwire-Thread":dest})[0] == expected
        receiver = dict(thread=thread,proof="z"*43,until=time.time()+60)
        group = {"X-Hearwire-Photo-Group":"1"}
        assert req("POST","relay/photo-inbox",receiver,token,extra=group)[0] == 200
        assert req("POST","cards/photo",dict(real,text="Colors",images=swatches(),attempt=str(uuid.uuid4()),confirmed=True))[0] == 202
        assert len(req("POST","relay/photo-inbox",receiver,token,extra=group)[1]["images"]) == 2
        managed = "mcp:" + grants.session_id(tmp_path / grants.LOCAL, token)
        open_managed = dict(thread=managed,op="open",proof="p"*43,title="Managed",agent="codex")
        assert req("POST","relay/managed",open_managed,token)[0] == 200
        assert req("POST","relay/managed",open_managed,peer)[0] == 403
        ident = "b"*32
        for method, path in (("POST","relay/approvals"),("POST","relay/approvals/"+ident+"/take"),
                             ("POST","relay/secret-requests/challenge"),("POST","relay/secret-requests"),
                             ("POST","relay/secret-requests/"+ident+"/claim"),("GET","state"),
                             ("POST","tell"),("POST","mute"),("POST","t3/action")):
            assert req(method,path,{} if method=="POST" else None,token)[0] in (401,403)
        grants.revoke(service.root,grant)
        assert req("POST","relay/session",session,token)[0] == 401
        assert req("GET",card,token=token)[0] == 401
        assert req("GET","relay/inbox?thread="+peer_thread,token=peer)[0] == 200
        assert req("POST","relay/session",dict(session,thread=collision),broad)[0] == 200
