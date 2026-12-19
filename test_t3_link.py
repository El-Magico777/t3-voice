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
from t3_call import ThreadCall
from test_t3_call import Thread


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

    async def test_server_change_during_sign_in_does_not_exchange_the_code(self):
        with patch.object(t3_link, "local_request") as exchange:
            task, redirect, state = await self.open_sign_in()
            client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            self.runtime.write_text('{"origin":"http://127.0.0.1:3210"}', encoding="utf-8")
            callback = redirect + "?" + urlencode({"state": state, "code": "test-code"})
            with await asyncio.to_thread(client.open, callback, timeout=3):
                with self.assertRaises(t3_link.VoiceError):
                    await asyncio.wait_for(task, 3)
            exchange.assert_not_called()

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
            server = Thread()

            def request(path, tool, args, **kwargs):
                if tool == "t3_thread_send":
                    return t3_link.mcp(path, tool, args, **kwargs)
                return server.mcp(path, tool, args, **kwargs)

            call = ThreadCall(self.path, "a", request, mode="auto", wait_seconds=180, prefix="")
            task = asyncio.create_task(call.send("private speech"))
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

    async def test_picker_does_not_look_up_a_private_target_after_the_link_changes(self):
        requests = []

        def post(url, body, headers):
            if body["method"] != "tools/call":
                return {}
            name = body["params"]["name"]
            requests.append(name)
            if name == "t3_project_list":
                data = {"projects": []}
            elif name == "t3_thread_list":
                data = {"threads": [dict(Thread().details, updatedAt="2026-01-02T00:00:00Z")]}
            elif name == "t3_thread_transfer":
                self.save({**self.link, "token": "replacement"})
                data = {"transfers": [{"sourceThreadId": "a", "targetThreadId": "private"}]}
            else:
                self.fail("A target from the old link was sent after the grant changed.")
            return {"result": {"structuredContent": data}}

        with patch("t3_link.post_json", post):
            await t3_link.recent_threads(self.path, "a")
        self.assertIn("t3_thread_transfer", requests)

    async def test_revocation_after_a_draft_blocks_the_send_without_a_cli_fallback(self):
        server = Thread()
        tools = []

        def post(url, body, headers):
            if body["method"] != "tools/call":
                return {}
            name, args = body["params"]["name"], body["params"]["arguments"]
            tools.append(name)
            return {"result": {"structuredContent": server.mcp(None, name, args)}}

        call = ThreadCall(self.path, "a", t3_link.mcp, mode="auto", wait_seconds=180, prefix="")
        with patch("t3_link.post_json", post):
            await call.poll()
            self.save({**self.link, "can_send": False})
            with self.assertRaises(t3_link.LinkDenied):
                await call.send("Example")
        self.assertEqual(tools, ["t3_thread_read", "t3_project_list"])
        self.assertFalse(server.sent)

    def test_expired_or_replaced_link_stops_an_upload_even_after_preparation(self):
        for stage in ("prepared", "uploaded"):
            for change in ({"expires": 0}, {"token": "replacement"}, {"can_send": False}):
                self.save(self.link)
                calls = []

                def post(url, body, headers):
                    if body["method"] != "tools/call":
                        return {}
                    calls.append(body["params"]["name"])
                    if stage == "prepared":
                        self.save({**self.link, **change})
                    prepared = dict(attachmentId="pending", relativeUrl="/api/attachments/upload/demo.signature")
                    return {"result": {"structuredContent": prepared}}

                with self.subTest(stage=stage, change=change), patch("t3_link.post_json", post), \
                        patch("t3_link.upload_png", side_effect=lambda *args: self.save({**self.link, **change})) as upload:
                    with self.assertRaises(t3_link.LinkDenied):
                        t3_link.mcp(self.path, "t3_thread_send_attachments", {"threadId": "a"},
                                    image=b"example", still_current=lambda: True)
                    self.assertEqual(upload.call_count, int(stage == "uploaded"))
                    self.assertEqual(calls, ["t3_attachment_prepare_upload"])

    def test_server_change_during_handshake_stops_dispatch_to_the_old_origin(self):
        methods = []

        def post(url, body, headers):
            methods.append(body["method"])
            self.runtime.write_text('{"origin":"http://127.0.0.1:3210"}', encoding="utf-8")
            return {}

        with patch("t3_link.post_json", post), self.assertRaises(t3_link.LinkDenied):
            t3_link.mcp(self.path, "t3_thread_send", {"threadId": "a", "message": "Test"})
        self.assertEqual(methods, ["initialize"])

    async def test_cancelling_during_link_setup_stops_the_actual_write(self):
        link = self.path
        for tool in ("t3_thread_send", "t3_pending_request"):
            sent, active = [], True

            def post(url, body, headers):
                nonlocal active
                if body["method"] == "notifications/initialized":
                    active = False
                if body["method"] == "tools/call":
                    sent.append(body)
                return {"result": {}}

            with patch("t3_link.post_json", post):
                self.assertIsNone(t3_link.mcp(link, tool, {}, still_current=lambda: active))
            self.assertFalse(sent)

    def test_screenshot_is_one_message_or_discarded_without_a_text_fallback(self):
        link = self.path
        image = b"example PNG"
        url = "/api/attachments/upload/example.signature"
        message = {"threadId": "a", "message": "What is this?", "clientRequestId": "example"}
        info = dict(type="image", name="window.png", mimeType="image/png", sizeBytes=len(image))
        prepare, send, discard = "t3_attachment_prepare_upload", "t3_thread_send_attachments", "t3_attachment_discard"
        for case in ("success", "foreign", "cancel", "redirect", "uncertain"):
            requests = []
            active = True

            def post(origin, body, headers):
                if body["method"] == "initialize":
                    return {"_session": "local"}
                if body["method"] != "tools/call":
                    return {}
                self.assertEqual(headers["Mcp-Session-Id"], "local")
                params = body["params"]
                requests.append((params["name"], params["arguments"]))
                if params["name"] == send and case == "uncertain":
                    raise TimeoutError
                relative = "//elsewhere.invalid/file" if case == "foreign" else url
                return {"result": {"structuredContent": dict(attachmentId="pending", relativeUrl=relative)}}

            def upload(*args):
                nonlocal active
                if case == "cancel":
                    active = False

            with self.subTest(case=case), patch("t3_link.post_json", post), patch("t3_link.http.client.HTTPConnection") as http:
                client = http.return_value
                client.request.side_effect = upload
                client.getresponse.return_value.__enter__.return_value.status = 302 if case == "redirect" else 204
                try:
                    t3_link.mcp(link, send, message, image=image, still_current=lambda: active)
                    self.assertIn(case, ("success", "cancel"))
                except t3_link.ImageUploadError:
                    self.assertIn(case, ("foreign", "redirect"))
                except TimeoutError:
                    self.assertEqual(case, "uncertain")
                if case == "foreign":
                    http.assert_not_called()
                else:
                    client.request.assert_called_once_with("POST", url, image, {"Content-Type": "image/png"})
                expected = [(prepare, {"upload": info})]
                if case in ("success", "uncertain"):
                    expected.append((send, dict(message, attachments=[dict(info, id="pending")])))
                if case != "success":
                    expected.append((discard, {"attachmentId": "pending"}))
                self.assertEqual(requests, expected)
