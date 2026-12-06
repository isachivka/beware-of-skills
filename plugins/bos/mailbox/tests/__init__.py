import os

# Servers started by the tests run the Codex adapter: never let it reach the person's real daemon.
os.environ["CODEX_CONTROL_SOCKET"] = "/nonexistent/mailbox-tests/codex.sock"
