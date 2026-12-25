"""Telling the person's mouse and keyboard apart from ours.

Low-level hooks see every input event with a flag on injected ones (LLKHF_INJECTED / LLMHF_INJECTED), so
they separate the person from SendInput exactly. Windows' last-input clock cannot do that while we are
typing, because our own keys keep resetting it. The watchdog runs these hooks all the time; the gateway
opens a PersonWatch only while it acts.

Windows holds each event back until every hook has seen it. The gateway is busy while it acts, and hundreds of
mouse moves a second waiting for it would make the pointer stutter. So while the person may be working too,
the watch has no mouse hook (mouse=False) and asks for the state of the buttons instead.

A person who works on this PC through a remote-control app also shows up as injected input. So a PersonWatch
takes every key and button that does not carry our own mark (input.OURS) for theirs.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import os
import threading
import time
from collections.abc import Callable
from typing import NamedTuple

from overshoulder.driver import windows as w
from overshoulder.driver.input import OURS

log = logging.getLogger(__name__)

WH_KEYBOARD_LL, WH_MOUSE_LL = 13, 14
LLKHF_INJECTED, LLMHF_INJECTED, LLKHF_ALTDOWN = 0x10, 0x01, 0x20
WM_QUIT = 0x0012
KEY_DOWN = (0x0100, 0x0104)  # WM_KEYDOWN, WM_SYSKEYDOWN
BUTTON_DOWN = (0x0201, 0x0204, 0x0207, 0x020B)  # left, right, middle, side
BUTTONS = (0x01, 0x02, 0x04, 0x05, 0x06)  # their virtual keys
WM_MOUSEMOVE = 0x0200
VK_TAB, VK_CONTROL, VK_ESCAPE, VK_LWIN, VK_RWIN = 0x09, 0x11, 0x1B, 0x5B, 0x5C
HOLD_S = 0.2  # how long a key they press may wait for us; after 0.3 s Windows delivers it without the hook

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD]
user32.SetWindowsHookExW.restype = wt.HHOOK
user32.CallNextHookEx.argtypes = [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.UnhookWindowsHookEx.argtypes = [wt.HHOOK]
user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
kernel32.GetModuleHandleW.restype = wt.HMODULE


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wt.DWORD), ("scanCode", wt.DWORD), ("flags", wt.DWORD), ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", wt.POINT), ("mouseData", wt.DWORD), ("flags", wt.DWORD), ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


def physical_key(lparam) -> bool:
    return not ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents.flags & LLKHF_INJECTED


def physical_mouse(lparam) -> bool:
    return not ctypes.cast(lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents.flags & LLMHF_INJECTED


def wait_answering(done: Callable[[], object], timeout_s: float = HOLD_S) -> bool:
    """Wait until done(), on a thread that may have a hook. What is waited for may press a key of ours, which
    Windows shows to that hook first; a thread that only waited would keep both waiting for each other."""
    end, msg = time.monotonic() + timeout_s, wt.MSG()
    while not done():
        if time.monotonic() >= end:
            return False
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # lets in the calls of this thread's hook
        time.sleep(0.001)
    return True


class Press(NamedTuple):
    """A mouse press: the top-level window under it, and when (time.monotonic())."""
    hwnd: int
    pid: int
    program: str  # described at once: a menu is gone when it has been clicked
    at: float


def press_at(x: int, y: int) -> Press:
    hwnd = w.window_at(x, y)
    pid = w.pid_of(hwnd)
    return Press(hwnd, pid, w.program_of(pid), time.monotonic())


def switches_window(vk: int, alt: bool, ctrl: bool) -> bool:
    """Whether a key is one the person changes windows with: a Windows key, Alt+Tab, Alt+Esc, Ctrl+Esc."""
    return vk in (VK_LWIN, VK_RWIN) or (vk == VK_TAB and alt) or (vk == VK_ESCAPE and (alt or ctrl))


class PersonWatch:
    """While open, `seen` turns true on any mouse or keyboard event of the person, and `moved` on one of the mouse.

    `pressed` is their last mouse press, and `switched_at` when they last pressed a key that changes windows
    (time.monotonic(), 0 for never). on_press runs on every key and button they press, before Windows hands
    it to a window. With mouse=False only the keys do all that, and look_for_press() finds the presses.

    The hooks live on their own thread with a message loop, for as long as the watch is open. `ok` is
    false if they could not be installed; then only the watchdog's pause can tell.
    """

    def __init__(self, on_press: Callable[[], None] | None = None, mouse: bool = True):
        self.mouse = mouse
        self.seen = self.moved = False
        self.pressed: Press | None = None
        self.switched_at = 0.0
        self.ok = False
        self._on_press = on_press
        self._down = False
        self._tid = 0
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> PersonWatch:
        self._thread = threading.Thread(target=self._run, name="person-watch", daemon=True)
        self._thread.start()
        self._ready.wait(2.0)
        return self

    def __exit__(self, *exc) -> bool:
        if self._tid:
            user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
        if self._thread is not None:
            self._thread.join(2.0)
        return False

    def _key(self, message: int, lparam) -> None:
        k = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
        if k.dwExtraInfo == OURS:
            return
        self.seen = True
        if message in KEY_DOWN:
            if self._on_press:
                self._on_press()
            if switches_window(k.vkCode, bool(k.flags & LLKHF_ALTDOWN),
                               bool(user32.GetAsyncKeyState(VK_CONTROL) & 0x8000)):
                self.switched_at = time.monotonic()

    def _mouse(self, message: int, lparam) -> None:
        m = ctypes.cast(lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
        if m.dwExtraInfo == OURS or (message == WM_MOUSEMOVE and not physical_mouse(lparam)):
            return  # an injected move may be our own SetCursorPos, which carries no mark
        if message in BUTTON_DOWN:
            self.pressed = press_at(m.pt.x, m.pt.y)
        self.seen = self.moved = True
        if message in BUTTON_DOWN and self._on_press:
            self._on_press()

    def look_for_press(self) -> None:
        """Whether a mouse button went down since the last call: note where. Only for a watch without a mouse
        hook, while nothing of ours presses one."""
        states = [user32.GetAsyncKeyState(vk) for vk in BUTTONS]  # all of them: asking resets "since last asked"
        down = any(s & 0x8000 for s in states)
        if any(s & 1 for s in states) or down and not self._down:
            p = wt.POINT()
            user32.GetCursorPos(ctypes.byref(p))
            press = press_at(p.x, p.y)
            if press.pid != os.getpid():  # a click on our own question takes the person nowhere
                self.pressed = press
        self._down = down

    def _run(self) -> None:
        def hook(look):
            @HOOKPROC
            def proc(n, wparam, lparam):
                try:
                    if n == 0:
                        look(wparam, lparam)
                except Exception:  # their input goes on whatever happens here
                    log.exception("the watch for the person's input failed")
                return user32.CallNextHookEx(None, n, wparam, lparam)
            return proc

        keys, mouse = hook(self._key), hook(self._mouse)

        msg = wt.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # the queue must exist before WM_QUIT is posted
        self._tid = kernel32.GetCurrentThreadId()
        hmod = kernel32.GetModuleHandleW(None)
        hooks = [user32.SetWindowsHookExW(WH_KEYBOARD_LL, keys, hmod, 0)]
        if self.mouse:
            hooks.append(user32.SetWindowsHookExW(WH_MOUSE_LL, mouse, hmod, 0))
        else:
            self.look_for_press()
            self.pressed = None  # one from before
        self.ok = all(hooks)
        self._ready.set()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            for h in hooks:
                if h:
                    user32.UnhookWindowsHookEx(h)
