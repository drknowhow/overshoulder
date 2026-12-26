"""A pen of the agent's own, for windows that take no mouse messages.

WinUI 3 apps such as Paint show their content in a window that ignores posted mouse messages. Windows can make a pen
for a program (CreateSyntheticPointerDevice). What it does is input of its own: the person's mouse pointer stays where
it is, and their keys go on to their window. While it draws, Windows may hide their pointer until they move the mouse.

Measured on Windows Server 2025 with Paint 11.2609 and a WinUI 3 canvas, while someone typed 228 letters in another
window: a pen press brings its window in front, as a click does, and up to 201 of the letters went astray. With
WS_EX_NOACTIVATE on the window during the stroke it stayed behind, and none did.

The pen lands on whatever is on top at a point, so the window must not be covered there. A pen cannot reach a window
on another desktop either. A window that has just opened can miss a stroke: 9 of 12 right after it showed, none of 12
when it had been open 1.5 s longer.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wt
import time
from collections.abc import Callable, Iterator

from overshoulder.driver import input as inp
from overshoulder.driver import windows as w
from overshoulder.driver.background import (
    GWL_EXSTYLE,
    WS_EX_NOACTIVATE,
    WS_EX_TOOLWINDOW,
    BackgroundUnsupported,
    NoAnswer,
    answers,
)

user32 = ctypes.WinDLL("user32", use_last_error=True)

# The windows in which WinUI 3 shows an app's content.
WINUI = frozenset({"Microsoft.UI.Content.DesktopChildSiteBridge", "InputSiteWindowClass"})
PT_PEN, FEEDBACK_NONE, PEN_MASK_PRESSURE, PRESSURE = 3, 3, 1, 512
IN_RANGE, IN_CONTACT = 0x2, 0x4
DOWN, UPDATE, UP = 0x10000 | IN_RANGE | IN_CONTACT, 0x20000 | IN_RANGE | IN_CONTACT, 0x40000
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, GW_OWNER = 76, 77, 4
WS_EX_APPWINDOW = 0x00040000
STEPS, STEP_S = 20, 0.01
SETTLE_S = 0.3  # how long after a stroke the app may still bring its window in front for it
BUSY_S = 2.0  # how long a busy app is waited for before that
COVERED = ("another window covers this one there, and the pen reaches only what can be seen; the person can move that "
           "window away")


class POINTER_INFO(ctypes.Structure):
    _fields_ = [("pointerType", ctypes.c_uint32), ("pointerId", ctypes.c_uint32), ("frameId", ctypes.c_uint32),
                ("pointerFlags", ctypes.c_uint32), ("sourceDevice", wt.HANDLE), ("hwndTarget", wt.HWND),
                ("ptPixelLocation", wt.POINT), ("ptHimetricLocation", wt.POINT), ("ptPixelLocationRaw", wt.POINT),
                ("ptHimetricLocationRaw", wt.POINT), ("dwTime", wt.DWORD), ("historyCount", ctypes.c_uint32),
                ("InputData", ctypes.c_int32), ("dwKeyStates", wt.DWORD), ("PerformanceCount", ctypes.c_uint64),
                ("ButtonChangeType", ctypes.c_uint32)]


class POINTER_PEN_INFO(ctypes.Structure):
    _fields_ = [("pointerInfo", POINTER_INFO), ("penFlags", ctypes.c_uint32), ("penMask", ctypes.c_uint32),
                ("pressure", ctypes.c_uint32), ("rotation", ctypes.c_uint32), ("tiltX", ctypes.c_int32),
                ("tiltY", ctypes.c_int32)]


class POINTER_TOUCH_INFO(ctypes.Structure):
    _fields_ = [("pointerInfo", POINTER_INFO), ("touchFlags", ctypes.c_uint32), ("touchMask", ctypes.c_uint32),
                ("rcContact", wt.RECT), ("rcContactRaw", wt.RECT), ("orientation", ctypes.c_uint32),
                ("pressure", ctypes.c_uint32)]


class _POINTER(ctypes.Union):
    _fields_ = [("touchInfo", POINTER_TOUCH_INFO), ("penInfo", POINTER_PEN_INFO)]  # the larger one gives the size


class POINTER_TYPE_INFO(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_uint32), ("u", _POINTER)]


user32.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]
user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.GetWindow.argtypes = [wt.HWND, wt.UINT]
user32.GetWindow.restype = wt.HWND
if hasattr(user32, "CreateSyntheticPointerDevice"):  # since Windows 10 1809
    user32.CreateSyntheticPointerDevice.argtypes = [ctypes.c_uint32, wt.ULONG, ctypes.c_uint32]
    user32.CreateSyntheticPointerDevice.restype = wt.HANDLE
    user32.InjectSyntheticPointerInput.argtypes = [wt.HANDLE, ctypes.POINTER(POINTER_TYPE_INFO), ctypes.c_uint32]
    user32.InjectSyntheticPointerInput.restype = wt.BOOL
    user32.DestroySyntheticPointerDevice.argtypes = [wt.HANDLE]


def is_for(hwnd: int) -> bool:
    """Whether the pen is the way to click and draw in this window."""
    return w.class_name(hwnd) in WINUI


def tap(top: int, x: int, y: int, count: int = 1) -> None:
    """Tap at a screen point in `top`, `count` times."""
    with _pen(top, [(x, y)]) as send:
        for k in range(count):
            time.sleep(0.05 * bool(k))
            send(x, y, DOWN)
            time.sleep(0.03)
            send(x, y, UP)


def drag(top: int, x0: int, y0: int, x1: int, y1: int, abort: Callable[[], object] | None = None) -> None:
    """Draw from (x0, y0) to (x1, y1) in `top`. If abort raises on the way, the app sees the stroke canceled."""
    path = inp.drag_path(x0, y0, x1, y1, STEPS)
    with _pen(top, [(x0, y0), *path]) as send:
        send(x0, y0, DOWN)
        for x, y in path:
            time.sleep(STEP_S)
            if abort:
                abort()
            send(x, y, UPDATE)
        time.sleep(STEP_S)
        send(x1, y1, UP)


@contextlib.contextmanager
def _pen(top: int, points: list[tuple[int, int]]) -> Iterator[Callable[[int, int, int], None]]:
    """A pen for one stroke or tap through these points, as send(x, y, flags). An error within takes it away in the
    middle of the stroke. That is what cancels one: the flag for it came out as an ordinary end (measured)."""
    if not hasattr(user32, "CreateSyntheticPointerDevice"):
        raise BackgroundUnsupported("this Windows version has no pen for programs")
    if user32.GetSystemMetrics(SM_XVIRTUALSCREEN) or user32.GetSystemMetrics(SM_YVIRTUALSCREEN):
        raise BackgroundUnsupported("the pen is not used while a monitor lies left of the main one or above it")
    if not (device := user32.CreateSyntheticPointerDevice(PT_PEN, 1, FEEDBACK_NONE)):
        raise BackgroundUnsupported(f"Windows gives no pen (error {ctypes.get_last_error()})")
    sent = False

    def send(x: int, y: int, flags: int) -> None:
        nonlocal sent
        if flags == DOWN and w.window_at(x, y) != top:  # the person may have moved one there since
            raise NoAnswer(COVERED) if sent else BackgroundUnsupported(COVERED)
        info = POINTER_TYPE_INFO(type=PT_PEN)
        info.penInfo.pointerInfo.pointerType = PT_PEN
        info.penInfo.pointerInfo.pointerFlags = flags
        info.penInfo.pointerInfo.ptPixelLocation = wt.POINT(x, y)
        info.penInfo.penMask, info.penInfo.pressure = PEN_MASK_PRESSURE, PRESSURE * bool(flags & IN_CONTACT)
        with inp.injecting():
            ok = user32.InjectSyntheticPointerInput(device, ctypes.byref(info), 1)
        if not ok:
            why = f"Windows refused the pen (error {ctypes.get_last_error()})"
            raise NoAnswer(f"{why} on the way") if sent else BackgroundUnsupported(why)
        sent = True

    try:
        with _stays_behind(top):
            if any(w.window_at(x, y) != top for x, y in points):
                raise BackgroundUnsupported(COVERED)
            try:
                yield send
            except BaseException:
                with inp.injecting():
                    user32.DestroySyntheticPointerDevice(device)
                device = None
                raise
            finally:
                if sent:  # an app that is busy takes the press later, and comes in front then
                    answers(top, BUSY_S)
                    time.sleep(SETTLE_S)
    finally:
        if device:
            user32.DestroySyntheticPointerDevice(device)


@contextlib.contextmanager
def _stays_behind(top: int) -> Iterator[None]:
    """Meanwhile a press in the window does not bring it in front. Such a window has no button in the taskbar unless it
    asks for one, and Paint's went away for each stroke."""
    before = user32.GetWindowLongPtrW(top, GWL_EXSTYLE)
    if before & WS_EX_NOACTIVATE:
        yield
        return
    ours = WS_EX_NOACTIVATE
    if not before & (WS_EX_TOOLWINDOW | WS_EX_APPWINDOW) and not user32.GetWindow(top, GW_OWNER):
        ours |= WS_EX_APPWINDOW
    try:
        user32.SetWindowLongPtrW(top, GWL_EXSTYLE, before | ours)
        if not user32.GetWindowLongPtrW(top, GWL_EXSTYLE) & WS_EX_NOACTIVATE:
            raise BackgroundUnsupported("its window can't be kept from coming in front")
        yield
    finally:  # only these bits: the app may have changed others
        user32.SetWindowLongPtrW(top, GWL_EXSTYLE, user32.GetWindowLongPtrW(top, GWL_EXSTYLE) & ~ours)
