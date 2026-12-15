"""Exercise call transitions without a microphone, credentials or a running T3 server."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

import voice


class CallTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.view = voice.View(asyncio.get_running_loop())
        self.view.push = Mock()
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.calls = voice.Calls(self.view, Path(folder.name))
        self.calls.current = {"thread": "example", "cli": "t3.cmd"}

    async def test_timeout_leaves_the_popup_ready_to_call_back(self):
        with patch("voice.t3", side_effect=TimeoutError()):
            await self.calls.run(self.calls.current)
        self.assertEqual(self.view.state, "ended")
        self.assertIn("timed out", self.view.note.lower())

    async def test_codex_exit_unblocks_current_and_future_requests(self):
        stream = asyncio.StreamReader()
        sent = asyncio.Event()
        process = Mock(stdout=stream, stdin=Mock(write=lambda data: sent.set(), drain=AsyncMock()), wait=AsyncMock())
        codex = voice.Codex(process)
        self.addAsyncCleanup(codex.close)
        request = asyncio.create_task(codex.rpc("initialize", {}))
        await asyncio.wait_for(sent.wait(), 2)
        stream.feed_eof()
        with self.assertRaisesRegex(RuntimeError, "connection closed"):
            await asyncio.wait_for(request, 2)
        with self.assertRaisesRegex(RuntimeError, "connection closed"):
            await asyncio.wait_for(codex.rpc("thread/realtime/stop", {}), 2)
        with self.assertRaisesRegex(RuntimeError, "connection closed"):
            await asyncio.wait_for(codex.event(), 2)

    async def test_two_callbacks_during_shutdown_leave_only_one_call(self):
        running = set()

        async def dial(request):
            task = asyncio.current_task()
            running.add(task)
            try:
                await asyncio.Future()
            finally:
                running.remove(task)

        self.calls.run = dial
        await self.calls.call_back()
        await asyncio.sleep(0)
        await asyncio.gather(self.calls.call_back(), self.calls.call_back())
        self.assertEqual(running, {self.calls.active})
        await self.calls.hang_up()
        self.assertFalse(running)

    async def test_hangup_cancels_pending_connection_and_releases_mic_before_remote_stop(self):
        connecting = asyncio.Event()
        events = []

        async def js(code):
            if code.startswith("start("):
                return "Test microphone"
            if code == "microphones()":
                return []
            if code == "connect()":
                connecting.set()
                try:
                    await asyncio.Future()
                finally:
                    events.append("connect cancelled")
            if code == "hangUp()":
                events.append("mic off")

        async def rpc(method, params):
            if method == "thread/realtime/stop":
                events.append("remote stop")
            return {"account": {"type": "chatgpt"}, "thread": {"id": "test"}, "voices": {"v3": ["sol"]}}

        @asynccontextmanager
        async def session(home):
            yield Mock(rpc=rpc, event=asyncio.Queue().get)

        self.view.ready = True
        self.view.js = js
        with patch("voice.open_codex", session):
            self.calls.active = asyncio.create_task(voice.talk(self.calls.current, "test", self.view))
            await asyncio.wait_for(connecting.wait(), 2)
            await self.calls.hang_up()
        self.assertEqual(events, ["connect cancelled", "mic off", "remote stop"])

    async def test_t3_request_for_input_is_not_a_connection_error(self):
        result = b'{"threadId":"example","status":"waiting","reply":null}'
        process = Mock(returncode=2, communicate=AsyncMock(return_value=(result, b"")))
        with patch("asyncio.create_subprocess_exec", return_value=process):
            with self.assertRaisesRegex(RuntimeError, "T3 needs your input"):
                await voice.t3("t3.cmd", "send", "--wait", "--json", "example", "-", speech=b"Hello")

    async def test_hangup_stops_waiting_for_t3_and_never_plays_a_late_answer(self):
        incoming = asyncio.Queue()
        codex = Mock(event=incoming.get, rpc=AsyncMock())
        self.view.js = AsyncMock()
        waiting, stopped = asyncio.Event(), asyncio.Event()

        async def send(cli, *args, speech, timeout):
            self.assertEqual(speech, b"Test message")
            waiting.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                stopped.set()
                return {"threadId": "example", "status": "completed", "reply": "Late answer"}

        incoming.put_nowait(("thread/realtime/transcript/delta", {"role": "user", "delta": "Test message"}))
        incoming.put_nowait(("thread/realtime/itemAdded", {"item": {"type": "handoff_request"}}))
        with patch("voice.t3", send), patch.object(voice.Link, "wake", new_callable=AsyncMock):
            self.calls.active = asyncio.create_task(voice.conversation(codex, "voice", self.calls.current, self.view))
            await asyncio.wait_for(waiting.wait(), 2)
            await self.calls.hang_up()
        self.assertTrue(stopped.is_set())
        self.assertEqual(self.view.state, "ended")
        codex.rpc.assert_not_awaited()

    async def test_hangup_only_resumes_players_the_call_paused(self):
        def player(paused, status=voice.Playback.PAUSED):
            states = [Mock(playback_status=voice.Playback.PLAYING), Mock(playback_status=status)]
            return Mock(get_playback_info=Mock(side_effect=states), try_pause_async=AsyncMock(return_value=paused),
                        try_play_async=AsyncMock())

        vanished = Mock(get_playback_info=Mock(side_effect=OSError()))
        declined, restarted, paused = player(False), player(True, voice.Playback.PLAYING), player(True)
        manager = Mock(get_sessions=lambda: [declined, vanished, restarted, paused])
        with patch("voice.MediaSessions", request_async=AsyncMock(return_value=manager)):
            media = asyncio.create_task(voice.pause_media(self.view))
            self.view.set("listening")
            await asyncio.sleep(0)
            self.view.set("ended")
            await asyncio.sleep(0)
            self.assertFalse(media.done())
            await voice.cancel_tasks(media)
        declined.try_play_async.assert_not_awaited()
        restarted.try_play_async.assert_not_awaited()
        paused.try_play_async.assert_awaited_once()
