"""Offline Chat Automation adapter for synthetic Bot API updates.

The local test harness supplies both the connection snapshot and the updates.
Output is kept as local previews. This module has no network transport.
"""

from dataclasses import dataclass
import time
from typing import Callable

from bridge import Bridge, Message, render


MAX_MESSAGE_AGE = 120


def _positive_int(value):
    return type(value) is int and value > 0


@dataclass(frozen=True)
class DirectBusinessMessage:
    connection_id: str
    chat_id: int
    operator_id: int
    message_id: int
    update_id: int
    text: str | None


class DirectMessageError(ValueError):
    pass


def require_direct_business_message(update, *, not_before: int | None = None,
                                    now: int | None = None) -> DirectBusinessMessage:
    """Validate the sender and delivery scope, then extract the visible message text."""
    if not isinstance(update, dict) or set(update) != {"update_id", "business_message"}:
        raise DirectMessageError("Unexpected Telegram update type")
    if not _positive_int(update["update_id"]):
        raise DirectMessageError("Invalid update identifier")
    message = update["business_message"]
    if not isinstance(message, dict):
        raise DirectMessageError("Invalid business message")
    sender = message.get("from")
    chat = message.get("chat")
    connection_id = message.get("business_connection_id")
    if (not isinstance(connection_id, str) or not connection_id
            or not isinstance(sender, dict) or not _positive_int(sender.get("id"))
            or sender.get("is_bot") is not False
            or not isinstance(chat, dict) or not _positive_int(chat.get("id"))
            or chat.get("type") != "private" or message.get("sender_business_bot") is not None
            or message.get("sender_chat") is not None or message.get("is_from_offline") is True):
        raise DirectMessageError("Message is not from a direct human private chat")
    date = message.get("date")
    message_id = message.get("message_id")
    text = message.get("text")
    if not _positive_int(date) or not _positive_int(message_id):
        raise DirectMessageError("Invalid message timestamp or identifier")
    if message.get("edit_date") is not None:
        raise DirectMessageError("Message was edited")
    if now is not None and not_before is not None:
        if not not_before < date <= now or now - date > MAX_MESSAGE_AGE:
            raise DirectMessageError("Message timestamp is outside the freshness window")
    if text is not None and (not isinstance(text, str) or not 0 < len(text) <= 4096):
        raise DirectMessageError("Invalid message text")
    return DirectBusinessMessage(connection_id, chat["id"], sender["id"], message_id, update["update_id"], text)


def direct_business_message(update, *, not_before: int | None = None,
                            now: int | None = None) -> DirectBusinessMessage | None:
    try:
        return require_direct_business_message(update, not_before=not_before, now=now)
    except DirectMessageError:
        return None


# Keep the text-only adapter entry point for callers that require a text prompt.
DirectBusinessText = DirectBusinessMessage
DirectTextError = DirectMessageError


def require_direct_business_text(update, *, not_before: int | None = None,
                                 now: int | None = None) -> DirectBusinessMessage:
    message = require_direct_business_message(update, not_before=not_before, now=now)
    if message.text is None:
        raise DirectMessageError("Message has no text")
    return message


def direct_business_text(update, *, not_before: int | None = None,
                         now: int | None = None) -> DirectBusinessMessage | None:
    try:
        return require_direct_business_text(update, not_before=not_before, now=now)
    except DirectMessageError:
        return None


@dataclass(frozen=True)
class ChatScope:
    connection_id: str
    account_id: int
    chat_id: int
    operator_id: int

    def __post_init__(self):
        if (not isinstance(self.connection_id, str) or not self.connection_id
                or not all(_positive_int(value) for value in (self.account_id, self.chat_id, self.operator_id))
                or self.account_id == self.operator_id):
            raise ValueError("Invalid synthetic chat scope")

    @property
    def bridge_chat_id(self):
        return f"business:{self.connection_id}:{self.chat_id}"


class ChatAutomationMock:
    def __init__(self, scope: ChatScope, *, clock: Callable[[], float] = time.time):
        self.scope = scope
        self.clock = clock
        self.previews: list[str] = []
        self._state = "new"
        self._authorized_at = 0
        self._valid_until = 0

    def authorize(self, connection: dict, *, account_consent: bool, operator_consent: bool,
                  valid_until: int):
        """Explicit local action in the test harness; no chat command can call it."""
        now = int(self.clock())
        if (self._state != "new" or account_consent is not True or operator_consent is not True
                or not _positive_int(valid_until) or valid_until <= now
                or not self._matches_connection(connection, now)):
            raise ValueError("Synthetic authorization requirements not met")
        self._authorized_at = now
        self._valid_until = valid_until
        self._state = "active"

    def _matches_connection(self, connection, now):
        if not isinstance(connection, dict):
            return False
        user = connection.get("user")
        rights = connection.get("rights")
        date = connection.get("date")
        return (connection.get("id") == self.scope.connection_id
                and connection.get("is_enabled") is True
                and isinstance(user, dict) and _positive_int(user.get("id"))
                and user["id"] == self.scope.account_id and user.get("is_bot") is False
                and _positive_int(date) and date <= now
                and isinstance(rights, dict) and rights.get("can_reply") is True
                and all(value is False for key, value in rights.items() if key != "can_reply"))

    def _bind(self, bridge: Bridge):
        if (bridge.adapter is not self or bridge.chat_id != self.scope.bridge_chat_id
                or bridge.operator_id != str(self.scope.operator_id)):
            raise ValueError("Bridge does not match the selected synthetic chat")

    def send(self, text: str):
        """Keep a bounded-text local preview while consent is valid."""
        if self._allowed():
            self.previews.append(render(text))

    def _allowed(self):
        return self._state == "active" and self.clock() < self._valid_until

    async def revoke(self, bridge: Bridge):
        """Local revocation discards previews and stops the associated session."""
        self._bind(bridge)
        self._state = "revoked"
        self.previews.clear()
        await bridge.close()

    async def receive(self, update: dict, bridge: Bridge):
        """Handle an update from the offline fixture source."""
        self._bind(bridge)
        if self._state != "active":
            return
        if self.clock() >= self._valid_until:
            await self.revoke(bridge)
            return
        if not isinstance(update, dict):
            return
        if "business_connection" in update or "deleted_business_messages" in update:
            # A change in the one simulated connection or removal of content
            # requires a fresh local session and authorization.
            await self.revoke(bridge)
            return
        message = self._normalize(update)
        if message is not None:
            await bridge.receive(message, allowed=self._allowed)

    def _normalize(self, update):
        candidate = direct_business_text(update, not_before=self._authorized_at, now=int(self.clock()))
        if (candidate is None or candidate.connection_id != self.scope.connection_id
                or candidate.operator_id != self.scope.operator_id or candidate.chat_id != self.scope.chat_id):
            return None
        return Message(self.scope.bridge_chat_id, str(self.scope.operator_id), str(candidate.message_id),
                       candidate.text, direct=True)
