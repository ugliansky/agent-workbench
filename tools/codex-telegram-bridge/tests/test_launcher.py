from dataclasses import replace
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from binding import BindingStore, ChatBinding, SavedConversation
from check_telegram_bot import BotCheckError
from reviewed_telegram import main
from token_store import TokenStore, load_bot_token


TOKEN = "123456:synthetic_token"


class LauncherTests(unittest.TestCase):
    def test_current_project_restores_its_settings_and_can_start_fresh(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "project"
            workspace.mkdir()
            saved = SavedConversation(str(workspace), True, ("github.com",), "thread", model="synthetic-model")
            binding = ChatBinding(123, 11, "connection", 22, 22, 7).with_conversation(saved)
            with BindingStore(root / "state", root / "keys") as store:
                store.save(binding)
            for args, expected_read_only, hosts, model in (
                    ([], True, ("github.com",), "synthetic-model"),
                    (["--new-session", "--offline"], False, (), None),
                    (["--model", "another-model"], True, ("github.com",), "another-model")):
                with self.subTest(args=args):
                    reader = Mock(return_value=TOKEN)
                    with (patch("reviewed_telegram.Path.cwd", return_value=workspace),
                          patch("reviewed_telegram.sys.stdin.isatty", return_value=True),
                          patch("reviewed_telegram.BindingStore.default",
                                return_value=BindingStore(root / "state", root / "keys")),
                          patch("reviewed_telegram.run_reviewed_conversation", new_callable=AsyncMock) as run,
                          patch("builtins.print")):
                        self.assertEqual(main(args, launcher=True, token_reader=reader), 0)
                    self.assertEqual(run.await_args.args, (TOKEN, workspace, 20))
                    self.assertTrue(run.await_args.kwargs["workspace_agent"])
                    self.assertTrue(run.await_args.kwargs["resume"])
                    self.assertEqual(run.await_args.kwargs["workspace_read_only"], expected_read_only)
                    self.assertEqual(tuple(run.await_args.kwargs["network_hosts"]), hosts)
                    self.assertEqual(run.await_args.kwargs["model"], model)
                    reader.assert_called_once_with()

    def test_unlimited_launcher_forwards_explicit_mode_and_rejects_conflicting_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reader = Mock(return_value=TOKEN)
            with (patch("reviewed_telegram.Path.cwd", return_value=root),
                  patch("reviewed_telegram.sys.stdin.isatty", return_value=True),
                  patch("reviewed_telegram.BindingStore.default", return_value=BindingStore(root / "state", root / "keys")),
                  patch("reviewed_telegram.run_reviewed_conversation", new_callable=AsyncMock) as run,
                  patch("builtins.print")):
                self.assertEqual(main(["--unlimited"], launcher=True, token_reader=reader), 0)
                self.assertTrue(run.await_args.kwargs["unlimited"])
                self.assertTrue(run.await_args.kwargs["workspace_agent"])
            for arguments in (["--unlimited", "--turns", "5"], ["--unlimited", "--minutes", "60"]):
                with self.subTest(arguments=arguments), patch("sys.stderr"):
                    with self.assertRaises(SystemExit) as error:
                        main(arguments, launcher=True, token_reader=reader)
                    self.assertEqual(error.exception.code, 2)

    def test_token_replacement_does_not_start_a_session(self):
        reader = Mock(return_value=TOKEN)
        with (patch("reviewed_telegram.sys.stdin.isatty", return_value=True),
              patch("reviewed_telegram.run_reviewed_conversation", new_callable=AsyncMock) as run):
            self.assertEqual(main(["--set-token"], launcher=True, token_reader=reader), 0)
        reader.assert_called_once_with(replace=True)
        run.assert_not_called()

    def test_binding_preserves_each_project_and_loads_legacy_conversation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = SavedConversation(str(root / "one"), False, (), "thread-one", model="model-one")
            second = SavedConversation(str(root / "two"), True, ("github.com",), "thread-two", pending=True)
            legacy = ChatBinding(123, 11, "connection", 22, 22, 7, conversation=first)
            updated = legacy.with_conversation(second)
            with BindingStore(root / "state", root / "keys") as store:
                store.save(updated)
            with BindingStore(root / "state", root / "keys") as store:
                restored = store.load()
                self.assertEqual(restored.conversation_for(Path(first.workspace)), first)
                self.assertEqual(restored.conversation_for(Path(second.workspace)), second)
                changed = replace(first, thread_id="thread-new")
                store.save(restored.with_conversation(changed))
                self.assertEqual(store.load().conversation_for(Path(second.workspace)), second)
                self.assertEqual(store.load().conversation_for(Path(first.workspace)), changed)

    def test_saved_token_is_reused_and_invalid_replacement_does_not_overwrite_it(self):
        store = Mock()
        store.load.return_value = TOKEN
        with (patch("token_store.TokenStore", return_value=store),
              patch("token_store.read_bot_token", return_value=TOKEN) as read,
              patch("token_store.check_bot_identity", side_effect=BotCheckError("invalid credential")) as identity):
            self.assertEqual(load_bot_token(), TOKEN)
            read.assert_not_called()
            identity.assert_not_called()
            with self.assertRaises(BotCheckError):
                load_bot_token(replace=True)
            store.save.assert_not_called()

    def test_first_token_is_verified_before_storage_and_is_not_printed(self):
        store = Mock()
        store.load.return_value = None
        with (patch("token_store.TokenStore", return_value=store),
              patch("token_store.read_bot_token", return_value=TOKEN),
              patch("token_store.check_bot_identity", return_value=(123, "synthetic_bot", True)) as identity,
              patch("builtins.print") as output):
            self.assertEqual(load_bot_token(), TOKEN)
            identity.assert_called_once_with(TOKEN)
            store.save.assert_called_once_with(TOKEN)
            self.assertNotIn(TOKEN, str(output.call_args_list))

    def test_native_keyring_error_does_not_expose_secret_and_cancels_timer(self):
        secret = Mock()
        secret.password_store_sync.side_effect = RuntimeError(TOKEN)
        with (patch("token_store._libsecret", return_value=(secret, SimpleNamespace(Error=RuntimeError), Mock())),
              patch("token_store.threading.Timer") as timer):
            store = TokenStore()
            with self.assertRaises(BotCheckError) as error:
                store.save(TOKEN)
            self.assertNotIn(TOKEN, str(error.exception))
            timer.return_value.cancel.assert_called_once()
