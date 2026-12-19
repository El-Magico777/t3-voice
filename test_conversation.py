"""Exercise call transitions without a microphone, credentials or a running T3 server."""
import asyncio
import base64
from io import BytesIO
import json
from pathlib import Path
import threading
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

import voice
import popup
import voice_cli
import window_capture
from test_t3_call import Thread


class CaptureTests(unittest.TestCase):
    def test_marker_tracks_the_scaled_window_on_a_monitor_left_of_the_primary(self):
        target = window_capture.Window(10, 20, "Demo", (-1920, -180, 0, 900))
        picture = Image.new("RGB", (3840, 2160), "white")
        point = target.locate((-1440, 360), *picture.size)
        data = window_capture.encode(picture, point)
        with Image.open(BytesIO(data)) as preview:
            x, y = preview.width // 4, preview.height // 2
            self.assertEqual(preview.getpixel((x, y)), (255, 255, 255))
            self.assertLess(preview.getpixel((x + 16, y))[1], 100)
            self.assertLess(len(data), 10 * 1024 * 1024)
        with self.assertRaises(window_capture.CaptureError):
            target.locate((0, 360), 1920, 1080)
        with self.assertRaises(window_capture.CaptureError):
            window_capture.encode(Image.new("RGB", (192, 108), "black"))


class CallTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = Thread()
        self.enterContext(patch("voice.approved_mode", return_value="auto"))
        self.enterContext(patch("voice.mcp", self.server.mcp))
        self.enterContext(patch("conversation.POLL_SECONDS", .04))
        self.enterContext(patch("voice.controls.api_key", return_value=None))
        self.view = voice.View(asyncio.get_running_loop())
        self.view.push = Mock()
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.calls = voice.Calls(self.view, self.folder)
        self.calls.current = {"thread": "a", "cli": "t3.cmd"}

    async def test_debug_log_requires_opt_in_and_remembers_the_choice(self):
        path = self.folder / "voice.log"

        def reopen():
            return voice.Calls(voice.View(asyncio.get_running_loop()), self.folder)

        with patch("voice.show_thread", side_effect=RuntimeError("Example failure sk-test-fake Bearer exampletoken")):
            for saved in ({"sleep": "on"}, {"debug_log": "false"}):
                (self.folder / "settings.json").write_text(json.dumps(saved), encoding="utf-8")
                await reopen().run(self.calls.current)
                self.assertFalse(path.exists())

            self.calls.change("debug_log", "on")
            reopened = reopen()
            await reopened.run(self.calls.current)
            logged = path.read_bytes()
            self.assertIn(b"call ended", logged)
            self.assertNotIn(b"Example failure", logged)
            self.assertNotIn("Example failure", reopened.view.note)
            for value in ("sk-test-fake", "exampletoken"):
                self.assertNotIn(value.encode(), logged)
                self.assertNotIn(value, reopened.view.note)
            reopened.change("debug_log", "off")
            await reopened.run(self.calls.current)
            await reopen().run(self.calls.current)
            self.assertEqual(path.read_bytes(), logged)

    async def test_limits_and_transient_errors_never_try_another_account(self):
        for name in ("Home", "Work"):
            account = self.calls.accounts / name
            account.mkdir()
            (account / "auth.json").write_text("{}")
        self.view.accounts = self.calls.available()
        self.calls.save_account("Work")
        (self.folder / "t3-link.json").write_text('{"expires": 5000000000}')
        for error, expected in [("Usage limit reached", "limit"), ("Too many requests", "try again")]:
            with self.subTest(error=error), patch("voice.show_thread", return_value={"thread": self.server.details}), \
                    patch("voice.talk", side_effect=voice_cli.codex_error(error)) as call:
                await self.calls.run(self.calls.current)
                self.assertEqual(call.await_count, 1)
                self.assertEqual(self.view.account, "Work")
                self.assertEqual(self.calls.selected.read_text(), "Work")
                self.assertEqual(self.view.state, "ended")
                self.assertIn(expected, self.view.note.lower())
        await self.calls.choose_account("Home")
        self.assertEqual(self.view.account, "Home")

    async def until(self, condition):
        async with asyncio.timeout(3):
            while not condition():
                if self.calls.active and self.calls.active.done():
                    self.calls.active.result()
                    self.fail(f"Call ended early: {self.view.note}")
                await asyncio.sleep(.01)

    async def connect(self):
        self.incoming = asyncio.Queue()
        self.codex = Mock(event=self.incoming.get, rpc=AsyncMock())
        self.view.js = AsyncMock()
        self.view.settings["quiet"] = .5
        audio = voice.ChatGPTVoice(self.codex, "voice", self.view)
        audio.awake = True
        self.view.asleep = False
        target = voice.ThreadCall(None, "a", self.server.mcp, mode="auto", wait_seconds=180, prefix=voice.AGENT_NOTE)
        self.session = voice.Conversation(self.view, audio, target)
        self.calls.active = asyncio.create_task(self.session.run(await target.poll()))
        self.addAsyncCleanup(self.calls.hang_up)
        await self.until(lambda: self.view.state == "listening")
        self.bridge = popup.Api(self.view, self.calls)

    async def say(self, text):
        self.incoming.put_nowait(("thread/realtime/transcript/delta", {"role": "user", "delta": text}))
        await self.until(lambda: self.view.draft.endswith(text))

    async def test_camera_without_speech_requires_confirmation_and_preserves_mute(self):
        await self.connect()
        self.calls.change("debug_log", "on")
        self.addCleanup(self.calls.change, "debug_log", "off")
        window = window_capture.Window(10, 20, "Private title", (0, 0, 400, 300))
        call = self.view.call_id
        with patch("window_capture.choices", return_value=[window]), patch(
                "window_capture.capture", return_value=b"image"):
            for muted in (False, True):
                if muted:
                    self.view.toggle_mute()
                count = len(self.server.sent)
                self.bridge.pick_window(call, self.view.draft_id)
                await self.until(lambda: self.view.picture and self.view.picture.get("names"))
                draft = self.view.draft_id
                self.bridge.select_window(call, draft, 0)
                await self.until(lambda: self.view.picture["stage"] == "ready")
                self.assertEqual(base64.b64decode(self.bridge.picture_preview(call, draft)), b"image")
                self.session.submit(draft)
                self.assertEqual(self.view.deadline, 0)
                self.assertIsNotNone(self.view.picture)
                self.bridge.send_now(call, draft)
                self.bridge.send_now(call, draft)
                await self.until(lambda: len(self.server.sent) > count and self.view.delivery == "Received by T3")
                self.assertEqual(len(self.server.sent), count + 1)
                self.assertNotIn("message", self.server.sent[-1])
                self.assertEqual(self.server.sent[-1]["image"], b"image")
                self.assertEqual(self.view.mic_open, not muted)
                self.assertIsNone(self.view.picture)
        logged = (self.folder / "voice.log").read_text(encoding="utf-8")
        self.assertNotIn(window.title, logged)
        self.assertNotIn("image", logged)

    async def test_only_the_reviewed_screenshot_and_transcript_are_sent_together(self):
        self.calls.change("debug_log", "on")
        self.addCleanup(self.calls.change, "debug_log", "off")
        await self.connect()
        await self.say("Look here")
        call, plain = self.view.call_id, self.view.draft_id
        window = window_capture.Window(10, 20, "Private title", (0, 0, 400, 300))
        with patch("window_capture.choices", return_value=[window]), patch(
                "window_capture.capture", return_value=b"secret bytes") as capture:
            self.bridge.pick_window(call, plain)
            await self.until(lambda: self.view.picture and self.view.picture.get("names"))
            draft = self.view.draft_id
            self.assertEqual(self.view.deadline, 0)
            self.bridge.select_window(call, plain, 0)
            self.bridge.select_window(call, draft, -1)
            self.bridge.send_now(call, draft)
            await asyncio.sleep(.53)
            capture.assert_not_called()
            self.assertFalse(self.server.sent)
            self.bridge.select_window(call, draft, 0)
            await self.until(lambda: self.view.picture["stage"] == "ready")
            capture.assert_called_once()
            self.assertEqual(capture.call_args.args[:2], (window, None))
        self.assertEqual(self.bridge.picture_preview(call, plain), "")
        self.assertEqual(base64.b64decode(self.bridge.picture_preview(call, draft)), b"secret bytes")
        await self.say(" please")
        self.session.submit(draft)  # Even a late timer must not submit an image.
        self.bridge.send_now(call, plain)
        # A late transcript must not hitch a ride on a click that only confirmed the image.
        self.bridge.send_now(call, draft, "")
        self.bridge.send_now(call, draft, "Look here")
        await asyncio.sleep(.53)
        self.assertFalse(self.server.sent)
        self.bridge.send_now(call, draft, "Look here please")
        self.bridge.send_now(call, draft, "Look here please")
        await self.until(lambda: self.view.delivery == "Received by T3")
        self.assertEqual(len(self.server.sent), 1)
        self.assertEqual(self.server.sent[0]["message"], voice.AGENT_NOTE + "Look here please")
        self.assertEqual(self.server.sent[0]["image"], b"secret bytes")
        self.assertNotIn("mode", self.server.sent[0])
        self.assertEqual(self.bridge.picture_preview(call, draft), "")
        logged = (self.folder / "voice.log").read_text(encoding="utf-8")
        self.assertIn('"event": "sent"', logged)
        self.assertNotIn("Look here please", logged)
        for value in (window.title, "secret bytes", base64.b64encode(b"secret bytes").decode()):
            self.assertNotIn(value, logged)

    async def test_point_shortcut_tap_stays_silent_and_hold_adds_speech(self):
        self.calls.change("point", "on")
        await self.connect()
        window = window_capture.Window(10, 20, "Demo", (0, 0, 400, 300))
        pressed = False
        queued = True

        def poll(message, *_):
            nonlocal queued
            if queued:
                message._obj.wParam = ord("P")
                queued = False
                return True
            return False

        with patch("windows_controls.user32") as keys, patch(
                "window_capture.pointed_window", return_value=(window, (10, 20))), patch(
                "window_capture.capture", return_value=b"marked"):
            keys.PeekMessageW.side_effect = poll
            keys.GetAsyncKeyState.side_effect = lambda _: 0x8000 if pressed else 0
            self.view.wake.clear()
            keyboard = asyncio.create_task(voice.controls.keyboard(self.view))
            try:
                await self.until(lambda: self.view.picture and self.view.picture["stage"] == "ready")
                self.incoming.put_nowait(("thread/realtime/transcript/delta", {"role": "user", "delta": "late"}))
                await asyncio.sleep(.35)
                self.assertFalse(self.view.wake.is_set())
                self.assertFalse(self.view.mic_open)
                self.assertFalse(self.view.draft)
                self.assertFalse(self.server.sent)
                self.bridge.send_now(self.view.call_id, self.view.draft_id)
                await self.until(lambda: len(self.server.sent) == 1)
                self.assertNotIn("message", self.server.sent[0])
                self.assertTrue(self.view.mic_open)

                pressed = queued = True
                await self.until(lambda: self.view.picture is not None)
                self.assertFalse(self.view.mic_open)
                await self.until(lambda: self.view.held and self.view.mic_open)
                await self.say("This one")
                pressed = False
                await self.until(lambda: not self.view.held)
                self.assertFalse(self.view.mic_open)
                self.assertEqual(self.view.deadline, 0)
                self.assertEqual(len(self.server.sent), 1)
                self.bridge.send_now(self.view.call_id, self.view.draft_id, "This one")
                await self.until(lambda: len(self.server.sent) == 2)
                self.assertEqual(self.server.sent[1]["message"], voice.AGENT_NOTE + "This one")
                self.assertEqual([x.get("image") for x in self.server.sent], [b"marked", b"marked"])

                self.view.toggle_mute()
                self.view.wake.clear()
                pressed = queued = True
                await self.until(lambda: self.view.picture and self.view.picture["stage"] == "ready")
                await asyncio.sleep(.35)
                self.assertFalse(self.view.wake.is_set())
                self.assertFalse(self.view.mic_open)
                self.session.submit(self.view.draft_id, manual=True)
                self.assertIsNotNone(self.view.picture)
                pressed = False
                await self.until(lambda: not self.session.pointing)
                self.bridge.send_now(self.view.call_id, self.view.draft_id)
                await self.until(lambda: len(self.server.sent) == 3)
                self.assertNotIn("message", self.server.sent[2])
                self.assertFalse(self.view.mic_open)
            finally:
                keyboard.cancel()
                await asyncio.gather(keyboard, return_exceptions=True)

    async def test_point_with_push_to_talk_is_a_manual_draft_even_on_capture_failure(self):
        self.calls.change("ptt", "on")
        await self.connect()
        window = window_capture.Window(10, 20, "Sample", (-520, 20, 0, 340))
        with patch("window_capture.pointed_window", return_value=(window, (-140, 230))), patch(
                "window_capture.capture", side_effect=[window_capture.CaptureError("Closed"), b"marked"]) as capture:
            for stage in ("error", "ready"):
                self.assertTrue(self.session.begin_picture(self.view.draft_id, point=True))
                self.session.talk_at_point()
                self.assertTrue(self.view.mic_open)
                await self.say("This one")
                await self.until(lambda: self.view.picture["stage"] == stage)
                self.assertEqual(capture.call_args.args[:2], (window, (-140, 230)))
                self.session.release_point()
                self.assertFalse(self.view.mic_open)
                await asyncio.sleep(.65)
                self.assertFalse(self.server.sent)
                self.bridge.send_now(self.view.call_id, self.view.draft_id, "This one")
                if stage == "error":
                    self.bridge.cancel_draft(self.view.call_id, self.view.draft_id)
                    await self.until(lambda: self.view.picture is None)
            await self.until(lambda: self.view.delivery == "Received by T3")
            self.assertEqual([x.get("image") for x in self.server.sent], [b"marked"])

    async def test_mute_during_capture_drops_late_image_and_text(self):
        await self.connect()
        started, release = threading.Event(), threading.Event()

        def delayed(*args):
            started.set()
            release.wait(2)
            return b"too late"

        window = window_capture.Window(10, 20, "Sample", (0, 0, 400, 300))
        with patch("window_capture.pointed_window", return_value=(window, (10, 20))), patch(
                "window_capture.capture", delayed):
            self.session.begin_picture(self.view.draft_id, point=True)
            await self.until(started.is_set)
            self.session.talk_at_point()
            await self.say("Never send")
            draft = self.view.draft_id
            self.view.toggle_mute()
            release.set()
            await asyncio.sleep(.05)
            self.assertFalse(self.view.held)
            self.assertIsNone(self.view.picture)
            self.assertFalse(self.view.draft)
            self.assertEqual(self.bridge.picture_preview(self.view.call_id, draft), "")
            self.assertFalse(self.server.sent)

    async def test_point_review_pauses_a_hands_free_mic_and_honors_idle_hangup(self):
        await self.connect()
        window = window_capture.Window(10, 20, "Sample", (0, 0, 400, 300))
        with patch("window_capture.pointed_window", return_value=(window, (10, 20))), patch(
                "window_capture.capture", return_value=b"image"):
            for attempt in range(2):
                self.assertTrue(self.view.mic_open)
                self.session.begin_picture(self.view.draft_id, point=True)
                self.session.talk_at_point()
                await self.say("Keep private")
                self.session.release_point()
                await self.until(lambda: self.view.picture["stage"] == "ready")
                self.assertFalse(self.view.mic_open)
                if attempt == 0:
                    self.session.discard()
        self.view.settings["idle"] = .001
        with self.assertRaisesRegex(RuntimeError, "Hung up"):
            await asyncio.wait_for(self.calls.active, 2)
        self.assertIsNone(self.view.picture)
        self.assertFalse(self.server.sent)

    async def test_hangup_stops_waiting_for_t3_and_never_plays_a_late_answer(self):
        await self.connect()
        await self.say("Test message")
        self.bridge.send_now(self.view.call_id, self.view.draft_id)
        await self.until(lambda: self.view.delivery == "Received by T3")
        await self.calls.hang_up()
        self.server.add("Late answer")
        self.server.status("completed")
        self.assertEqual(self.view.state, "ended")
        self.codex.rpc.assert_not_awaited()
        self.assertFalse((self.folder / "voice.log").exists())

    async def test_a_handoff_during_a_pause_does_not_split_the_sentence(self):
        await self.connect()
        self.incoming.put_nowait(("thread/realtime/transcript/delta", {"role": "assistant", "delta": "Earlier reply"}))
        await self.say("Look at my")
        self.incoming.put_nowait(("thread/realtime/itemAdded", {"item": {"type": "handoff_request"}}))
        await asyncio.sleep(.2)
        self.calls.change("debug_log", "on")
        self.incoming.put_nowait(("thread/realtime/transcript/done", {"role": "assistant", "text": "Earlier reply."}))
        await self.say(" voice app.")
        self.incoming.put_nowait(("thread/realtime/itemAdded", {"item": {"type": "handoff_request"}}))
        self.incoming.put_nowait(("thread/realtime/transcript/done", {"role": "assistant", "text": "New reply."}))
        await self.until(lambda: self.view.delivery == "Received by T3")
        self.assertEqual([x["message"] for x in self.server.sent], [voice.AGENT_NOTE + "Look at my voice app."])
        logged = (self.folder / "voice.log").read_text(encoding="utf-8")
        self.assertNotIn("Look at my", logged)
        self.assertNotIn("Earlier reply", logged)
        self.assertNotIn("New reply.", logged)
        self.assertIn('"event": "voice said"', logged)

    async def test_resuming_speech_buys_time_for_a_delayed_transcript(self):
        await self.connect()
        await self.say("Doe dat")
        await asyncio.sleep(.31)
        self.bridge.speech_started(self.view.call_id)
        await asyncio.sleep(.32)
        self.assertFalse(self.server.sent)
        await self.say(" toch niet.")
        await self.until(lambda: self.view.delivery == "Received by T3")
        self.assertEqual([x["message"] for x in self.server.sent], [voice.AGENT_NOTE + "Doe dat toch niet."])

    async def test_idle_limit_tracks_the_last_dictated_word(self):
        self.view.settings["idle"] = .6 / 60
        await self.connect()
        await self.say("Keep")
        await asyncio.sleep(.2)
        await self.say(" going")
        await self.until(lambda: self.server.sent)
        self.assertEqual([e["message"] for e in self.server.sent], [voice.AGENT_NOTE + "Keep going"])

    async def start_with_delayed_progress(self):
        await self.connect()
        reading, release = threading.Event(), threading.Event()

        def delayed(path, tool, args, **kwargs):
            if tool == "t3_thread_read" and args.get("itemId") == "0":
                reading.set()
                release.wait(5)
            return self.server.mcp(path, tool, args, **kwargs)

        self.session.thread.mcp = delayed
        self.addCleanup(release.set)
        await self.say("Start")
        self.session.submit(self.view.draft_id)
        await self.until(lambda: self.view.delivery == "Received by T3")
        self.server.add("Delayed progress")
        await self.until(reading.is_set)

    async def test_slow_progress_never_holds_up_steering_or_replays_stale_text(self):
        await self.start_with_delayed_progress()
        await self.say("And this")
        self.session.submit(self.view.draft_id)
        await self.until(lambda: len(self.server.sent) == 2)
        self.assertEqual(self.server.sent[-1]["message"], voice.AGENT_NOTE + "And this")
        self.server.add("And this", kind="user_message")
        self.server.items[-1]["messageId"] = "m"
        self.server.add("Done")
        self.server.status("completed")
        await self.until(lambda: self.codex.rpc.await_count)
        self.codex.rpc.assert_awaited_once_with("thread/realtime/appendSpeech", {"threadId": "voice", "text": "Done"})

    async def test_final_reply_overtakes_unavailable_progress(self):
        await self.start_with_delayed_progress()
        self.server.add("Final answer")
        self.server.status("completed")
        await self.until(lambda: self.codex.rpc.await_count)
        self.codex.rpc.assert_awaited_once_with("thread/realtime/appendSpeech",
                                                {"threadId": "voice", "text": "Final answer"})

    async def test_switch_drops_a_draft_before_the_next_inbox_poll(self):
        await self.connect()
        self.calls.inbox = self.folder / "thread.json"
        self.calls.current = {"thread": "a", "cli": "t3"}
        await self.say("Old draft")
        window = window_capture.Window(10, 20, "Sample", (0, 0, 400, 300))
        with patch("window_capture.choices", return_value=[window]), patch("window_capture.capture", return_value=b"old"):
            self.session.begin_picture(self.view.draft_id)
            self.session.select_window(self.view.draft_id, 0)
            await self.until(lambda: self.view.picture["stage"] == "ready")
        old = self.view.draft_id
        self.calls.switch_thread("other")
        self.assertIsNone(self.view.picture)
        self.assertEqual(self.bridge.picture_preview(self.view.call_id, old), "")
        self.bridge.send_now(self.view.call_id, old)
        self.assertFalse(self.view.draft)
        self.assertFalse(self.view.mic_open)
        await asyncio.sleep(.55)
        self.assertFalse(self.server.sent)

    async def test_muting_or_cancelling_a_draft_ignores_late_text_and_old_clicks(self):
        await self.connect()
        for mute in (False, True):
            self.bridge.speech_started(self.view.call_id)
            await self.say("Keep private")
            draft = self.view.draft_id
            if mute:
                self.bridge.toggle_mute()
            else:
                self.bridge.cancel_draft(self.view.call_id, draft)
            await self.until(lambda: not self.view.draft)
            if mute:
                self.bridge.toggle_mute()
            self.incoming.put_nowait(("thread/realtime/transcript/delta", {"role": "user", "delta": "late"}))
            await asyncio.sleep(.03)
            self.assertFalse(self.view.draft)
        self.bridge.speech_started(self.view.call_id)
        await self.say("Send once")
        self.bridge.send_now(self.view.call_id, draft)
        self.bridge.cancel_draft("previous-call", self.view.draft_id)
        await asyncio.sleep(.03)
        self.assertEqual(self.view.draft, "Send once")
        self.bridge.send_now(self.view.call_id, self.view.draft_id)
        self.bridge.send_now(self.view.call_id, self.view.draft_id)
        await asyncio.sleep(.6)
        self.assertEqual([x["message"] for x in self.server.sent], [voice.AGENT_NOTE + "Send once"])

    async def test_push_to_talk_keeps_the_draft_until_release(self):
        self.calls.change("ptt", "on")
        await self.connect()
        self.assertFalse(self.view.mic_open)
        self.bridge.hold(self.view.call_id, True, 1)
        await self.until(lambda: self.view.mic_open)
        await self.say("Ja")
        await asyncio.sleep(.6)
        self.assertFalse(self.server.sent)
        self.bridge.hold(self.view.call_id, False, 2)
        await self.until(lambda: not self.view.mic_open)
        await self.say(", graag.")
        await self.until(lambda: self.server.sent)
        self.assertEqual(self.server.sent[0]["message"], voice.AGENT_NOTE + "Ja, graag.")

    async def test_sleep_waits_for_release_and_a_delayed_transcript_with_or_without_a_picture(self):
        self.calls.change("sleep", "on")
        self.calls.change("ptt", "on")
        await self.connect()
        audio = self.session.audio
        self.codex.stop_realtime = AsyncMock()
        for pointed in (False, True):
            with self.subTest(pointed=pointed):
                self.view.settings["ptt"] = "off" if pointed else "on"
                self.view.picture = {"stage": "ready", "pointed": True} if pointed else None
                self.view.draft = "Look here" if pointed else ""
                self.view.hold(True)
                self.assertTrue(self.view.held)
                audio.touch(voice.SLEEP_AFTER if pointed else voice.RECHECK_AFTER)
                audio.heard -= audio.quiet + 1
                sleeper = asyncio.create_task(audio.run())
                try:
                    await self.until(lambda: self.view.asleep or not self.view.wake.is_set())
                    self.assertFalse(self.view.asleep)
                    self.view.hold(False)
                    self.view.wake.set()
                    await self.until(lambda: self.view.asleep or not self.view.wake.is_set())
                    self.assertFalse(self.view.asleep)
                    self.codex.stop_realtime.assert_not_awaited()
                    await self.say(" Last words.")
                    self.assertFalse(self.server.sent)
                    self.session.clear()
                finally:
                    await voice.cancel_tasks(sleeper)
        self.view.toggle_mute()
        sleeper = asyncio.create_task(audio.run())
        try:
            await self.until(lambda: self.view.asleep)
            self.codex.stop_realtime.assert_awaited_once_with("voice")
        finally:
            await voice.cancel_tasks(sleeper)

    async def test_failed_or_interrupted_playback_wake_drops_the_old_peer_before_replay(self):
        await self.connect()
        audio = self.session.audio
        audio.awake, self.view.asleep = False, True
        self.codex.stop_realtime = AsyncMock()
        self.session.last_reply = "Answer"
        starts = asyncio.Queue()
        attempts = 0

        async def rpc(method, params):
            nonlocal attempts
            if method == "thread/realtime/start":
                attempts += 1
                if attempts == 1:
                    raise RuntimeError("Failed to start")
                if attempts == 2:
                    starts.put_nowait(True)
                    await asyncio.Future()
                self.incoming.put_nowait(("thread/realtime/sdp", {"sdp": "answer"}))

        async def js(code):
            if code == "connect()":
                return "offer"
            if code.startswith("accept(") and attempts == 3:
                raise TimeoutError

        self.codex.rpc.side_effect = rpc
        self.view.js.side_effect = js
        self.session.replay()
        await self.until(lambda: "No audio" in self.view.note)
        self.session.replay()
        await asyncio.wait_for(starts.get(), 1)
        self.session.stop()
        self.session.replay()
        await self.until(lambda: self.session.speech is None)
        # Both the interrupted start request and the unanswered accept may own a remote session.
        self.assertEqual(self.codex.stop_realtime.await_count, 2)
        self.session.replay()
        await self.until(lambda: any(c.args[0] == "thread/realtime/appendSpeech"
                                     for c in self.codex.rpc.await_args_list))
        connections = [c.args[0] for c in self.view.js.await_args_list
                       if c.args[0].startswith(("connect(", "rest(", "accept("))]
        self.assertEqual(connections, ["connect()", "rest()", "connect()", "rest()",
                                       "connect()", 'accept("answer")', "rest()", "connect()", 'accept("answer")'])
        self.assertFalse(self.view.asleep)
        self.assertFalse(self.server.sent)

    async def test_unconfirmed_wake_cleanup_blocks_replay_and_ends_the_audio_worker(self):
        await self.connect()
        audio = self.session.audio
        audio.awake, self.view.asleep = False, True
        self.codex.rpc.side_effect = RuntimeError("Start failed")

        async def js(code):
            if code == "rest()":
                raise TimeoutError
            return "offer"

        self.view.js.side_effect = js
        self.session.last_reply = "Answer"
        self.session.replay()
        await self.until(lambda: "No audio" in self.view.note)
        with self.assertRaises(voice.VoiceError):
            await audio.say("Try again")
        with self.assertRaises(voice.VoiceError):
            await asyncio.wait_for(audio.run(), 1)
        self.assertEqual(self.codex.rpc.await_count, 1)

    async def test_out_of_order_press_never_reopens_a_released_microphone(self):
        self.calls.change("ptt", "on")
        await self.connect()
        self.bridge.hold(self.view.call_id, False, 2)
        self.bridge.hold(self.view.call_id, True, 1)
        await asyncio.sleep(.05)
        self.assertFalse(self.view.mic_open)

    async def test_hotkey_conflict_and_focus_loss_close_the_talk_gate(self):
        self.calls.change("ptt", "on")
        self.calls.change("shortcut", "on")
        await self.connect()
        key = voice.controls.KEYS["ptt"]
        windows = self.enterContext(patch("voice.controls.user32"))
        windows.RegisterHotKey.side_effect = lambda _, name, *args: name == key
        windows.GetForegroundWindow.return_value = 10
        windows.GetAsyncKeyState.return_value = 0x8000
        keys = [key]

        def peek(message, *args):
            if not keys:
                return False
            message._obj.wParam = keys.pop()
            return True

        windows.PeekMessageW.side_effect = peek
        handler = asyncio.create_task(voice.controls.keyboard(self.view))
        try:
            await self.until(lambda: self.view.mic_open)
            self.assertIn("Ctrl+Alt+V unavailable", self.view.hotkey_error)
            windows.GetForegroundWindow.return_value = 11
            await self.until(lambda: not self.view.mic_open)
            self.assertFalse(self.server.sent)
        finally:
            self.view.closed.set()
            await asyncio.wait_for(handler, 1)
        windows.UnregisterHotKey.assert_called_once_with(None, key)

    async def test_an_explicitly_unselected_or_missing_account_stays_unselected(self):
        folder = self.calls.accounts / "Other"
        folder.mkdir()
        (folder / "auth.json").write_text("{}")
        for saved in ("", "Removed"):
            self.calls.selected.write_text(saved)
            view = voice.View(asyncio.get_running_loop())
            voice.Calls(view, self.folder)
            self.assertEqual(view.account, "")

    async def test_question_and_permission_during_a_call(self):
        await self.connect()
        await self.say("Start")
        self.bridge.send_now(self.view.call_id, self.view.draft_id)
        await self.until(lambda: self.server.sent)
        self.server.ask()
        await self.until(lambda: self.view.question)
        self.assertTrue(self.view.live)
        self.bridge.answer_question(self.view.call_id, "stale", "Groen")
        self.bridge.answer_question(self.view.call_id, "which", "Blauw")
        await self.until(lambda: self.server.answers)
        self.assertEqual(self.server.answers[0]["answers"], {"color": "blue"})
        self.server.details.update(pendingRequestCount=1, pendingQuestionRequestIds=[])
        await self.until(lambda: self.view.blocked)
        self.assertFalse(self.view.mic_open)
        self.incoming.put_nowait(("thread/realtime/transcript/delta", {"role": "user", "delta": "Yes"}))
        await asyncio.sleep(.07)
        self.assertFalse(self.view.draft)
        self.assertEqual(len(self.server.sent), 1)
        self.server.resume()
        await self.until(lambda: self.view.mic_open)
        self.assertTrue(self.view.live)

    async def test_progress_is_quiet_and_replay_does_not_repeat_the_task(self):
        await self.connect()
        self.calls.change("debug_log", "on")
        await self.say("A question")
        self.bridge.send_now(self.view.call_id, self.view.draft_id)
        await self.until(lambda: self.server.sent)
        self.server.add("Looking at the code first.")
        self.server.add("Checking the tests next.")
        await self.until(lambda: self.codex.rpc.await_count == 2)
        self.server.add("Done. " + "Another line. " * 390 + "Warning: Do not deploy. Continue?")
        self.server.status("completed")
        await self.until(lambda: self.codex.rpc.await_count == 3)
        self.assertEqual(self.view.state, "listening")  # No audio yet.
        self.bridge.playback(self.view.call_id, True)
        await self.until(lambda: self.view.state == "speaking")
        self.assertTrue(self.view.summary)
        self.bridge.stop_speaking(self.view.call_id)
        await self.until(lambda: self.view.state == "listening")
        self.bridge.replay(self.view.call_id)
        await self.until(lambda: self.codex.rpc.await_count == 4)
        progress, another, response, replay = self.codex.rpc.await_args_list
        self.assertEqual(progress.args[0], "thread/realtime/appendText")
        self.assertEqual(progress.args[1]["role"], "developer")
        self.assertIn("Looking at the code", progress.args[1]["text"])
        self.assertEqual(another.args[0], "thread/realtime/appendText")
        self.assertIn("Checking the tests", another.args[1]["text"])
        self.assertEqual(response.args[0], "thread/realtime/appendSpeech")
        self.assertEqual(replay, response)
        self.assertIn("Warning:", response.args[1]["text"])
        self.assertIn("Continue?", response.args[1]["text"])
        self.assertEqual(len(self.server.sent), 1)
        logged = (self.folder / "voice.log").read_text(encoding="utf-8")
        self.assertIn('"event": "sent"', logged)
        for text in ("A question", "Looking at the code", "Warning:", "Continue?"):
            self.assertNotIn(text, logged)

    async def test_silent_account_reports_no_audio_and_replay_never_resends(self):
        self.enterContext(patch("conversation.PLAYBACK_TIMEOUT", .04))
        await self.connect()
        self.view.account_voice = "maple"
        await self.say("Lees het getal zeven voor")
        self.bridge.send_now(self.view.call_id, self.view.draft_id)
        await self.until(lambda: self.server.sent)
        self.server.add("Zeven")
        self.server.status("completed")
        await self.until(lambda: "No audio" in self.view.note)
        self.assertEqual(self.view.state, "listening")
        self.assertTrue(self.view.can_replay)
        self.bridge.replay(self.view.call_id)
        await self.until(lambda: self.codex.rpc.await_count == 2)
        self.bridge.playback(self.view.call_id, True)
        await self.until(lambda: self.view.state == "speaking")
        self.assertEqual(len(self.server.sent), 1)
        self.assertNotIn("voice", self.codex.rpc.await_args.args[1])

    def simulate_api(self):
        self.view.set("ended")
        self.enterContext(patch("voice.controls.api_key", side_effect=lambda check_only=False:
                                True if check_only else "sk-synthetic-only"))
        self.calls.change("provider", "api")
        self.view.ready = True
        self.enterContext(patch("voice.show_thread", return_value={"thread": self.server.details}))
        self.enterContext(patch("voice.open_codex", side_effect=AssertionError("Unexpected account switch")))
        (self.folder / "t3-link.json").write_text('{"expires": 5000000000}')
        self.post = self.enterContext(patch("live._post", return_value={
            "session": {"id": "test"}, "transport": {"type": "webrtc", "sdp": "answer"}}))
        self.js_calls = []
        self.bridge = popup.Api(self.view, self.calls)

        async def js(code):
            self.js_calls.append(code)
            self.assertNotIn("sk-synthetic", code)
            if code.startswith("start("):
                return {"device": "Test microphone", "mics": ["Test microphone"]}
            if code.startswith("connect("):
                return "offer"
            if code.startswith("accept("):
                self.emit("session.started")
            if code.startswith("sendLive("):
                event = json.loads(code[code.index("{"):-1])
                if event["type"] == "session.close":
                    self.emit("session.closed", usage={"seconds": 15})
                if event["type"] == "session.commentary.append":
                    self.bridge.playback(self.view.call_id, True)
                    self.bridge.playback(self.view.call_id, False)
        self.view.js = js
        self.addAsyncCleanup(self.calls.hang_up)

    def emit(self, event_type, **kwargs):
        self.bridge.live_event(self.view.api.token, {"type": event_type, **kwargs})

    async def test_server_closure_keeps_final_usage_and_expiry_reason_without_another_hangup(self):
        self.simulate_api()
        await self.calls.call_back()
        await self.until(lambda: self.view.state == "listening")
        self.emit("session.closed", reason="expired", usage={"seconds": 120})
        self.emit("local.disconnected")
        await asyncio.wait_for(self.calls.active, 2)
        self.assertIn("expired", self.view.note)
        self.assertNotIn("unconfirmed", self.view.note)
        self.assertEqual(self.view.spending.snapshot(self.view.settings)["month"], .10)
        self.post.assert_called_once()

    async def test_paid_sample_surfaces_provider_failure_during_playback(self):
        self.simulate_api()
        sample = asyncio.create_task(self.calls.preview("api", "marin"))
        await self.until(lambda: "resumeOutput()" in self.js_calls)
        self.bridge.playback(self.view.call_id, True)
        await self.until(lambda: self.view.sample_started)
        self.emit("error", error={"code": "credit_balance_exhausted"})
        self.emit("local.disconnected")
        await asyncio.wait_for(sample, 1)
        self.assertIn("credits", self.view.voice_note)
        self.assertFalse(self.view.previewing)
        self.assertFalse(self.server.sent)
        self.assertEqual(self.post.call_count, 2)  # Create once, then hang up the unconfirmed session.

    async def test_api_call_and_sample_do_not_wait_for_channel_open_after_disconnection(self):
        self.simulate_api()
        js = self.view.js

        async def disconnected(code):
            if code.startswith("accept("):
                self.emit("local.disconnected")
                await asyncio.Future()
            return await js(code)

        self.view.js = disconnected
        await asyncio.wait_for(self.calls.preview("api", "marin"), 1)
        self.assertIn("disconnected", self.view.voice_note)
        self.assertFalse(self.view.previewing)
        self.assertIsNone(self.view.api)
        await self.calls.call_back()
        await asyncio.wait_for(self.calls.active, 1)
        self.assertIn("GPT-Live disconnected", self.view.note)
        self.assertIsNone(self.view.api)
        self.assertEqual(self.view.state, "ended")

    async def test_stopped_paid_sample_reports_unconfirmed_usage(self):
        self.simulate_api()
        js = self.view.js

        async def unconfirmed(code):
            if code.startswith("sendLive(") and '"session.close"' in code:
                self.emit("local.disconnected")
                return
            return await js(code)

        self.view.js = unconfirmed
        sample = asyncio.create_task(self.calls.preview("api", "marin"))
        await self.until(lambda: "resumeOutput()" in self.js_calls)
        self.bridge.stop_preview()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(sample, 1)
        self.assertIn("Final usage unconfirmed", self.view.voice_note)
        self.assertFalse(self.view.previewing)
        self.assertIsNone(self.view.api)

    async def test_changing_provider_waits_for_final_usage_and_keeps_unconfirmed_warning(self):
        await self.check_provider_during_close(switch=False)

    async def test_thread_switch_blocks_provider_change_from_selection_through_cleanup(self):
        await self.check_provider_during_close(switch=True)

    async def check_provider_during_close(self, *, switch):
        self.simulate_api()
        closing, release = asyncio.Event(), asyncio.Event()
        js = self.view.js

        async def pause_close(code):
            if code.startswith("sendLive(") and '"session.close"' in code:
                closing.set()
                await release.wait()
                self.emit("local.disconnected")
                return
            return await js(code)

        self.view.js = pause_close
        await self.calls.call_back()
        await self.until(lambda: self.view.state == "listening")
        if switch:
            self.calls.inbox = self.folder / "thread.json"
            self.calls.switch_thread("other")
            self.calls.change("provider", "chatgpt")
            self.assertEqual(self.view.provider, "api")
            self.assertTrue(self.view.closing)
            await self.calls.test_microphone(self.view.call_id, 1)
            self.assertFalse(any(code.startswith("openTest(") for code in self.js_calls))
            await asyncio.wait_for(self.calls.preview("api", "marin"), 1)
            self.post.assert_called_once()
            self.calls.current = self.calls.next_launch()
            self.assertEqual(self.calls.current["thread"], "other")
            self.calls.dial = Mock()  # Stop before opening a second paid session.
            stop = asyncio.create_task(self.calls.call_back(announce=True))
        else:
            stop = asyncio.create_task(self.calls.hang_up())
        try:
            await asyncio.wait_for(closing.wait(), 1)
            self.assertEqual(self.view.state, "ended")
            self.assertTrue(self.view.closing)
            self.calls.change("provider", "chatgpt")
            self.assertEqual(self.view.provider, "api")
            self.assertEqual(json.loads(self.calls.settings.read_text())["provider"], "api")
        finally:
            release.set()
            await stop
        self.assertFalse(self.view.closing)
        self.assertIn("Final usage unconfirmed", self.view.note)
        self.calls.change("provider", "chatgpt")
        self.assertEqual(self.view.provider, "chatgpt")
        self.assertIn("Final usage unconfirmed", self.view.note)

    async def test_api_round_trip_standby_and_budget_without_codex(self):
        self.simulate_api()
        self.calls.change("standby", "on")
        await self.calls.call_back()
        await self.until(lambda: self.view.state == "listening")
        self.assertEqual(self.view.project, "Demo")
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(self.post.call_args.args[2]["session"]["model"], "gpt-live-1.2")
        self.assertEqual(self.post.call_args.args[2]["session"]["wake_policy"], {"type": "speech"})
        self.emit("session.resumed")
        self.emit("session.input_transcript.delta", delta="Controleer het voorbeeld.")
        self.emit("session.delegation.created", delegation={"id": "one", "target": "client"})
        await self.until(lambda: self.view.draft)
        self.bridge.send_now(self.view.call_id, self.view.draft_id)
        await self.until(lambda: self.view.delivery == "Received by T3")
        self.emit("session.paused")
        await self.until(lambda: self.view.asleep)
        self.server.add("Het voorbeeld klopt.")
        self.server.status("completed")
        await self.until(lambda: self.view.can_replay and "wake" in self.view.note)
        self.assertFalse(any("session.commentary.append" in s for s in self.js_calls))
        self.bridge.replay(self.view.call_id)
        await self.until(lambda: "Say a word" in self.view.note)
        self.bridge.speech_started(self.view.call_id)
        self.emit("session.resumed")
        self.emit("session.input_transcript.delta", delta="Hallo.")
        await self.until(lambda: not self.view.asleep)
        await self.until(lambda: any("Het voorbeeld klopt." in s for s in self.js_calls))
        self.assertFalse(self.view.draft)
        self.assertEqual(len(self.server.sent), 1)
        self.emit("session.usage.updated", usage={"seconds": 60})
        await self.until(lambda: self.view.spending.snapshot(self.view.settings)["call"] > .045)
        self.calls.change("budget", 0)
        await asyncio.wait_for(self.calls.active, 2)
        self.assertEqual(self.view.state, "ended")
        self.assertIn("budget", self.view.note)
        self.assertLess(self.js_calls.index("stopCapture()"), self.js_calls.index("hangUp()"))
        self.assertTrue(any("session.close" in line for line in self.js_calls))
        self.assertEqual(self.post.call_count, 1)
        self.assertFalse((self.folder / "voice.log").exists())
        self.assertNotIn("sk-synthetic", self.calls.settings.read_text())
        self.calls.change("provider", "chatgpt")
        self.assertEqual(self.view.provider, "chatgpt")
        home = self.calls.accounts / "Home"
        home.mkdir()
        (home / "auth.json").write_text("{}")
        self.calls.save_account("Home")
        with patch("voice.talk", side_effect=voice_cli.CodexBusy("Try again later")) as talk:
            await self.calls.run(self.calls.current)
        talk.assert_awaited_once()
        self.assertEqual(self.post.call_count, 1)

    async def test_api_never_records_or_bills_a_thread_above_the_link_mode(self):
        self.simulate_api()
        self.server.details["runtimeMode"] = "full-access"
        await self.calls.run(self.calls.current)
        self.assertIn("access mode", self.view.note)
        self.assertFalse(self.view.opening_mic)
        self.assertFalse(self.js_calls)
        self.post.assert_not_called()
        self.assertEqual(self.view.spending.total, 0)

    async def test_api_unavailable_microphone_offers_replacements_before_a_paid_attempt(self):
        self.simulate_api()
        self.calls.change("mic", "Missing")
        opened = []

        async def js(code):
            if code.startswith("start("):
                opened.append(self.view.opening_mic)
                return {"device": None, "mics": ["Desk", "Headset", "Headset", ""]}
            self.assertFalse(self.view.opening_mic)

        self.view.js = js
        await self.calls.run(self.calls.current)
        self.assertEqual(opened, [True])
        self.assertIn("microphone", self.view.note)
        self.assertEqual(self.view.mics, [{"id": "Desk", "label": "Desk"}])
        self.assertFalse(self.view.opening_mic)
        self.assertEqual(self.view.spending.total, 0)
        self.post.assert_not_called()

    async def test_api_debug_log_excludes_speech_replies_and_provider_payloads(self):
        self.simulate_api()
        self.calls.change("debug_log", "on")
        await self.calls.call_back()
        await self.until(lambda: self.view.state == "listening")
        self.emit("session.input_transcript.delta", delta="Private speech")
        await self.until(lambda: self.view.draft)
        self.bridge.send_now(self.view.call_id, self.view.draft_id)
        await self.until(lambda: self.view.delivery == "Received by T3")
        self.emit("session.output_transcript.delta", delta="Private reply")
        self.emit("error", error={"code": "invalid_api_key", "message": "Private provider detail"})
        await asyncio.wait_for(self.calls.active, 2)
        diagnostics = (self.folder / "voice.log").read_text(encoding="utf-8") + self.view.note
        self.assertIn("call ended", diagnostics)
        self.assertIn("rejected", self.view.note)
        for value in ("Private speech", "Private reply", "Private provider detail", "sk-synthetic", "Bearer"):
            self.assertNotIn(value, diagnostics)

    async def test_api_preview_never_captures_or_sends_speech(self):
        self.simulate_api()
        sample = asyncio.create_task(self.calls.preview("api", "marin"))
        await self.until(lambda: "resumeOutput()" in self.js_calls)
        self.bridge.playback(self.view.call_id, True)
        self.bridge.playback(self.view.call_id, False)
        await asyncio.wait_for(sample, 3)
        config = self.post.call_args.args[2]["session"]
        self.assertNotIn("wake_policy", config)
        self.assertEqual(config["input"][0]["role"], "developer")
        self.assertIn("immediately", config["input"][0]["content"][0]["text"])
        self.assertFalse(any("session.commentary.append" in s for s in self.js_calls))
        self.assertTrue("startSample()" in self.js_calls)
        self.assertFalse(any(code.startswith("start(") for code in self.js_calls))
        self.assertFalse(self.server.sent)
        self.assertFalse(self.view.previewing)
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(self.view.spending.snapshot(self.view.settings)["month"], .0125)
        self.calls.change("budget", 0)
        await self.calls.preview("api", "marin")
        self.assertEqual(self.post.call_count, 1)
        self.assertIn("budget", self.view.voice_note)

    async def test_stopping_a_paid_sample_twice_still_closes_and_meters_once(self):
        self.simulate_api()
        stopping = asyncio.Event()
        release = asyncio.Event()
        bridge = self.view.js

        async def pause_stop(code):
            if code == "stopCapture()":
                stopping.set()
                await release.wait()
            return await bridge(code)

        self.view.js = pause_stop
        sample = asyncio.create_task(self.calls.preview("api", "marin"))
        await self.until(lambda: "resumeOutput()" in self.js_calls)
        self.bridge.stop_preview()
        await asyncio.wait_for(stopping.wait(), 1)
        self.bridge.stop_preview()
        await asyncio.sleep(.01)
        release.set()
        await asyncio.gather(sample, return_exceptions=True)
        self.assertEqual(sum("session.close" in s for s in self.js_calls), 1)
        self.assertFalse(self.view.voice_note)
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(self.view.spending.snapshot(self.view.settings)["month"], .0125)
        self.assertIsNone(self.view.api)

    async def test_unwritable_usage_file_prevents_even_the_first_paid_request(self):
        self.simulate_api()
        with patch.object(Path, "replace", side_effect=PermissionError):
            await self.calls.preview("api", "marin")
        self.assertIn("save local API usage", self.view.voice_note)
        self.assertEqual(self.view.spending.snapshot(self.view.settings)["month"], 0)
        self.post.assert_not_called()

    async def test_silent_paid_sample_closes_warns_and_does_not_retry(self):
        self.simulate_api()
        with patch("voice.SAMPLE_TIMEOUT", .09):
            await self.calls.preview("api", "marin")
        self.assertIn("charges may apply", self.view.voice_note)
        self.assertEqual(self.post.call_count, 1)
        self.assertTrue(any("session.close" in line for line in self.js_calls))
        self.assertFalse(self.view.previewing)

    async def test_confirmed_api_rejection_releases_local_budget_without_retry(self):
        self.simulate_api()
        from live import _Rejected
        self.post.side_effect = _Rejected("OpenAI rejected the API key. Replace it in Settings.")
        await self.calls.preview("api", "marin")
        self.assertIn("rejected", self.view.voice_note)
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(self.view.spending.snapshot(self.view.settings)["month"], 0)
        self.assertFalse(self.view.usage_note)

    async def test_voice_selection_is_scoped_and_never_uses_an_old_override(self):
        self.calls.settings.write_text('{"voice":"ember"}')
        view = voice.View(asyncio.get_running_loop())
        calls = voice.Calls(view, self.folder)
        self.assertNotIn("voice", view.settings)
        self.assertEqual(view.provider, "chatgpt")
        calls.save_account("Home")
        view.codex = Mock(rpc=AsyncMock(side_effect=[
            {"selected": "maple", "voices": [{"voice": "maple", "name": "Maple"},
                                              {"voice": "breeze", "name": "Breeze"}]},
            {}, {"selected": "breeze", "voices": [{"voice": "breeze", "name": "Breeze"}]}]))
        await calls.voices("Home")
        self.assertEqual(view.account_voice, "maple")
        await calls.voices("Other", "breeze")
        await calls.voices("Home", "unknown")
        self.assertEqual(view.codex.rpc.await_count, 1)
        await calls.voices("Home", "breeze")
        self.assertEqual(view.account_voice, "breeze")
        self.assertEqual(view.codex.rpc.await_args_list[1].args, ("account/voiceSettings/write", {"voice": "breeze"}))
        calls.change("api_voice", "coral")
        self.assertEqual(view.account_voice, "breeze")
        self.assertEqual(view.codex.rpc.await_count, 3)

    async def test_account_sample_keeps_its_selection_and_never_changes_the_account(self):
        self.view.set("ended")
        previous = self.view.call_id
        self.view.account_voice = "maple"
        self.view.samples = {"ember": "https://cdn.openai.com/example.mp3"}
        self.view.js = AsyncMock()
        with patch("voice.sample_audio", return_value="data:audio/mpeg;base64,QQ=="):
            await self.calls.preview("chatgpt", "ember")
        self.assertEqual(self.view.call_id, previous)
        self.assertEqual(self.view.account_voice, "maple")
        self.view.js.assert_awaited_once_with('playSample("data:audio/mpeg;base64,QQ==")')

    async def test_pending_question_does_not_keep_an_unattended_call_open_forever(self):
        self.server.ask()
        self.view.settings["idle"] = .002
        await self.connect()
        await self.until(lambda: self.view.question)
        with self.assertRaisesRegex(RuntimeError, "quiet minutes"):
            await asyncio.wait_for(self.calls.active, .6)
        self.assertFalse(self.server.sent or self.server.answers)
