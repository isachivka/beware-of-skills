"""Contract fixtures: every route example in fixtures/ runs against a live server, in this order."""
import json
import unittest
import urllib.parse

from localmail import client, server

from . import helpers
from .helpers import FIXTURES, tcp

# Every fixture file, in the order its examples are played. Task 9 adds mcp / hook-codex.
ORDER = [
    "m-register",
    "stream",
    "m-heartbeat",
    "m-event",
    "m-send",
    "m-delivery",
    "send",
    "m-name",
    "name",
    "m-tag",
    "tag",
    "m-sessions",
    "sessions",
    "status",
    "m-end",
    "shutdown",
]


def load(name):
    return json.loads((FIXTURES / (name + ".json")).read_text())


def shape_diff(want, got, at="$"):
    """None if got has the same shape as want (keys, JSON types; null matches anything)."""
    if want is None or got is None:
        return None
    if isinstance(want, dict):
        if not isinstance(got, dict):
            return "%s: want object, got %r" % (at, got)
        if at.endswith(".tags"):  # free keys: a map of strings
            return None if all(isinstance(v, str) for v in got.values()) else "%s: tags must be strings" % at
        if set(want) != set(got):
            return "%s: keys %s != %s" % (at, sorted(want), sorted(got))
        for k in want:
            d = shape_diff(want[k], got[k], at + "." + k)
            if d:
                return d
        return None
    if isinstance(want, list):
        if not isinstance(got, list):
            return "%s: want list, got %r" % (at, got)
        if want and got:
            return shape_diff(want[0], got[0], at + "[0]")
        return None
    num = (int, float)
    if isinstance(want, bool) or isinstance(got, bool):
        return None if type(want) is type(got) else "%s: %r vs %r" % (at, want, got)
    if isinstance(want, num) and isinstance(got, num):
        return None
    return None if type(want) is type(got) else "%s: %r vs %r" % (at, want, got)


def subst(v, env):
    if isinstance(v, str) and v.startswith("$"):
        return env[v[1:]]
    if isinstance(v, dict):
        return {k: subst(x, env) for k, x in v.items()}
    if isinstance(v, list):
        return [subst(x, env) for x in v]
    return v


class FixturesTest(unittest.TestCase):
    def test_every_fixture_decodes_and_is_played(self):
        files = sorted(p.stem for p in FIXTURES.glob("*.json"))
        self.assertEqual(files, sorted(ORDER))
        for name in files:
            f = load(name)
            self.assertIn(f["listener"], ("tcp", "unix"), name)
            self.assertTrue(f["examples"], name)

    def test_play_all(self):
        d = helpers.tmpdir(self)
        srv = server.Server(d, log=True)
        srv.start()
        self.addCleanup(srv.stop)
        token = (d / "token").read_text().strip()
        env = {}
        stream = None
        stream_items = []
        for name in ORDER:
            f = load(name)
            method, route = f["route"].split(" ", 1)
            for ex in f["examples"]:
                label = "%s / %s" % (name, ex["title"])
                path = ex.get("path", route)
                if name == "stream":
                    url = urllib.parse.urlsplit(path)
                    sid = url.path.rsplit("/", 1)[1]
                    load_id = dict(urllib.parse.parse_qsl(url.query)).get("load", "")
                    if ex["status"] != 200:
                        with self.assertRaises(client.ClientError) as cm:
                            client.stream(sid, load_id, state_dir=d)
                        self.assertEqual(cm.exception.status, ex["status"], label)
                        self.assertIsNone(shape_diff(ex["response"], cm.exception.body), label)
                        continue
                    stream = client.stream(sid, load_id, state_dir=d)
                    self.addCleanup(stream.close)
                    stream_items = list(ex["items"])
                    self.assertIsNone(shape_diff(stream_items.pop(0), next(stream)), label)
                    continue
                body = subst(ex.get("request"), env)
                if f["listener"] == "tcp":
                    status, got = tcp(srv.port, token, method, path, body)
                else:
                    try:
                        status, got = 200, client.call(method, path, body, state_dir=d)
                    except client.ClientError as e:
                        status, got = e.status, e.body
                self.assertEqual(status, ex["status"], "%s: %r" % (label, got))
                diff = shape_diff(ex["response"], got)
                self.assertIsNone(diff, label)
                if isinstance(got, dict) and "message_id" in got:
                    env["message_id"] = got["message_id"]
                if name == "m-send" and ex["status"] == 200:
                    item = next(stream)
                    self.assertIsNone(shape_diff(stream_items[0], item), label + " (stream)")
                    self.assertEqual(item["id"], got["message_id"])
        self.assertTrue(helpers.wait_for(lambda: not (d / "daemon.json").exists(), 3))


if __name__ == "__main__":
    unittest.main()
