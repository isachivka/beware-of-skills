"""Exact wording of what the model sees and what senders are told."""

EMPTY_ANSWER = "(the turn ended without an answer text)"
MERGED_NOTICE = "(merged with other input; no automatic reply — ask again)"
BUSY_NOTE = "queued: {name} is in the middle of a turn; it gets the message when the turn ends"
WAITING_NOTE = "queued: {name} is waiting on a dialog; it gets the message once the dialog is answered"
UNDELIVERED = "Not delivered to {name}: {reason}"
NOTICE_SENDER = "mailbox"
NO_STREAM = "{name} has no message stream open; send again in a moment"
HOOKED_REFUSAL = (
    "{name} is a Codex running its own server in its terminal; messages cannot reach it. "
    "Start it on the shared daemon (no -c flags, or with --remote=unix://) to receive."
)

_MESSAGE = (
    "Message from {sender} via mailbox:\n\n{text}\n\n"
    "(Your last words of this turn go back to {sender} as your reply by themselves. "
    "To answer in other words, send it to {sender} once with the mailbox send tool, "
    "and nothing more goes back.)"
)
_REPLY = "Reply from {sender} via mailbox:\n\n{text}\n\n(This is a reply. Do not answer it.)"


def frame_message(sender_shown: str, text: str) -> str:
    return _MESSAGE.format(sender=sender_shown, text=text)


def frame_reply(sender_shown: str, text: str) -> str:
    return _REPLY.format(sender=sender_shown, text=text)
