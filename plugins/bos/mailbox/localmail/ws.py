"""Minimal WebSocket client (RFC 6455) over a Unix socket, for the Codex app-server control socket.

Text and binary messages are read as JSON. Client frames are masked; server pings are answered;
fragmented messages are reassembled; a close frame is answered and raised as WSClosed.
"""
import base64
import hashlib
import json
import os
import select
import socket
import struct
import threading
import time

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONT = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA

MAX_MESSAGE = 64 * 1024 * 1024
MAX_HEADER = 64 * 1024
IO_TIMEOUT = 30.0  # bound on one blocking send once connected


class WSError(Exception):
    """The handshake failed or the peer broke the protocol."""


class WSClosed(WSError):
    """The connection is closed (close frame, EOF or a protocol error)."""

    def __init__(self, code=None, reason=""):
        self.code = code
        self.reason = reason
        super().__init__("websocket closed" + ("" if code is None else " (%d%s)" % (code, ": " + reason if reason else "")))


def accept_for(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + GUID).encode("ascii")).digest()).decode("ascii")


def mask_bytes(key: bytes, data: bytes) -> bytes:
    n = len(data)
    if n == 0:
        return b""
    k = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(k, "big")).to_bytes(n, "big")


def encode_frame(opcode: int, payload: bytes, mask: bool, fin: bool = True) -> bytes:
    """One frame. Clients mask (mask=True); servers do not."""
    b0 = (0x80 if fin else 0) | opcode
    n = len(payload)
    m = 0x80 if mask else 0
    if n < 126:
        head = struct.pack("!BB", b0, m | n)
    elif n < 65536:
        head = struct.pack("!BBH", b0, m | 126, n)
    else:
        head = struct.pack("!BBQ", b0, m | 127, n)
    if mask:
        key = os.urandom(4)
        return head + key + mask_bytes(key, payload)
    return head + payload


def parse_frame(buf):
    """(fin, rsv, opcode, masked, payload, consumed) for the first complete frame in buf, else None.

    A masked payload is returned unmasked."""
    if len(buf) < 2:
        return None
    b0, b1 = buf[0], buf[1]
    n = b1 & 0x7F
    i = 2
    if n == 126:
        if len(buf) < 4:
            return None
        n = struct.unpack("!H", buf[2:4])[0]
        i = 4
    elif n == 127:
        if len(buf) < 10:
            return None
        n = struct.unpack("!Q", buf[2:10])[0]
        i = 10
    masked = bool(b1 & 0x80)
    key = b""
    if masked:
        if len(buf) < i + 4:
            return None
        key = bytes(buf[i:i + 4])
        i += 4
    if n > MAX_MESSAGE:
        raise WSError("frame too large: %d bytes" % n)
    if len(buf) < i + n:
        return None
    payload = bytes(buf[i:i + n])
    if masked:
        payload = mask_bytes(key, payload)
    return bool(b0 & 0x80), (b0 >> 4) & 0x7, b0 & 0x0F, masked, payload, i + n


class WS(object):
    """A connected client. send_json is safe from several threads; recv_json from one at a time."""

    def __init__(self, sock: socket.socket, leftover: bytes = b""):
        self.sock = sock
        self._buf = bytearray(leftover)
        self._send_lock = threading.Lock()
        self._recv_lock = threading.Lock()
        self._frag_op = None
        self._frags = []
        self._frag_len = 0
        self._closed = False  # we sent a close frame or the socket is gone
        self.close_code = None

    # sending

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        data = encode_frame(opcode, payload, mask=True)
        with self._send_lock:
            if self._closed and opcode != OP_CLOSE:
                raise WSClosed(self.close_code)
            try:
                self.sock.sendall(data)
            except OSError as e:
                self._closed = True
                raise WSClosed(None, str(e))

    def send_text(self, text: str) -> None:
        self._send_frame(OP_TEXT, text.encode("utf-8"))

    def send_json(self, obj) -> None:
        self.send_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))

    def ping(self, payload: bytes = b"") -> None:
        self._send_frame(OP_PING, payload)

    # receiving

    def _fail(self, code: int, reason: str):
        try:
            if not self._closed:
                self._send_frame(OP_CLOSE, struct.pack("!H", code) + reason.encode("utf-8")[:120])
        except WSClosed:
            pass
        self._closed = True
        self._shutdown()
        self.close_code = code
        raise WSClosed(code, reason)

    def _read_more(self, deadline) -> None:
        # The socket keeps one fixed timeout (it bounds sendall from other threads); waiting for
        # data is done with select so a short recv deadline never shortens a concurrent send.
        try:
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0 or not select.select([self.sock], [], [], left)[0]:
                    raise socket.timeout("timed out")
            else:
                select.select([self.sock], [], [])
            chunk = self.sock.recv(65536)
        except socket.timeout:
            raise
        except (OSError, ValueError) as e:  # ValueError: select on a closed socket
            self._closed = True
            raise WSClosed(None, str(e))
        if not chunk:
            self._closed = True
            raise WSClosed(None, "connection closed by peer")
        self._buf.extend(chunk)

    def recv_message(self, timeout=None):
        """(opcode, payload) of the next whole data message. socket.timeout when none arrives in time."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._recv_lock:
            while True:
                try:
                    fr = parse_frame(self._buf)  # header checked in place; only a whole payload is copied
                except WSError as e:
                    self._fail(1009, str(e))
                if fr is None:
                    self._read_more(deadline)
                    continue
                fin, rsv, op, masked, payload, used = fr
                del self._buf[:used]
                if rsv:
                    self._fail(1002, "reserved bits set")
                if masked:
                    self._fail(1002, "masked server frame")
                if op >= 0x8:
                    if not fin or len(payload) > 125:
                        self._fail(1002, "bad control frame")
                    if op == OP_PING:
                        self._send_frame(OP_PONG, payload)
                    elif op == OP_CLOSE:
                        code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else None
                        reason = payload[2:].decode("utf-8", "replace")
                        self.close_code = code
                        try:
                            if not self._closed:
                                self._send_frame(OP_CLOSE, payload[:2])
                        except WSClosed:
                            pass
                        self._closed = True
                        self._shutdown()
                        raise WSClosed(code, reason)
                    elif op != OP_PONG:
                        self._fail(1002, "unknown control opcode %d" % op)
                    continue
                if op == OP_CONT:
                    if self._frag_op is None:
                        self._fail(1002, "continuation without a start")
                elif op in (OP_TEXT, OP_BINARY):
                    if self._frag_op is not None:
                        self._fail(1002, "new message inside a fragmented one")
                    self._frag_op = op
                else:
                    self._fail(1002, "unknown opcode %d" % op)
                self._frags.append(payload)
                self._frag_len += len(payload)
                if self._frag_len > MAX_MESSAGE:
                    self._fail(1009, "message too large")
                if fin:
                    op, data = self._frag_op, b"".join(self._frags)
                    self._frag_op, self._frags, self._frag_len = None, [], 0
                    return op, data

    def recv_json(self, timeout=None) -> dict:
        op, data = self.recv_message(timeout)
        try:
            return json.loads(data.decode("utf-8"))
        except ValueError as e:
            raise WSError("not JSON: %s" % e)

    # closing

    def _shutdown(self) -> None:
        try:  # wakes a reader blocked in select on another thread
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    def close(self, code: int = 1000) -> None:
        with self._send_lock:
            was = self._closed
            self._closed = True
        if not was:
            try:
                self.sock.sendall(encode_frame(OP_CLOSE, struct.pack("!H", code), mask=True))
            except OSError:
                pass
        self._shutdown()


def _read_head(sock: socket.socket, deadline: float):
    buf = b""
    while b"\r\n\r\n" not in buf:
        left = deadline - time.monotonic()
        if left <= 0:
            raise socket.timeout("handshake timed out")
        sock.settimeout(left)
        chunk = sock.recv(4096)
        if not chunk:
            raise WSError("connection closed during the handshake")
        buf += chunk
        if len(buf) > MAX_HEADER:
            raise WSError("handshake answer too large")
    head, _, rest = buf.partition(b"\r\n\r\n")
    return head.decode("latin-1"), rest


def handshake(sock: socket.socket, ws_path: str = "/", host: str = "localhost", timeout: float = 10) -> WS:
    deadline = time.monotonic() + timeout
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    req = (
        "GET %s HTTP/1.1\r\n"
        "Host: %s\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        "Sec-WebSocket-Key: %s\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        "\r\n" % (ws_path, host, key)
    )
    sock.settimeout(timeout)
    sock.sendall(req.encode("ascii"))
    head, rest = _read_head(sock, deadline)
    lines = head.split("\r\n")
    parts = lines[0].split(" ", 2)
    if len(parts) < 2 or parts[1] != "101":
        raise WSError("handshake refused: %s" % lines[0])
    headers = {}
    for line in lines[1:]:
        k, sep, v = line.partition(":")
        if sep:
            headers[k.strip().lower()] = v.strip()
    if headers.get("upgrade", "").lower() != "websocket":
        raise WSError("handshake answer without Upgrade: websocket")
    if "upgrade" not in [t.strip().lower() for t in headers.get("connection", "").split(",")]:
        raise WSError("handshake answer without Connection: Upgrade")
    if headers.get("sec-websocket-accept") != accept_for(key):
        raise WSError("bad Sec-WebSocket-Accept")
    sock.settimeout(IO_TIMEOUT)
    return WS(sock, rest)


def connect_unix(path: str, ws_path: str = "/", timeout: float = 10) -> WS:
    """Connect to a WebSocket server listening on a Unix socket."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(timeout)
        s.connect(str(path))
        return handshake(s, ws_path=ws_path, timeout=timeout)
    except BaseException:
        s.close()
        raise
