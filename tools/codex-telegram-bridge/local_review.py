"""Validate complete file change previews for the trusted local reviewer."""

import json
from pathlib import Path
import stat


MAX_REVIEW_SIZE = 16000
PROTECTED_WORKSPACE_PATHS = (".git", ".agents", ".codex", ".aws")


def _workspace_file(workspace: Path, value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        path = Path(value)
        resolved = path.resolve()
        return (path.is_absolute() and path == resolved and resolved != workspace
                and resolved.is_relative_to(workspace))
    except (OSError, RuntimeError, ValueError):
        return False


def file_review_preview(workspace: Path, request: dict, item: dict, *, remote=False) -> str | None:
    """Return a complete escaped preview for an ordinary workspace add/update."""
    if (request.get("grantRoot") is not None or request.get("itemId") != item.get("id")
            or item.get("type") != "fileChange" or item.get("status") != "inProgress"):
        return None
    changes = item.get("changes")
    if not isinstance(changes, list) or not changes:
        return None
    for change in changes:
        if not isinstance(change, dict) or set(change) != {"path", "kind", "diff"}:
            return None
        kind = change["kind"]
        if (not _workspace_file(workspace, change["path"]) or not isinstance(change["diff"], str)
                or not isinstance(kind, dict) or kind.get("type") not in {"add", "update"}
                or kind.get("move_path") is not None or set(kind) - {"type", "move_path"}):
            return None
        if remote:
            path = Path(change["path"])
            if set(PROTECTED_WORKSPACE_PATHS).intersection(path.relative_to(workspace).parts):
                return None
            try:
                info = path.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError:
                return None
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return None
    # JSON escaping preserves the entire proposed change without interpreting
    # terminal control characters or hiding part of the diff.
    preview = json.dumps({"reason": request.get("reason"), "changes": changes}, ensure_ascii=True, indent=2)
    return preview if len(preview) <= MAX_REVIEW_SIZE else None
