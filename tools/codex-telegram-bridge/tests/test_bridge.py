import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from app_server import AppServer, ProtocolError
from bridge import ApprovalNotice, Bridge, Message, MockAdapter, render
from chat_automation import ChatAutomationMock, ChatScope, DirectBusinessMessage
from state import SessionStore, StateError
from check_telegram_bot import ConnectionStatus
from binding import BindingStore, ChatBinding
from reviewed_telegram import SessionInbox, NewConversationRequested, OperatorFinished, OperatorStopped, reviewed_session, run_reviewed_conversation, run_reviewed_prompt, run_session_prompt, run_monitored_prompt


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.workspace = root / "workspace"
        self.state_path = root / "session.sqlite"
        self.workspace.mkdir()
        bin_dir = root / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "codex"
        shutil.copyfile(Path(__file__).with_name("fake_codex.py"), fake)
        fake.chmod(0o700)
        env = patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})
        env.start()
        self.addCleanup(env.stop)

    async def open_bridge(self, resume_id=None):
        server = await self.enterAsyncContext(AppServer(self.workspace))
        adapter = MockAdapter()
        bridge = Bridge(server, adapter, chat_id="chat", operator_id="operator")
        self.addAsyncCleanup(bridge.close)
        await bridge.open(resume_id)
        return bridge, adapter

    async def test_chat_only_disables_inherited_mcp_and_keeps_context(self):
        async with reviewed_session(self.workspace, chat_only=True) as bridge:
            self.assertTrue(bridge.server.chat_only)
            self.assertEqual(await run_session_prompt(bridge, "Explain a pine tree.", "1"), "Reply 1: Explain a pine tree.")
            self.assertEqual(await run_session_prompt(bridge, "And its seeds?", "2"), "Reply 2: And its seeds?")

    async def test_chat_only_refuses_unverified_environment_or_tools(self):
        for condition, value in (("FAKE_CHAT_ENVIRONMENT", "1"), ("FAKE_CHAT_TOOLS", "1"), ("FAKE_WEB_SEARCH", "live")):
            with self.subTest(condition=condition), patch.dict(os.environ, {condition: value}):
                with self.assertRaises(ProtocolError):
                    async with reviewed_session(self.workspace, chat_only=True):
                        self.fail("Chat-only session unexpectedly opened")

    async def test_workspace_agent_uses_scoped_app_server_environment(self):
        for read_only in (False, True):
            with self.subTest(read_only=read_only):
                async with reviewed_session(self.workspace, workspace_agent=True, workspace_read_only=read_only) as bridge:
                    self.assertEqual(bridge.server.workspace, self.workspace)
                    self.assertEqual(bridge.server.workspace_read_only, read_only)
                    self.assertEqual(await run_session_prompt(bridge, "Read the project.", "1"), "Reply 1: Read the project.")

    async def test_workspace_write_refuses_extra_writable_roots_at_startup(self):
        with patch.dict(os.environ, {"FAKE_EXTRA_WRITABLE_ROOT": "1"}):
            with self.assertRaises(ProtocolError):
                async with reviewed_session(self.workspace, workspace_agent=True):
                    self.fail("The broader permission profile unexpectedly opened")

    async def test_workspace_resume_rechecks_scope_and_permissions(self):
        async with reviewed_session(self.workspace, workspace_agent=True, persistent=True) as bridge:
            thread_id = bridge.thread_id
            await run_session_prompt(bridge, "First question.", "1")
        async with reviewed_session(self.workspace, workspace_agent=True, persistent=True, resume_id=thread_id) as bridge:
            self.assertEqual(bridge.thread_id, thread_id)
            self.assertEqual(await run_session_prompt(bridge, "Follow-up.", "2"), "Reply 1: Follow-up.")
        with patch.dict(os.environ, {"FAKE_EXTRA_WRITABLE_ROOT": "1"}):
            with self.assertRaises(ProtocolError):
                async with reviewed_session(self.workspace, workspace_agent=True, persistent=True, resume_id=thread_id):
                    self.fail("Resume unexpectedly allowed broader permissions")

    async def test_workspace_network_requires_verified_proxy_and_exact_host_scope(self):
        async with reviewed_session(self.workspace, workspace_agent=True, network_hosts=("github.com",)) as bridge:
            self.assertEqual(bridge.server.network_hosts, ("github.com",))
            self.assertEqual(await run_session_prompt(bridge, "Read the project.", "1"), "Reply 1: Read the project.")
        for flag in ("FAKE_NO_PROXY", "FAKE_EXTRA_NETWORK_DOMAIN", "FAKE_MANAGED_NETWORK"):
            with self.subTest(flag=flag), patch.dict(os.environ, {flag: "1"}):
                with self.assertRaises(ProtocolError):
                    async with reviewed_session(self.workspace, workspace_agent=True, network_hosts=("github.com",)):
                        self.fail("An unverified network profile opened")
        with self.assertRaises(ProtocolError):
            async with reviewed_session(self.workspace, workspace_agent=True, network_hosts=("*",)):
                self.fail("A wildcard network profile opened")

    @asynccontextmanager
    async def persistent_bridge(self, resume_id=None, *, chat_id="chat", operator_id="operator"):
        with SessionStore(self.state_path) as store:
            async with AppServer(self.workspace) as server:
                adapter = MockAdapter()
                bridge = Bridge(server, adapter, chat_id=chat_id, operator_id=operator_id, store=store)
                try:
                    await bridge.open(resume_id)
                    yield bridge, adapter
                finally:
                    await bridge.close()

    @staticmethod
    def message(text, id="1", **changes):
        fields = dict(chat_id="chat", operator_id="operator", message_id=id, text=text, direct=True)
        fields.update(changes)
        return Message(**fields)

    async def test_authorization_and_continuity(self):
        bridge, adapter = await self.open_bridge()
        for message in (
            self.message("/prompt forbidden", operator_id="other"),
            self.message("/prompt forbidden", chat_id="other"),
            self.message("/prompt forbidden", direct=False),
            self.message("/prompt forbidden", id=""),
            self.message("unrelated chat", id="unrelated"),
        ):
            await bridge.receive(message)
        self.assertEqual(adapter.messages, ["Session ready."])
        prompt = self.message("/prompt hello")
        await bridge.receive(prompt)
        await bridge.wait_idle(2)
        await bridge.receive(prompt)
        await bridge.receive(self.message("/prompt follow-up", id="2"))
        await bridge.wait_idle(2)
        self.assertEqual(adapter.messages, [
            "Session ready.", "Turn started.", "Working", "Reply 1: hello", "Turn completed.",
            "Turn started.", "Working", "Reply 2: follow-up", "Turn completed.",
        ])

    async def test_interrupt_and_busy_state(self):
        bridge, adapter = await self.open_bridge()
        await bridge.receive(self.message("/prompt hold"))
        await bridge.receive(self.message("/prompt blocked", id="2"))
        await bridge.receive(self.message("/status", id="3"))
        await bridge.receive(self.message("/stop", id="4"))
        await bridge.wait_idle(2)
        self.assertIn("Session unavailable or busy.", adapter.messages)
        self.assertIn("Session: starting.", adapter.messages)
        self.assertIn("Interrupt queued until turn starts.", adapter.messages)
        self.assertIn("Interrupt requested.", adapter.messages)
        self.assertIn("Turn interrupted.", adapter.messages)
        await bridge.receive(self.message("/prompt next", id="5"))
        await bridge.wait_idle(2)
        self.assertIn("Reply 2: next", adapter.messages)

    async def test_approval_requests_fail_closed(self):
        bridge, adapter = await self.open_bridge()
        for index, kind in enumerate(("command", "file", "permission", "unknown")):
            await bridge.receive(self.message("/prompt " + kind, id=str(index)))
            await bridge.wait_idle(2)
        self.assertEqual(adapter.messages.count("App Server request rejected by local prototype."), 4)
        self.assertEqual(adapter.messages.count("Turn interrupted."), 4)
        self.assertNotIn("SECRET", " ".join(adapter.messages))
        await bridge.receive(self.message("/approve", id="4"))
        self.assertEqual(bridge.state, "idle")

    async def open_local_review_bridge(self):
        server = await self.enterAsyncContext(AppServer(self.workspace, review_file_changes=True))
        adapter = MockAdapter()
        reviews = []
        ready = asyncio.Event()

        def display(text):
            reviews.append(text)
            ready.set()

        bridge = Bridge(server, adapter, chat_id="chat", operator_id="operator", local_review=display)
        self.addAsyncCleanup(bridge.close)
        await bridge.open()
        return bridge, adapter, reviews, ready

    async def test_local_file_review_requires_matching_terminal_action(self):
        bridge, adapter, reviews, ready = await self.open_local_review_bridge()
        await bridge.receive(self.message("/prompt review-accept"))
        await asyncio.wait_for(ready.wait(), 2)
        code = bridge._pending_review.code
        self.assertIn("SYNTHETIC FILE CONTENT", reviews[0])
        self.assertNotIn("SYNTHETIC FILE CONTENT", " ".join(adapter.messages))
        await bridge.receive(self.message("/review-accept " + code, id="2"))
        self.assertIsNotNone(bridge._pending_review)
        self.assertFalse(await bridge.decide_local_file_review("wrong", accept=True))
        self.assertTrue(await bridge.decide_local_file_review(code, accept=True))
        await bridge.wait_idle(2)
        self.assertIn("File change approved locally.", adapter.messages)
        self.assertIn("Turn completed.", adapter.messages)
        self.assertEqual(bridge.drain_approval_notices(), (
            ApprovalNotice("file", "pending"), ApprovalNotice("file", "approved"),
        ))
        self.assertFalse(await bridge.decide_local_file_review(code, accept=True))

    async def test_local_file_review_stop_cancels_pending_request(self):
        bridge, adapter, _, ready = await self.open_local_review_bridge()
        await bridge.receive(self.message("/prompt review-cancel"))
        await asyncio.wait_for(ready.wait(), 2)
        await bridge.receive(self.message("/stop", id="2"))
        await bridge.wait_idle(2)
        self.assertIn("File change cancelled locally.", adapter.messages)
        self.assertIn("Turn interrupted.", adapter.messages)
        self.assertEqual(bridge.drain_approval_notices(), (
            ApprovalNotice("file", "pending"), ApprovalNotice("file", "cancelled"),
        ))

    async def test_local_file_review_rejects_outside_path_and_persistent_grant(self):
        bridge, adapter, reviews, ready = await self.open_local_review_bridge()
        for index, prompt in enumerate(("review-outside", "review-grant", "command")):
            await bridge.receive(self.message("/prompt " + prompt, id=str(index)))
            await bridge.wait_idle(2)
        self.assertFalse(ready.is_set())
        self.assertEqual(reviews, [])
        self.assertEqual(adapter.messages.count("App Server request rejected by local prototype."), 3)

    async def test_disconnect_fails_session(self):
        bridge, adapter = await self.open_bridge()
        await bridge.receive(self.message("/prompt disconnect"))
        with self.assertRaises(ProtocolError):
            await bridge.wait_idle(2)
        self.assertEqual(bridge.state, "failed")
        await bridge.receive(self.message("/prompt retry", id="2"))
        self.assertIn("Session unavailable or busy.", adapter.messages)

    async def test_reviewed_prompt_uses_ephemeral_thread_and_returns_completed_text(self):
        answer = await run_reviewed_prompt(self.workspace, "synthetic question")
        self.assertEqual(answer, "Reply 1: synthetic question")
        with patch.dict(os.environ, {"FAKE_PERSISTED": "1"}):
            with self.assertRaises(ProtocolError):
                await run_reviewed_prompt(self.workspace, "blocked prompt")

    async def test_reviewed_follow_up_reuses_ephemeral_thread(self):
        async with reviewed_session(self.workspace) as bridge:
            thread_id = bridge.thread_id
            first = await run_session_prompt(bridge, "first", "1")
            second = await run_session_prompt(bridge, "second", "2")
            self.assertEqual((first, second), ("Reply 1: first", "Reply 2: second"))
            self.assertEqual(bridge.thread_id, thread_id)

    async def test_long_final_answer_reaches_telegram_layer_without_old_truncation(self):
        async with reviewed_session(self.workspace) as bridge:
            prompt = "a" * 4096
            answer = await run_session_prompt(bridge, prompt, "1")
            self.assertEqual(answer, "Reply 1: " + prompt)

    async def test_stop_with_queued_messages_discards_them_and_allows_next_prompt(self):
        def message(number, text):
            return {"update_id": number, "business_message": {
                "business_connection_id": "test-connection", "message_id": number, "date": 1001,
                "from": {"id": 22, "is_bot": False}, "chat": {"id": 22, "type": "private"}, "text": text,
            }}

        polls = iter([[message(8, "hold")], [],
                      [message(9, "discard one"), message(10, "discard two")],
                      [message(11, "/stop")], [message(12, "after stop")]])
        sent = []
        status = ConnectionStatus(True, True, ())

        def post(_token, _method, payload):
            sent.append(payload["text"])
            return {**payload, "chat": {"id": 22}, "message_id": 100 + len(sent)}

        root = self.workspace.parent
        with (BindingStore(root / "binding", root / "keys") as store,
              patch("reviewed_telegram.check_bot_identity", return_value=(123, "synthetic_bot", True)),
              patch("reviewed_telegram._request", side_effect=[{"url": ""}, []]),
              patch("reviewed_telegram._discard_pending_updates", return_value=(7, 7)),
              patch("reviewed_telegram._poll", side_effect=lambda *args, **kwargs: next(polls, [])),
              patch("reviewed_telegram._connection_identity", return_value=(11, status)),
              patch("reviewed_telegram._connection_status", return_value=status),
              patch("reviewed_telegram._post", side_effect=post),
              patch("reviewed_telegram._STOP_POLL_SECONDS", 0.01),
              patch("builtins.input", return_value="CONSENT"), patch("builtins.print")):
            store.save(ChatBinding(123, 11, "test-connection", 22, 22, 7))
            await asyncio.wait_for(run_reviewed_conversation("synthetic-token", self.workspace, 1,
                                                            binding_store=store, chat_only=True), timeout=5)
            self.assertEqual(store.load().last_message_id, 12)
        self.assertEqual(sent, ["Codex: ход остановлен, очередь очищена.", "Reply 2: after stop",
                                "Сессия Codex завершена: достигнут лимит ответов."])

    async def test_unlimited_agent_passes_fifty_replies_and_quits_cleanly(self):
        status = ConnectionStatus(True, True, ())
        replies = []
        issued = 0
        control_stage = 0
        status_sent = False

        def message(number, text):
            return {"update_id": number, "business_message": {
                "business_connection_id": "test-connection", "message_id": number, "date": 1001,
                "from": {"id": 22, "is_bot": False}, "chat": {"id": 22, "type": "private"}, "text": text,
            }}

        def poll(*_args, **_kwargs):
            nonlocal issued, control_stage
            if issued == len(replies) and issued < 55:
                issued += 1
                return [message(7 + issued, "question")]
            if len(replies) == 55 and control_stage == 0:
                control_stage = 1
                return [message(63, "/status")]
            if status_sent and control_stage == 1:
                control_stage = 2
                return [message(64, "/quit")]
            return []

        def post(_token, method, payload):
            nonlocal status_sent
            if method == "sendChatAction":
                return True
            if payload["text"].startswith("Reply "):
                replies.append(payload["text"])
            if "Ответов за эту сессию" in payload["text"]:
                self.assertIn("55/∞", payload["text"])
                self.assertIn("без лимита", payload["text"])
                status_sent = True
            return {**payload, "chat": {"id": 22}, "message_id": 100 + len(replies)}

        root = self.workspace.parent
        with (BindingStore(root / "binding", root / "keys") as store,
              patch("reviewed_telegram.check_bot_identity", return_value=(123, "synthetic_bot", True)),
              patch("reviewed_telegram._request", side_effect=[{"url": ""}, []]),
              patch("reviewed_telegram._discard_pending_updates", return_value=(7, 7)),
              patch("reviewed_telegram._poll", side_effect=poll),
              patch("reviewed_telegram._connection_identity", return_value=(11, status)),
              patch("reviewed_telegram._connection_status", return_value=status),
              patch("reviewed_telegram._post", side_effect=post),
              patch("reviewed_telegram.TelegramStatusPanel") as panel,
              patch("reviewed_telegram.run_session_prompt", wraps=run_session_prompt) as prompt,
              patch("builtins.input", return_value="CONSENT"), patch("builtins.print")):
            store.save(ChatBinding(123, 11, "test-connection", 22, 22, 7))
            with self.assertRaises(OperatorFinished):
                await asyncio.wait_for(run_reviewed_conversation("synthetic-token", self.workspace, 20,
                                                                binding_store=store, workspace_agent=True,
                                                                resume=True, unlimited=True), timeout=15)
            self.assertEqual(len(replies), 55)
            self.assertTrue(status_sent)
            self.assertEqual(store.load().last_message_id, 63)
            self.assertFalse(store.load().conversation.pending)
            self.assertTrue(all(call.kwargs["timeout"] is None for call in prompt.await_args_list))
            panel.return_value.close.assert_called_once()

    async def test_project_conversations_resume_their_own_thread_with_selected_model(self):
        root = self.workspace.parent
        second = root / "second-project"
        second.mkdir()
        status = ConnectionStatus(True, True, ())
        with BindingStore(root / "binding", root / "keys") as store:
            store.save(ChatBinding(123, 11, "test-connection", 22, 22, 7))
            for number, workspace, thread_id, resuming, model in (
                    (8, self.workspace, "first-thread", False, "model-one"),
                    (9, second, "second-thread", False, "model-two"),
                    (10, self.workspace, "first-thread", True, "model-other")):
                message = {"update_id": number, "business_message": {
                    "business_connection_id": "test-connection", "message_id": number, "date": 1001,
                    "from": {"id": 22, "is_bot": False}, "chat": {"id": 22, "type": "private"}, "text": "question",
                }}
                polls = iter([[message]])
                sent = []

                def post(_token, method, payload):
                    if method == "sendChatAction":
                        return True
                    sent.append(payload["text"])
                    return {**payload, "chat": {"id": 22}, "message_id": 100 + len(sent)}

                with (self.subTest(workspace=workspace, model=model),
                      patch.dict(os.environ, {"FAKE_THREAD_ID": thread_id, "FAKE_REQUIRE_RESUME": "1" if resuming else ""}),
                      patch("reviewed_telegram.check_bot_identity", return_value=(123, "synthetic_bot", True)),
                      patch("reviewed_telegram._request", side_effect=[{"url": ""}, []]),
                      patch("reviewed_telegram._discard_pending_updates", return_value=(number - 1, number - 1)),
                      patch("reviewed_telegram._poll", side_effect=lambda *args, **kwargs: next(polls, [])),
                      patch("reviewed_telegram._connection_identity", return_value=(11, status)),
                      patch("reviewed_telegram._connection_status", return_value=status),
                      patch("reviewed_telegram._post", side_effect=post),
                      patch("reviewed_telegram.TelegramStatusPanel"),
                      patch("builtins.input", return_value="CONSENT"), patch("builtins.print")):
                    await run_reviewed_conversation("synthetic-token", workspace, 1, binding_store=store,
                                                    workspace_agent=True, resume=True, model=model)
                    saved = store.load().conversation_for(workspace)
                    self.assertEqual(saved.thread_id, thread_id)
                    self.assertEqual(saved.model, model)
                    self.assertFalse(saved.pending)
                    self.assertIn("Reply 1: question", sent)
            self.assertEqual(store.load().conversation_for(second).thread_id, "second-thread")

    async def test_late_status_quota_response_does_not_break_codex_thread(self):
        with (patch.dict(os.environ, {"FAKE_SLOW_RATE_LIMITS": "1"}),
              patch("app_server._RATE_LIMIT_READ_TIMEOUT_SECONDS", 0.01)):
            async with reviewed_session(self.workspace, workspace_agent=True) as bridge:
                await bridge.read_rate_limits()
                self.assertIsNone(bridge.rate_limits)
                self.assertEqual(await run_session_prompt(bridge, "synthetic input", "1"), "Reply 1: synthetic input")
                self.assertFalse(bridge.server.failed)

    async def test_agent_status_panel_lifecycle_with_real_fake_server_and_quit(self):
        def message(number, text):
            return {"update_id": number, "business_message": {
                "business_connection_id": "test-connection", "message_id": number, "date": 1001,
                "from": {"id": 22, "is_bot": False}, "chat": {"id": 22, "type": "private"}, "text": text,
            }}

        initial = iter([[message(8, "/start")], [], [message(9, "hold")], []])
        operations = []
        quit_sent = False

        def poll(*_args, **_kwargs):
            nonlocal quit_sent
            try:
                return next(initial)
            except StopIteration:
                if not quit_sent and any(method == "editMessageText" and "контекст 25%" in payload["text"]
                                         for method, payload in operations):
                    quit_sent = True
                    return [message(10, "/quit")]
                return []

        def post(_token, method, payload):
            operations.append((method, payload))
            if method == "pinChatMessage":
                self.assertEqual(store.load().status_message_id, 101)
                return True
            if method == "unpinChatMessage":
                self.assertEqual(payload["message_id"], 101)
                return True
            if method == "editMessageText":
                return {**payload, "chat": {"id": 22}}
            message_id = 101 if payload["text"].startswith("🟢 Codex") else 102
            return {**payload, "chat": {"id": 22}, "message_id": message_id}

        status = ConnectionStatus(True, True, ())
        root = self.workspace.parent
        with (BindingStore(root / "binding", root / "keys") as store,
              patch("reviewed_telegram.check_bot_identity", return_value=(123, "synthetic_bot", True)),
              patch("reviewed_telegram._request", side_effect=[{"url": ""}, []]),
              patch("reviewed_telegram._discard_pending_updates", return_value=(7, 7)),
              patch("reviewed_telegram._poll", side_effect=poll),
              patch("reviewed_telegram._connection_identity", return_value=(11, status)),
              patch("reviewed_telegram._connection_status", return_value=status),
              patch("reviewed_telegram._post", side_effect=post),
              patch("reviewed_telegram._STOP_POLL_SECONDS", 0.05),
              patch("builtins.input", return_value="CONSENT"), patch("builtins.print")):
            store.save(ChatBinding(123, 11, "test-connection", 22, 22, 7))
            with self.assertRaises(OperatorFinished):
                await asyncio.wait_for(run_reviewed_conversation("synthetic-token", self.workspace, 2,
                                                                binding_store=store, workspace_agent=True), timeout=10)
            self.assertIsNone(store.load().status_message_id)
        methods = [method for method, _ in operations]
        self.assertEqual(methods.count("pinChatMessage"), 2)
        self.assertEqual(methods.count("unpinChatMessage"), 1)
        self.assertEqual(methods.count("sendMessage"), 2)
        self.assertIn("synthetic-model", operations[0][1]["text"])
        self.assertIn("Лимит 5ч", operations[0][1]["text"])
        self.assertEqual(operations[-1][1]["text"], "⚪ Codex · Сессия завершена.")

    async def test_cancelled_idle_agent_unpins_status_panel(self):
        operations = []
        polling = asyncio.Event()
        loop = asyncio.get_running_loop()
        status = ConnectionStatus(True, True, ())

        def poll(*_args, **_kwargs):
            loop.call_soon_threadsafe(polling.set)
            return []

        def post(_token, method, payload):
            operations.append((method, payload))
            if method in {"pinChatMessage", "unpinChatMessage"}:
                return True
            return {**payload, "chat": {"id": 22}, "message_id": 101}

        root = self.workspace.parent
        with (BindingStore(root / "binding", root / "keys") as store,
              patch("reviewed_telegram.check_bot_identity", return_value=(123, "synthetic_bot", True)),
              patch("reviewed_telegram._request", side_effect=[{"url": ""}, []]),
              patch("reviewed_telegram._discard_pending_updates", return_value=(7, 7)),
              patch("reviewed_telegram._poll", side_effect=poll),
              patch("reviewed_telegram._connection_identity", return_value=(11, status)),
              patch("reviewed_telegram._connection_status", return_value=status),
              patch("reviewed_telegram._post", side_effect=post),
              patch("builtins.input", return_value="CONSENT"), patch("builtins.print")):
            store.save(ChatBinding(123, 11, "test-connection", 22, 22, 7))
            task = asyncio.create_task(run_reviewed_conversation("synthetic-token", self.workspace, 2,
                                                                binding_store=store, workspace_agent=True))
            try:
                await asyncio.wait_for(polling.wait(), timeout=5)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertIsNone(store.load().status_message_id)
        methods = [method for method, _ in operations]
        self.assertEqual(methods, ["sendMessage", "pinChatMessage", "unpinChatMessage", "editMessageText"])

    async def test_bound_telegram_stop_interrupts_active_reviewed_turn(self):
        anchor = DirectBusinessMessage("test-connection", 22, 22, 1, 7, "CODEX REQUEST test hold")
        stop = {"update_id": 8, "business_message": {
            "business_connection_id": "test-connection", "message_id": 2, "date": 1001,
            "from": {"id": 22, "is_bot": False}, "chat": {"id": 22, "type": "private"}, "text": "/stop",
        }}
        async with reviewed_session(self.workspace) as bridge:
            with (patch("reviewed_telegram._poll", return_value=[stop]),
                  patch("reviewed_telegram._STOP_POLL_SECONDS", 0.01)):
                with self.assertRaises(OperatorStopped):
                    await run_monitored_prompt("synthetic-token", bridge, anchor, "hold", time.monotonic() + 5, anchor)
            self.assertEqual(bridge.state, "idle")
            self.assertIn("Turn interrupted.", bridge.adapter.messages)
            answer = await run_session_prompt(bridge, "continue after stop", "3")
            self.assertEqual(answer, "Reply 2: continue after stop")

    async def test_connection_revocation_interrupts_active_reviewed_turn(self):
        anchor = DirectBusinessMessage("test-connection", 22, 22, 1, 7, "CODEX REQUEST test hold")
        revoked = {"update_id": 8, "business_connection": {"is_enabled": False}}
        async with reviewed_session(self.workspace) as bridge:
            with (patch("reviewed_telegram._poll", return_value=[revoked]),
                  patch("reviewed_telegram._STOP_POLL_SECONDS", 0.01)):
                from check_telegram_bot import BotCheckError
                with self.assertRaises(BotCheckError):
                    await run_monitored_prompt("synthetic-token", bridge, anchor, "hold", time.monotonic() + 5, anchor)
            self.assertEqual(bridge.state, "closed")
            self.assertIn("Turn interrupted.", bridge.adapter.messages)

    async def test_telegram_notices_for_pending_and_cancelled_local_review(self):
        anchor = DirectBusinessMessage("test-connection", 22, 22, 1, 7, "synthetic request")
        sent = []

        def fake_send(token, method, params):
            sent.append(params)
            return {"business_connection_id": params["business_connection_id"], "chat": {"id": params["chat_id"]},
                    "message_id": len(sent), "text": params["text"]}

        async def local_cancel(bridge):
            if bridge.has_pending_file_review:
                await bridge.decide_local_file_review(bridge._pending_review.code, accept=False)

        with patch("builtins.print"):
            async with reviewed_session(self.workspace, review_file_changes=True) as bridge:
                with (patch("reviewed_telegram._poll", return_value=[]),
                      patch("reviewed_telegram._connection_status", return_value=ConnectionStatus(True, True, ())),
                      patch("reviewed_telegram._post", side_effect=fake_send),
                      patch("reviewed_telegram._poll_local_file_review", side_effect=local_cancel),
                      patch("reviewed_telegram._STOP_POLL_SECONDS", 0.01)):
                    with self.assertRaises(OperatorStopped):
                        await run_monitored_prompt("synthetic-token", bridge, anchor, "review-cancel", time.monotonic() + 5, anchor)
                self.assertEqual(bridge.state, "idle")
        self.assertEqual(len(sent), 2)
        self.assertIn("требуется локальное согласование", sent[0]["text"])
        self.assertIn("отменено локально", sent[1]["text"])
        self.assertNotIn("SYNTHETIC FILE CONTENT", str(sent))
        self.assertTrue(all(item["chat_id"] == 22 for item in sent))

    async def test_telegram_command_approval_accept_decline_and_stop(self):
        anchor = DirectBusinessMessage("test-connection", 22, 22, 1, 7, "synthetic request")
        for action in ("approve", "deny", "stop"):
            with self.subTest(action=action):
                updates, sent = [], []

                def message(text, number, operator=22):
                    return {"update_id": number, "business_message": {
                        "business_connection_id": "test-connection", "message_id": number,
                        "date": 1, "chat": {"id": operator, "type": "private"},
                        "from": {"id": operator, "is_bot": False}, "text": text,
                    }}

                def poll(*_args, **_kwargs):
                    result = updates.copy()
                    updates.clear()
                    return result

                def send(_token, _method, payload):
                    sent.append(payload["text"])
                    code = re.search(r"cx:([0-9a-f]{8}):approve", str(payload.get("reply_markup", {})))
                    if code:
                        updates.extend([message(f"/approve {code[1]}", 8),
                                        message(f"/approve {code[1]}", 12, operator=33),
                                        message("/approve wrong", 13),
                                        message("/stop" if action == "stop" else f"/{action} {code[1]}", 14)])
                    return {**payload, "chat": {"id": 22}, "message_id": 10 + len(sent)}

                async with reviewed_session(self.workspace, workspace_agent=True) as bridge:
                    with (patch("reviewed_telegram._poll", side_effect=poll),
                          patch("reviewed_telegram._connection_status", return_value=ConnectionStatus(True, True, ())),
                          patch("reviewed_telegram._post", side_effect=send),
                          patch("reviewed_telegram._STOP_POLL_SECONDS", 0.01)):
                        prompt = {"approve": "command-accept", "deny": "command-deny", "stop": "command-stop"}[action]
                        task = run_monitored_prompt("synthetic-token", bridge, anchor, prompt,
                                                    time.monotonic() + 5, anchor, remote_review=True)
                        if action == "stop":
                            with self.assertRaises(OperatorStopped):
                                await task
                        else:
                            self.assertEqual(await task, "Command approved." if action == "approve" else "Command declined.")
                        self.assertEqual(bridge.state, "idle")
                        self.assertIsNone(bridge.pending_remote_review)
                self.assertIn("git init", sent[0])
                self.assertIn(str(self.workspace), sent[0])
                self.assertIn("вне песочницы", sent[0])
                self.assertIn("разрешено один раз" if action == "approve" else "отклонено", sent[1])

    async def test_command_inline_buttons_dispatch_native_decisions_and_clear_markup(self):
        anchor = DirectBusinessMessage("test-connection", 22, 22, 1, 7, "synthetic request")
        binding = ChatBinding(123, 11, "test-connection", 22, 22, 1)
        for category, action in (("command", "approve"), ("command", "deny"), ("command", "session"),
                                 ("file", "approve"), ("file", "deny")):
            with self.subTest(category=category, action=action):
                updates, operations = [], []

                def poll(*_args, **_kwargs):
                    result = updates.copy()
                    updates.clear()
                    return result

                def post(_token, method, payload):
                    operations.append((method, payload))
                    if method == "sendChatAction" or method == "answerCallbackQuery":
                        return True
                    if method == "editMessageReplyMarkup":
                        return {**payload, "chat": {"id": 22}}
                    keyboard = payload.get("reply_markup", {}).get("inline_keyboard")
                    if keyboard:
                        data = next(button["callback_data"] for row in keyboard for button in row
                                    if button["callback_data"].endswith(":" + action))
                        updates.append({"update_id": 20, "callback_query": {
                            "id": "synthetic-query", "from": {"id": 22, "is_bot": False},
                            "message": {"business_connection_id": "test-connection", "message_id": 10,
                                        "from": {"id": 11, "is_bot": False}, "sender_business_bot": {"id": 123},
                                        "chat": {"id": 22, "type": "private"}},
                            "data": data,
                        }})
                        command = next(entity for entity in payload["entities"] if entity["type"] == "pre")
                        start = command["offset"] * 2
                        end = start + command["length"] * 2
                        rendered_command = payload["text"].encode("utf-16-le")[start:end].decode("utf-16-le")
                        if category == "command":
                            self.assertEqual(rendered_command, "/bin/bash -c 'git init'")
                            self.assertNotIn('"command":', payload["text"])
                        else:
                            self.assertIn("SYNTHETIC FILE CONTENT", rendered_command)
                            self.assertFalse(any(button["callback_data"].endswith(":session")
                                                 for row in keyboard for button in row))
                        self.assertNotIn("/approve", payload["text"])
                    return {**payload, "chat": {"id": 22}, "message_id": 10}

                async with reviewed_session(self.workspace, workspace_agent=True, workspace_read_only=category == "file") as bridge:
                    with (patch("reviewed_telegram._poll", side_effect=poll),
                          patch("reviewed_telegram._connection_status", return_value=ConnectionStatus(True, True, ())),
                          patch("reviewed_telegram._connection_identity", return_value=(11, ConnectionStatus(True, True, ()))),
                          patch("reviewed_telegram._post", side_effect=post),
                          patch("reviewed_telegram._STOP_POLL_SECONDS", 0.01)):
                        inbox = SessionInbox(binding, 7, time.monotonic() + 5)
                        prompt = ({"approve": "command-accept", "deny": "command-deny", "session": "command-session"}[action]
                                  if category == "command" else "review-accept" if action == "approve" else "review-cancel")
                        task = run_monitored_prompt("synthetic-token", bridge, anchor, prompt,
                                                    time.monotonic() + 5, anchor, remote_review=True,
                                                    binding=binding, inbox=inbox)
                        if category == "file" and action == "deny":
                            with self.assertRaises(OperatorStopped):
                                await task
                        else:
                            answer = await task
                            expected = "File review accepted." if category == "file" else (
                                "Command declined." if action == "deny" else "Command approved.")
                            self.assertEqual(answer, expected)
                        self.assertIsNone(inbox.active_approval)
                        self.assertIsNone(bridge.pending_remote_review)
                methods = [method for method, _ in operations]
                self.assertIn("answerCallbackQuery", methods)
                self.assertEqual(methods.count("editMessageReplyMarkup"), 1)
                if action == "session":
                    self.assertTrue(any("разрешение запомнено" in payload.get("text", "")
                                        for _, payload in operations))

    async def test_session_command_permission_reuses_exact_scope_and_is_cleared_on_close(self):
        async with reviewed_session(self.workspace, workspace_agent=True) as bridge:
            async def begin(prompt, message_id):
                await bridge.receive(Message("local-reviewed-request", "operator", message_id,
                                             "/prompt " + prompt, direct=True))
                for _ in range(100):
                    if bridge.pending_remote_review is not None or bridge.state == "idle":
                        break
                    await asyncio.sleep(0.01)

            await begin("command-session", "1")
            self.assertTrue(bridge.remote_review_allows_session)
            code = bridge.pending_remote_review[0]
            self.assertTrue(await bridge.decide_local_file_review(code, accept=True, for_session=True))
            await bridge.wait_idle(timeout=5)
            bridge.drain_approval_notices()

            await begin("command-session", "2")
            self.assertIsNone(bridge.pending_remote_review)
            await bridge.wait_idle(timeout=5)
            self.assertIn(ApprovalNotice("command", "session_reused").outcome,
                          [notice.outcome for notice in bridge.drain_approval_notices()])

            await begin("command-expanded", "3")
            self.assertIsNotNone(bridge.pending_remote_review)
            await bridge.decide_local_file_review(bridge.pending_remote_review[0], accept=True)
            await bridge.wait_idle(timeout=5)

            await begin("command-human", "4")
            self.assertIsNotNone(bridge.pending_remote_review)
            self.assertFalse(bridge.remote_review_allows_session)
            await bridge.decide_local_file_review(bridge.pending_remote_review[0], accept=True)
            await bridge.wait_idle(timeout=5)
        self.assertEqual(bridge._session_command_approvals, set())

        async with reviewed_session(self.workspace, workspace_agent=True) as fresh:
            await fresh.receive(Message("local-reviewed-request", "operator", "1", "/prompt command-stop", direct=True))
            for _ in range(100):
                if fresh.pending_remote_review is not None:
                    break
                await asyncio.sleep(0.01)
            self.assertIsNotNone(fresh.pending_remote_review)
            await fresh.decide_local_file_review(fresh.pending_remote_review[0], accept=False, cancel_turn=True)
            await fresh.wait_idle(timeout=5)

    async def test_session_decision_cannot_expand_a_file_approval(self):
        async with reviewed_session(self.workspace, workspace_agent=True, workspace_read_only=True) as bridge:
            await bridge.receive(Message("local-reviewed-request", "operator", "1", "/prompt review-cancel", direct=True))
            for _ in range(100):
                if bridge.pending_remote_review is not None:
                    break
                await asyncio.sleep(0.01)
            self.assertIsNotNone(bridge.pending_remote_review)
            code = bridge.pending_remote_review[0]
            self.assertFalse(await bridge.decide_local_file_review(code, accept=True, for_session=True))
            self.assertIsNotNone(bridge.pending_remote_review)
            self.assertTrue(await bridge.decide_local_file_review(code, accept=False))
            await bridge.wait_idle(timeout=5)

    async def test_command_review_timeout_cancels_pending_native_request(self):
        async with reviewed_session(self.workspace, workspace_agent=True) as bridge:
            async def expire_now(code):
                await asyncio.sleep(0)
                await bridge.decide_local_file_review(code, accept=False, cancel_turn=True)

            with patch.object(bridge, "_expire_review", side_effect=expire_now):
                await bridge.receive(Message("local-reviewed-request", "operator", "1", "/prompt command-stop", direct=True))
                await bridge.wait_idle(timeout=5)
            self.assertIsNone(bridge.pending_remote_review)
            self.assertIn("Turn interrupted.", bridge.adapter.messages)

    async def test_workspace_file_review_accepts_fresh_decision_from_bound_chat(self):
        anchor = DirectBusinessMessage("test-connection", 22, 22, 1, 7, "synthetic request")
        for action in ("approve", "deny"):
            with self.subTest(action=action):
                pending, sent = [], []

                def decision(command, message_id, update_id, operator=22):
                    return {"update_id": update_id, "business_message": {
                        "business_connection_id": "test-connection", "message_id": message_id,
                        "chat": {"type": "private", "id": operator}, "from": {"id": operator, "is_bot": False},
                        "date": 1, "text": command,
                    }}

                def poll(*_args, **_kwargs):
                    updates = pending.copy()
                    pending.clear()
                    return updates

                def send(_token, _method, payload):
                    sent.append(payload["text"])
                    code = re.search(r"cx:([0-9a-f]{8}):approve", str(payload.get("reply_markup", {})))
                    if code:
                        pending.extend([decision(f"/approve {code[1]}", 9, 8),
                                        decision(f"/approve {code[1]}", 11, 9, operator=33),
                                        decision(f"/{action} {code[1]}", 12, 10)])
                    return {**payload, "chat": {"id": 22}, "message_id": 9 + len(sent)}

                async with reviewed_session(self.workspace, workspace_agent=True, workspace_read_only=True) as bridge:
                    with (patch("reviewed_telegram._poll", side_effect=poll),
                          patch("reviewed_telegram._connection_status", return_value=ConnectionStatus(True, True, ())),
                          patch("reviewed_telegram._post", side_effect=send),
                          patch("reviewed_telegram._STOP_POLL_SECONDS", 0.01)):
                        args = ("synthetic-token", bridge, anchor, "review-accept" if action == "approve" else "review-cancel",
                                time.monotonic() + 5, anchor)
                        if action == "approve":
                            self.assertEqual(await run_monitored_prompt(*args, remote_review=True), "File review accepted.")
                        else:
                            with self.assertRaises(OperatorStopped):
                                await run_monitored_prompt(*args, remote_review=True)
                self.assertIn("SYNTHETIC FILE CONTENT", sent[0])
                self.assertIn("согласовано" if action == "approve" else "отменено", sent[1])

    async def test_telegram_notice_for_declined_command_on_completed_interrupt(self):
        anchor = DirectBusinessMessage("test-connection", 22, 22, 1, 7, "synthetic request")
        async with reviewed_session(self.workspace) as bridge:
            with (patch("reviewed_telegram._poll", return_value=[]),
                  patch("reviewed_telegram._send_approval_notice") as notice,
                  patch("reviewed_telegram._STOP_POLL_SECONDS", 0.01)):
                with self.assertRaises(OperatorStopped):
                    await run_monitored_prompt("synthetic-token", bridge, anchor, "command", time.monotonic() + 5, anchor)
            self.assertEqual(bridge.state, "idle")
            self.assertEqual(notice.call_count, 1)
            self.assertEqual(notice.call_args.args[2], ApprovalNotice("command", "declined"))

    async def test_telegram_decline_reports_the_requested_command_and_reason(self):
        anchor = DirectBusinessMessage("test-connection", 22, 22, 1, 7, "synthetic request")
        sent = []

        def fake_send(_token, _method, payload):
            sent.append(payload["text"])
            return {**payload, "chat": {"id": 22}, "message_id": 9}

        async with reviewed_session(self.workspace, workspace_agent=True) as bridge:
            with (patch("reviewed_telegram._poll", return_value=[]),
                  patch("reviewed_telegram._connection_status", return_value=ConnectionStatus(True, True, ())),
                  patch("reviewed_telegram._post", side_effect=fake_send),
                  patch("reviewed_telegram._STOP_POLL_SECONDS", 0.01)):
                with self.assertRaises(OperatorStopped):
                    await run_monitored_prompt("synthetic-token", bridge, anchor, "command-detail", time.monotonic() + 5, anchor)
            self.assertEqual(bridge.state, "idle")
        self.assertEqual(len(sent), 1)
        self.assertIn("git ls-remote https://example.test/fixture.git", sent[0])
        self.assertIn("Network access is required", sent[0])
        self.assertIn("example.test (https)", sent[0])
        self.assertNotIn("SECRET", sent[0])

    async def test_typing_is_refreshed_until_the_turn_stops(self):
        anchor = DirectBusinessMessage("test-connection", 22, 22, 1, 7, "synthetic request")
        stop = {"update_id": 8, "business_message": {"business_connection_id": "test-connection",
                "message_id": 2, "date": 1, "from": {"id": 22, "is_bot": False},
                "chat": {"id": 22, "type": "private"}, "text": "/stop"}}
        async with reviewed_session(self.workspace) as bridge:
            with (patch("reviewed_telegram._poll", side_effect=[[], [], [stop]]),
                  patch("reviewed_telegram._connection_status", return_value=ConnectionStatus(True, True, ())),
                  patch("reviewed_telegram._post", return_value=True) as post,
                  patch("reviewed_telegram._TYPING_DELAY_SECONDS", 0),
                  patch("reviewed_telegram._TYPING_INTERVAL_SECONDS", 0),
                  patch("reviewed_telegram._STOP_POLL_SECONDS", 0.01)):
                with self.assertRaises(OperatorStopped):
                    await run_monitored_prompt("synthetic-token", bridge, anchor, "hold", time.monotonic() + 5, anchor)
            self.assertEqual(bridge.state, "idle")
        self.assertEqual(post.call_count, 2)
        for request in post.call_args_list:
            self.assertEqual(request.args, ("synthetic-token", "sendChatAction", {
                "business_connection_id": "test-connection", "chat_id": 22, "action": "typing",
            }))

    async def test_active_status_and_new_interrupt_the_old_dialogue(self):
        anchor = DirectBusinessMessage("test-connection", 22, 22, 1, 7, "synthetic request")

        def control(text, message_id, update_id):
            return {"update_id": update_id, "business_message": {"business_connection_id": "test-connection",
                    "message_id": message_id, "date": 1, "from": {"id": 22, "is_bot": False},
                    "chat": {"id": 22, "type": "private"}, "text": text}}

        status_updates = []

        async def report_status(message, bridge):
            status_updates.append((message.message_id, bridge.state))

        async with reviewed_session(self.workspace, workspace_agent=True) as bridge:
            with (patch("reviewed_telegram._poll", side_effect=[
                    [control("/status", 2, 8)], [control("/status", 2, 8)], [control("/new", 3, 9)]]),
                  patch("reviewed_telegram._STOP_POLL_SECONDS", 0.01)):
                with self.assertRaises(NewConversationRequested) as raised:
                    await run_monitored_prompt("synthetic-token", bridge, anchor, "hold", time.monotonic() + 5, anchor,
                                               on_status=report_status)
            self.assertEqual(raised.exception.request.message_id, 3)
            self.assertEqual(bridge.state, "idle")
        self.assertEqual(len(status_updates), 1)
        self.assertEqual(status_updates[0][0], 2)

    async def test_resume_selected_workspace(self):
        bridge, _ = await self.open_bridge("test-thread")
        self.assertEqual(bridge.thread_id, "test-thread")

    async def test_resume_rejects_other_workspace(self):
        with patch.dict(os.environ, {"FAKE_SAVED_CWD": "/other"}):
            with self.assertRaises(ProtocolError):
                await self.open_bridge("test-thread")

    async def test_unsafe_effective_configuration_rejected(self):
        for settings in ({"FAKE_SANDBOX": "dangerFullAccess"}, {"FAKE_REVIEWER": "auto_review"}):
            with self.subTest(settings=settings), patch.dict(os.environ, settings):
                with self.assertRaises(ProtocolError):
                    await self.open_bridge()

    async def test_persistent_session_and_replay_protection(self):
        message = self.message("/prompt synthetic confidential text")
        async with self.persistent_bridge() as (bridge, adapter):
            await bridge.receive(message)
            await bridge.wait_idle(2)
            self.assertIn("Reply 1: synthetic confidential text", adapter.messages)
        with patch.dict(os.environ, {"FAKE_REQUIRE_RESUME": "1"}):
            async with self.persistent_bridge() as (bridge, adapter):
                await bridge.receive(message)
                self.assertEqual(adapter.messages, ["Session ready."])
                await bridge.receive(self.message("/prompt new", id="new"))
                await bridge.wait_idle(2)
                self.assertIn("Reply 1: new", adapter.messages)
        self.assertNotIn(b"synthetic confidential text", self.state_path.read_bytes())
        self.assertEqual(self.state_path.stat().st_mode & 0o777, 0o600)

    async def test_unused_session_can_restart(self):
        async with self.persistent_bridge():
            pass
        with SessionStore(self.state_path) as store:
            self.assertIsNone(store.select(self.workspace, "chat", "operator"))
        async with self.persistent_bridge():
            pass

    async def test_state_binding_rejects_different_operator_and_thread(self):
        async with self.persistent_bridge() as (bridge, _):
            await bridge.receive(self.message("/prompt start"))
            await bridge.wait_idle(2)
        with self.assertRaises(StateError):
            async with self.persistent_bridge(operator_id="other"):
                pass
        with self.assertRaises(StateError):
            async with self.persistent_bridge("different-thread"):
                pass
        with SessionStore(self.state_path) as store:
            with self.assertRaises(StateError):
                store.select(self.workspace / "other", "chat", "operator")

    async def test_uncertain_turn_blocks_restart(self):
        async with self.persistent_bridge() as (bridge, _):
            await bridge.receive(self.message("/prompt disconnect"))
            with self.assertRaises(ProtocolError):
                await bridge.wait_idle(2)
        with self.assertRaises(StateError):
            async with self.persistent_bridge():
                pass

    async def test_state_write_failure_blocks_prompt(self):
        async with self.persistent_bridge() as (bridge, adapter):
            with patch.object(bridge.store, "claim", side_effect=sqlite3.OperationalError):
                await bridge.receive(self.message("/prompt blocked"))
            self.assertEqual(bridge.state, "failed")
            self.assertNotIn("Turn started.", adapter.messages)

    def test_state_file_exclusive_and_private(self):
        with SessionStore(self.state_path):
            with self.assertRaises(StateError):
                with SessionStore(self.state_path):
                    pass
        self.state_path.chmod(0o644)
        with self.assertRaises(StateError):
            with SessionStore(self.state_path):
                pass

    def synthetic_chat(self):
        scope = ChatScope("test-connection", account_id=11, chat_id=22, operator_id=22)
        now = [1000]
        adapter = ChatAutomationMock(scope, clock=lambda: now[0])
        connection = {
            "id": scope.connection_id, "user": {"id": 11, "is_bot": False},
            "user_chat_id": 11, "date": 900, "is_enabled": True, "rights": {"can_reply": True},
        }
        return adapter, connection, now

    async def open_chat_automation(self):
        adapter, connection, now = self.synthetic_chat()
        adapter.authorize(connection, account_consent=True, operator_consent=True, valid_until=2000)
        now[0] += 1
        server = await self.enterAsyncContext(AppServer(self.workspace))
        bridge = Bridge(server, adapter, chat_id=adapter.scope.bridge_chat_id,
                        operator_id=str(adapter.scope.operator_id))
        self.addAsyncCleanup(bridge.close)
        await bridge.open()
        return bridge, adapter, now

    @staticmethod
    def business_update(text="/prompt synthetic", message_id=1, **changes):
        message = {
            "business_connection_id": "test-connection", "message_id": message_id,
            "date": 1001, "from": {"id": 22, "is_bot": False},
            "chat": {"id": 22, "type": "private"}, "text": text,
        }
        message.update(changes)
        return {"update_id": message_id, "business_message": message}

    def test_chat_automation_requires_local_consent_and_matching_connection(self):
        adapter, connection, _ = self.synthetic_chat()
        for invalid, account, operator in (
            (connection, False, True),
            (connection, True, False),
            ({**connection, "is_enabled": False}, True, True),
            ({**connection, "id": "other"}, True, True),
            ({**connection, "user": {"id": 99, "is_bot": False}}, True, True),
            ({**connection, "rights": {"can_reply": False}}, True, True),
            ({**connection, "rights": {"can_reply": True, "can_delete_all_messages": True}}, True, True),
        ):
            with self.subTest(account=account, operator=operator), self.assertRaises(ValueError):
                adapter.authorize(invalid, account_consent=account, operator_consent=operator, valid_until=2000)
        adapter.send("private output")
        self.assertEqual(adapter.previews, [])
        adapter.authorize(connection, account_consent=True, operator_consent=True, valid_until=2000)
        adapter.send("synthetic preview")
        self.assertEqual(adapter.previews, ["synthetic preview"])

    async def test_chat_automation_filters_and_deduplicates_synthetic_updates(self):
        bridge, adapter, now = await self.open_chat_automation()
        now[0] = 1200
        invalid = [
            self.business_update(date=1200, business_connection_id="wrong"),
            self.business_update(date=1200, **{"from": {"id": 33, "is_bot": False}}),
            self.business_update(date=1200, **{"from": {"id": 22, "is_bot": True}}),
            self.business_update(date=1200, chat={"id": 33, "type": "private"}),
            self.business_update(date=1200, chat={"id": 22, "type": "group"}),
            self.business_update(date=999),
            self.business_update(date=1001),  # Delayed beyond the freshness window.
            self.business_update(date=1201),
            self.business_update(date=1200, message_id=0),
            self.business_update(date=1200, sender_business_bot={}),
            self.business_update(date=1200, edit_date=1200),
            self.business_update(text=None, date=1200, photo=[]),
            {"update_id": 1, "edited_business_message": self.business_update()["business_message"]},
            self.business_update("unrelated chat", date=1200),
        ]
        for update in invalid:
            await adapter.receive(update, bridge)
        self.assertEqual(adapter.previews, ["Session ready."])
        valid = self.business_update(date=1200, forward_origin={}, reply_to_message={}, quote={},
                                     entities=[{"type": "blockquote"}, {"type": "text_link"}], future_metadata={})
        await adapter.receive(valid, bridge)
        await bridge.wait_idle(2)
        await adapter.receive({**valid, "update_id": 99}, bridge)
        self.assertEqual(adapter.previews, [
            "Session ready.", "Turn started.", "Working", "Reply 1: synthetic", "Turn completed.",
        ])

    async def test_chat_automation_revocation_stops_active_turn(self):
        bridge, adapter, _ = await self.open_chat_automation()
        await adapter.receive(self.business_update("/prompt hold"), bridge)
        await adapter.revoke(bridge)
        self.assertEqual(bridge.state, "closed")
        self.assertIsNone(bridge.turn_id)
        self.assertFalse(bridge.server.failed)
        self.assertEqual(adapter.previews, [])
        await adapter.receive(self.business_update(message_id=2), bridge)
        adapter.send("late output")
        self.assertEqual(adapter.previews, [])

    async def test_chat_automation_connection_change_requires_new_authorization(self):
        for event in ("business_connection", "deleted_business_messages"):
            with self.subTest(event=event):
                bridge, adapter, _ = await self.open_chat_automation()
                await adapter.receive({"update_id": 1, event: {}}, bridge)
                self.assertEqual(bridge.state, "closed")
                await adapter.receive(self.business_update(message_id=2), bridge)
                self.assertEqual(adapter.previews, [])
                _, connection, _ = self.synthetic_chat()
                with self.assertRaises(ValueError):
                    adapter.authorize(connection, account_consent=True, operator_consent=True, valid_until=2000)

    async def test_chat_automation_revocation_rechecks_queued_message(self):
        bridge, adapter, _ = await self.open_chat_automation()
        with patch.object(bridge.server, "request", wraps=bridge.server.request) as request:
            async with bridge._lock:
                queued = asyncio.create_task(adapter.receive(self.business_update(), bridge))
                await asyncio.sleep(0)
                revoked = asyncio.create_task(adapter.revoke(bridge))
                await asyncio.sleep(0)
            await asyncio.gather(queued, revoked)
            self.assertFalse(any(call.args[0] == "turn/start" for call in request.await_args_list))
        self.assertEqual(bridge.state, "closed")

    async def test_chat_automation_expired_consent_blocks_output_and_commands(self):
        bridge, adapter, now = await self.open_chat_automation()
        now[0] = 2000
        adapter.send("expired output")
        self.assertEqual(adapter.previews, ["Session ready."])
        await adapter.receive(self.business_update(date=2000), bridge)
        self.assertEqual(bridge.state, "closed")
        self.assertEqual(adapter.previews, [])

    def test_render_limits_and_controls(self):
        self.assertEqual(render("hello\x1b\x00\nworld"), "hello\nworld")
        self.assertEqual(render("abcdef", 4), "abcd…")


if __name__ == "__main__":
    unittest.main()
