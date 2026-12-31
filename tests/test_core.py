"""Owner workflows and boundaries. No real accounts, network calls or jobs."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from ariadne.__main__ import main, _report
from ariadne.core import Workspace
from ariadne.hooks import dispatch


EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "start.json"


class Rooms:
    def __init__(self):
        self.chats, self.posts = {}, []

    def ensure_chat(self, scope, title, request_id):
        assert scope not in self.chats
        self.chats[scope] = "oc_" + request_id
        return self.chats[scope]

    def verify_chat(self, room):
        return room in self.chats.values()

    def send_owner(self, room, text, request_id):
        self.posts.append((room, text))
        return "om_" + request_id


class TestWorkspace(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.now = 50000
        self.spec = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        self.ws = Workspace(self.home, clock=lambda: self.now)
        self.addCleanup(self.ws.db.close)
        self.rooms = Rooms()

    def deliver(self):
        return dispatch(self.ws.db, self.rooms, clock=lambda: self.now)

    def state(self, scope="atlas"):
        return _report(self.ws, scope)[0]

    def request(self, action, key="evt1", actor="alex"):
        return self.ws.request("atlas", key, actor, action, verified=True).outcome

    def test_invalid_config_atomic_recovery(self):
        self.spec["projects"][0]["auto_actions"].append("compute")
        with self.assertRaises(ValueError):
            self.ws.init(self.spec)
        self.spec["projects"][0]["auto_actions"].pop()
        self.spec["projects"] *= 2
        with self.assertRaises(sqlite3.IntegrityError):
            self.ws.init(self.spec)
        self.assertEqual(self.ws.db.execute("SELECT count(*) FROM g_people").fetchone()[0], 0)
        self.spec["projects"].pop()
        self.ws.init(self.spec)
        with self.assertRaises(ValueError):
            self.ws.init(self.spec)

    def test_same_person_different_project_and_incident(self):
        self.ws.init(self.spec)
        self.ws.add_project("beta", "其他", ["status"])
        self.ws.open_case("atlas", "a17", "缺一份")
        self.ws.open_case("atlas", "a17", "缺一份")
        with self.assertRaises(ValueError):
            self.ws.open_case("beta", "a17", "另一个")
        self.ws.progress("a17", 1, 2)
        self.ws.progress("beta", 1, 1)
        self.assertEqual(self.deliver()["delivered"], 3)
        self.assertEqual(len(set(self.rooms.chats.values())), 3)
        self.assertEqual(self.deliver()["delivered"], 0)
        self.assertIsNone(self.ws.status_for("beta", "alex", verified=True))
        self.assertIsNone(self.ws.status_for("atlas", "alex", verified=True))
        self.assertEqual(self.ws.status_for("a17", "alex", verified=True)["received"], 1)
        self.ws.render()
        self.assertTrue((self.home / "graph/projects/atlas/cases/a17/index.md").is_file())

    def test_denied_by_default_no_private_fields_returned(self):
        self.ws.init(self.spec)
        self.ws.register("alex", "PersonalName", "private-sentinel")
        self.ws.progress("atlas", 1, 2)
        for actor in ("../", "demo_owner", "stranger", "CON", "Alex"):
            self.assertEqual(self.request("status", actor=actor), "deny")
            self.assertIsNone(self.ws.status_for("atlas", actor, verified=True))
        self.assertIsNone(self.ws.status_for("atlas", "alex"))
        self.assertEqual(self.ws.request("atlas", "m", "alex", "draft").outcome, "deny")
        for action in ("profile", "read", "device", "ssh", "remind", "status --all", "approve"):
            self.assertEqual(self.request(action), "deny")
        self.assertEqual(self.ws.status_for("atlas", "alex", verified=True),
                         {"received": 1, "expected": 2, "checked_at": self.now})
        self.request("promise")
        self.deliver()
        self.assertNotIn("private-sentinel", str(self.rooms.posts))
        self.assertNotIn("PersonalName", str(self.rooms.posts))

    def test_no_blanket_approval_or_ungranted_alert(self):
        self.spec["projects"][0]["auto_actions"] = []
        self.ws.init(self.spec)
        self.ws.progress("atlas", 0, 2)
        self.assertIsNone(self.state()["assigned"])
        self.assertEqual(self.request("status"), "prepare")
        self.assertEqual(self.request("compute", "one"), "ask")
        self.assertEqual(self.request("promise", "two"), "owner_only")
        self.now += 901
        self.assertEqual(self.ws.tick(), 1)
        self.assertEqual(len(self.state()["decisions"]), 2)
        self.assertEqual(self.state()["phase"], "reviewed")
        self.deliver()
        self.assertFalse(self.rooms.posts)

    def test_owner_decision_dedup_and_consumption(self):
        self.ws.init(self.spec)
        self.ws.progress("atlas", 2, 2)
        self.assertEqual(self.request("compute"), "ask")
        self.assertEqual(self.request("compute"), "reconcile")
        self.assertEqual(self.request("compute", "evt2"), "ask")
        self.assertEqual(len(self.state()["decisions"]), 1)
        self.assertIn("未提交", self.ws.resolve("evt1", "approve"))
        for key in ("evt1", "evt2"):
            with self.assertRaises(ValueError):
                self.ws.resolve(key, "approve")
        self.assertEqual(self.request("compute", "evt3"), "ask")
        self.ws.resolve("evt3", "decline")
        self.assertEqual(self.request("promise", "evt4"), "owner_only")
        with self.assertRaises(ValueError):
            self.ws.resolve("evt4", "approve")
        self.ws.resolve("evt4", "handled")
        self.deliver()
        self.assertEqual(len(self.rooms.posts), 1)
        self.assertIn("数量已核齐", self.rooms.posts[0][1])

    def test_pause_revocation_and_rotation(self):
        self.ws.init(self.spec)
        self.ws.progress("atlas", 1, 2)
        self.request("compute")
        self.ws.set_enabled("atlas", False)
        self.assertEqual(self.request("draft", "draft1"), "deny")
        self.assertEqual(self.deliver()["delivered"], 0)
        self.ws.set_enabled("atlas", True)
        self.assertEqual(self.request("compute"), "reconcile")
        with self.assertRaises(ValueError):
            self.ws.resolve("evt1", "approve")
        self.ws.role("atlas", "lin", "off")
        self.assertIsNone(self.state()["assigned"])
        self.ws.role("atlas", "alex", "oncall")
        self.assertEqual(self.state()["assigned"], "alex")
        self.ws.role("atlas", "alex", "off")
        self.assertIsNone(self.ws.status_for("atlas", "alex", verified=True))
        self.assertEqual(self.request("draft"), "deny")
        self.assertEqual(self.deliver()["delivered"], 2)
        self.assertEqual(len(self.rooms.chats), 1)

    def test_old_data_recovery_and_expiry(self):
        self.ws.init(self.spec)
        self.ws.progress("atlas", 0, 3, observed=self.now - 7200)
        self.assertIsNone(self.state()["assigned"])
        self.assertEqual(self.request("compute"), "prepare")
        self.ws.progress("atlas", 1, 3)
        self.assertEqual(self.state()["assigned"], "lin")
        self.assertEqual(self.request("compute", "c"), "ask")
        self.now += 7200
        with self.assertRaises(ValueError):
            self.ws.resolve("c", "approve")
        self.assertIsNone(self.ws.status_for("atlas", "alex", verified=True))
        self.deliver()
        self.assertFalse(self.rooms.posts)

    def test_count_updates_do_not_erase_personal_decisions(self):
        self.ws.init(self.spec)
        self.assertEqual(self.request("promise"), "owner_only")
        self.ws.progress("atlas", 1, 2)
        self.ws.progress("atlas", 2, 2)
        self.assertEqual(len(self.state()["decisions"]), 1)
        with self.assertRaises(ValueError):
            self.ws.accept("atlas")
        self.deliver()
        self.assertTrue(any("承诺" in body for room, body in self.rooms.posts))
        self.ws.resolve("evt1", "handled")
        self.ws.accept("atlas")

    def test_unchanged_count_does_not_restart_work(self):
        self.ws.init(self.spec)
        self.ws.progress("atlas", 2, 2)
        self.now += 120
        self.ws.progress("atlas", 2, 2)
        self.assertEqual(self.state()["revision"], 1)
        self.assertEqual(len(self.state()["recent"]), 2)

    def test_review_survives_restart_and_never_claims_delivery(self):
        self.ws.init(self.spec)
        self.ws.progress("atlas", 1, 2)
        self.assertEqual({w["action"] for w in self.state()["recent"]}, {"draft", "checklist", "incident"})
        self.assertEqual(self.state()["phase"], "pending")
        self.now += 900
        with Workspace(self.home, clock=lambda: self.now) as second:
            self.assertEqual(second.tick(), 1)
        self.assertEqual(self.ws.tick(), 0)
        self.ws.acknowledge("atlas", "lin")
        self.assertEqual(self.state()["phase"], "accepted")
        self.now += 900
        self.assertEqual(self.ws.tick(), 1)
        self.deliver()
        self.assertEqual(len(self.rooms.posts), 1)
        self.assertIn("已有接手", self.rooms.posts[0][1])
        with self.assertRaises(ValueError):
            self.ws.accept("atlas")

    def test_supersede_outdated_counts_and_authorization(self):
        self.ws.init(self.spec)
        self.ws.progress("atlas", 2, 2)
        self.request("compute")
        self.ws.progress("atlas", 1, 2)
        with self.assertRaises(ValueError):
            self.ws.resolve("evt1", "approve")
        self.deliver()
        self.assertEqual(self.rooms.posts, [])
        self.ws.progress("atlas", 2, 2)
        self.ws.accept("atlas")
        self.assertEqual(self.state()["phase"], "accepted_by_owner")
        self.assertEqual(self.request("status"), "deny")
        self.assertIsNone(self.ws.status_for("atlas", "alex", verified=True))
        with self.assertRaises(ValueError):
            self.ws.progress("atlas", 1, 2)

    def test_real_file_change_twice_and_owner_sign_off(self):
        self.ws.init(self.spec)
        folder = self.ws.track("atlas", ["A.txt", "B.txt"])
        (folder / "A.txt").write_text("private content", encoding="utf-8")
        self.assertEqual(self.ws.scan()["observed"], 0)
        self.assertEqual(self.ws.scan()["observed"], 0)
        self.now += 2
        self.assertEqual(self.ws.scan()["observed"], 1)
        self.assertEqual(self.state()["missing"], ["B.txt"])
        self.assertNotIn("private content", str(self.state()))
        self.assertEqual(self.state()["assigned"], "lin")
        with self.assertRaises(ValueError):
            self.ws.progress("atlas", 2, 2)
        self.now += 2
        self.assertEqual(self.ws.scan()["observed"], 0)
        self.assertEqual(len(self.state()["recent"]), 3)
        (folder / "B.txt").write_text("ready", encoding="utf-8")
        self.ws.scan()
        self.assertIsNone(self.ws.status_for("atlas", "alex", verified=True))
        self.now += 1
        self.ws.scan()
        self.assertEqual(self.state()["phase"], "counted")
        self.assertIsNone(self.state()["due"])
        (folder / "B.txt").write_text("change", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.ws.accept("atlas")
        self.ws.scan()
        self.now += 1
        self.ws.scan()
        self.ws.accept("atlas")
        self.assertEqual(self.ws.scan()["observed"], 0)
        self.assertEqual(self.state()["phase"], "accepted_by_owner")

    def test_observation_error_is_not_proof_of_absence(self):
        self.ws.init(self.spec)
        folder = self.ws.track("atlas", ["A.txt"])
        folder.rmdir()
        self.assertEqual(self.ws.scan()["errors"], 1)
        self.assertEqual(self.ws.scan()["errors"], 0)
        self.assertEqual(self.state()["watch"], "error")
        self.assertIsNone(self.state()["received"])
        self.assertIsNone(self.state()["assigned"])
        self.ws.untrack("atlas")
        self.ws.progress("atlas", 1, 1)
        self.assertTrue(self.state()["fresh"])

    def test_cli_separates_live_and_simulated_requests(self):
        live = self.home / "live"
        config = self.home / "example.json"
        self.spec.update(owner="ou_test", feishu={"app_id": "cli_offline", "profile": "synthetic"})
        config.write_text(json.dumps(self.spec), encoding="utf-8")
        args = ["--home", str(live)]
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), patch("subprocess.run") as run:
            self.assertEqual(main([*args, "init", str(config)]), 0)
            self.assertEqual(main([*args, "simulate", "atlas", "ev", "alex", "promise"]), 1)
            self.assertEqual(main([*args, "progress", "atlas", "1", "2"]), 0)
            self.assertEqual(main([*args, "tick"]), 0)
            self.assertEqual(main([*args, "show"]), 0)
            run.assert_not_called()
