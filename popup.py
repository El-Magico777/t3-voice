"""Windows popup, its state, and the WebView2 bridge."""
import asyncio
import base64
from contextlib import suppress
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
import secrets
import threading
from time import time
from urllib.parse import urlsplit
import webbrowser

import webview

from conversation import Conversation
from live import VOICES
from local_state import VoiceError, read_json, write_json


POPUP_TIMEOUT = 30


def device_name(label):
    label = re.sub(r"^(Standaard|Default) - ", "", label)
    label = re.sub(r" \([0-9a-f]{4}:[0-9a-f]{4}\)$", "", label)
    return re.sub(r"^Microphone \((.*)\)$", r"\1", label)


SETTINGS = {  # name: (default, step, lowest, highest)
    "budget": (10, 1, 0, 500),  # monthly T3 Voice estimate in USD
    "warning": (80, 5, 5, 95),  # percent
    "quiet": (3.0, 0.5, 0.5, 10.0),  # seconds without new words that end a sentence
    "idle": (2.0, 0.5, 0.5, 30.0),   # minutes of listening without speech before hanging up
    "wait": (3.0, 1.0, 1.0, 60.0),   # minutes before marking an answer as slow
}


class View:
    """Popup state; every change is pushed to popup.html."""

    def __init__(self, loop):
        self.loop = loop
        self.window = self.focus = None
        self.ready = False
        self.state = "connecting"
        self.note = ""
        self.title = "T3 Voice"
        self.account = ""
        self.accounts = []
        self.limited = set()
        self.device = ""
        self.settings = {name: default for name, (default, *_) in SETTINGS.items()} | {
            "provider": "chatgpt", "api_voice": "marin", "standby": "off", "eagerness": "low",
            "shortcut": "off", "ptt": "off", "point": "off", "mic": "", "appearance": "system", "light": "t3", "dark": "t3",
            "sleep": "off", "debug_log": "off", "auto_switch": "off"}
        self.api_voices = [dict(id=k, label=v, sample=True) for k, v in VOICES.items()]
        self.api = self.codex = None
        self.provider = "chatgpt"
        self.closing = self.previewing = self.has_key = False
        self.project = self.link = self.hotkey_error = self.usage_note = ""
        self.reset_voices()
        self.reset_call()
        self.mics = []
        self.thread = ""
        self.threads = None
        self.thread_error = ""
        self.opening_mic = False
        self.muted = False
        self.asleep = True
        self.live = False
        self.t0 = self.t1 = None
        self.live_changed = asyncio.Event()
        self.wake = asyncio.Event()  # the user may start talking: speech heard or the microphone unmuted
        self.closed = asyncio.Event()
        self.loaded = asyncio.Event()

    def reset_voices(self):
        self.voices, self.samples, self.account_voice, self.voice_note = [], {}, "", ""

    def reset_call(self):
        self.call_id = secrets.token_hex(10)
        self.hold_sequence = 0
        self.session = None
        self.held = False
        self.draft = self.delivery = ""
        self.draft_id = self.deadline = 0
        self.picture = None
        self.question = None
        self.can_replay = self.has_reply = self.summary = False
        self.asleep = False
        self.sample_done = asyncio.Event()
        self.sample_started = False

    @property
    def blocked(self):
        return bool(self.question and self.question["blocked"])

    @property
    def audio_idle(self):
        return self.state == "ended" and not self.previewing and not self.closing

    @property
    def hold_to_talk(self):
        return self.settings["ptt"] == "on" or bool(self.picture and self.picture.get("pointed"))

    @property
    def mic_open(self):
        return (not self.muted and not self.blocked and self.state != "ended"
                and (not self.hold_to_talk or self.held))

    def hold(self, pressed):
        if not self.hold_to_talk or self.muted or self.blocked or not self.session or self.session.pointing:
            return
        self.held = bool(pressed)
        if self.held:
            self.wake.set()
        self.session.mic()
        self.push()

    def playback(self, playing):
        if self.previewing:
            if playing:
                self.sample_started = True
            elif self.sample_started:
                self.sample_done.set()
        elif self.session:
            self.session.playback(bool(playing))

    def set(self, state, note=""):
        now = time() * 1000
        if state == "connecting" and self.state != "connecting":
            self.t0 = self.t1 = None
        elif state == "listening":
            self.t0 = self.t0 or now
            if self.provider == "chatgpt":
                self.limited.discard(self.account)
        elif state == "ended" and self.state != "ended" and self.t0:
            self.t1 = now
        # A call stays live while it reconnects, for example after a thread switch.
        live = state != "ended" and (state != "connecting" or self.live)
        if live != self.live:
            self.live = live
            self.live_changed.set()
        self.state, self.note = state, note
        self.push()

    async def js(self, code):
        """Run JavaScript in the popup and await its result, also when that is a promise."""
        result = self.loop.create_future()

        def resolve(value):
            self.loop.call_soon_threadsafe(lambda: result.done() or result.set_result(value))

        async with asyncio.timeout(POPUP_TIMEOUT):
            await self.loaded.wait()
            if not self.ready:
                raise VoiceError("The T3 Voice window is closed.")
            await asyncio.to_thread(self.window.evaluate_js,
                                    f"Promise.resolve().then(() => {code}).catch(() => ({{voiceError: true}}))", resolve)
            value = await result
        if isinstance(value, dict) and "voiceError" in value:
            raise VoiceError("Audio unavailable. Check your devices and call back.")
        return value

    async def open_mic(self, code):
        self.opening_mic = True
        try:
            return await self.js(code)
        finally:
            self.opening_mic = False

    async def start_audio(self):
        opened = await self.open_mic(f"start({json.dumps(not self.mic_open)}, {json.dumps(self.settings['mic'])})")
        if not isinstance(opened, dict):
            raise VoiceError("The microphone could not start.")
        labels = opened["mics"]
        self.mics = [dict(id=name, label=device_name(name)) for name in labels if name and labels.count(name) == 1]
        if opened["device"] is None:
            self.device = ""
            raise VoiceError("Choose an available microphone in Settings, then call back.")
        self.device = device_name(opened["device"])

    async def stop_audio(self, *, capture_only=False):
        if self.ready:
            try:
                async with asyncio.timeout(3):
                    await self.js("stopCapture()" if capture_only else "hangUp()")
            except (OSError, RuntimeError, webview.errors.WebViewException):
                # A stuck renderer must not keep recording an ended call.
                self.ready = False
                self.window.destroy()

    def toggle_mute(self):
        self.muted = not self.muted
        self.held = False
        if self.session:
            self.session.mic()
        if not self.muted:
            self.wake.set()
        self.push()

    def push(self):
        if self.ready:
            data = {field: getattr(self, field) for field in (
                "state", "note", "title", "project", "account", "device", "muted", "asleep", "t0", "t1",
                "settings", "voices", "mics", "thread", "threads", "call_id", "held", "draft", "draft_id",
                "deadline", "picture", "question", "delivery", "can_replay", "has_reply", "summary", "provider", "has_key",
                "account_voice", "voice_note", "api_voices", "previewing", "closing", "hotkey_error")}
            data.update(ranges=SETTINGS, usage=self.spending.snapshot(self.settings),
                        threadError=self.thread_error,
                        pointing=bool(self.session and self.session.pointing),
                        accounts=[dict(name=n, limited=n in self.limited) for n in self.accounts])
            self.post(data)

    def post(self, data):
        if self.ready:
            # Status updates have no return value. Waiting for the renderer here
            # would also block hang-up and the microphone cleanup timeout.
            from System import Action
            browser = self.window.native.webview
            payload = json.dumps(data)

            def deliver():
                if self.ready and not browser.IsDisposed and browser.CoreWebView2.Source == self.window.real_url:
                    browser.CoreWebView2.PostWebMessageAsJson(payload)

            browser.BeginInvoke(Action(deliver))


WIDTH = 240
RADIUS = 12
NOACTIVATE = 0x08000000
user32 = ctypes.WinDLL("user32")
user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
user32.GetForegroundWindow.restype = wintypes.HWND
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.GetDpiForWindow.argtypes = [wintypes.HWND]
user32.SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HANDLE, wintypes.BOOL]
user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.LoadImageW.restype = wintypes.HANDLE
user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
gdi32 = ctypes.WinDLL("gdi32")
gdi32.CreateRoundRectRgn.restype = wintypes.HANDLE


def set_icon(window):
    """Show T3 Voice's icon on the taskbar and in Alt+Tab instead of Python's."""
    handle = window.native.Handle.ToInt64()
    path = str(Path(__file__).with_name("icon.ico"))
    for kind, metric in ((0, 49), (1, 11)):  # ICON_SMALL at SM_CXSMICON, ICON_BIG at SM_CXICON
        size = user32.GetSystemMetrics(metric)
        icon = user32.LoadImageW(None, path, 1, size, size, 0x10)  # IMAGE_ICON, LR_LOADFROMFILE
        user32.SendMessageW(handle, 0x80, kind, icon)  # WM_SETICON


class Focus:
    """The popup never takes keyboard focus, except while an account name is typed."""

    def __init__(self, window):
        self.window = window
        self.previous = user32.GetForegroundWindow()

    def set(self, allow):
        handle = self.window.native.Handle.ToInt64()
        style = user32.GetWindowLongPtrW(handle, -20)
        user32.SetWindowLongPtrW(handle, -20, style & ~NOACTIVATE if allow else style | NOACTIVATE)
        if allow:
            self.previous = user32.GetForegroundWindow()
            user32.SetForegroundWindow(handle)
        elif user32.GetForegroundWindow() == handle:
            user32.SetForegroundWindow(self.previous)


class Api:
    """Called by popup.html; underscore names stay hidden from the page."""

    def __init__(self, view, calls):
        self._view = view
        self._calls = calls

    def _run(self, coroutine):
        asyncio.run_coroutine_threadsafe(coroutine, self._view.loop)

    def _active(self, call_id, action, *args):
        def dispatch():
            v = self._view
            if call_id == v.call_id and v.session:
                action(v.session, *args)
        self._view.loop.call_soon_threadsafe(dispatch)

    def send_now(self, call_id, draft_id, picture_text=""):
        self._active(call_id, Conversation.submit, draft_id, True, picture_text)

    def pick_window(self, call_id, draft_id):
        self._active(call_id, Conversation.begin_picture, draft_id)

    def select_window(self, call_id, draft_id, index):
        self._active(call_id, Conversation.select_window, draft_id, index)

    def picture_preview(self, call_id, draft_id):
        # Return the exact PNG once. Never include it in repeated state updates.
        v = self._view
        session = v.session
        if session and v.call_id == call_id and v.draft_id == draft_id and v.state != "ended":
            image = session.screenshot
            if image:
                return base64.b64encode(image).decode("ascii")
        return ""

    def cancel_draft(self, call_id, draft_id):
        def cancel(session):
            if session.view.draft_id == draft_id:
                session.discard()
        self._active(call_id, cancel)

    def answer_question(self, call_id, request_id, option):
        self._active(call_id, Conversation.answer, request_id, option)

    def stop_speaking(self, call_id):
        self._active(call_id, Conversation.stop)

    def replay(self, call_id):
        self._active(call_id, Conversation.replay)

    def hold(self, call_id, pressed, sequence):
        def apply(session):
            # pywebview bridge callbacks can arrive out of order on separate threads.
            if sequence > session.view.hold_sequence:
                session.view.hold_sequence = sequence
                session.view.hold(pressed)
        self._active(call_id, apply)

    def speech_started(self, call_id):
        self._active(call_id, Conversation.speech_started)

    def speech_continues(self, call_id, draft_id):
        def extend(session):
            v = session.view
            if v.draft_id == draft_id and v.draft and v.mic_open and not v.held:
                session.schedule()
        self._active(call_id, extend)

    def playback(self, call_id, playing):
        def update():
            if call_id == self._view.call_id:
                self._view.playback(playing)
        self._view.loop.call_soon_threadsafe(update)

    def live_event(self, token, event):
        audio = self._view.api
        if audio:
            self._view.loop.call_soon_threadsafe(audio.receive, token, event)

    def refresh_voices(self):
        self._run(self._calls.voices(self._view.account))

    def set_account_voice(self, account, choice):
        self._run(self._calls.voices(account, choice))

    def preview_voice(self, provider, choice):
        self._run(self._calls.preview(provider, choice))

    def stop_preview(self):
        sample = self._calls.sample
        if sample:
            self._view.loop.call_soon_threadsafe(lambda: sample.cancelling() or sample.cancel())

    def manage_key(self):
        self._run(self._calls.key())

    def remove_key(self):
        self._run(self._calls.key(remove=True))

    def open_link(self, destination):
        urls = {
            "keys": "https://platform.openai.com/api-keys",
            "claim": "https://help.openai.com/en/articles/20001626-api-credits-benefit-for-eligible-chatgpt-subscriptions",
            "limits": "https://platform.openai.com/settings/organization/limits",
            "credits": "https://platform.openai.com/settings/organization/billing/credit-grants",
            "chatgpt": "https://chatgpt.com/",
        }
        if destination == "thread":
            url = self._view.link
            if self._view.thread and re.fullmatch(rf"t3-thread://v2/[\w-]+/{re.escape(self._view.thread)}", url):
                with suppress(OSError):
                    os.startfile(url)
                    return
            self._view.loop.call_soon_threadsafe(self._view.set, self._view.state, "Open this thread in T3 Code.")
        elif destination in urls:
            webbrowser.open(urls[destination])

    def test_microphone(self, call_id, test_id):
        self._run(self._calls.test_microphone(call_id, test_id))

    def toggle_mute(self):
        self._view.loop.call_soon_threadsafe(self._view.toggle_mute)

    def wake(self):
        self._view.loop.call_soon_threadsafe(self._view.wake.set)

    def hang_up(self):
        self._run(self._calls.hang_up())

    def audio_failed(self, call_id):
        async def stop_current():
            if call_id == self._view.call_id:
                await self._calls.hang_up("Audio disconnected. Check the microphone and call back.")

        self._run(stop_current())

    def call_back(self):
        self._run(self._calls.call_back())

    def choose_account(self, name):
        self._run(self._calls.choose_account(name))

    def remove_account(self, name):
        self._run(self._calls.remove_account(name))

    def add_account(self, name):
        self._run(self._calls.add_account(name))

    def list_threads(self):
        self._run(self._calls.load_threads())

    def switch_thread(self, thread):
        self._view.loop.call_soon_threadsafe(self._calls.switch_thread, thread)

    def change_setting(self, name, value):
        self._view.loop.call_soon_threadsafe(self._calls.change, name, value)

    def focusable(self, allow):
        self._view.focus.set(allow)

    def resize(self, width, height):
        """Fit the window to the popup and clip it to its rounded corners."""
        window = self._view.window
        x, y = window.x, window.y
        display = next((s for s in webview.screens if s.x <= x < s.x + s.width and s.y <= y < s.y + s.height),
                       webview.screens[0])
        left = max(display.x, min(x, display.x + display.width - width - 8))
        top = max(display.y, min(y, display.y + display.height - height - 8))
        window.resize(width, height)
        if (x, y) != (left, top):
            window.move(left, top)
        handle = window.native.Handle.ToInt64()
        scale = user32.GetDpiForWindow(handle) / 96
        corner = round(2 * RADIUS * scale)
        shape = gdi32.CreateRoundRectRgn(0, 0, round(width * scale) + 1, round(height * scale) + 1, corner, corner)
        user32.SetWindowRgn(handle, shape, True)

    def close(self):
        self._view.window.destroy()


def restrict_popup(window, view):
    """Grant only the local call's microphone request, without a WebView-wide media bypass."""
    # pywebview loads these assemblies when it creates the Windows form.
    from Microsoft.Web.WebView2.Core import CoreWebView2PermissionKind, CoreWebView2PermissionState

    def navigate(_, args):
        if args.Uri != window.real_url:
            args.Cancel = True

    def permission(sender, args):
        args.State = CoreWebView2PermissionState.Deny
        args.SavesInProfile = False
        if (view.opening_mic and args.PermissionKind == CoreWebView2PermissionKind.Microphone
                and sender.Source == window.real_url and urlsplit(args.Uri)[:2] == urlsplit(window.real_url)[:2]):
            args.State = CoreWebView2PermissionState.Allow

    def initialized(sender, args):
        if args.IsSuccess:
            sender.CoreWebView2.PermissionRequested += permission
            sender.CoreWebView2.FrameNavigationStarting += navigate

    browser = window.native.webview
    browser.NavigationStarting += navigate
    browser.CoreWebView2InitializationCompleted += initialized


def show_popup(view, calls, inbox):
    # Our own taskbar identity, so Windows groups the popup apart from Python and uses its icon.
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("T3Voice.Popup")
    loop = view.loop
    place = inbox.parent / "position.json"
    x, y = webview.screens[0].width - WIDTH - 20, 40
    position = read_json(place)
    if isinstance(position, list) and len(position) == 2 and all(isinstance(n, int) for n in position):
        saved_x, saved_y = position
        if any(screen.x <= saved_x < screen.x + screen.width - 40 and screen.y <= saved_y < screen.y + screen.height - 40
               for screen in webview.screens):
            x, y = saved_x, saved_y
    window = view.window = webview.create_window(
        "T3 Voice", str(Path(__file__).with_name("ui") / "popup.html"), js_api=Api(view, calls),
        width=WIDTH, height=120, x=x, y=y, min_size=(WIDTH, 40),
        frameless=True, easy_drag=True, on_top=True, resizable=False, background_color="#12171e", focus=False)

    def loaded():
        view.ready = True
        view.loop.call_soon_threadsafe(view.loaded.set)
        view.focus.set(False)
        set_icon(window)
        view.push()

    view.focus = Focus(window)
    window.events.before_show += lambda: restrict_popup(window, view)
    window.events.loaded += loaded
    window.events.moved += lambda x, y: write_json(place, [x, y])
    window.events.closed += lambda: setattr(view, "ready", False)
    worker = threading.Thread(target=loop.run_until_complete, args=(calls.watch(inbox),))
    worker.start()
    webview.settings["ALLOW_FILE_URLS"] = False
    os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = "--autoplay-policy=no-user-gesture-required"
    try:
        webview.start()
    finally:
        loop.call_soon_threadsafe(view.closed.set)
        worker.join()
