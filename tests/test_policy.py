"""Offline policy checks using synthetic inputs only."""

import unittest
from itertools import product

from ariadne.policy import Policy


INTERNAL = ("draft", "checklist")
NOTICES = ("status", "incident", "remind")
LOW = INTERNAL + NOTICES
REQUESTS = LOW + ("compute", "promise")


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.cold = Policy(frozenset())
        self.granted = Policy(frozenset(LOW))

    def check(self, policy, action, outcome, level, **facts):
        inputs = {"verified": True, "member": True, **facts}
        with self.subTest(action=action, inputs=inputs):
            result = policy.decide(action, **inputs)
            self.assertEqual((result.outcome, result.level), (outcome, level))
            self.assertTrue(result.reason.strip())

    def test_no_grant_means_prepare_without_asking(self):
        for action in LOW:
            self.check(self.cold, action, "prepare", "L0")

    def test_standing_grant_is_limited_to_named_actions(self):
        for action in LOW:
            level = "L0" if action in INTERNAL else "L1"
            self.check(self.granted, action, "execute", level)
        only_status = Policy(frozenset({"status"}))
        for other in ("incident", "remind", "draft", "checklist"):
            self.check(only_status, other, "prepare", "L0")

    def test_one_time_approval_never_becomes_a_standing_grant(self):
        for action in LOW:
            level = "L0" if action in INTERNAL else "L2"
            self.check(self.cold, action, "execute", level, approved=True)
            self.check(self.cold, action, "prepare", "L0")

    def test_compute_requires_explicit_approval_even_with_all_low_risk_grants(self):
        for policy in (self.cold, self.granted):
            self.check(policy, "compute", "ask", "L2")
            self.check(policy, "compute", "execute", "L2", approved=True)
            self.check(policy, "compute", "ask", "L2")

    def test_previous_or_indeterminate_attempt_prevents_repetition(self):
        prior_states = ("unknown", "accepted", "completed", "failed", "", "ABSENT", None)
        for action, previous, approved in product(LOW + ("compute",), prior_states, (False, True)):
            self.check(self.granted, action, "reconcile", "L0",
                       previous=previous, approved=approved)
        self.check(self.granted, "compute", "reconcile", "L0",
                   previous="accepted", evidence=False)

    def test_missing_evidence_stops_execution_and_unnecessary_approval(self):
        for action, approved in product(LOW + ("compute",), (False, True)):
            self.check(self.granted, action, "prepare", "L0",
                       evidence=False, approved=approved)

    def test_no_approval_overrides_personal_or_prohibited_actions(self):
        for approved in (False, True):
            self.check(self.granted, "promise", "owner_only", "L3", approved=approved)
            for forbidden in ("device", "access", "profile", "profile.read", "credential",
                              "secret", "grant", "STATUS", "status ", "", "unexpected", None):
                self.check(self.granted, forbidden, "deny", "L4", approved=approved)

    def test_disabled_identity_and_scope_checks_precede_approval(self):
        disabled = Policy(frozenset(LOW), enabled=False)
        for action in REQUESTS:
            self.check(disabled, action, "deny", "L4", approved=True)
            for flag in ("verified", "member", "recipient_ok"):
                self.check(self.granted, action, "deny", "L4", approved=True, **{flag: False})

    def test_truthy_placeholders_are_not_verified_facts(self):
        for flag, invalid in product(("member", "verified", "recipient_ok", "approved", "evidence"),
                                     ("false", 1, None)):
            self.check(self.granted, "compute", "deny", "L4", **{flag: invalid})

    def test_unsafe_configuration_is_rejected_before_use(self):
        for invalid in ("compute", "promise", "device", "access", "profile", "credential",
                        "unexpected", "STATUS", "status ", 1):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                Policy(frozenset({"status", invalid}))
        with self.assertRaises(ValueError):
            Policy("status")
        with self.assertRaises(ValueError):
            Policy(frozenset(), enabled="false")

    def test_original_set_cannot_change_policy_after_construction(self):
        actions = {"draft"}
        snapshot = Policy(actions)
        actions.add("status")
        self.check(snapshot, "status", "prepare", "L0")


if __name__ == "__main__":
    unittest.main()
