"""One explicit Windows Graphics Capture frame. No desktop, clipboard or files."""

import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import dataclass
from functools import cache
from io import BytesIO
import os
from time import monotonic, sleep


user = ct.WinDLL("user32")
dwm = ct.WinDLL("dwmapi")
enum_proc = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
user.EnumWindows.argtypes = [enum_proc, wt.LPARAM]
user.GetWindowThreadProcessId.argtypes = [wt.HWND, ct.POINTER(wt.DWORD)]
user.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ct.c_int]
user.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ct.c_int]
user.IsWindowVisible.argtypes = user.IsIconic.argtypes = [wt.HWND]
user.GetPhysicalCursorPos.argtypes = [ct.POINTER(wt.POINT)]
user.WindowFromPhysicalPoint.argtypes = [wt.POINT]
user.GetAncestor.argtypes = [wt.HWND, wt.UINT]
user.WindowFromPhysicalPoint.restype = user.GetAncestor.restype = wt.HWND
dwm.DwmGetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, wt.LPVOID, wt.DWORD]
EXCLUDED = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Credential Dialog Xaml Host"}
CHANGED = "Window changed or closed. Choose it again."


class CaptureError(RuntimeError):
    """Only these fixed, non-sensitive messages may appear in the popup."""


@cache
def _graphics_library():
    # Windows can still finish a frame-pool callback after the last WinRT apartment exits.
    # Keep the system DLL loaded for this process, even between independent screenshots.
    return ct.WinDLL("GraphicsCapture.dll", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32


@dataclass(frozen=True)
class Window:
    hwnd: int
    pid: int
    title: str
    rect: tuple[int, int, int, int]

    def locate(self, point: tuple[int, int], width: int, height: int) -> tuple[int, int]:
        left, top, right, bottom = self.rect
        x, y = point
        if not (left <= x < right and top <= y < bottom):
            raise CaptureError(CHANGED)
        return (x - left) * width // (right - left), (y - top) * height // (bottom - top)


def describe(hwnd: int) -> Window | None:
    if not hwnd or not user.IsWindowVisible(hwnd) or user.IsIconic(hwnd):
        return None
    pid, cloaked = wt.DWORD(), wt.DWORD()
    if not user.GetWindowThreadProcessId(hwnd, ct.byref(pid)) or pid.value == os.getpid():
        return None
    if dwm.DwmGetWindowAttribute(hwnd, 14, ct.byref(cloaked), ct.sizeof(cloaked)) or cloaked.value:
        return None
    name = ct.create_unicode_buffer(512)
    if not user.GetClassNameW(hwnd, name, len(name)) or name.value in EXCLUDED:
        return None
    if not user.GetWindowTextW(hwnd, name, len(name)) or not name.value.strip():
        return None
    try:
        return Window(hwnd, pid.value, name.value.strip(), bounds(hwnd))
    except CaptureError:
        return None


def choices() -> list[Window]:
    """Enumerate titles only when the user opens the picker. Never capture thumbnails."""
    windows = []

    @enum_proc
    def add(hwnd, _):
        if window := describe(hwnd):
            windows.append(window)
        return True

    user.EnumWindows(add, 0)
    return windows


def bounds(hwnd: int) -> tuple[int, int, int, int]:
    # DWMWA_EXTENDED_FRAME_BOUNDS and GetPhysicalCursorPos both use physical screen pixels.
    rect = wt.RECT()
    if dwm.DwmGetWindowAttribute(hwnd, 9, ct.byref(rect), ct.sizeof(rect)):
        raise CaptureError(CHANGED)
    return rect.left, rect.top, rect.right, rect.bottom


def pointed_window() -> tuple[Window, tuple[int, int]]:
    point = wt.POINT()
    if user.GetPhysicalCursorPos(ct.byref(point)):
        hwnd = user.WindowFromPhysicalPoint(point)
        if hwnd and (window := describe(user.GetAncestor(hwnd, 2))):  # GA_ROOT
            return window, (point.x, point.y)
    raise CaptureError("Point inside an open app window and try again.")


def encode(image, point: tuple[int, int] | None = None) -> bytes:
    """Keep the text legible and the PNG below T3's 10 MiB image limit."""
    from PIL import Image, ImageDraw

    if not image.getbbox():
        raise CaptureError("This window returned a blank picture. Choose another window.")
    width, height = image.size
    image.thumbnail((1800, 1800), Image.Resampling.LANCZOS)
    if point:
        x = min(image.width - 1, round(point[0] * image.width / width))
        y = min(image.height - 1, round(point[1] * image.height / height))
        draw = ImageDraw.Draw(image)
        # Contrasting outlines stay legible on both light and dark controls.
        for radius, color, weight in ((20, "#30111d", 8), (19, "#ffffff", 6), (18, "#ef104b", 4)):
            draw.ellipse((x - radius, y - radius, x + radius, y + radius), outline=color, width=weight)
    data = BytesIO()
    image.save(data, format="PNG", compress_level=3)
    return data.getvalue()


def _frame(target: Window, point: tuple[int, int] | None, current):
    from PIL import Image
    from winrt.windows.foundation import AsyncStatus
    from winrt.windows.graphics.capture import Direct3D11CaptureFramePool, GraphicsCaptureSession
    from winrt.windows.graphics.capture.interop import create_for_window
    from winrt.windows.graphics.directx import DirectXPixelFormat
    from winrt.windows.graphics.directx.direct3d11.interop import create_direct3d11_device
    from winrt.windows.graphics.imaging import SoftwareBitmap
    from winrt.windows.storage.streams import Buffer

    if not GraphicsCaptureSession.is_supported():
        raise CaptureError("Windows capture is unavailable on this device.")
    if not current() or describe(target.hwnd) != target:
        raise CaptureError(CHANGED)
    item = create_for_window(target.hwnd)
    size = item.size
    width, height = size.width, size.height
    if min(width, height) < 1 or width * height > 32_000_000:
        raise CaptureError("Resize this window and try again.")
    if point:
        point = target.locate(point, width, height)

    fmt = DirectXPixelFormat.B8_G8_R8_A8_UINT_NORMALIZED
    with create_direct3d11_device() as device, Direct3D11CaptureFramePool.create_free_threaded(device, fmt, 1, size) as pool:
        with pool.create_capture_session(item) as session:
            session.is_cursor_capture_enabled = False
            if not current() or describe(target.hwnd) != target:
                raise CaptureError(CHANGED)
            session.start_capture()
            deadline = monotonic() + 2
            while (frame := pool.try_get_next_frame()) is None:
                if not current():
                    raise CaptureError(CHANGED)
                if monotonic() >= deadline:
                    raise CaptureError("No picture received. Make sure the window is open.")
                sleep(.01)
            with frame:
                if (frame.content_size.width, frame.content_size.height) != (width, height):
                    raise CaptureError(CHANGED)
                copy = SoftwareBitmap.create_copy_from_surface_async(frame.surface)
                if copy.wait(2) == AsyncStatus.STARTED:
                    copy.cancel()
                    raise CaptureError("The screenshot timed out. Try again.")
                with copy.get_results() as bitmap:
                    buffer = Buffer(width * height * 4)
                    bitmap.copy_to_buffer(buffer)

    if not current() or describe(target.hwnd) != target:
        raise CaptureError(CHANGED)
    return Image.frombytes("RGB", (width, height), bytes(buffer), "raw", "BGRX"), point


def capture(target: Window, point: tuple[int, int] | None = None, current=lambda: True) -> bytes:
    """Run on a worker thread and close the capture before encoding or displaying the preview."""
    try:
        from winrt.runtime import ApartmentType, init_apartment, uninit_apartment

        _graphics_library()
        init_apartment(ApartmentType.MULTI_THREADED)
        try:
            image, marker = _frame(target, point, current)
        finally:
            uninit_apartment()
        return encode(image, marker)
    except CaptureError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, ImportError, AttributeError, BufferError):
        raise CaptureError("Cannot capture this window. Check Windows access or choose another.") from None
