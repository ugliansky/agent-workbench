"""Store the Telegram credential with the desktop's Secret Service."""

import re
import threading

from check_telegram_bot import BotCheckError, check_bot_identity, read_bot_token


_ATTRIBUTES = {"application": "codex-telegram-bridge", "credential": "telegram-bot-token"}


def _libsecret():
    try:
        import gi
        gi.require_version("Secret", "1")
        from gi.repository import Gio, GLib, Secret
    except (ImportError, ValueError):
        raise BotCheckError(
            "Для системного хранилища нужны python3-gi и gir1.2-secret-1. "
            "Установи их или используй reviewed_telegram.py с ручным вводом токена."
        ) from None
    return Secret, GLib, Gio


class TokenStore:
    def __init__(self):
        self.secret, self.glib, self.gio = _libsecret()
        self.schema = self.secret.Schema.new(
            "org.codex.TelegramBridge", self.secret.SchemaFlags.NONE,
            {"application": self.secret.SchemaAttributeType.STRING,
             "credential": self.secret.SchemaAttributeType.STRING},
        )

    def _call(self, operation, *args):
        cancellable = self.gio.Cancellable()
        timer = threading.Timer(60, cancellable.cancel)
        timer.daemon = True
        timer.start()
        try:
            return operation(*args, cancellable)
        except self.glib.Error:
            raise BotCheckError(
                "Системное хранилище токена недоступно или не разблокировано. "
                "Проверь GNOME Keyring / Secret Service и повтори запуск."
            ) from None
        finally:
            timer.cancel()

    def load(self):
        token = self._call(self.secret.password_lookup_sync, self.schema, _ATTRIBUTES)
        if token is not None:
            _validate_token(token)
        return token

    def save(self, token):
        _validate_token(token)
        saved = self._call(self.secret.password_store_sync, self.schema, _ATTRIBUTES,
                           self.secret.COLLECTION_DEFAULT, "Codex Telegram Bridge", token)
        if not saved:
            raise BotCheckError("Не удалось сохранить токен в системном хранилище.")


def _validate_token(token):
    if not isinstance(token, str) or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise BotCheckError("Неверный формат токена Telegram. Замени его через codex-tg --set-token.")


def load_bot_token(*, replace=False):
    store = TokenStore()
    if not replace:
        saved = store.load()
        if saved is not None:
            return saved
    token = read_bot_token()
    _validate_token(token)
    _, username, supported = check_bot_identity(token)
    if not supported:
        raise BotCheckError("У этого бота отключена Chat Automation. Токен не сохранён.")
    store.save(token)
    print(f"Токен @{username} сохранён в системном хранилище.")
    return token
