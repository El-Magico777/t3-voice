"""T3 Voice's local T3 authorization and thread tools."""
import asyncio
import base64
from contextlib import suppress
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
from itertools import count
import json
import math
import os
from pathlib import Path
import re
import secrets
import threading
from time import time
from urllib.parse import parse_qs, urlencode, urlsplit
import urllib.error
import urllib.request
import webbrowser

from local_state import VoiceError, read_json, write_json


AGENT_NOTE = "[Voice call via speech-to-text]\n\n"
THREAD_ID = re.compile(r"[A-Za-z0-9:_-]+")
MODES = ("approval-required", "auto-accept-edits", "auto", "full-access")
_link_lock = threading.Lock()


class ImageUploadError(RuntimeError):
    """The image failed before the thread message was submitted."""


class LinkDenied(VoiceError):
    """A missing or insufficient grant must stop the call before recording or submitting input."""


def runtime_origin():
    runtime = Path(os.environ.get("T3CODE_HOME", Path.home() / ".t3")) / "userdata" / "server-runtime.json"
    server = read_json(runtime)
    origin = server.get("origin") if isinstance(server, dict) else None
    if not isinstance(origin, str) or not re.fullmatch(r"https?://(?:127\.0\.0\.1|localhost|\[::1\]):[1-9]\d{0,4}", origin):
        raise VoiceError("Start T3 Code on this PC and call back.")
    return origin


def read_link(path, renew_before=0):
    """Only reuse the link issued for the currently running local server."""
    origin = runtime_origin()
    link = read_json(path)
    if not isinstance(link, dict) or link.get("origin") != origin:
        return None
    token, expires = link.get("token"), link.get("expires")
    if not isinstance(token, str) or not token.strip():
        return None
    if "can_send" in link and not isinstance(link["can_send"], bool):
        return None
    if not isinstance(expires, (float, int)) or not (time() + renew_before < expires < math.inf):
        return None
    return link


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def local_request(request, timeout):
    # Neither a system proxy nor a redirect may receive the token or authorization code.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(request, timeout=timeout)


async def link_t3(path):
    """Only the still-active call may exchange the browser callback and save a link."""
    origin = runtime_origin()
    state = secrets.token_urlsafe(16)
    answer = None

    class Callback(BaseHTTPRequestHandler):
        timeout = 2

        def do_GET(self):
            nonlocal answer
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if url.path != "/callback" or query.get("state") != [state]:
                self.send_error(400, "Invalid T3 callback")
                return
            answer = query
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Return to T3 Voice. You can close this window.")

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        server.timeout = .25
        redirect = f"http://127.0.0.1:{server.server_port}/callback"
        client = (await asyncio.to_thread(post_json, f"{origin}/oauth/mcp/register", {
            "client_name": "T3 Voice", "redirect_uris": [redirect], "grant_types": ["authorization_code"],
            "response_types": ["code"], "token_endpoint_auth_method": "none"}))["client_id"]
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        resource = f"{origin}/mcp"
        url = f"{origin}/oauth/mcp/authorize?" + urlencode({
            "response_type": "code", "client_id": client, "redirect_uri": redirect, "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256",
            "scope": "orchestration:read orchestration:operate", "resource": resource})
        if not await asyncio.to_thread(webbrowser.open, url):
            raise VoiceError("Could not open the browser.")
        async with asyncio.timeout(300):
            while answer is None:
                await asyncio.to_thread(server.handle_request)
        if "error" in answer or len(answer.get("code", [])) != 1:
            raise VoiceError("T3 did not approve the link.")

    def exchange():
        if origin != runtime_origin():
            raise VoiceError("T3 restarted during sign-in. Call back to link again.")
        request = urllib.request.Request(f"{origin}/oauth/mcp/token", urlencode({
            "grant_type": "authorization_code", "code": answer["code"][0], "redirect_uri": redirect,
            "client_id": client, "code_verifier": verifier, "resource": resource}).encode())
        with local_request(request, timeout=15) as response:
            return json.load(response)

    token = await asyncio.to_thread(exchange)
    if origin != runtime_origin():
        raise VoiceError("T3 restarted during sign-in. Call back to link again.")
    if not token.get("access_token") or not token.get("expires_in"):
        raise VoiceError("T3 did not return a sign-in token.")
    if "orchestration:operate" not in token.get("scope", "").split():
        raise LinkDenied("T3 Voice needs permission to send messages. Call back to link again.")
    with _link_lock:
        write_json(path, {"origin": origin, "token": token["access_token"],
                          "expires": time() + token["expires_in"], "can_send": True})


def post_json(url, body, headers=None):
    request = urllib.request.Request(url, json.dumps(body).encode(), {
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream", **(headers or {})})
    with local_request(request, timeout=30) as response:
        text = response.read().decode()
        session = response.headers.get("Mcp-Session-Id")
    if text.startswith(("event:", "data:")):
        text = next((line[5:] for line in text.splitlines() if line.startswith("data:")), "")
    try:
        result = json.loads(text) if text else {}
    except ValueError:
        raise VoiceError("T3 returned an unreadable response.") from None
    if not isinstance(result, dict):
        raise VoiceError("T3 returned an unexpected response.")
    if session:
        result["_session"] = session
    return result


def upload_png(origin, relative_url, image):
    """POST only to the signed path on this local T3 server, without proxies, redirects or OAuth headers."""
    server = urlsplit(origin)
    if (server.hostname not in {"localhost", "127.0.0.1", "::1"} or server.scheme not in {"http", "https"}
            or not re.fullmatch(r"/api/attachments/upload/[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", relative_url)):
        raise ValueError("Invalid local upload target")
    connection = http.client.HTTPSConnection if server.scheme == "https" else http.client.HTTPConnection
    client = connection(server.hostname, server.port, timeout=15)
    try:
        client.request("POST", relative_url, image, {"Content-Type": "image/png"})
        with client.getresponse() as response:
            if not 200 <= response.status < 300:
                raise ImageUploadError
    finally:
        client.close()


def send_screenshot(call, origin, arguments, image, still_current):
    """Keep preparation, the single send and cleanup in the same MCP session."""
    info = dict(type="image", name="window.png", mimeType="image/png", sizeBytes=len(image))
    attachment_id = None
    try:
        try:
            prepared = call("t3_attachment_prepare_upload", {"upload": info})
            attachment_id = prepared["attachmentId"]
            if not isinstance(attachment_id, str) or not attachment_id:
                raise ImageUploadError
            if not still_current():
                return None
            upload_png(origin, prepared["relativeUrl"], image)
        except (LinkDenied, urllib.error.HTTPError):
            raise
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, http.client.HTTPException):
            raise ImageUploadError from None
        result = call("t3_thread_send_attachments", {**arguments, "attachments": [dict(id=attachment_id, **info)]})
        if result is not None:
            attachment_id = None
        return result
    finally:
        if attachment_id:
            # T3 can discard only unclaimed pending uploads. Never retry a message.
            with suppress(OSError, ValueError, KeyError, TypeError, RuntimeError, http.client.HTTPException):
                call("t3_attachment_discard", {"attachmentId": attachment_id})


def _mcp_session(path, still_current=None):
    """Share a handshake within one operation. Recheck the approved link on every request."""
    link = read_link(path)
    if not link or link.get("can_send") is False:
        raise LinkDenied("The T3 link expired or is read-only. Call back to link again.")

    def check_link():
        if read_link(path) != link:
            raise LinkDenied("The T3 link changed. Call back to link again.")

    def current():
        check_link()
        return still_current is None or still_current()

    headers = {"Authorization": f"Bearer {link['token']}", "MCP-Protocol-Version": "2025-06-18"}
    url = f"{link['origin']}/mcp"
    request_ids = count(2)

    def post(body):
        try:
            return post_json(url, body, headers)
        except urllib.error.HTTPError as error:
            if error.code == 401:
                with _link_lock:
                    if read_json(path) == link:
                        path.unlink(missing_ok=True)
                raise LinkDenied("The T3 link expired. Call back to link again.") from None
            if error.code == 403:
                raise LinkDenied("T3 denied access to this thread.") from None
            raise
        except http.client.HTTPException:
            raise VoiceError("The connection to T3 was interrupted.") from None

    def call(name, params, *, image=None):
        if image is not None:
            if name != "t3_thread_send_attachments" or not still_current:
                raise ImageUploadError
            return send_screenshot(call, link["origin"], params, image, current)
        # A cancelled coroutine cannot interrupt a worker in the handshake or upload.
        if name == "t3_attachment_discard":
            check_link()
        elif not current():
            return None
        result = post({"jsonrpc": "2.0", "id": next(request_ids), "method": "tools/call", "params": {
            "name": name, "arguments": params}})
        response = result.get("result")
        if "error" in result or not isinstance(response, dict) or response.get("isError"):
            raise VoiceError(f"T3 could not run {name}.")
        return response.get("structuredContent")

    started = post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t3-voice", "version": "0.1.0"}}})
    if "_session" in started:
        headers["Mcp-Session-Id"] = started["_session"]
    check_link()
    post({"jsonrpc": "2.0", "method": "notifications/initialized"})
    return call


def mcp(path, tool, arguments, *, still_current=None, image=None):
    """Call T3 through the local T3 Voice link and return its structured result."""
    call = _mcp_session(path, still_current)
    return call(tool, arguments, image=image)


def approved_mode(path):
    """Validate the link and its runtime ceiling before opening either voice connection."""
    link = read_link(path, renew_before=600)
    if not link or link.get("can_send") is False:
        return None
    mode = mcp(path, "orchestrator_capabilities", {})["runtimeMode"]
    # T3 reports the same ceiling for read-only and supervised clients. Older links
    # did not record whether the user also granted permission to send messages.
    if mode == "approval-required" and not link.get("can_send"):
        return None
    return mode


def require_mode(approved, requested):
    if approved not in MODES or requested not in MODES or MODES.index(requested) > MODES.index(approved):
        raise LinkDenied("The T3 link does not cover this thread's access mode.")


def check_thread(result, thread):
    if result["thread"].get("threadId") != thread:
        raise LinkDenied("T3 returned a different thread. Call the intended thread again.")


def _is_picker_target(thread):
    return (isinstance(thread, dict)
            and all(isinstance(thread.get(field), str) for field in ("threadId", "projectId", "title", "updatedAt", "status"))
            and THREAD_ID.fullmatch(thread["threadId"])
            and thread.get("relationshipToParent") != "subagent"
            and not (thread.get("settled") or thread.get("archived") or thread.get("readOnly")))


async def recent_threads(path, current):
    """Keep T3's order for the 15 recent threads, with each one's open side chats underneath."""
    call = await asyncio.to_thread(_mcp_session, path)
    projects = await asyncio.to_thread(call, "t3_project_list", {"limit": 200})
    names = {p["id"]: p["title"] for p in projects["projects"]}
    query = {"allProjects": True, "includeSubagents": False, "settled": False, "limit": 15}
    page = await asyncio.to_thread(call, "t3_thread_list", query)
    roots = {t["threadId"]: t for t in page["threads"] if _is_picker_target(t)}

    def row(thread, parent=None):
        return dict(id=thread["threadId"], title=thread["title"], project=names.get(thread["projectId"], ""),
                    working=thread["status"] in ("preparing", "queued", "starting", "running", "waiting"),
                    updated=thread["updatedAt"], parentId=parent)

    # T3 hides side chats even with includeSubagents. Transfers also point to ordinary
    # forks, agents and deleted threads, so verify each target before offering it.
    slots = asyncio.Semaphore(4)
    children = {}

    async def lookup(tool, **args):
        async with slots:
            try:
                result = await asyncio.to_thread(call, tool, args)
                return result if isinstance(result, dict) else {}
            except (OSError, RuntimeError, KeyError, TypeError, ValueError):
                return {}  # One unavailable relationship must not hide the rest of the picker.

    async def load_side_chat(key, source):
        # A page before position zero returns metadata without reading any messages.
        info = await lookup("t3_thread_read", threadId=key, beforePosition=0, limit=1)
        thread = info.get("thread")
        if not _is_picker_target(thread) or thread["threadId"] != key or thread.get("relationshipToParent") != "fork":
            return
        parent = thread.get("parentThreadId")
        if not isinstance(parent, str) or not parent or parent == key or (source and parent != source):
            return
        if parent in roots and thread["projectId"] != roots[parent]["projectId"]:
            return
        if page.get("nextCursor") is not None:
            # An ordinary fork can be outside the first page. It must remain a top-level thread.
            matches = await lookup("t3_thread_list", projectId=thread["projectId"], titleContains=thread["title"][:120],
                                   includeSubagents=False, settled=False, limit=100)
            if not isinstance(matches.get("threads"), list) or matches.get("nextCursor") is not None:
                return
            if any(not isinstance(t, dict) or t.get("threadId") == key for t in matches["threads"]):
                return
        children[key] = row(thread, parent)

    async def discover(parent):
        result = await lookup("t3_thread_transfer", threadId=parent, action="status")
        if not isinstance(result.get("transfers"), list):
            return
        ids = {t["targetThreadId"] for t in result["transfers"]
               if isinstance(t, dict) and t.get("sourceThreadId") == parent and isinstance(t.get("targetThreadId"), str)}
        await asyncio.gather(*(load_side_chat(key, parent) for key in ids
                               if key not in roots and key != current and THREAD_ID.fullmatch(key)))

    # Prioritize the selected chat even if its parent is outside the list. Slow
    # optional lookups must not keep the main threads out of reach.
    with suppress(TimeoutError):
        async with asyncio.timeout(3):
            tasks = []
            if current and current not in roots:
                tasks.append(load_side_chat(current, None))
            tasks.extend(discover(key) for key in roots)
            await asyncio.gather(*tasks)

    ordered = sorted(children.values(), key=lambda child: (child["updated"], child["id"]), reverse=True)
    rows = []
    for key, thread in roots.items():
        rows.append(row(thread))
        rows.extend(child for child in ordered if child["parentId"] == key)
    rows.extend(child for child in ordered if child["parentId"] not in roots)
    return rows
