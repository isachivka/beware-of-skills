import os
import stat
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from localmail import names, paths


class NamesTest(unittest.TestCase):
    def test_provisional(self):
        self.assertEqual(names.provisional_name("/a/b/reels", "main"), "reels-main")
        self.assertEqual(names.provisional_name("/a/reels", None), "reels")
        self.assertEqual(names.provisional_name("/a/x:y@z", "f/g"), "x-y-z-f-g")
        self.assertEqual(names.provisional_name("/", None), "session")
        self.assertEqual(names.provisional_name("/x/проект", None), "проект")

    def test_provisional_keeps_underscore_and_dots(self):
        self.assertEqual(names.provisional_name("/a/my_proj", None), "my_proj")
        self.assertEqual(names.provisional_name("/a/.config", None), ".config")
        self.assertEqual(names.provisional_name("/a/x", "a b"), "x-a-b")
        self.assertEqual(len(names.provisional_name("/a/" + "x" * 80, None)), 64)

    def test_slug_keeps_combining_marks(self):
        self.assertEqual(names.slug("हिन्दी भाषा"), "हिन्दी-भाषा")

    def test_slug(self):
        self.assertEqual(names.slug("Ревью PR #12 — final!"), "ревью-pr-12-final")
        self.assertLessEqual(len(names.slug("a" * 80)), 32)
        s = names.slug("alpha beta gamma delta epsilon zeta eta theta")
        self.assertLessEqual(len(s), 32)
        self.assertEqual(s, "alpha-beta-gamma-delta-epsilon")

    def test_check_name(self):
        self.assertIsNone(names.check_name("ok-name"))
        self.assertIsNone(names.check_name("проект"))
        self.assertIsNone(names.check_name("a,b#c"))
        self.assertIsNone(names.check_name("x" * 64))
        for bad in ("a b", "a@b", "x" * 65, "", "abc\n", "a\tb", "a\x00b", "a:b", "a/b"):
            self.assertIsNotNone(names.check_name(bad), bad)

    def test_short_code(self):
        c = names.short_code("ABC-123", set())
        self.assertGreaterEqual(len(c), 5)
        self.assertTrue(set(c) <= set(names.CROCKFORD))
        self.assertEqual(c, names.short_code("abc-123", set()))
        longer = names.short_code("ABC-123", {c})
        self.assertGreater(len(longer), len(c))
        self.assertTrue(longer.startswith(c))


class PathsTest(unittest.TestCase):
    def test_atomic_write(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "sub" / "f.json"
            paths.atomic_write(p, b'{"a": 1}', fsync=True)
            self.assertEqual(stat.S_IMODE(os.stat(str(p)).st_mode), 0o600)
            self.assertEqual(os.listdir(str(p.parent)), ["f.json"])
            self.assertEqual(paths.read_json(p, None), {"a": 1})
            self.assertEqual(paths.read_json(Path(d) / "nope", 7), 7)

    def test_state_dir(self):
        with mock.patch.dict(os.environ, {"MAILBOX_HOME": "/tmp/xx"}):
            self.assertEqual(paths.state_dir(), Path("/tmp/xx"))
        with mock.patch.dict(os.environ):
            os.environ.pop("MAILBOX_HOME", None)
            self.assertEqual(paths.state_dir(), Path.home() / ".local/state/mailbox")


if __name__ == "__main__":
    unittest.main()
