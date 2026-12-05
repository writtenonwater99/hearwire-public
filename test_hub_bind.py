"""The hub must not look its own host name up when it starts.

Found on a clean macOS machine: http.server's bind calls socket.getfqdn(), which blocked hub
start for more than 20 seconds where the machine's name did not resolve.
"""
import socket

import hub_http


class _Handler(hub_http.HTTPHandler):
    pass


def test_hub_start_makes_no_host_name_lookup(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("hub start looked a host name up")

    for name in ("getfqdn", "gethostbyaddr", "gethostbyname", "gethostbyname_ex"):
        monkeypatch.setattr(socket, name, refuse)
    server = hub_http.HubServer(("127.0.0.1", 0), _Handler)
    try:
        assert server.server_name == "127.0.0.1"
        assert server.server_port == server.server_address[1] > 0
    finally:
        server.server_close()
