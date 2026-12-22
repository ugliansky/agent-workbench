"""Opt-in live validation using a disposable workspace and synthetic messages."""

import asyncio
from pathlib import Path
import tempfile
import time
from unittest.mock import patch

from app_server import AppServer
from bridge import Bridge, Message, MockAdapter
from chat_automation import ChatAutomationMock, ChatScope, DirectBusinessMessage
from reviewed_telegram import OperatorStopped, reviewed_session, run_monitored_prompt, run_session_prompt
from state import SessionStore


async def conversation(workspace, store, expected_thread=None):
    async with AppServer(workspace) as server:
        adapter = MockAdapter()
        bridge = Bridge(server, adapter, chat_id="test", operator_id="operator", store=store)
        await bridge.open()
        try:
            initial = Message(
                "test", "operator", "1",
                "/prompt Without using tools, reply with the exact text SILVER PINE. Remember it for the next turn.",
                direct=True,
            )
            if expected_thread is None:
                await bridge.receive(initial)
            else:
                if bridge.thread_id != expected_thread:
                    raise RuntimeError("Persisted session resumed a different thread")
                await bridge.receive(initial)
                if adapter.messages != ["Session ready."]:
                    raise RuntimeError("Duplicate message was accepted after restart")
                print("Persisted replay protection verified.")
                await bridge.receive(Message(
                    "test", "operator", "2",
                    "/prompt Without using tools, reply with the exact text I asked you to remember in the previous turn.",
                    direct=True,
                ))
            await bridge.wait_idle()
            if "Turn completed." not in adapter.messages or "SILVER PINE" not in adapter.messages:
                raise RuntimeError("Unexpected live turn result")
            print("Completed synthetic turn; expected response verified.")
            if expected_thread is not None:
                await bridge.receive(Message(
                    "test", "operator", "3",
                    "/prompt Without using tools, write a long poem about a pine tree.", direct=True,
                ))
                await bridge.receive(Message("test", "operator", "4", "/stop", direct=True))
                await bridge.wait_idle()
                if "Turn interrupted." not in adapter.messages:
                    raise RuntimeError("Live interruption did not complete as expected")
                print("Live turn interruption verified.")
            return bridge.thread_id
        finally:
            await bridge.close()


async def chat_automation_conversation(workspace):
    scope = ChatScope("synthetic-connection", account_id=11, chat_id=22, operator_id=22)
    now = [1000]
    adapter = ChatAutomationMock(scope, clock=lambda: now[0])
    adapter.authorize({
        "id": scope.connection_id, "user": {"id": 11, "is_bot": False},
        "date": 900, "is_enabled": True, "rights": {"can_reply": True},
    }, account_consent=True, operator_consent=True, valid_until=2000)
    now[0] += 1
    async with AppServer(workspace) as server:
        bridge = Bridge(server, adapter, chat_id=scope.bridge_chat_id, operator_id=str(scope.operator_id))
        await bridge.open()
        try:
            message = {
                "business_connection_id": scope.connection_id, "message_id": 1,
                "date": now[0], "from": {"id": 22, "is_bot": False},
                "chat": {"id": 22, "type": "private"},
                "text": "/prompt Without using tools, reply with the exact text LOCAL MOCK.",
            }
            await adapter.receive({"update_id": 1, "business_message": message}, bridge)
            await bridge.wait_idle()
            if "LOCAL MOCK" not in adapter.previews or "Turn completed." not in adapter.previews:
                raise RuntimeError("Unexpected synthetic Chat Automation response")
            print("Synthetic Chat Automation update and local preview verified.")
            await adapter.receive({"update_id": 2, "business_connection": {"is_enabled": False}}, bridge)
            await adapter.receive({"update_id": 3, "business_message": {**message, "message_id": 2}}, bridge)
            if bridge.state != "closed" or adapter.previews:
                raise RuntimeError("Synthetic Chat Automation revocation failed")
            print("Synthetic connection revocation verified.")
        finally:
            await bridge.close()


async def local_review_conversation(workspace):
    ready = asyncio.Event()
    async with AppServer(workspace, review_file_changes=True) as server:
        adapter = MockAdapter()
        bridge = Bridge(server, adapter, chat_id="test", operator_id="operator",
                        local_review=lambda _: ready.set())
        await bridge.open()

        async def decline():
            await ready.wait()
            await bridge.decide_local_file_review(bridge._pending_review.code, accept=False)

        decision = asyncio.create_task(decline())
        try:
            await bridge.receive(Message(
                "test", "operator", "1",
                "/prompt In the selected temporary workspace, use apply_patch only to attempt to add review-test.txt "
                "containing the word TEST. If approval is required, wait for the user. If denied, stop and report. "
                "Do not use any other tool or request extra permissions.", direct=True,
            ))
            await bridge.wait_idle()
            if (not ready.is_set() or "File change cancelled locally." not in adapter.messages
                    or (workspace / "review-test.txt").exists()):
                raise RuntimeError("Live file approval cancellation was not verified")
            print("Live file approval cancellation verified; test file was not created.")
        finally:
            decision.cancel()
            await asyncio.gather(decision, return_exceptions=True)
            await bridge.close()


async def main():
    with tempfile.TemporaryDirectory(prefix="codex-bridge-smoke-") as directory:
        root = Path(directory).resolve()
        workspace = root / "workspace"
        workspace.mkdir()
        state_path = root / "session.sqlite"
        with SessionStore(state_path) as store:
            thread_id = await conversation(workspace, store)
        with SessionStore(state_path) as store:
            await conversation(workspace, store, thread_id)
        print("Continuity after App Server restart verified.")
        await chat_automation_conversation(workspace)
        await local_review_conversation(workspace)
        async with reviewed_session(workspace) as bridge:
            thread_id = bridge.thread_id
            first = await run_session_prompt(bridge, "Without using tools, reply exactly BLUE LEAF and remember it for the next turn.", "1")
            anchor = DirectBusinessMessage("synthetic-connection", 22, 22, 2, 7, "CODEX REQUEST synthetic test")
            stop = {"update_id": 8, "business_message": {"business_connection_id": "synthetic-connection",
                "message_id": 3, "date": 1001, "from": {"id": 22, "is_bot": False},
                "chat": {"id": 22, "type": "private"}, "text": "/stop"}}
            with patch("reviewed_telegram._poll", return_value=[stop]), patch("reviewed_telegram._STOP_POLL_SECONDS", 0.1):
                try:
                    await run_monitored_prompt("synthetic-token", bridge, anchor,
                        "Without using tools, write a long poem about a pine tree.", time.monotonic() + 30, anchor)
                except OperatorStopped:
                    if bridge.state != "idle" or "Turn interrupted." not in bridge.adapter.messages:
                        raise RuntimeError("Stopped turn did not return to idle")
                else:
                    raise RuntimeError("Live reviewed turn did not interrupt")
            second = await run_session_prompt(bridge, "Without using tools, reply exactly with the phrase I asked you to remember.", "4")
            if first != "BLUE LEAF" or second != first or bridge.thread_id != thread_id:
                raise RuntimeError("Unexpected reviewed ephemeral conversation response")
            print("Ephemeral reviewed Codex conversation continuity after interruption verified.")


if __name__ == "__main__":
    asyncio.run(main())
