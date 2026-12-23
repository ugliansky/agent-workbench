"""Telegram metadata and optional fixed Codex round-trip check."""

import argparse
import asyncio
from dataclasses import dataclass
import getpass
import http.client
import json
import re
import secrets
import sys
from pathlib import Path
import tempfile
import time
import urllib.error
import urllib.request
import warnings


_FIXED_REPLY = "CODEX BRIDGE OK"


class BotCheckError(RuntimeError):
    pass


class TelegramRequestError(BotCheckError):
    def __init__(self, message, *, retryable=False):
        super().__init__(message)
        self.retryable = retryable


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request(token: str, method: str, params=None):
    if method == "sendMessage":
        if (not isinstance(params, dict)
                or set(params) != {"business_connection_id", "chat_id", "text"}
                or params["text"] != _FIXED_REPLY
                or not isinstance(params["business_connection_id"], str)
                or type(params["chat_id"]) is not int or params["chat_id"] <= 0):
            raise BotCheckError("Only the fixed private test reply is supported")
    elif method not in {"getMe", "getUpdates", "getBusinessConnection", "getWebhookInfo"}:
        raise BotCheckError("Unsupported metadata request")
    return _post(token, method, params)


def _post(token: str, method: str, params=None):
    """Private HTTP routine shared by the explicitly reviewed local clients."""
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise BotCheckError("Invalid bot token format")
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}", method="POST",
        data=json.dumps(params).encode() if params is not None else None,
        headers={"Content-Type": "application/json"} if params is not None else {},
    )
    try:
        opener = urllib.request.build_opener(NoRedirect())
        with opener.open(request, timeout=15) as response:
            limit = 1048576 if method == "getUpdates" else 65536
            data = response.read(limit + 1)
        if len(data) > limit:
            raise BotCheckError("Unexpected Telegram response size")
        result = json.loads(data)
    except urllib.error.HTTPError as error:
        # The URL and response body may include private data. Report only the status.
        raise TelegramRequestError(f"Telegram {method} failed (HTTP {error.code})",
                                   retryable=error.code == 429 or 500 <= error.code < 600) from None
    except (OSError, http.client.HTTPException):
        raise TelegramRequestError(f"Telegram {method} network request failed", retryable=True) from None
    except ValueError:
        raise BotCheckError(f"Telegram {method} returned invalid JSON") from None
    if not isinstance(result, dict):
        raise BotCheckError(f"Telegram {method} returned an invalid response")
    if result.get("ok") is not True:
        code = result.get("error_code")
        if type(code) is int and 400 <= code < 600:
            raise TelegramRequestError(f"Telegram {method} failed (API {code})", retryable=code == 429 or code >= 500)
        raise BotCheckError(f"Telegram {method} was rejected")
    return result.get("result")


def _read_metadata(token, method, params=None):
    """Retry only idempotent metadata reads after temporary failures."""
    if method not in {"getMe", "getBusinessConnection", "getWebhookInfo"}:
        raise BotCheckError("Unsupported metadata read")
    for attempt in range(3):
        try:
            return _request(token, method, params) if params is not None else _request(token, method)
        except TelegramRequestError as error:
            if not error.retryable or attempt == 2:
                raise
            time.sleep(attempt + 1)


def _bot_metadata(token: str):
    bot = _read_metadata(token, "getMe")
    if (not isinstance(bot, dict) or bot.get("is_bot") is not True
            or not isinstance(bot.get("username"), str)
            or not re.fullmatch(r"[A-Za-z0-9_]+", bot["username"])):
        raise BotCheckError("Unexpected bot identity response")
    return bot


def check_bot(token: str) -> tuple[str, bool]:
    bot = _bot_metadata(token)
    return bot["username"], bot.get("can_connect_to_business") is True


def check_bot_identity(token: str) -> tuple[int, str, bool]:
    bot = _bot_metadata(token)
    if type(bot.get("id")) is not int or bot["id"] <= 0:
        raise BotCheckError("Invalid bot identifier")
    return bot["id"], bot["username"], bot.get("can_connect_to_business") is True


@dataclass(frozen=True)
class ConnectionStatus:
    active: bool
    can_reply: bool
    extra_rights: tuple[str, ...]


@dataclass(frozen=True)
class ProbeResult:
    connection_id: str
    chat_id: int
    status: ConnectionStatus


def check_connection(token: str) -> ConnectionStatus:
    # One short poll on the freshly dedicated bot. No offset means the check
    # does not acknowledge queued updates. Ignore all non-connection payloads.
    updates = _request(token, "getUpdates", {"allowed_updates": ["business_connection"], "timeout": 0})
    if not isinstance(updates, list):
        raise BotCheckError("Unexpected Telegram update response")
    connections = []
    for update in updates:
        if not isinstance(update, dict) or "business_connection" not in update:
            continue
        connection = update["business_connection"]
        if not isinstance(connection, dict):
            raise BotCheckError("Invalid connection notification")
        owner = connection.get("user")
        connection_id = connection.get("id")
        update_id = update.get("update_id")
        if (not isinstance(owner, dict) or type(owner.get("id")) is not int
                or not isinstance(connection_id, str) or not connection_id
                or type(update_id) is not int):
            raise BotCheckError("Invalid connection notification")
        connections.append((update_id, owner["id"], connection_id))
    if not connections:
        raise BotCheckError("No pending connection notification found")
    if len({owner_id for _, owner_id, _ in connections}) != 1:
        raise BotCheckError("Multiple account owners found in connection notifications")
    _, owner_id, connection_id = max(connections)
    return _connection_status(token, connection_id, expected_owner=owner_id)


def _connection_identity(token, connection_id, *, expected_owner=None, incoming_sender=None):
    connection = _read_metadata(token, "getBusinessConnection", {"business_connection_id": connection_id})
    if (not isinstance(connection, dict) or connection.get("id") != connection_id
            or not isinstance(connection.get("user"), dict) or type(connection["user"].get("id")) is not int
            or type(connection.get("is_enabled")) is not bool):
        raise BotCheckError("Connection metadata does not match the notification")
    owner_id = connection["user"]["id"]
    if ((expected_owner is not None and owner_id != expected_owner)
            or (incoming_sender is not None and owner_id == incoming_sender)):
        raise BotCheckError("Connection does not match the expected account or incoming sender")
    rights = connection.get("rights", {})
    if not isinstance(rights, dict):
        raise BotCheckError("Unexpected Telegram connection rights")
    extra_rights = tuple(sorted(
        key if isinstance(key, str) and re.fullmatch(r"can_[a-z_]+", key) else "unrecognized_permission"
        for key, value in rights.items()
        if key != "can_reply" and value is not False
    ))
    return owner_id, ConnectionStatus(
        active=connection["is_enabled"],
        can_reply=rights.get("can_reply") is True,
        extra_rights=extra_rights,
    )


def _connection_status(token, connection_id, *, expected_owner=None, incoming_sender=None):
    return _connection_identity(token, connection_id, expected_owner=expected_owner, incoming_sender=incoming_sender)[1]


def _probe_connection(token, updates, marker):
    if not isinstance(updates, list):
        raise BotCheckError("Unexpected Telegram update response")
    matches = []
    for update in updates:
        if not isinstance(update, dict):
            continue
        message = update.get("business_message")
        if not isinstance(message, dict) or message.get("text") != marker:
            continue
        sender = message.get("from")
        chat = message.get("chat")
        connection_id = message.get("business_connection_id")
        if (not isinstance(sender, dict) or type(sender.get("id")) is not int
                or sender.get("is_bot") is not False or not isinstance(chat, dict)
                or chat.get("type") != "private" or type(chat.get("id")) is not int
                or chat["id"] != sender["id"]
                or not isinstance(connection_id, str) or not connection_id
                or {"forward_origin", "reply_to_message", "external_reply", "quote", "edit_date",
                    "sender_business_bot", "sender_chat", "via_bot"} & message.keys()):
            raise BotCheckError("Test message did not match a direct private business message")
        matches.append((connection_id, sender["id"]))
    if not matches:
        return None
    if len(set(matches)) != 1:
        raise BotCheckError("The test message matched multiple chats or connections")
    connection_id, sender_id = matches[0]
    status = _connection_status(token, connection_id, incoming_sender=sender_id)
    return ProbeResult(connection_id, sender_id, status)


async def _run_local_codex():
    from app_server import AppServer
    from bridge import Bridge, Message, MockAdapter

    with tempfile.TemporaryDirectory(prefix="codex-round-trip-") as directory:
        async with AppServer(Path(directory)) as server:
            adapter = MockAdapter()
            bridge = Bridge(server, adapter, chat_id="local-test", operator_id="operator")
            await bridge.open()
            try:
                await bridge.receive(Message(
                    "local-test", "operator", "1",
                    f"/prompt Without using tools, reply with the exact text {_FIXED_REPLY}.", direct=True,
                ))
                await bridge.wait_idle()
                if _FIXED_REPLY not in adapter.messages or "Turn completed." not in adapter.messages:
                    raise BotCheckError("Codex did not produce the expected fixed response")
            finally:
                await bridge.close()


def _send_codex_test_reply(token, probe):
    if not probe.status.active or not probe.status.can_reply or probe.status.extra_rights:
        return
    try:
        asyncio.run(_run_local_codex())
    except (RuntimeError, OSError, TimeoutError):
        raise BotCheckError("Local Codex round-trip test failed") from None
    print(f"Verified local Codex response: {_FIXED_REPLY}")
    if input("Type SEND to send this fixed test reply to the same private chat: ") != "SEND":
        raise BotCheckError("Test reply was not confirmed")
    current = _connection_status(token, probe.connection_id, incoming_sender=probe.chat_id)
    if not current.active or not current.can_reply or current.extra_rights:
        raise BotCheckError("Connection permissions changed before sending")
    message = _request(token, "sendMessage", {
        "business_connection_id": probe.connection_id, "chat_id": probe.chat_id, "text": _FIXED_REPLY,
    })
    if (not isinstance(message, dict) or message.get("text") != _FIXED_REPLY
            or message.get("business_connection_id") != probe.connection_id
            or not isinstance(message.get("chat"), dict) or message["chat"].get("id") != probe.chat_id
            or type(message.get("message_id")) is not int or message["message_id"] <= 0):
        raise BotCheckError("Could not verify the sent test reply")
    print("Fixed Codex test reply sent and verified by Telegram.")


def check_test_message(token: str, *, codex_test=False) -> ConnectionStatus:
    info = _request(token, "getWebhookInfo")
    if not isinstance(info, dict) or not isinstance(info.get("url"), str):
        raise BotCheckError("Unexpected Telegram delivery configuration")
    if info["url"]:
        raise BotCheckError("A webhook is already configured for this bot")
    # Subscribe for a single, deliberate synthetic probe before asking the
    # operator to send it. Only the explicit round-trip mode starts Codex.
    params = {"allowed_updates": ["business_connection", "business_message"], "timeout": 0}
    try:
        _request(token, "getUpdates", params)
        marker = f"CODEX CONNECTION TEST {secrets.token_hex(4)}"
        print("Send this text from your main account to the agent's private profile chat:")
        print(marker, flush=True)
        input("Press Enter after sending the test message: ")
        for attempt in range(3):
            probe = _probe_connection(token, _request(token, "getUpdates", {**params, "timeout": 3}), marker)
            if probe is not None:
                if codex_test:
                    _send_codex_test_reply(token, probe)
                return probe.status
            if attempt < 2:
                time.sleep(1)
        raise BotCheckError("Test message was not received in the agent account's private chat")
    finally:
        try:
            _request(token, "getUpdates", {"allowed_updates": ["business_connection"], "timeout": 0})
        except BotCheckError:
            print("Could not restore the connection-only update filter.", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--connection", action="store_true", help="Check the dedicated bot's pending connection notification")
    mode.add_argument("--test-message", action="store_true", help="Check one deliberately sent synthetic message")
    mode.add_argument("--codex-test", action="store_true", help="Verify a fixed Codex reply after local confirmation")
    args = parser.parse_args()
    if not sys.stdin.isatty():
        print("Run this check in an interactive local terminal.", file=sys.stderr)
        return 1
    try:
        token = read_bot_token()
        username, supported = check_bot(token)
        print(f"Bot: @{username}")
        if not supported:
            print("Chat Automation capability: disabled. Check Secretary Mode in BotFather.")
            return 2
        print("Chat Automation capability: enabled.")
        if args.connection or args.test_message or args.codex_test:
            status = check_connection(token) if args.connection else check_test_message(token, codex_test=args.codex_test)
            print(f"Profile connection: {'active' if status.active else 'inactive'}.")
            print(f"Reply permission: {'enabled' if status.can_reply else 'disabled'}.")
            print(f"Additional permissions: {', '.join(status.extra_rights) or 'none'}.")
            if not status.active or not status.can_reply or status.extra_rights:
                return 2
    except BotCheckError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        return 130
    except getpass.GetPassWarning:
        print("Could not disable terminal echo for the token.", file=sys.stderr)
        return 1
    return 0


def read_bot_token():
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass("Telegram bot token: ").strip()


if __name__ == "__main__":
    raise SystemExit(main())
