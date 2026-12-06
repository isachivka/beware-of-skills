"""Messages between sessions: reply rule, per-session queues, persistence."""
import json
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import frames, paths
from .registry import NotFound, Registry, Session

KINDS = ("message", "reply")
HISTORY = 1000


class SendError(Exception):
    """The user-facing reason a send failed."""


@dataclass
class Party:
    id: Optional[str]
    name: str
    harness: str


@dataclass
class Message:
    id: str
    sender: Party
    to_id: str
    kind: str
    text: str
    state: str = "queued"
    reason: Optional[str] = None
    now: bool = False  # mailbox send --now: steer a running Codex turn
    notice: bool = False  # the server's own "not delivered" notice: never itself reported back

    def to_json(self) -> dict:
        return {
            "id": self.id,
            "sender": {"id": self.sender.id, "name": self.sender.name, "harness": self.sender.harness},
            "to_id": self.to_id,
            "kind": self.kind,
            "text": self.text,
            "state": self.state,
            "reason": self.reason,
            "now": self.now,
            "notice": self.notice,
        }

    @staticmethod
    def from_json(d: dict) -> "Message":
        s = d["sender"]
        state = d.get("state", "queued")
        return Message(
            id=d["id"],
            sender=Party(s.get("id"), s["name"], s["harness"]),
            to_id=d["to_id"],
            kind=d["kind"],
            text=d["text"],
            state="queued" if state == "at-session" else state,
            reason=d.get("reason"),
            now=bool(d.get("now", False)),
            notice=bool(d.get("notice", False)),
        )


def _key(party_id: Optional[str]) -> str:
    return party_id if party_id is not None else "cli"


class MessageStore:
    def __init__(
        self,
        registry: Registry,
        state_dir: Path,
        can_receive: Optional[Callable[[Session], Optional[str]]] = None,
        log: Optional[Callable[..., None]] = None,
    ):
        self._reg = registry
        self._dir = Path(state_dir) / "sessions"
        self._can_receive = can_receive or (lambda s: None)
        self._log = log or (lambda *a: None)
        self._cond = threading.Condition()
        self._queues: Dict[str, List[Message]] = {}
        self._owed: Dict[Tuple[str, str], int] = {}
        # Codex deliveries awaiting take or reply, per thread: survive a restart (see codex.py)
        self._deliveries: Dict[str, Dict[str, dict]] = {}
        self._done: "OrderedDict[str, Message]" = OrderedDict()

    # ---- persistence -------------------------------------------------

    def _path(self, sid: str) -> Path:
        return self._dir / (sid + ".json")

    def _persist(self, sid: str) -> None:
        owed = {k[1]: n for k, n in self._owed.items() if k[0] == sid and n > 0}
        queue = self._queues.get(sid, [])
        data = {"queue": [m.to_json() for m in queue], "owed": owed}
        tracked = self._deliveries.get(sid)
        if tracked:
            data["deliveries"] = list(tracked.values())
        paths.atomic_write(self._path(sid), json.dumps(data, sort_keys=True).encode("utf-8"), fsync=True)

    def persist_all(self) -> None:
        """Write every session's queue (before the server stops or re-execs)."""
        with self._cond:
            for sid in set(self._queues) | {k[0] for k in self._owed} | set(self._deliveries):
                self._persist(sid)

    def load(self) -> None:
        with self._cond:
            self._queues, self._owed, self._deliveries = {}, {}, {}
            if not self._dir.is_dir():
                return
            for p in sorted(self._dir.glob("*.json")):
                d = paths.read_json(p, None)
                if not isinstance(d, dict):
                    continue
                sid = p.stem
                try:
                    queue = [Message.from_json(x) for x in d.get("queue", [])]
                    owed = {(sid, str(k)): int(n) for k, n in d.get("owed", {}).items() if int(n) > 0}
                    tracked = {}
                    for rec in d.get("deliveries", []):
                        Message.from_json(rec["message"])  # must parse
                        tracked[str(rec["message"]["id"])] = rec
                except (KeyError, TypeError, ValueError, AttributeError):
                    continue
                if queue:
                    self._queues[sid] = queue
                if tracked:
                    self._deliveries[sid] = tracked
                self._owed.update(owed)
            self._cond.notify_all()

    def _finish(self, m: Message, state: str, reason: Optional[str]) -> None:
        m.state, m.reason = state, reason
        self._done[m.id] = m
        while len(self._done) > HISTORY:
            self._done.popitem(last=False)

    # ---- sending -----------------------------------------------------

    def send(
        self, sender: Party, to_ref: str, text: str, kind: str, now: bool = False
    ) -> Tuple[Message, Optional[str]]:
        if kind not in KINDS:
            raise SendError("kind must be message or reply")
        if not text or not text.strip():
            raise SendError("empty message text")
        try:
            target = self._reg.resolve(to_ref)
        except NotFound as e:
            raise SendError(str(e))
        if sender.id is not None and sender.id == target.id:
            raise SendError("cannot send a message to yourself")
        if not self._reg.is_live(target):
            live = ", ".join(sorted(s.name for s in self._reg.live()))
            raise SendError("%s is offline; live sessions: %s" % (target.name, live))
        if target.harness == "codex-hooked":
            raise SendError(frames.HOOKED_REFUSAL.format(name=target.name))
        why = self._can_receive(target)
        if why:
            raise SendError(why)
        with self._cond:
            if kind == "reply":
                if sender.id is None or self._owed.get((sender.id, target.id), 0) <= 0:
                    raise SendError("%s has not sent you a message awaiting a reply" % target.name)
                self._owed[(sender.id, target.id)] -= 1
                self._persist(sender.id)
            else:
                k = (target.id, _key(sender.id))
                self._owed[k] = self._owed.get(k, 0) + 1
            m = Message(uuid.uuid4().hex[:12], sender, target.id, kind, text, now=bool(now))
            q = self._queues.setdefault(target.id, [])
            if m.now:  # jumps ahead of every queued message that is not itself `now`
                i = next((i for i, x in enumerate(q) if x.state == "queued" and not x.now), len(q))
                q.insert(i, m)
            else:
                q.append(m)
            self._persist(target.id)
            self._cond.notify_all()
        note = None
        if target.activity == "running":
            note = frames.BUSY_NOTE.format(name=target.name)
        elif target.activity == "waiting":
            note = frames.WAITING_NOTE.format(name=target.name)
        return m, note

    # ---- consuming ---------------------------------------------------

    def _head(self, sid: str) -> Optional[Message]:
        for m in self._queues.get(sid, []):
            if m.state == "queued":
                return m
        return None

    def next(
        self, session_id: str, timeout: float, cancelled: Optional[Callable[[], bool]] = None
    ) -> Optional[Message]:
        """The next queued message, handed out (at-session). None on timeout, or once cancelled() after wake()."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while True:
                if cancelled is not None and cancelled():
                    return None
                m = self._head(session_id)
                if m is not None:
                    m.state = "at-session"
                    self._persist(session_id)
                    return m
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self._cond.wait(left)

    def wake(self) -> None:
        """Wake every waiter in next() (they re-check their own stop conditions)."""
        with self._cond:
            self._cond.notify_all()

    def take_now(self, session_id: str) -> Optional[Message]:
        """The first queued `now` message of the session, handed out (at-session); None if there is none."""
        with self._cond:
            for m in self._queues.get(session_id, []):
                if m.state == "queued" and m.now:
                    m.state = "at-session"
                    self._persist(session_id)
                    return m
            return None

    def pending(self, session_id: str) -> int:
        """Messages of the session not yet reported (queued or at-session)."""
        with self._cond:
            return len(self._queues.get(session_id, []))

    def in_flight(self, session_id: str) -> List[Message]:
        """Items handed to the session (at-session) and not yet reported, in queue order."""
        with self._cond:
            return [m for m in self._queues.get(session_id, []) if m.state == "at-session"]

    def requeue_front(self, msg: Message) -> None:
        with self._cond:
            q = self._queues.setdefault(msg.to_id, [])
            q[:] = [m for m in q if m.id != msg.id]
            msg.state, msg.reason = "queued", None
            q.insert(0, msg)
            self._persist(msg.to_id)
            self._cond.notify_all()

    def report(self, session_id: str, message_id: str, fate: str, reason: Optional[str] = None) -> None:
        if fate not in ("taken", "refused", "held"):
            raise SendError("fate must be taken, refused or held")
        with self._cond:
            q = self._queues.get(session_id, [])
            m = next((x for x in q if x.id == message_id), None)
            if m is None or fate == "held":
                return
            q.remove(m)
            if not q:
                del self._queues[session_id]
            if fate == "refused":
                k = (session_id, _key(m.sender.id))
                if m.kind == "message" and self._owed.get(k, 0) > 0:
                    self._owed[k] -= 1
            self._finish(m, fate, reason if fate == "refused" else None)
            self._persist(session_id)
        if fate == "refused":
            self.notify_undelivered(m, reason or "refused")

    def drop_for(self, session_id: str, reason: str) -> None:
        with self._cond:
            dropped = self._queues.pop(session_id, [])
            self._deliveries.pop(session_id, None)
            for m in dropped:
                self._finish(m, "removed", reason)
            for k in [k for k in self._owed if k[0] == session_id]:
                del self._owed[k]
            try:
                self._path(session_id).unlink()
            except OSError:
                pass
            self._cond.notify_all()
        for m in dropped:
            self.notify_undelivered(m, reason)

    # ---- Codex deliveries in flight ----------------------------------

    def track_delivery(self, session_id: str, m: Message, client_id: str, state: str,
                       turn_id: Optional[str] = None) -> None:
        """Persist (before it is sent, for intent-sent) a delivery to a Codex thread awaiting take or reply."""
        if state not in ("intent-sent", "taken"):
            raise ValueError("state must be intent-sent or taken")
        rec = {"message": m.to_json(), "client_id": client_id, "state": state, "turn_id": turn_id}
        with self._cond:
            self._deliveries.setdefault(session_id, {})[m.id] = rec
            self._persist(session_id)

    def untrack_delivery(self, session_id: str, message_id: str) -> None:
        with self._cond:
            tracked = self._deliveries.get(session_id)
            if not tracked or tracked.pop(message_id, None) is None:
                return
            if not tracked:
                del self._deliveries[session_id]
            self._persist(session_id)

    def tracked_deliveries(self, session_id: Optional[str] = None):
        """The persisted delivery records of a thread (list), or of every thread (dict sid -> list)."""
        with self._cond:
            if session_id is not None:
                return [dict(r) for r in self._deliveries.get(session_id, {}).values()]
            return {sid: [dict(r) for r in t.values()] for sid, t in self._deliveries.items()}

    # ---- notices -----------------------------------------------------

    def notify_undelivered(self, m: Message, reason: str) -> Optional[Message]:
        """Tell the session that sent `m` it was not delivered: a reply from `mailbox` that bypasses the reply
        rule (no owed credit used or created). Only for messages from a session; a notice is never itself
        reported back (a failed one is only logged)."""
        if m.notice:
            self._log("notice %s to %s not delivered: %s", m.id, m.to_id, reason)
            return None
        if m.kind != "message" or m.sender.id is None:
            return None
        shown = self._reg.name_of(m.to_id) or m.to_id
        sender = self._reg.get(m.sender.id)
        # unknown to the registry: not registered again yet after a server restart; it reads its queue when it does
        if sender is not None and (sender.ended or sender.harness == "codex-hooked"):
            self._log("message %s to %s not delivered (%s); its sender %s cannot be told", m.id, shown, reason, m.sender.name)
            return None
        sender_id = m.sender.id
        text = frames.UNDELIVERED.format(name=shown, reason=reason)
        n = Message(
            uuid.uuid4().hex[:12],
            Party(None, frames.NOTICE_SENDER, frames.NOTICE_SENDER),
            sender_id,
            "reply",
            text,
            notice=True,
        )
        with self._cond:
            self._queues.setdefault(sender_id, []).append(n)
            self._persist(sender_id)
            self._cond.notify_all()
        self._log("message %s to %s not delivered (%s); notice %s to %s", m.id, shown, reason, n.id, m.sender.name)
        return n

    def queue_reply(self, sender: Party, to_id: str, text: str) -> Message:
        """A Codex turn's answer to the session that sent the message, by id: the reply rule holds, but the
        target need not be live or registered again yet (after a restart it reads its queue when it is)."""
        target = self._reg.get(to_id)
        if target is not None and (target.ended or target.harness == "codex-hooked"):
            raise SendError("%s can no longer receive" % target.name)
        if not text or not text.strip():
            raise SendError("empty message text")
        with self._cond:
            if sender.id is None or self._owed.get((sender.id, to_id), 0) <= 0:
                raise SendError("%s has not sent you a message awaiting a reply" % (target.name if target else to_id))
            self._owed[(sender.id, to_id)] -= 1
            self._persist(sender.id)
            m = Message(uuid.uuid4().hex[:12], sender, to_id, "reply", text)
            self._queues.setdefault(to_id, []).append(m)
            self._persist(to_id)
            self._cond.notify_all()
        return m

    def get(self, message_id: str) -> Optional[Message]:
        """A message by id, queued or finished (recent history only)."""
        with self._cond:
            for q in self._queues.values():
                for m in q:
                    if m.id == message_id:
                        return m
            return self._done.get(message_id)
