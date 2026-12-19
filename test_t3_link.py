"""Exercise T3 authorization and message handling without a running T3 server."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
import urllib.request

import t3_link


class LinkTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.enterContext(patch.dict(os.environ, {"T3CODE_HOME": folder.name}))
        self.origin = "http://127.0.0.1:4321"
        self.runtime = self.root / "userdata" / "server-runtime.json"
        self.runtime.parent.mkdir()
        self.runtime.write_text(json.dumps({"origin": self.origin}), encoding="utf-8")
        self.path = self.root / "t3-link.json"
        self.link = {"origin": self.origin, "token": "test-token", "expires": time.time() + 3600}
        self.save(self.link)

    def save(self, data):
        self.path.write_text(json.dumps(data), encoding="utf-8")

    async def open_sign_in(self):
        loop = asyncio.get_running_loop()
        opened = loop.create_future()

        def browser(url):
            loop.call_soon_threadsafe(opened.set_result, parse_qs(urlsplit(url).query))
            return True

        self.enterContext(patch.object(t3_link, "post_json", return_value={"client_id": "test-client"}))
        self.enterContext(patch.object(t3_link.webbrowser, "open", side_effect=browser))
        task = asyncio.create_task(t3_link.link_t3(self.path))
        query = await asyncio.wait_for(opened, 3)
        return task, query["redirect_uri"][0], query["state"][0]

    async def test_unrelated_callback_cannot_approve_or_abort_sign_in(self):
        response = BytesIO(b'{"access_token":"new-token","expires_in":3600,"scope":"orchestration:read orchestration:operate"}')
        client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with patch.object(t3_link, "local_request", return_value=response):
            task, redirect, state = await self.open_sign_in()
            with self.assertRaises(HTTPError) as invalid:
                await asyncio.to_thread(client.open, redirect + "?state=unrelated&code=unused", timeout=3)
            self.assertEqual(invalid.exception.code, 400)
            invalid.exception.close()
            self.assertFalse(task.done())
            callback = redirect + "?" + urlencode({"state": state, "code": "test-code"})
            with await asyncio.to_thread(client.open, callback, timeout=3) as reply:
                self.assertEqual(reply.status, 200)
            await asyncio.wait_for(task, 3)
        self.assertEqual(t3_link.read_link(self.path)["token"], "new-token")
        with patch.object(t3_link, "mcp", return_value={"runtimeMode": "approval-required"}):
            self.assertEqual(t3_link.approved_mode(self.path), "approval-required")

    async def test_read_only_grant_cannot_become_a_voice_link(self):
        response = BytesIO(b'{"access_token":"read-only","expires_in":3600,"scope":"orchestration:read"}')
        with patch.object(t3_link, "local_request", return_value=response):
            task, redirect, state = await self.open_sign_in()
            client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            callback = redirect + "?" + urlencode({"state": state, "code": "test-code"})
            with await asyncio.to_thread(client.open, callback, timeout=3):
                with self.assertRaises(t3_link.LinkDenied):
                    await asyncio.wait_for(task, 3)
        self.assertEqual(t3_link.read_link(self.path), self.link)

    def test_existing_links_only_need_new_approval_when_the_grant_is_ambiguous(self):
        with patch.object(t3_link, "mcp", return_value={"runtimeMode": "approval-required"}):
            self.assertIsNone(t3_link.approved_mode(self.path))
        with patch.object(t3_link, "mcp", return_value={"runtimeMode": "full-access"}):
            self.assertEqual(t3_link.approved_mode(self.path), "full-access")

    async def test_hangup_during_authorization_keeps_the_existing_link(self):
        entered, release = threading.Event(), threading.Event()

        def exchange(*args, **kwargs):
            entered.set()
            release.wait(5)
            return BytesIO(b'{"access_token":"stale-token","expires_in":3600}')

        with patch.object(t3_link, "local_request", side_effect=exchange):
            task, redirect, state = await self.open_sign_in()
            client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            callback = redirect + "?" + urlencode({"state": state, "code": "test-code"})
            with await asyncio.to_thread(client.open, callback, timeout=3):
                self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                task.cancel()
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertEqual(t3_link.read_link(self.path), self.link)

    async def test_hangup_during_handshake_never_dispatches_a_late_steer(self):
        entered, release = threading.Event(), threading.Event()
        methods = []

        def send(url, body, headers):
            methods.append(body["method"])
            if body["method"] == "notifications/initialized":
                entered.set()
                release.wait(5)
            return {"result": {}}

        with patch.object(t3_link, "post_json", side_effect=send), ThreadPoolExecutor(2) as pool:
            asyncio.get_running_loop().set_default_executor(pool)
            task = asyncio.create_task(t3_link.steer(self.path, "example", "private speech"))
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            release.set()
        self.assertNotIn("tools/call", methods)

    def test_local_requests_do_not_follow_redirects(self):
        class Redirect(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        with HTTPServer(("127.0.0.1", 0), Redirect) as server:
            worker = threading.Thread(target=server.serve_forever, args=(.05,), daemon=True)
            worker.start()
            try:
                with self.assertRaises(HTTPError) as refused:
                    t3_link.post_json(f"http://127.0.0.1:{server.server_port}/mcp", {}, {"Authorization": "Bearer test"})
                self.assertEqual(refused.exception.code, 302)
                refused.exception.close()
            finally:
                server.shutdown()
                worker.join()

    def test_only_send_credentials_to_the_current_local_server(self):
        with patch.object(t3_link, "post_json", return_value={"result": {}}) as send:
            for changes in ({"origin": "http://127.0.0.1:4322"}, {"expires": 0}, {"token": ""}):
                with self.subTest(changes=changes):
                    self.save({**self.link, **changes})
                    with self.assertRaises(RuntimeError):
                        t3_link.mcp(self.path, "t3_thread_list", {})
            remote = {"origin": "https://example.invalid:443"}
            self.save({**self.link, **remote})
            self.runtime.write_text(json.dumps(remote), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                t3_link.mcp(self.path, "t3_thread_list", {})
            send.assert_not_called()

    def test_old_unauthorized_request_does_not_remove_a_new_link(self):
        new_link = {**self.link, "token": "new-token"}

        def unauthorized(*args):
            self.save(new_link)
            raise HTTPError(self.origin, 401, "Unauthorized", {}, None)

        with patch.object(t3_link, "post_json", side_effect=unauthorized):
            with self.assertRaises(RuntimeError):
                t3_link.mcp(self.path, "t3_thread_list", {})
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), new_link)

    def test_skip_withdrawn_messages_and_refuse_progress_from_a_different_thread(self):
        page = {"thread": {"threadId": "example", "runtimeMode": "auto"}, "items": [
            {"position": 1, "type": "assistant_message", "status": "cancelled", "text": ""},
            {"position": 2, "type": "assistant_message", "status": "completed", "text": "Progress"},
            {"position": 3, "type": "assistant_message", "status": "running", "text": "Partial"}]}
        with patch.object(t3_link, "mcp", return_value=page):
            self.assertEqual(t3_link.thread_messages(self.path, "example", 0, "auto"), (["Progress"], 2))
            with self.assertRaises(RuntimeError):
                t3_link.thread_messages(self.path, "other", 0, "full-access")
            with self.assertRaises(t3_link.LinkDenied):
                t3_link.thread_messages(self.path, "example", 0, "approval-required")
