from copy import deepcopy
import unittest

from binding import ChatBinding
from telegram_approval import approval_keyboard, find_approval_callback


SCOPE = ChatBinding(123, 11, "connection", 22, 22, 1)


def callback():
    return {"update_id": 20, "callback_query": {
        "id": "query", "from": {"id": 22, "is_bot": False}, "data": "cx:abcd1234:approve",
        "message": {"message_id": 10, "business_connection_id": "connection",
                    "chat": {"id": 22, "type": "private"}, "from": {"id": 11, "is_bot": False}},
    }}


class TelegramApprovalTests(unittest.TestCase):
    def test_callback_matches_only_current_operator_message_and_code(self):
        good = callback()
        self.assertEqual(find_approval_callback([good], SCOPE, "abcd1234", 10, 7),
                         (20, "approve", "query"))
        for field, value in (("operator", 33), ("chat", 33), ("message", 11), ("connection", "other"),
                             ("code", "cx:other:approve"), ("author", 44), ("forward", {})):
            bad = deepcopy(good)
            query = bad["callback_query"]
            if field == "operator":
                query["from"]["id"] = value
            elif field == "chat":
                query["message"]["chat"]["id"] = value
            elif field == "message":
                query["message"]["message_id"] = value
            elif field == "connection":
                query["message"]["business_connection_id"] = value
            elif field == "author":
                query["message"]["from"]["id"] = value
            elif field == "forward":
                query["message"]["forward_origin"] = value
            else:
                query["data"] = value
            with self.subTest(field=field):
                self.assertIsNone(find_approval_callback([bad], SCOPE, "abcd1234", 10, 7))
        self.assertIsNone(find_approval_callback([good], SCOPE, "abcd1234", 10, 20))

    def test_refusal_takes_priority_over_two_clicks_in_the_same_batch(self):
        approve = callback()
        deny = deepcopy(approve)
        deny["update_id"] = 21
        deny["callback_query"]["id"] = "denial"
        deny["callback_query"]["data"] = "cx:abcd1234:deny"
        self.assertEqual(find_approval_callback([approve, deny], SCOPE, "abcd1234", 10, 7),
                         (21, "deny", "denial"))

    def test_session_button_is_available_only_when_native_decision_is_supported(self):
        once = approval_keyboard("abcd1234")
        session = approval_keyboard("abcd1234", allow_session=True)
        self.assertEqual(len(once["inline_keyboard"]), 1)
        self.assertEqual(session["inline_keyboard"][-1][0]["text"], "Разрешать в этой сессии")
        self.assertTrue(session["inline_keyboard"][-1][0]["callback_data"].endswith(":session"))
