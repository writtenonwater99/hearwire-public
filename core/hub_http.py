"""Connection admission and bounded request framing for the hub."""
import io
import json
import re
import select
import socket
import socketserver
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


REQUEST_TIMEOUT = 10
PREAUTH_TIMEOUT = 2
PREAUTH_SOCKETS = 16
PREAUTH_WORKERS = 8
HEADER_BYTES = 16 * 1024
HEADER_END = re.compile(rb"\r?\n\r?\n")
MAX_CONNECTIONS = 32
MAX_STREAMS = 16
# Every hub reply belongs to the device that asked for it: nothing is stored, sniffed or referred.
SECURITY_HEADERS = (("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
                    ("Cache-Control", "no-store"))


def event_cursor(values):
    """None for an omitted cursor, -1 for an invalid one."""
    if values is None:
        return None
    if len(values) != 1 or not re.fullmatch(r"[0-9]{1,20}", values[0]):
        return -1
    return int(values[0])


def event_packet(event, data, sequence):
    payload = json.dumps(dict(data, sequence=sequence))
    return f"event: {event}\ndata: {payload}\nid: {sequence}\n\n".encode()


class BodyError(Exception):
    def __init__(self, status, code):
        self.status = status
        self.code = code


class HeaderReader(io.RawIOBase):
    """Apply a wall-clock deadline even when a peer keeps sending small fragments."""

    deadline = None

    def __init__(self, connection, prefix=b""):
        self.connection = connection
        self.raw = connection.makefile("rb", buffering=0)
        self.prefix = memoryview(prefix)

    def readable(self):
        return True

    def readinto(self, buffer):
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("request header deadline")
            self.connection.settimeout(remaining)
        if self.prefix:
            size = min(len(buffer), len(self.prefix))
            buffer[:size] = self.prefix[:size]
            self.prefix = self.prefix[size:]
            return size
        return self.raw.readinto(buffer)

    def close(self):
        self.raw.close()
        super().close()


class HTTPHandler(BaseHTTPRequestHandler):
    timeout = REQUEST_TIMEOUT

    def setup(self):
        super().setup()
        self.rfile.close()
        prefix = getattr(self.server, "take_prefix", None)
        self.header_reader = HeaderReader(self.request, prefix(self.request) if prefix else b"")
        self.rfile = io.BufferedReader(self.header_reader)

    def handle_one_request(self):
        self.header_reader.deadline = time.monotonic() + min(self.timeout, PREAUTH_TIMEOUT)
        try:
            super().handle_one_request()
        except BodyError as exc:
            self.close_connection = True
            self.reply({"error": exc.code, "code": exc.code}, exc.status)
        except (ConnectionError, RecursionError):
            self.close_connection = True

    def parse_request(self):
        try:
            return super().parse_request()
        finally:
            self.header_reader.deadline = None
            self.connection.settimeout(self.timeout)

    def send_response(self, code, message=None):
        # A final response from the validation pool ends admission. Release the
        # slot before the client sees the rejection.
        release = getattr(self.server, "release_validator", None)
        if code >= 200 and release is not None and release():
            self.preauth_rejected = True
        super().send_response(code, message)

    def send_response_only(self, code, message=None):
        self._header_names = set()
        super().send_response_only(code, message)

    def send_header(self, keyword, value):
        names = getattr(self, "_header_names", None)
        if names is not None:
            names.add(keyword.lower())
        super().send_header(keyword, value)

    def end_headers(self):
        # Every reply gets these, including the standard library's own error pages (send_error),
        # pre-auth errors and the event stream. A header the reply already set is not repeated.
        sent = getattr(self, "_header_names", None) or set()
        for name, value in SECURITY_HEADERS:
            if name.lower() not in sent:
                self.send_header(name, value)
        self._header_names = None
        super().end_headers()

    def finish(self):
        try:
            super().finish()
        finally:
            # A small request body may still be arriving after an early rejection.
            # Finish the response before discarding a bounded amount of input.
            try:
                self.connection.shutdown(socket.SHUT_WR)
                if getattr(self, "headers", None) and not getattr(self, "body_consumed", False):
                    if self.headers.get("Content-Length") or self.headers.get("Transfer-Encoding"):
                        self.connection.settimeout(0 if getattr(self, "preauth_rejected", False) else .05)
                        self.connection.recv(16384)
            except OSError:
                pass

    def log_message(self, format, *args):
        pass

    def admit_authenticated(self):
        admit = getattr(self.server, "admit_authenticated", None)
        if admit is not None and not admit():
            raise BodyError(503, "connection_limit")


class _Validators(threading.BoundedSemaphore):
    def __init__(self, value, wake):
        super().__init__(value)
        self.wake = wake

    def release(self, n=1):
        super().release(n)
        self.wake()


class HubServer(ThreadingHTTPServer):
    request_queue_size = MAX_CONNECTIONS

    def __init__(self, address, handler, *, connections=MAX_CONNECTIONS, exclusive_address=False):
        self.exclusive_address = exclusive_address
        if exclusive_address:
            self.allow_reuse_address = False
        self.slots = threading.BoundedSemaphore(connections)
        self.single_slot = connections == 1
        self.admission = threading.local()
        self.awaiting_headers = {}
        self._prefixes = {}
        self._stopping = threading.Event()
        self._stopped = threading.Event()
        super().__init__(address, handler)
        self._read_wake, self._write_wake = socket.socketpair()
        self._read_wake.setblocking(False)
        self._write_wake.setblocking(False)
        self.validators = _Validators(PREAUTH_WORKERS, self._wake)

    def server_bind(self):
        # http.server's bind calls socket.getfqdn(), a reverse lookup of this machine's own
        # name. Where that name does not resolve (seen on a clean macOS machine) it blocks hub
        # start for many seconds, and it is a DNS query the hub has no reason to make.
        if self.exclusive_address:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port

    def _wake(self):
        try:
            self._write_wake.send(b"\0")
        except OSError:
            pass

    def serve_forever(self, poll_interval=None):
        self._stopped.clear()
        self.socket.setblocking(False)
        try:
            while not self._stopping.is_set():
                watching = [self.socket, self._read_wake]
                deadline = None
                for request, (_, until, _, complete) in self.awaiting_headers.items():
                    if not complete:
                        watching.append(request)
                    deadline = until if deadline is None else min(deadline, until)
                timeout = None if deadline is None else max(0, deadline - time.monotonic())
                readable, _, _ = select.select(watching, [], [], timeout)
                if self._read_wake in readable:
                    try:
                        self._read_wake.recv(4096)
                    except BlockingIOError:
                        pass
                if self._stopping.is_set():
                    break
                if self.socket in readable:
                    self._handle_request_noblock()
                self.service_actions()
        finally:
            self._stopping.clear()
            self._stopped.set()

    def shutdown(self):
        self._stopping.set()
        self._wake()
        self._stopped.wait()

    def process_request(self, request, address):
        if self.single_slot and self.slots.acquire(blocking=False):
            self.start_request(request, address, self.slots)
            return
        request.setblocking(False)
        if len(self.awaiting_headers) >= PREAUTH_SOCKETS:
            oldest_incomplete = self.service_actions()
            if len(self.awaiting_headers) >= PREAUTH_SOCKETS:
                if oldest_incomplete is None:
                    self.reject(request)
                    return
                del self.awaiting_headers[oldest_incomplete]
                self.reject(oldest_incomplete)
        deadline = time.monotonic() + min(PREAUTH_TIMEOUT, self.RequestHandlerClass.timeout)
        self.awaiting_headers[request] = address, deadline, bytearray(), False

    def service_actions(self):
        now = time.monotonic()
        oldest_incomplete = None
        for request, (address, deadline, header, complete) in list(self.awaiting_headers.items()):
            if now >= deadline:
                del self.awaiting_headers[request]
                self.shutdown_request(request)
                continue
            if not complete:
                try:
                    block = request.recv(HEADER_BYTES - len(header))
                except BlockingIOError:
                    block = None
                except OSError:
                    block = b""
                if block:
                    header.extend(block)
                    complete = bool(HEADER_END.search(header))
                    self.awaiting_headers[request] = address, deadline, header, complete
                if block == b"" or (len(header) == HEADER_BYTES and not complete):
                    del self.awaiting_headers[request]
                    self.shutdown_request(request)
                    continue
            if complete:
                slot = self.slots if self.single_slot else self.validators
                if slot.acquire(blocking=False):
                    del self.awaiting_headers[request]
                    self._prefixes[request] = header
                    self.start_request(request, address, slot)
                elif self.single_slot:
                    del self.awaiting_headers[request]
                    self.reject(request)
            elif oldest_incomplete is None:
                oldest_incomplete = request
        return oldest_incomplete

    def take_prefix(self, request):
        return self._prefixes.pop(request, b"")

    def reject(self, request):
        try:
            # Drain immediately available bytes before closing on Windows.
            request.recv(HEADER_BYTES)
        except OSError:
            pass
        try:
            body = b'{"error":"connection_limit","code":"connection_limit"}'
            request.send(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n"
                         b"Content-Type: application/json\r\nContent-Length: "
                         + str(len(body)).encode() + b"\r\n\r\n" + body)
        except OSError:
            pass
        finally:
            self.shutdown_request(request)

    def start_request(self, request, address, slot):
        try:
            super().process_request(request, address)
        except BaseException:
            self._prefixes.pop(request, None)
            slot.release()
            raise

    def process_request_thread(self, request, address):
        self.admission.slot = self.slots if self.single_slot else self.validators
        try:
            super().process_request_thread(request, address)
        finally:
            self._prefixes.pop(request, None)
            if self.admission.slot is not None:
                self.admission.slot.release()

    def release_validator(self):
        if self.admission.slot is not self.validators:
            return False
        self.admission.slot = None
        self.validators.release()
        return True

    def admit_authenticated(self):
        if self.admission.slot is self.slots:
            return True
        if not self.slots.acquire(blocking=False):
            return False
        self.release_validator()
        self.admission.slot = self.slots
        return True

    def server_close(self):
        for request in self.awaiting_headers:
            self.shutdown_request(request)
        self.awaiting_headers.clear()
        self._write_wake.close()
        self._read_wake.close()
        super().server_close()

    def handle_error(self, request, address):
        # Request traces can include local filenames or client data.
        pass


def check_body_size(size, limit, *, oversized=False):
    if size > limit and oversized:
        raise BodyError(413, "body_too_large")
    if not 0 < size <= limit:
        raise BodyError(400, "invalid_input")


def read_bounded(handler, limit, *, oversized=False):
    cached = getattr(handler, "_receipt_body", None)
    if cached is not None:
        check_body_size(len(cached), limit, oversized=oversized)
        return cached
    headers = handler.headers
    lengths = headers.get_all("Content-Length", [])
    if (headers.get_all("Transfer-Encoding") or len(lengths) != 1
            or not re.fullmatch(r"[0-9]{1,10}", lengths[0])):
        raise BodyError(400, "invalid_input")
    size = int(lengths[0])
    check_body_size(size, limit, oversized=oversized)
    deadline = time.monotonic() + REQUEST_TIMEOUT
    body = bytearray()
    try:
        while len(body) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BodyError(408, "upload_timeout")
            handler.connection.settimeout(remaining)
            chunk = handler.rfile.read1(min(65536, size - len(body)))
            if not chunk:
                raise BodyError(400, "invalid_input")
            body.extend(chunk)
    except TimeoutError:
        raise BodyError(408, "upload_timeout") from None
    finally:
        handler.connection.settimeout(REQUEST_TIMEOUT)
    handler.body_consumed = True
    raw = bytes(body)
    if getattr(handler, "_buffer_receipt_body", False):
        handler._receipt_body = raw
    return raw
