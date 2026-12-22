"""Bounded, human-readable summaries of Codex approval requests."""

import re
import unicodedata


def _safe_text(value, limit):
    if not isinstance(value, str):
        return ""
    text = "".join(character for character in value
                   if character in "\n\t" or not unicodedata.category(character).startswith("C"))
    # Avoid exposing common credential forms embedded in tool arguments.
    text = re.sub(r"(https?://)[^/\s@]+@", r"\1[скрыто]@", text, flags=re.IGNORECASE)
    text = re.sub(r"(?i)\b(authorization\s*[:=]\s*(?:bearer|basic)\s+)[^\s'\"]+", r"\1[скрыто]", text)
    text = re.sub(r"(?i)(\b[A-Z_]*(?:TOKEN|PASSWORD|SECRET|API_KEY)[A-Z_]*\s*=\s*|--(?:token|password|secret|api-key)(?:=|\s+))"
                  r"(?:\"[^\"]*\"|'[^']*'|[^\s;]+)", r"\1[скрыто]", text)
    return text if len(text) <= limit else text[:limit] + "… (сокращено)"


def rejected_action_details(category, params):
    if not isinstance(params, dict):
        return ""
    lines = []
    if category == "command":
        command = _safe_text(params.get("command"), 1500)
        if command:
            lines.append("Команда:\n" + command)
        else:
            lines.append("Codex не передал текст команды.")
    context = params.get("networkApprovalContext")
    if isinstance(context, dict):
        host = _safe_text(context.get("host"), 200)
        protocol = _safe_text(context.get("protocol"), 30)
        if host:
            lines.append("Сетевой адрес: " + host + (f" ({protocol})" if protocol else ""))
    permissions = params.get("additionalPermissions") or params.get("permissions")
    if isinstance(permissions, dict):
        requested = []
        if permissions.get("network"):
            requested.append("сетевой доступ")
        if permissions.get("fileSystem"):
            requested.append("дополнительный доступ к файлам")
        if requested:
            lines.append("Запрошены разрешения: " + ", ".join(requested))
    reason = _safe_text(params.get("reason"), 600)
    if reason:
        lines.append("Причина, указанная Codex: " + reason)
    elif lines:
        lines.append("Codex не указал причину запроса.")
    details = "\n\n".join(lines)
    encoded = details.encode("utf-16-le")
    if len(encoded) > 6000:
        return encoded[:5970].decode("utf-16-le", errors="ignore") + "… (сокращено)"
    return details
