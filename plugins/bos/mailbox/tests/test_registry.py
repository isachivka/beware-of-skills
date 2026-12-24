import json
import tempfile
import unittest
from pathlib import Path

from localmail import names, registry
from localmail.registry import NameRefused, NotFound, Registry, RegistryError


class Clock(object):
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.clock = Clock()
        self.alive = set()
        self.branches = {}
        self.reg = self.make()

    def make(self):
        return Registry(
            self.dir,
            clock=self.clock,
            git_branch=lambda cwd: self.branches.get(cwd),
            pid_alive=lambda pid: pid in self.alive,
        )

    def reg1(self, sid, cwd="/w/proj", **kw):
        return self.reg.register(sid, "claude-code", cwd, **kw)

    def test_provisional_name_with_branch(self):
        self.branches["/w/proj"] = "main"
        self.assertEqual(self.reg1("aaaaaa-1").name, "proj-main")

    def test_default_git_branch_failure_is_none(self):
        self.assertIsNone(registry.default_git_branch("/definitely/not/here"))

    def test_tab_wins_over_a_hand_set_name_and_gives_it_back(self):
        self.reg1("id1")
        self.reg.rename("id1", "peer-x")
        self.assertTrue(self.reg.apply_tab("id1", "esp"))
        self.assertFalse(self.reg.apply_tab("id1", "esp"))
        s = self.reg.get("id1")
        self.assertEqual((s.name, s.given, self.reg.resolve("peer-x").id), ("esp", "peer-x", "id1"))
        self.reg.set_title("id1", "Another title")
        self.assertEqual(s.name, "esp")
        self.reg = self.make()
        s = self.reg1("id1")
        self.assertEqual((s.name, s.given), ("esp", "peer-x"))
        self.reg.apply_tab("id1", None)
        self.assertEqual((s.name, s.given, self.reg.resolve("esp").id), ("peer-x", None, "id1"))

    def test_hand_set_alias_outlives_many_tab_renames(self):
        self.reg1("id1")
        self.reg.rename("id1", "peer-x")
        for i in range(40):
            self.reg.apply_tab("id1", "tab%d" % i)
        s = self.reg.get("id1")
        self.assertEqual((len(s.aliases), self.reg.resolve("peer-x").id), (registry.MAX_ALIASES, "id1"))

    def test_tab_name_is_not_taken_from_a_session_still_there(self):
        self.reg1("id1", cwd="/w/esp")
        self.reg1("id2")
        self.reg.apply_tab("id2", "esp")
        self.assertEqual((self.reg.get("id1").name, self.reg.get("id2").name), ("esp", "esp-2"))

    def test_collisions_get_suffix(self):
        names_ = [self.reg1("id%d" % i).name for i in range(3)]
        self.assertEqual(names_, ["proj", "proj-2", "proj-3"])

    def test_name_survives_restart_by_id(self):
        self.reg1("id1")
        s2 = self.reg1("id2")
        self.assertEqual(s2.name, "proj-2")
        reg = self.make()
        # id2 comes back first and still gets proj-2
        self.assertEqual(reg.register("id2", "claude-code", "/w/proj").name, "proj-2")
        self.assertEqual(reg.register("id1", "claude-code", "/w/proj").name, "proj")

    def test_names_json_persisted(self):
        s = self.reg1("id1")
        self.reg.tag("id1", {"a": "b"})
        data = json.loads((self.dir / "names.json").read_text())
        self.assertEqual(data["id1"]["name"], s.name)
        self.assertEqual(data["id1"]["tags"], {"a": "b"})
        self.assertEqual(data["id1"]["aliases"], [])
        self.assertFalse(data["id1"]["explicit"])

    def test_ended_name_not_given_away_until_pruned(self):
        self.reg1("id1")
        self.reg.end("id1")
        self.assertEqual(self.reg1("id2").name, "proj-2")
        # the same id re-registering gets it back
        self.assertEqual(self.reg1("id1").name, "proj")
        self.reg.end("id1")
        self.clock.t += 3601
        self.reg.prune()
        self.assertEqual(self.reg1("id3").name, "proj")

    def test_rename(self):
        self.reg1("id1")
        self.reg1("id2")
        s = self.reg.rename("id1", "alpha")
        self.assertEqual(s.name, "alpha")
        self.assertTrue(s.explicit)
        with self.assertRaises(NameRefused) as cm:
            self.reg.rename("id2", "alpha")
        self.assertIn("alpha", str(cm.exception))
        with self.assertRaises(NameRefused):
            self.reg.rename("id2", "bad name")
        with self.assertRaises(NameRefused):
            self.reg.rename("id2", "a/b")

    def test_rename_to_alias_of_other_refused(self):
        self.reg1("id1")
        self.reg1("id2")
        self.reg.set_title("id1", "First Title")
        self.reg.set_title("id1", "Second Title")
        self.assertIn("proj", self.reg.resolve("id1").aliases)
        with self.assertRaises(NameRefused):
            self.reg.rename("id2", "first-title")

    def test_title_sets_slug_and_keeps_old_alias(self):
        self.reg1("id1")
        self.reg.set_title("id1", "Fix the Bug!")
        s = self.reg.resolve("id1")
        self.assertEqual(s.name, "fix-the-bug")
        self.assertEqual(s.title, "Fix the Bug!")
        self.assertEqual(s.aliases, ["proj"])
        self.assertIs(self.reg.resolve("proj"), s)
        self.reg.set_title("id1", "Other")
        self.assertEqual(s.aliases, ["proj", "fix-the-bug"])

    def test_title_collision_gets_suffix(self):
        self.reg1("id1")
        self.reg1("id2")
        self.reg.set_title("id1", "Same")
        self.reg.set_title("id2", "Same")
        self.assertEqual(self.reg.resolve("id2").name, "same-2")

    def test_title_not_applied_when_explicit(self):
        self.reg1("id1")
        self.reg.rename("id1", "mine")
        self.reg.set_title("id1", "Something Else")
        s = self.reg.resolve("id1")
        self.assertEqual(s.name, "mine")
        self.assertEqual(s.title, "Something Else")
        self.assertEqual(s.aliases, [])

    def test_explicit_survives_restart(self):
        self.reg1("id1")
        self.reg.rename("id1", "mine")
        reg = self.make()
        s = reg.register("id1", "claude-code", "/w/proj", title="Other")
        self.assertEqual(s.name, "mine")
        self.assertTrue(s.explicit)

    def test_register_with_title(self):
        s = self.reg1("id1", title="Hello World")
        self.assertEqual(s.name, "hello-world")
        self.assertEqual(s.aliases, [])
        self.assertEqual(self.reg1("id2").name, "proj")

    def test_restart_restores_name_saved_long_ago(self):
        self.reg1("id1")
        self.reg.rename("id1", "mine")
        self.reg.tag("id1", {"a": "b"})
        self.clock.t += 365 * 86400
        reg = self.make()
        reg.prune()
        # another session cannot take the name meanwhile
        self.assertEqual(reg.register("other", "claude-code", "/w/mine").name, "mine-2")
        s = reg.register("id1", "claude-code", "/w/proj")
        self.assertEqual((s.name, s.explicit, s.tags), ("mine", True, {"a": "b"}))

    def test_saved_name_of_absent_session_blocks_only_during_grace(self):
        self.reg1("id1")
        self.reg1("id2")  # proj-2
        reg = self.make()  # daemon restart; nobody re-registered yet
        self.clock.t += 3599
        self.assertEqual(reg.register("n1", "claude-code", "/w/proj").name, "proj-3")
        self.clock.t += 2
        self.assertEqual(reg.register("n2", "claude-code", "/w/other").name, "other")
        reg.rename("n2", "proj-2")  # id2 never came back: free now
        # id1 returns: its name is still free, so it gets it back
        self.assertEqual(reg.register("id1", "claude-code", "/w/zzz").name, "proj")
        # id2 returns but its name was taken: provisional name instead
        self.assertEqual(reg.register("id2", "claude-code", "/w/proj").name, "proj-4")

    def test_ended_name_free_right_after_prune(self):
        self.reg1("id1")
        self.reg.end("id1")
        self.clock.t += 3601
        self.reg.prune()
        self.assertEqual(self.reg1("id2").name, "proj")

    def test_rename_to_ended_unpruned_name_refused(self):
        self.reg1("id1")
        self.reg1("id2")
        self.reg.end("id1")
        with self.assertRaises(NameRefused):
            self.reg.rename("id2", "proj")

    def test_aliases_capped_at_16(self):
        self.reg1("id1")
        for i in range(20):
            self.reg.set_title("id1", "t%d" % i)
        s = self.reg.resolve("id1")
        self.assertEqual(len(s.aliases), 16)
        self.assertEqual(s.name, "t19")
        self.assertEqual(s.aliases[-1], "t18")

    def test_resolution_order(self):
        s1 = self.reg1("abcdef123456")
        s2 = self.reg1("zzzzzz999999")
        self.assertIs(self.reg.resolve("abcdef123456"), s1)
        self.assertIs(self.reg.resolve("proj"), s1)
        self.assertIs(self.reg.resolve("proj-2"), s2)
        self.assertIs(self.reg.resolve("zzzzzz"), s2)
        self.assertIs(self.reg.resolve(s2.short), s2)
        self.reg.set_title("abcdef123456", "New one")
        self.assertIs(self.reg.resolve("proj"), s1)  # alias

    def test_name_beats_prefix(self):
        s1 = self.reg1("abcdef123456")
        s2 = self.reg1("zzzzzz999999")
        self.reg.rename("zzzzzz999999", "abcdef")
        self.assertIs(self.reg.resolve("abcdef"), s2)
        self.assertIs(self.reg.resolve("abcdef1"), s1)

    def test_short_prefix_too_short_not_matched(self):
        self.reg1("abcdef123456")
        with self.assertRaises(NotFound):
            self.reg.resolve("abcde")

    def test_ambiguous_prefix_lists_candidates(self):
        self.reg1("abcdef-1")
        self.reg1("abcdef-2")
        with self.assertRaises(NotFound) as cm:
            self.reg.resolve("abcdef")
        msg = str(cm.exception)
        self.assertIn("proj", msg)
        self.assertIn("proj-2", msg)
        self.assertIn("ambiguous", msg)

    def test_miss_lists_live_names(self):
        self.reg1("id1")
        self.reg1("id2")
        with self.assertRaises(NotFound) as cm:
            self.reg.resolve("nope")
        self.assertIn("no session named nope", str(cm.exception))
        self.assertIn("proj, proj-2", str(cm.exception))
        self.assertTrue(issubclass(NotFound, RegistryError))
        self.assertTrue(issubclass(NameRefused, RegistryError))

    def test_short_code_unique(self):
        shorts = set(self.reg1("id%d" % i).short for i in range(50))
        self.assertEqual(len(shorts), 50)
        self.assertTrue(all(len(x) >= names.MIN_CODE for x in shorts))

    def test_liveness_15s(self):
        s = self.reg1("id1")
        self.assertTrue(self.reg.is_live(s))
        self.clock.t += 15
        self.assertTrue(self.reg.is_live(s))
        self.clock.t += 1
        self.assertFalse(self.reg.is_live(s))
        self.assertEqual(self.reg.live(), [])
        self.reg.touch("id1")
        self.assertEqual(self.reg.live(), [s])
        self.reg.end("id1")
        self.assertFalse(self.reg.is_live(s))
        self.assertEqual(self.reg.live(), [])

    def test_codex_hooked_live_while_pid_alive(self):
        self.alive.add(42)
        s = self.reg.register("h1", "codex-hooked", "/w/x", pid=42)
        self.clock.t += 600
        self.assertTrue(self.reg.is_live(s))
        self.reg.prune()
        self.assertFalse(s.ended)
        self.alive.clear()
        self.assertFalse(self.reg.is_live(s))
        self.reg.prune()
        self.assertTrue(s.ended)

    def test_plain_harness_ignores_pid(self):
        self.alive.add(42)
        s = self.reg.register("c1", "codex", "/w/x", pid=42)
        self.clock.t += 600
        self.assertFalse(self.reg.is_live(s))

    def test_prune_removes_old_ended_only(self):
        self.reg1("id1")
        self.reg1("id2")
        self.reg.end("id1")
        self.clock.t += 3599
        self.reg.touch("id2")
        self.reg.prune()
        self.assertIn("id1", [s.id for s in self.reg.all()])
        self.clock.t += 2
        self.reg.touch("id2")
        self.reg.prune()
        self.assertEqual([s.id for s in self.reg.all()], ["id2"])
        data = json.loads((self.dir / "names.json").read_text())
        self.assertNotIn("id1", data)
        self.assertIn("id2", data)

    def test_offline_claude_session_ended_after_an_hour(self):
        s = self.reg1("id1")
        c = self.reg.register("cx1", "codex", "/w/x")
        h = self.reg.register("h1", "codex-hooked", "/w/h", pid=7)
        self.alive.add(7)
        self.clock.t += registry.OFFLINE_END
        self.assertEqual(self.reg.prune(), {})
        self.clock.t += 1
        self.assertEqual(self.reg.prune(), {"id1": "offline"})
        self.assertTrue(s.ended)
        self.assertFalse(c.ended)  # the adapter ends codex sessions
        self.assertFalse(h.ended)  # its pid is alive
        self.assertEqual(self.reg.prune(), {})  # reported once
        # its name is held until it is pruned, then free
        self.assertEqual(self.reg1("id2").name, "proj-2")
        self.clock.t += registry.PRUNE_AFTER + 1
        self.reg.prune()
        self.assertIsNone(self.reg.get("id1"))
        self.assertEqual(self.reg1("id3").name, "proj")

    def test_offline_clock_restart_after_sleep(self):
        s = self.reg1("id1")
        self.clock.t += registry.OFFLINE_END + 100
        self.reg.offline_clock_restart()
        self.assertFalse(self.reg.is_live(s))
        self.assertEqual(self.reg.prune(), {})
        self.clock.t += registry.OFFLINE_END
        self.assertEqual(self.reg.prune(), {"id1": "offline"})

    def test_tags_limit(self):
        self.reg1("id1")
        self.reg.tag("id1", dict(("k%d" % i, "v") for i in range(8)))
        with self.assertRaises(RegistryError):
            self.reg.tag("id1", {"extra": "v"})
        self.reg.tag("id1", {"k0": "new"})  # update existing is fine
        self.assertEqual(self.reg.resolve("id1").tags["k0"], "new")
        self.reg.tag("id1", {"k1": ""})  # empty value removes
        self.assertNotIn("k1", self.reg.resolve("id1").tags)

    def test_activity(self):
        s = self.reg1("id1")
        self.assertEqual(s.activity, "idle")
        self.reg.set_activity("id1", "running")
        self.assertEqual(s.activity, "running")
        with self.assertRaises(RegistryError):
            self.reg.set_activity("id1", "bogus")

    def test_reregister_updates_and_revives(self):
        s = self.reg1("id1")
        self.reg.end("id1")
        s2 = self.reg.register("id1", "claude-code", "/w/other", load_id="L")
        self.assertIs(s, s2)
        self.assertFalse(s.ended)
        self.assertEqual(s.cwd, "/w/other")
        self.assertEqual(s.load_id, "L")
        self.assertEqual(s.name, "proj")

    def test_unknown_id_raises(self):
        for f in (self.reg.touch, self.reg.end):
            with self.assertRaises(NotFound):
                f("ghost")
        with self.assertRaises(NotFound):
            self.reg.set_title("ghost", "x")


if __name__ == "__main__":
    unittest.main()
