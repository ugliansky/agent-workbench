"""Convert Markdown responses into Telegram's text and MessageEntity format."""

import re
from bisect import bisect_right
from urllib.parse import urlsplit

from markdown_it import MarkdownIt


_MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])
_INLINE_STYLES = {"strong": "bold", "em": "italic", "s": "strikethrough"}


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _web_link(url):
    if not isinstance(url, str):
        return None
    try:
        target = urlsplit(url)
        if target.scheme in {"http", "https"} and target.hostname and not target.username and not target.password:
            return {"type": "text_link", "url": url}
    except ValueError:
        pass
    return None


def _render_markdown(markdown: str) -> tuple[str, list[dict]]:
    """Return visible text and non-crossing UTF-16 formatting ranges."""
    parts = []
    entities = []
    entity_keys = set()
    trailing_newlines = 0
    offset = 0
    lists = []
    heading = False
    quote_depth = 0
    table_header = False
    table_cell = 0

    def append(value, marks=()):
        nonlocal offset, trailing_newlines
        if not value:
            return
        length = _units(value)
        for mark in marks:
            if mark is None:
                continue
            start = offset
            size = length
            if mark["type"] not in {"pre", "code"}:
                trimmed = value.lstrip()
                start += length - _units(trimmed)
                size = _units(trimmed.rstrip())
            if size > 0:
                entity = {**mark, "offset": start, "length": size}
                key = tuple(sorted(entity.items()))
                if key not in entity_keys:
                    entity_keys.add(key)
                    entities.append(entity)
        parts.append(value)
        trailing = len(value) - len(value.rstrip("\n"))
        trailing_newlines = trailing_newlines + trailing if trailing == len(value) else trailing
        offset += length

    def newline(count=1):
        if parts:
            append("\n" * max(0, count - trailing_newlines))

    for token in _MARKDOWN.parse(markdown):
        kind = token.type
        if kind == "inline":
            marks = [{"type": "bold"}] if heading or table_header else []
            if quote_depth and (not parts or parts[-1].endswith("\n")):
                append("│ " * quote_depth)
            for child in token.children or []:
                if child.type in {"text", "html_inline"}:
                    append(child.content, marks)
                elif child.type in {"softbreak", "hardbreak"}:
                    append("\n" + "│ " * quote_depth)
                elif child.type == "code_inline":
                    append(child.content, ({"type": "code"},))
                elif child.type == "image":
                    append(child.content or "Изображение", (_web_link(child.attrGet("src")),))
                elif child.type == "link_open":
                    marks.append(_web_link(child.attrGet("href")))
                elif child.type == "link_close":
                    marks.pop()
                elif child.type.removesuffix("_open") in _INLINE_STYLES:
                    marks.append({"type": _INLINE_STYLES[child.type.removesuffix("_open")]})
                elif child.type.removesuffix("_close") in _INLINE_STYLES:
                    marks.pop()
        elif kind == "heading_open":
            newline(2)
            heading = True
        elif kind == "heading_close":
            heading = False
            newline(2)
        elif kind == "paragraph_close":
            newline(1 if lists or quote_depth else 2)
        elif kind in {"bullet_list_open", "ordered_list_open"}:
            lists.append(None if kind == "bullet_list_open" else int(token.attrGet("start") or 1))
        elif kind == "list_item_open":
            newline()
            number = lists[-1]
            append("  " * (len(lists) - 1) + ("• " if number is None else f"{number}. "))
            if number is not None:
                lists[-1] += 1
        elif kind == "list_item_close":
            newline()
        elif kind in {"bullet_list_close", "ordered_list_close"}:
            lists.pop()
            newline(1 if lists else 2)
        elif kind in {"fence", "code_block"}:
            newline(2)
            style = {"type": "pre"}
            language = token.info.strip().partition(" ")[0]
            if re.fullmatch(r"[A-Za-z0-9_+#.-]{1,30}", language):
                style["language"] = language
            append(token.content.rstrip("\n"), (style,))
            newline(2)
        elif kind == "blockquote_open":
            newline()
            quote_depth += 1
        elif kind == "blockquote_close":
            quote_depth -= 1
            newline(1 if quote_depth else 2)
        elif kind == "hr":
            newline(2)
            append("────────")
            newline(2)
        elif kind == "tr_open":
            table_cell = 0
        elif kind in {"th_open", "td_open"}:
            if table_cell:
                append(" | ")
            table_cell += 1
            table_header = kind == "th_open"
        elif kind == "tr_close":
            table_header = False
            newline()
        elif kind == "table_close":
            newline(2)

    text = "".join(parts).rstrip("\n")
    if not text.strip():
        return markdown, []
    entities.sort(key=lambda entity: (entity["offset"], -entity["length"]))
    return text, entities


def telegram_text(markdown: str) -> tuple[str, list[dict]]:
    text, entities = _render_markdown(markdown)
    return text, entities[:100]


def telegram_messages(markdown: str):
    """Split rendered text at character boundaries and rebase formatting ranges."""
    text, entities = _render_markdown(markdown)
    offsets = [0]
    for char in text:
        offsets.append(offsets[-1] + _units(char))
    start = 0
    while start < len(text):
        end = bisect_right(offsets, offsets[start] + 4096) - 1
        if end < len(text):
            # Prefer a nearby line break without generating very short messages.
            boundary = text.rfind("\n", start + (end - start) // 2, end)
            if boundary >= 0:
                end = boundary + 1
        left, right = offsets[start], offsets[end]
        ranges = []
        for entity in entities:
            first = max(left, entity["offset"])
            last = min(right, entity["offset"] + entity["length"])
            if first < last:
                ranges.append({**entity, "offset": first - left, "length": last - first})
        yield text[start:end], ranges[:100]
        start = end
