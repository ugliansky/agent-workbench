import json
import unittest
import urllib.error
from unittest.mock import AsyncMock, call, patch, MagicMock

from check_telegram_bot import BotCheckError, TelegramRequestError, NoRedirect, check_bot, check_connection, check_test_message, ConnectionStatus
from check_telegram_bot import ProbeResult, _connection_status, _request, _send_codex_test_reply


class BotCheckTests(unittest.TestCase):
    def test_reads_only_bot_metadata(self):
        token = "123456:synthetic_token"
        for enabled in (True, False):
            with self.subTest(enabled=enabled), patch("check_telegram_bot.urllib.request.build_opener") as build:
                response = build.return_value.open.return_value.__enter__.return_value
                response.read.return_value = json.dumps({
                    "ok": True,
                    "result": {"is_bot": True, "username": "synthetic_bot", "can_connect_to_business": enabled},
                }).encode()
                self.assertEqual(check_bot(token), ("synthetic_bot", enabled))
                request = build.return_value.open.call_args.args[0]
                self.assertEqual(request.method, "POST")
                self.assertEqual(request.full_url, f"https://api.telegram.org/bot{token}/getMe")
                build.return_value.open.assert_called_once()
                self.assertIsInstance(build.call_args.args[0], NoRedirect)

    def test_error_does_not_disclose_token(self):
        token = "123456:synthetic_token"
        with (patch("check_telegram_bot.urllib.request.build_opener") as build,
              patch("check_telegram_bot.time.sleep")):
            build.return_value.open.side_effect = urllib.error.URLError(token)
            with self.assertRaises(BotCheckError) as raised:
                check_bot(token)
            self.assertNotIn(token, str(raised.exception))

    def test_http_failure_reports_status_without_token_or_response_text(self):
        token = "123456:synthetic_token"
        for status, retryable in ((409, False), (429, True), (503, True)):
            with self.subTest(status=status), patch("check_telegram_bot.urllib.request.build_opener") as build:
                build.return_value.open.side_effect = urllib.error.HTTPError(
                    f"https://api.telegram.org/bot{token}/getUpdates", status, "private error text", {}, None)
                with self.assertRaises(TelegramRequestError) as raised:
                    _request(token, "getUpdates")
                self.assertEqual(str(raised.exception), f"Telegram getUpdates failed (HTTP {status})")
                self.assertEqual(raised.exception.retryable, retryable)
                build.return_value.open.assert_called_once()

    def test_invalid_token_does_not_contact_api(self):
        with patch("check_telegram_bot.urllib.request.build_opener") as build:
            with self.assertRaises(BotCheckError):
                check_bot("not a token")
            build.assert_not_called()

    def test_redirect_is_rejected(self):
        handler = NoRedirect()
        self.assertIsNone(handler.redirect_request(MagicMock(), None, 302, "", {}, "https://example.test/"))

    def test_connection_verifies_latest_notification_and_current_metadata(self):
        token = "123456:synthetic_token"
        old = {"id": "old", "user": {"id": 11}}
        current = {"id": "current", "user": {"id": 11}, "is_enabled": True, "rights": {"can_reply": True}}
        updates = [
            {"update_id": 3, "business_connection": current},
            {"update_id": 1, "business_connection": old},
            {"update_id": 2, "business_message": {"text": "unrelated synthetic content"}},
        ]
        with patch("check_telegram_bot._request", side_effect=[updates, current]) as request:
            self.assertEqual(check_connection(token), ConnectionStatus(True, True, ()))
        self.assertEqual(request.call_args_list, [
            call(token, "getUpdates", {"allowed_updates": ["business_connection"], "timeout": 0}),
            call(token, "getBusinessConnection", {"business_connection_id": "current"}),
        ])

    def test_connection_metadata_read_recovers_from_temporary_failure(self):
        current = {"id": "current", "user": {"id": 11}, "is_enabled": True, "rights": {"can_reply": True}}
        with (patch("check_telegram_bot._request", side_effect=[
                TelegramRequestError("temporary network failure", retryable=True), current]) as request,
              patch("check_telegram_bot.time.sleep") as sleep):
            self.assertEqual(_connection_status("synthetic-token", "current", expected_owner=11),
                             ConnectionStatus(True, True, ()))
            self.assertEqual(request.call_args_list[0], request.call_args_list[1])
            sleep.assert_called_once_with(1)

    def test_connection_rejects_no_notification_or_multiple_owners(self):
        for updates in ([], [
            {"update_id": 1, "business_connection": {"id": "first", "user": {"id": 11}}},
            {"update_id": 2, "business_connection": {"id": "second", "user": {"id": 22}}},
        ]):
            with self.subTest(updates=updates), patch("check_telegram_bot._request", return_value=updates) as request:
                with self.assertRaises(BotCheckError):
                    check_connection("123456:synthetic_token")
                request.assert_called_once()

    def test_connection_rejects_mismatched_metadata(self):
        notification = {"id": "current", "user": {"id": 11}}
        current = {**notification, "user": {"id": 22}, "is_enabled": True}
        with patch("check_telegram_bot._request", side_effect=[
            [{"update_id": 1, "business_connection": notification}], current,
        ]):
            with self.assertRaises(BotCheckError):
                check_connection("123456:synthetic_token")

    def test_connection_reports_unexpected_permissions(self):
        current = {"id": "current", "user": {"id": 11}, "is_enabled": False,
                   "rights": {"can_delete_all_messages": True}}
        with patch("check_telegram_bot._request", side_effect=[
            [{"update_id": 1, "business_connection": current}], current,
        ]):
            self.assertEqual(check_connection("123456:synthetic_token"),
                             ConnectionStatus(False, False, ("can_delete_all_messages",)))

    def test_synthetic_message_probe_checks_connection_and_restores_filter(self):
        token = "123456:synthetic_token"
        marker = "CODEX CONNECTION TEST 12345678"
        message = {"business_connection_id": "current", "text": marker,
                   "from": {"id": 22, "is_bot": False}, "chat": {"id": 22, "type": "private"}}
        connection = {"id": "current", "user": {"id": 11}, "is_enabled": True, "rights": {"can_reply": True}}
        with (patch("check_telegram_bot._request", side_effect=[
                  {"url": ""}, [], [{"business_message": message}], connection, [],
              ]) as request,
              patch("check_telegram_bot.secrets.token_hex", return_value="12345678"),
              patch("builtins.input"), patch("builtins.print")):
            self.assertEqual(check_test_message(token), ConnectionStatus(True, True, ()))
        self.assertEqual(request.call_args_list, [
            call(token, "getWebhookInfo"),
            call(token, "getUpdates", {"allowed_updates": ["business_connection", "business_message"], "timeout": 0}),
            call(token, "getUpdates", {"allowed_updates": ["business_connection", "business_message"], "timeout": 3}),
            call(token, "getBusinessConnection", {"business_connection_id": "current"}),
            call(token, "getUpdates", {"allowed_updates": ["business_connection"], "timeout": 0}),
        ])

    def test_synthetic_message_probe_never_accepts_direct_bot_message(self):
        token = "123456:synthetic_token"
        marker = "CODEX CONNECTION TEST 12345678"
        message = {"text": marker, "from": {"id": 22, "is_bot": False}, "chat": {"id": 22, "type": "private"}}
        with (patch("check_telegram_bot._request", side_effect=[
                  {"url": ""}, [], [{"message": message}], [], [], [],
              ]) as request,
              patch("check_telegram_bot.secrets.token_hex", return_value="12345678"),
              patch("builtins.input"), patch("builtins.print"), patch("check_telegram_bot.time.sleep")):
            with self.assertRaises(BotCheckError):
                check_test_message(token)
        self.assertFalse(any(item.args[1] == "getBusinessConnection" for item in request.call_args_list))
        self.assertEqual(request.call_args_list[-1],
                         call(token, "getUpdates", {"allowed_updates": ["business_connection"], "timeout": 0}))

    def test_round_trip_sends_only_fixed_response_after_local_confirmation(self):
        token = "123456:synthetic_token"
        probe = ProbeResult("current", 22, ConnectionStatus(True, True, ()))
        connection = {"id": "current", "user": {"id": 11}, "is_enabled": True, "rights": {"can_reply": True}}
        sent = {"business_connection_id": "current", "chat": {"id": 22}, "message_id": 1,
                "text": "CODEX BRIDGE OK"}
        with (patch("check_telegram_bot._request", side_effect=[connection, sent]) as request,
              patch("check_telegram_bot._run_local_codex", new_callable=AsyncMock) as codex,
              patch("builtins.input", return_value="SEND"), patch("builtins.print")):
            _send_codex_test_reply(token, probe)
            codex.assert_awaited_once()
        self.assertEqual(request.call_args_list, [
            call(token, "getBusinessConnection", {"business_connection_id": "current"}),
            call(token, "sendMessage", {"business_connection_id": "current", "chat_id": 22, "text": "CODEX BRIDGE OK"}),
        ])

    def test_round_trip_cancels_without_local_confirmation(self):
        probe = ProbeResult("current", 22, ConnectionStatus(True, True, ()))
        with (patch("check_telegram_bot._request") as request,
              patch("check_telegram_bot._run_local_codex", new_callable=AsyncMock),
              patch("builtins.input", return_value=""), patch("builtins.print")):
            with self.assertRaises(BotCheckError):
                _send_codex_test_reply("123456:synthetic_token", probe)
            request.assert_not_called()

    def test_round_trip_refuses_extra_or_changed_rights(self):
        token = "123456:synthetic_token"
        with (patch("check_telegram_bot._request") as request,
              patch("check_telegram_bot._run_local_codex", new_callable=AsyncMock) as codex):
            _send_codex_test_reply(token, ProbeResult("current", 22, ConnectionStatus(True, True, ("can_edit_name",))))
            codex.assert_not_awaited()
            request.assert_not_called()
        connection = {"id": "current", "user": {"id": 11}, "is_enabled": False, "rights": {"can_reply": True}}
        with (patch("check_telegram_bot._request", return_value=connection) as request,
              patch("check_telegram_bot._run_local_codex", new_callable=AsyncMock),
              patch("builtins.input", return_value="SEND"), patch("builtins.print")):
            with self.assertRaises(BotCheckError):
                _send_codex_test_reply(token, ProbeResult("current", 22, ConnectionStatus(True, True, ())))
            request.assert_called_once_with(token, "getBusinessConnection", {"business_connection_id": "current"})

    def test_round_trip_rejects_arbitrary_outgoing_text(self):
        with patch("check_telegram_bot.urllib.request.build_opener") as build:
            with self.assertRaises(BotCheckError):
                _request("123456:synthetic_token", "sendMessage", {
                    "business_connection_id": "current", "chat_id": 22, "text": "unapproved text",
                })
            build.assert_not_called()


if __name__ == "__main__":
    unittest.main()
