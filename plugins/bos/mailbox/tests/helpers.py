"""Shared helpers for server tests: temp state folders, TCP calls with the guard, spawned servers."""
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

PKG = str(Path(__file__).resolve().parent.parent)
FIXTURES = Path(PKG) / "fixtures"


def tmpdir(testcase) -> Path:
    t = tempfile.TemporaryDirectory()
    testcase.addCleanup(t.cleanup)
    d = Path(t.name) / "mb"
    return d


def wait_for(pred, timeout=5.0, step=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


def tcp(port, token, method, path, body=None, headers=None, raw=None):
    """One request to the TCP listener with a valid guard; returns (status, parsed body)."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    h = {"Host": "127.0.0.1:%d" % port, "Authorization": "Bearer " + token}
    if headers:
        h.update(headers)
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    if data is not None:
        h["Content-Type"] = "application/json"
    conn.request(method, path, body=data, headers=h)
    r = conn.getresponse()
    text = r.read()
    conn.close()
    return r.status, (json.loads(text.decode()) if text else None)


def unix_raw(sock_path, request: bytes, timeout=5.0) -> bytes:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(str(sock_path))
    return _raw(s, request)


def tcp_raw(port, request: bytes, timeout=5.0) -> bytes:
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    return _raw(s, request)


def _raw(s, request: bytes) -> bytes:
    s.sendall(request)
    out = b""
    while True:
        try:
            chunk = s.recv(65536)
        except socket.timeout:
            break
        if not chunk:
            break
        out += chunk
    s.close()
    return out


SPAWN = (
    "import sys; sys.path.insert(0, sys.argv[1]); from localmail import server; "
    "sys.exit(server.run(sys.argv[2], log=True, **eval(sys.argv[3])))"
)


def spawn(state_dir, **kw):
    """Run server.run in a child process (foreground, like `mailbox daemon`)."""
    return subprocess.Popen(
        [sys.executable, "-c", SPAWN, PKG, str(state_dir), repr(kw)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def kill(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(5)
    for f in (proc.stdout, proc.stderr):
        if f:
            f.close()


def kill_pid(pid):
    try:
        os.kill(pid, 15)
    except OSError:
        return
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.05)
    try:
        os.kill(pid, 9)
    except OSError:
        pass


class StreamReader(object):
    """Reads a stream in a background thread into a list."""

    def __init__(self, iterator):
        self.items = []
        self._it = iterator
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def _run(self):
        try:
            for item in self._it:
                self.items.append(item)
        except Exception as e:  # stream closed
            self.items.append({"type": "closed", "error": str(e)})
        else:
            self.items.append({"type": "closed"})

    def messages(self):
        return [i for i in self.items if i.get("type") == "message"]
