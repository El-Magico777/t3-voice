"""Exercise the WebRTC wire contract without a microphone, secrets or provider traffic."""
import asyncio
import json
import threading
import unittest
from unittest.mock import patch

from live import Live


class LiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sent = []
        transport = patch("live.HTTPSConnection")
        self.http = transport.start().return_value
        self.addCleanup(transport.stop)
        self.response = self.http.getresponse.return_value
        self.response.status = 201
        self.response.read.return_value = json.dumps({
            "session": {"id": "test-call"},
            "transport": {"type": "webrtc", "sdp": "answer"},
        }).encode()
        self.live = Live("placeholder", self.command, voice="compas", standby=True)

    def receive(self, kind, **data):
        self.live.receive(self.live.token, {"type": kind, **data})

    async def command(self, js):
        self.assertNotIn("placeholder", js)
        token, event = json.loads("[" + js.removeprefix("sendLive(").removesuffix(")") + "]")
        self.assertEqual(token, self.live.token)
        self.sent.append(event)
        if event["type"] == "session.close":
            self.receive("session.closed", usage={"seconds": 18}, reason="close_requested")

    async def test_open_standby_and_graceful_close(self):
        self.assertEqual(await self.live.start("offer"), "answer")
        self.assertFalse(self.live.uncertain)
        method, path, body, headers = self.http.request.call_args.args
        self.assertEqual((method, path), ("POST", "/v1/live/sessions"))
        self.assertEqual(headers["Authorization"], "Bearer placeholder")
        self.assertNotIn(b"placeholder", body)
        payload = json.loads(body)
        self.assertEqual(payload["transport"], {"type": "webrtc", "sdp": "offer"})
        session = payload["session"]
        self.assertEqual(session["model"], "gpt-live-1.2")
        self.assertEqual(session["audio"], {"output": {"voice": "compas"}})
        self.assertEqual(session["delegation"]["type"], "client")
        self.assertEqual(set(session["client"]["data_channel"]["allowed_client_events"]),
                         {"session.instructions.append", "session.thinking.append", "session.commentary.append",
                          "session.close"})
        self.assertFalse(session["store"])
        self.assertEqual(session["wake_policy"]["type"], "speech")
        self.assertGreaterEqual(session["idle_timeout_s"], 5)
        self.receive("session.started")
        await self.live.ready()
        self.assertEqual(await self.live.event(), ("standby", {"paused": True}))
        self.assertFalse(await self.live.say("No speech until awake"))
        self.assertEqual(self.sent, [])
        self.receive("session.resumed")
        self.assertEqual(await self.live.event(), ("standby", {"paused": False}))
        self.receive("session.usage.updated", usage={"seconds": 12})
        self.assertEqual(await self.live.event(), ("usage", {"seconds": 12}))
        self.receive("session.paused")
        self.assertEqual(await self.live.event(), ("standby", {"paused": True}))
        await self.live.close()
        self.receive("local.disconnected")
        self.assertEqual([e["type"] for e in self.sent], ["session.close"])
        self.assertTrue(self.live.finalized)
        self.assertEqual(self.live.seconds, 18)
        self.http.request.assert_called_once()

    async def test_transcripts_and_delegations_do_not_submit_work(self):
        self.live = Live("placeholder", self.command)
        self.receive("session.started")
        self.live.receive("old-peer", {"type": "session.input_transcript.delta", "delta": "stale"})
        self.receive("session.input_transcript.delta", delta="never mind")
        self.receive("session.delegation.created", delegation={"target": "client", "id": "cancelled"})
        self.live.discard()
        self.receive("session.input_transcript.delta", delta=" test", start_ms=2000, end_ms=2500)
        self.receive("session.delegation.created", delegation={"target": "client", "id": "accepted"})
        self.receive("session.delegation.created", delegation={"target": "client", "id": "late"}, offset_ms=750)
        self.live.commit()
        self.receive("session.output_transcript.delta", delta="audio")
        self.assertEqual(await self.live.event(), ("user", {"delta": "never mind"}))
        self.assertEqual(await self.live.event(), ("user", {"delta": " test", "start_ms": 2000, "end_ms": 2500}))
        self.assertEqual(await self.live.event(), ("assistant", {"delta": "audio"}))
        self.assertEqual([e["delegation_id"] for e in self.sent], ["cancelled", "accepted", "late"])
        self.assertTrue(all(e["type"] == "session.thinking.append" and not e["content"] for e in self.sent))
        self.sent.clear()

        await self.live.note("Working")
        answer = 'Accents, "quotes", space and a line break.\n' + "Welkom 🎧 " * 92
        self.assertTrue(await self.live.say(answer))
        self.assertEqual(self.sent[0]["type"], "session.thinking.append")
        self.assertTrue(all(e["delegation_id"] == "accepted" for e in self.sent))
        self.assertTrue(all(e["type"] == "session.commentary.append" for e in self.sent[1:]))
        self.assertEqual("".join(e["content"] for e in self.sent[1:]), answer)
        self.assertTrue(all(len(e["content"].encode()) <= 500 for e in self.sent))
        await self.live.interrupt()
        self.assertEqual(self.sent[-1]["type"], "session.instructions.append")
        self.assertIsNone(self.sent[-1]["delegation_id"])

    async def test_interrupt_discards_remaining_speech_but_allows_replay(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def send(js):
            await self.command(js)
            if len(self.sent) == 1:
                started.set()
                await release.wait()

        self.live = Live("placeholder", send)
        self.receive("session.started")
        speaking = asyncio.create_task(self.live.say("long text " * 200))
        await asyncio.wait_for(started.wait(), 2)
        await self.live.interrupt()
        release.set()
        self.assertFalse(await speaking)
        self.assertTrue(await self.live.say("replay"))
        self.assertEqual([e["type"] for e in self.sent],
                         ["session.commentary.append", "session.instructions.append", "session.commentary.append"])
        self.assertEqual(self.sent[-1]["content"], "replay")

    async def test_credit_limit_errors_are_sanitized_and_never_retried(self):
        self.response.status = 429
        self.response.read.return_value = b'{"error":{"code":"credit_balance_exhausted","message":"private"}}'
        with self.assertRaisesRegex(RuntimeError, "credits") as error:
            await self.live.start("offer")
        self.assertNotIn("private", str(error.exception))
        self.assertFalse(self.live.created)
        self.assertFalse(self.live.uncertain)
        with self.assertRaises(RuntimeError):
            await self.live.start("offer")
        await self.live.close()
        self.http.request.assert_called_once()

    async def test_uncertain_initialization_charge_on_missing_or_inconclusive_response(self):
        for status, failure in ((201, TimeoutError()), (201, None), (503, None), (408, None),
                                (400, None), (401, None), (403, None)):
            with self.subTest(status=status, failure=failure):
                call = Live("placeholder", self.command)
                self.response.status = status
                self.response.read.side_effect = failure
                self.response.read.return_value = b"invalid JSON"
                with self.assertRaises(RuntimeError):
                    await call.start("offer")
                self.assertEqual(call.uncertain, status not in (400, 401, 403))
                await call.close()

    async def test_unconfirmed_disconnect_uses_hangup_without_recreating(self):
        await self.live.start("offer")
        self.receive("local.disconnected")
        with self.assertRaisesRegex(RuntimeError, "disconnected"):
            await self.live.ready()
        await self.live.close()
        self.assertFalse(self.live.finalized)
        self.assertEqual([call.args[1] for call in self.http.request.call_args_list],
                         ["/v1/live/sessions", "/v1/live/sessions/test-call/hangup"])

    async def test_hangup_waits_for_usage_already_in_transit_on_a_closed_channel(self):
        async def closed_channel(_command):
            asyncio.get_running_loop().call_soon(
                self.live.receive, self.live.token, {"type": "session.closed", "usage": {"seconds": 120}})
            raise RuntimeError("Channel already closed")

        self.live = Live("placeholder", closed_channel)
        await self.live.start("offer")
        self.receive("session.started")
        await self.live.close()
        self.assertTrue(self.live.finalized)
        self.assertEqual(self.live.seconds, 120)
        self.http.request.assert_called_once()

    async def test_cancel_during_create_closes_the_late_session(self):
        started = threading.Event()
        release = threading.Event()
        ended = threading.Event()

        def request(_method, path, _body, _headers):
            if path == "/v1/live/sessions":
                started.set()
                release.wait(timeout=3)
            elif path == "/v1/live/sessions/test-call/hangup":
                ended.set()

        self.http.request.side_effect = request
        pending = asyncio.create_task(self.live.start("offer"))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
            self.assertTrue(self.live.uncertain)
            await self.live.close()
        finally:
            release.set()
        self.assertTrue(await asyncio.to_thread(ended.wait, 2))
        self.assertEqual(self.http.request.call_count, 2)
