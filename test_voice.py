"""Exercise call transitions without a microphone, credentials or a running T3 server."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

import voice
import voice_cli


class CallTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.view = voice.View(asyncio.get_running_loop())
        self.view.push = Mock()
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.calls = voice.Calls(self.view, Path(folder.name))
        self.calls.current = {"thread": "example", "cli": "t3.cmd", "mode": "full-access", "link": None}
        self.enterContext(patch("voice.thread_messages", return_value=([], 0)))
        self.log = Path(folder.name) / "voice.log"
        self.enterContext(patch("local_state.LOG", self.log))

    async def test_timeout_leaves_the_popup_ready_to_call_back(self):
        with patch("voice.t3", side_effect=TimeoutError()):
            await self.calls.run(self.calls.current)
        self.assertEqual(self.view.state, "ended")
        self.assertIn("timed out", self.view.note.lower())

    async def test_unsuccessful_sign_in_never_leaves_the_browser_prompt_on_screen(self):
        home = self.calls.accounts / "Demo"
        home.mkdir()
        for error in (KeyError("private response"), None):
            with self.subTest(error=error), patch("voice.login", side_effect=error):
                await self.calls.sign_in(home)
                self.assertIn("sign-in", self.view.note.lower())
                self.assertNotIn("private response", self.view.note)
                self.assertNotIn("browser", self.view.note)
                self.assertEqual(self.view.accounts, [])

    async def test_unavailable_account_folder_and_thread_picker_report_the_failure(self):
        (self.calls.accounts / "Demo").write_text("not a folder", encoding="utf-8")
        await self.calls.add_account("Demo")
        self.assertIn("account", self.view.note.lower())
        with patch("voice.recent_threads", side_effect=OSError("private response")):
            await self.calls.load_threads()
        self.assertIn("threads", self.view.thread_error.lower())
        self.assertNotIn("private response", self.view.thread_error)
        with patch("voice.recent_threads", return_value=[]):
            await self.calls.load_threads()
        self.assertEqual(self.view.thread_error, "")
        self.calls.inbox = self.calls.accounts
        self.calls.switch_thread("other")
        self.assertIn("still selected", self.view.note)

    async def test_wrong_thread_is_rejected_before_authorization_or_capture(self):
        found = {"thread": {"threadId": "other", "title": "Another thread"}}
        with patch("voice.t3", return_value=found), patch("voice.copy_sign_in_code") as copy, \
                patch("voice.link_t3"), patch("voice.talk") as talk:
            await self.calls.run(self.calls.current)
        copy.assert_not_awaited()
        talk.assert_not_awaited()
        self.assertEqual(self.view.state, "ended")
        self.assertIn("thread", self.view.note.lower())

    def test_bad_settings_do_not_hide_valid_preferences_or_break_the_popup(self):
        settings = self.calls.settings
        settings.write_text(json.dumps({"mic": "Desk", "idle": 9.2, "quiet": None, "wait": "NaN",
                                        "appearance": "invalid"}), encoding="utf-8")
        voice.Calls(self.view, settings.parent)
        self.assertEqual(self.view.settings["mic"], "Desk")
        self.assertEqual(self.view.settings["idle"], 9)
        self.assertEqual(self.view.settings["quiet"], 3)
        self.assertEqual(self.view.settings["appearance"], "system")

    async def test_truncated_settings_never_auto_start_on_a_different_microphone(self):
        settings = self.calls.settings
        settings.write_text('{"mic":"Desk', encoding="utf-8")
        calls = voice.Calls(self.view, settings.parent)
        with patch("voice.t3"), patch("voice.talk") as talk, patch("voice.copy_sign_in_code"):
            await calls.run(self.calls.current)
        talk.assert_not_awaited()
        self.assertEqual(self.view.state, "ended")
        self.assertIn("microphone", self.view.note.lower())

    async def test_unread_switch_before_hangup_does_not_restart_the_microphone(self):
        inbox = self.calls.selected.parent / "thread.json"
        self.calls.inbox = inbox
        self.calls.cli = "trusted.cmd"
        self.calls.switch_thread("other")
        await self.calls.hang_up()
        called = []

        async def dial(request):
            called.append((request["thread"], request["cli"]))

        self.calls.run = dial
        with patch("voice.pause_media", new_callable=AsyncMock):
            watcher = asyncio.create_task(self.calls.watch(inbox))
            try:
                await asyncio.sleep(.2)
                self.assertEqual(called, [])
                inbox.write_text('{"thread":', encoding="utf-8")
                await asyncio.sleep(.2)
                inbox.write_text(json.dumps({"thread": "new", "launch": voice.time_ns(), "cli": "other.cmd"}),
                                 encoding="utf-8")
                for _ in range(20):
                    if called:
                        break
                    await asyncio.sleep(.05)
                self.assertEqual(called, [("new", "trusted.cmd")])
            finally:
                self.view.closed.set()
                await watcher

    async def test_two_limited_accounts_do_not_hide_the_third_account(self):
        for name in ("One", "Two", "Three"):
            home = self.calls.accounts / name
            home.mkdir()
            (home / "auth.json").write_text("{}", encoding="utf-8")
        self.view.account = "Three"
        self.view.accounts = self.calls.available()
        tried = []

        async def call(request, home, view):
            tried.append(home.name)
            if home.name != "One":
                raise voice.CodexLimit()
            view.set("listening")

        found = {"thread": {"threadId": "example", "title": "Test", "runtimeMode": "full-access"}}
        with patch("voice.t3", return_value=found), patch("voice.approved_mode", return_value="full-access"), \
                patch("voice.talk", call), patch("asyncio.sleep", new_callable=AsyncMock):
            await self.calls.run(self.calls.current)
        self.assertEqual(tried, ["Three", "Two", "One"])
        self.assertEqual(self.view.account, "One")
        self.assertEqual(self.view.limited, {"Three", "Two"})

    async def test_thread_above_the_approved_mode_never_opens_audio(self):
        found = {"thread": {"threadId": "example", "title": "Test", "runtimeMode": "full-access"}}
        with patch("voice.t3", return_value=found), patch("voice.approved_mode", return_value="auto"), \
                patch.object(self.calls, "talk_with_accounts") as talk:
            await self.calls.run(self.calls.current)
        talk.assert_not_awaited()
        self.assertIn("access mode", self.view.note)

    async def test_revoked_link_prevents_the_local_cli_from_sending_speech(self):
        incoming = asyncio.Queue()
        incoming.put_nowait(("thread/realtime/transcript/delta", {"role": "user", "delta": "Private"}))
        self.view.settings["quiet"] = .01
        denied = voice.LinkDenied("Approval revoked")
        with patch("voice.thread_messages", side_effect=denied), patch("voice.t3") as send, \
                patch.object(voice.VoiceConnection, "wake", new_callable=AsyncMock):
            with self.assertRaisesRegex(voice.LinkDenied, "Approval revoked"):
                await asyncio.wait_for(voice.conversation(Mock(event=incoming.get), "voice",
                                       {**self.calls.current, "link": None}, self.view), 2)
        send.assert_not_awaited()

    async def test_provider_error_details_stay_out_of_log_and_popup(self):
        codex = voice_cli.Codex(Mock(stdout=asyncio.StreamReader(), wait=AsyncMock()))
        self.addAsyncCleanup(codex.close)
        codex.events.put_nowait(("thread/realtime/error", {"message": "Bearer example-secret", "data": "private body"}))
        with self.assertRaises(RuntimeError) as error:
            await codex.event()
        with patch("voice.t3", side_effect=error.exception):
            await self.calls.run(self.calls.current)
        self.assertEqual(self.view.state, "ended")
        diagnostics = self.log.read_text(encoding="utf-8") + self.view.note
        self.assertNotIn("example-secret", diagnostics)
        self.assertNotIn("private body", diagnostics)
        self.assertIn("connection lost", diagnostics)
        self.assertIsInstance(voice_cli.codex_error("Rate limit exceeded"), voice.CodexLimit)

    async def test_cli_children_do_not_inherit_provider_keys(self):
        env = {"OPENAI_API_KEY": "test", "OTHER_API_KEY": "test", "CODEX_HOME": "wrong", "T3CODE_HOME": "local"}
        process = Mock(returncode=0, communicate=AsyncMock(return_value=(b"{}", b"")))
        with patch.dict(os.environ, env, clear=True), patch("asyncio.create_subprocess_exec", return_value=process) as run:
            await voice.t3("t3.cmd", "show", "example")
            with patch("voice_cli.Codex", return_value=AsyncMock()):
                async with voice.open_codex("account"):
                    pass
        for call in run.await_args_list:
            child = call.kwargs.get("env", env)
            self.assertNotIn("OPENAI_API_KEY", child)
            self.assertNotIn("OTHER_API_KEY", child)
            self.assertEqual(child["T3CODE_HOME"], "local")
        self.assertEqual(run.await_args.kwargs["env"]["CODEX_HOME"], "account")

    async def test_codex_exit_unblocks_current_and_future_requests(self):
        stream = asyncio.StreamReader()
        sent = asyncio.Event()
        process = Mock(stdout=stream, stdin=Mock(write=lambda data: sent.set(), drain=AsyncMock()), wait=AsyncMock())
        codex = voice_cli.Codex(process)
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

    async def test_stalled_codex_writes_cannot_leave_the_call_connecting(self):
        async def connect():
            async with voice.open_codex("account"):
                self.fail("Codex was not ready")

        for blocked in ("initialize", "initialized"):
            stdout = asyncio.StreamReader()
            stdin = Mock()

            async def drain():
                request = json.loads(stdin.write.call_args.args[0])
                if request["method"] == blocked:
                    await asyncio.Future()
                stdout.feed_data(json.dumps({"id": request["id"], "result": {}}).encode() + b"\n")

            stdin.drain = drain
            process = Mock(stdout=stdout, stdin=stdin, wait=AsyncMock())
            with self.subTest(blocked=blocked), patch("voice_cli.RPC_TIMEOUT", .05), \
                    patch("asyncio.create_subprocess_exec", return_value=process):
                task = asyncio.create_task(connect())
                done, _ = await asyncio.wait({task}, timeout=1)
                if not done:
                    await voice.cancel_tasks(task)
                    self.fail("Writing the request blocked past the Codex timeout")
                with self.assertRaises(TimeoutError):
                    task.result()
                stdin.close.assert_called_once()

    async def test_unresponsive_popup_is_closed_if_microphone_release_cannot_be_confirmed(self):
        self.view.ready = True
        self.view.loaded.set()
        self.view.window = Mock()  # never calls the JavaScript completion callback
        codex = Mock(rpc=AsyncMock(return_value={
            "account": {"type": "chatgpt"}, "thread": {"id": "test"}, "voices": {"v3": ["sol"]}}))

        @asynccontextmanager
        async def session(home):
            yield codex

        with patch("voice.open_codex", session), patch("popup.POPUP_TIMEOUT", .1):
            with self.assertRaises(TimeoutError):
                await voice.talk(self.calls.current, "test", self.view)
        self.view.window.destroy.assert_called_once()
        self.assertFalse(self.view.opening_mic)
        codex.rpc.assert_awaited_with("thread/realtime/stop", {"threadId": "test"})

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
                return {"device": "Test microphone", "mics": ["Test microphone"]}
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
            self.assertTrue(speech.startswith(voice.AGENT_NOTE.encode()))
            self.assertTrue(speech.endswith(b"Test message"))
            waiting.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                stopped.set()
                return {"threadId": "example", "status": "completed", "reply": "Late answer"}

        self.view.settings["quiet"] = 0.5
        incoming.put_nowait(("thread/realtime/transcript/delta", {"role": "user", "delta": "Test message"}))
        with patch("voice.t3", send), patch.object(voice.VoiceConnection, "wake", new_callable=AsyncMock):
            self.calls.active = asyncio.create_task(voice.conversation(codex, "voice", self.calls.current, self.view))
            await asyncio.wait_for(waiting.wait(), 2)
            await self.calls.hang_up()
        self.assertTrue(stopped.is_set())
        self.assertEqual(self.view.state, "ended")
        codex.rpc.assert_not_awaited()

    async def test_a_handoff_during_a_pause_does_not_split_the_sentence(self):
        incoming = asyncio.Queue()
        codex = Mock(event=incoming.get, rpc=AsyncMock())
        self.view.js = AsyncMock()
        self.view.settings["quiet"] = 0.5
        sent = asyncio.Queue()

        async def send(cli, *args, speech, timeout):
            await sent.put(speech)
            await asyncio.Future()

        with patch("voice.t3", send), patch.object(voice.VoiceConnection, "wake", new_callable=AsyncMock):
            self.calls.active = asyncio.create_task(voice.conversation(codex, "voice", self.calls.current, self.view))
            incoming.put_nowait(("thread/realtime/transcript/delta", {"role": "user", "delta": "Look at my"}))
            incoming.put_nowait(("thread/realtime/itemAdded", {"item": {"type": "handoff_request"}}))
            await asyncio.sleep(0.2)
            incoming.put_nowait(("thread/realtime/transcript/delta", {"role": "user", "delta": " voice app."}))
            self.assertTrue((await asyncio.wait_for(sent.get(), 2)).endswith(b"Look at my voice app."))
            await self.calls.hang_up()

    async def test_progress_read_cannot_hold_up_steering_or_the_final_reply(self):
        incoming, spoken = asyncio.Queue(), asyncio.Queue()
        reading, release = threading.Event(), threading.Event()
        finish = asyncio.Event()

        def messages(path, thread, position, mode):
            if position is None:
                return [], 0
            reading.set()
            release.wait(5)
            return ["Stale progress"], 1

        async def send(*args, **kwargs):
            await finish.wait()
            return {"threadId": "example", "status": "completed", "reply": "Done"}

        async def rpc(method, params):
            spoken.put_nowait((method, params["text"]))

        async def steer(path, thread, text):
            self.assertEqual((thread, text), ("example", "And this"))
            finish.set()

        self.view.settings["quiet"] = .05
        self.view.js = AsyncMock()
        request = {**self.calls.current, "link": None}
        with patch("voice.thread_messages", messages), patch("voice.t3", send), patch("voice.steer", steer), \
                patch("voice.FOLLOW_EVERY", .01), patch.object(voice.VoiceConnection, "wake", new_callable=AsyncMock):
            self.calls.active = asyncio.create_task(
                voice.conversation(Mock(event=incoming.get, rpc=rpc), "voice", request, self.view))
            try:
                incoming.put_nowait(("thread/realtime/transcript/delta", {"role": "user", "delta": "Start"}))
                self.assertTrue(await asyncio.to_thread(reading.wait, 2))
                incoming.put_nowait(("thread/realtime/transcript/delta", {"role": "user", "delta": "And this"}))
                self.assertEqual(await asyncio.wait_for(spoken.get(), 2), ("thread/realtime/appendSpeech", "Done"))
            finally:
                release.set()
                await self.calls.hang_up()

    async def test_quiet_timer_restarts_while_a_sentence_is_still_being_dictated(self):
        incoming, sent = asyncio.Queue(), asyncio.Queue()
        self.view.settings.update(idle=.6 / 60, quiet=.4)

        async def send(*args, speech, timeout):
            sent.put_nowait(speech)
            await asyncio.Future()

        async def rpc(method, params):
            sent.put_nowait(params["text"])

        with patch("voice.t3", send), patch.object(voice.VoiceConnection, "wake", new_callable=AsyncMock):
            self.calls.active = asyncio.create_task(
                voice.conversation(Mock(event=incoming.get, rpc=rpc), "voice", self.calls.current, self.view))
            try:
                incoming.put_nowait(("thread/realtime/transcript/delta", {"role": "user", "delta": "Keep"}))
                await asyncio.sleep(.15)
                incoming.put_nowait(("thread/realtime/transcript/delta", {"role": "user", "delta": " on"}))
                await asyncio.sleep(.15)
                incoming.put_nowait(("thread/realtime/transcript/delta", {"role": "user", "delta": " going"}))
                self.assertEqual(await asyncio.wait_for(sent.get(), 2), (voice.AGENT_NOTE + "Keep on going").encode())
            finally:
                await self.calls.hang_up()

    async def test_progress_is_quiet_background_and_the_final_answer_is_spoken_once(self):
        incoming, calls = asyncio.Queue(), []
        thread = ["Old message."]  # the agent's messages, oldest first
        finished = asyncio.Event()

        def thread_messages(path, thread_id, after, mode):
            return ([], len(thread)) if after is None else (thread[after:], len(thread))

        async def rpc(method, params):
            if method == "thread/realtime/start":
                for _ in range(2):
                    incoming.put_nowait(("thread/realtime/sdp", {"sdp": "answer", "threadId": "voice"}))
            if method.startswith("thread/realtime/append"):
                calls.append((method, params.get("role"), params["text"]))
            if method == "thread/realtime/appendSpeech":
                incoming.put_nowait(("thread/realtime/transcript/done", {"role": "assistant", "text": "Told."}))

        async def send(cli, *args, speech, timeout):
            self.assertEqual(speech, (voice.AGENT_NOTE + "A question").encode())
            thread.append("Looking at the code first.")
            await finished.wait()
            thread.append("The final answer.")
            return {"threadId": "example", "status": "completed", "reply": "The final answer."}

        self.view.js = AsyncMock()
        self.view.settings["quiet"] = 0.5
        incoming.put_nowait(("thread/realtime/transcript/delta", {"threadId": "other", "role": "user", "delta": "Wrong"}))
        incoming.put_nowait(("thread/realtime/transcript/delta", {"role": "user", "delta": "A question"}))
        with patch("voice.t3", send), patch("voice.thread_messages", thread_messages), \
                patch("voice.FOLLOW_EVERY", .05):
            self.calls.active = asyncio.create_task(
                voice.conversation(Mock(event=incoming.get, rpc=rpc), "voice", {**self.calls.current, "link": None}, self.view))
            for _ in range(40):
                await asyncio.sleep(.05)
                if calls:
                    break
            finished.set()
            for _ in range(40):
                await asyncio.sleep(.05)
                if any(method.endswith("Speech") for method, _, _ in calls) and self.view.state == "listening":
                    break
            await self.calls.hang_up()
        progress = [call for call in calls if call[0] == "thread/realtime/appendText"]
        self.assertEqual([role for _, role, _ in progress], ["developer"])
        self.assertIn("Looking at the code first.", progress[0][2])
        self.assertEqual([call for call in calls if call[0] == "thread/realtime/appendSpeech"],
                         [("thread/realtime/appendSpeech", None, "The final answer.")])
        diagnostics = self.log.read_text(encoding="utf-8")
        self.assertIn('"event": "sent"', diagnostics)
        for text in ("A question", "Looking at the code first.", "The final answer.", "Told."):
            self.assertNotIn(text, diagnostics)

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
