"""Local-only terminal driver for the mock messaging adapter."""

import argparse
import asyncio
from contextlib import nullcontext
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

from app_server import AppServer, ProtocolError
from bridge import Bridge, Message, MockAdapter
from state import SessionStore, StateError


class ConsoleMockAdapter(MockAdapter):
    def send(self, text: str) -> None:
        super().send(text)
        print(text, flush=True)


async def run(workspace, resume_id, store=None, review_file_changes=False):
    local_review = (lambda text: print(text, file=sys.stderr, flush=True)) if review_file_changes else None
    async with AppServer(workspace, review_file_changes=review_file_changes) as server:
        adapter = ConsoleMockAdapter()
        bridge = Bridge(server, adapter, chat_id="local", operator_id="operator", store=store,
                        local_review=local_review)
        await bridge.open(resume_id)
        print(f"Local thread ID: {bridge.thread_id}", flush=True)
        print("/prompt TEXT, /status, /stop, /quit", flush=True)
        reader = asyncio.StreamReader()
        transport = None
        try:
            transport, _ = await asyncio.get_running_loop().connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(reader), sys.stdin,
            )
            while line := await reader.readline():
                text = line.decode().strip()
                if text == "/quit":
                    break
                command, _, code = text.partition(" ")
                if review_file_changes and command in {"/review-accept", "/review-cancel"}:
                    if not await bridge.decide_local_file_review(code, accept=command == "/review-accept"):
                        print("No matching pending local review.", file=sys.stderr)
                    continue
                await bridge.receive(Message("local", "operator", str(uuid4()), text, direct=True))
        finally:
            if transport is not None:
                transport.close()
            await bridge.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path, help="Explicitly selected local directory")
    parser.add_argument("--resume", help="Thread ID selected by the local operator")
    parser.add_argument("--state", type=Path, help="Optional private local SQLite state file")
    parser.add_argument("--review-file-changes", action="store_true", help="Opt in to one-time local workspace file review")
    args = parser.parse_args()
    if args.review_file_changes and not sys.stdin.isatty():
        parser.error("File review requires an interactive local terminal")
    try:
        with SessionStore(args.state) if args.state else nullcontext() as store:
            asyncio.run(run(args.workspace, args.resume, store, args.review_file_changes))
    except StateError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (ProtocolError, sqlite3.Error, OSError, ValueError, KeyError, TypeError):
        print("Local bridge could not continue safely.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
