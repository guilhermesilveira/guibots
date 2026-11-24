"""Small stdio client for the installed Codex App Server."""

import asyncio
import json
import logging
import re


LOG = logging.getLogger(__name__)


class CodexError(RuntimeError):
    pass


class CodexTransportError(CodexError):
    pass


class CodexRejected(CodexError):
    pass


def permission_id(access):
    return f"guibots-{access}"


class AppServer:
    def __init__(self, executable):
        self.executable = executable
        self.process = None
        self.reader = None
        self.pending = {}
        self.next_id = 0
        self.disconnected = False

    async def connect(self):
        if self.process is not None and not self.disconnected and self.process.returncode is None:
            return
        await self.close()
        self.process = await asyncio.create_subprocess_exec(
            self.executable, "app-server", "--listen", "stdio://",
            "-c", "web_search=disabled",
            "-c", "shell_environment_policy.inherit=none",
            "--disable", "apps",
            "--disable", "plugins",
            "--disable", "hooks",
            "--disable", "chronicle",
            "--disable", "browser_use",
            "--disable", "computer_use",
            "--disable", "multi_agent",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024,
        )
        self.disconnected = False
        self.reader = asyncio.create_task(self._read())
        try:
            await self.call("initialize", {
                "clientInfo": {"name": "guibots", "title": "GuiBots", "version": "0.1.0"},
                "capabilities": {
                    "experimentalApi": False,
                    "requestAttestation": False,
                },
            })
            await self._send({"method": "initialized"})
        except BaseException:
            await self.close()
            raise

    async def _send(self, message):
        try:
            self.process.stdin.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
            await asyncio.wait_for(self.process.stdin.drain(), 10)
        except (OSError, TimeoutError) as exc:
            raise CodexTransportError(f"falha no envio ao App Server: {exc}") from exc

    async def call(self, method, params):
        self.next_id += 1
        request_id = self.next_id
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            await self._send({"id": request_id, "method": method, "params": params})
            return await asyncio.wait_for(future, timeout=20)
        except TimeoutError as exc:
            raise CodexTransportError(f"App Server não respondeu a {method}") from exc
        finally:
            self.pending.pop(request_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()

    async def _read(self):
        try:
            while line := await self.process.stdout.readline():
                message = json.loads(line)
                if "id" not in message:
                    continue
                request_id = message["id"]
                if "method" in message:
                    # This client has no interactive approval surface.
                    await self._send({
                        "id": request_id,
                        "error": {"code": -32601, "message": "Interactive server requests are unavailable"},
                    })
                    continue
                future = self.pending.get(request_id)
                if future is None or future.done():
                    continue
                if "error" in message:
                    error = message["error"]
                    future.set_exception(CodexRejected(f"{error.get('code')}: {error.get('message')}"))
                else:
                    future.set_result(message["result"])
        except (OSError, ValueError, KeyError, CodexError) as exc:
            LOG.warning("Canal Codex interrompido: %s", exc)
        finally:
            self.disconnected = True
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(CodexTransportError("canal do App Server encerrado"))

    async def close(self):
        if self.process is None:
            return
        process = self.process
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 3)
        except TimeoutError:
            if process.returncode is None:
                process.kill()
            await process.wait()
        finally:
            if self.reader:
                self.reader.cancel()
                await asyncio.gather(self.reader, return_exceptions=True)
            self.process = self.reader = None

    async def project_config(self, cwd, access):
        config = (await self.call("config/read", {"cwd": cwd, "includeLayers": False}))["config"]
        servers = config.get("mcp_servers") or {}
        if any(not re.fullmatch(r"[a-zA-Z0-9_-]+", name) for name in servers):
            raise CodexRejected("nome de servidor MCP incompatível com o isolamento do GuiBots")
        profile = permission_id(access)
        return {
            **{f"mcp_servers.{name}.enabled": False for name in servers},
            "default_permissions": profile,
            f"permissions.{profile}.filesystem": {
                ":minimal": "read",
                cwd: "write" if access == "workspace-write" else "read",
            },
            f"permissions.{profile}.network.enabled": False,
        }

    @staticmethod
    def verify_thread(response, cwd, access):
        profile = response.get("activePermissionProfile") or {}
        if profile.get("id") != permission_id(access) or response["cwd"] != cwd:
            raise CodexRejected("Codex não confirmou o perfil de permissões e o diretório")
        if response["approvalPolicy"] != "never":
            raise CodexRejected("Codex não confirmou a política de aprovação do GuiBots")

    async def new_thread(self, cwd, access, instructions):
        await self.connect()
        response = await self.call("thread/start", {
            "cwd": cwd, "approvalPolicy": "never",
            "developerInstructions": instructions, "ephemeral": False,
            "config": await self.project_config(cwd, access),
        })
        self.verify_thread(response, cwd, access)
        return response["thread"]["id"]

    async def resume(self, thread_id, cwd, access, instructions):
        await self.connect()
        response = await self.call("thread/resume", {
            "threadId": thread_id, "cwd": cwd,
            "approvalPolicy": "never", "developerInstructions": instructions,
            "excludeTurns": True, "config": await self.project_config(cwd, access),
        })
        self.verify_thread(response, cwd, access)
        if response["thread"]["status"]["type"] == "active":
            raise CodexRejected("a thread já tem um turno ativo")

    async def start_turn(self, thread_id, run_id, prompt, schema):
        response = await self.call("turn/start", {
            "threadId": thread_id, "clientUserMessageId": run_id,
            "input": [{"type": "text", "text": prompt, "text_elements": []}],
            "outputSchema": schema,
        })
        return response["turn"]["id"]

    async def find_turn(self, thread_id, run_id, turn_id):
        await self.connect()
        cursor = None
        while True:
            page = await self.call("thread/turns/list", {
                "threadId": thread_id, "itemsView": "full", "limit": 10, "cursor": cursor,
            })
            for turn in page["data"]:
                if turn_id and turn["id"] == turn_id:
                    return turn
                if not turn_id and any(
                    item["type"] == "userMessage" and (
                        item.get("clientId") == run_id or any(
                            part["type"] == "text" and part["text"].startswith(f"[GuiBots run {run_id}]\n")
                            for part in item["content"]
                        )
                    ) for item in turn["items"]
                ):
                    return turn
            cursor = page.get("nextCursor")
            if cursor is None:
                return None

    async def thread_status(self, thread_id):
        await self.connect()
        response = await self.call("thread/read", {"threadId": thread_id})
        return response["thread"]["status"]["type"]
