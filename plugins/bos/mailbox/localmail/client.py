"""Client of the server's Unix socket: one call, the message stream, start on demand."""
import http.client
import json
import socket
import urllib.parse
from pathlib import Path
from typing import Iterator, Optional

from . import paths


class ClientError(Exception):
    """The server answered with an error (status >= 400), or did not answer."""

    def __init__(self, message: str, status: Optional[int] = None, body: Optional[dict] = None):
        super().__init__(message)
        self.status = status
        self.body = body if body is not None else {"error": message}


class NotRunning(ClientError):
    pass


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, sock_path: str, timeout: Optional[float] = None):
        super().__init__("localhost", timeout=timeout)
        self._sock_path = sock_path

    def connect(self) -> None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        try:
            s.connect(self._sock_path)
        except OSError:
            s.close()
            raise
        self.sock = s
        self.raw_sock = s


def _sock(state_dir) -> str:
    return str(Path(state_dir if state_dir is not None else paths.state_dir()) / "daemon.sock")


def _open(method: str, path: str, body, state_dir, timeout):
    conn = UnixHTTPConnection(_sock(state_dir), timeout=timeout)
    headers = {}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
    except (FileNotFoundError, ConnectionRefusedError) as e:
        conn.close()
        raise NotRunning("mailbox server is not running (%s)" % e.strerror)
    except (OSError, http.client.HTTPException) as e:
        conn.close()
        raise ClientError("mailbox server did not answer: %s" % e)
    return conn, resp


def _error(resp, raw: bytes) -> ClientError:
    try:
        body = json.loads(raw.decode("utf-8"))
    except ValueError:
        body = None
    if isinstance(body, dict) and body.get("error"):
        msg = str(body["error"])
    else:
        msg = "HTTP %d %s" % (resp.status, resp.reason)
        body = None
    return ClientError(msg, resp.status, body)


def call(method: str, path: str, body=None, state_dir=None, timeout: float = 15.0) -> dict:
    """One request; the parsed JSON answer. Raises ClientError with the server's error text."""
    conn, resp = _open(method, path, body, state_dir, timeout)
    try:
        raw = resp.read()
    finally:
        conn.close()
    if resp.status >= 400:
        raise _error(resp, raw)
    try:
        return json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        raise ClientError("mailbox server sent a malformed answer", resp.status)


def ping(state_dir=None, timeout: float = 1.0) -> Optional[dict]:
    """/status of the running server, or None if none answers."""
    try:
        return call("GET", "/status", state_dir=state_dir, timeout=timeout)
    except ClientError:
        return None


def ensure_running(state_dir=None) -> dict:
    """/status of the running server, starting it detached first if none answers."""
    st = ping(state_dir)
    if st is not None:
        return st
    from . import server

    try:
        server.detach(state_dir if state_dir is not None else paths.state_dir())
    except server.ServerError as e:
        raise NotRunning(str(e))
    st = ping(state_dir)
    if st is None:
        raise NotRunning("mailbox server did not come up; see daemon.log")
    return st


class Stream(object):
    """Iterator over the NDJSON items of GET /stream/<id>. close() ends it from any thread."""

    def __init__(self, session_id: str, load_id: str, state_dir=None, timeout: Optional[float] = None):
        path = "/stream/%s?load=%s" % (urllib.parse.quote(session_id, safe=""), urllib.parse.quote(load_id, safe=""))
        self._conn, self._resp = _open("GET", path, None, state_dir, timeout)
        self.closed = False
        if self._resp.status >= 400:
            err = _error(self._resp, self._resp.read())
            self.close()
            raise err

    def __iter__(self) -> "Stream":
        return self

    def __next__(self) -> dict:
        while not self.closed:
            try:
                line = self._resp.readline()
            except (OSError, ValueError, http.client.HTTPException):
                line = b""
            if not line:
                self.close()
                break
            line = line.strip()
            if line:
                return json.loads(line.decode("utf-8"))
        raise StopIteration

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        sock = getattr(self._conn, "raw_sock", None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self._resp.close()
        self._conn.close()


def stream(session_id: str, load_id: str, state_dir=None) -> Iterator[dict]:
    """The message stream of a session's current load: {"type":"ping"} and {"type":"message",...} items.

    One stream per session: opening another closes this one."""
    return Stream(session_id, load_id, state_dir)

