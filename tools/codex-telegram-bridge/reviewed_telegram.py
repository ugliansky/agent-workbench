"""Locally supervised Telegram text exchanges with a scoped Codex thread."""

import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime
from dataclasses import replace
import getpass
import os
from pathlib import Path
import secrets
import select
import signal
import sys
import threading
import time

from app_server import AppServer, ProtocolError, DEVELOPMENT_NETWORK_HOSTS
from binding import BindingError, BindingStore, ChatBinding, SavedConversation
from bridge import ApprovalNotice, Bridge, Message, MockAdapter, render
from telegram_format import telegram_messages, telegram_text
from telegram_status import TelegramStatusPanel, status_text
from telegram_approval import (approval_keyboard, approval_text, answer_callback, find_approval_callback,
                               remove_approval_buttons)
from chat_automation import DirectBusinessMessage, DirectMessageError, direct_business_message, require_direct_business_message
from check_telegram_bot import (BotCheckError, TelegramRequestError, _connection_identity, _connection_status, _post, _request,
                                check_bot, check_bot_identity, read_bot_token)


_UPDATE_TYPES = ["business_connection", "business_message", "edited_business_message", "deleted_business_messages", "callback_query"]
_STOP_POLL_SECONDS = 1
_TYPING_DELAY_SECONDS = 1.5
_TYPING_INTERVAL_SECONDS = 3.5
_CONTROL_COMMANDS = {"/start", "/stop", "/status", "/quit", "/new"}
_UNSUPPORTED_MEDIA_REPLY = "Медиа пока не поддерживаются. Отправь текстовое сообщение."
_DIALOG_TEST_CASES = {
    "привет": "Привет!",
    "сколько будет 2 + 2?": "4",
    "как дела?": "Всё работает!",
}
_DIALOG_TEST_HELP = "Тест диалога. Попробуй: Привет; Сколько будет 2 + 2?; Как дела?"
_APPROVAL_MESSAGES = {
    ("file", "pending"): "Codex: требуется локальное согласование изменения файла. Просмотр изменений — в локальном терминале. /stop отменяет текущий ход.",
    ("file", "approved"): "Codex: изменение файла согласовано локально.",
    ("file", "cancelled"): "Codex: изменение файла отменено локально.",
    ("file", "resolved"): "Codex: запрос на согласование изменения файла закрыт.",
    ("file", "declined"): "Codex: запрос на изменение файла отклонён текущей политикой.",
    ("command", "pending"): "Codex ожидает согласования команды.",
    ("command", "session"): "Codex: разрешение запомнено для этой команды до конца сессии.",
    ("command", "session_reused"): "Codex: команда разрешена по твоему подтверждению для текущей сессии.",
    ("command", "approved"): "Codex: выполнение команды разрешено один раз.",
    ("command", "cancelled"): "Codex: выполнение команды отклонено.",
    ("command", "resolved"): "Codex: запрос на согласование команды закрыт.",
    ("command", "declined"): "Codex запросил согласование команды. Мост отклонил запрос на дополнительные разрешения.",
    ("permissions", "declined"): "Codex: запрошено расширение разрешений. Текущая политика его отклонила.",
}


class OperatorStopped(BotCheckError):
    def __init__(self, update_id, message_id=None):
        super().__init__("Telegram operator stopped the current turn.")
        self.update_id = update_id
        self.message_id = message_id


class OperatorFinished(BotCheckError):
    pass


class SessionExpired(BotCheckError):
    pass


class NewConversationRequested(BotCheckError):
    def __init__(self, request: DirectBusinessMessage):
        super().__init__("Telegram operator requested a new conversation.")
        self.request = request


class TurnInterrupted(BotCheckError):
    pass


class QueueFull(BotCheckError):
    pass


def _validate_prompt_text(prompt):
    if not prompt.strip() or len(prompt) > 4096:
        raise BotCheckError("Request is empty or oversized")


def _follow_up_text(text):
    if text.strip() == "/prompt":
        return ""
    command = text.lstrip()
    return command[8:] if command.startswith("/prompt ") else text


def find_request(updates, marker: str) -> DirectBusinessMessage | None:
    if not isinstance(updates, list) or len(updates) >= 100:
        raise BotCheckError("Telegram update queue is ambiguous or full")
    matches = set()
    for update in updates:
        if not isinstance(update, dict):
            continue
        raw = update.get("business_message")
        if not isinstance(raw, dict) or not isinstance(raw.get("text"), str):
            continue
        if not raw["text"].startswith(marker + " "):
            continue
        # A fresh unpredictable challenge and a monotonic local deadline establish
        # freshness independently of clock differences between Telegram and the host.
        try:
            candidate = require_direct_business_message(update)
        except DirectMessageError as error:
            raise BotCheckError(str(error)) from None
        if candidate.chat_id != candidate.operator_id:
            raise BotCheckError("Private chat identifier does not match the incoming sender")
        prompt = candidate.text[len(marker) + 1:]
        _validate_prompt_text(prompt)
        matches.add(candidate)
    if len(matches) > 1:
        raise BotCheckError("Multiple matching requests; start a fresh review")
    return next(iter(matches), None)


def find_bound_command(updates, anchor: DirectBusinessMessage | ChatBinding, after: int, command: str | None,
                       *, after_message_id=0, allow_multiple_prompts=False) -> DirectBusinessMessage | None:
    """Select text, a reserved control, or a message without text from the bound chat."""
    if not isinstance(updates, list) or len(updates) >= 100:
        raise BotCheckError("Telegram update queue is ambiguous or full")
    matches = set()
    for update in updates:
        if not isinstance(update, dict) or type(update.get("update_id")) is not int or update["update_id"] <= after:
            continue
        raw = update.get("business_message")
        if not isinstance(raw, dict) or raw.get("business_connection_id") != anchor.connection_id:
            continue
        chat, sender = raw.get("chat"), raw.get("from")
        if (not isinstance(chat, dict) or chat.get("id") != anchor.chat_id
                or not isinstance(sender, dict) or sender.get("id") != anchor.operator_id):
            continue
        if type(raw.get("message_id")) is int and raw["message_id"] <= after_message_id:
            continue
        text = raw.get("text")
        if command is None:
            if text is not None:
                continue
        elif not isinstance(text, str):
            continue
        else:
            stripped = text.strip()
            if command == "/prompt":
                if stripped in _CONTROL_COMMANDS or stripped.partition(" ")[0] in {"/approve", "/deny"}:
                    continue
            elif stripped != command or raw.get("forward_origin") is not None:
                continue
        try:
            candidate = require_direct_business_message(update)
        except DirectMessageError as error:
            raise BotCheckError(str(error)) from None
        if command == "/prompt":
            _validate_prompt_text(_follow_up_text(candidate.text))
        matches.add(candidate)
    if len(matches) > 1:
        if command is None or (command == "/prompt" and allow_multiple_prompts):
            return min(matches, key=lambda message: message.update_id)
        if command in _CONTROL_COMMANDS:
            return max(matches, key=lambda message: message.update_id)
        raise BotCheckError("Multiple matching prompts; finish this session and start a fresh review")
    return next(iter(matches), None)


def _request_updates(token, params, *, attempts=3, deadline=None):
    # Repeating the same getUpdates request is safe. A sendMessage request may
    # already have succeeded despite a transport failure and must not be retried.
    for attempt in range(attempts):
        if deadline is not None:
            _check_deadline(deadline)
        try:
            return _request(token, "getUpdates", params)
        except TelegramRequestError as error:
            if not error.retryable or attempt == attempts - 1:
                raise
            delay = 2 ** attempt
            if deadline is not None:
                delay = min(delay, max(0, deadline - time.monotonic()))
            time.sleep(delay)


def _poll(token, timeout=0, *, offset=None, deadline=None):
    params = {"allowed_updates": _UPDATE_TYPES, "timeout": timeout}
    if offset is not None:
        params.update(offset=offset, limit=20)
    return _request_updates(token, params, attempts=5 if offset is not None else 3, deadline=deadline)


class SessionInbox:
    """Bounded, in-memory delivery queue within the locally authorized chat."""

    def __init__(self, binding, after, deadline=None):
        self.binding = binding
        self.status_message_id = binding.status_message_id
        self.approval_message_ids = set()
        self.active_approval = None
        self.deadline = deadline
        self.after = after
        self.latest = after
        self.pending = {}

    def poll(self, token, timeout=0):
        updates = _poll(token, timeout=0 if self.pending else timeout, offset=self.latest + 1, deadline=self.deadline)
        if not isinstance(updates, list) or len(updates) >= 100:
            raise BotCheckError("Telegram update queue is ambiguous or full")
        if any(not isinstance(update, dict) or type(update.get("update_id")) is not int for update in updates):
            raise BotCheckError("Invalid Telegram update identifier")
        events = []
        for update in sorted(updates, key=lambda item: item["update_id"]):
            identifier = update["update_id"]
            if identifier in self.pending and self.pending[identifier] != update:
                raise BotCheckError("A queued Telegram message changed")
            if identifier <= self.latest:
                continue
            self.latest = identifier
            query = update.get("callback_query")
            if isinstance(query, dict):
                if (self.active_approval is not None and
                        find_approval_callback([update], self.binding, *self.active_approval) is not None):
                    self.pending[identifier] = update
                elif isinstance(query.get("id"), str) and isinstance(query.get("data"), str) and query["data"].startswith("cx:"):
                    answer_callback(token, query["id"], "Этот запрос уже закрыт или недоступен.", _post)
                continue
            edited = update.get("edited_business_message")
            if (isinstance(edited, dict)
                    and (edited.get("message_id") == self.status_message_id
                         or edited.get("message_id") in self.approval_message_ids)
                    and set(update) == {"update_id", "edited_business_message"}
                    and edited.get("business_connection_id") == self.binding.connection_id
                    and edited.get("message_id") == self.status_message_id
                    and isinstance(edited.get("chat"), dict) and edited["chat"].get("id") == self.binding.chat_id
                    and isinstance(edited.get("from"), dict) and edited["from"].get("id") == self.binding.account_id
                    and isinstance(edited.get("sender_business_bot"), dict)
                    and edited["sender_business_bot"].get("id") == self.binding.bot_id):
                # Our status card is the only message this bridge edits.
                continue
            raw = update.get("business_message")
            if (self.status_message_id is not None and isinstance(raw, dict)
                    and set(update) == {"update_id", "business_message"}
                    and raw.get("business_connection_id") == self.binding.connection_id
                    and isinstance(raw.get("chat"), dict) and raw["chat"].get("id") == self.binding.chat_id
                    and raw.get("text") is None and isinstance(raw.get("pinned_message"), dict)
                    and raw["pinned_message"].get("message_id") == self.status_message_id):
                continue
            if (isinstance(raw, dict) and raw.get("business_connection_id") == self.binding.connection_id
                    and isinstance(raw.get("chat"), dict) and raw["chat"].get("id") == self.binding.chat_id
                    and isinstance(raw.get("from"), dict) and raw["from"].get("id") == self.binding.operator_id
                    and type(raw.get("message_id")) is int and raw["message_id"] > self.binding.last_message_id):
                self.pending[identifier] = update
            else:
                events.append(update)
        if len(self.pending) > 50:
            raise QueueFull("Session message queue is full (50 messages)")
        return [*self.pending.values(), *events]

    def consume(self, request):
        self.pending.pop(request.update_id, None)

    def clear(self):
        self.pending.clear()

    def discard_decisions(self):
        for identifier, update in list(self.pending.items()):
            if "callback_query" in update:
                del self.pending[identifier]
                continue
            text = update["business_message"].get("text")
            if isinstance(text, str) and text.strip().partition(" ")[0] in {"/approve", "/deny"}:
                del self.pending[identifier]



def _discard_pending_updates(token, binding=None):
    """Disregard the dedicated bot's old delivery queue before arming a session."""
    params = {"allowed_updates": _UPDATE_TYPES, "timeout": 0}
    latest = 0
    last_message_id = binding.last_message_id if binding is not None else 0
    for _ in range(8):
        updates = _request_updates(token, params)
        if not isinstance(updates, list):
            raise BotCheckError("Unexpected Telegram update queue")
        if not updates:
            return latest, last_message_id
        if any(not isinstance(update, dict) or type(update.get("update_id")) is not int for update in updates):
            raise BotCheckError("Unexpected update identifier in the old queue")
        highest = max(update["update_id"] for update in updates)
        if highest <= latest:
            raise BotCheckError("Could not establish a fresh Telegram queue boundary")
        latest = highest
        if binding is not None:
            for update in updates:
                raw = update.get("business_message")
                if (isinstance(raw, dict) and raw.get("business_connection_id") == binding.connection_id
                        and isinstance(raw.get("chat"), dict) and raw["chat"].get("id") == binding.chat_id
                        and isinstance(raw.get("from"), dict) and raw["from"].get("id") == binding.operator_id
                        and type(raw.get("message_id")) is int):
                    last_message_id = max(last_message_id, raw["message_id"])
        params["offset"] = latest + 1
    raise BotCheckError("Too many pending updates; restart the dedicated chat review")


def find_pair_message(updates, marker, after):
    if not isinstance(updates, list) or len(updates) >= 100:
        raise BotCheckError("Telegram update queue is ambiguous or full")
    matches = set()
    for update in updates:
        if not isinstance(update, dict) or type(update.get("update_id")) is not int or update["update_id"] <= after:
            continue
        raw = update.get("business_message")
        if not isinstance(raw, dict) or raw.get("text") != marker:
            continue
        try:
            message = require_direct_business_message(update)
        except DirectMessageError as error:
            raise BotCheckError(str(error)) from None
        if message.chat_id != message.operator_id:
            raise BotCheckError("Pairing message is outside the private operator chat")
        matches.add(message)
    if len(matches) > 1:
        raise BotCheckError("Multiple pairing messages; start pairing again")
    return next(iter(matches), None)


def _verify_binding(token, binding: ChatBinding, bot_id: int):
    if binding.bot_id != bot_id:
        raise BotCheckError("A different bot was selected; use --pair to authorize it locally")
    try:
        _, status = _connection_identity(token, binding.connection_id, expected_owner=binding.account_id,
                                         incoming_sender=binding.operator_id)
    except TelegramRequestError:
        raise
    except BotCheckError:
        raise BotCheckError("Saved connection no longer verifies; use --pair after reconnecting locally") from None
    if not status.active or not status.can_reply or status.extra_rights:
        raise BotCheckError("Saved connection is inactive or its permissions changed")


def _pair_chat(token, store, bot_id, deadline, after):
    marker = f"CODEX PAIR {secrets.token_hex(8)}"
    print("One-time pairing: send this exact text from your main account to the agent's private chat:")
    print(marker, flush=True)
    input("Press Enter after sending the pairing code: ")
    candidate = None
    for attempt in range(3):
        _check_deadline(deadline)
        updates = _poll(token, timeout=3)
        candidate = find_pair_message(updates, marker, after)
        if candidate is not None:
            _verify_updates(updates, candidate)
            break
        if attempt < 2:
            time.sleep(1)
    if candidate is None:
        raise BotCheckError("No matching private pairing message received")
    owner, status = _connection_identity(token, candidate.connection_id, incoming_sender=candidate.operator_id)
    if not status.active or not status.can_reply or status.extra_rights:
        raise BotCheckError("Pairing requires an active reply-only connection")
    binding = ChatBinding(bot_id, owner, candidate.connection_id, candidate.chat_id, candidate.operator_id,
                          candidate.message_id)
    if input("Verified private chat. Type PAIR to save this encrypted local binding: ") != "PAIR":
        raise BotCheckError("Pairing cancelled")
    _verify_current(token, candidate, deadline)
    _verify_binding(token, binding, bot_id)
    store.save(binding)
    print("Chat binding saved.")
    return binding, candidate.update_id


def _check_deadline(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise SessionExpired("Session time limit reached. Restart locally to continue.")


def _verify_updates(updates, request: DirectBusinessMessage, *, anchor=None):
    change_after = request.update_id if anchor is None else anchor.update_id
    if not isinstance(updates, list) or len(updates) >= 100:
        raise BotCheckError("Cannot verify the current connection and request")
    for update in updates:
        if not isinstance(update, dict) or type(update.get("update_id")) is not int:
            continue
        if update["update_id"] == request.update_id:
            if direct_business_message(update) != request:
                raise BotCheckError("The original request's metadata or content changed")
        if update["update_id"] <= change_after:
            continue
        if "business_connection" in update or any(
            name in update and (not isinstance(update[name], dict)
                                or update[name].get("business_connection_id") == request.connection_id)
            for name in ("edited_business_message", "deleted_business_messages")
        ):
            raise BotCheckError("Connection or message changed during local review")


def _verify_current(token, request: DirectBusinessMessage, deadline, *, anchor=None, binding=None, inbox=None):
    _check_deadline(deadline)
    updates = inbox.poll(token) if inbox is not None else _poll(token)
    _verify_updates(updates, request, anchor=anchor)
    if find_bound_command(updates, request, request.update_id, "/quit") is not None:
        raise OperatorFinished("Telegram operator closed the session.")
    if inbox is not None:
        new = find_bound_command(updates, request, request.update_id, "/new")
        if new is not None:
            raise NewConversationRequested(new)
    stop = find_bound_command(updates, request, request.update_id, "/stop")
    if stop is not None:
        raise OperatorStopped(stop.update_id, stop.message_id)
    # The request is already captured and reviewed locally. Re-delivery of its
    # update is not a condition for validity; the active connection and any
    # observed changes are checked separately before processing and sending.
    owner = {"expected_owner": binding.account_id} if binding is not None else {}
    status = _connection_status(token, request.connection_id, incoming_sender=request.operator_id, **owner)
    if not status.active or not status.can_reply or status.extra_rights:
        raise BotCheckError("Connection is inactive or its permissions changed")
    _check_deadline(deadline)


@asynccontextmanager
async def reviewed_session(workspace: Path, *, review_file_changes=False, chat_only=False, workspace_agent=False,
                           workspace_read_only=False, network_hosts=(), persistent=False, resume_id=None, model=None):
    if (persistent or resume_id is not None) and not workspace_agent:
        raise ProtocolError("Only the scoped workspace agent can resume a saved conversation")
    local_review = (lambda text: print(text, file=sys.stderr, flush=True)) if review_file_changes else None
    disabled_mcp_servers = ()
    if chat_only or workspace_agent:
        # An empty configured MCP table does not clear inherited entries.
        async with AppServer(workspace, chat_only=chat_only, workspace_agent=workspace_agent,
                             workspace_read_only=workspace_read_only, network_hosts=network_hosts) as discovery:
            disabled_mcp_servers = await discovery.enabled_chat_mcp_servers()
    async with AppServer(workspace, review_file_changes=review_file_changes or workspace_agent, chat_only=chat_only,
                         workspace_agent=workspace_agent, workspace_read_only=workspace_read_only,
                         disabled_mcp_servers=disabled_mcp_servers, network_hosts=network_hosts) as server:
        adapter = MockAdapter()
        bridge = Bridge(server, adapter, chat_id="local-reviewed-request", operator_id="operator",
                        local_review=local_review, remote_review=workspace_agent)
        await bridge.open(resume_id, ephemeral=not persistent, **({"model": model} if model is not None else {}))
        try:
            yield bridge
        finally:
            await bridge.close()


async def run_session_prompt(bridge: Bridge, prompt: str, message_id: str, *, timeout=120) -> str:
    bridge.adapter.messages.clear()
    await bridge.receive(Message("local-reviewed-request", "operator", message_id, "/prompt " + prompt, direct=True))
    await bridge.wait_idle(timeout=timeout)
    if "Turn interrupted." in bridge.adapter.messages:
        raise TurnInterrupted("Codex turn was interrupted")
    if "Turn completed." not in bridge.adapter.messages or not bridge.completed_answers:
        raise BotCheckError("Codex did not complete the reviewed request")
    answer = "\n\n".join(bridge.completed_answers)
    if not answer.strip():
        raise BotCheckError("Answer is empty")
    return answer


async def run_reviewed_prompt(workspace: Path, prompt: str) -> str:
    async with reviewed_session(workspace) as bridge:
        return await run_session_prompt(bridge, prompt, "1")


def _deliver_text(token, request: DirectBusinessMessage, text, *, markdown=False, entities=None, reply_markup=None):
    if markdown:
        text, entities = telegram_text(text)
    payload = {
        "business_connection_id": request.connection_id, "chat_id": request.chat_id, "text": text,
        "link_preview_options": {"is_disabled": True},
    }
    if entities:
        payload["entities"] = entities
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    result = _post(token, "sendMessage", payload)
    if (not isinstance(result, dict) or result.get("business_connection_id") != request.connection_id
            or not isinstance(result.get("chat"), dict) or result["chat"].get("id") != request.chat_id
            or result.get("text") != text or type(result.get("message_id")) is not int
            or result["message_id"] <= 0):
        raise BotCheckError("Could not verify the sent message")
    return result["message_id"]


def _deliver_answer(token, request, answer, deadline, *, anchor=None, binding=None, inbox=None):
    if not answer.strip() or render(answer, limit=len(answer)) != answer:
        raise BotCheckError("Answer contains unsupported control characters")
    for text, entities in telegram_messages(answer):
        _verify_current(token, request, deadline, anchor=anchor, binding=binding, inbox=inbox)
        _deliver_text(token, request, text, entities=entities)


def _send_approval_notice(token, request, notice: ApprovalNotice, deadline, *, text=None, entities=None, reply_markup=None):
    if text is None:
        text = _APPROVAL_MESSAGES.get((notice.category, notice.outcome))
    if text is None:
        raise BotCheckError("Unknown approval notification")
    if notice.details:
        text += "\n\n" + notice.details
    _check_deadline(deadline)
    status = _connection_status(token, request.connection_id, incoming_sender=request.operator_id)
    if not status.active or not status.can_reply or status.extra_rights:
        raise BotCheckError("Connection permissions changed before approval notification")
    _check_deadline(deadline)
    return _deliver_text(token, request, text, entities=entities, reply_markup=reply_markup)


def _send_typing(token, request, deadline):
    _check_deadline(deadline)
    try:
        status = _connection_status(token, request.connection_id, incoming_sender=request.operator_id)
    except BotCheckError:
        return False
    if not status.active or not status.can_reply or status.extra_rights:
        raise BotCheckError("Connection permissions changed during the turn")
    _check_deadline(deadline)
    try:
        return _post(token, "sendChatAction", {"business_connection_id": request.connection_id,
                                              "chat_id": request.chat_id, "action": "typing"}) is True
    except BotCheckError:
        return False


def _send_session_status(token, request, bridge, deadline, completed, turns, persistent, binding, *, queued=None):
    _check_deadline(deadline)
    owner = {"expected_owner": binding.account_id} if binding is not None else {}
    status = _connection_status(token, request.connection_id, incoming_sender=request.operator_id, **owner)
    if not status.active or not status.can_reply or status.extra_rights:
        raise BotCheckError("Connection permissions changed before status reply")
    state = "жду согласования" if bridge.has_pending_file_review else {
        "idle": "жду запроса", "starting": "начинаю ход", "running": "работаю", "stopping": "останавливаюсь",
    }.get(bridge.state, bridge.state)
    remaining = "без лимита" if deadline is None else max(0, int((deadline - time.monotonic() + 59) // 60))
    reply_limit = "∞" if turns is None else turns
    text = (f"Codex: {state}.\nОтветов за эту сессию: {completed}/{reply_limit}.\n"
            f"Осталось минут: {remaining}.\nКонтекст: {'сохраняется в Codex' if persistent else 'временный диалог'}.")
    if queued is not None:
        text += f"\nСообщений в очереди: {queued}."
    _check_deadline(deadline)
    _deliver_text(token, request, text)


async def _poll_local_file_review(bridge):
    if not bridge.has_pending_file_review or not sys.stdin.isatty():
        return
    if not select.select([sys.stdin], [], [], 0)[0]:
        return
    line = sys.stdin.readline()
    if not line:
        raise BotCheckError("Local review terminal closed")
    command, _, code = line.strip().partition(" ")
    if command not in {"/review-accept", "/review-cancel"} or not await bridge.decide_local_file_review(
            code, accept=command == "/review-accept"):
        print("Use the matching /review-accept or /review-cancel code from the local preview.", file=sys.stderr)


async def run_monitored_prompt(token, bridge: Bridge, request: DirectBusinessMessage, prompt: str, deadline, anchor,
                               *, remote_review=False, binding=None, on_status=None, on_progress=None, inbox=None):
    """Monitor scoped stop controls and decisions for the active turn."""
    wait_options = {"timeout": None} if deadline is None else {}
    turn = asyncio.create_task(run_session_prompt(bridge, prompt, str(request.message_id), **wait_options))
    poll_task = None
    sent_declines = set()
    published_review = None
    next_typing = time.monotonic() + _TYPING_DELAY_SECONDS
    typing_available = True
    last_status_id = request.message_id

    def close_buttons():
        nonlocal published_review
        if published_review is None:
            return
        _, message_id, _ = published_review
        published_review = None
        if inbox is not None:
            inbox.active_approval = None
            inbox.discard_decisions()
        if binding is not None:
            remove_approval_buttons(token, binding, message_id, post=_post, verify=_verify_binding)

    async def send_notices(notices):
        nonlocal published_review
        for notice in notices:
            if notice.outcome == "declined":
                if notice in sent_declines:
                    continue
                sent_declines.add(notice)
            if remote_review and notice.category in {"file", "command"} and notice.outcome == "pending":
                pending = bridge.pending_remote_review
                if pending is None:
                    continue
                code, preview = pending
                close_buttons()
                allow_session = bridge.remote_review_allows_session
                text, entities = approval_text(notice.category, preview, allow_session=allow_session)
                if len(text.encode("utf-16-le")) // 2 > 4096:
                    await bridge.decide_local_file_review(code, accept=False, cancel_turn=True)
                    continue
                message_id = await asyncio.to_thread(_send_approval_notice, token, request, notice, deadline,
                                                    text=text, entities=entities,
                                                    reply_markup=approval_keyboard(code, allow_session=allow_session))
                after = inbox.latest if inbox is not None else request.update_id
                published_review = (code, message_id, after)
                if inbox is not None:
                    inbox.approval_message_ids.add(message_id)
                    inbox.active_approval = (code, message_id, after)
                continue
            if remote_review and notice.outcome in {"approved", "session", "cancelled", "resolved"}:
                close_buttons()
            if remote_review and notice.category == "file" and notice.outcome in {"approved", "cancelled"}:
                text = "Codex: изменение файла согласовано." if notice.outcome == "approved" else "Codex: изменение файла отменено."
                await asyncio.to_thread(_send_approval_notice, token, request, notice, deadline, text=text)
            else:
                await asyncio.to_thread(_send_approval_notice, token, request, notice, deadline)

    async def result():
        try:
            return await turn
        except TurnInterrupted:
            raise OperatorStopped(request.update_id, request.message_id) from None

    try:
        while True:
            done, _ = await asyncio.wait({turn}, timeout=_STOP_POLL_SECONDS)
            notices = bridge.drain_approval_notices()
            if done and not notices:
                return await result()
            _check_deadline(deadline)
            poll_task = asyncio.create_task(asyncio.to_thread(inbox.poll if inbox is not None else _poll, token))
            try:
                updates = await asyncio.wait_for(asyncio.shield(poll_task), timeout=None if deadline is None else max(0, deadline - time.monotonic()))
            except asyncio.TimeoutError:
                _check_deadline(deadline)
                raise
            _check_deadline(deadline)
            _verify_updates(updates, request, anchor=anchor)
            quit_message = find_bound_command(updates, anchor, request.update_id, "/quit")
            stop = find_bound_command(updates, anchor, request.update_id, "/stop")
            new = find_bound_command(updates, anchor, request.update_id, "/new")
            control = quit_message or new or stop
            if control is not None:
                if not turn.done():
                    await bridge.receive(Message("local-reviewed-request", "operator", str(control.message_id), "/stop", direct=True))
                try:
                    await asyncio.wait_for(asyncio.shield(turn), timeout=15)
                except BotCheckError:
                    if bridge.state != "idle" or "Turn interrupted." not in bridge.adapter.messages:
                        raise
                if bridge.state != "idle":
                    raise BotCheckError("Could not confirm that Codex returned to idle")
                await send_notices(notices + bridge.drain_approval_notices())
                if quit_message is not None:
                    raise OperatorFinished("Telegram operator closed the session.")
                if new is not None:
                    raise NewConversationRequested(new)
                raise OperatorStopped(stop.update_id, stop.message_id)
            if on_status is not None:
                status = find_bound_command(updates, anchor, request.update_id, "/status", after_message_id=last_status_id)
                start = find_bound_command(updates, anchor, request.update_id, "/start", after_message_id=last_status_id)
                status = max((item for item in (status, start) if item is not None),
                             key=lambda item: item.update_id, default=None)
                if status is not None:
                    await on_status(status, bridge)
                    last_status_id = status.message_id
            if published_review is not None and bridge.pending_remote_review is not None:
                code, notice_id, after = published_review
                if bridge.pending_remote_review[0] == code:
                    deny = find_bound_command(updates, anchor, request.update_id, f"/deny {code}", after_message_id=notice_id)
                    approve = find_bound_command(updates, anchor, request.update_id, f"/approve {code}", after_message_id=notice_id)
                    callback = find_approval_callback(updates, binding, code, notice_id, after) if binding is not None else None
                    if callback is not None:
                        identifier, action, query_id = callback
                        if inbox is not None:
                            inbox.pending.pop(identifier, None)
                        if action == "session" and not bridge.remote_review_allows_session:
                            answer_callback(token, query_id, "Это разрешение доступно только один раз.", _post)
                            continue
                        try:
                            await asyncio.to_thread(_verify_current, token, request, deadline,
                                                    anchor=anchor, binding=binding, inbox=inbox)
                        except (OperatorStopped, OperatorFinished, NewConversationRequested):
                            if inbox is None:
                                raise
                            await send_notices(notices)
                            continue
                        accepted = await bridge.decide_local_file_review(code, accept=action != "deny",
                                                                        for_session=action == "session")
                        answer_callback(token, query_id, "Решение принято." if accepted else "Запрос уже закрыт.", _post)
                        close_buttons()
                    decision = deny or approve
                    if callback is None and decision is not None:
                        try:
                            await asyncio.to_thread(_verify_current, token, decision, deadline, anchor=anchor, binding=binding, inbox=inbox)
                        except (OperatorStopped, OperatorFinished, NewConversationRequested):
                            if inbox is None:
                                raise
                            # The control was captured in the inbox during verification.
                            # Let the normal interrupt path wait for the terminal event.
                            await send_notices(notices)
                            continue
                        await bridge.decide_local_file_review(code, accept=deny is None)
                        close_buttons()
                        if inbox is not None:
                            inbox.discard_decisions()
            await send_notices(notices + bridge.drain_approval_notices())
            if done:
                return await result()
            if on_progress is not None:
                await on_progress(bridge)
            if not remote_review:
                await _poll_local_file_review(bridge)
            if (typing_available and not turn.done() and not bridge.has_pending_file_review
                    and time.monotonic() >= next_typing):
                typing_available = await asyncio.to_thread(_send_typing, token, request, deadline)
                next_typing = time.monotonic() + _TYPING_INTERVAL_SECONDS
                if not typing_available:
                    print("Telegram typing indicator unavailable for this turn.", file=sys.stderr)
    finally:
        try:
            if not turn.done():
                try:
                    await bridge.close()
                finally:
                    turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)
        finally:
            if poll_task is not None:
                await asyncio.gather(poll_task, return_exceptions=True)
            close_buttons()


def _send_reviewed_answer(token, request: DirectBusinessMessage, answer: str, deadline, *, anchor=None, binding=None):
    if not answer.strip() or render(answer, limit=len(answer)) != answer:
        raise BotCheckError("Answer cannot be presented as reviewed text")
    if input("Type SEND to approve this exact answer for the same private chat: ") != "SEND":
        raise BotCheckError("Local answer review cancelled")
    _deliver_answer(token, request, answer, deadline, anchor=anchor, binding=binding)


def _prepare_review(token: str, workspace: Path, turns: int, *, identity=None, dialog_test=False, chat_only=False,
                    workspace_agent=False, workspace_read_only=False, network_hosts=(), minutes=None, persistent=False):
    username, supported = identity[1:] if identity is not None else check_bot(token)
    if not supported:
        raise BotCheckError("Chat Automation is disabled for this bot")
    info = _request(token, "getWebhookInfo")
    if not isinstance(info, dict) or info.get("url") != "":
        raise BotCheckError("Use a dedicated bot without a webhook")
    print(f"Bot: @{username}; workspace: {workspace}")
    if dialog_test:
        print(f"Up to {turns} test replies without per-message confirmation. Only fixed synthetic questions reach Codex.")
        print(_DIALOG_TEST_HELP)
    elif chat_only:
        print(f"Up to {turns} Codex replies without per-message confirmation. Local execution and connected tools are disabled.")
        print("Your messages and Codex responses are processed by the model provider and sent to the bound chat. Use non-sensitive data.")
    elif workspace_agent:
        if workspace_read_only:
            print(f"{'Unlimited' if turns is None else f'Up to {turns}'} Codex replies in the read-only workspace. Eligible file additions and edits require one-time confirmation in Telegram.")
        else:
            print(f"{'Unlimited' if turns is None else f'Up to {turns}'} Codex replies in the workspace-write sandbox. Codex may create, edit and delete files inside the selected workspace.")
        if network_hosts:
            print("Codex command networking is restricted to the following locally selected public development hosts:", ", ".join(network_hosts))
        else:
            print("Command networking is disabled.")
        print("Commands requiring approval are sent to Telegram for a one-time decision. Broader permission grants are denied.")
        print("The pinned status panel shows the current workspace, model, context usage and quota counters in the bound chat.")
    else:
        print(f"Up to {turns} supervised request(s); Codex processes the approved text and relevant task context. "
              "Use non-sensitive test data. The bridge keeps no saved chat history; the model provider's data policies apply.")
    if identity is not None:
        print("The local chat binding is saved between runs. Old pending bot updates are acknowledged and ignored before the session is ready.")
    duration = None if turns is None else (minutes if minutes is not None else (60 if workspace_agent else min(turns * 5, 15)))
    print("Session runs until /quit or local shutdown." if duration is None else f"Session duration limit: {duration} minutes.")
    if persistent:
        print("Codex will retain this conversation in its normal local history so it can be resumed with the same workspace and permissions.")
    if input("Confirm both account owners consent to this specific private chat and processing by Codex (type CONSENT): ") != "CONSENT":
        raise BotCheckError("Local consent not confirmed")
    return None if duration is None else time.monotonic() + duration * 60


def _restore_filter(token):
    try:
        _request_updates(token, {"allowed_updates": ["business_connection"], "timeout": 0, "limit": 1})
    except BotCheckError as error:
        print(f"Could not restore the connection-only update filter ({error}).", file=sys.stderr)


def _receive_reviewed_request(token, deadline, *, anchor=None, after=0, binding=None, automatic=False, inbox=None, on_idle=None, cancelled=None):
    _check_deadline(deadline)
    scope = anchor or binding
    after_message_id = binding.last_message_id if binding is not None else 0
    if inbox is not None:
        after, after_message_id = inbox.after, inbox.binding.last_message_id
    if automatic and scope is None:
        raise BotCheckError("Automatic polling requires a paired private chat")
    if scope is None:
        marker = f"CODEX REQUEST {secrets.token_hex(8)}"
        print("From your main account, send this prefix followed by a space and your prompt to the agent's private chat:")
        print(marker, flush=True)
    else:
        print("Send your question in the same private chat. /status shows progress, /new starts a dialogue, /stop interrupts, /quit ends.", flush=True)
    if not automatic and input("Press Enter after sending the request, or type END to finish: ") == "END":
        return None
    request = None
    attempt = 0
    while automatic or attempt < 3:
        if cancelled is not None and cancelled.is_set():
            return None
        _check_deadline(deadline)
        updates = inbox.poll(token, timeout=3) if inbox is not None else _poll(token, timeout=3)
        if cancelled is not None and cancelled.is_set():
            return None
        if scope is not None:
            if not isinstance(updates, list) or len(updates) >= 100:
                raise BotCheckError("Telegram update queue is ambiguous or full")
            if anchor is not None:
                _verify_updates(updates, anchor)
            else:
                for update in updates:
                    if not isinstance(update, dict) or type(update.get("update_id")) is not int or update["update_id"] <= after:
                        continue
                    if "business_connection" in update or any(
                        name in update and (not isinstance(update[name], dict)
                                            or update[name].get("business_connection_id") == binding.connection_id)
                        for name in ("edited_business_message", "deleted_business_messages")
                    ):
                        raise BotCheckError("Saved chat connection or content changed after startup")
            if find_bound_command(updates, scope, after, "/quit", after_message_id=after_message_id) is not None:
                raise OperatorFinished("Telegram operator closed the session.")
            stop = find_bound_command(updates, scope, after, "/stop", after_message_id=after_message_id)
            new = find_bound_command(updates, scope, after, "/new", after_message_id=after_message_id)
            if stop is not None and (new is None or inbox is None):
                raise OperatorStopped(stop.update_id, stop.message_id)
            status = find_bound_command(updates, scope, after, "/status", after_message_id=after_message_id)
            request = new
            if request is None:
                prompt = find_bound_command(updates, scope, after, "/prompt", after_message_id=after_message_id, allow_multiple_prompts=inbox is not None)
                media = find_bound_command(updates, scope, after, None, after_message_id=after_message_id)
                start = find_bound_command(updates, scope, after, "/start", after_message_id=after_message_id)
                request = min((item for item in (start, status, prompt, media) if item is not None),
                              key=lambda item: item.update_id, default=None)
        else:
            request = find_request(updates, marker)
        if request is not None:
            _verify_updates(updates, request, anchor=anchor)
            break
        if on_idle is not None:
            _check_deadline(deadline)
            on_idle()
        attempt += 1
        if automatic or attempt < 3:
            if cancelled is not None:
                cancelled.wait(1)
            else:
                time.sleep(1)
    if request is None:
        raise BotCheckError("No matching private request received")
    if scope is not None and (request.connection_id, request.chat_id, request.operator_id) != (
            scope.connection_id, scope.chat_id, scope.operator_id):
        raise BotCheckError("Follow-up is outside the authorized session chat")
    _verify_current(token, request, deadline, anchor=anchor, binding=binding, inbox=inbox)
    if request.text is None:
        return request, None
    return request, request.text[len(marker) + 1:] if scope is None else _follow_up_text(request.text)


def _confirm_prompt(token, request, prompt, deadline, *, anchor=None, binding=None):
    preview = prompt if render(prompt, limit=4096) == prompt else repr(prompt)
    print("\nIncoming text for local review:\n" + preview, flush=True)
    if input("Type RUN to submit this request to a read-only ephemeral Codex thread: ") != "RUN":
        raise BotCheckError("Local request review cancelled")
    _verify_current(token, request, deadline, anchor=anchor, binding=binding)


def _confirm_answer(token, request, answer, deadline, *, anchor=None, binding=None):
    _check_deadline(deadline)
    print("\nAnswer for local review:\n" + answer, flush=True)
    _send_reviewed_answer(token, request, answer, deadline, anchor=anchor, binding=binding)
    print("Reviewed answer sent and verified by Telegram.")


async def _run_dialog_test(token, bridge, request, prompt, deadline, *, anchor, binding, inbox=None):
    expected = _DIALOG_TEST_CASES.get(prompt.casefold())
    if expected is None:
        answer = _DIALOG_TEST_HELP
    else:
        # Remote text never becomes a model instruction in this test mode.
        synthetic_prompt = f"For a synthetic dialogue test, respond with exactly this text and use no tools: {expected}"
        answer = await run_monitored_prompt(token, bridge, request, synthetic_prompt, deadline, anchor, inbox=inbox)
        if answer != expected:
            raise BotCheckError("Codex did not produce the expected test reply")
    _verify_current(token, request, deadline, anchor=anchor, binding=binding, inbox=inbox)
    _deliver_text(token, request, answer)
    print("Dialog test reply sent and verified by Telegram.", flush=True)


def run_reviewed_exchange(token: str, workspace: Path):
    deadline = _prepare_review(token, workspace, 1)
    try:
        _poll(token)
        incoming = _receive_reviewed_request(token, deadline)
        if incoming is None:
            return
        request, prompt = incoming
        _confirm_prompt(token, request, prompt, deadline)
        answer = asyncio.run(run_reviewed_prompt(workspace, prompt))
        _confirm_answer(token, request, answer, deadline)
    finally:
        _restore_filter(token)


def _notify_session(token, binding, text):
    try:
        _verify_binding(token, binding, binding.bot_id)
        _deliver_text(token, binding, text)
    except BotCheckError as error:
        print(f"Could not deliver session notification ({error}).", file=sys.stderr)


async def run_reviewed_conversation(token: str, workspace: Path, turns: int, *, binding_store=None, re_pair=False,
                                    review_file_changes=False, dialog_test=False, chat_only=False, workspace_agent=False,
                                    workspace_read_only=False, network_hosts=(), minutes=None, resume=False, new_session=False,
                                    handle_signals=False, model=None, unlimited=False):
    automatic = dialog_test or chat_only or workspace_agent
    if automatic and (binding_store is None or review_file_changes):
        raise BotCheckError("Automatic chat requires a paired private chat")
    if (chat_only or dialog_test) and any(workspace.iterdir()):
        raise BotCheckError("Automatic chat requires an empty workspace")
    if workspace_agent and (Path.home().resolve().is_relative_to(workspace) or workspace.stat().st_uid != os.getuid()):
        raise BotCheckError("Select a specific project or disposable workspace")
    if model is not None and (not workspace_agent or not isinstance(model, str)
                              or not model or len(model) > 200 or not model.isprintable()):
        raise BotCheckError("Select a valid model for the workspace agent")
    if network_hosts and (not workspace_agent or any(host not in DEVELOPMENT_NETWORK_HOSTS for host in network_hosts)):
        raise BotCheckError("Select supported development hosts in agent mode")
    if unlimited:
        if not workspace_agent or minutes is not None:
            raise BotCheckError("Unlimited sessions require --agent and no session duration limit")
        turns = None
    elif type(turns) is not int or not 1 <= turns <= 50 or (minutes is not None and not 1 <= minutes <= 120):
        raise BotCheckError("Select 1–50 replies and a session duration of 1–120 minutes")
    if (resume and (not workspace_agent or binding_store is None)) or (new_session and not resume):
        raise BotCheckError("Resuming or replacing a saved conversation requires --agent --resume")
    identity = check_bot_identity(token) if binding_store is not None else None
    deadline = _prepare_review(token, workspace, turns, identity=identity, dialog_test=dialog_test, chat_only=chat_only,
                               workspace_agent=workspace_agent, workspace_read_only=workspace_read_only, network_hosts=network_hosts,
                               minutes=minutes, persistent=resume)
    anchor = None
    seen = set()
    last_update_id = 0
    binding = None
    inbox = None
    session_ready = False
    panel = None
    shutdown_signals = ()
    try:
        if binding_store is None:
            _poll(token)
        else:
            binding = binding_store.load()
            if binding is not None and not re_pair:
                _verify_binding(token, binding, identity[0])
            last_update_id, old_message_id = _discard_pending_updates(token, binding if not re_pair else None)
            if binding is None or re_pair:
                binding, last_update_id = _pair_chat(token, binding_store, identity[0], deadline, last_update_id)
            else:
                if old_message_id > binding.last_message_id:
                    binding = binding.advance(old_message_id)
                    binding_store.save(binding)
                print("Saved private chat binding verified.")
        if automatic:
            inbox = SessionInbox(binding, last_update_id, deadline)
        def save_status_message(message_id):
            nonlocal binding
            updated = replace(binding, status_message_id=message_id)
            binding_store.save(updated)
            binding = updated
            if inbox is not None:
                inbox.status_message_id = message_id

        if workspace_agent:
            panel = TelegramStatusPanel(token, binding, post=_post, send=_deliver_text,
                                        verify=_verify_binding, save_id=save_status_message)
            if handle_signals:
                loop = asyncio.get_running_loop()
                task = asyncio.current_task()
                shutdown_signals = (signal.SIGTERM, signal.SIGHUP)
                for shutdown_signal in shutdown_signals:
                    loop.add_signal_handler(shutdown_signal, task.cancel)
        saved = None
        if resume:
            saved = binding.conversation_for(workspace)
            if new_session or saved is None:
                saved = SavedConversation(str(workspace), workspace_read_only, tuple(sorted(set(network_hosts))), model=model)
            elif not saved.matches(workspace, workspace_read_only, network_hosts):
                raise BotCheckError("Saved conversation uses a different workspace or permissions. Start a new one with --resume --new-session.")
            elif saved.pending:
                raise BotCheckError("The previous turn has no confirmed terminal event. Start a new conversation with --resume --new-session.")
            if model is None:
                model = saved.model
            saved = replace(saved, model=model)

        def open_session(resume_id=None):
            if workspace_agent:
                persistence = {"persistent": True, "resume_id": resume_id} if resume else {}
                if model is not None:
                    persistence["model"] = model
                return reviewed_session(workspace, workspace_agent=True, workspace_read_only=workspace_read_only,
                                        network_hosts=network_hosts, **persistence)
            if chat_only:
                return reviewed_session(workspace, chat_only=True)
            if review_file_changes:
                return reviewed_session(workspace, review_file_changes=True)
            return reviewed_session(workspace)

        def record_message(request):
            nonlocal anchor, binding, last_update_id
            if request.message_id in seen or (inbox is None and request.update_id <= last_update_id):
                raise BotCheckError("Message was already processed in this session")
            if anchor is None:
                anchor = request
            seen.add(request.message_id)
            last_update_id = max(last_update_id, request.update_id)
            if inbox is not None:
                inbox.consume(request)
            if binding is not None and request.message_id > binding.last_message_id:
                binding = binding.advance(request.message_id)
                binding_store.save(binding)

        def save_conversation(conversation):
            nonlocal binding
            if resume:
                binding = binding.with_conversation(conversation)
                binding_store.save(binding)

        session_ready = automatic
        async with AsyncExitStack() as stack:
            bridge = await stack.enter_async_context(open_session(saved.thread_id if saved else None))
            if saved is not None:
                save_conversation(saved)
                print("Saved Codex conversation resumed." if saved.thread_id else "New resumable Codex conversation ready.")
            completed = 0
            started_at = datetime.now().astimezone().strftime("%H:%M:%S")

            def refresh_panel(active_bridge, *, force=False):
                if panel is not None:
                    _check_deadline(deadline)
                    if active_bridge.state == "closed":
                        raise ProtocolError("Codex session closed")
                    text = status_text(workspace, active_bridge, deadline, completed, turns,
                                       len(inbox.pending), persistent=resume, started_at=started_at)
                    panel.refresh(text, force=force)

            if panel is not None:
                await bridge.read_rate_limits()
                refresh_panel(bridge, force=True)

            async def active_progress(active_bridge, *, force=False):
                task = asyncio.create_task(asyncio.to_thread(refresh_panel, active_bridge, force=force))
                try:
                    await asyncio.shield(task)
                finally:
                    if not task.done():
                        await asyncio.gather(task, return_exceptions=True)

            async def active_status(request, active_bridge):
                record_message(request)
                if request.text.strip() == "/start" and panel is not None:
                    await active_progress(active_bridge, force=True)
                    return
                await asyncio.to_thread(_send_session_status, token, request, active_bridge, deadline, completed, turns, resume, binding,
                                        queued=len(inbox.pending) if inbox is not None else None)

            async def start_new(request):
                nonlocal bridge
                if inbox is not None:
                    inbox.clear()
                await stack.aclose()
                bridge = await stack.enter_async_context(open_session())
                if resume:
                    save_conversation(SavedConversation(str(workspace), workspace_read_only, tuple(sorted(set(network_hosts))), model=model))
                _verify_current(token, request, deadline, anchor=anchor, binding=binding, inbox=inbox)
                _deliver_text(token, request, "Codex: начат новый диалог.")
                if panel is not None:
                    await bridge.read_rate_limits()
                    refresh_panel(bridge)

            async def receive_request():
                options = dict(anchor=anchor, after=last_update_id, binding=binding, automatic=automatic, inbox=inbox)
                if panel is None:
                    return _receive_reviewed_request(token, deadline, **options)
                # Keep the App Server event reader running while Telegram is idle.
                # Wait for the worker before cleanup so it cannot re-pin a closed panel.
                cancelled = threading.Event()
                task = asyncio.create_task(asyncio.to_thread(
                    _receive_reviewed_request, token, deadline, **options,
                    on_idle=lambda: refresh_panel(bridge), cancelled=cancelled,
                ))
                try:
                    return await asyncio.shield(task)
                finally:
                    if not task.done():
                        cancelled.set()
                        await asyncio.gather(task, return_exceptions=True)

            while turns is None or completed < turns:
                try:
                    if inbox is not None:
                        inbox.discard_decisions()
                    incoming = await receive_request()
                    if incoming is None:
                        return
                    request, prompt = incoming
                    record_message(request)
                    if request.text is not None and request.text.strip() == "/start" and panel is not None:
                        refresh_panel(bridge, force=True)
                        continue
                    if request.text is not None and request.text.strip() in {"/status", "/start"}:
                        _send_session_status(token, request, bridge, deadline, completed, turns, resume, binding,
                                             queued=len(inbox.pending) if inbox is not None else None)
                        continue
                    if request.text is not None and request.text.strip() == "/new":
                        await start_new(request)
                        continue
                    if prompt is None:
                        _verify_current(token, request, deadline, anchor=anchor, binding=binding, inbox=inbox)
                        _deliver_text(token, request, _UNSUPPORTED_MEDIA_REPLY)
                        continue
                    if dialog_test:
                        await _run_dialog_test(token, bridge, request, prompt, deadline, anchor=anchor, binding=binding, inbox=inbox)
                    elif chat_only or workspace_agent:
                        review = {"remote_review": True, "binding": binding} if workspace_agent else {}
                        if resume:
                            bridge.adapter.messages.clear()
                            save_conversation(replace(binding.conversation, thread_id=bridge.thread_id, pending=True))
                        try:
                            answer = await run_monitored_prompt(token, bridge, request, prompt, deadline, anchor,
                                                               on_status=active_status,
                                                               on_progress=active_progress if panel is not None else None,
                                                               inbox=inbox, **review)
                        finally:
                            if resume and any(message in bridge.adapter.messages for message in (
                                    "Turn completed.", "Turn interrupted.", "Turn failed.")):
                                save_conversation(replace(binding.conversation, pending=False))
                        inbox.discard_decisions()
                        _deliver_answer(token, request, answer, deadline, anchor=anchor, binding=binding, inbox=inbox)
                        print("Codex reply sent and verified by Telegram.", flush=True)
                    else:
                        _confirm_prompt(token, request, prompt, deadline, anchor=anchor, binding=binding)
                        answer = await run_monitored_prompt(token, bridge, request, prompt, deadline, anchor)
                        _confirm_answer(token, request, answer, deadline, anchor=anchor, binding=binding)
                    completed += 1
                    if panel is not None and (turns is None or completed < turns):
                        refresh_panel(bridge)
                except NewConversationRequested as new:
                    record_message(new.request)
                    await start_new(new.request)
                except OperatorStopped as stopped:
                    if inbox is not None:
                        inbox.clear()
                    last_update_id = max(last_update_id, stopped.update_id)
                    if binding is not None and stopped.message_id is not None and stopped.message_id > binding.last_message_id:
                        binding = binding.advance(stopped.message_id)
                        binding_store.save(binding)
                    if bridge.state != "idle":
                        raise BotCheckError("Codex did not return to idle after stop")
                    print("Current turn stopped. Conversation remains open.")
                    if automatic:
                        _notify_session(token, binding, "Codex: ход остановлен, очередь очищена.")
                    if panel is not None:
                        refresh_panel(bridge)
            print(f"Session completed after {completed} {'reply' if completed == 1 else 'replies'}.", flush=True)
        if session_ready:
            _notify_session(token, binding, "Сессия Codex завершена: достигнут лимит ответов.")
    except OperatorFinished:
        if session_ready:
            _notify_session(token, binding, "Сессия Codex завершена по команде /quit.")
        raise
    except SessionExpired:
        if session_ready:
            _notify_session(token, binding, "Сессия Codex завершена: истекло время.")
        raise
    except (BotCheckError, BindingError, ProtocolError, OSError, ValueError, TimeoutError) as error:
        if session_ready:
            if isinstance(error, QueueFull):
                reason = "очередь превысила лимит 50 сообщений"
            elif isinstance(error, TelegramRequestError):
                reason = "ошибка связи с Telegram; последний ответ мог быть доставлен частично"
            elif isinstance(error, ProtocolError):
                reason = "ошибка Codex App Server"
            else:
                reason = "ошибка обработки запроса"
            _notify_session(token, binding, f"Сессия Codex остановлена: {reason}. Подробности в локальном терминале.")
        raise
    finally:
        try:
            if panel is not None:
                panel.close()
        finally:
            try:
                _restore_filter(token)
            finally:
                for shutdown_signal in shutdown_signals:
                    asyncio.get_running_loop().remove_signal_handler(shutdown_signal)


def main(argv=None, *, launcher=False, token_reader=None):
    parser = argparse.ArgumentParser(prog="codex-tg" if launcher else None, description=__doc__)
    if launcher:
        parser.epilog = "codex-tg --set-token заменяет токен в системном хранилище."
    parser.add_argument("workspace", type=Path, nargs="?" if launcher else None,
                        default=Path.cwd() if launcher else None, help="Local workspace (default current directory for codex-tg)")
    parser.add_argument("--turns", type=int, choices=range(1, 51), metavar="N",
                        help="Maximum completed replies (1–50, default 20 for --agent, otherwise 1)")
    parser.add_argument("--minutes", type=int, choices=range(1, 121), metavar="MINUTES",
                        help="Session duration limit (1–120 minutes, default 60 for --agent)")
    parser.add_argument("--pair", action="store_true", help="Explicitly replace the saved chat binding")
    if launcher:
        parser.set_defaults(agent=True, chat=False, dialog_test=False, review_file_changes=False)
        parser.add_argument("--set-token", action="store_true", help="Replace the Telegram token in the system keyring")
        parser.add_argument("--offline", action="store_true", help="Disable networking for this session")
    else:
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--review-file-changes", action="store_true", help="Enable one-time local workspace file review")
        mode.add_argument("--dialog-test", action="store_true", help="Exercise fixed synthetic questions in an empty workspace")
        mode.add_argument("--chat", action="store_true", help="Automatic Codex text dialogue without local execution or connected tools")
        mode.add_argument("--agent", action="store_true", help="Run Codex in a workspace-write sandbox")
    parser.add_argument("--read-only", action="store_true", default=None if launcher else False, help="Use the read-only sandbox with Telegram file approvals in agent mode")
    parser.add_argument("--resume", action="store_true", default=launcher, help="Save and resume the scoped workspace conversation (requires --agent)")
    parser.add_argument("--new-session", action="store_true", help="Start a fresh resumable conversation instead of the saved one (requires --resume)")
    parser.add_argument("--network-host", choices=DEVELOPMENT_NETWORK_HOSTS, action="append", default=None if launcher else [],
                        metavar="HOST", help="Allow a public development host through Codex's network proxy (repeatable, --agent required)")
    parser.add_argument("--model", help="Codex model for the workspace agent")
    parser.add_argument("--unlimited", action="store_true", help="Run the workspace agent until /quit without session time or reply limits")
    args = parser.parse_args(argv)
    if args.unlimited and (not args.agent or args.turns is not None or args.minutes is not None):
        parser.error("--unlimited requires --agent and cannot be combined with --turns or --minutes")
    if args.model is not None and (not args.agent or not args.model or len(args.model) > 200 or not args.model.isprintable()):
        parser.error("--model requires --agent and a valid model identifier")
    if launcher and args.offline and args.network_host:
        parser.error("--offline cannot be combined with --network-host")
    if args.read_only and not args.agent:
        parser.error("--read-only requires --agent")
    if args.network_host and not args.agent:
        parser.error("--network-host requires --agent")
    if args.resume and not args.agent:
        parser.error("--resume requires --agent")
    if args.new_session and not args.resume:
        parser.error("--new-session requires --resume")
    if not sys.stdin.isatty():
        parser.error("The reviewed exchange requires an interactive local terminal")
    if launcher and token_reader is None:
        from token_store import load_bot_token
        token_reader = load_bot_token
    try:
        if launcher and args.set_token:
            token_reader(replace=True)
            return 0
        workspace = args.workspace.resolve(strict=True)
        if not workspace.is_dir():
            raise BotCheckError("Select a local directory")
        token = (token_reader or read_bot_token)()
        with BindingStore.default() as store:
            if launcher:
                binding = store.load()
                saved = binding.conversation_for(workspace) if binding is not None and not args.new_session else None
                if args.read_only is None:
                    args.read_only = saved.read_only if saved else False
                if args.network_host is None:
                    args.network_host = list(saved.network_hosts) if saved and not args.offline else []
                if args.model is None and saved:
                    args.model = saved.model
                print(f"Workspace: {workspace}")
                print(f"Sandbox: {'read-only' if args.read_only else 'workspace-write'}; "
                      f"network: {', '.join(args.network_host) or 'disabled'}; model: {args.model or 'Codex default'}.")
            turns = args.turns if args.turns is not None else (20 if args.agent else 1)
            asyncio.run(run_reviewed_conversation(token, workspace, turns, binding_store=store, re_pair=args.pair,
                                                review_file_changes=args.review_file_changes, dialog_test=args.dialog_test,
                                                chat_only=args.chat, workspace_agent=args.agent,
                                                workspace_read_only=args.read_only, network_hosts=args.network_host,
                                                minutes=args.minutes, resume=args.resume, new_session=args.new_session,
                                                handle_signals=args.agent, model=args.model, unlimited=args.unlimited))
    except (OperatorStopped, OperatorFinished, SessionExpired) as stopped:
        print(str(stopped))
        return 0
    except (BotCheckError, BindingError, ProtocolError) as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, ValueError, TimeoutError, getpass.GetPassWarning):
        print("Reviewed exchange could not continue safely.", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError, asyncio.CancelledError):
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
