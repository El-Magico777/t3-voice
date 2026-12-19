"""Windows-only credential storage and opt-in keyboard controls for the popup."""

import asyncio
import ctypes as ct
from ctypes import wintypes as wt

from local_state import VoiceError


class Credential(ct.Structure):
    _fields_ = [
        ("Flags", wt.DWORD), ("Type", wt.DWORD), ("TargetName", wt.LPWSTR),
        ("Comment", wt.LPWSTR), ("LastWritten", wt.FILETIME), ("CredentialBlobSize", wt.DWORD),
        ("CredentialBlob", ct.c_void_p), ("Persist", wt.DWORD), ("AttributeCount", wt.DWORD),
        ("Attributes", ct.c_void_p), ("TargetAlias", wt.LPWSTR), ("UserName", wt.LPWSTR),
    ]


class Prompt(ct.Structure):
    _fields_ = [("size", wt.DWORD), ("parent", wt.HWND), ("message", wt.LPCWSTR),
                ("caption", wt.LPCWSTR), ("banner", wt.HANDLE)]


TARGET = "T3 Voice/OpenAI API"
GENERIC = 1
NOT_FOUND = 1168
vault = ct.WinDLL("advapi32", use_last_error=True)
vault.CredReadW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.POINTER(ct.POINTER(Credential))]
vault.CredWriteW.argtypes = [ct.POINTER(Credential), wt.DWORD]
vault.CredDeleteW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD]
vault.CredFree.argtypes = [ct.c_void_p]
vault.CredFree.restype = None
ask = ct.WinDLL("credui").CredUIPromptForCredentialsW
ask.argtypes = [ct.POINTER(Prompt), wt.LPCWSTR, ct.c_void_p, wt.DWORD, wt.LPWSTR, wt.ULONG,
                wt.LPWSTR, wt.ULONG, ct.POINTER(wt.BOOL), wt.DWORD]
ask.restype = wt.DWORD


def api_key(*, check_only=False):
    """Only call with check_only=False for an explicitly selected API session."""
    pointer = ct.POINTER(Credential)()
    if not vault.CredReadW(TARGET, GENERIC, 0, ct.byref(pointer)):
        if ct.get_last_error() == NOT_FOUND:
            return None
        raise VoiceError("Cannot access Windows Credential Manager.")
    credential = pointer.contents
    try:
        if check_only:
            return bool(credential.CredentialBlobSize)
        return ct.wstring_at(credential.CredentialBlob, credential.CredentialBlobSize // 2)
    finally:
        ct.memset(credential.CredentialBlob, 0, credential.CredentialBlobSize)
        vault.CredFree(pointer)


def remove_key():
    if not vault.CredDeleteW(TARGET, GENERIC, 0) and ct.get_last_error() != NOT_FOUND:
        raise VoiceError("Cannot remove the saved key from Windows Credential Manager.")


def prompt_key(handle):
    """Keep the secret in a native masked field, outside the WebView and Python's JS bridge."""
    prompt = Prompt(ct.sizeof(Prompt), handle,
                    "Paste your OpenAI project key in the password field. Saving replaces the key on this PC.",
                    "T3 Voice · OpenAI API", None)
    name = ct.create_unicode_buffer("OpenAI API", 514)
    password = ct.create_unicode_buffer(257)
    try:
        # GENERIC_CREDENTIALS, ALWAYS_SHOW_UI, DO_NOT_PERSIST, KEEP_USERNAME
        result = ask(ct.byref(prompt), TARGET, None, 0, name, len(name), password,
                     len(password), ct.byref(wt.BOOL(False)), 0x40000 | 0x80 | 0x2 | 0x100000)
        if result == 1223:  # ERROR_CANCELLED
            return False
        if result:
            raise VoiceError("Windows could not open the credential prompt.")
        length = len(password.value)
        if not 16 <= length < 256 or not password.value.startswith("sk-") or any(
                not 33 <= ord(c) <= 126 for c in password.value):
            raise VoiceError("Check the project key and try again.")
        saved = Credential(Type=GENERIC, TargetName=TARGET, CredentialBlobSize=length * 2,
                           CredentialBlob=ct.addressof(password), Persist=2, UserName="OpenAI API")
        if not vault.CredWriteW(ct.byref(saved), 0):
            raise VoiceError("Cannot save the key in Windows Credential Manager.")
        return True
    finally:
        ct.memset(password, 0, ct.sizeof(password))


user32 = ct.WinDLL("user32")
user32.GetForegroundWindow.restype = wt.HWND
user32.GetAsyncKeyState.restype = ct.c_short
user32.PeekMessageW.argtypes = [ct.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
HOTKEY = 0x0312
MODIFIERS = 0x4000 | 0x2 | 0x1  # no repeat, Ctrl, Alt
KEYS = {"shortcut": ord("V"), "ptt": 0x20, "point": ord("P")}
POINT_HOLD_SECONDS = .25


async def keyboard(view):
    """Register on the asyncio thread, so the non-activating popup keeps keyboard focus elsewhere."""
    registered, failed = set(), set()
    msg = wt.MSG()
    loop = asyncio.get_running_loop()
    talk_at = None
    held = None
    try:
        while not view.closed.is_set():
            wanted = {name for name in KEYS if view.settings[name] == "on"}
            if not view.live:
                wanted.discard("point")
            failed.intersection_update(wanted)
            for name in registered - wanted:
                user32.UnregisterHotKey(None, KEYS[name])
                registered.remove(name)
            for name in wanted - registered - failed:
                if user32.RegisterHotKey(None, KEYS[name], MODIFIERS, KEYS[name]):
                    registered.add(name)
                else:
                    failed.add(name)
            error = " · ".join(f"Ctrl+Alt+{'Space' if k == 'ptt' else chr(KEYS[k])} unavailable" for k in sorted(failed))
            if view.hotkey_error != error:
                view.hotkey_error = error
                view.push()
            while user32.PeekMessageW(ct.byref(msg), None, HOTKEY, HOTKEY, 1):
                if msg.wParam == KEYS["shortcut"] and "shortcut" in registered and view.ready:
                    view.post({"action": "openThreads"})
                if held or not view.live or not view.session or view.held:
                    continue
                if msg.wParam == KEYS["ptt"] and "ptt" in registered:
                    held = (user32.GetForegroundWindow(), view.call_id, "ptt")
                    view.hold(True)
                elif msg.wParam == KEYS["point"] and "point" in registered:
                    hwnd = user32.GetForegroundWindow()
                    talk_at = loop.time() + POINT_HOLD_SECONDS
                    if view.session.begin_picture(view.draft_id, point=True):
                        held = (hwnd, view.call_id, "point")
            if held:
                hwnd, call_id, key = held
                if (hwnd != user32.GetForegroundWindow() or key not in registered or view.call_id != call_id or
                        not all(user32.GetAsyncKeyState(vk) & 0x8000 for vk in (0x11, 0x12, KEYS[key]))):
                    if view.call_id == call_id and view.session:
                        if key == "point":
                            view.session.release_point()
                        else:
                            view.hold(False)
                    held = None
                elif key == "point" and talk_at is not None and loop.time() >= talk_at:
                    # Check the physical keys first. A delayed poll must never turn a tap into a hold.
                    talk_at = None
                    if view.session:
                        view.session.talk_at_point()
            await asyncio.sleep(.025 if held else .04 if registered else .25)
    finally:
        for name in registered:
            user32.UnregisterHotKey(None, KEYS[name])
