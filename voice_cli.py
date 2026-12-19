"""Subprocesses for the local T3 CLI and the isolated Codex app-server."""
import asyncio
from contextlib import asynccontextmanager, suppress
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit
import webbrowser

from local_state import log


RPC_TIMEOUT = 25


class CodexLimit(RuntimeError):
    pass


def codex_error(message):
    if re.search(r"usage[ -]limit|rate[ -]limit|too many requests|quota exceeded", message, re.IGNORECASE):
        return CodexLimit("Codex usage limit reached.")
    return RuntimeError("The Codex connection closed. Try calling back.")


def child_env():
    """Voice uses its own ChatGPT sign-in. Never forward provider keys from the launching terminal."""
    return {key: value for key, value in os.environ.items()
            if not key.upper().startswith(("CODEX_", "OPENAI_"))
            and not key.upper().endswith(("API_KEY", "AUTH_TOKEN"))}


async def cancel_tasks(*tasks):
    """Wait for cleanup before another call can use the popup and microphone."""
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def stop_cli(process):
    """A .cmd launcher and its child share the pipes. Stopping only cmd.exe leaves the read blocked."""
    if process.returncode is not None:
        return
    taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
    with suppress(OSError, subprocess.TimeoutExpired):
        await asyncio.to_thread(subprocess.run, [taskkill, "/PID", str(process.pid), "/T", "/F"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                creationflags=subprocess.CREATE_NO_WINDOW, timeout=3, env=child_env())
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.kill()
    with suppress(TimeoutError):
        await asyncio.wait_for(process.wait(), 1)


class Codex:
    def __init__(self, process):
        self.process = process
        self.requests = {}
        self.events = asyncio.Queue()
        self.serial = 0
        self.stopped = None
        self.reader = asyncio.create_task(self.read())
        self.reader.add_done_callback(self.disconnected)

    def disconnected(self, _reader):
        for response in self.requests.values():
            if not response.done():
                response.set_exception(RuntimeError("The Codex connection closed."))
        self.events.put_nowait(("closed", {}))

    async def send(self, message):
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        await self.process.stdin.drain()

    async def rpc(self, method, params):
        if self.reader.done():
            raise RuntimeError("The Codex connection closed.")
        self.serial += 1
        key = self.serial
        response = self.requests[key] = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(RPC_TIMEOUT):
                await self.send(dict(id=key, method=method, params=params))
                return await response
        finally:
            self.requests.pop(key)

    async def read(self):
        while line := await self.process.stdout.readline():
            message = json.loads(line)
            if "method" in message:
                if "id" in message:
                    reply = {"id": message["id"], "error": {"code": -32601, "message": "No local tools"}}
                    await asyncio.wait_for(self.send(reply), RPC_TIMEOUT)
                elif message["method"].startswith(("thread/realtime/", "account/login/completed")):
                    self.events.put_nowait((message["method"], message["params"]))
                elif message["method"] in ("error", "turn/completed"):
                    body = message["params"]
                    error = body.get("error") or body.get("turn", {}).get("error") or {}
                    if isinstance(codex_error(error.get("message", "")), CodexLimit):
                        self.events.put_nowait(("limit", error))
            else:
                response = self.requests.get(message.get("id"))
                if response and not response.done():
                    if "error" in message:
                        response.set_exception(codex_error(message["error"]["message"]))
                    else:
                        response.set_result(message["result"])

    async def event(self):
        while True:
            if self.reader.done() and self.events.empty():
                raise RuntimeError("The Codex connection closed.")
            method, body = await self.events.get()
            if method == "thread/realtime/closed" and self.stopped and not self.stopped.done():
                self.stopped.set_result(None)
                continue
            if method in ("closed", "thread/realtime/closed", "thread/realtime/error", "limit"):
                log("connection lost", reason=method)
                raise codex_error(body.get("message") or "The Codex connection closed.")
            return method, body

    async def stop_realtime(self, thread):
        """Close the voice connection on purpose. Its closing notice arrives through event(), so someone must be reading events."""
        self.stopped = asyncio.get_running_loop().create_future()
        await self.rpc("thread/realtime/stop", {"threadId":thread})
        await asyncio.wait_for(self.stopped, 5)

    async def close(self):
        self.process.stdin.close()
        try:
            await asyncio.wait_for(self.process.wait(), 4)
        except TimeoutError:
            await stop_cli(self.process)
        await cancel_tasks(self.reader)


async def t3(t3_cli, *args, speech=None, timeout=180):
    process = await asyncio.create_subprocess_exec(
        t3_cli, "thread", *args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, env=child_env(), creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(speech), timeout)
    finally:
        await stop_cli(process)
    if process.returncode == 2 and args[0] == "send" and "--wait" in args:
        raise RuntimeError("T3 needs your input. Check the thread.")
    if process.returncode:
        raise RuntimeError("T3 could not return the thread or the answer.")
    return json.loads(stdout)


async def copy_sign_in_code(t3_cli):
    """Create a one-time T3 sign-in code that allows every access mode, and put it on the clipboard."""
    process = await asyncio.create_subprocess_exec(
        t3_cli, "auth", "pairing", "create", "--scope", "orchestration:read", "--scope", "orchestration:operate",
        "--scope", "settings:write", "--scope", "source-control:write", "--ttl", "10m", "--label", "T3 Voice", "--json",
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=child_env(), creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), 60)
    finally:
        await stop_cli(process)
    if process.returncode:
        raise RuntimeError("T3 could not create a sign-in code.")
    code = json.loads(stdout)["credential"]
    clip = await asyncio.create_subprocess_exec(
        Path(os.environ["SystemRoot"]) / "System32" / "clip.exe",
        stdin=subprocess.PIPE, env=child_env(), creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        await asyncio.wait_for(clip.communicate(code.encode("utf-16-le")), 5)
    finally:
        await stop_cli(clip)
    if clip.returncode:
        raise RuntimeError("Could not copy the sign-in code.")


@asynccontextmanager
async def open_codex(home):
    env = child_env()
    env["CODEX_HOME"] = str(home)
    proc = await asyncio.create_subprocess_exec(
        os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", "codex.cmd", "app-server",
        "-c", 'cli_auth_credentials_store="file"', "--listen", "stdio://",
        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW, limit=4 * 1024 * 1024)
    codex = Codex(proc)
    try:
        await codex.rpc("initialize", {"clientInfo":{"name":"t3_voice","version":"0.1.0"},
                                       "capabilities":{"experimentalApi":True}})
        await asyncio.wait_for(codex.send({"method": "initialized"}), RPC_TIMEOUT)
        yield codex
    finally:
        await codex.close()


async def login(home):
    async with open_codex(home) as codex:
        result = await codex.rpc("account/login/start", {"type":"chatgpt"})
        login_id = result["loginId"]
        try:
            url = urlsplit(result["authUrl"])
            if url.scheme != "https" or url.hostname != "auth.openai.com":
                raise RuntimeError("Codex did not return an official sign-in link.")
            if not await asyncio.to_thread(webbrowser.open, url.geturl()):
                raise RuntimeError("Could not open the browser.")
            async with asyncio.timeout(300):
                while True:
                    method, body = await codex.event()
                    if method == "account/login/completed" and body.get("loginId") == login_id:
                        if not body["success"]:
                            raise RuntimeError("The sign-in did not finish.")
                        break
        except (asyncio.CancelledError, TimeoutError, RuntimeError):
            try:
                await asyncio.wait_for(codex.rpc("account/login/cancel", {"loginId":login_id}), 3)
            except (RuntimeError, OSError, TimeoutError):
                pass
            raise
