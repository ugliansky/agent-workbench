import tempfile
from dataclasses import asdict, replace
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from binding import BindingError, BindingStore, ChatBinding, SavedConversation
from reviewed_telegram import _discard_pending_updates, _verify_binding, find_bound_command, find_pair_message
from check_telegram_bot import BotCheckError, ConnectionStatus


SAVED = ChatBinding(123, 11, "unique-synthetic-connection", 22, 22, 7)


def message(text, message_id, update_id, *, chat_id=22):
    return {"update_id": update_id, "business_message": {
        "business_connection_id": SAVED.connection_id, "message_id": message_id, "date": 1001,
        "from": {"id": chat_id, "is_bot": False}, "chat": {"id": chat_id, "type": "private"}, "text": text,
    }}


class BindingTests(unittest.TestCase):
    def test_existing_binding_and_saved_conversation_are_compatible(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            with BindingStore(root / "state", root / "keys") as store:
                # The previous on-disk binding format had no conversation field.
                old = asdict(SAVED)
                del old["conversation"]
                del old["status_message_id"]
                del old["conversations"]
                store.path.write_bytes(store._cipher.encrypt(json.dumps({"version": 1, **old}).encode()))
                store.path.chmod(0o600)
                self.assertEqual(store.load(), SAVED)
                conversation = SavedConversation(str(workspace), False, ("github.com",), "synthetic-thread", True)
                store.save(replace(SAVED, conversation=conversation, status_message_id=101).advance(8))
                self.assertNotIn(b"synthetic-thread", store.path.read_bytes())
            with BindingStore(root / "state", root / "keys") as store:
                saved = store.load()
                self.assertEqual(saved.conversation, conversation)
                self.assertEqual(saved.status_message_id, 101)
                self.assertTrue(saved.conversation.pending)
                self.assertTrue(saved.conversation.matches(workspace, False, ("github.com",)))
                self.assertFalse(saved.conversation.matches(workspace, True, ("github.com",)))
                self.assertFalse(saved.conversation.matches(workspace, False, ()))

    def test_encrypted_state_survives_restart_and_rejects_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with BindingStore(root / "state", root / "keys") as store:
                self.assertIsNone(store.load())
                store.save(SAVED)
                self.assertNotIn(SAVED.connection_id.encode(), store.path.read_bytes())
                self.assertEqual(store.path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(store.key_path.stat().st_mode & 0o777, 0o600)
                with self.assertRaises(BindingError):
                    with BindingStore(root / "state", root / "keys"):
                        pass
            with BindingStore(root / "state", root / "keys") as store:
                self.assertEqual(store.load(), SAVED)
                store.save(SAVED.advance(8))
                with self.assertRaises(BindingError):
                    store.load().advance(8)
            with BindingStore(root / "state", root / "keys") as store:
                self.assertEqual(store.load().last_message_id, 8)

    def test_corrupt_encrypted_record_and_missing_key_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with BindingStore(root / "state", root / "keys") as store:
                store.save(SAVED)
                store.path.write_bytes(b"corrupt")
                with self.assertRaises(BindingError):
                    store.load()
                store.key_path.unlink()
            with self.assertRaises(BindingError):
                with BindingStore(root / "state", root / "keys"):
                    pass

    def test_saved_scope_rejects_wrong_bot_and_connection(self):
        with patch("reviewed_telegram._connection_identity") as connection:
            with self.assertRaises(BotCheckError):
                _verify_binding("test", SAVED, 999)
            connection.assert_not_called()
            connection.return_value = (SAVED.account_id, ConnectionStatus(True, True, ()))
            _verify_binding("test", SAVED, SAVED.bot_id)
            connection.assert_called_once_with("test", SAVED.connection_id, expected_owner=11, incoming_sender=22)
            connection.side_effect = BotCheckError("connection invalid")
            with self.assertRaises(BotCheckError):
                _verify_binding("test", SAVED, SAVED.bot_id)

    def test_saved_scope_ignores_old_or_unrelated_messages(self):
        old = message("old prompt", 7, 11)
        stranger = message("unrelated", 8, 12, chat_id=33)
        new = message("ordinary question", 8, 13)
        self.assertEqual(find_bound_command([old, stranger, new], SAVED, 10, "/prompt",
                                            after_message_id=SAVED.last_message_id).text, "ordinary question")
        self.assertIsNone(find_bound_command([old, stranger], SAVED, 10, "/prompt",
                                             after_message_id=SAVED.last_message_id))

    def test_pairing_only_accepts_exact_new_challenge(self):
        old = message("CODEX PAIR xyz", 5, 5)
        valid = message("CODEX PAIR xyz", 7, 7)
        self.assertEqual(find_pair_message([old, valid], "CODEX PAIR xyz", 6).message_id, 7)
        self.assertIsNone(find_pair_message([old], "CODEX PAIR xyz", 6))

    def test_startup_discards_pending_updates_without_using_their_text(self):
        old = message("ignored", 9, 15)
        stranger = message("ignored stranger", 999, 16, chat_id=33)
        with patch("reviewed_telegram._request", side_effect=[[old, stranger], []]) as request:
            self.assertEqual(_discard_pending_updates("test", SAVED), (16, 9))
            self.assertEqual(request.call_args_list[-1].args[2]["offset"], 17)


if __name__ == "__main__":
    unittest.main()
