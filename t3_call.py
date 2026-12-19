"""One voice call to one T3 thread. Only T3 can execute a turn or grant permission."""

import asyncio
from dataclasses import dataclass
import re
import threading
from time import monotonic
from typing import Literal
from uuid import uuid4

from local_state import VoiceError
from t3_link import ImageUploadError, LinkDenied, check_thread, require_mode


@dataclass(frozen=True)
class Event:
    kind: Literal["working", "progress", "slow", "reply", "question", "blocked", "ready", "error"]
    text: str = ""
    options: tuple[str, ...] = ()
    question_id: str | None = None
    late: bool = False


@dataclass(frozen=True)
class _Question:
    request: str
    field: str
    text: str
    choices: tuple[tuple[str, str], ...]
    custom: bool

    def prompt(self):
        return Event("question", self.text, tuple(label for label, _ in self.choices), self.request)

    def answer(self, text):
        # A spoken label often has different capitalization and an extra full stop.
        def spoken(s):
            return s.strip().rstrip(".!?").casefold()

        matches = [value for label, value in self.choices if spoken(label) == spoken(text)]
        if matches:
            return matches[0] if len(matches) == 1 else None
        return text if self.custom else None


_ACTIVE = {"queued", "preparing", "starting", "running", "waiting"}
_READ_ERRORS = (OSError, RuntimeError, KeyError, TypeError, ValueError)


class ThreadCall:
    """Poll during work or a pending prompt. An idle call needs no background reads."""

    def __init__(self, path, thread_id, mcp, *, mode, wait_seconds, prefix):
        self.mode = mode
        self.path, self.thread_id, self.mcp = path, thread_id, mcp
        self.wait_seconds, self.prefix = wait_seconds, prefix
        self.title = self.project = self.link = ""
        self.blocked = False
        self._question: _Question | None = None
        self._watching = False
        self._run = None
        self._slow = False
        self._deadline = 0
        self._after: int | None = None
        self._sent_after = -1
        self._steer_id = None
        self._lock = asyncio.Lock()

    @property
    def question_id(self):
        return self._question.request if self._question else None

    @property
    def busy(self):
        return self.blocked or self._question is not None or self._run is not None or self._watching

    async def _call(self, tool, *, still_current=None, image=None, **params):
        args = (self.path, tool, {"threadId": self.thread_id, **params})
        if still_current:
            cancelled = threading.Event()
            try:
                result = await asyncio.to_thread(self.mcp, *args, image=image,
                                                 still_current=lambda: not cancelled.is_set() and still_current())
            finally:
                cancelled.set()
        else:
            result = await asyncio.to_thread(self.mcp, *args)
        if not isinstance(result, dict):
            raise ValueError("Missing T3 response")
        return result

    async def _read(self, **params):
        page = await self._call("t3_thread_read", **params)
        thread = page["thread"]
        check_thread(page, self.thread_id)
        require_mode(self.mode, thread.get("runtimeMode"))
        if thread.get("readOnly") or thread.get("archived"):
            raise PermissionError
        return page

    async def _metadata(self, thread):
        self.title = thread["title"]
        # T3 returns a Markdown link. Never pass an arbitrary URL from a thread to the OS.
        pattern = rf"(t3-thread://v2/[\w-]+/{re.escape(self.thread_id)})\)?$"
        match = re.search(pattern, thread.get("link") or "")
        self.link = match[1] if match else ""
        if self._after is None and thread.get("projectId") and not self.project:
            try:
                async with asyncio.timeout(3):
                    page = await asyncio.to_thread(self.mcp, self.path, "t3_project_list", {"limit": 200})
                self.project = next((p["title"] for p in page["projects"] if p["id"] == thread["projectId"]), "")
            except LinkDenied:
                raise
            except _READ_ERRORS:
                pass  # The project label is optional.

    async def _snapshot(self):
        # A secret request is a waiting activity item, not a pending user question.
        # Only read statuses here. Fetch actual text solely for this call's assistant messages.
        params = dict(view="activity", limit=50, maxCharsPerItem=1, runLimit=10)
        if self._after is not None:
            params["afterPosition"] = self._after
        page = await self._read(**params)
        thread = page["thread"]
        await self._metadata(thread)
        self._watching = thread["status"] in _ACTIVE
        items = list(page["items"])
        # On attach inspect the active run. After that, read only changes since the last poll.
        if self._after is None:
            before = page.get("earlierPosition")
            while before and self._watching and not any(
                i["sourceThreadId"] == self.thread_id and i["runId"] and i["runId"] != thread["activeRunId"]
                for i in items
            ):
                older = await self._read(**params, beforePosition=before)
                items.extend(older["items"])
                earlier = older.get("earlierPosition")
                if earlier is not None and earlier >= before:
                    raise ValueError("Invalid timeline cursor")
                before = earlier
        else:
            while page.get("hasMore"):
                cursor = page["nextPosition"]
                if cursor <= params["afterPosition"]:
                    raise ValueError("Invalid timeline cursor")
                params["afterPosition"] = cursor
                page = await self._read(**params)
                items.extend(page["items"])
                thread = page["thread"]
        items = [i for i in items if i["sourceThreadId"] == self.thread_id]
        items.sort(key=lambda i: i["position"])
        return thread, items, page["recentRuns"]

    async def _read_question(self, request_id):
        data = await self._call("t3_pending_request", action="read", requestId=request_id)
        if data["requestId"] != request_id or len(data["questions"]) != 1:
            return None
        q = data["questions"][0]
        if (q.get("multiSelect") or not isinstance(q["id"], str) or not q["id"]
                or not isinstance(q["question"], str) or not q["question"].strip()):
            return None
        choices = tuple((option["label"], option.get("value", option["label"])) for option in q["options"])
        if any(not isinstance(label, str) or not label.strip() or not isinstance(value, str) for label, value in choices):
            return None
        custom = q.get("allowCustomAnswer", True)
        if not isinstance(custom, bool) or not custom and not choices:
            return None
        return _Question(request_id, q["id"], q["question"], choices, custom)

    def _block(self, message):
        if self.blocked:
            return []
        self.blocked, self._question = True, None
        return [Event("blocked", message)]

    def _read_failed(self, error):
        # Do not open a potentially paid voice session if its destination is unavailable.
        if isinstance(error, LinkDenied):
            raise error
        if isinstance(error, PermissionError):
            raise VoiceError("Cannot send to the selected T3 thread. Choose another thread.") from None
        if self._after is None or isinstance(error, FileNotFoundError):
            raise VoiceError("Could not reach the selected T3 thread. Check access and call back.") from None
        return self._block("Could not check T3. Voice input is paused.")

    async def _input(self, thread, items):
        ids = thread.get("pendingQuestionRequestIds") or []
        count = thread["pendingRequestCount"]
        sensitive = any(i["type"].endswith("_request") and i["type"] != "user_input_request"
                        and i["status"] in {"pending", "waiting", "running"} for i in items)
        if not sensitive and count == 1 and not ids:
            # Some T3 versions only include the count on thread_read. This tool lists user questions only.
            ids = (await self._call("t3_pending_request", action="list")).get("requestIds")
        if (sensitive or (thread["status"] == "waiting" and not count)
                or not isinstance(ids, list) or count != len(ids) or count > 1 or
                any(not isinstance(id_, str) or not id_.strip() for id_ in ids)):
            return self._block("Respond in T3. Voice input is paused.")
        if count:
            if self.question_id == ids[0]:
                return []
            try:
                prompt = await self._read_question(ids[0])
            except LinkDenied:
                raise
            except _READ_ERRORS:
                return self._block("Open T3 to answer this request.")
            if not prompt:
                return self._block("Open T3 to answer this request.")
            self.blocked, self._question = False, prompt
            return [prompt.prompt()]
        elif self._question or self.blocked:
            self.blocked, self._question = False, None
            return [Event("ready")]
        return []

    async def send(self, text: str, question_id: str | None = None, *, image: bytes | None = None,
                   still_current=lambda: True) -> list[Event]:
        """Check the target again. Never convert an old answer into a new message or retry an uncertain send."""
        async with self._lock:
            previous, blocked = self._question, self.blocked
            try:
                thread, items, _ = await self._snapshot()
                if not still_current():
                    return []
                events = await self._input(thread, items)
            except _READ_ERRORS as error:
                return self._read_failed(error)
            if not still_current():
                self._question, self.blocked = previous, blocked
                return []
            if self.blocked:
                return events
            if blocked or question_id != self.question_id or previous != self._question:
                return events or [Event("error", "The question changed. Nothing sent.")]
            text = text.strip()
            if not text and not image:
                return []
            if image is not None and self._question:
                return [Event("error", "Answer the question without an image.")]
            try:
                if self._question:
                    answer = self._question.answer(text)
                    if answer is None:
                        return [Event("error", "Choose one of the answers shown."), self._question.prompt()]
                    # This tool only responds to a specific, still-pending user question.
                    # It cannot approve a permission request or fall through to a fresh turn.
                    result = await self._call("t3_pending_request", still_current=still_current,
                                              action="respond", requestId=question_id,
                                              answers={self._question.field: answer})
                    if not isinstance(result.get("sequence"), int):
                        raise ValueError("Missing answer receipt")
                    run = thread.get("activeRunId") or (thread.get("latestRunId") if self._watching else None)
                    self._question = None
                    queued = False
                else:
                    params = dict(clientRequestId=str(uuid4()))
                    if text:
                        params["message"] = self.prefix + text
                    if image is None:
                        result = await self._call("t3_thread_send", still_current=still_current, mode="auto", **params)
                        if result["delivery"] not in {"started", "queued", "steered"}:
                            raise ValueError("Missing delivery status")
                        queued = result["delivery"] == "queued"
                    else:
                        result = await self._call("t3_thread_send_attachments", still_current=still_current,
                                                  image=image, **params)
                        queued = result["status"] == "queued"
                    run = result["runId"]
                    if result["threadId"] != self.thread_id or not run or not result["messageId"]:
                        raise ValueError("Missing send receipt")
            except LinkDenied:
                raise
            except ImageUploadError:
                return [Event("error", "Screenshot upload failed. No message sent.")] if still_current() else []
            except _READ_ERRORS:
                if not still_current():
                    return []
                if self._question:
                    return self._block("Could not confirm the answer. Check T3.")
                return [Event("error", "Delivery uncertain. Check T3 before sending again.")]
            self._run, self._slow = run, False
            # Attachment receipts omit delivery mode. Locate the exact message in a running turn.
            self._steer_id = result["messageId"] if image is not None or result.get("delivery") == "steered" else None
            self._deadline = monotonic() + self.wait_seconds
            if items or self._after is None:
                self._after = items[-1]["position"] if items else -1
            self._sent_after = self._after
            return [Event("working" if run else "ready", "Queued in T3" if queued else "Received by T3")]

    def _locate_steer(self, items):
        # A running turn may have written more text during the send handshake.
        if self._steer_id:
            for item in items:
                if (item["sourceThreadId"] == self.thread_id and item["type"] == "user_message"
                        and item.get("messageId") == self._steer_id):
                    self._sent_after = max(self._sent_after, item["position"])
                    self._steer_id = None
                    break

    async def _text(self, item):
        """Fetch text by item identity, following T3's offsets for a long answer."""
        text, offset = "", 0
        while True:
            page = await self._read(itemId=item["itemId"], textOffset=offset, maxCharsPerItem=20000)
            part = next((i for i in page["items"] if i["itemId"] == item["itemId"] and
                         i["sourceThreadId"] == self.thread_id and i["runId"] == item["runId"] and
                         i["type"] == "assistant_message" and i["status"] == "completed"), None)
            if not part:
                raise ValueError("Missing answer")
            text += part["text"]
            if not part.get("textTruncated"):
                return text
            next_offset = part["nextTextOffset"]
            if next_offset <= offset:
                raise ValueError("Invalid text cursor")
            offset = next_offset

    async def _result(self, status, run):
        if status != "completed":
            self._run = None
            return Event("error", "T3 did not finish this task. Check the thread.")
        before = {}
        while True:
            page = await self._read(view="messages", limit=50, maxCharsPerItem=1, **before)
            self._locate_steer(page["items"])
            candidates = [i for i in page["items"] if i["position"] > self._sent_after and
                          i["sourceThreadId"] == self.thread_id and
                          i["runId"] == run and i["type"] == "assistant_message" and i["status"] == "completed"]
            if candidates and not self._steer_id:
                text = await self._text(max(candidates, key=lambda i: i["position"]))
                self._run = None
                return Event("reply", text, late=self._slow)
            earlier = page.get("earlierPosition")
            if (not earlier or earlier >= before.get("beforePosition", float("inf")) or
                    any(i["runId"] == run and i["type"] == "user_message" for i in page["items"])):
                self._run = None
                return Event("error", "No spoken answer available. Open T3.")
            before = {"beforePosition": earlier}

    async def poll(self) -> list[Event]:
        async with self._lock:
            try:
                was_watching = self._watching
                thread, items, runs = await self._snapshot()
                self._locate_steer(items)
                events = await self._input(thread, items)
                if self.blocked or self._question:
                    return events
                if was_watching and not self.busy and not events:
                    events.append(Event("ready"))
                if self._run:
                    status = next((r["status"] for r in runs if r["runId"] == self._run), None)
                    if status not in _ACTIVE:
                        # Include delegated work without blocking the next steering message.
                        done = await self._call("t3_thread_wait", runId=self._run, timeoutMs=1,
                                                untilDelegatedWorkSettled=True)
                        if done["threadId"] != self.thread_id or done["runId"] != self._run:
                            raise ValueError("Wrong run")
                        if not done["timedOut"] and not done.get("pendingQuestionRequestIds"):
                            final = done.get("resultRun") or done
                            if final.get("threadId", self.thread_id) != self.thread_id:
                                raise LinkDenied("T3 returned a result for another thread.")
                            events.append(await self._result(final["status"], final["runId"]))
                            return events
                    if not self._slow and monotonic() >= self._deadline:
                        self._slow = True
                        events.append(Event("slow", "Still waiting for T3."))
                if self._after is None:
                    self._after = -1
                progress_deadline = asyncio.get_running_loop().time() + 1
                for item in items:
                    if self._steer_id:
                        break
                    if item["position"] <= self._sent_after:
                        self._after = self._sent_after
                        continue
                    if self._run and item["runId"] == self._run and item["type"] == "assistant_message":
                        # Do not advance past streaming messages. Their text can change in place.
                        if item["status"] in {"pending", "running", "waiting"}:
                            break
                        if item["status"] == "completed":
                            # A slow optional read must not hold up the next check for a finished run.
                            try:
                                async with asyncio.timeout_at(progress_deadline):
                                    events.append(Event("progress", await self._text(item)))
                            except TimeoutError:
                                self._after = item["position"]
                                break
                    self._after = item["position"]
                return events
            except _READ_ERRORS as error:
                return self._read_failed(error)
