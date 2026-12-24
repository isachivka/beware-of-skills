"""MCP for Codex: the `/mcp` route on the Unix socket and the `mailbox mcp` stdio bridge Codex launches.

Revision 2025-06-18, streamable HTTP without sessions: one JSON-RPC message per POST, a JSON answer (no SSE);
a notification gets 202 and no body. The caller of tools/call is the Codex thread in `params._meta.threadId`
(Codex adds `threadId` and `sessionId` to the `_meta` of every MCP tools/call): a thread the adapter follows on
the daemon, or a live hook-registered in-terminal Codex.
"""
import json
import sys
import threading
from typing import Any, Optional, Tuple

from . import VERSION, client
from .messages import Party, SendError
from .registry import RegistryError

REVISION = "2025-06-18"
SERVER_INFO = {"name": "mailbox", "title": "Local mailbox", "version": VERSION}
CALLERS = ("codex", "codex-hooked")
LOCAL = ("initialize", "tools/list", "ping")

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

INSTRUCTIONS = (
    "Messages between agent sessions on this machine (Claude Code and Codex). A message to you arrives as a turn "
    "that starts with 'Message from <name> via mailbox:'; your last words of that turn go back as the reply."
)

_WRITE = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}

TOOLS = [
    {
        "name": "sessions",
        "description": (
            "List the agent sessions on this machine that the local mailbox knows (Claude Code and Codex): "
            "name, harness, activity, folder, title and tags. Use a name from here with the send tool."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "send",
        "description": (
            "Send a message to another agent session on this machine by its name (see the sessions tool). "
            "Its answer comes back to you later as a message; do not wait or poll for it. "
            "When a mailbox message asked you something, sending to its sender once during that turn is your "
            "reply, and nothing more goes back at the end of the turn."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "Name of the receiving session"},
                "text": {"type": "string", "description": "What to say"},
            },
            "required": ["to", "text"],
        },
        "annotations": _WRITE,
    },
    {
        "name": "name",
        "description": "Rename this session in the local mailbox: one word, no spaces, at most 64 characters.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "The new name"}},
            "required": ["name"],
        },
        "annotations": _WRITE,
    },
    {
        "name": "tag",
        "description": "Set key/value tags on this session in the local mailbox, at most 8; an empty value removes a tag.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tags": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Tags to set"}
            },
            "required": ["tags"],
        },
        "annotations": _WRITE,
    },
]


class RpcFail(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class ToolFail(Exception):
    """A tool that ran and failed: the agent reads the reason (isError result)."""


def result(id_, res: Any) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "result": res}


def error(id_, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def _text(text: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def local_answer(msg: dict) -> Optional[dict]:
    """The answer to initialize / tools/list / ping requests, which need no server; None for anything else."""
    if not isinstance(msg, dict) or "id" not in msg:
        return None
    method = msg.get("method")
    if method == "initialize":
        return result(
            msg["id"],
            {
                "protocolVersion": REVISION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
                "instructions": INSTRUCTIONS,
            },
        )
    if method == "tools/list":
        return result(msg["id"], {"tools": TOOLS})
    if method == "ping":
        return result(msg["id"], {})
    return None


# ---- server side ----------------------------------------------------------


class McpService(object):
    """JSON-RPC over POST /mcp, served inside the mailbox server."""

    def __init__(self, srv):
        self.srv = srv

    def handle(self, msg: dict) -> Tuple[int, Optional[dict]]:
        """(HTTP status, JSON-RPC answer or None for a notification)."""
        id_ = msg.get("id")
        method = msg.get("method")
        if not isinstance(method, str) or msg.get("jsonrpc", "2.0") != "2.0":
            if "method" not in msg and ("result" in msg or "error" in msg):
                return 202, None  # a response to a request we never send
            return 200, error(id_, INVALID_REQUEST, "not a JSON-RPC 2.0 request")
        if "id" not in msg:
            return 202, None  # notifications need nothing from us
        ans = local_answer(msg)
        if ans is not None:
            return 200, ans
        if method != "tools/call":
            return 200, error(id_, METHOD_NOT_FOUND, "method not found: %s" % method)
        params = msg.get("params")
        if not isinstance(params, dict):
            return 200, error(id_, INVALID_PARAMS, "tools/call needs params")
        try:
            caller = self._caller(params)
            name = params.get("name")
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                raise ToolFail("arguments must be an object")
            fn = getattr(self, "_tool_" + name, None) if isinstance(name, str) else None
            if fn is None:
                raise ToolFail("unknown tool %r; tools: %s" % (name, ", ".join(t["name"] for t in TOOLS)))
            return 200, result(id_, _text(fn(caller, args)))
        except RpcFail as e:
            return 200, error(id_, e.code, e.message)
        except ToolFail as e:
            return 200, result(id_, _text("mailbox: %s" % e, is_error=True))

    def _caller(self, params: dict):
        reg = self.srv.registry
        meta = params.get("_meta")
        meta = meta if isinstance(meta, dict) else {}
        tid = meta.get("threadId")
        # a sub-agent thread is not a session of its own: it speaks as its root session (sessionId)
        for ref in (tid, meta.get("sessionId")):
            if not isinstance(ref, str) or not ref:
                continue
            s = reg.get(ref)
            if s is not None and not s.ended and s.harness in CALLERS and reg.is_live(s):
                reg.touch(s.id)
                return s
        if not isinstance(tid, str) or not tid:
            raise RpcFail(INVALID_PARAMS, "no _meta.threadId: the mailbox tools are for Codex threads")
        raise RpcFail(
            INVALID_PARAMS,
            "thread %s is not a live Codex session of the mailbox; start Codex on the shared daemon, "
            "or run `mailbox setup codex` so an in-terminal Codex registers through its hooks" % tid,
        )

    # ---- tools (caller, arguments) -> text; ToolFail for a failure the agent should read ----

    def _tool_sessions(self, me, args) -> str:
        rows = []
        for s in self.srv._session_list()["sessions"]:
            bits = [s["name"], s["harness"], s["activity"] if s["live"] else "offline"]
            if s["id"] == me.id:
                bits.append("(this session)")
            if s.get("cwd"):
                bits.append(s["cwd"])
            if s.get("given"):
                bits.append("also: %s" % s["given"])
            if s.get("title"):
                bits.append("title: %s" % s["title"])
            if s.get("tags"):
                bits.append("tags: %s" % ",".join("%s=%s" % kv for kv in sorted(s["tags"].items())))
            rows.append("  ".join(bits))
        return "\n".join(rows) if rows else "no sessions"

    def _tool_send(self, me, args) -> str:
        to, text = args.get("to"), args.get("text")
        if not isinstance(to, str) or not to:
            raise ToolFail("to must be a session name")
        if not isinstance(text, str):
            raise ToolFail("text must be a string")
        srv = self.srv
        owed = None
        if me.harness == "codex":
            try:
                target = srv.registry.resolve(to)
            except RegistryError as e:
                raise ToolFail(str(e))
            owed = next(
                (m for m in srv.adapter.awaiting_reply(me.id) if m.kind == "message" and m.sender.id == target.id),
                None,
            )
        try:
            m, note = srv.store.send(Party(me.id, me.name, me.harness), to, text, "reply" if owed else "message")
        except SendError as e:
            raise ToolFail(str(e))
        if owed is not None:
            srv.adapter.mark_answered(me.id, owed.id)  # nothing more goes back at the end of the turn
        out = "%s %s (%s)" % ("replied to" if owed else "sent to", to, m.id)
        return out + ("\n" + note if note else "")

    def _tool_name(self, me, args) -> str:
        name = args.get("name")
        if not isinstance(name, str) or not name:
            raise ToolFail("name must be a non-empty string")
        try:
            s = self.srv.registry.rename(me.id, name)
        except RegistryError as e:
            raise ToolFail(str(e))
        if s.given:
            return "shown as %s (its agterm tab names it); %s reaches it too" % (s.name, s.given)
        return "named %s" % s.name

    def _tool_tag(self, me, args) -> str:
        tags = args.get("tags")
        if not isinstance(tags, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in tags.items()):
            raise ToolFail("tags must be an object of strings")
        try:
            s = self.srv.registry.tag(me.id, tags)
        except RegistryError as e:
            raise ToolFail(str(e))
        return "%s: %s" % (s.name, ",".join("%s=%s" % kv for kv in sorted(s.tags.items())) or "-")


# ---- `mailbox mcp`: the stdio bridge Codex launches ----------------------------------


class Bridge(object):
    """Newline-delimited JSON-RPC on stdio. initialize / tools/list / ping are answered here, so Codex starts fast
    even when the server is down; every other request goes to POST /mcp, starting the server if needed."""

    def __init__(self, state_dir=None, stdin=None, stdout=None, timeout: float = 30.0):
        self.state_dir = state_dir
        self.stdin = stdin if stdin is not None else sys.stdin.buffer
        self.stdout = stdout if stdout is not None else sys.stdout.buffer
        self.timeout = timeout
        self._out = threading.Lock()
        self._start = threading.Lock()
        self._workers = []

    def write(self, msg: dict) -> None:
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        with self._out:
            try:
                self.stdout.write(data)
                self.stdout.flush()
            except (OSError, ValueError):
                pass

    def run(self) -> int:
        for raw in iter(self.stdin.readline, b""):
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line.decode("utf-8"))
            except ValueError:
                self.write(error(None, PARSE_ERROR, "not valid JSON"))
                continue
            if not isinstance(msg, dict):
                self.write(error(None, INVALID_REQUEST, "one JSON-RPC message per line; batches are not supported"))
                continue
            ans = local_answer(msg)
            if ans is not None:
                self.write(ans)
                continue
            if "id" not in msg or "method" not in msg:
                continue  # notifications and stray responses: the server needs none of them
            w = threading.Thread(target=self._forward, args=(msg,), daemon=True)
            self._workers = [x for x in self._workers if x.is_alive()] + [w]
            w.start()
        for w in self._workers:
            w.join(self.timeout)
        return 0

    def _forward(self, msg: dict) -> None:
        try:
            try:
                ans = client.call("POST", "/mcp", msg, state_dir=self.state_dir, timeout=self.timeout)
            except client.NotRunning:
                with self._start:
                    client.ensure_running(self.state_dir)
                ans = client.call("POST", "/mcp", msg, state_dir=self.state_dir, timeout=self.timeout)
        except client.ClientError as e:
            ans = error(msg.get("id"), INTERNAL_ERROR, "mailbox: %s" % e)
        except Exception as e:  # never leave a request unanswered
            ans = error(msg.get("id"), INTERNAL_ERROR, "mailbox: %s" % e)
        if ans:
            self.write(ans)


def configure(p) -> None:
    p.description = "MCP server on stdio for Codex (add it to ~/.codex/config.toml with `mailbox setup codex`)."


def cmd_mcp(ns, out) -> int:
    return Bridge(ns.state_dir).run()
