import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from localmail import guard

TOKEN = "ab" * 32
PORT = 51234


def hdrs(**kw):
    h = {"Host": "127.0.0.1:%d" % PORT, "Authorization": "Bearer " + TOKEN}
    for k, v in kw.items():
        k = k.replace("_", "-")
        if v is None:
            h.pop(k, None)
        else:
            h[k] = v
    return h


class GuardTest(unittest.TestCase):
    def check(self, h):
        return guard.check(h, PORT, TOKEN)

    def test_good_passes(self):
        self.assertIsNone(self.check(hdrs()))
        self.assertIsNone(self.check(hdrs(Host="localhost:%d" % PORT)))

    def test_wrong_host_403(self):
        for host in ("127.0.0.1", "127.0.0.1:1", "evil.example:%d" % PORT, "0.0.0.0:%d" % PORT, None):
            got = self.check(hdrs(Host=host))
            self.assertEqual(got[0], 403, host)

    def test_any_origin_403(self):
        for origin in ("http://127.0.0.1:%d" % PORT, "null", ""):
            self.assertEqual(self.check(hdrs(Origin=origin))[0], 403, origin)

    def test_bad_token_401(self):
        for auth in (None, "Bearer", "Bearer " + "cd" * 32, "Basic " + TOKEN, TOKEN, "Bearer " + TOKEN + "x"):
            self.assertEqual(self.check(hdrs(Authorization=auth))[0], 401, auth)

    def test_order_host_then_origin_then_token(self):
        self.assertEqual(self.check(hdrs(Host="x:1", Origin="o", Authorization=None))[0], 403)
        self.assertEqual(self.check(hdrs(Origin="o", Authorization=None))[0], 403)

    def test_constant_time_compare(self):
        with mock.patch("localmail.guard.hmac.compare_digest", wraps=guard.hmac.compare_digest) as cd:
            self.assertIsNone(self.check(hdrs()))
            self.assertEqual(self.check(hdrs(Authorization="Bearer nope"))[0], 401)
        self.assertEqual(cd.call_count, 2)

    def test_error_text_never_holds_the_token(self):
        for h in (hdrs(Authorization="Bearer x"), hdrs(Host="x:1"), hdrs(Origin="o")):
            self.assertNotIn(TOKEN, self.check(h)[1])


class TokenTest(unittest.TestCase):
    def test_created_once_reused_0600(self):
        with tempfile.TemporaryDirectory() as d:
            t1 = guard.load_or_create_token(Path(d))
            self.assertRegex(t1, r"^[0-9a-f]{64}$")
            p = Path(d) / "token"
            self.assertEqual(stat.S_IMODE(os.stat(str(p)).st_mode), 0o600)
            self.assertEqual(guard.load_or_create_token(Path(d)), t1)

    def test_bad_token_file_replaced(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "token").write_text("short\n")
            t = guard.load_or_create_token(Path(d))
            self.assertRegex(t, r"^[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main()
