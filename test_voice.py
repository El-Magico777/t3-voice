"""Exercise call transitions without a microphone, credentials or a running T3 server."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

import voice
import voice_cli
from test_t3_call import Thread


class CallTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.view = voice.View(asyncio.get_running_loop())
        self.view.push = Mock()
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.calls = voice.Calls(self.view, Path(folder.name))
        self.calls.current = {"thread": "example", "cli": "t3.cmd", "mode": "full-access", "link": None}
        self.enterContext(patch("voice.mcp", return_value={
            "thread": dict(Thread().details, threadId="example"), "recentRuns": [], "items": []}))
        self.log = Path(folder.name) / "voice.log"
        self.enterContext(patch("local_state.LOG", self.log))

    async def test_timeout_leaves_the_popup_ready_to_call_back(self):
        with patch("voice.show_thread", side_effect=TimeoutError()):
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

    async def test_picker_indents_only_open_side_chats_under_their_own_parent(self):
        def thread(key, day, **fields):
            return dict(threadId=key, projectId="p", title=key, updatedAt=f"2026-01-{day:02}T00:00:00Z",
                        status="completed", settled=False, archived=False, **fields)

        def fork(key, day, parent="main"):
            return thread(key, day, relationshipToParent="fork", parentThreadId=parent)

        roots = [thread("main", 5), thread("other", 4), fork("ordinary", 3)]
        targets = {
            "older": fork("older", 1), "newer": dict(fork("newer", 7), status="running"),
            "agent": thread("agent", 8, relationshipToParent="subagent", parentThreadId="main"),
            "closed": dict(fork("closed", 6), settled=True), "locked": dict(fork("locked", 6), readOnly=True),
            "archived": dict(fork("archived", 6), archived=True), "wrong": fork("wrong", 6, "elsewhere"),
            "copy": fork("different", 6), "foreign": dict(fork("foreign", 6), projectId="another"),
            "orphan": fork("orphan", 8, "missing"), "off-page": fork("off-page", 1),
            "incomplete": {"threadId": "incomplete", "relationshipToParent": "fork", "parentThreadId": "main"},
        }

        def lookup(tool, args):
            if tool == "t3_project_list":
                return {"projects": [{"id": "p", "title": "Project"}]}
            if tool == "t3_thread_list":
                if args.get("projectId") == "p":
                    return {"threads": [targets["off-page"]], "nextCursor": None}
                return {"threads": roots, "nextCursor": len(roots)}
            if tool == "t3_thread_transfer":
                self.assertEqual(args["action"], "status")
                if args["threadId"] == "other":
                    raise OSError("Unreachable")
                ids = [*targets, "older", "ordinary", "main", "deleted"] if args["threadId"] == "main" else []
                return {"transfers": [dict(sourceThreadId="main", targetThreadId=key, status="consumed")
                                      for key in ids]}
            self.assertEqual(tool, "t3_thread_read")
            self.assertEqual(args["beforePosition"], 0)  # Do not retrieve messages or acknowledge agent results.
            if args["threadId"] == "deleted":
                raise RuntimeError("Thread is gone")
            return {"thread": targets[args["threadId"]]}

        self.view.thread = "newer"
        with patch("t3_link._mcp_session", return_value=lookup):
            await self.calls.load_threads()
            rows = self.view.threads
            self.assertEqual([row["id"] for row in rows], ["main", "newer", "older", "other", "ordinary"])
            self.assertEqual([row.get("parentId") for row in rows], [None, "main", "main", None, None])
            self.assertEqual((rows[1]["project"], rows[1]["working"], self.view.thread), ("Project", True, "newer"))
            self.view.thread = "orphan"
            await self.calls.load_threads()
            self.assertEqual([(row["id"], row.get("parentId")) for row in self.view.threads if row["id"] == "orphan"],
                             [("orphan", "missing")])

    async def test_reopening_picker_keeps_the_latest_selection_and_results(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def load(path, current):
            if current == "old":
                started.set()
                await release.wait()
            return [{"id": current}]

        with patch("voice.recent_threads", load):
            self.view.thread = "old"
            previous = asyncio.create_task(self.calls.load_threads())
            await asyncio.wait_for(started.wait(), 2)
            self.view.thread = "new"
            await self.calls.load_threads()
            release.set()
            try:
                await previous
            except asyncio.CancelledError:
                pass
            self.assertEqual(self.view.threads, [{"id": "new"}])
            self.assertEqual(self.view.thread, "new")

    async def test_wrong_thread_is_rejected_before_authorization_or_capture(self):
        found = {"thread": {"threadId": "other", "title": "Another thread"}}
        with patch("voice.show_thread", return_value=found), patch("voice.copy_sign_in_code") as copy, \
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
        with patch("voice.show_thread"), patch("voice.talk") as talk, patch("voice.copy_sign_in_code"):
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
        self.calls.change("auto_switch", "on")
        self.view.account = "Three"
        self.view.accounts = self.calls.available()
        tried = []

        async def call(request, home, view):
            tried.append(home.name)
            if home.name != "One":
                raise voice.CodexLimit()
            view.set("listening")

        found = {"thread": {"threadId": "example", "title": "Test", "runtimeMode": "full-access"}}
        with patch("voice.show_thread", return_value=found), patch("voice.approved_mode", return_value="full-access"), \
                patch("voice.talk", call), patch("asyncio.sleep", new_callable=AsyncMock):
            await self.calls.run(self.calls.current)
        self.assertEqual(tried, ["Three", "Two", "One"])
        self.assertEqual(self.view.account, "One")
        self.assertEqual(self.view.limited, {"Three", "Two"})

    async def test_thread_above_the_approved_mode_never_opens_audio(self):
        found = {"thread": {"threadId": "example", "title": "Test", "runtimeMode": "full-access"}}
        with patch("voice.show_thread", return_value=found), patch("voice.approved_mode", return_value="auto"), \
                patch.object(self.calls, "talk_with_accounts") as talk:
            await self.calls.run(self.calls.current)
        talk.assert_not_awaited()
        self.assertIn("access mode", self.view.note)

    async def test_provider_error_details_stay_out_of_log_and_popup(self):
        codex = voice_cli.Codex(Mock(stdout=asyncio.StreamReader(), wait=AsyncMock()))
        self.addAsyncCleanup(codex.close)
        codex.events.put_nowait(("thread/realtime/error", {"message": "Bearer example-secret", "data": "private body"}))
        with self.assertRaises(RuntimeError) as error:
            await codex.event()
        with patch("voice.show_thread", side_effect=error.exception):
            await self.calls.run(self.calls.current)
        self.assertEqual(self.view.state, "ended")
        diagnostics = self.log.read_text(encoding="utf-8") + self.view.note
        self.assertNotIn("example-secret", diagnostics)
        self.assertNotIn("private body", diagnostics)
        self.assertIn("connection lost", diagnostics)
        self.assertIsInstance(voice_cli.codex_error("Rate limit exceeded"), voice_cli.CodexBusy)

    async def test_cli_children_do_not_inherit_provider_keys(self):
        provider_vars = {"OPENAI_API_KEY", "OTHER_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OTHER_AUTH_TOKEN",
                         "AZURE_OPENAI_ENDPOINT", "OPENAI_BASE_URL", "CODEX_ACCESS_TOKEN"}
        env = dict.fromkeys(provider_vars, "test")
        env.update(CODEX_HOME="wrong", T3CODE_HOME="local", SystemRoot="Windows")
        process = Mock(returncode=0, communicate=AsyncMock(return_value=(b'{"credential":"example"}', b"")))
        with patch.dict(os.environ, env, clear=True), patch("asyncio.create_subprocess_exec", return_value=process) as run:
            await voice.show_thread("t3.cmd", "example")
            await voice.copy_sign_in_code("t3.cmd")
            with patch("voice_cli.Codex", return_value=AsyncMock()):
                async with voice.open_codex("account"):
                    pass
        for call in run.await_args_list:
            child = call.kwargs.get("env", env)
            self.assertFalse(provider_vars.intersection(child))
            self.assertNotEqual(child.get("CODEX_HOME"), "wrong")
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
            target = voice.ThreadCall(None, "a", Thread().mcp, mode="auto", wait_seconds=180, prefix=voice.AGENT_NOTE)
            request = {**self.calls.current, "target": target, "initial": []}
            self.calls.active = asyncio.create_task(voice.talk(request, "test", self.view))
            await asyncio.wait_for(connecting.wait(), 2)
            await self.calls.hang_up()
        self.assertEqual(events, ["connect cancelled", "mic off", "remote stop"])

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
