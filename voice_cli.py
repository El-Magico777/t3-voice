"""Subprocesses for the local T3 CLI and the isolated Codex app-server."""
import asyncio
import base64
from contextlib import asynccontextmanager, suppress
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit
import urllib.request
import webbrowser

from local_state import VoiceError, log
from t3_link import NoRedirect


RPC_TIMEOUT = 25


class CodexLimit(VoiceError):
    pass


class CodexBusy(VoiceError):
    pass


def codex_error(message):
    if re.search(r"usage[ -]limit|quota exceeded", message, re.IGNORECASE):
        return CodexLimit("Codex usage limit reached.")
    if re.search(r"rate[ -]limit|too many requests", message, re.IGNORECASE):
        return CodexBusy("Too many requests. Try again later.")
    return VoiceError("The Codex connection closed. Try calling back.")


def child_env():
    """Voice uses its own ChatGPT sign-in. Never forward provider keys from the launching terminal."""
    return {key: value for key, value in os.environ.items()
            if not key.upper().startswith(("CODEX_", "OPENAI_", "ANTHROPIC_", "AZURE_OPENAI_"))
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
        async with asyncio.timeout(1):
            await process.wait()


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
                response.set_exception(VoiceError("The Codex connection closed."))
        self.events.put_nowait(("closed", {}))

    async def send(self, message):
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        await self.process.stdin.drain()

    async def rpc(self, method, params):
        if self.reader.done():
            raise VoiceError("The Codex connection closed.")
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
                    async with asyncio.timeout(RPC_TIMEOUT):
                        await self.send(reply)
                elif message["method"].startswith(("thread/realtime/", "account/login/completed")):
                    self.events.put_nowait((message["method"], message["params"]))
                elif message["method"] in ("error", "turn/completed"):
                    body = message["params"]
                    error = body.get("error") or body.get("turn", {}).get("error") or {}
                    if isinstance(codex_error(error.get("message", "")), (CodexLimit, CodexBusy)):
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
                raise VoiceError("The Codex connection closed.")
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
        async with asyncio.timeout(5):
            await self.stopped

    async def close(self):
        self.process.stdin.close()
        try:
            async with asyncio.timeout(4):
                await self.process.wait()
        except TimeoutError:
            await stop_cli(self.process)
        await cancel_tasks(self.reader)


async def show_thread(t3_cli, thread):
    """The CLI only looks up the launch target. All message delivery uses the authorized MCP link."""
    process = await asyncio.create_subprocess_exec(
        t3_cli, "thread", "show", "--json", "--messages", "0", thread, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=child_env(), creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        async with asyncio.timeout(30):
            stdout, _ = await process.communicate()
    finally:
        await stop_cli(process)
    if process.returncode:
        raise VoiceError("T3 could not return the thread.")
    return json.loads(stdout)


async def copy_sign_in_code(t3_cli):
    """Create a one-time T3 sign-in code that allows every access mode, and put it on the clipboard."""
    process = await asyncio.create_subprocess_exec(
        t3_cli, "auth", "pairing", "create", "--scope", "orchestration:read", "--scope", "orchestration:operate",
        "--scope", "settings:write", "--scope", "source-control:write", "--ttl", "10m", "--label", "T3 Voice", "--json",
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=child_env(), creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        async with asyncio.timeout(60):
            stdout, _ = await process.communicate()
    finally:
        await stop_cli(process)
    if process.returncode:
        raise VoiceError("T3 could not create a sign-in code.")
    code = json.loads(stdout)["credential"]
    clip = await asyncio.create_subprocess_exec(
        Path(os.environ["SystemRoot"]) / "System32" / "clip.exe",
        stdin=subprocess.PIPE, env=child_env(), creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        async with asyncio.timeout(5):
            await clip.communicate(code.encode("utf-16-le"))
    finally:
        await stop_cli(clip)
    if clip.returncode:
        raise VoiceError("Could not copy the sign-in code.")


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
        async with asyncio.timeout(RPC_TIMEOUT):
            await codex.send({"method": "initialized"})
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
                raise VoiceError("Codex did not return an official sign-in link.")
            if not await asyncio.to_thread(webbrowser.open, url.geturl()):
                raise VoiceError("Could not open the browser.")
            async with asyncio.timeout(300):
                while True:
                    method, body = await codex.event()
                    if method == "account/login/completed" and body.get("loginId") == login_id:
                        if not body["success"]:
                            raise VoiceError("The sign-in did not finish.")
                        break
        except (asyncio.CancelledError, TimeoutError, RuntimeError):
            try:
                async with asyncio.timeout(3):
                    await codex.rpc("account/login/cancel", {"loginId":login_id})
            except (RuntimeError, OSError, TimeoutError):
                pass
            raise


def sample_url(url):
    if not isinstance(url, str):
        return False
    parsed = urlsplit(url)
    return (parsed.scheme == "https" and parsed.hostname is not None
            and parsed.hostname.endswith((".openai.com", ".oaistatic.com", ".oaiusercontent.com", ".chatgpt.com"))
            and not parsed.username and not parsed.password and parsed.port in (None, 443))


def sample_audio(url):
    """Load a bounded, public account sample. No credentials, redirects or remote HTML in the WebView."""
    if not sample_url(url):
        raise ValueError("Untrusted voice sample")
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with client.open(url, timeout=8) as response:
        kind = response.headers.get_content_type()
        data = response.read(2_000_001)
    if not re.fullmatch(r"audio/[\w.+-]+", kind) or not 0 < len(data) <= 2_000_000:
        raise ValueError("Invalid voice sample")
    return f"data:{kind};base64,{base64.b64encode(data).decode('ascii')}"
