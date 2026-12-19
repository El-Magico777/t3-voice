"""Exercise T3's MCP contracts offline, including state changes between hearing and sending."""

import asyncio
import threading
import unittest

from t3_call import Event, ThreadCall
from t3_link import LinkDenied


class Thread:
    """A selected thread, with separate request, activity and run lifetimes."""

    def __init__(self):
        self.details = dict(threadId="a", title="Example", projectId="p", runtimeMode="auto", status="idle", activeRunId=None,
                            pendingRequestCount=0, pendingQuestionRequestIds=None, link="[Example](t3-thread://v2/env/a)")
        self.runs = []
        self.items = []
        self.questions = []
        self.listed = []
        self.sent = []
        self.answers = []

    def status(self, value):
        self.details.update(status=value, activeRunId=None if value == "completed" else "r")
        self.runs = [dict(runId="r", status=value)]

    def ask(self, request="which"):
        self.status("waiting")
        self.details.update(pendingRequestCount=1, pendingQuestionRequestIds=[request])
        self.questions = [dict(id="color", question="Choose a color", allowCustomAnswer=False,
                               options=[dict(label="Blauw", value="blue"), dict(label="Groen")])]

    def resume(self):
        self.status("running")
        self.details.update(pendingRequestCount=0, pendingQuestionRequestIds=None)

    def add(self, text, *, kind="assistant_message", state="completed", run="r"):
        self.items.append(dict(sourceThreadId="a", position=len(self.items), itemId=str(len(self.items)),
                               type=kind, status=state, runId=run, text=text))

    def mcp(self, path, tool, args, *, still_current=lambda: True, image=None):
        if not still_current():
            return None
        if tool == "t3_project_list":
            return dict(projects=[dict(id="p", title="Demo")])
        if args["threadId"] != "a":
            raise AssertionError("Wrong thread")
        if tool == "t3_thread_read":
            items = self.items
            if "itemId" in args:
                item = items[int(args["itemId"])]
                offset = args["textOffset"]
                text = item["text"][offset:offset + 20000]
                end = offset + len(text)
                items = [dict(item, text=text, textTruncated=end < len(item["text"]), nextTextOffset=end)]
            items = [i for i in items if args.get("afterPosition", -1) < i["position"] < args.get("beforePosition", 10**6)]
            limit = args.get("limit", 1)
            forward = "afterPosition" in args
            page = items[:limit] if forward else items[-limit:]
            cursors = {}
            if len(page) < len(items):
                cursors = dict(hasMore=True, nextPosition=page[-1]["position"]) if forward else dict(earlierPosition=page[0]["position"])
            return dict(thread=self.details.copy(), recentRuns=self.runs, items=page, **cursors)
        if tool == "t3_thread_send_attachments":
            self.sent.append(dict(args, image=image))
            self.status("running")
            self.add(args.get("message", ""), kind="user_message")
            self.items[-1]["messageId"] = "image-message"
            return dict(threadId="a", runId="r", messageId="image-message", status="running")
        if tool == "t3_thread_send":
            self.sent.append(args)
            self.status("running")
            return dict(threadId="a", runId="r", messageId="m", delivery="steered" if len(self.sent) > 1 else "started")
        if tool == "t3_pending_request":
            if args["action"] == "list":
                return dict(requestIds=self.listed)
            if args["action"] == "read":
                return dict(requestId=args["requestId"], questions=self.questions)
            if args["action"] == "respond":
                self.answers.append(args)
                self.resume()
                return dict(sequence=7)
        if tool == "t3_thread_wait":
            return dict(threadId="a", runId="r", timedOut=False, status="completed")
        raise AssertionError(tool)


class ThreadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.t3 = Thread()
        self.call = ThreadCall(None, "a", self.t3.mcp, mode="auto", wait_seconds=180, prefix="Voice: ")

    async def test_attachment_follows_its_own_message_even_in_an_active_run(self):
        self.t3.status("running")
        await self.call.poll()
        self.t3.add("Reply before the screenshot")
        self.assertEqual(await self.call.send("Check this", image=b"png"), [Event("working", "Received by T3")])
        self.assertEqual(await self.call.poll(), [])
        self.t3.add("After")
        self.t3.status("completed")
        self.assertEqual(await self.call.poll(), [Event("reply", "After")])
        self.t3.ask()
        self.assertEqual((await self.call.send("Blauw", image=b"png"))[0].kind, "question")
        self.assertEqual((await self.call.send("Blauw", "which", image=b"png"))[0].kind, "error")
        self.assertFalse(self.t3.answers)
        self.assertEqual(len(self.t3.sent), 1)

    async def test_an_image_can_stand_alone_but_never_answers_a_pending_request(self):
        self.assertEqual(await self.call.send("   "), [])
        self.assertEqual(await self.call.send("  ", image=b"png"), [Event("working", "Received by T3")])
        self.assertNotIn("message", self.t3.sent[0])
        self.t3.add("The preview looks good")
        self.t3.status("completed")
        self.assertEqual(await self.call.poll(), [Event("reply", "The preview looks good")])
        self.t3.ask()
        self.assertEqual((await self.call.send("", image=b"png"))[0].kind, "question")
        self.assertEqual((await self.call.send("", "which", image=b"png"))[0].kind, "error")
        self.assertFalse(self.t3.answers)
        self.assertEqual(len(self.t3.sent), 1)

    async def test_late_answer_belongs_to_acknowledged_run_even_after_other_work(self):
        self.t3.add("Old reply", run="before")
        self.call.wait_seconds = 0
        self.assertEqual(await self.call.poll(), [])
        self.assertEqual((self.call.project, self.call.title, self.call.link), ("Demo", "Example", "t3-thread://v2/env/a"))
        self.assertEqual((await self.call.send("Check"))[0].kind, "working")
        self.assertEqual(self.t3.sent[0]["message"], "Voice: Check")
        self.t3.add("Looking")
        self.assertEqual([e.kind for e in await self.call.poll()], ["slow", "progress"])
        self.assertTrue(self.call.busy)
        self.assertEqual(await self.call.poll(), [])
        text = "Answer " + "x" * 20000 + " Important caveat."
        self.t3.add(text)
        self.t3.add("Unrelated later message", run="later")
        self.t3.status("completed")
        self.assertEqual(await self.call.poll(), [Event("reply", text, late=True)])
        self.assertFalse(self.call.busy)
        self.assertEqual(await self.call.poll(), [])

    async def test_steer_and_answer_a_choice_in_the_same_run(self):
        await self.call.send("Plan a test")
        await self.call.send("Only a local one")
        self.assertEqual(self.t3.sent[-1]["mode"], "auto")
        self.t3.ask()
        self.assertEqual(await self.call.poll(), [Event("question", "Choose a color", ("Blauw", "Groen"), "which")])
        self.assertEqual(await self.call.poll(), [])
        await self.call.send("Yes", "which")
        self.assertFalse(self.t3.answers)
        self.assertEqual((await self.call.send("blauw.", "which"))[0].kind, "working")
        self.assertEqual(self.t3.answers, [dict(action="respond", threadId="a", requestId="which", answers={"color": "blue"})])
        self.assertEqual(len(self.t3.sent), 2)
        self.t3.add("Blue selected.")
        self.t3.status("completed")
        self.assertEqual(await self.call.poll(), [Event("reply", "Blue selected.")])

    async def test_stale_answer_never_becomes_a_new_turn_or_answers_a_different_question(self):
        self.t3.ask()
        await self.call.poll()
        self.t3.ask("another")
        await self.call.send("Groen", "which")
        self.assertEqual(self.call.question_id, "another")
        self.t3.resume()
        await self.call.send("Groen", "another")
        self.assertFalse(self.t3.sent or self.t3.answers)
        self.assertIsNone(self.call.question_id)

    async def test_count_only_thread_uses_the_question_list_before_responding(self):
        self.t3.ask()
        del self.t3.details["pendingQuestionRequestIds"]
        self.t3.listed = ["which"]
        self.t3.questions = [dict(id="color", header="Choose", question="Choose a color",
                                  options=[dict(label="Blue", description="Ocean blue")])]
        self.assertEqual(await self.call.poll(), [Event("question", "Choose a color", ("Blue",), "which")])
        self.t3.listed = []  # Replaced by a permission request while the popup was open.
        self.assertEqual((await self.call.send("Blue", "which"))[0].kind, "blocked")
        self.assertFalse(self.t3.answers or self.t3.sent)
        self.t3.listed = ["other"]
        await self.call.poll()
        await self.call.send("Blue", "other")
        self.assertEqual(self.t3.answers, [dict(action="respond", threadId="a", requestId="other", answers={"color": "Blue"})])

    async def test_non_questions_and_ambiguous_prompts_are_blocked_until_resolved_in_t3(self):
        self.t3.ask()
        self.t3.details["pendingQuestionRequestIds"] = None  # Approval, not an ordinary question
        self.assertEqual((await self.call.poll())[0].kind, "blocked")
        await self.call.send("Yes")
        self.t3.ask()
        self.t3.questions *= 2
        await self.call.send("Yes", "which")
        self.assertTrue(self.call.blocked)
        self.t3.resume()
        self.t3.add("Enter a key", kind="secret_request", state="waiting")
        await self.call.send("Yes")
        self.assertTrue(self.call.blocked)
        self.assertFalse(self.t3.sent or self.t3.answers)
        self.t3.items[-1]["status"] = "completed"
        self.assertEqual(await self.call.poll(), [Event("ready")])
        self.assertFalse(self.call.blocked)

    async def test_muting_during_preflight_cancels_the_send(self):
        started = asyncio.Event()
        resume = threading.Event()
        loop = asyncio.get_running_loop()
        muted = False

        def delayed(*args):
            loop.call_soon_threadsafe(started.set)
            resume.wait(2)
            return self.t3.mcp(*args)

        call = ThreadCall(None, "a", delayed, mode="auto", wait_seconds=180, prefix="")
        send = asyncio.create_task(call.send("Cancel", still_current=lambda: not muted))
        await asyncio.wait_for(started.wait(), 1)
        muted = True
        resume.set()
        self.assertEqual(await send, [])
        self.assertFalse(self.t3.sent)

    async def test_unconfirmed_delivery_is_never_retried_or_claimed_as_received(self):
        def lose_receipt(path, tool, args, **kwargs):
            result = self.t3.mcp(path, tool, args, **kwargs)
            if tool == "t3_thread_send":
                raise TimeoutError
            return result

        call = ThreadCall(None, "a", lose_receipt, mode="auto", wait_seconds=180, prefix="")
        self.assertEqual((await call.send("Once"))[0].kind, "error")
        self.t3.status("completed")
        self.t3.add("A late reply")
        self.assertEqual(await call.poll(), [])
        self.assertEqual(len(self.t3.sent), 1)

    async def test_steering_cannot_replay_an_answer_from_before_the_new_message(self):
        self.t3.status("running")
        self.t3.add("This was already answered")
        await self.call.poll()
        await self.call.send("Stop")
        self.t3.add("Stop", kind="user_message")
        self.t3.status("completed")
        self.assertEqual((await self.call.poll())[0].kind, "error")

    async def test_receipt_excludes_progress_and_reply_written_during_send_setup(self):
        self.t3.status("running")
        await self.call.poll()

        def while_steering(path, tool, args, **kwargs):
            if tool != "t3_thread_send":
                return self.t3.mcp(path, tool, args, **kwargs)
            self.t3.add("Stale answer, after the last read")
            self.t3.add("Change the plan", kind="user_message")
            self.t3.items[-1]["messageId"] = "received"
            return dict(threadId="a", runId="r", messageId="received", delivery="steered")

        self.call.mcp = while_steering
        await self.call.send("Change the plan")
        self.assertEqual(await self.call.poll(), [])
        self.t3.status("completed")
        self.assertEqual((await self.call.poll())[0].kind, "error")
        self.t3.status("running")
        await self.call.send("Change the plan")
        self.t3.add("Working on the new plan")
        self.assertEqual(await self.call.poll(), [Event("progress", "Working on the new plan")])
        self.t3.add("Here is the revised plan")
        self.t3.status("completed")
        self.assertEqual(await self.call.poll(), [Event("reply", "Here is the revised plan")])

    async def test_an_unfinished_update_does_not_duplicate_a_later_progress_message(self):
        await self.call.send("Check")
        self.t3.add("Starting", state="waiting")
        self.t3.add("Another update")
        updates = await self.call.poll()
        self.t3.items[0].update(status="running")
        updates += await self.call.poll()
        self.t3.items[0].update(text="Started", status="completed")
        updates += await self.call.poll()
        self.assertCountEqual([e.text for e in updates], ["Started", "Another update"])

    async def test_sensitive_request_on_an_earlier_page_still_blocks_submissions(self):
        await self.call.send("Check")
        self.t3.add("Key", kind="secret_request", state="waiting")
        for _ in range(60):
            self.t3.add("Other progress", kind="command_execution")
        self.assertEqual((await self.call.send("Yes"))[0].kind, "blocked")
        self.assertEqual(len(self.t3.sent), 1)
        self.t3.items[0].update(status="completed")
        self.assertEqual(await self.call.poll(), [Event("ready")])

    async def test_unidentified_request_never_accepts_speech(self):
        self.t3.ask()
        self.t3.details["pendingQuestionRequestIds"] = [None]
        await self.call.send("Yes")
        self.assertTrue(self.call.blocked)
        self.assertFalse(self.t3.sent or self.t3.answers)

    async def test_changed_thread_or_access_cannot_receive_speech_images_or_answers(self):
        for change in (dict(runtimeMode="full-access"), dict(threadId="other"), dict(runtimeMode=None)):
            for kind in ("speech", "image", "answer"):
                with self.subTest(change=change, kind=kind):
                    server = Thread()
                    call = ThreadCall(None, "a", server.mcp, mode="auto", wait_seconds=180, prefix="")
                    if kind == "answer":
                        server.ask()
                    await call.poll()
                    server.details.update(change)
                    with self.assertRaises(LinkDenied):
                        await call.send("Blauw", call.question_id, image=b"example" if kind == "image" else None)
                    self.assertFalse(server.sent or server.answers)

    async def test_withdrawn_messages_are_skipped_and_an_unapproved_reply_is_never_read(self):
        await self.call.send("Check")
        self.t3.add("Withdrawn", state="cancelled")
        self.t3.add("Working")
        self.assertEqual(await self.call.poll(), [Event("progress", "Working")])
        self.t3.add("Answer")
        self.t3.status("completed")
        self.t3.details["runtimeMode"] = "full-access"
        with self.assertRaises(LinkDenied):
            await self.call.poll()

    async def test_attach_with_an_earlier_secret_and_unrelated_activity_stays_closed(self):
        self.t3.status("running")
        self.t3.add("Key", kind="secret_request", state="waiting")
        for _ in range(55):
            self.t3.add("Work", kind="command_execution")
        self.t3.add("Notification", kind="notice", run=None)
        self.assertEqual((await self.call.poll())[0].kind, "blocked")
        self.t3.status("waiting")
        self.t3.items.clear()
        await self.call.send("Yes")
        self.assertTrue(self.call.blocked)
        self.assertFalse(self.t3.sent or self.t3.answers)

    async def test_attach_fails_before_voice_can_start_without_an_accessible_thread(self):
        for failure in (TimeoutError(), RuntimeError("MCP access denied"), {"threadId": "b"}, {"readOnly": True}):
            with self.subTest(failure=failure):
                def unavailable(*args):
                    if isinstance(failure, Exception):
                        raise failure
                    return dict(thread={**self.t3.details, **failure}, items=[], recentRuns=[])

                call = ThreadCall(None, "a", unavailable, mode="auto", wait_seconds=180, prefix="")
                with self.assertRaisesRegex(RuntimeError, "T3"):
                    await call.poll()
        self.assertFalse(self.t3.sent)

    async def test_attaching_to_existing_work_clears_working_without_replaying_a_prior_call(self):
        self.t3.status("running")
        self.assertEqual(await self.call.poll(), [])
        self.assertTrue(self.call.busy)
        self.t3.add("Response to the previous call.")
        self.t3.status("completed")
        self.assertEqual(await self.call.poll(), [Event("ready")])
        self.assertFalse(self.call.busy)
