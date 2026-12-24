"""Minimal JSONL client for a private Codex App Server subprocess."""

import asyncio
import json
from pathlib import Path
import re
import shutil

from local_review import PROTECTED_WORKSPACE_PATHS
from approval_report import rejected_action_details


_CHAT_DISABLED_FEATURES = (
    "apps", "plugins", "browser_use", "computer_use", "hooks", "multi_agent",
    "multi_agent_v2", "goals", "skill_mcp_dependency_install", "shell_snapshot",
    "shell_tool", "unified_exec", "remote_plugin", "in_app_local_automation",
)
_RATE_LIMIT_READ_TIMEOUT_SECONDS = 5
WORKSPACE_PROFILE = "telegram_bridge_workspace"
DEVELOPMENT_NETWORK_HOSTS = (
    "github.com", "api.github.com", "codeload.github.com", "raw.githubusercontent.com",
    "gitlab.com", "codeberg.org", "bitbucket.org", "registry.npmjs.org",
    "pypi.org", "files.pythonhosted.org", "repo.maven.apache.org", "crates.io",
    "index.crates.io", "static.crates.io", "proxy.golang.org", "sum.golang.org",
)


class ProtocolError(RuntimeError):
    pass


class AppServer:
    def __init__(self, workspace: Path, *, review_file_changes=False, chat_only=False, workspace_agent=False,
                 workspace_read_only=False, disabled_mcp_servers=(), network_hosts=()):
        self.workspace = workspace.resolve(strict=True)
        if chat_only and review_file_changes:
            raise ProtocolError("File review requires a local execution environment")
        self.review_file_changes = review_file_changes
        self.chat_only = chat_only
        self.workspace_agent = workspace_agent
        self.workspace_read_only = workspace_read_only
        self.network_hosts = tuple(dict.fromkeys(network_hosts))
        if self.network_hosts and (not workspace_agent or any(host not in DEVELOPMENT_NETWORK_HOSTS for host in self.network_hosts)):
            raise ProtocolError("Network access requires explicitly selected public development hosts in agent mode")
        self._workspace_network = {"enabled": False}
        if self.network_hosts:
            self._workspace_network = {
                "enabled": True, "mode": "full", "allow_local_binding": False,
                "allow_upstream_proxy": False, "enable_socks5": False, "enable_socks5_udp": False,
                "dangerously_allow_all_unix_sockets": False, "dangerously_allow_non_loopback_proxy": False,
                "domains": dict.fromkeys(self.network_hosts, "allow"),
            }
        self.restricted = chat_only or workspace_agent
        self.disabled_mcp_servers = disabled_mcp_servers
        self._features = tuple(feature for feature in _CHAT_DISABLED_FEATURES
                               if not workspace_agent or feature not in {"shell_tool", "unified_exec"})
        self._workspace_filesystem = None
        self.events = asyncio.Queue(maxsize=256)
        self._pending = {}
        self._expired_rate_limit_reads = set()
        self._next_id = 0
        self._process = None
        self._reader = None
        self.failed = False

    async def __aenter__(self):
        args = ["codex", "app-server", "--listen", "stdio://"]
        if self.restricted:
            args += ["--strict-config", "-c", 'web_search="disabled"',
                     "-c", "project_doc_max_bytes=0", "-c", "memories.use_memories=false",
                     "-c", "memories.generate_memories=false", "-c", "allow_login_shell=false"]
            for feature in self._features:
                args += ["--disable", feature]
            for name in self.disabled_mcp_servers:
                if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
                    raise ProtocolError("Unsupported configured MCP server name")
                args += ["-c", f"mcp_servers.{name}.enabled=false"]
        if self.workspace_agent:
            executable = shutil.which("codex")
            if executable is None:
                raise ProtocolError("Codex CLI is unavailable")
            binary = str(Path(executable).resolve(strict=True))
            args[0] = binary
            if self.workspace_read_only:
                workspace_access = "read"
                workspace_rule = '"read"'
            else:
                workspace_access = {".": "write", **dict.fromkeys(PROTECTED_WORKSPACE_PATHS, "read")}
                workspace_rule = "{" + ",".join(f"{json.dumps(path)}={json.dumps(access)}"
                                                for path, access in workspace_access.items()) + "}"
            self._workspace_filesystem = {":minimal": "read", ":workspace_roots": workspace_access, binary: "read"}
            filesystem = f'":minimal"="read",":workspace_roots"={workspace_rule},{json.dumps(binary)}="read"'
            args += ["-c", f'default_permissions="{WORKSPACE_PROFILE}"',
                     "-c", f"permissions.{WORKSPACE_PROFILE}.filesystem={{{filesystem}}}",
                     "-c", 'shell_environment_policy.inherit="none"',
                     "-c", 'shell_environment_policy.include_only=["PATH"]',
                     "-c", 'shell_environment_policy.set.PATH="/usr/bin:/bin"',
                     "-c", "shell_environment_policy.ignore_default_excludes=false"]
            if self.network_hosts:
                rules = ",".join(f"{key}={json.dumps(value)}" for key, value in self._workspace_network.items() if key != "domains")
                domains = ",".join(f'{json.dumps(host)}="allow"' for host in self.network_hosts)
                args += ["--enable", "network_proxy", "-c", f"permissions.{WORKSPACE_PROFILE}.network={{{rules},domains={{{domains}}}}}"]
            else:
                args += ["-c", f"permissions.{WORKSPACE_PROFILE}.network.enabled=false"]
        self._process = await asyncio.create_subprocess_exec(
            *args,
            cwd=self.workspace,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=8 * 1024 * 1024,
        )
        self._reader = asyncio.create_task(self._read())
        try:
            initialization = {"clientInfo": {"name": "local_mock_bridge", "version": "0.1.0"}}
            if self.restricted:
                initialization["capabilities"] = {"experimentalApi": True}
            await self.request("initialize", initialization)
            await self._send({"method": "initialized", "params": {}})
        except BaseException:
            await self.__aexit__(None, None, None)
            raise
        return self

    async def enabled_chat_mcp_servers(self):
        result = await self.request("config/read", {"cwd": str(self.workspace), "includeLayers": False})
        config = result.get("config", {})
        features, memories = config.get("features") or {}, config.get("memories") or {}
        if (any(features.get(feature) is not False for feature in self._features)
                or config.get("web_search") != "disabled" or config.get("project_doc_max_bytes") != 0
                or memories.get("use_memories") is not False or memories.get("generate_memories") is not False
                or config.get("allow_login_shell") is not False):
            raise ProtocolError("App Server did not confirm the requested chat-only configuration")
        if self.workspace_agent:
            profile = (config.get("permissions") or {}).get(WORKSPACE_PROFILE) or {}
            filesystem = {path: access for path, access in (profile.get("filesystem") or {}).items() if access is not None}
            network = {key: value for key, value in (profile.get("network") or {}).items() if value is not None}
            shell = config.get("shell_environment_policy") or {}
            if (config.get("default_permissions") != WORKSPACE_PROFILE or profile.get("extends") is not None
                    or profile.get("workspace_roots") or profile.get("credentials")
                    or filesystem != self._workspace_filesystem or network != self._workspace_network
                    or shell.get("inherit") != "none" or shell.get("include_only") != ["PATH"]
                    or (shell.get("set") or {}).get("PATH") != "/usr/bin:/bin"
                    or shell.get("ignore_default_excludes") is not False):
                raise ProtocolError("App Server did not confirm the restricted workspace profile")
            if self.network_hosts:
                if features.get("network_proxy") is not True:
                    raise ProtocolError("App Server did not confirm the native network proxy")
                requirements = await self.request("configRequirements/read", {})
                if (requirements.get("requirements") or {}).get("network") is not None:
                    raise ProtocolError("The managed network profile needs separate local configuration")
        servers = config.get("mcp_servers") or {}
        if not isinstance(servers, dict) or any(not isinstance(server, dict) for server in servers.values()):
            raise ProtocolError("Unexpected configured MCP servers")
        return tuple(name for name, server in servers.items() if server.get("enabled") is not False)

    async def verify_chat_tools(self, thread_id):
        inventory = await self.request("mcpServerStatus/list", {"threadId": thread_id, "detail": "full"})
        servers = inventory.get("data")
        if (not isinstance(servers, list) or inventory.get("nextCursor")
                or any(not isinstance(server, dict) or server.get("tools") != {}
                       or server.get("resources") != [] or server.get("resourceTemplates") != []
                       for server in servers)):
            raise ProtocolError("App Server exposed MCP tools or resources in chat-only mode")

    async def __aexit__(self, *_):
        self._process.stdin.close()
        try:
            await asyncio.wait_for(self._process.wait(), 5)
        except asyncio.TimeoutError:
            self._process.kill()
            await self._process.wait()
        finally:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)

    def abort(self):
        """Stop the subprocess owned by this connection after a protocol failure."""
        self.failed = True
        if self._process is not None and self._process.returncode is None:
            try:
                self._process.terminate()
            except ProcessLookupError:
                pass

    async def _send(self, message):
        self._process.stdin.write((json.dumps(message) + "\n").encode())
        await self._process.stdin.drain()

    async def request(self, method, params):
        if self.failed:
            raise ProtocolError("App Server connection is closed")
        self._next_id += 1
        request_id = self._next_id
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send({"id": request_id, "method": method, "params": params})
            if method == "account/rateLimits/read":
                # Status metadata is optional. A late reply must not break the
                # authorized Codex thread or other pending protocol requests.
                try:
                    return await asyncio.wait_for(asyncio.shield(future), _RATE_LIMIT_READ_TIMEOUT_SECONDS)
                except asyncio.TimeoutError:
                    if not future.done():
                        self._expired_rate_limit_reads.add(request_id)
                        future.cancel()
                    raise
            return await asyncio.wait_for(future, 30)
        except (OSError, asyncio.TimeoutError):
            raise ProtocolError("App Server request failed") from None
        finally:
            self._pending.pop(request_id, None)

    async def _reject_request(self, message):
        method = message["method"]
        reply = {"id": message["id"]}
        category = None
        if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
            reply["result"] = {"decision": "cancel"}
            category = "command" if method == "item/commandExecution/requestApproval" else "file"
        elif method == "item/permissions/requestApproval":
            reply["result"] = {"permissions": {}, "scope": "turn"}
            category = "permissions"
        else:
            reply["error"] = {"code": -32601, "message": "Unsupported local request"}
        await self._send(reply)
        params = message.get("params") or {}
        if isinstance(params, dict):
            self.events.put_nowait({"method": "local/requestRejected", "category": category,
                                    "threadId": params.get("threadId"), "turnId": params.get("turnId"),
                                    "details": rejected_action_details(category, params)})
        else:
            self.events.put_nowait({"method": "local/requestRejected", "category": category})

    async def reply_file_approval(self, request_id, accept: bool):
        if self.failed or not self.review_file_changes:
            raise ProtocolError("Local file review is unavailable")
        await self._send({"id": request_id, "result": {"decision": "accept" if accept else "cancel"}})

    async def reply_command_approval(self, request_id, decision):
        if not self.workspace_agent or self.failed or decision not in {"accept", "decline", "cancel"}:
            raise ProtocolError("Command review is unavailable")
        await self._send({"id": request_id, "result": {"decision": decision}})

    async def _read(self):
        try:
            while line := await self._process.stdout.readline():
                message = json.loads(line)
                if "method" in message and "id" in message:
                    if ((self.review_file_changes and message["method"] == "item/fileChange/requestApproval")
                            or (self.workspace_agent and message["method"] == "item/commandExecution/requestApproval")):
                        self.events.put_nowait(message)
                    else:
                        await self._reject_request(message)
                elif "id" in message:
                    if message["id"] in self._expired_rate_limit_reads:
                        self._expired_rate_limit_reads.remove(message["id"])
                        continue
                    future = self._pending.get(message["id"])
                    if future is None or future.done():
                        raise ProtocolError("Unexpected App Server response")
                    if "error" in message:
                        future.set_exception(ProtocolError("App Server rejected request"))
                    else:
                        future.set_result(message["result"])
                elif self.workspace_agent and message.get("method") in {
                        "thread/tokenUsage/updated", "account/rateLimits/updated", "model/rerouted"}:
                    self.events.put_nowait(message)
                elif message.get("method") in {"turn/started", "turn/completed", "item/completed"}:
                    if message["method"] == "item/completed":
                        item_type = message["params"]["item"]["type"]
                        if item_type != "agentMessage" and not (self.review_file_changes and item_type == "fileChange"):
                            continue
                    self.events.put_nowait(message)
                elif self.review_file_changes and message.get("method") == "item/started":
                    if message["params"]["item"]["type"] == "fileChange":
                        self.events.put_nowait(message)
                elif self.review_file_changes and message.get("method") == "serverRequest/resolved":
                    self.events.put_nowait(message)
        except Exception:
            # Protocol frames may contain private data. Never print them.
            self.abort()
        finally:
            self.failed = True
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(ProtocolError("App Server connection is closed"))
            while not self.events.empty():
                self.events.get_nowait()
            self.events.put_nowait(None)
