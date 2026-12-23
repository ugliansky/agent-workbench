import unittest
from unittest.mock import patch

from chat_automation import DirectBusinessMessage
from reviewed_telegram import _deliver_text
from telegram_format import telegram_messages, telegram_text


class TelegramFormatTests(unittest.TestCase):
    def test_headings_lists_and_code(self):
        text, entities = telegram_text("# Title\n\n- **First**\n- Second\n\n```python\nprint(42)\n```")
        self.assertEqual(text, "Title\n\n• First\n• Second\n\nprint(42)")
        self.assertEqual([entity["type"] for entity in entities], ["bold", "bold", "pre"])
        self.assertEqual(entities[-1]["language"], "python")

    def test_links_and_nested_code_use_utf16_offsets(self):
        text, entities = telegram_text("😀 **bold `code`** [repo](https://example.test/repo)")
        self.assertEqual(text, "😀 bold code repo")
        self.assertEqual(entities, [
            {"type": "bold", "offset": 3, "length": 4},
            {"type": "code", "offset": 8, "length": 4},
            {"type": "text_link", "offset": 13, "length": 4, "url": "https://example.test/repo"},
        ])

    def test_plain_text_and_table_remain_readable(self):
        self.assertEqual(telegram_text("A normal reply & <text>."), ("A normal reply & <text>.", []))
        text, _ = telegram_text("| Key | Value |\n| --- | --- |\n| a | 1 |")
        self.assertEqual(text, "Key | Value\na | 1")

    def test_long_formatted_answer_splits_without_losing_text_or_utf16_ranges(self):
        source = "**" + "😀" * 3000 + "**\n\n```python\n" + "print(42)\n" * 900 + "```"
        whole, _ = telegram_text(source)
        chunks = list(telegram_messages(source))
        self.assertGreater(len(chunks), 2)
        self.assertEqual("".join(text for text, _ in chunks), whole)
        for text, entities in chunks:
            length = len(text.encode("utf-16-le")) // 2
            self.assertLessEqual(length, 4096)
            for entity in entities:
                self.assertLessEqual(entity["offset"] + entity["length"], length)
        self.assertEqual(chunks[0][1], [{"type": "bold", "offset": 0, "length": 4096}])
        self.assertTrue(all(entity.get("language") == "python"
                            for _, entities in chunks for entity in entities if entity["type"] == "pre"))

    def test_actual_payload_uses_entities_and_verifies_visible_text(self):
        request = DirectBusinessMessage("connection", 22, 22, 7, 8, "synthetic input")
        response = {"business_connection_id": "connection", "chat": {"id": 22}, "message_id": 9, "text": "Hello"}
        with patch("reviewed_telegram._post", return_value=response) as post:
            self.assertEqual(_deliver_text("synthetic-token", request, "**Hello**", markdown=True), 9)
            self.assertEqual(post.call_args.args[2], {
                "business_connection_id": "connection", "chat_id": 22, "text": "Hello",
                "link_preview_options": {"is_disabled": True},
                "entities": [{"type": "bold", "offset": 0, "length": 5}],
            })


if __name__ == "__main__":
    unittest.main()
