#!/usr/bin/env python3
"""Deterministic stdio fixture; no model services or command execution."""

import json
import os
import sys
import time
import tomllib

assert sys.argv[1:4] == ["app-server", "--listen", "stdio://"]
options = sys.argv[4:]
chat_only = "--strict-config" in options
workspace_agent = 'default_permissions="telegram_bridge_workspace"' in options
workspace_read_only = any('\":workspace_roots\"=\"read\"' in option for option in options)
assert chat_only or not options
features = {options[index + 1]: False for index, value in enumerate(options) if value == "--disable"}
features.update({options[index + 1]: True for index, value in enumerate(options) if value == "--enable"})
network = {"enabled": False}
for option in options:
    if option.startswith("permissions.telegram_bridge_workspace.network="):
        network = tomllib.loads("network=" + option.partition("=")[2])["network"]
if os.environ.get("FAKE_NO_PROXY"):
    features["network_proxy"] = False
if os.environ.get("FAKE_EXTRA_NETWORK_DOMAIN"):
    network["domains"]["example.test"] = "allow"
workspace = os.getcwd()
thread_id = os.environ.get("FAKE_THREAD_ID", "test-thread")
turn_number = 0
approval = None


def send(message):
    print(json.dumps(message), flush=True)


def response(request, result):
    send({"id": request["id"], "result": result})


def event(method, **params):
    send({"method": method, "params": params})


def item(kind, **fields):
    event("item/completed", threadId=thread_id, turnId=str(turn_number),
          item={"type": kind, **fields})


def complete(status):
    event("turn/completed", threadId=thread_id,
          turn={"id": str(turn_number), "status": status})


def thread(cwd=workspace, status="idle"):
    return {"id": thread_id, "cwd": cwd, "status": {"type": status}}


for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    params = request.get("params", {})
    if method == "initialize":
        if chat_only:
            assert params["capabilities"] == {"experimentalApi": True}
        response(request, {})
    elif method == "initialized":
        continue
    elif method == "thread/read":
        assert params == {"threadId": thread_id, "includeTurns": False}
        response(request, {"thread": thread(os.environ.get("FAKE_SAVED_CWD", workspace), "notLoaded")})
    elif method == "config/read":
        assert chat_only
        config = {
            "features": features, "web_search": os.environ.get("FAKE_WEB_SEARCH", "disabled"),
            "project_doc_max_bytes": 0, "memories": {"use_memories": False, "generate_memories": False},
            "allow_login_shell": False,
            "mcp_servers": {"fixture": {"enabled": "mcp_servers.fixture.enabled=false" not in options}},
        }
        if workspace_agent:
            access = "read" if workspace_read_only else {".": "write", ".git": "read", ".agents": "read",
                                                          ".codex": "read", ".aws": "read"}
            config.update(default_permissions="telegram_bridge_workspace", permissions={"telegram_bridge_workspace": {
                "filesystem": {":minimal": "read", ":workspace_roots": access, os.path.realpath(sys.argv[0]): "read"},
                "network": network,
            }}, shell_environment_policy={"inherit": "none", "include_only": ["PATH"],
                                          "set": {"PATH": "/usr/bin:/bin"}, "ignore_default_excludes": False})
        response(request, {"config": config})
    elif method == "configRequirements/read":
        response(request, {"requirements": {"network": {"enabled": True}} if os.environ.get("FAKE_MANAGED_NETWORK") else None})
    elif method == "mcpServerStatus/list":
        assert chat_only and params == {"threadId": thread_id, "detail": "full"}
        response(request, {"data": [{"tools": {"unexpected": {}} if os.environ.get("FAKE_CHAT_TOOLS") else {},
                                     "resources": [], "resourceTemplates": []}], "nextCursor": None})
    elif method in {"thread/start", "thread/resume"}:
        if os.environ.get("FAKE_REQUIRE_RESUME"):
            assert method == "thread/resume"
        expected = {"cwd": workspace, "sandbox": "read-only"}
        if "model" in params:
            expected["model"] = params["model"]
        if params.get("ephemeral") is True:
            assert method == "thread/start"
            expected["ephemeral"] = True
        if workspace_agent:
            assert "mcp_servers.fixture.enabled=false" in options
            del expected["sandbox"]
            expected.update(permissions="telegram_bridge_workspace", runtimeWorkspaceRoots=[workspace])
        elif chat_only:
            assert "mcp_servers.fixture.enabled=false" in options
            expected["environments"] = []
        if chat_only:
            expected.update(approvalPolicy="on-request", approvalsReviewer="user")
        if method == "thread/resume":
            expected.update(threadId=thread_id, excludeTurns=True)
        assert params == expected
        metadata = {**thread(), "ephemeral": params.get("ephemeral") is True and not os.environ.get("FAKE_PERSISTED")}
        if workspace_agent:
            metadata["environments"] = [{"environmentId": "local", "cwd": workspace, "runtimeWorkspaceRoots": [workspace]}]
        elif chat_only:
            metadata["environments"] = [{"id": "local"}] if os.environ.get("FAKE_CHAT_ENVIRONMENT") else []
        result = {
            "thread": metadata, "model": params.get("model", "synthetic-model"),
            "cwd": workspace, "approvalPolicy": "on-request",
            "approvalsReviewer": os.environ.get("FAKE_REVIEWER", "user"),
            "sandbox": {"type": os.environ.get("FAKE_SANDBOX", "readOnly"), "networkAccess": network["enabled"]},
        }
        if workspace_agent:
            result.update(activePermissionProfile={"id": "telegram_bridge_workspace", "extends": None},
                          runtimeWorkspaceRoots=[workspace])
            if not workspace_read_only:
                result["sandbox"] = {"type": os.environ.get("FAKE_SANDBOX", "workspaceWrite"),
                                     "writableRoots": ["/other"] if os.environ.get("FAKE_EXTRA_WRITABLE_ROOT") else [],
                                     "networkAccess": network["enabled"], "excludeTmpdirEnvVar": True, "excludeSlashTmp": True}
        response(request, result)
    elif method == "account/rateLimits/read":
        assert workspace_agent and params is None
        if os.environ.get("FAKE_SLOW_RATE_LIMITS"):
            time.sleep(0.1)
        response(request, {"rateLimits": {"limitId": "codex",
            "primary": {"usedPercent": 25, "windowDurationMins": 300},
            "secondary": {"usedPercent": 40, "windowDurationMins": 10080}}})
    elif method == "turn/start":
        assert set(params) == {"threadId", "input"} and params["threadId"] == thread_id
        turn_number += 1
        text = params["input"][0]["text"]
        if text == "disconnect":
            sys.exit(0)
        if text == "hold":
            response(request, {"turn": {"id": str(turn_number)}})
            # Match the live server's start acknowledgment before activation.
            time.sleep(0.1)
            event("turn/started", threadId=thread_id, turn={"id": str(turn_number), "status": "inProgress"})
            if workspace_agent:
                event("thread/tokenUsage/updated", threadId=thread_id, turnId=str(turn_number),
                      tokenUsage={"modelContextWindow": 10000, "last": {"totalTokens": 2500}})
            event("turn/completed", threadId="unrelated", turn={"id": str(turn_number), "status": "completed"})
            event("turn/completed", threadId=thread_id, turn={"id": "stale", "status": "completed"})
            continue
        event("turn/started", threadId=thread_id, turn={"id": str(turn_number), "status": "inProgress"})
        item("agentMessage", id="progress", phase="commentary", text="Working")
        response(request, {"turn": {"id": str(turn_number)}})
        if text in {"command-accept", "command-session", "command-deny", "command-stop", "command-expanded", "command-human"}:
            approval = ("item/commandExecution/requestApproval",
                        {"decision": {"command-accept": "accept", "command-session": "accept", "command-deny": "decline", "command-stop": "cancel", "command-expanded": "accept", "command-human": "accept"}[text]})
            send({"method": approval[0], "id": "server-request", "params": {
                "threadId": thread_id, "turnId": str(turn_number), "itemId": "command-test",
                "command": "/bin/bash -c 'git init'", "cwd": workspace,
                "kind": "humanCommand" if text == "command-human" else "command",
                "additionalPermissions": {"network": {"enabled": True}} if text == "command-expanded" else None,
                "reason": "Create a repository in the protected .git directory",
                "availableDecisions": ["accept", "decline", "cancel"],
                "proposedExecpolicyAmendment": ["git", "init"],
            }})
            continue
        if text in {"command", "command-detail", "file", "permission", "unknown"}:
            if text == "command-detail":
                approval = ("item/commandExecution/requestApproval", {"decision": "cancel"})
                send({"method": approval[0], "id": "server-request", "params": {
                    "threadId": thread_id, "turnId": str(turn_number),
                    "command": "git ls-remote https://example.test/fixture.git",
                    "reason": "Network access is required", "networkApprovalContext": {"host": "example.test", "protocol": "https"},
                    "private": "SECRET",
                }})
                continue
            approval = {
                "command": ("item/commandExecution/requestApproval", {"decision": "cancel"}),
                "file": ("item/fileChange/requestApproval", {"decision": "cancel"}),
                "permission": ("item/permissions/requestApproval", {"permissions": {}, "scope": "turn"}),
                "unknown": ("unsupported/request", None),
            }[text]
            send({"method": approval[0], "id": "server-request", "params": {"private": "SECRET"}})
            continue
        if text in {"review-accept", "review-cancel", "review-outside", "review-grant"}:
            file_path = os.path.join(workspace, "test.txt")
            if text == "review-outside":
                file_path = os.path.join(os.path.dirname(workspace), "outside.txt")
            event("item/started", threadId=thread_id, turnId=str(turn_number), item={
                "id": "file-test", "type": "fileChange", "status": "inProgress",
                "changes": [{"path": file_path, "kind": {"type": "add"}, "diff": "SYNTHETIC FILE CONTENT"}],
            })
            method = "item/fileChange/requestApproval"
            approval = (method, {"decision": "accept" if text == "review-accept" else "cancel"})
            send({"method": method, "id": "server-request", "params": {
                "threadId": thread_id, "turnId": str(turn_number), "itemId": "file-test",
                "grantRoot": workspace if text == "review-grant" else None,
            }})
            continue
        if not chat_only:
            item("commandExecution", aggregatedOutput="SECRET LOG")
        event("item/agentMessage/delta", threadId=thread_id, turnId=str(turn_number), delta="SECRET DELTA")
        item("agentMessage", id="answer", text=f"Reply {turn_number}: {text}\x1b")
        complete("completed")
    elif method == "turn/interrupt":
        assert params == {"threadId": thread_id, "turnId": str(turn_number)}
        complete("interrupted")
        response(request, {})
    elif method is None and approval:
        assert request["id"] == "server-request"
        if approval[1] is None:
            assert request["error"]["code"] == -32601
        else:
            assert request["result"] == approval[1]
        accepted = approval[1] in ({"decision": "accept"}, {"decision": "acceptForSession"})
        declined = approval[1] == {"decision": "decline"}
        command = approval[0] == "item/commandExecution/requestApproval"
        approval = None
        if workspace_agent and (accepted or declined):
            answer = ("Command approved." if accepted else "Command declined.") if command else "File review accepted."
            item("agentMessage", id="answer", text=answer)
        complete("completed" if accepted or declined else "interrupted")
    else:
        raise AssertionError("Unexpected request")
