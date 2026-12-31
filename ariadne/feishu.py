"""Opt-in Feishu transport for one human owner and the configured bot."""

from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
import re
import subprocess

from .hooks import NotSent


class FeishuError(RuntimeError):
    """Stop here. A failed call does not prove a remote write did not happen."""


class FeishuNotSent(FeishuError, NotSent):
    """The currently requested write was never handed to the CLI."""


def _id(value: object, prefix: str) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(prefix + r"_[A-Za-z0-9_-]{1,128}", value))


def _request(value: str) -> None:
    if isinstance(value, str) and re.fullmatch(
        r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}", value
    ):
        return
    raise FeishuNotSent("操作编号须为标准小写 UUIDv4。")


def _native_cli(path: str | None) -> Path:
    # Never run an npm .cmd/.ps1 shim, including on Windows with shell=False.
    name = "lark-cli.exe" if os.name == "nt" else "lark-cli"
    if path is not None:
        candidates = [Path(path)]
    else:
        candidates = []
        for item in os.get_exec_path():
            folder = Path(item)
            if not folder.is_absolute() or folder == Path.cwd():
                continue
            candidates.extend((folder / name, folder / "node_modules/@larksuite/cli/bin" / name))
    for candidate in candidates:
        if candidate.is_absolute() and candidate.name == name and candidate.is_file():
            actual = candidate.resolve()
            if actual.name == name and os.access(actual, os.X_OK):
                return actual
    raise FeishuError("未找到可用的原生 lark-cli，请核实安装路径。")


def _environment() -> dict[str, str]:
    # Use a locally configured CLI profile, never pass the parent's unrelated tokens.
    keys = {
        "USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT", "WINDIR",
        "TEMP", "TMP", "TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "LANG", "LC_ALL",
        "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "PYTHONDONTWRITEBYTECODE",
    }
    env = {key: value for key, value in os.environ.items() if key.upper() in keys}
    env.update(LARKSUITE_CLI_NO_UPDATE_NOTIFIER="1", LARKSUITE_CLI_NO_SKILLS_NOTIFIER="1")
    return env


def _json(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _one(value: object) -> bool:
    # Group info uses strings, the member list uses numbers. True is not a count.
    return (type(value) is int and value == 1) or value == "1"


class Feishu:
    """No logins or network access on construction. Callers own the case ledger."""

    def __init__(
        self, owner_open_id: str, *, profile: str, enabled: bool = False,
        app_id: str | None = None, executable: str | None = None, timeout: float = 15.0,
    ) -> None:
        if not _id(owner_open_id, "ou") or (app_id is not None and not _id(app_id, "cli")):
            raise FeishuError("应配置本应用下的本人 Open ID 和有效的应用标识。")
        if not isinstance(profile, str) or not re.fullmatch(r"[\w][\w.-]{0,127}", profile):
            raise FeishuError("必须指定有效的飞书配置名。")
        if type(enabled) is not bool or type(timeout) not in (int, float) or not 0 < timeout <= 120:
            raise FeishuError("飞书开关或单次命令超时设置无效。")
        self.owner_open_id = owner_open_id
        self.profile = profile
        self.app_id = app_id
        self.enabled = enabled
        self.timeout = timeout
        self._executable = executable

    def _call(
        self, *args: str, body: dict | None = None,
        ready: Callable[[], bool] | None = None,
    ) -> dict:
        if self.enabled is not True:
            raise FeishuError("飞书通道未启用。")
        try:
            binary = _native_cli(self._executable)
            argv = [str(binary), *args, "--profile", self.profile, "--as", "bot"]
            if args != ("whoami",):
                argv.extend(("--format", "json"))
            payload = b""
            if body is not None:
                argv.extend(("--data", "-"))
                payload = _json(body).encode("utf-8")
                if len(payload) > 140_000:
                    raise FeishuNotSent("消息过长，未提交。")
                # Recheck the local project after the remote checks, before this write.
                try:
                    allowed = ready is not None and ready() is True
                except Exception:
                    raise FeishuNotSent("无法复核本地授权，未提交。") from None
                if not allowed:
                    raise FeishuNotSent("本地授权或事项状态已变化，未提交。")
            process = subprocess.run(
                argv, input=payload, capture_output=True, check=False, shell=False,
                timeout=self.timeout, env=_environment(),
            )
            if process.returncode != 0:
                raise FeishuError("飞书命令未正常完成，请先核对结果，不自动重试。")
            envelope = json.loads(process.stdout)
        except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
            # Neither stderr, command arguments nor exception text is safe to publish.
            raise FeishuError("飞书调用中断或返回内容无法解析，请先核对结果。") from None
        # whoami in CLI 1.0.85 emits a bare diagnostic, not the API envelope.
        if args == ("whoami",):
            if (
                isinstance(envelope, dict) and envelope.get("identity") == "bot"
                and envelope.get("brand") == "feishu" and envelope.get("available") is True
                and envelope.get("profile") == self.profile and _id(envelope.get("appId"), "cli")
                and (self.app_id is None or envelope["appId"] == self.app_id)
                and "onBehalfOf" not in envelope
            ):
                return envelope
            raise FeishuError("配置名、应用标识或飞书机器人身份不符。")
        if not (
            isinstance(envelope, dict) and envelope.get("ok") is True
            and envelope.get("identity") == "bot" and isinstance(envelope.get("data"), dict)
        ):
            raise FeishuError("无法确认飞书机器人身份或操作结果。")
        return envelope["data"]

    def ensure_chat(self, case_id: str, title: str, request_id: str) -> str:
        """The caller supplies a persisted create-operation ID, never the send ID."""
        return self.ensure_chat_checked(case_id, title, request_id, ready=lambda: True)

    def ensure_chat_checked(
        self, case_id: str, title: str, request_id: str, *, ready: Callable[[], bool],
    ) -> str:
        _request(request_id)
        if not isinstance(case_id, str) or not case_id.strip():
            raise FeishuNotSent("缺少本地事项编号。")
        try:
            self._call("whoami")
        except FeishuError:
            raise FeishuNotSent("未能确认机器人身份，未提交建群请求。") from None
        # Neither the local case ID nor its title belongs in invitations/notifications.
        name = "Ariadne · " + request_id[:8]
        result = self._call(
            "im", "chats", "create", "--user-id-type", "open_id", "--uuid", request_id,
            ready=ready,
            body={
                "name": name, "owner_id": self.owner_open_id,
                "user_id_list": [self.owner_open_id], "chat_mode": "group",
                "chat_type": "private", "external": False,
                "membership_approval": "approval_required", "edit_permission": "only_owner",
            },
        )
        chat_id = result.get("chat_id")
        if not _id(chat_id, "oc") or result.get("name", name) != name:
            raise FeishuError("未获得可信的建群回执，可能已建群，请先核对。")
        if not self.verify_chat(chat_id):
            raise FeishuError("群可能已建立，但未通过私密性核验。请先核对，勿重建。")
        return chat_id

    def _checked_app(self, chat_id: str) -> str | None:
        if not _id(chat_id, "oc"):
            return None
        expected_app = self._call("whoami")["appId"]
        info = self._call("im", "chats", "get", "--chat-id", chat_id, "--user-id-type", "open_id")
        if not (
            info.get("chat_id", chat_id) == chat_id
            and info.get("chat_mode") == "group" and info.get("chat_type") == "private"
            and info.get("external") is False and info.get("chat_status") == "normal"
            and info.get("owner_id_type") == "open_id" and info.get("owner_id") == self.owner_open_id
            and info.get("membership_approval") == "approval_required"
            and _one(info.get("user_count")) and _one(info.get("bot_count"))
        ):
            return None

        # The older /members endpoint filters out bots. Do not infer privacy from it.
        members = self._call("im", "+chat-members-list", "--chat-id", chat_id,
                             "--member-id-type", "open_id")
        users, bots = members.get("users"), members.get("bots")
        if not (
            members.get("chat_id") == chat_id and members.get("has_more") is False
            and members.get("page_token") in (None, "") and members.get("truncations") == []
            and _one(members.get("user_total")) and _one(members.get("bot_total"))
            and isinstance(users, list) and len(users) == 1 and isinstance(users[0], dict)
            and users[0].get("member_id") == self.owner_open_id
            and isinstance(bots, list) and len(bots) == 1 and isinstance(bots[0], dict)
        ):
            return None
        app = bots[0].get("app_id")
        if app != expected_app:
            return None
        # A singleton bot roster is not enough. Prove this profile's bot belongs to it.
        check = self._call("api", "GET", f"/open-apis/im/v1/chats/{chat_id}/members/is_in_chat")
        return app if check.get("is_in_chat") is True else None

    def verify_chat(self, chat_id: str) -> bool:
        """False for a failed privacy check. Transport uncertainty raises FeishuError."""
        return self._checked_app(chat_id) is not None

    def send_owner(self, chat_id: str, text: str, request_id: str) -> str:
        """Send approved plain text to the rechecked owner group. Never auto-retry."""
        return self.send_owner_checked(chat_id, text, request_id, ready=lambda: True)

    def send_owner_checked(
        self, chat_id: str, text: str, request_id: str, *, ready: Callable[[], bool],
    ) -> str:
        _request(request_id)
        if not isinstance(text, str) or not text.strip() or "\0" in text:
            raise FeishuNotSent("通知正文为空或无效。")
        try:
            app = self._checked_app(chat_id)
        except FeishuError:
            raise FeishuNotSent("无法完成发送前的机器人及群核验，未发送。") from None
        if app is None:
            raise FeishuNotSent("群身份、成员或私密性未通过核验，未发送。")
        result = self._call(
            "api", "POST", "/open-apis/im/v1/messages", "--params", '{"receive_id_type":"chat_id"}',
            ready=ready,
            body={
                "receive_id": chat_id, "msg_type": "text", "content": _json({"text": text}),
                "uuid": request_id,
            },
        )
        sender, message_id = result.get("sender"), result.get("message_id")
        if not (
            _id(message_id, "om") and result.get("chat_id") == chat_id
            and isinstance(sender, dict) and sender.get("sender_type") == "app"
            and sender.get("id_type") == "app_id" and sender.get("id") == app
        ):
            raise FeishuError("发送回执不完整或与目标不符，可能已送达，请先核对。")
        return message_id
