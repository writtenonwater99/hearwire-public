import io
import json
import os
from queue import Queue
import threading

import mcp_server as server

from suite_support import WAIT_TIMEOUT


class Output:
    def __init__(self):
        self.messages = Queue()

    def write(self, line):
        self.messages.put(json.loads(line))

    def flush(self):
        pass


class Backend:
    def __init__(self):
        self.cancelled = threading.Event()

    def ask(self, *, question, options, cancel, invocation_id, progress):
        progress(1)
        if cancel.wait(WAIT_TIMEOUT):
            self.cancelled.set()
        return {"answer": options[0]}

    def inbox(self):
        raise RuntimeError("private details")

    def speak(self, *, text):
        raise server.ToolError("forbidden", "private details")


def test_protocol():
    backend = Backend()
    read, write = os.pipe()
    output = Output()
    with os.fdopen(read, "rb") as reader, os.fdopen(write, "wb", buffering=0) as writer:
        worker = threading.Thread(target=server.serve, args=(backend, reader, output))
        worker.start()

        def send(method, rid=None, **params):
            msg = dict(jsonrpc="2.0", method=method, params=params)
            if rid is not None:
                msg["id"] = rid
            writer.write(json.dumps(msg).encode() + b"\n")

        def receive():
            return output.messages.get(timeout=WAIT_TIMEOUT)

        try:
            send("tools/list", 0)
            assert "error" in receive()
            send("initialize", 1, protocolVersion="future")
            assert receive()["result"]["protocolVersion"] == server.VERSIONS[0]
            send("notifications/initialized")
            send("tools/list", 2)
            assert [t["name"] for t in receive()["result"]["tools"]] == list(server.FIELDS)
            send("tools/call", 3, name="ask", arguments={"question": "Which?", "options": ["A", "B"]},
                 _meta={"progressToken": "abc"})
            assert receive()["params"] == {"progressToken": "abc", "progress": 1}
            send("ping", 4)
            assert receive()["id"] == 4
            send("notifications/cancelled", requestId=3)
            assert backend.cancelled.wait(WAIT_TIMEOUT)
            for name, args, code in [("ask", {"question": "?", "options": ["A", "a"]}, "invalid_input"),
                                     ("inbox", {"origin": "other"}, "invalid_input"),
                                     ("speak", {"text": "hello"}, "forbidden"),
                                     ("inbox", {}, "unavailable")]:
                send("tools/call", 5, name=name, arguments=args)
                result = receive()["result"]
                assert result["isError"] and result["structuredContent"] == {"code": code}
                assert "private" not in repr(result)
        finally:
            writer.close()
            worker.join(WAIT_TIMEOUT)
        assert not worker.is_alive()


def test_bad_frames_recover():
    wire = (b'x' * (server.MAX_LINE + 3) + b'\n\xff\n[]\n'
            b'{"jsonrpc":"2.0","method":"ping","id":1}\n')
    output = io.BytesIO()
    assert server.serve(None, io.BytesIO(wire), output) == 0
    messages = [json.loads(line) for line in output.getvalue().splitlines()]
    assert [m["error"]["code"] for m in messages[:-1]] == [-32700, -32700, -32600]
    assert messages[-1]["result"] == {}


def test_short_call_completes_at_eof():
    class Echo:
        def speak(self, *, text):
            return {"queued": True}

    lines = [
        {"method": "initialize", "id": 0, "params": {"protocolVersion": server.VERSIONS[-1]}},
        {"method": "notifications/initialized"},
        {"method": "tools/call", "id": 1, "params": {"name": "speak", "arguments": {"text": "hi"}}},
    ]
    wire = "".join(json.dumps(dict(jsonrpc="2.0", **msg)) + "\n" for msg in lines)
    output = io.BytesIO()
    server.serve(Echo(), io.BytesIO(wire.encode()), output)
    init, call = [json.loads(line)["result"] for line in output.getvalue().splitlines()]
    assert init["protocolVersion"] == server.VERSIONS[-1]
    assert json.loads(call["content"][0]["text"]) == call["structuredContent"] == {"queued": True}


def test_binding_and_invocation_generation():
    class Cards:
        bound = True

        def show_image(self, *, path, invocation_id):
            return {"card": invocation_id}

        def share_link(self, *, url, invocation_id):
            return {"card": invocation_id}

    backend = Cards()
    messages = [
        {"method": "initialize", "id": 0, "params": {"protocolVersion": server.VERSIONS[0]}},
        {"method": "notifications/initialized"},
        {"method": "tools/list", "id": 1},
        {"method": "tools/call", "id": 2, "params": {"name": "share_link", "arguments": {"url": "https://example.org"}}},
        {"method": "tools/call", "id": 3, "params": {"name": "show_image", "arguments": {"path": "card.png"}}},
    ]
    def run():
        output = io.BytesIO()
        wire = b"".join(json.dumps(dict(jsonrpc="2.0", **m)).encode() + b"\n" for m in messages)
        server.serve(backend, io.BytesIO(wire), output)
        return {m["id"]: m["result"] for m in map(json.loads, output.getvalue().splitlines())}

    first, second = run(), run()
    assert len({r[i]["structuredContent"]["card"] for r in (first, second) for i in (2, 3)}) == 4
    backend.bound = False
    unbound = run()
    assert unbound[1]["tools"] == []
    assert unbound[2]["structuredContent"] == {"code": "unbound_session"}
