"""Offline dispatch and owner-recovery scenarios with the real table layout."""

import sqlite3
import unittest
from unittest.mock import Mock

from ariadne.core import SCHEMA
from ariadne.hooks import NotSent, OwnerRooms, dispatch, queue, reconcile


class HookTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        self.db.execute("INSERT INTO projects(id,actions) VALUES('P','[]')")
        self.db.execute("""INSERT INTO cases(id,project,title,chat_id) VALUES
            ('A','P','A','oc_A'), ('B','P','B','oc_B'), ('C','P','C',NULL)""")
        self.now = 100
        self.rooms = Mock(spec=OwnerRooms)
        self.rooms.verify_chat.return_value = True
        self.rooms.ensure_chat.return_value = "oc_C"
        self.rooms.send_owner.return_value = "om_1"

    def put(self, scope="A", kind="update", expires=None):
        key = queue(self.db, scope, kind, "summary", 1, expires=expires)
        return self.db.execute("SELECT seq FROM hooks WHERE request_id=?", (key,)).fetchone()[0]

    def item(self, seq):
        return self.db.execute("SELECT * FROM hooks WHERE seq=?", (seq,)).fetchone()

    def flush(self, limit=50):
        return dispatch(self.db, self.rooms, limit, clock=lambda: self.now)

    def resolve(self, seq, resolution, **options):
        return reconcile(self.db, self.rooms, seq, resolution, clock=lambda: self.now, **options)

    def test_revision_expiry_and_generation_gate_updates_but_open_ignores_revision(self):
        old = self.put()
        opening = self.put("C", "open")
        self.db.execute("UPDATE cases SET revision=revision+1")
        expired = self.put(expires=self.now)
        good = self.put(expires=self.now + 1)
        self.assertEqual(self.flush(), {
            "suppressed": 2, "delivered": 2, "blocked": 0, "uncertain": 0,
        })
        self.assertIsNone(self.item(opening)["revision"])
        self.assertEqual(self.item(good)["revision"], 1)
        for seq in old, expired:
            self.assertEqual(self.item(seq)["state"], "suppressed")
        self.rooms.send_owner.assert_called_once_with(
            "oc_A", "summary", self.item(good)["request_id"])
        self.put()
        self.db.execute("UPDATE projects SET generation=2")
        self.assertEqual(self.flush()["suppressed"], 1)
        self.assertEqual(self.rooms.send_owner.call_count, 1)

    def test_changed_revision_while_checking_room_stops_send(self):
        self.put()

        def change(_room):
            self.assertFalse(self.db.in_transaction)
            self.db.execute("UPDATE cases SET revision=revision+1")
            return True

        self.rooms.verify_chat.side_effect = change
        self.assertEqual(self.flush()["suppressed"], 1)
        self.rooms.send_owner.assert_not_called()

    def test_live_adapter_can_check_expiry_at_last_moment(self):
        self.put(expires=101)
        test = self

        class SlowAdapter:
            def verify_chat(self, room):
                return True

            def send_owner_checked(self, room, text, request_id, *, ready):
                test.now = 101
                if not ready():
                    raise NotSent()
                return "om_too_late"

        result = dispatch(self.db, SlowAdapter(), clock=lambda: self.now)
        self.assertEqual(result["suppressed"], 1)

    def test_blocked_only_stops_its_case_and_recheck_never_sends(self):
        first = self.put()
        second = self.put()
        self.put("B")
        self.rooms.verify_chat.side_effect = lambda room: room != "oc_A"
        result = self.flush()
        self.assertEqual((result["blocked"], result["delivered"]), (1, 1))
        self.assertEqual(self.item(second)["state"], "queued")
        self.assertEqual(self.resolve(first, "recheck"), "blocked")
        self.rooms.verify_chat.side_effect = None
        self.assertEqual(self.resolve(first, "recheck"), "queued")
        self.assertEqual(self.rooms.send_owner.call_count, 1)
        self.assertEqual(self.flush()["delivered"], 2)

    def test_expired_blocked_item_can_only_be_suppressed(self):
        seq = self.put(expires=105)
        self.rooms.verify_chat.side_effect = TimeoutError()
        self.assertEqual(self.flush()["blocked"], 1)
        with self.assertRaises(ValueError):
            self.resolve(seq, "absent")
        self.now = 105
        self.assertEqual(self.resolve(seq, "recheck"), "suppressed")
        self.rooms.send_owner.assert_not_called()

    def test_only_explicit_absence_requeues_uncertain_send_with_same_request_id(self):
        seq = self.put()
        self.rooms.send_owner.side_effect = TimeoutError()
        self.assertEqual(self.flush()["uncertain"], 1)
        self.assertEqual(sum(self.flush().values()), 0)
        with self.assertRaises(ValueError):
            self.resolve(seq, "recheck")
        self.assertEqual(self.resolve(seq, "absent"), "queued")
        self.assertEqual(self.rooms.send_owner.call_count, 1)
        self.rooms.send_owner.side_effect = None
        self.assertEqual(self.flush()["delivered"], 1)
        first, second = self.rooms.send_owner.call_args_list
        self.assertEqual(first, second)

    def test_uncertain_delivery_recorded_after_expiry_never_replays(self):
        seq = self.put(expires=105)
        self.rooms.send_owner.return_value = ""
        self.assertEqual(self.flush()["uncertain"], 1)
        self.now = 106
        with self.assertRaises(ValueError):
            self.resolve(seq, "delivered")
        self.assertEqual(self.resolve(seq, "delivered", receipt="om_checked"), "delivered")
        self.assertEqual(self.item(seq)["receipt"], "om_checked")
        with self.assertRaises(ValueError):
            self.resolve(seq, "absent")
        self.flush()
        self.rooms.send_owner.assert_called_once()

    def test_interrupted_worker_needs_confirmation_and_stale_retry_is_suppressed(self):
        seq = self.put()
        self.rooms.send_owner.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.flush()
        self.assertEqual(self.item(seq)["state"], "sending")
        self.db.execute("UPDATE projects SET enabled=0")
        with self.assertRaises(ValueError):
            self.resolve(seq, "absent")
        self.assertEqual(self.resolve(seq, "absent", sender_stopped=True), "suppressed")
        self.rooms.send_owner.assert_called_once()

    def test_uncertain_creation_needs_verified_unbound_room_before_updates(self):
        opened = self.put("C", "open")
        self.put("C")
        self.rooms.verify_chat.return_value = False
        self.assertEqual(self.flush()["uncertain"], 1)
        self.assertEqual(self.item(opened)["receipt"], "oc_C")
        self.rooms.send_owner.assert_not_called()
        with self.assertRaises(ValueError):
            self.resolve(opened, "absent")
        with self.assertRaises(ValueError):
            self.resolve(opened, "delivered", receipt="oc_C")
        self.rooms.verify_chat.return_value = True
        with self.assertRaises(ValueError):
            self.resolve(opened, "delivered", receipt="oc_unrelated")
        self.assertEqual(self.item(opened)["state"], "uncertain")
        self.assertEqual(self.resolve(opened, "delivered", receipt="oc_C"), "delivered")
        self.rooms.send_owner.assert_not_called()
        self.assertEqual(self.flush()["delivered"], 1)
        self.rooms.ensure_chat.assert_called_once()
        self.assertEqual(self.rooms.send_owner.call_args.args[0], "oc_C")

    def test_confirmed_creation_survives_pause_without_creating_a_second_room(self):
        seq = self.put("C", "open")
        self.rooms.ensure_chat.side_effect = TimeoutError()
        self.assertEqual(self.flush()["uncertain"], 1)
        self.db.execute("UPDATE projects SET generation=3")
        queue(self.db, "C", "open", "C", 3)
        queue(self.db, "C", "update", "after resuming", 3)
        self.assertEqual(sum(self.flush().values()), 0)
        with self.assertRaises(ValueError):
            self.resolve(seq, "delivered", receipt="oc_A")
        self.assertEqual(self.resolve(seq, "delivered", receipt="oc_C"), "delivered")
        result = self.flush()
        self.assertEqual((result["suppressed"], result["delivered"]), (1, 1))
        self.rooms.ensure_chat.assert_called_once()
        self.rooms.send_owner.assert_called_once()

    def test_known_preflight_failure_is_not_confused_with_unknown_creation(self):
        seq = self.put("C", "open")
        self.rooms.ensure_chat.side_effect = NotSent()
        self.assertEqual(self.flush()["blocked"], 1)
        self.assertEqual(self.resolve(seq, "recheck"), "queued")
        self.rooms.ensure_chat.side_effect = TimeoutError()
        self.assertEqual(self.flush()["uncertain"], 1)
        self.assertEqual(sum(self.flush().values()), 0)


if __name__ == "__main__":
    unittest.main()
