"""Inline approval controls bound to one published native Codex request."""

import json
import sys

from check_telegram_bot import BotCheckError


def approval_keyboard(code, *, allow_session=False):
    rows = [[{"text": "Разрешить один раз", "callback_data": f"cx:{code}:approve"},
             {"text": "Отклонить", "callback_data": f"cx:{code}:deny"}]]
    if allow_session:
        rows.append([{"text": "Разрешать в этой сессии", "callback_data": f"cx:{code}:session"}])
    return {"inline_keyboard": rows}



def approval_text(category, preview, *, allow_session=False):
    parts, entities = [], []

    def append(text, kind=None):
        offset = sum(len(part.encode("utf-16-le")) // 2 for part in parts)
        parts.append(text)
        if kind:
            entity = {"type": kind, "offset": offset, "length": len(text.encode("utf-16-le")) // 2}
            if kind == "pre":
                entity["language"] = "json"
            entities.append(entity)

    if category == "command":
        context = json.loads(preview)
        append("Codex запрашивает разрешение", "bold")
        append("\n\nКоманда\n")
        # Telegram entities preserve the complete command as literal code.
        append(context["command"], "pre")
        entities[-1]["language"] = "bash"
        append("\n\nРабочая папка\n")
        append(context["cwd"], "code")
        if context.get("reason"):
            append("\n\nПричина\n")
            append(context["reason"])
        if context.get("additionalPermissions"):
            append("\n\nДополнительные разрешения\n")
            append(json.dumps(context["additionalPermissions"], ensure_ascii=False, indent=2), "pre")
        if context.get("networkApprovalContext"):
            append("\n\nСетевой доступ\n")
            context_network = context["networkApprovalContext"]
            append(json.dumps(context_network, ensure_ascii=False, indent=2), "pre")
        append("\n\nПодтверждение может разрешить выполнение вне песочницы.")
    else:
        append("Codex запрашивает изменение файла", "bold")
        append("\n\n")
        append(preview, "pre")
    if allow_session:
        append("\n\n«В этой сессии» — запомнить эту команду, папку и запрошенный доступ до конца сессии.")
    append("\n\nВыбери действие в течение 60 секунд.")
    return "".join(parts), entities


def find_approval_callback(updates, scope, code, message_id, after):
    matches = []
    for update in updates:
        if not isinstance(update, dict) or type(update.get("update_id")) is not int or update["update_id"] <= after:
            continue
        query = update.get("callback_query")
        if not isinstance(query, dict) or not isinstance(query.get("id"), str) or not 0 < len(query["id"]) <= 256:
            continue
        sender, message = query.get("from"), query.get("message")
        if (not isinstance(sender, dict) or sender.get("id") != scope.operator_id or sender.get("is_bot") is not False
                or not isinstance(message, dict) or message.get("message_id") != message_id
                or not isinstance(message.get("chat"), dict) or message["chat"].get("id") != scope.chat_id
                or message["chat"].get("type") != "private"
                or message.get("business_connection_id", scope.connection_id) != scope.connection_id
                or message.get("forward_origin") is not None or query.get("inline_message_id") is not None):
            continue
        # Some callback responses omit optional business sender fields.
        author = message.get("from")
        if author is not None and (not isinstance(author, dict) or author.get("id") != scope.account_id):
            continue
        bot = message.get("sender_business_bot")
        if bot is not None and (not isinstance(bot, dict) or bot.get("id") != scope.bot_id):
            continue
        data = query.get("data")
        for action in ("deny", "approve", "session"):
            if data == f"cx:{code}:{action}":
                matches.append((update["update_id"], action, query["id"]))
    # Honor a refusal if both buttons were pressed in the same polling batch.
    return min(matches, key=lambda match: (match[1] != "deny", match[0]), default=None)


def answer_callback(token, query_id, text, post):
    try:
        post(token, "answerCallbackQuery", {"callback_query_id": query_id, "text": text, "cache_time": 0})
    except BotCheckError as error:
        print(f"Could not acknowledge Telegram approval button ({error}).", file=sys.stderr)


def remove_approval_buttons(token, scope, message_id, *, post, verify):
    try:
        verify(token, scope, scope.bot_id)
        result = post(token, "editMessageReplyMarkup", {
            "business_connection_id": scope.connection_id, "chat_id": scope.chat_id,
            "message_id": message_id, "reply_markup": {"inline_keyboard": []},
        })
        if (not isinstance(result, dict) or result.get("message_id") != message_id
                or result.get("business_connection_id") != scope.connection_id
                or not isinstance(result.get("chat"), dict) or result["chat"].get("id") != scope.chat_id):
            raise BotCheckError("Could not verify the cleared approval buttons")
    except BotCheckError as error:
        print(f"Could not clear Telegram approval buttons ({error}).", file=sys.stderr)
