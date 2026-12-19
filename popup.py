"""Windows popup, its state, and the WebView2 bridge."""
import asyncio
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
import threading
from time import time
from urllib.parse import urlsplit

import webview

from local_state import read_json, write_json


POPUP_TIMEOUT = 30


def device_name(label):
    label = re.sub(r"^(Standaard|Default) - ", "", label)
    label = re.sub(r" \([0-9a-f]{4}:[0-9a-f]{4}\)$", "", label)
    return re.sub(r"^Microphone \((.*)\)$", r"\1", label)


SETTINGS = {  # name: (default, step, lowest, highest)
    "quiet": (3.0, 0.5, 0.5, 10.0),  # seconds without new words that end a sentence
    "idle": (2.0, 0.5, 0.5, 30.0),   # minutes of listening without speech before hanging up
    "wait": (3.0, 1.0, 1.0, 60.0),   # minutes to wait for a T3 answer before leaving it in T3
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
            "voice": "", "mic": "", "appearance": "system", "light": "t3", "dark": "t3", "sleep": "off"}
        self.voices = []
        self.mics = []
        self.thread = ""
        self.threads = None
        self.thread_error = ""
        self.muted = False
        self.opening_mic = False
        self.asleep = True
        self.live = False
        self.t0 = self.t1 = None
        self.live_changed = asyncio.Event()
        self.wake = asyncio.Event()  # the user may start talking: speech heard or the microphone unmuted
        self.closed = asyncio.Event()
        self.loaded = asyncio.Event()

    def set(self, state, note=""):
        now = time() * 1000
        if state == "connecting" and self.state != "connecting":
            self.t0 = self.t1 = None
        elif state == "listening":
            self.t0 = self.t0 or now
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
                raise RuntimeError("The T3 Voice window is closed.")
            await asyncio.to_thread(self.window.evaluate_js,
                                    f"Promise.resolve().then(() => {code}).catch(e => ({{voiceError: String(e)}}))", resolve)
            value = await result
        if isinstance(value, dict) and "voiceError" in value:
            raise RuntimeError(value["voiceError"])
        return value

    async def start_audio(self):
        self.opening_mic = True
        try:
            opened = await self.js(f"start({json.dumps(self.muted)}, {json.dumps(self.settings['mic'])})")
        finally:
            self.opening_mic = False
        labels = opened["mics"]
        self.mics = [dict(id=name, label=device_name(name)) for name in labels if name and labels.count(name) == 1]
        if opened["device"] is None:
            self.device = ""
            raise RuntimeError("Choose an available microphone in Settings, then call back.")
        self.device = device_name(opened["device"])

    async def stop_audio(self):
        if self.ready:
            try:
                await asyncio.wait_for(self.js("hangUp()"), 3)
            except (TimeoutError, RuntimeError, webview.errors.WebViewException):
                # A stuck renderer must not keep recording an ended call.
                self.ready = False
                self.window.destroy()

    def toggle_mute(self):
        self.muted = not self.muted
        if not self.muted:
            self.wake.set()
        self.push()

    def push(self):
        if self.ready:
            data = dict(state=self.state, note=self.note, title=self.title, account=self.account,
                        accounts=[dict(name=name, limited=name in self.limited) for name in self.accounts],
                        device=self.device, muted=self.muted, asleep=self.asleep, t0=self.t0, t1=self.t1,
                        settings=self.settings, ranges=SETTINGS, voices=self.voices, mics=self.mics,
                        thread=self.thread, threads=self.threads, threadError=self.thread_error)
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

    def toggle_mute(self):
        self._view.loop.call_soon_threadsafe(self._view.toggle_mute)

    def wake(self):
        self._view.loop.call_soon_threadsafe(self._view.wake.set)

    def hang_up(self):
        self._run(self._calls.hang_up())

    def audio_failed(self):
        self._run(self._calls.hang_up("Audio disconnected. Check the microphone and call back."))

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
        window.resize(width, height)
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
