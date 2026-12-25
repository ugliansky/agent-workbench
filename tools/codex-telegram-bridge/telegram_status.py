"""One editable status message in the locally authorized Telegram chat."""

from datetime import datetime
from pathlib import Path
import sys
import time

from binding import BindingError
from bridge import render
from check_telegram_bot import BotCheckError


def _percent(used, capacity):
    if type(used) is int and type(capacity) is int and used >= 0 and capacity > 0:
        return 100 if used >= capacity else round(100 * used / capacity)
    return None


def _bar(percent):
    if percent is None:
        return "—"
    filled = round(percent / 10)
    return "█" * filled + "░" * (10 - filled) + f" {percent}%"


def _window_name(minutes):
    if type(minutes) is not int or minutes <= 0:
        return "Лимит"
    if minutes % 1440 == 0:
        return f"Лимит {minutes // 1440}д"
    if minutes % 60 == 0:
        return f"Лимит {minutes // 60}ч"
    return f"Лимит {minutes}м"


def status_text(workspace, bridge, deadline, completed, turns, queued, *, persistent, started_at, state=None):
    state = state or ("approval" if bridge.has_pending_file_review else bridge.state)
    icon, description = {
        "idle": ("🟢", "Готов к работе"),
        "starting": ("🟡", "Начинаю задачу"),
        "running": ("🟡", "Выполняю задачу"),
        "approval": ("🟠", "Ожидаю согласования"),
        "stopping": ("🟡", "Останавливаюсь"),
        "closed": ("⚪", "Сессия завершена"),
    }.get(state, ("⚪", "Недоступен"))
    model = bridge.model if isinstance(bridge.model, str) else "модель —"
    model = render(model, limit=80)
    usage = bridge.token_usage if isinstance(bridge.token_usage, dict) else {}
    last = usage.get("last")
    used = last.get("totalTokens") if isinstance(last, dict) else None
    context = _percent(used, usage.get("modelContextWindow"))
    context_label = f"{context}%" if context is not None else "—"
    path = str(workspace)
    if workspace.is_relative_to(Path.home()):
        path = "~/" + str(workspace.relative_to(Path.home()))
    lines = [
        f"{icon} Codex · {render(workspace.name, limit=80)} · {model} · контекст {context_label}",
        description,
        f"📁 {render(path, limit=300)}",
        "",
        f"Контекст  {_bar(context)}" + (" занято" if context is not None else ""),
    ]
    limits = bridge.rate_limits if isinstance(bridge.rate_limits, dict) else {}
    windows = []
    for key in ("primary", "secondary"):
        window = limits.get(key)
        if isinstance(window, dict) and type(window.get("usedPercent")) is int:
            line = (f"{_window_name(window.get('windowDurationMins'))}  "
                    f"{_bar(max(0, min(100, window['usedPercent'])))} использовано")
            reset = window.get("resetsAt")
            if type(reset) is int and reset > 0:
                try:
                    line += " · сброс " + datetime.fromtimestamp(reset).strftime("%d.%m %H:%M")
                except (ValueError, OSError, OverflowError):
                    pass
            windows.append(line)
    lines.extend(windows or ["Лимиты  —"])
    remaining = None if deadline is None else max(0, int((deadline - time.monotonic() + 59) // 60))
    time_status = "Время без лимита" if remaining is None else f"Осталось {remaining} мин."
    reply_limit = "∞" if turns is None else turns
    lines.extend(["", f"Ответов {completed}/{reply_limit} · {time_status}",
                  f"Очередь: {queued} · {'Контекст сохраняется' if persistent else 'Временный диалог'}",
                  f"Запуск: {started_at}"])
    return "\n".join(lines)


class TelegramStatusPanel:
    """Track only the verified message created for this panel; never unpin all."""

    def __init__(self, token, binding, *, post, send, verify, save_id):
        self.token = token
        self.binding = binding
        self.post = post
        self.send = send
        self.verify = verify
        self.save_id = save_id
        self.message_id = binding.status_message_id
        self.last_text = None
        self.pin_attempted = False
        self.failed = False
        self.last_update = 0.0

    def _scope(self):
        return {"business_connection_id": self.binding.connection_id, "chat_id": self.binding.chat_id,
                "message_id": self.message_id}

    def _verify(self):
        self.verify(self.token, self.binding, self.binding.bot_id)

    def _edit(self, text):
        result = self.post(self.token, "editMessageText", {
            **self._scope(), "text": text, "link_preview_options": {"is_disabled": True},
        })
        if (not isinstance(result, dict) or result.get("business_connection_id") != self.binding.connection_id
                or not isinstance(result.get("chat"), dict) or result["chat"].get("id") != self.binding.chat_id
                or result.get("message_id") != self.message_id or result.get("text") != text):
            raise BotCheckError("Could not verify the edited status message")

    def refresh(self, text, *, force=False):
        if self.failed and not force:
            return
        if self.pin_attempted and not force:
            if text == self.last_text:
                return
            if (self.last_text is not None and time.monotonic() - self.last_update < 2
                    and text.splitlines()[1:2] == self.last_text.splitlines()[1:2]):
                return
        try:
            self._verify()
            if self.message_id is None:
                message_id = self.send(self.token, self.binding, text)
                self.save_id(message_id)
                self.message_id = message_id
                self.last_text = text
            elif text != self.last_text:
                self._edit(text)
                self.last_text = text
            self.failed = False
            self.last_update = time.monotonic()
        except (BotCheckError, BindingError, OSError) as error:
            self.failed = True
            print(f"Telegram status panel unavailable ({error}). Use /start to try again.", file=sys.stderr)
            return
        if not self.pin_attempted or force:
            self.pin_attempted = True
            try:
                self._verify()
                if self.post(self.token, "pinChatMessage", {**self._scope(), "disable_notification": True}) is not True:
                    raise BotCheckError("Could not verify the pinned status message")
            except BotCheckError as error:
                print(f"Could not pin Telegram status panel ({error}). The message can be pinned manually.", file=sys.stderr)

    def close(self):
        if self.message_id is None:
            return
        try:
            self._verify()
            if self.post(self.token, "unpinChatMessage", self._scope()) is not True:
                raise BotCheckError("Could not verify that the status message was unpinned")
            self.save_id(None)
        except (BotCheckError, BindingError, OSError) as error:
            print(f"Could not unpin Telegram status panel ({error}).", file=sys.stderr)
        try:
            self._verify()
            self._edit("⚪ Codex · Сессия завершена.")
        except (BotCheckError, OSError) as error:
            print(f"Could not update the closed Telegram status panel ({error}).", file=sys.stderr)
