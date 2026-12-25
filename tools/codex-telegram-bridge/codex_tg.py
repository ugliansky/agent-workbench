#!/usr/bin/python3
"""Start a Telegram Codex workspace agent from the current project."""

from pathlib import Path
import sys

# Resolve the installed symlink so local modules come from this checkout.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from reviewed_telegram import main
from token_store import load_bot_token


if __name__ == "__main__":
    raise SystemExit(main(launcher=True, token_reader=load_bot_token))
