"""One conversation, independent of how voice reaches the selected T3 thread."""

import asyncio
from collections import deque
from contextlib import suppress
import json
import re
from time import monotonic, time

import window_capture
from local_state import VoiceError, log

POLL_SECONDS = 1.5
PLAYBACK_TIMEOUT = 12


def spoken_reply(text: str, limit: int = 3960) -> tuple[str, bool]:
    """Take a short extract, keeping the conclusion, cautions and questions in original order."""
    text = text.partition("<oai-mem-citation>")[0].strip()
    if len(text.encode()) <= limit:
        return text, False
    plain = re.sub(r"(?ms)^\x60{3}.*?^\x60{3}[^\n]*", "", text)
    plain = re.sub(r"!?\[([^\]]+)\]\([^)]+\)", r"\1", plain)
    parts = [s.strip(" \t#*•>-") for s in re.split(r"\n+|(?<=[.!?])\s+", plain)]
    parts = [s for s in parts if re.search(r"\w", s) and not s.startswith("|")]
    if not parts:
        return "", True
    priority = [i for i, s in enumerate(parts) if "?" in s or re.search(
        r"\b(warning|important|failed|risk|error|let op|belangrijk|risico|mislukt|waarschuwing|conclusie)\b", s, re.I)]
    order = [0, len(parts) - 1, *priority, *range(1, len(parts))]
    chosen = {}
    remaining = min(1100, limit)
    for i in dict.fromkeys(order):
        if remaining < 40 or len(chosen) == 6:
            break
        line = parts[i]
        cap = min(remaining - 1, 320)
        if len(line.encode()) > cap:
            section = line.encode()[:cap - 3].decode(errors="ignore")
            line = (section.rsplit(" ", 1)[0] or section) + "…"
        chosen[i] = line
        remaining -= len(line.encode()) + 1
    return " ".join(chosen[i] for i in sorted(chosen)), True


async def run_together(*activities):
    """Stop the whole call if any of its workers stops, also during setup."""
    tasks = [asyncio.create_task(activity) for activity in activities]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class Conversation:
    def __init__(self, view, audio, thread):
        self.view, self.audio, self.thread = view, audio, thread
        self.pending = asyncio.Queue()
        self.timer = None
        self.epoch = 0
        self.draft_question = None
        self.windows = []
        self.screenshot: bytes | None = None
        self.capture_task = None
        self.pointing = False
        self.wait_for_voice = view.settings["ptt"] == "on"
        self.wake_for_replay = False
        self.last_activity = monotonic()
        self.working = thread.busy
        self.waiting_for_result = False
        self.playing = False
        self.speech = self.stopping = None
        self.last_reply = ""
        self.notes = deque()
        self.progress = None
        self.mic_changed = asyncio.Event()
        self.flush_mic = False
        self.was_held = False

    def update(self, note=None):
        v = self.view
        if v.state in ("ended", "connecting"):
            return
        state = "speaking" if self.playing else "thinking" if self.working else "listening"
        v.set(state, v.note if note is None else note)

    def stop_timer(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        self.view.deadline = 0

    def clear(self):
        self.stop_timer()
        v = self.view
        self.clear_picture()
        v.draft = ""
        v.draft_id += 1
        self.draft_question = None

    def clear_picture(self):
        marked = self.view.picture and self.view.picture.get("pointed")
        if self.capture_task:
            self.capture_task.cancel()
            self.capture_task = None
        self.windows = []
        self.screenshot = self.view.picture = None
        if marked:
            self.pointing = self.view.held = self.was_held = False
            self.mic_changed.set()

    def begin_picture(self, draft_id, *, point=False):
        """Stop the ordinary countdown before choosing or capturing a window."""
        v = self.view
        if (v.session is not self or draft_id != v.draft_id or v.question or v.held or self.pointing
                or v.state in ("ended", "connecting") or self.wake_for_replay):
            return False
        self.stop_timer()
        self.clear_picture()
        v.draft_id += 1
        self.last_activity = monotonic()
        if point:
            # A tap is silent, including late transcript fragments from the previous utterance.
            self.wait_for_voice = True
            self.flush_mic = True
            self.mic_changed.set()
            # Resolve the target before any popup update can resize over the pointer.
            try:
                target, position = window_capture.pointed_window()
            except window_capture.CaptureError as error:
                v.picture = {"stage": "error", "message": str(error), "pointed": True}
                v.push()
                return False
            self.pointing = True
            self.take_picture(target, position)
        else:
            self.windows = window_capture.choices()
            v.picture = {"stage": "picking", "names": [window.title for window in self.windows]}
            v.push()
        self.stop()
        return True

    def talk_at_point(self):
        v = self.view
        if self.pointing and not v.muted and not v.question and v.state != "ended":
            v.held = True
            v.wake.set()
            self.mic()

    def release_point(self):
        if self.pointing:
            self.pointing = False
            if self.view.held:
                self.view.held = False
                self.mic()
            self.view.push()

    def select_window(self, draft_id, index):
        if draft_id == self.view.draft_id and isinstance(index, int) and 0 <= index < len(self.windows):
            self.take_picture(self.windows[index])

    def take_picture(self, window, point=None):
        v = self.view
        draft_id = v.draft_id
        self.windows = []
        v.picture = {"stage": "capturing", "pointed": point is not None}
        v.push()

        def current():
            return (v.session is self and v.draft_id == draft_id and v.picture is not None
                    and not v.question and v.state != "ended")

        async def take():
            try:
                image = await asyncio.to_thread(window_capture.capture, window, point, current)
            except window_capture.CaptureError as error:
                if current():
                    v.picture = {"stage": "error", "message": str(error), "pointed": point is not None}
                    v.push()
                return
            if current():
                self.screenshot = image
                v.picture = {"stage": "ready", "name": window.title, "pointed": point is not None}
                v.push()

        self.capture_task = asyncio.create_task(take())

    def discard(self):
        """Revoke all unsubmitted input, including a message still being checked by T3."""
        self.epoch += 1
        self.clear()
        self.audio.discard()
        self.wake_for_replay = False
        self.wait_for_voice = True
        self.flush_mic = True
        self.mic_changed.set()
        if self.view.delivery == "Sending…":
            self.view.delivery = ""
        self.view.push()

    def mic(self):
        v = self.view
        if v.muted or v.blocked:
            self.discard()
        elif self.was_held and not v.held and v.hold_to_talk:
            self.schedule()
        elif v.held:
            self.speech_started()
            self.schedule()
        self.was_held = v.held
        self.mic_changed.set()

    async def sync_mic(self):
        while True:
            await self.mic_changed.wait()
            self.mic_changed.clear()
            flush, self.flush_mic = self.flush_mic, False
            await self.view.js(f"setMic({json.dumps(self.view.mic_open)}, {json.dumps(flush)})")

    def speech_started(self):
        if self.view.mic_open and not self.wake_for_replay:
            self.wait_for_voice = False
            self.last_activity = monotonic()
            if self.view.draft and not self.view.held:
                self.schedule()

    def schedule(self):
        v = self.view
        self.stop_timer()
        if v.draft and not v.held and not v.picture:
            delay = v.settings["quiet"] if v.settings["ptt"] == "off" else 0.6
            v.deadline = (time() + delay) * 1000
            self.timer = asyncio.get_running_loop().call_later(delay, self.submit, v.draft_id)
        v.push()

    def submit(self, draft_id, manual=False, picture_text=""):
        v = self.view
        if draft_id != v.draft_id or v.blocked or v.held or self.pointing or v.state == "ended":
            return
        text = v.draft.strip()
        if v.muted and text:
            return
        if v.picture:
            if not manual or not self.screenshot or v.question or picture_text != v.draft:
                return
        elif not v.draft:
            return
        if self.screenshot or re.search(r"\w", text):
            self.pending.put_nowait((self.epoch, text, self.draft_question, self.screenshot))
            v.delivery = "Sending…"
            if text:
                self.audio.commit()
            else:
                self.audio.discard()
        self.clear()
        if manual or (v.settings["ptt"] == "on" and not v.held):
            self.wait_for_voice = True
        v.push()

    def answer(self, request_id, option):
        q = self.view.question
        if q and not q["blocked"] and q["id"] == request_id and option in q["options"]:
            self.discard()
            self.stop()
            self.pending.put_nowait((self.epoch, option, request_id, None))
            self.view.delivery = "Sending…"
            self.view.push()

    async def listen(self):
        v = self.view
        while True:
            kind, data = await self.audio.event()
            if kind == "standby":
                v.asleep = data["paused"]
                if not v.asleep and self.wake_for_replay:
                    self.update("")
                    self.speak(self.last_reply)
                v.push()
            elif kind == "user":
                if self.wait_for_voice or self.wake_for_replay or v.muted or v.blocked or v.state == "ended":
                    self.audio.discard()
                    continue
                self.last_activity = monotonic()
                if not v.draft:
                    self.draft_question = self.thread.question_id
                    self.stop()
                v.draft += data["delta"]
                self.schedule()
            elif kind == "assistant_done":
                log("voice said", chars=len(data.get("text") or ""))

    def playback(self, playing):
        """Audio levels, not the transcript or an append acknowledgement, drive this indicator."""
        self.playing = playing
        self.last_activity = monotonic()
        if playing and self.speech:
            self.wake_for_replay = False
            self.started.set()
        self.update()

    async def interrupt(self):
        with suppress(RuntimeError, TimeoutError, OSError):
            await self.view.js("stopOutput()")
            await self.audio.interrupt()

    def stop(self):
        if not self.playing and not self.speech:
            return
        if self.speech:
            self.speech.cancel()
            self.speech = None
            self.wake_for_replay = False
        self.playing = False
        if not self.stopping or self.stopping.done():
            self.stopping = asyncio.create_task(self.interrupt())
        self.update()

    async def _speak(self, text):
        v = self.view
        try:
            if self.stopping:
                await asyncio.shield(self.stopping)
            if self.audio.paused and v.provider == "api":
                if v.question:
                    self.update("In standby. Speak or choose an answer.")
                elif v.can_replay:
                    self.update("Answer ready. Press Replay, then speak to wake.")
                return
            await v.js("resumeOutput()")
            log("speaking", chars=len(text))
            if not await self.audio.say(text):
                self.update("Open T3 or replay after waking.")
                return
            async with asyncio.timeout(PLAYBACK_TIMEOUT):
                await self.started.wait()
        except (RuntimeError, OSError, TimeoutError):
            self.update("No audio. Replay or open T3.")
        finally:
            if self.speech is asyncio.current_task():
                self.wake_for_replay = False
                self.speech = None

    def speak(self, text):
        self.stop()
        self.started = asyncio.Event()
        self.speech = asyncio.create_task(self._speak(text))

    def replay(self):
        if self.last_reply and not self.view.question and not self.view.draft and not self.view.picture:
            self.last_activity = monotonic()
            if self.audio.paused and self.view.provider == "api":
                if self.view.muted:
                    self.update("Unmute before using Replay in standby.")
                    return
                self.wait_for_voice = self.wake_for_replay = True
                self.update("Say a word to wake. It won't go to T3.")
                return
            self.update("")
            self.speak(self.last_reply)

    async def give_notes(self):
        # A slow provider must never block a new utterance or a finished answer.
        while self.notes:
            text = self.notes.popleft()
            with suppress(OSError, RuntimeError):
                async with asyncio.timeout(5):
                    await self.audio.note(spoken_reply(text, 480)[0])

    async def handle(self, events):
        v = self.view
        for event in events:
            if v.session is not self or v.state == "ended":
                return
            if event.kind == "progress":
                self.notes.append(event.text)
                if self.progress is None or self.progress.done():
                    self.progress = asyncio.create_task(self.give_notes())
                continue
            if self.progress:
                self.progress.cancel()
                self.notes.clear()
                self.progress = None
            self.waiting_for_result = event.kind == "working"
            if event.kind in ("question", "blocked"):
                v.can_replay = v.has_reply = v.summary = False
                if not v.question or v.question["id"] != event.question_id:
                    self.discard()
                self.stop()
                self.working = False
                v.delivery = ""
                v.question = dict(id=event.question_id, text=event.text, options=event.options,
                                  blocked=event.kind == "blocked")
                v.held = False
                self.mic()
                if not v.blocked:
                    self.speak(spoken_reply(event.text)[0])
                self.update("")
            elif event.kind in ("ready", "working", "reply"):
                if v.question:
                    self.discard()
                    v.question = None
                    self.mic()
                self.working = event.kind == "working" or self.thread.busy
                if event.kind == "reply":
                    self.working = False
                    self.last_activity = monotonic()
                    self.last_reply, v.summary = spoken_reply(event.text, 1400 if v.provider == "api" else 3960)
                    v.can_replay, v.has_reply = bool(self.last_reply), True
                    v.delivery = "Answer ready" if event.late else ""
                    if not self.last_reply:
                        self.update("Open T3 for the full answer.")
                    elif v.draft or v.picture or v.held:
                        self.update("Answer ready. Replay when you finish.")
                    else:
                        self.update("")
                        self.speak(self.last_reply)
                else:
                    if event.kind == "working":
                        v.can_replay = v.has_reply = v.summary = False
                    v.delivery = event.text
                    self.update("")
            elif event.kind == "slow":
                v.delivery = event.text
                self.update()
            elif event.kind == "error":
                self.working = self.thread.busy
                v.delivery = ""
                self.update(event.text)

    async def poll_until_input(self, pending):
        """Keep a single queue read across the race between new speech and a status update."""
        poll = asyncio.create_task(self.thread.poll())
        try:
            done, _ = await asyncio.wait((poll, pending), return_when=asyncio.FIRST_COMPLETED)
            if poll in done:
                await self.handle(poll.result())
        finally:
            poll.cancel()
            await asyncio.gather(poll, return_exceptions=True)

    async def exchange(self, initial, announce):
        v = self.view
        v.set("listening")
        self.mic_changed.set()
        await self.handle(initial)
        self.update()
        if announce and not v.question and not v.draft and not v.picture:
            self.speak(f"Connected to {v.title}.")
        pending = asyncio.create_task(self.pending.get())
        try:
            while True:
                if self.waiting_for_result or self.playing or v.held:
                    self.last_activity = monotonic()
                idle = v.settings["idle"] * 60 - (monotonic() - self.last_activity)
                if idle <= 0 and not pending.done() and (not v.draft or v.picture):
                    raise VoiceError(f"Hung up after {v.settings['idle']:g} quiet minutes")
                if not pending.done():
                    await asyncio.wait((pending,), timeout=min(POLL_SECONDS, max(.1, idle)))
                if not pending.done():
                    if self.thread.busy:
                        await self.poll_until_input(pending)
                    continue
                epoch, text, question_id, image = pending.result()
                pending = asyncio.create_task(self.pending.get())

                def current(epoch=epoch):
                    return epoch == self.epoch and v.session is self and v.state != "ended"

                try:
                    if not current():
                        continue
                    events = await self.thread.send(text, question_id=question_id, still_current=current, image=image)
                finally:
                    del image
                if any(e.kind == "working" for e in events):
                    log("sent", chars=len(text))
                await self.handle(events)
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    async def run(self, initial, announce=False):
        self.view.session = self
        try:
            async def begin():
                await self.audio.ready()
                await self.exchange(initial, announce)

            await run_together(self.listen(), self.sync_mic(), begin())
        finally:
            self.clear()
            self.view.session = None
            self.epoch += 1
            tasks = [t for t in (self.speech, self.stopping, self.progress) if t]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
