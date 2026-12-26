"""What the person does: each key, click and turn of the wheel, and the window it is for. Moving the mouse is none.

Windows sends a copy of the input here (raw input), so unlike with the hooks in person.py nothing of theirs waits for
us, and a watch can stay open for as long as an agent works. As there, all that doesn't carry our own mark is theirs.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import threading
from collections.abc import Callable

from overshoulder.driver import background as bg
from overshoulder.driver import windows as w
from overshoulder.driver.input import is_ours
from overshoulder.driver.person import MODIFIER_KEYS, VK_CONTROL, VK_MENU, switches_window

log = logging.getLogger(__name__)

WM_INPUT, WM_QUIT = 0x00FF, 0x0012
HWND_MESSAGE = -3
RID_INPUT = 0x10000003
RIDEV_INPUTSINK = 0x100  # also while other programs are in front
MOUSE, KEYBOARD = (0x01, 0x02), (0x01, 0x06)  # usage page and usage
CLICKED = 0x0155  # a button of the mouse that went down
PRESSED = CLICKED | 0x0C00  # or the wheel
KEY_UP = 0x01

user32 = ctypes.WinDLL("user32", use_last_error=True)


class _DEVICE(ctypes.Structure):
    _fields_ = [("page", wt.USHORT), ("usage", wt.USHORT), ("flags", wt.DWORD), ("hwnd", wt.HWND)]


class _HEADER(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("size", wt.DWORD), ("device", wt.HANDLE), ("wparam", wt.WPARAM)]


class _MOUSE(ctypes.Structure):
    _fields_ = [("flags", wt.USHORT), ("_", wt.USHORT), ("buttons", wt.USHORT), ("data", wt.USHORT),
                ("raw", wt.ULONG), ("x", wt.LONG), ("y", wt.LONG), ("extra", wt.ULONG)]


class _KEYBOARD(ctypes.Structure):
    _fields_ = [("scan", wt.USHORT), ("flags", wt.USHORT), ("_", wt.USHORT), ("vk", wt.USHORT),
                ("message", wt.UINT), ("extra", wt.ULONG)]


class _BODY(ctypes.Union):
    _fields_ = [("mouse", _MOUSE), ("keyboard", _KEYBOARD)]


class RAWINPUT(ctypes.Structure):
    _fields_ = [("header", _HEADER), ("body", _BODY)]


user32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(_DEVICE), wt.UINT, wt.UINT]
user32.GetRawInputData.argtypes = [wt.LPARAM, wt.UINT, ctypes.c_void_p, ctypes.POINTER(wt.UINT), wt.UINT]
user32.GetRawInputData.restype = wt.UINT
user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, *[ctypes.c_int] * 4, wt.HWND, wt.HMENU,
                                   wt.HINSTANCE, wt.LPVOID]
user32.CreateWindowExW.restype = wt.HWND
user32.DestroyWindow.argtypes = [wt.HWND]
user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]


def _held(vk: int) -> bool:
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def window_of(raw: RAWINPUT, held: Callable[[int], bool] = _held) -> int:
    """The top-level window that a key or click of the person is for. 0 if it is ours, or does nothing in a window."""
    if raw.header.type == 0:
        if not raw.body.mouse.buttons & PRESSED or is_ours(raw.body.mouse.extra):
            return 0
        at = wt.POINT()
        user32.GetCursorPos(ctypes.byref(at))
        hwnd = w.window_at(at.x, at.y)
        return 0 if w.unseen(hwnd) else hwnd  # that one is on top for a pen, and the click comes again (unseen.py)
    key = raw.body.keyboard
    if raw.header.type != 1 or key.flags & KEY_UP or is_ours(key.extra) or key.vk in MODIFIER_KEYS \
            or switches_window(key.vk, held(VK_MENU), held(VK_CONTROL)):
        return 0
    return bg.persons_window()


class Acts:
    """Calls each did(window, scrolled) that watches, on a thread of its own, for everything the person does. Whoever
    comes when nobody watches gets a new thread and list, so that nothing from before reaches them."""

    def __init__(self):
        self._lock = threading.Lock()
        self._told: list[Callable[[int, bool], None]] = []
        self._tid = 0

    def watch(self, did: Callable[[int, bool], None]) -> Callable[[], None] | None:
        """Returns how to end it, or None if Windows doesn't let us watch."""
        with self._lock:
            self._told.append(did)
            if len(self._told) == 1:
                ready = threading.Event()
                threading.Thread(target=self._run, args=(ready, self._told), name="overshoulder-acts",
                                 daemon=True).start()
                ready.wait(5)
            if not self._tid:
                self._told.remove(did)
                return None
        return lambda: self._end(did)

    def _end(self, did: Callable[[int, bool], None]) -> None:
        with self._lock:
            if did in self._told:
                self._told.remove(did)
                if not self._told:
                    user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
                    self._tid, self._told = 0, []

    def _run(self, ready: threading.Event, told: list[Callable[[int, bool], None]]) -> None:
        hwnd = user32.CreateWindowExW(0, "Static", None, 0, 0, 0, 0, 0, HWND_MESSAGE, None, None, None)
        devices = (_DEVICE * 2)(*(_DEVICE(*kind, RIDEV_INPUTSINK, hwnd) for kind in (MOUSE, KEYBOARD)))
        try:
            if not hwnd or not user32.RegisterRawInputDevices(devices, 2, ctypes.sizeof(_DEVICE)):
                log.warning("cannot watch for the person's clicks and keys (error %s)", ctypes.get_last_error())
                return
            self._tid = w.kernel32.GetCurrentThreadId()
            ready.set()
            msg, raw = wt.MSG(), RAWINPUT()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_INPUT:
                    size = wt.UINT(ctypes.sizeof(raw))
                    if user32.GetRawInputData(msg.lParam, RID_INPUT, ctypes.byref(raw), ctypes.byref(size),
                                              ctypes.sizeof(_HEADER)) != 0xFFFFFFFF:
                        self._tell(raw, told)
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            ready.set()
            if hwnd:
                user32.DestroyWindow(hwnd)

    @staticmethod
    def _tell(raw: RAWINPUT, told: list[Callable[[int, bool], None]]) -> None:
        try:
            if hwnd := window_of(raw):
                scrolled = raw.header.type == 0 and not raw.body.mouse.buttons & CLICKED
                for did in list(told):
                    did(hwnd, scrolled)
        except Exception:  # the next one still counts
            log.exception("could not tell what the person did")


acts = Acts()
