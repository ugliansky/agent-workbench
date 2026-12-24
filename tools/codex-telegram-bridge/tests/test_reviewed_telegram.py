import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from check_telegram_bot import BotCheckError, TelegramRequestError, ConnectionStatus
from bridge import ApprovalNotice
from binding import BindingStore, ChatBinding
from reviewed_telegram import OperatorFinished, OperatorStopped, QueueFull, SessionExpired, SessionInbox, _deliver_answer, _notify_session, find_request, find_bound_command, run_reviewed_exchange, run_reviewed_conversation, _DIALOG_TEST_HELP, _check_deadline, _poll, _prepare_review, _restore_filter, _run_dialog_test, _send_approval_notice, _send_typing, _verify_current


MARKER = "CODEX REQUEST test-marker"
TOKEN = "123456:synthetic_token"
LIMIT_NOTICE = "Сессия Codex завершена: достигнут лимит ответов."


def update(text=MARKER + " Explain a pine tree.", **changes):
    message = {
        "business_connection_id": "test-connection", "message_id": 1,
        "date": 1001, "from": {"id": 22, "is_bot": False},
        "chat": {"id": 22, "type": "private"}, "text": text,
    }
    message.update(changes)
    return {"update_id": 7, "business_message": message}


class ReviewedTelegramTests(unittest.TestCase):
    def test_workspace_session_duration_is_configurable_and_expires(self):
        with (patch("reviewed_telegram._request", return_value={"url": ""}),
              patch("builtins.input", return_value="CONSENT"), patch("builtins.print"),
              patch("reviewed_telegram.time.monotonic", return_value=100)):
            custom_deadline = _prepare_review(TOKEN, Path("/tmp/workspace"), 20, identity=(123, "bot", True),
                                               workspace_agent=True, persistent=True, minutes=45)
            default_deadline = _prepare_review(TOKEN, Path("/tmp/workspace"), 20, identity=(123, "bot", True), workspace_agent=True)
            self.assertEqual(custom_deadline, 100 + 45 * 60)
            self.assertEqual(default_deadline, 100 + 60 * 60)
        with patch("reviewed_telegram.time.monotonic", return_value=custom_deadline):
            with self.assertRaises(SessionExpired):
                _check_deadline(custom_deadline)

    def test_resumable_conversation_survives_restart_and_new_resets_context(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            state, keys = root / "state", root / "keys"
            status = ConnectionStatus(True, True, ())
            opened = []
            with BindingStore(state, keys) as store:
                store.save(ChatBinding(123, 11, "test-connection", 22, 22, 7))

            def launch(messages, *, read_only=False, new_session=False, expected_error=None):
                sent = []
                received = 0

                def poll(*_args, **_kwargs):
                    nonlocal received
                    if received == len(sent) and received < len(messages):
                        received += 1
                        return [messages[received - 1]]
                    return []

                def post(_token, _method, payload):
                    sent.append(payload["text"])
                    return {**payload, "chat": {"id": 22}, "message_id": 100 + len(sent)}

                @asynccontextmanager
                async def open_session(_workspace, **options):
                    self.assertTrue(options["persistent"])
                    thread_id = options["resume_id"] or f"synthetic-thread-{len(opened) + 1}"
                    opened.append((options["resume_id"], thread_id))
                    yield SimpleNamespace(thread_id=thread_id, state="idle", has_pending_file_review=False,
                                          adapter=SimpleNamespace(messages=[]), model="synthetic-model",
                                          token_usage=None, rate_limits=None, read_rate_limits=AsyncMock())

                async def model(_token, bridge, _request, prompt, *_args, **_kwargs):
                    pending = store.load().conversation
                    self.assertTrue(pending.pending)
                    self.assertEqual(pending.thread_id, bridge.thread_id)
                    bridge.adapter.messages.append("Turn completed.")
                    return "Reply to " + prompt

                with BindingStore(state, keys) as store:
                    watermark = store.load().last_message_id
                    with (patch("reviewed_telegram.check_bot_identity", return_value=(123, "synthetic_bot", True)),
                          patch("reviewed_telegram._request", side_effect=[{"url": ""}, []]),
                          patch("reviewed_telegram._discard_pending_updates", return_value=(watermark, watermark)),
                          patch("reviewed_telegram._poll", side_effect=poll),
                          patch("reviewed_telegram._connection_identity", return_value=(11, status)),
                          patch("reviewed_telegram._connection_status", return_value=status),
                          patch("reviewed_telegram._post", side_effect=post),
                          patch("reviewed_telegram.reviewed_session", side_effect=open_session),
                          patch("reviewed_telegram.TelegramStatusPanel"),
                          patch("reviewed_telegram.run_monitored_prompt", side_effect=model),
                          patch("builtins.input", side_effect=["CONSENT"]) as inputs, patch("builtins.print")):
                        task = run_reviewed_conversation(TOKEN, workspace, 1, binding_store=store,
                                                         workspace_agent=True, workspace_read_only=read_only,
                                                         resume=True, new_session=new_session, minutes=30)
                        if expected_error is not None:
                            with self.assertRaisesRegex(BotCheckError, expected_error):
                                asyncio.run(task)
                        else:
                            asyncio.run(task)
                            self.assertFalse(store.load().conversation.pending)
                        self.assertEqual(inputs.call_count, 1)
                    return store.load().conversation, sent

            first, replies = launch([update("First question", message_id=8) | {"update_id": 8}])
            self.assertEqual(replies, ["Reply to First question", LIMIT_NOTICE])
            second, replies = launch([update("/status", message_id=9) | {"update_id": 9},
                                      update("Second question", message_id=10) | {"update_id": 10}])
            self.assertEqual(first.thread_id, second.thread_id)
            self.assertIn("жду запроса", replies[0])
            self.assertIn("0/1", replies[0])
            self.assertEqual(replies[1], "Reply to Second question")
            third, replies = launch([update("/new", message_id=11) | {"update_id": 11},
                                     update("Fresh question", message_id=12) | {"update_id": 12}])
            self.assertNotEqual(third.thread_id, second.thread_id)
            self.assertEqual(replies, ["Codex: начат новый диалог.", "Reply to Fresh question", LIMIT_NOTICE])
            self.assertEqual(opened[1][0], first.thread_id)
            self.assertIsNone(opened[-1][0])

            opened_count = len(opened)
            launch([], read_only=True, expected_error="different workspace or permissions")
            self.assertEqual(len(opened), opened_count)
            with BindingStore(state, keys) as store:
                binding = store.load()
                store.save(replace(binding, conversation=replace(binding.conversation, pending=True)))
            launch([], expected_error="no confirmed terminal event")
            self.assertEqual(len(opened), opened_count)
            fresh, _ = launch([update("After interruption", message_id=13) | {"update_id": 13}], new_session=True)
            self.assertNotEqual(fresh.thread_id, third.thread_id)

    def test_typing_failure_is_optional_and_changed_connection_is_rejected(self):
        request = find_request([update()], MARKER)
        with (patch("reviewed_telegram._connection_status", return_value=ConnectionStatus(True, True, ())),
              patch("reviewed_telegram._post", side_effect=TelegramRequestError("Action unavailable")),
              patch("reviewed_telegram.time.monotonic", return_value=1)):
            self.assertFalse(_send_typing(TOKEN, request, 300))
        with (patch("reviewed_telegram._connection_status", return_value=ConnectionStatus(False, False, ())),
              patch("reviewed_telegram._post") as post, patch("reviewed_telegram.time.monotonic", return_value=1)):
            with self.assertRaises(BotCheckError):
                _send_typing(TOKEN, request, 300)
            post.assert_not_called()

    def test_poll_retries_transient_error_without_changing_request(self):
        with (patch("reviewed_telegram._request", side_effect=[TelegramRequestError("network failure", retryable=True), [update()]]) as request,
              patch("reviewed_telegram.time.sleep") as sleep):
            self.assertEqual(_poll(TOKEN), [update()])
            self.assertEqual(request.call_args_list[0], request.call_args_list[1])
            sleep.assert_called_once_with(1)

    def test_session_poll_recovers_from_longer_temporary_outage_at_same_offset(self):
        failure = TelegramRequestError("network unavailable", retryable=True)
        with (patch("reviewed_telegram._request", side_effect=[failure] * 4 + [[update()]]) as request,
              patch("reviewed_telegram.time.sleep") as sleep):
            self.assertEqual(_poll(TOKEN, offset=8), [update()])
            self.assertEqual(request.call_count, 5)
            self.assertTrue(all(call == request.call_args_list[0] for call in request.call_args_list))
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2, 4, 8])

    def test_filter_restore_retries_with_a_single_update_limit(self):
        with (patch("reviewed_telegram._request", side_effect=[TelegramRequestError("temporary failure", retryable=True), []]) as request,
              patch("reviewed_telegram.time.sleep"), patch("builtins.print") as output):
            _restore_filter(TOKEN)
            self.assertEqual(request.call_count, 2)
            self.assertEqual(request.call_args.args, (TOKEN, "getUpdates", {"allowed_updates": ["business_connection"], "timeout": 0, "limit": 1}))
            output.assert_not_called()

    def test_filter_restore_reports_conflict_without_retrying(self):
        with (patch("reviewed_telegram._request", side_effect=TelegramRequestError("Telegram getUpdates failed (HTTP 409)")) as request,
              patch("reviewed_telegram.time.sleep") as sleep, patch("builtins.print") as output):
            _restore_filter(TOKEN)
            request.assert_called_once()
            sleep.assert_not_called()
            self.assertIn("HTTP 409", output.call_args.args[0])

    def test_selects_only_a_fresh_direct_challenge(self):
        valid = update()
        candidate = find_request([update("unrelated private text"), valid, valid], MARKER)
        self.assertEqual(candidate.text, MARKER + " Explain a pine tree.")
        self.assertEqual(candidate.chat_id, 22)
        self.assertIsNone(find_request([update("unrelated")], MARKER))
        # The unique local nonce establishes freshness without trusting the
        # relative wall clocks of the machine and Telegram.
        skewed = update(date=900, link_preview_options={"is_disabled": True}, effect_id="test-effect")
        self.assertEqual(find_request([skewed], MARKER), candidate)
        for invalid in (
            update(date=0), update(sender_business_bot={}), update(edit_date=1002),
            update(**{"from": {"id": 22, "is_bot": True}}), update(chat={"id": 22, "type": "group"}),
            update(text=MARKER + " x" + "x" * 4096),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(BotCheckError):
                find_request([invalid], MARKER)
        with self.assertRaises(BotCheckError):
            find_request([valid, {**update(message_id=2), "update_id": 8}], MARKER)

    def test_text_metadata_does_not_change_the_prompt(self):
        text = MARKER + " Read this link https://example.test/repo\n🧑‍💻"
        decorated = update(text, entities=[{"type": "text_link", "url": "https://example.test/hidden"},
                                          {"type": "expandable_blockquote"}, {"type": "future_entity"}],
                           reply_to_message={"text": "SYNTHETIC REPLY CONTEXT"}, forward_origin={},
                           quote={"text": "SYNTHETIC QUOTE"}, future_metadata={"value": "ignored"})
        self.assertEqual(find_request([decorated], MARKER).text, text)

    def test_revocation_or_message_removal_blocks_review(self):
        original = update()
        request = find_request([original], MARKER)
        for updates in (
            [update(MARKER + " Different text.")],
            [original, {"update_id": 8, "business_connection": {"is_enabled": False}}],
            [original, {"update_id": 8, "deleted_business_messages": {"business_connection_id": "test-connection"}}],
            [original, {"update_id": 8, "edited_business_message": {"business_connection_id": "test-connection"}}],
        ):
            with self.subTest(updates=updates), patch("reviewed_telegram._poll", return_value=updates):
                with patch("reviewed_telegram.time.monotonic", return_value=1):
                    with self.assertRaises(BotCheckError):
                        _verify_current(TOKEN, request, 300)

    def test_original_update_need_not_be_delivered_again(self):
        request = find_request([update()], MARKER)
        with (patch("reviewed_telegram._poll", return_value=[]),
              patch("reviewed_telegram._connection_status", return_value=ConnectionStatus(True, True, ())) as status,
              patch("reviewed_telegram.time.monotonic", return_value=1)):
            _verify_current(TOKEN, request, 300)
            status.assert_called_once_with(TOKEN, "test-connection", incoming_sender=22)

    def test_approval_notification_rechecks_connection_and_blocks_changed_rights(self):
        request = find_request([update()], MARKER)
        with (patch("reviewed_telegram._connection_status", return_value=ConnectionStatus(True, True, ("can_edit_name",))),
              patch("reviewed_telegram._post") as outbound,
              patch("reviewed_telegram.time.monotonic", return_value=1)):
            with self.assertRaises(BotCheckError):
                _send_approval_notice(TOKEN, request, ApprovalNotice("file", "pending"), 300)
            outbound.assert_not_called()

    def run_exchange(self, local_inputs):
        original = update()
        sent = {"business_connection_id": "test-connection", "chat": {"id": 22}, "message_id": 2,
                "text": "A reviewed answer."}
        with (tempfile.TemporaryDirectory() as directory,
              patch("reviewed_telegram.check_bot", return_value=("synthetic_bot", True)),
              patch("reviewed_telegram._request", side_effect=[{"url": ""}, []]) as metadata,
              patch("reviewed_telegram._poll", side_effect=[[], [original]] + [[]] * 3),
              patch("reviewed_telegram._connection_status", return_value=ConnectionStatus(True, True, ())),
              patch("reviewed_telegram._post", return_value=sent) as outbound,
              patch("reviewed_telegram.run_reviewed_prompt", new_callable=AsyncMock) as model,
              patch("reviewed_telegram.secrets.token_hex", return_value="test-marker"),
              patch("builtins.input", side_effect=local_inputs), patch("builtins.print")):
            model.return_value = "A reviewed answer."
            if local_inputs[-1] == "SEND":
                run_reviewed_exchange(TOKEN, Path(directory))
                model.assert_awaited_once_with(Path(directory), "Explain a pine tree.")
                outbound.assert_called_once_with(TOKEN, "sendMessage", {
                    "business_connection_id": "test-connection", "chat_id": 22, "text": "A reviewed answer.",
                    "link_preview_options": {"is_disabled": True},
                })
            else:
                with self.assertRaises(BotCheckError):
                    run_reviewed_exchange(TOKEN, Path(directory))
                if "RUN" not in local_inputs:
                    model.assert_not_awaited()
                outbound.assert_not_called()
            self.assertEqual(metadata.call_args_list[-1].args[1:], (
                "getUpdates", {"allowed_updates": ["business_connection"], "timeout": 0, "limit": 1},
            ))

    def test_local_review_authorizes_both_model_input_and_exact_output(self):
        self.run_exchange(["CONSENT", "", "RUN", "SEND"])

    def test_denial_of_input_stops_before_model(self):
        self.run_exchange(["CONSENT", "", "CANCEL"])

    def test_denial_of_output_stops_before_send(self):
        self.run_exchange(["CONSENT", "", "RUN", "CANCEL"])

    def run_conversation(self, second_updates, *, expected_success):
        first = update("CODEX REQUEST first First question")
        second = {**update("Follow-up question", message_id=2), "update_id": 8}
        if second_updates is None:
            second_updates = [second]
        session = type("Session", (), {"drain_approval_notices": lambda self: ()})()

        @asynccontextmanager
        async def open_session(workspace):
            yield session

        answers = ["First answer", "Follow-up answer"]
        sent = [{"business_connection_id": "test-connection", "chat": {"id": 22}, "message_id": number,
                 "text": answer} for number, answer in enumerate(answers, 3)]
        with (tempfile.TemporaryDirectory() as directory,
              patch("reviewed_telegram.check_bot", return_value=("synthetic_bot", True)),
              patch("reviewed_telegram._request", side_effect=[{"url": ""}, []]),
              patch("reviewed_telegram._poll", side_effect=[[], [first], [], [], [], second_updates, [], [], []]),
              patch("reviewed_telegram._connection_status", return_value=ConnectionStatus(True, True, ())),
              patch("reviewed_telegram._post", side_effect=sent) as outbound,
              patch("reviewed_telegram.reviewed_session", side_effect=open_session) as open_thread,
              patch("reviewed_telegram.run_session_prompt", new_callable=AsyncMock) as model,
              patch("reviewed_telegram.secrets.token_hex", return_value="first"),
              patch("reviewed_telegram.time.sleep"),
              patch("builtins.input", side_effect=["CONSENT", "", "RUN", "SEND", "", "RUN", "SEND"]),
              patch("builtins.print")):
            model.side_effect = answers
            if expected_success:
                asyncio.run(run_reviewed_conversation(TOKEN, Path(directory), 2))
                self.assertEqual(model.await_count, 2)
                self.assertEqual(outbound.call_count, 2)
                self.assertEqual(model.await_args_list[1].args, (session, "Follow-up question", "2"))
            else:
                with self.assertRaises(BotCheckError):
                    asyncio.run(run_reviewed_conversation(TOKEN, Path(directory), 2))
                model.assert_awaited_once()
                outbound.assert_called_once()
            self.assertEqual(model.await_args_list[0].args, (session, "First question", "1"))
            open_thread.assert_called_once_with(Path(directory))

    def test_follow_up_uses_same_locally_reviewed_session(self):
        self.run_conversation(None, expected_success=True)

    def test_follow_up_from_another_chat_does_not_dispatch(self):
        other = update("Follow-up question", message_id=2,
                       **{"from": {"id": 33, "is_bot": False}, "chat": {"id": 33, "type": "private"}})
        self.run_conversation([{**other, "update_id": 8}], expected_success=False)

    def test_revocation_observed_while_receiving_follow_up_stops_session(self):
        second = {**update("Follow-up question", message_id=2), "update_id": 9}
        revoked = {"update_id": 8, "business_connection": {"is_enabled": False}}
        self.run_conversation([revoked, second], expected_success=False)

    def test_follow_up_and_stop_ignore_other_chats_and_old_updates(self):
        anchor = find_request([update()], MARKER)
        old = update("/prompt old", message_id=2)
        wrong_scope = {**update("/stop", message_id=3, chat={"id": 33, "type": "private"},
                                **{"from": {"id": 33, "is_bot": False}}), "update_id": 8}
        follow_up = {**update("new question", message_id=4), "update_id": 9}
        stop = {**update("/stop", message_id=5), "update_id": 10}
        self.assertEqual(find_bound_command([old, wrong_scope, follow_up], anchor, 7, "/prompt").text,
                         "new question")
        self.assertIsNone(find_bound_command([old, wrong_scope], anchor, 7, "/stop"))
        self.assertEqual(find_bound_command([wrong_scope, stop], anchor, 9, "/stop").message_id, 5)

    def test_controls_and_legacy_prompt_are_distinct(self):
        anchor = find_request([update()], MARKER)
        controls = [{**update(command, message_id=index), "update_id": 10 + index}
                    for index, command in enumerate(("/stop", "/status", "/quit", "/approve test", "/deny test"), 2)]
        self.assertIsNone(find_bound_command(controls, anchor, 7, "/prompt"))
        forwarded = {**update("/stop", message_id=9, forward_origin={}), "update_id": 21}
        self.assertIsNone(find_bound_command([forwarded], anchor, 7, "/stop"))
        legacy = {**update("/prompt old style", message_id=5), "update_id": 20}
        self.assertEqual(find_bound_command([legacy], anchor, 7, "/prompt").text, "/prompt old style")

    def test_stopped_turn_does_not_consume_next_completed_reply(self):
        first = find_request([update()], MARKER)
        followup = find_bound_command([{**update("After stop", message_id=3), "update_id": 9}], first, 8, "/prompt")
        session = type("Session", (), {"state": "idle"})()

        @asynccontextmanager
        async def open_session(workspace):
            yield session

        with (tempfile.TemporaryDirectory() as directory,
              patch("reviewed_telegram._prepare_review", return_value=100),
              patch("reviewed_telegram._poll"), patch("reviewed_telegram._restore_filter"),
              patch("reviewed_telegram.reviewed_session", side_effect=open_session),
              patch("reviewed_telegram._receive_reviewed_request", side_effect=[(first, "First question"), (followup, "After stop")]) as receive,
              patch("reviewed_telegram._confirm_prompt"),
              patch("reviewed_telegram.run_monitored_prompt", new_callable=AsyncMock) as model,
              patch("reviewed_telegram._confirm_answer") as answer, patch("builtins.print")):
            model.side_effect = [OperatorStopped(8), "Continued."]
            asyncio.run(run_reviewed_conversation(TOKEN, Path(directory), 1))
            self.assertEqual(model.await_count, 2)
            self.assertEqual(receive.call_args_list[1].kwargs["after"], 8)
            answer.assert_called_once()
            self.assertEqual(answer.call_args.args[2], "Continued.")

    def test_pair_once_then_accept_plain_text_in_later_process(self):
        pair = {**update("CODEX PAIR pair-test", message_id=7), "update_id": 7}
        first = {**update("First plain question", message_id=8), "update_id": 8}
        second = {**update("Second plain question", message_id=9), "update_id": 10}
        session = type("Session", (), {"drain_approval_notices": lambda self: ()})()

        @asynccontextmanager
        async def open_session(workspace):
            yield session

        status = ConnectionStatus(True, True, ())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sent = [{"business_connection_id": "test-connection", "chat": {"id": 22}, "message_id": number,
                     "text": answer} for number, answer in ((101, "First answer"), (102, "Second answer"))]
            with (patch("reviewed_telegram.check_bot_identity", return_value=(123, "synthetic_bot", True)),
                  patch("reviewed_telegram._prepare_review", return_value=float("inf")),
                  patch("reviewed_telegram._request", return_value=[]),
                  patch("reviewed_telegram._discard_pending_updates", side_effect=[(6, 0), (9, 8)]),
                  patch("reviewed_telegram._poll", side_effect=[
                      [pair], [], [first], [], [], [], [second], [], [], [],
                  ]),
                  patch("reviewed_telegram._connection_identity", return_value=(11, status)),
                  patch("reviewed_telegram._connection_status", return_value=status),
                  patch("reviewed_telegram._post", side_effect=sent),
                  patch("reviewed_telegram.reviewed_session", side_effect=open_session),
                  patch("reviewed_telegram.run_session_prompt", new_callable=AsyncMock) as model,
                  patch("reviewed_telegram.secrets.token_hex", return_value="pair-test") as nonce,
                  patch("builtins.input", side_effect=["", "PAIR", "", "RUN", "SEND", "", "RUN", "SEND"]),
                  patch("builtins.print")):
                model.side_effect = ["First answer", "Second answer"]
                with BindingStore(root / "state", root / "keys") as store:
                    asyncio.run(run_reviewed_conversation(TOKEN, root, 1, binding_store=store))
                    self.assertEqual(store.load().last_message_id, 8)
                with BindingStore(root / "state", root / "keys") as store:
                    asyncio.run(run_reviewed_conversation(TOKEN, root, 1, binding_store=store))
                    self.assertEqual(store.load().last_message_id, 9)
                self.assertEqual(model.await_args_list[0].args, (session, "First plain question", "8"))
                self.assertEqual(model.await_args_list[1].args, (session, "Second plain question", "9"))
                nonce.assert_called_once()

    def test_dialog_test_needs_only_startup_consent_and_dispatches_fixed_prompt(self):
        first = {**update("Привет", message_id=8), "update_id": 8}
        second = {**update("Unrecognized synthetic text", message_id=9), "update_id": 9}
        session = object()

        @asynccontextmanager
        async def open_session(workspace):
            yield session

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            status = ConnectionStatus(True, True, ())
            sent = [{"business_connection_id": "test-connection", "chat": {"id": 22}, "message_id": number,
                     "text": answer} for number, answer in ((101, "Привет!"), (102, _DIALOG_TEST_HELP), (103, LIMIT_NOTICE))]
            with (BindingStore(root / "state", root / "keys") as store,
                  patch("reviewed_telegram.check_bot_identity", return_value=(123, "synthetic_bot", True)),
                  patch("reviewed_telegram._request", side_effect=[{"url": ""}, []]),
                  patch("reviewed_telegram._discard_pending_updates", return_value=(7, 7)),
                  patch("reviewed_telegram._poll", side_effect=[[], [first], [], [], [second], [], []]),
                  patch("reviewed_telegram._connection_identity", return_value=(11, status)),
                  patch("reviewed_telegram._connection_status", return_value=status),
                  patch("reviewed_telegram._post", side_effect=sent) as outbound,
                  patch("reviewed_telegram.reviewed_session", side_effect=open_session),
                  patch("reviewed_telegram.run_monitored_prompt", new_callable=AsyncMock) as model,
                  patch("reviewed_telegram.time.sleep"),
                  patch("builtins.input", side_effect=["CONSENT"]) as inputs, patch("builtins.print")):
                store.save(ChatBinding(123, 11, "test-connection", 22, 22, 7))
                model.return_value = "Привет!"
                asyncio.run(run_reviewed_conversation(TOKEN, workspace, 2, binding_store=store, dialog_test=True))
                self.assertEqual(inputs.call_count, 1)
                self.assertEqual(store.load().last_message_id, 9)
                model.assert_awaited_once()
                self.assertEqual(model.call_args.args[3], "For a synthetic dialogue test, respond with exactly this text and use no tools: Привет!")
                self.assertEqual([call.args[2]["text"] for call in outbound.call_args_list], ["Привет!", _DIALOG_TEST_HELP, LIMIT_NOTICE])

    def test_dialog_test_rejects_unexpected_model_output(self):
        request = find_bound_command([update("Привет")], ChatBinding(123, 11, "test-connection", 22, 22, 1), 0, "/prompt")
        with (patch("reviewed_telegram.run_monitored_prompt", new_callable=AsyncMock, return_value="Unexpected text"),
              patch("reviewed_telegram._deliver_text") as outbound):
            with self.assertRaisesRegex(BotCheckError, "expected test reply"):
                asyncio.run(_run_dialog_test(TOKEN, object(), request, "Привет", 100, anchor=request, binding=None))
            outbound.assert_not_called()

    def test_dialog_test_requires_empty_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / "fixture.txt").write_text("synthetic fixture")
            with patch("reviewed_telegram.check_bot_identity") as check:
                with self.assertRaisesRegex(BotCheckError, "requires an empty workspace"):
                    asyncio.run(run_reviewed_conversation(TOKEN, workspace, 1, binding_store=object(), dialog_test=True))
                check.assert_not_called()

    def test_queued_prompts_survive_status_watermark_and_are_processed_in_order(self):
        def message(number, text):
            return update(text, message_id=number) | {"update_id": number}

        first, second, third = (message(8, "one"), message(9, "two"), message(10, "three"))
        status_message = message(11, "/status")
        status = ConnectionStatus(True, True, ())
        sent = []
        processed = []

        def post(_token, _method, payload):
            sent.append(payload["text"])
            return {**payload, "chat": {"id": 22}, "message_id": 100 + len(sent)}

        @asynccontextmanager
        async def open_session(_workspace, **_options):
            yield SimpleNamespace(state="running", has_pending_file_review=False)

        async def model(token, bridge, request, prompt, deadline, anchor, *, inbox, on_status, **_options):
            processed.append(prompt)
            if prompt == "one":
                updates = inbox.poll(token)
                control = find_bound_command(updates, anchor, request.update_id, "/status")
                await on_status(control, bridge)
            return "Reply " + prompt

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            with (BindingStore(root / "state", root / "keys") as store,
                  patch("reviewed_telegram.check_bot_identity", return_value=(123, "synthetic_bot", True)),
                  patch("reviewed_telegram._request", side_effect=[{"url": ""}, []]),
                  patch("reviewed_telegram._discard_pending_updates", return_value=(7, 7)),
                  patch("reviewed_telegram._poll", side_effect=[
                      [first], [], [third, status_message, second], [second], [], [], [], [], [], [],
                  ]) as poll,
                  patch("reviewed_telegram._connection_identity", return_value=(11, status)),
                  patch("reviewed_telegram._connection_status", return_value=status),
                  patch("reviewed_telegram._post", side_effect=post),
                  patch("reviewed_telegram.reviewed_session", side_effect=open_session),
                  patch("reviewed_telegram.run_monitored_prompt", side_effect=model),
                  patch("builtins.input", return_value="CONSENT"), patch("builtins.print")):
                store.save(ChatBinding(123, 11, "test-connection", 22, 22, 7))
                asyncio.run(run_reviewed_conversation(TOKEN, workspace, 3, binding_store=store, chat_only=True))
                self.assertEqual(store.load().last_message_id, 11)
                self.assertEqual(processed, ["one", "two", "three"])
                self.assertIn("работаю", sent[0])
                self.assertIn("Сообщений в очереди: 2", sent[0])
                self.assertEqual(sent[1:], ["Reply one", "Reply two", "Reply three", LIMIT_NOTICE])
                self.assertEqual(poll.call_args.kwargs["offset"], 12)

    def test_session_notifications_for_quit_expiry_and_network_failure(self):
        status = ConnectionStatus(True, True, ())
        quit_message = update("/quit", message_id=8) | {"update_id": 8}

        @asynccontextmanager
        async def open_session(_workspace, **_options):
            yield object()

        for poll_result, exception_type, expected in (
                ([quit_message], OperatorFinished, "по команде /quit"),
                (SessionExpired("expired"), SessionExpired, "истекло время"),
                (TelegramRequestError("unavailable", retryable=True), TelegramRequestError, "ошибка связи с Telegram")):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                workspace = root / "workspace"
                workspace.mkdir()
                sent = []

                def post(_token, _method, payload):
                    sent.append(payload["text"])
                    return {**payload, "chat": {"id": 22}, "message_id": 101}

                with (BindingStore(root / "state", root / "keys") as store,
                      patch("reviewed_telegram.check_bot_identity", return_value=(123, "synthetic_bot", True)),
                      patch("reviewed_telegram._request", side_effect=[{"url": ""}, []]),
                      patch("reviewed_telegram._discard_pending_updates", return_value=(7, 7)),
                      patch("reviewed_telegram._poll", side_effect=[poll_result]),
                      patch("reviewed_telegram._connection_identity", return_value=(11, status)),
                      patch("reviewed_telegram._post", side_effect=post),
                      patch("reviewed_telegram.reviewed_session", side_effect=open_session),
                      patch("builtins.input", return_value="CONSENT"), patch("builtins.print")):
                    store.save(ChatBinding(123, 11, "test-connection", 22, 22, 7))
                    with self.assertRaises(exception_type):
                        asyncio.run(run_reviewed_conversation(TOKEN, workspace, 2, binding_store=store, chat_only=True))
                self.assertEqual(len(sent), 1)
                self.assertIn(expected, sent[0])

    def test_session_notification_checks_binding_before_sending(self):
        binding = ChatBinding(123, 11, "test-connection", 22, 22, 7)
        with (patch("reviewed_telegram._connection_identity", return_value=(11, ConnectionStatus(False, False, ()))),
              patch("reviewed_telegram._post") as post, patch("builtins.print")):
            _notify_session(TOKEN, binding, "Сессия завершена.")
            post.assert_not_called()

    def test_inbox_replay_and_clear(self):
        binding = ChatBinding(123, 11, "test-connection", 22, 22, 7)
        inbox = SessionInbox(binding, 7)
        first = update("one", message_id=8) | {"update_id": 8}
        second = update("two", message_id=9) | {"update_id": 9}
        with patch("reviewed_telegram._poll", side_effect=[[second, first], [first, second], [second]]) as poll:
            self.assertEqual(inbox.poll(TOKEN), [first, second])
            inbox.consume(find_bound_command([first], binding, 7, "/prompt"))
            self.assertEqual(inbox.poll(TOKEN), [second])
            inbox.clear()
            self.assertEqual(inbox.poll(TOKEN), [])
            self.assertEqual([call.kwargs["offset"] for call in poll.call_args_list], [8, 10, 10])

    def test_inbox_has_bounded_capacity(self):
        binding = ChatBinding(123, 11, "test-connection", 22, 22, 7)
        inbox = SessionInbox(binding, 7)
        messages = [update(str(i), message_id=i) | {"update_id": i} for i in range(8, 59)]
        with patch("reviewed_telegram._poll", side_effect=[messages[:20], messages[20:40], messages[40:]]):
            inbox.poll(TOKEN)
            inbox.poll(TOKEN)
            with self.assertRaises(QueueFull):
                inbox.poll(TOKEN)

    def test_failed_outgoing_chunk_is_never_retried(self):
        request = find_request([update()], MARKER)
        with (patch("reviewed_telegram._verify_current") as verify,
              patch("reviewed_telegram._deliver_text", side_effect=[1, TelegramRequestError("uncertain", retryable=True)]) as deliver):
            with self.assertRaises(TelegramRequestError):
                _deliver_answer(TOKEN, request, "x" * 10000, 300)
            self.assertEqual(deliver.call_count, 2)
            self.assertEqual(verify.call_count, 2)

    def test_chat_only_responds_to_media_and_relays_formatted_text_with_startup_consent(self):
        media = {**update(None, message_id=8, photo=[{"file_id": "synthetic-media"}],
                          caption="SYNTHETIC CAPTION"), "update_id": 8}
        media["business_message"].pop("text")
        unrelated = {**update(None, message_id=11, photo=[{"file_id": "other"}],
                              chat={"id": 33, "type": "private"}, **{"from": {"id": 33, "is_bot": False}}), "update_id": 9}
        question = "  Explain a pine tree. 🧑‍💻\n"
        first = {**update(question, message_id=9, entities=[{"type": "text_link", "url": "https://example.test/tree"}]), "update_id": 10}
        second = {**update("What about its seeds?", message_id=10), "update_id": 11}
        session = object()

        @asynccontextmanager
        async def open_session(workspace, *, chat_only):
            self.assertTrue(chat_only)
            yield session

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            status = ConnectionStatus(True, True, ())
            answers = ["A pine is a conifer.", "Its seeds grow in cones."]
            replies = ["Медиа пока не поддерживаются. Отправь текстовое сообщение.", *answers, LIMIT_NOTICE]
            sent = [{"business_connection_id": "test-connection", "chat": {"id": 22}, "message_id": number,
                     "text": answer} for number, answer in enumerate(replies, 101)]
            with (BindingStore(root / "state", root / "keys") as store,
                  patch("reviewed_telegram.check_bot_identity", return_value=(123, "synthetic_bot", True)),
                  patch("reviewed_telegram._request", side_effect=[{"url": ""}, []]),
                  patch("reviewed_telegram._discard_pending_updates", return_value=(7, 7)),
                  patch("reviewed_telegram._poll", side_effect=[[], [unrelated, media], [], [], [media, first], [], [], [second], [], []]),
                  patch("reviewed_telegram._connection_identity", return_value=(11, status)),
                  patch("reviewed_telegram._connection_status", return_value=status),
                  patch("reviewed_telegram._post", side_effect=sent) as outbound,
                  patch("reviewed_telegram.reviewed_session", side_effect=open_session),
                  patch("reviewed_telegram.run_monitored_prompt", new_callable=AsyncMock) as model,
                  patch("reviewed_telegram.time.sleep"),
                  patch("builtins.input", side_effect=["CONSENT"]) as inputs, patch("builtins.print")):
                store.save(ChatBinding(123, 11, "test-connection", 22, 22, 7))
                model.side_effect = answers
                asyncio.run(run_reviewed_conversation(TOKEN, workspace, 2, binding_store=store, chat_only=True))
                self.assertEqual(inputs.call_count, 1)
                self.assertEqual(store.load().last_message_id, 10)
                self.assertEqual([call.args[3] for call in model.await_args_list], [question, "What about its seeds?"])
                self.assertEqual([call.args[2]["text"] for call in outbound.call_args_list], replies)


if __name__ == "__main__":
    unittest.main()
