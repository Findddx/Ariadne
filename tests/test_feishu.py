"""Synthetic CLI replies only. Every process launch is intercepted."""

import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from ariadne.feishu import Feishu, FeishuError
from ariadne.hooks import NotSent


OWNER = "ou_owner"
APP = "cli_sample"
CHAT = "oc_sample"
CREATE = "aa11bb22-e123-4000-8000-567812345678"
SEND = "bb22cc33-1234-4000-9a00-567812345678"
PROFILE = "演练"
IDENTITY = dict(profile=PROFILE, appId=APP, identity="bot", brand="feishu", available=True)
GROUP = dict(
    chat_mode="group", chat_type="private", external=False, owner_id=OWNER,
    owner_id_type="open_id", chat_status="normal", membership_approval="approval_required",
    user_count="1", bot_count="1",
)
MEMBERS = dict(
    chat_id=CHAT, users=[{"member_id": OWNER}], bots=[{"member_id": "ou_bot", "app_id": APP}],
    user_total=1, bot_total=1, has_more=False, page_token="", truncations=[],
)
MESSAGE = dict(
    message_id="om_done", chat_id=CHAT,
    sender={"sender_type": "app", "id_type": "app_id", "id": APP},
)


def raw(envelope):
    return subprocess.CompletedProcess([], 0, json.dumps(envelope).encode(), b"")


def reply(data):
    return raw({"ok": True, "identity": "bot", "data": data})


def verified():
    return [raw(IDENTITY), reply(GROUP), reply(MEMBERS), reply({"is_in_chat": True})]


class FeishuTests(unittest.TestCase):
    def setUp(self):
        self.run_cli = self.enterContext(patch("ariadne.feishu.subprocess.run"))
        self.native = self.enterContext(patch("ariadne.feishu._native_cli", return_value=Path("lark-cli")))
        self.channel = Feishu(OWNER, profile=PROFILE, enabled=True, app_id=APP)

    def test_explicit_opt_in_and_input_validation(self):
        disabled = Feishu(OWNER, profile=PROFILE)
        for action in (
            lambda: disabled.ensure_chat("work", "title", CREATE),
            lambda: disabled.verify_chat(CHAT),
            lambda: disabled.send_owner(CHAT, "notice", SEND),
            lambda: Feishu(OWNER, profile=PROFILE, enabled=1),
            lambda: Feishu("not_an_open_id", profile=PROFILE),
            lambda: Feishu(OWNER, profile="--as=user"),
            lambda: Feishu(OWNER, profile=PROFILE, app_id=OWNER),
            lambda: Feishu(OWNER, profile=PROFILE, timeout=float("nan")),
            lambda: self.channel.ensure_chat("", "", CREATE),
            lambda: self.channel.ensure_chat("case", "", "not-a-uuid"),
            lambda: self.channel.send_owner(CHAT, "", SEND),
            lambda: self.channel.send_owner(CHAT, "notice", "bad"),
            lambda: self.channel.send_owner("oc_target/../wrong", "notice", SEND),
        ):
            with self.subTest(action=action), self.assertRaises(FeishuError):
                action()
        self.assertFalse(self.channel.verify_chat("oc_target?api=anything"))
        self.native.assert_not_called()
        self.run_cli.assert_not_called()

    def test_create_no_local_names_and_bot_only(self):
        self.run_cli.side_effect = [raw(IDENTITY), reply({"chat_id": CHAT}), *verified()]
        with patch.dict("os.environ", {"UNRELATED_ACCESS_TOKEN": "never forward"}):
            self.assertEqual(self.channel.ensure_chat("local-case", "sensitive title", CREATE), CHAT)
        calls = self.run_cli.call_args_list
        self.assertEqual(len(calls), 6)
        for call in calls:
            args = call.args[0]
            self.assertFalse(call.kwargs["shell"])
            self.assertEqual(args[args.index("--as") + 1], "bot")
            self.assertEqual(args[args.index("--profile") + 1], PROFILE)
            self.assertNotIn("--yes", args)
            self.assertNotIn("UNRELATED_ACCESS_TOKEN", call.kwargs["env"])
            self.assertNotIn("local-case", str(call))
            self.assertNotIn("sensitive title", str(call))
        argv = calls[1].args[0]
        self.assertEqual(argv[1:4], ["im", "chats", "create"])
        self.assertEqual(argv[argv.index("--uuid") + 1], CREATE)
        self.assertEqual(argv[-2:], ["--data", "-"])
        self.assertNotIn("--set-bot-manager", argv)
        body = json.loads(calls[1].kwargs["input"])
        self.assertEqual(body["owner_id"], OWNER)
        self.assertEqual(body["user_id_list"], [OWNER])
        self.assertNotIn("bot_id_list", body)
        self.assertEqual(body["chat_type"], "private")
        self.assertEqual(body["chat_mode"], "group")
        self.assertIs(body["external"], False)
        self.assertEqual(body["membership_approval"], "approval_required")
        self.assertEqual(body["name"], "Ariadne · aa11bb22")

    def test_unverified_creation_or_unknown_result_never_retries(self):
        for response in [
            [reply({})], [reply({"chat_id": "bad"})],
            [subprocess.TimeoutExpired("redacted", 15)],
            [reply({"chat_id": CHAT}), raw(IDENTITY), reply(dict(GROUP, bot_count="2"))],
        ]:
            self.run_cli.reset_mock()
            self.run_cli.side_effect = [raw(IDENTITY), *response]
            with self.assertRaises(FeishuError) as failure:
                self.channel.ensure_chat("work", "unused", CREATE)
            self.assertNotIsInstance(failure.exception, NotSent)
            self.assertEqual(sum("create" in call.args[0] for call in self.run_cli.call_args_list), 1)

    def test_profile_mismatch_prevents_group_creation(self):
        for change in [
            {"appId": "cli_other"}, {"profile": "other"}, {"identity": "user"},
            {"available": False}, {"brand": "lark"}, {"onBehalfOf": {"openId": OWNER}},
        ]:
            self.run_cli.reset_mock()
            self.run_cli.side_effect = [raw(dict(IDENTITY, **change))]
            with self.subTest(change=change), self.assertRaises(NotSent):
                self.channel.ensure_chat("x", "y", CREATE)
            self.run_cli.assert_called_once()

    def test_refuse_nonprivate_incomplete_or_changed_chat(self):
        bad_groups = [
            {"chat_type": "public"}, {"external": True}, {"external": 0}, {"chat_mode": "p2p"},
            {"chat_status": "dissolved"}, {"membership_approval": "no_approval_required"},
            {"owner_id": "ou_other"}, {"owner_id_type": "user_id"}, {"chat_id": "oc_other"},
            {"user_count": "2"}, {"bot_count": None}, {"bot_count": 2}, {"user_count": True},
        ]
        for change in bad_groups:
            self.run_cli.side_effect = [raw(IDENTITY), reply(dict(GROUP, **change))]
            with self.subTest(change=change):
                self.assertFalse(self.channel.verify_chat(CHAT))
        bad_members = [
            {"users": []}, {"users": [{"member_id": "ou_other"}]}, {"users": [None]},
            {"bots": []}, {"bots": [{"app_id": "cli_other"}]}, {"bots": [{"member_id": "ou_bot"}]},
            {"bots": MEMBERS["bots"] * 2}, {"users": MEMBERS["users"] * 2},
            {"truncations": [{"limit": 1}]}, {"truncations": None}, {"has_more": True},
            {"has_more": None}, {"user_total": 2}, {"bot_total": True}, {"page_token": "next"},
            {"chat_id": "oc_other"},
        ]
        for change in bad_members:
            self.run_cli.side_effect = [raw(IDENTITY), reply(GROUP), reply(dict(MEMBERS, **change))]
            with self.subTest(change=change):
                self.assertFalse(self.channel.verify_chat(CHAT))
        for check in [{}, {"is_in_chat": 1}, {"is_in_chat": False}]:
            self.run_cli.side_effect = [*verified()[:-1], reply(check)]
            self.assertFalse(self.channel.verify_chat(CHAT))

    def test_prior_verification_does_not_authorize_send(self):
        self.run_cli.side_effect = [*verified(), raw(IDENTITY), reply(dict(GROUP, user_count=2))]
        self.assertTrue(self.channel.verify_chat(CHAT))
        with self.assertRaises(NotSent):
            self.channel.send_owner(CHAT, "notice", SEND)
        self.assertFalse(any("POST" in call.args[0] for call in self.run_cli.call_args_list))

    def test_local_revocation_after_remote_checks_prevents_both_writes(self):
        for allowed in (False, 1, None):
            with self.subTest(allowed=allowed):
                self.run_cli.reset_mock()
                self.run_cli.side_effect = [raw(IDENTITY), *verified()]
                seen = []

                def ready():
                    seen.append(self.run_cli.call_count)
                    return allowed

                with self.assertRaises(NotSent):
                    self.channel.ensure_chat_checked("case", "title", CREATE, ready=ready)
                with self.assertRaises(NotSent):
                    self.channel.send_owner_checked(CHAT, "notice", SEND, ready=ready)
                self.assertEqual(seen, [1, 5])
                self.assertEqual(self.run_cli.call_count, 5)

    def test_failed_final_read_blocks_send_but_not_already_submitted_create(self):
        timeout = subprocess.TimeoutExpired("private", 1)
        self.run_cli.side_effect = [*verified()[:-1], timeout]
        with self.assertRaises(NotSent):
            self.channel.send_owner(CHAT, "notice", SEND)
        self.run_cli.side_effect = [raw(IDENTITY), reply({"chat_id": CHAT}), *verified()[:-1], timeout]
        with self.assertRaises(FeishuError) as failure:
            self.channel.ensure_chat("local-case", "title", CREATE)
        self.assertNotIsInstance(failure.exception, NotSent)

    def test_message_body_goes_to_stdin_with_own_id(self):
        self.run_cli.side_effect = [*verified(), reply(MESSAGE)]
        text = '单独通知 "可核对"。\n@file --as user $(untrusted)'
        self.assertEqual(self.channel.send_owner(CHAT, text, SEND), "om_done")
        calls = self.run_cli.call_args_list
        self.assertEqual(len(calls), 5)
        self.assertIn("+chat-members-list", calls[2].args[0])
        self.assertIn(f"/open-apis/im/v1/chats/{CHAT}/members/is_in_chat", calls[3].args[0])
        argv = calls[-1].args[0]
        self.assertNotIn(text, str(argv))
        self.assertEqual(argv[1:4], ["api", "POST", "/open-apis/im/v1/messages"])
        self.assertEqual(json.loads(argv[argv.index("--params") + 1]), {"receive_id_type": "chat_id"})
        body = json.loads(calls[-1].kwargs["input"])
        self.assertEqual(body["uuid"], SEND)
        self.assertEqual(body["receive_id"], CHAT)
        self.assertEqual(body["msg_type"], "text")
        self.assertEqual(json.loads(body["content"]), {"text": text})

    def test_uncertain_send_never_retried_or_logged(self):
        sensitive = "PRIVATE-RESPONSE"
        for result in [
            subprocess.TimeoutExpired(sensitive, 15), OSError(sensitive),
            subprocess.CompletedProcess([], 10, b"", sensitive.encode()),
            subprocess.CompletedProcess([], 0, sensitive.encode(), b""),
            raw({"identity": "user", "ok": True, "data": MESSAGE}),
            raw({"identity": "bot", "ok": False, "data": MESSAGE}),
            raw({"code": 0, "data": MESSAGE}),
            reply(dict(MESSAGE, chat_id="oc_wrong")), reply(dict(MESSAGE, message_id="bad")),
            reply(dict(MESSAGE, sender={"id": "cli_wrong", "sender_type": "app", "id_type": "app_id"})),
            reply(dict(MESSAGE, sender=None)),
        ]:
            self.run_cli.reset_mock()
            self.run_cli.side_effect = [*verified(), result]
            with self.assertRaises(FeishuError) as failure:
                self.channel.send_owner(CHAT, "notice", SEND)
            self.assertNotIn(sensitive, str(failure.exception))
            self.assertNotIsInstance(failure.exception, NotSent)
            self.assertEqual(self.run_cli.call_count, 5)
