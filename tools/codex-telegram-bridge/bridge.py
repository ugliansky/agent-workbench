"""Single-workspace bridge with an in-memory messaging adapter."""

import asyncio
from dataclasses import dataclass
from pathlib import Path
import secrets
import sqlite3
from typing import Callable, Protocol
import unicodedata

from app_server import AppServer, ProtocolError, WORKSPACE_PROFILE
from approval_report import command_review_preview, command_session_key, rejected_action_details
from local_review import file_review_preview
from state import SessionStore, StateError


@dataclass(frozen=True)
class Message:
    chat_id: str
    operator_id: str
    message_id: str
    text: str
    direct: bool = False  # The adapter must positively identify a new, direct message.


@dataclass(frozen=True)
class PendingReview:
    request_id: int | str
    code: str
    item: dict
    params: dict
    preview: str
    category: str = "file"


@dataclass(frozen=True)
class ApprovalNotice:
    category: str
    outcome: str
    details: str = ""


class MessagingAdapter(Protocol):
    def send(self, text: str) -> None: ...


class MockAdapter:
    def __init__(self):
        self.messages: list[str] = []

    def send(self, text: str) -> None:
        self.messages.append(text)


MAX_FINAL_ANSWER = 32768


def render(text: str, limit: int = 4000) -> str:
    # Strip terminal controls and bound each displayed message.
    clean = "".join(c for c in text[:limit + 1]
                    if c in "\n\t" or not unicodedata.category(c).startswith("C"))
    return clean[:limit] + ("…" if len(text) > limit else "")


class Bridge:
    def __init__(self, server: AppServer, adapter: MessagingAdapter, *,
                 chat_id: str, operator_id: str, store: SessionStore | None = None,
                 local_review: Callable[[str], None] | None = None, remote_review=False):
        self.server = server
        self.adapter = adapter
        self.chat_id = chat_id
        self.operator_id = operator_id
        self.store = store
        self.local_review = local_review
        self.remote_review = remote_review
        if remote_review and not server.workspace_agent:
            raise ProtocolError("Chat file review requires the restricted workspace profile")
        self.thread_id = None
        self.model = None
        self.token_usage = None
        self.rate_limits = None
        self.turn_id = None
        self.state = "new"
        self._seen = set()
        self._lock = asyncio.Lock()
        self._event_task = None
        self._answers = []
        self.completed_answers: tuple[str, ...] = ()
        self._progress_count = 0
        self._stop_pending = False
        self._file_items = {}
        self._approval_notices: list[ApprovalNotice] = []
        self._pending_review = None
        self._session_command_approvals = set()
        self._review_timeout = None
        self._idle = asyncio.Event()
        self._idle.set()

    async def open(self, resume_id: str | None = None, *, ephemeral=False, model=None):
        async with self._lock:
            if self.state != "new":
                raise ProtocolError("Session already opened")
            if ephemeral and (resume_id or self.store is not None):
                raise ProtocolError("Ephemeral sessions cannot use saved bridge state")
            if self.store is not None:
                bound_thread = self.store.select(self.server.workspace, self.chat_id, self.operator_id)
                if bound_thread and resume_id and resume_id != bound_thread:
                    raise StateError("Requested thread does not match local state")
                resume_id = bound_thread or resume_id
            params = {"cwd": str(self.server.workspace), "sandbox": "read-only"}
            if model is not None:
                params["model"] = model
            if ephemeral:
                params["ephemeral"] = True
            if self.server.restricted:
                if (not ephemeral and not self.server.workspace_agent) or await self.server.enabled_chat_mcp_servers():
                    raise ProtocolError("Telegram sessions require verified execution scope and MCP disabled")
                params.update(approvalPolicy="on-request", approvalsReviewer="user")
                if self.server.workspace_agent:
                    del params["sandbox"]
                    params.update(permissions=WORKSPACE_PROFILE, runtimeWorkspaceRoots=[str(self.server.workspace)])
                else:
                    params["environments"] = []
            if resume_id:
                saved = await self.server.request("thread/read", {
                    "threadId": resume_id, "includeTurns": False,
                })
                self._verify_thread(saved["thread"], resume_id, {"notLoaded", "idle"})
                params.update(threadId=resume_id, excludeTurns=True)
            result = await self.server.request("thread/resume" if resume_id else "thread/start", params)
            self._verify_thread(result["thread"], resume_id, {"idle"})
            if ephemeral and result["thread"].get("ephemeral") is not True:
                raise ProtocolError("App Server did not confirm an ephemeral thread")
            if self.server.workspace_agent and not ephemeral and result["thread"].get("ephemeral") is not False:
                raise ProtocolError("App Server did not confirm a persistent workspace thread")
            sandbox = {"type": "readOnly", "networkAccess": bool(self.server.network_hosts)}
            if self.server.workspace_agent and not self.server.workspace_read_only:
                sandbox = {"type": "workspaceWrite", "writableRoots": [], "networkAccess": bool(self.server.network_hosts),
                           "excludeTmpdirEnvVar": True, "excludeSlashTmp": True}
            if (result.get("sandbox") != sandbox
                    or result.get("approvalsReviewer") != "user"
                    or result.get("approvalPolicy") is None
                    or Path(result["cwd"]).resolve() != self.server.workspace):
                raise ProtocolError("Effective sandbox, approval reviewer or workspace is unsafe")
            self.thread_id = result["thread"]["id"]
            self.model = result.get("model")
            if self.server.restricted:
                environments = result["thread"].get("environments")
                if self.server.workspace_agent:
                    workspace = str(self.server.workspace)
                    if (result.get("activePermissionProfile") != {"id": WORKSPACE_PROFILE, "extends": None}
                            or result.get("runtimeWorkspaceRoots") != [workspace]
                            or environments != [{"environmentId": "local", "cwd": workspace, "runtimeWorkspaceRoots": [workspace]}]):
                        raise ProtocolError("App Server did not confirm the active workspace boundaries")
                elif environments != []:
                    raise ProtocolError("App Server did not confirm the chat-only environment")
                if result.get("approvalPolicy") != "on-request":
                    raise ProtocolError("App Server did not confirm on-request approvals")
                await self.server.verify_chat_tools(self.thread_id)
            # A newly created thread may not be saved by Codex until its first turn.
            if self.store is not None and resume_id:
                self.store.bind_thread(self.thread_id)
            self.state = "idle"
            self._event_task = asyncio.create_task(self._events())
            self.adapter.send("Session ready.")

    async def read_rate_limits(self):
        try:
            result = await self.server.request("account/rateLimits/read", None)
        except ProtocolError:
            return
        if isinstance(result, dict):
            buckets = result.get("rateLimitsByLimitId")
            snapshot = buckets.get("codex") if isinstance(buckets, dict) else None
            self.rate_limits = snapshot if isinstance(snapshot, dict) else result.get("rateLimits")

    def _verify_thread(self, thread, expected_id, statuses):
        if (not thread.get("id") or (expected_id and thread["id"] != expected_id)
                or Path(thread["cwd"]).resolve() != self.server.workspace
                or thread["status"]["type"] not in statuses):
            raise ProtocolError("Thread does not match the selected idle workspace")

    async def receive(self, message: Message, *, allowed: Callable[[], bool] | None = None):
        if (message.direct is not True or message.chat_id != self.chat_id
                or message.operator_id != self.operator_id
                or not isinstance(message.message_id, str) or not message.message_id
                or not isinstance(message.text, str)):
            return
        text = message.text.strip()
        prompt = message.text.lstrip()
        is_prompt = prompt.startswith("/prompt ") and bool(prompt[8:].strip())
        if text not in {"/status", "/stop"} and not is_prompt:
            return
        async with self._lock:
            if self.state in {"new", "closed"} or (allowed is not None and not allowed()):
                return
            try:
                if self.store is not None:
                    if not self.store.claim(message.message_id):
                        return
                else:
                    if message.message_id in self._seen:
                        return
                    self._seen.add(message.message_id)
            except (StateError, sqlite3.Error):
                self._fail()
                return
            if text == "/status":
                self.adapter.send(f"Session: {self.state}.")
            elif text == "/stop":
                await self._stop()
            elif is_prompt:
                await self._prompt(prompt[8:])

    async def _prompt(self, text):
        if self.state != "idle" or self.server.failed:
            self.adapter.send("Session unavailable or busy.")
            return
        self.state = "starting"
        self._idle.clear()
        self._answers.clear()
        self.completed_answers = ()
        self._progress_count = 0
        self._stop_pending = False
        self._file_items.clear()
        self._approval_notices.clear()
        try:
            if self.store is not None:
                self.store.begin_turn(self.thread_id)
            reply = await self.server.request("turn/start", {
                "threadId": self.thread_id,
                "input": [{"type": "text", "text": text}],
            })
            self.turn_id = reply["turn"]["id"]
            if not self.turn_id:
                raise ProtocolError("Missing turn ID")
        except (ProtocolError, StateError, sqlite3.Error, KeyError, TypeError):
            self._fail()

    async def _stop(self):
        if self._pending_review is not None:
            await self._resolve_review(False, cancel_turn=True)
            return
        if self.state == "starting":
            self._stop_pending = True
            self.adapter.send("Interrupt queued until turn starts.")
            return
        if self.state != "running":
            self.adapter.send(f"Session: {self.state}.")
            return
        self.state = "stopping"
        try:
            await self.server.request("turn/interrupt", {
                "threadId": self.thread_id, "turnId": self.turn_id,
            })
            self.adapter.send("Interrupt requested.")
        except ProtocolError:
            if self.server.failed:
                self._fail()
            else:
                # The turn may have finished while the interrupt was in flight.
                # Stay busy until a matching terminal notification confirms idle.
                self.adapter.send("Interrupt not acknowledged. Waiting for the turn to finish.")

    def _fail(self):
        if self.state == "failed":
            return
        self.server.abort()
        self._session_command_approvals.clear()
        self._clear_review()
        self.state = "failed"
        self._answers.clear()
        self.completed_answers = ()
        self._idle.set()
        self.adapter.send("Session failed. Restart locally to continue.")

    async def _events(self):
        try:
            while True:
                event = await self.server.events.get()
                async with self._lock:
                    if event is None:
                        self._fail()
                        return
                    if event["method"] == "local/requestRejected":
                        self.adapter.send("App Server request rejected by local prototype.")
                        if event.get("category") in {"command", "file", "permissions"}:
                            details = ""
                            if self.turn_id is not None and (event.get("threadId"), event.get("turnId")) == (self.thread_id, self.turn_id):
                                details = event.get("details", "")
                            self._queue_approval_notice(event["category"], "declined", details)
                        continue
                    if event["method"] == "item/commandExecution/requestApproval":
                        await self._offer_command_review(event)
                        continue
                    if event["method"] == "item/fileChange/requestApproval":
                        await self._offer_file_review(event)
                        continue
                    if event["method"] == "serverRequest/resolved":
                        if (self._pending_review is not None
                                and event["params"].get("threadId") == self.thread_id
                                and event["params"].get("requestId") == self._pending_review.request_id):
                            self._clear_review(notify=True)
                        continue
                    await self._handle_event(event)
        except (StateError, sqlite3.Error, OSError, ProtocolError, KeyError, TypeError, ValueError):
            self._fail()

    async def _handle_event(self, event):
        method = event["method"]
        if method in {"thread/tokenUsage/updated", "account/rateLimits/updated", "model/rerouted"}:
            params = event.get("params")
            if not isinstance(params, dict):
                return
            if method == "account/rateLimits/updated":
                snapshot = params.get("rateLimits")
                if isinstance(snapshot, dict) and snapshot.get("limitId") in (None, "codex"):
                    self.rate_limits = snapshot
            elif params.get("threadId") == self.thread_id:
                if method == "thread/tokenUsage/updated":
                    self.token_usage = params.get("tokenUsage")
                else:
                    self.model = params.get("toModel")
                    self.token_usage = None
            return
        if self.state not in {"starting", "running", "stopping"}:
            return
        params = event["params"]
        if params["threadId"] != self.thread_id:
            return
        if event["method"] == "item/started" and params["turnId"] == self.turn_id:
            item = params["item"]
            if len(self._file_items) < 8:
                self._file_items[item["id"]] = item
        elif event["method"] == "turn/started" and params["turn"]["id"] == self.turn_id:
            if self.state == "starting":
                self.state = "running"
                self.adapter.send("Turn started.")
                if self._stop_pending:
                    await self._stop()
        elif event["method"] == "item/completed" and params["turnId"] == self.turn_id:
            item = params["item"]
            if item["type"] == "fileChange":
                self._file_items.pop(item["id"], None)
                if self._pending_review is not None and self._pending_review.item.get("id") == item["id"]:
                    self._clear_review(notify=True)
                return
            if item.get("phase") == "commentary":
                if self._progress_count < 5:
                    self.adapter.send(render(item["text"]))
                    self._progress_count += 1
            else:
                self._answers.append(render(item["text"], limit=MAX_FINAL_ANSWER))
                self._answers = self._answers[-3:]
        elif event["method"] == "turn/completed" and params["turn"]["id"] == self.turn_id:
            self._clear_review(notify=True)
            self._file_items.clear()
            status = params["turn"]["status"]
            if status not in {"completed", "interrupted", "failed"}:
                self._fail()
                return
            if self.store is not None:
                self.store.finish_turn()
            if status == "completed":
                self.completed_answers = tuple(self._answers)
                for answer in self._answers:
                    self.adapter.send(answer)
            self._answers.clear()
            self.turn_id = None
            self.state = "idle"
            self.adapter.send(f"Turn {status}.")
            self._idle.set()

    async def _offer_command_review(self, event):
        params = event.get("params")
        preview = command_review_preview(self.server.workspace, params)
        if (not self.remote_review or self._pending_review is not None
                or self.state not in {"starting", "running"} or preview is None
                or params.get("threadId") != self.thread_id or params.get("turnId") != self.turn_id
                or not isinstance(params.get("itemId"), str) or not params["itemId"]):
            await self.server.reply_command_approval(event["id"], "cancel")
            details = "Не удалось показать полный запрос для разового согласования."
            if isinstance(params, dict) and (params.get("threadId"), params.get("turnId")) == (self.thread_id, self.turn_id):
                details += "\n\n" + rejected_action_details("command", params)
            self._queue_approval_notice("command", "declined", details)
            return
        if params.get("kind", "command") == "command" and command_session_key(params) in self._session_command_approvals:
            await self.server.reply_command_approval(event["id"], "accept")
            self._queue_approval_notice("command", "session_reused",
                                       rejected_action_details("command", params))
            return
        code = secrets.token_hex(4)
        self._pending_review = PendingReview(event["id"], code, {}, params, preview, "command")
        self._review_timeout = asyncio.create_task(self._expire_review(code))
        self._queue_approval_notice("command", "pending")

    async def _offer_file_review(self, event):
        params = event["params"]
        item = self._file_items.pop(params.get("itemId"), {})
        preview = file_review_preview(self.server.workspace, params, item, remote=self.remote_review)
        if ((self.local_review is None and not self.remote_review) or self._pending_review is not None
                or self.state not in {"starting", "running"} or preview is None
                or params.get("threadId") != self.thread_id or params.get("turnId") != self.turn_id):
            await self.server.reply_file_approval(event["id"], False)
            self.adapter.send("App Server request rejected by local prototype.")
            details = ""
            if self.turn_id is not None and (params.get("threadId"), params.get("turnId")) == (self.thread_id, self.turn_id):
                details = rejected_action_details("file", params)
                if preview is None:
                    details = ("Изменение не соответствует допустимому формату согласования. "
                               "Проверь путь, вид операции и доступность полного diff.\n\n" + details).strip()
            self._queue_approval_notice("file", "declined", details)
            return
        code = secrets.token_hex(4)
        self._pending_review = PendingReview(event["id"], code, item, params, preview)
        if self.local_review is not None:
            self.local_review(f"Local file review {code}\n{preview}\n"
                              f"/review-accept {code} or /review-cancel {code} (60 seconds)")
        self.adapter.send("Waiting for file review.")
        self._queue_approval_notice("file", "pending")
        self._review_timeout = asyncio.create_task(self._expire_review(code))

    async def _expire_review(self, code):
        await asyncio.sleep(60)
        await self.decide_local_file_review(code, accept=False, cancel_turn=True)

    async def decide_local_file_review(self, code: str, *, accept: bool, cancel_turn=False, for_session=False) -> bool:
        """Apply a one-time decision supplied by the session's configured reviewer."""
        async with self._lock:
            if (self._pending_review is None or self._pending_review.code != code
                    or self.state not in {"starting", "running"}):
                return False
            if for_session and (not accept or not self.remote_review_allows_session):
                return False
            await self._resolve_review(accept is True, cancel_turn=cancel_turn, for_session=for_session)
            return True

    async def _resolve_review(self, accept, *, cancel_turn=False, for_session=False):
        review = self._pending_review
        if review.category == "command":
            valid = command_review_preview(self.server.workspace, review.params) == review.preview
            decisions = review.params.get("availableDecisions")
            decline = "decline" if decisions is None or "decline" in decisions else "cancel"
            decision = "accept" if accept and valid else ("cancel" if cancel_turn or not valid else decline)
        else:
            valid = file_review_preview(self.server.workspace, review.params, review.item, remote=self.remote_review) == review.preview
            decision = "accept" if accept and valid else "cancel"
        self._clear_review()
        if decision == "cancel":
            self.state = "stopping"
        try:
            if review.category == "command":
                await self.server.reply_command_approval(review.request_id, decision)
                if for_session and decision == "accept":
                    self._session_command_approvals.add(command_session_key(review.params))
                self.adapter.send("Command approved." if decision == "accept" else "Command declined.")
            else:
                await self.server.reply_file_approval(review.request_id, decision == "accept")
                self.adapter.send("File change approved locally." if decision == "accept" else "File change cancelled locally.")
            outcome = "session" if for_session and decision == "accept" else ("approved" if decision == "accept" else "cancelled")
            self._queue_approval_notice(review.category, outcome)
        except (ProtocolError, OSError):
            self._fail()

    def _clear_review(self, *, notify=False):
        if notify and self._pending_review is not None:
            self._queue_approval_notice(self._pending_review.category, "resolved")
        if self._review_timeout is not None and self._review_timeout is not asyncio.current_task():
            self._review_timeout.cancel()
        self._review_timeout = None
        self._pending_review = None

    @property
    def has_pending_file_review(self):
        return self._pending_review is not None

    @property
    def remote_review_allows_session(self):
        review = self._pending_review
        return (self.remote_review and review is not None and review.category == "command"
                and review.params.get("kind", "command") == "command"
                and (review.params.get("availableDecisions") is None
                     or "accept" in review.params["availableDecisions"]))

    @property
    def pending_remote_review(self):
        if self.remote_review and self._pending_review is not None:
            return self._pending_review.code, self._pending_review.preview
        return None

    def _queue_approval_notice(self, category, outcome, details=""):
        notice = ApprovalNotice(category, outcome, details)
        if notice not in self._approval_notices and len(self._approval_notices) < 8:
            self._approval_notices.append(notice)

    def drain_approval_notices(self):
        notices = tuple(self._approval_notices)
        self._approval_notices.clear()
        return notices

    async def wait_idle(self, timeout=120):
        await asyncio.wait_for(self._idle.wait(), timeout)
        if self.state != "idle":
            raise ProtocolError("Session is not idle")

    async def close(self):
        self._session_command_approvals.clear()
        if self._event_task is None:
            return
        try:
            async with self._lock:
                if self.state in {"starting", "running"}:
                    await self._stop()
            if self.state in {"starting", "stopping"}:
                await self.wait_idle(timeout=5)
        except (ProtocolError, asyncio.TimeoutError):
            self.server.abort()
        finally:
            self._clear_review()
            self._event_task.cancel()
            await asyncio.gather(self._event_task, return_exceptions=True)
            self.state = "closed"
