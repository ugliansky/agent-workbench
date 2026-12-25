import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from binding import ChatBinding
from check_telegram_bot import BotCheckError
from reviewed_telegram import SessionInbox, _verify_updates
from chat_automation import DirectBusinessMessage
from telegram_status import TelegramStatusPanel, status_text


BINDING = ChatBinding(123, 11, "connection", 22, 22, 7)


class TelegramStatusTests(unittest.TestCase):
    def test_status_uses_current_model_context_and_reported_quota_windows(self):
        bridge = SimpleNamespace(
            state="running", has_pending_file_review=True, model="synthetic-model",
            token_usage={"last": {"totalTokens": 2500}, "modelContextWindow": 10000},
            rate_limits={"primary": {"usedPercent": 25, "windowDurationMins": 300},
                         "secondary": {"usedPercent": 40, "windowDurationMins": 10080}},
        )
        text = status_text(Path("/tmp/example"), bridge, time.monotonic() + 1200, 3, 20, 2,
                           persistent=True, started_at="12:30:45")
        for value in ("🟠", "Ожидаю согласования", "synthetic-model", "контекст 25%",
                      "/tmp/example", "Лимит 5ч", "Лимит 7д", "40%", "Ответов 3/20", "Очередь: 2"):
            self.assertIn(value, text)
        bridge.token_usage = bridge.rate_limits = None
        text = status_text(Path("/tmp/example"), bridge, time.monotonic() + 1200, 3, 20, 2,
                           persistent=True, started_at="12:30:45")
        self.assertIn("Контекст  —", text)
        self.assertIn("Лимиты  —", text)

    def test_unlimited_status_has_no_session_deadline_or_reply_cap(self):
        bridge = SimpleNamespace(state="idle", has_pending_file_review=False, model="synthetic-model",
                                 token_usage=None, rate_limits=None)
        text = status_text(Path("/tmp/example"), bridge, None, 1000, None, 0,
                           persistent=True, started_at="12:30:45")
        self.assertIn("Ответов 1000/∞", text)
        self.assertIn("Время без лимита", text)

    def test_panel_edits_and_unpins_only_its_verified_message(self):
        saved = []
        calls = []

        def post(_token, method, payload):
            calls.append((method, payload))
            if method == "pinChatMessage":
                self.assertEqual(saved, [101])
            if method == "editMessageText":
                return {**payload, "chat": {"id": 22}}
            return True

        send = Mock(return_value=101)
        verify = Mock()
        panel = TelegramStatusPanel("synthetic-token", BINDING, post=post, send=send,
                                    verify=verify, save_id=saved.append)
        panel.refresh("🟢 Codex\nГотов")
        panel.refresh("🟢 Codex\nГотов")
        panel.refresh("🟡 Codex\nРаботаю")
        panel.close()
        self.assertEqual(saved, [101, None])
        send.assert_called_once()
        self.assertEqual([method for method, _ in calls],
                         ["pinChatMessage", "editMessageText", "unpinChatMessage", "editMessageText"])
        for _, payload in calls:
            self.assertEqual(payload["message_id"], 101)
            self.assertEqual(payload["chat_id"], 22)
            self.assertEqual(payload["business_connection_id"], "connection")
        self.assertGreaterEqual(verify.call_count, 4)

    def test_pin_failure_still_allows_updates_and_targeted_cleanup(self):
        saved = []
        calls = []

        def post(_token, method, payload):
            calls.append(method)
            if method == "pinChatMessage":
                raise BotCheckError("pin unavailable")
            if method == "editMessageText":
                return {**payload, "chat": {"id": 22}}
            return True

        panel = TelegramStatusPanel("synthetic-token", BINDING, post=post, send=Mock(return_value=101),
                                    verify=Mock(), save_id=saved.append)
        with patch("builtins.print"):
            panel.refresh("🟢 Codex\nГотов")
            panel.refresh("🟡 Codex\nРаботаю")
            panel.close()
        self.assertEqual(calls, ["pinChatMessage", "editMessageText", "unpinChatMessage", "editMessageText"])
        self.assertEqual(saved, [101, None])

    def test_saved_panel_is_reused_and_failed_unpin_remains_recoverable(self):
        binding = replace(BINDING, status_message_id=101)
        saved = []
        post = Mock(side_effect=[
            {"business_connection_id": "connection", "chat": {"id": 22}, "message_id": 101, "text": "ready"},
            True, BotCheckError("temporary network failure"),
            {"business_connection_id": "connection", "chat": {"id": 22}, "message_id": 101,
             "text": "⚪ Codex · Сессия завершена."},
        ])
        send = Mock()
        panel = TelegramStatusPanel("synthetic-token", binding, post=post, send=send,
                                    verify=Mock(), save_id=saved.append)
        with patch("builtins.print"):
            panel.refresh("ready", force=True)
            panel.close()
        send.assert_not_called()
        self.assertEqual(saved, [])
        self.assertEqual(post.call_args_list[2].args[1], "unpinChatMessage")

    def test_notification_of_own_panel_edit_is_ignored_but_other_message_edits_abort(self):
        inbox = SessionInbox(replace(BINDING, status_message_id=101), 7)
        request = DirectBusinessMessage("connection", 22, 22, 7, 7, "question")
        edited = {"business_connection_id": "connection", "message_id": 101, "chat": {"id": 22},
                  "from": {"id": 11}, "sender_business_bot": {"id": 123}, "text": "new status"}
        own = {"update_id": 8, "edited_business_message": edited}
        manual_pin = {"update_id": 9, "business_message": {
            "business_connection_id": "connection", "message_id": 103, "chat": {"id": 22},
            "from": {"id": 22, "is_bot": False}, "pinned_message": {"message_id": 101},
        }}
        other = {"update_id": 10, "edited_business_message": {**edited, "message_id": 102}}
        with patch("reviewed_telegram._poll", side_effect=[[own, manual_pin], [other]]):
            self.assertEqual(inbox.poll("synthetic-token"), [])
            with self.assertRaises(BotCheckError):
                _verify_updates(inbox.poll("synthetic-token"), request)
