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

from overshoulder.driver import input as inp
from overshoulder.driver import windows as w
from overshoulder.driver.input import is_ours

log = logging.getLogger(__name__)

WH_KEYBOARD_LL, WH_MOUSE_LL = 13, 14
LLKHF_INJECTED, LLMHF_INJECTED, LLKHF_ALTDOWN = 0x10, 0x01, 0x20
WM_QUIT = 0x0012
KEY_DOWN = (0x0100, 0x0104)  # WM_KEYDOWN, WM_SYSKEYDOWN
BUTTON_DOWN = (0x0201, 0x0204, 0x0207, 0x020B)  # left, right, middle, side
BUTTONS = (0x01, 0x02, 0x04, 0x05, 0x06)  # their virtual keys
# What SendInput calls each event of the mouse but a move: the buttons down and up, and the wheels.
MOUSE_FLAGS = {0x0201: 0x2, 0x0202: 0x4, 0x0204: 0x8, 0x0205: 0x10, 0x0207: 0x20, 0x0208: 0x40, 0x020B: 0x80,
               0x020C: 0x100, 0x020A: 0x800, 0x020E: 0x1000}
SWAPPED = {0x0201: 0x0204, 0x0202: 0x0205, 0x0204: 0x0201, 0x0205: 0x0202}  # left and right, for SM_SWAPBUTTON
SM_SWAPBUTTON = 23
WITH_DATA = (0x020A, 0x020B, 0x020C, 0x020E)  # how far a wheel turned, or which of the side buttons it is
HANDED_ON = 0x4F564854  # what we write on a click or key of theirs that we send again
KEYS, KEYS_UP = frozenset({0x0100, 0x0101, 0x0104, 0x0105}), (0x0101, 0x0105)  # the messages for keys
LLKHF_EXTENDED, VK_PACKET = 0x01, 0xE7
HELD_S = 1.0  # how long clicks are held at most
WM_MOUSEMOVE = 0x0200
VK_TAB, VK_CONTROL, VK_ESCAPE, VK_LWIN, VK_RWIN = 0x09, 0x11, 0x1B, 0x5B, 0x5C
VK_RETURN, VK_MENU, VK_LMENU, VK_RMENU = 0x0D, 0x12, 0xA4, 0xA5
MODIFIER_KEYS = frozenset({0x10, VK_CONTROL, VK_MENU, *range(0xA0, 0xA6), VK_LWIN, VK_RWIN})
# Backspace, space, digits, letters, the number pad, punctuation (VK_OEM_*), and VK_PACKET, which carries a character.
TEXT_KEYS = frozenset({0x08, 0x20, *range(0x30, 0x3A), *range(0x41, 0x5B), *range(0x60, 0x70),
                       *range(0xBA, 0xC3), *range(0xDB, 0xE0), 0xE2, 0xE7})
# Enter, Esc, Print Screen, Help, the menu key, F1 to F24, and the keys that start a browser, mail or a player.
OPENING_KEYS = frozenset({VK_RETURN, VK_ESCAPE, 0x2C, 0x2F, 0x5D, *range(0x70, 0x88), *range(0xA6, 0xB8)})
HOLD_S = 0.2  # how long a key they press may wait for us; after 0.3 s Windows delivers it without the hook
# Which key came first decides here, and before Python 3.13 time.monotonic() stands still for 16 ms at a time.
clock = time.perf_counter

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
    k = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
    return not k.flags & LLKHF_INJECTED or k.dwExtraInfo == HANDED_ON


def physical_mouse(lparam) -> bool:
    m = ctypes.cast(lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
    return not m.flags & LLMHF_INJECTED or m.dwExtraInfo == HANDED_ON


def wait_answering(done: Callable[[], object], timeout_s: float = HOLD_S) -> bool:
    """Wait until done(), on a thread that may have a hook. What is waited for may press a key of ours, which
    Windows shows to that hook first; a thread that only waited would keep both waiting for each other."""
    end, msg = clock() + timeout_s, wt.MSG()
    while not done():
        if clock() >= end:
            return False
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # lets in the calls of this thread's hook
        time.sleep(0.001)
    return True


class HeldClicks:
    """While open, the person's clicks and turns of the wheel wait here, and after the first one their keys too: a
    click with Ctrl must not come after Ctrl was let go. hand_on() sends all of it on, in its order and where it was
    made, and from then on they pass. They stay the person's for everybody who looks (is_ours).

    Windows has picked the window for a click by the time a hook sees it (measured), so while the wrong one is on top
    there is no other way to keep them out of it. Moving the mouse goes on as ever. `ok` is false without a hook.

    None waits longer than HELD_S, whatever we are stuck in. Then in_time() is called, which has to let them through
    to where they belong, and they are handed on."""

    def __init__(self, in_time: Callable[[], None] = lambda: None):
        self.ok = False
        self._in_time = in_time
        self._held: list[tuple[int, int, int, int]] = []
        self._passes = self._sending = self._too_late = False
        self._by_program = False
        self._lock = threading.Lock()  # never while sending: the hook sees that too, and would wait for it
        self._sends = threading.Lock()
        self._tid = 0
        self._ready, self._done = threading.Event(), threading.Event()
        self._end = clock() + HELD_S

    def __enter__(self) -> HeldClicks:
        self._thread = threading.Thread(target=self._run, name="held-clicks", daemon=True)
        self._thread.start()
        self._ready.wait(2.0)
        self._end = clock() + HELD_S
        self._clock = threading.Thread(target=self._look_at_the_time, name="held-clicks-limit", daemon=True)
        self._clock.start()
        return self

    def __exit__(self, *exc) -> bool:
        self._done.set()
        self.hand_on()
        if self._tid:
            user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
        self._thread.join(2.0)
        return False

    def more_time(self) -> bool:
        """Start the time over. False if it was up already."""
        with self._lock:
            self._end = clock() + HELD_S
            return not self._too_late

    def _look_at_the_time(self) -> None:
        while not self._done.wait(max(0.0, self._end - clock())):
            with self._lock:
                if self._passes:
                    return
                self._too_late = clock() >= self._end
            if self._too_late:
                try:
                    self._in_time()
                except Exception:
                    log.exception("a window is still in the way of the person's clicks")
                self.hand_on()
                return

    def hold(self, message: int, x: int, y: int, data: int, extra: int, by_program: bool = False) -> bool:
        """Whether an event of the mouse is to wait. If so it is kept. Or a key: then x is the key, y its scan code
        and data its flags."""
        if message not in MOUSE_FLAGS and message not in KEYS or is_ours(extra) or extra == HANDED_ON:
            return False
        with self._lock:
            if self._passes or message in KEYS and not (self._held or self._sending):
                return False
            self._held.append((message, x, y, data))
            self._by_program |= by_program
            return True

    def hand_on(self) -> None:
        with self._sends:
            while True:
                with self._lock:
                    events, self._held = self._held, []
                    self._sending, self._passes = bool(events), not events
                if not events:
                    return
                at = wt.POINT()
                user32.GetCursorPos(ctypes.byref(at))
                hand_on(events, (at.x, at.y), self._by_program)

    def _run(self) -> None:
        def hook(told):
            @HOOKPROC
            def proc(n, wparam, lparam):
                try:
                    if n == 0 and wparam != WM_MOUSEMOVE and self.hold(wparam, *told(lparam)):
                        return 1
                except Exception:
                    log.exception("a click of the person's could not be held")
                return user32.CallNextHookEx(None, n, wparam, lparam)
            return proc

        def of_mouse(lparam):
            m = ctypes.cast(lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
            return m.pt.x, m.pt.y, m.mouseData, m.dwExtraInfo, bool(m.flags & LLMHF_INJECTED)

        def of_key(lparam):
            k = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            return k.vkCode, k.scanCode, k.flags, k.dwExtraInfo, bool(k.flags & LLKHF_INJECTED)

        mouse, keys, msg = hook(of_mouse), hook(of_key), wt.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        self._tid = kernel32.GetCurrentThreadId()
        module = kernel32.GetModuleHandleW(None)
        hooks = [user32.SetWindowsHookExW(WH_KEYBOARD_LL, keys, module, 0),
                 user32.SetWindowsHookExW(WH_MOUSE_LL, mouse, module, 0)]
        self.ok = all(hooks)
        self._ready.set()
        while self.ok and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            pass
        for h in hooks:
            if h:
                user32.UnhookWindowsHookEx(h)


_theirs_until = 0.0


def is_theirs_again(extra_info: int) -> bool:
    """Whether this process has sent this on just now for the person's own hand. Any program could write HANDED_ON."""
    return extra_info == HANDED_ON and clock() < _theirs_until


def hand_on(events: list[tuple[int, int, int, int]], now: tuple[int, int], by_program: bool = False) -> None:
    """Send what the person did again, each as HeldClicks.hold takes it, and leave the pointer where it is now.
    by_program: a program did some of it."""
    global _theirs_until
    base, area = inp.MOUSEEVENTF_ABSOLUTE | inp.MOUSEEVENTF_VIRTUALDESK | inp.MOUSEEVENTF_MOVE, inp._virtual_screen()
    # With a mouse for the left hand a hook sees what a button does, and SendInput takes which one it is.
    swapped = SWAPPED if user32.GetSystemMetrics(SM_SWAPBUTTON) else {}

    def at(x: int, y: int, message: int = 0, data: int = 0) -> inp.INPUT:
        x = min(max(x, area[0]), area[0] + area[2] - 1)  # a hook also sees points just past the edge
        y = min(max(y, area[1]), area[1] + area[3] - 1)
        nx, ny = inp.normalize_point(x, y, area)
        more = ctypes.c_short(data >> 16).value & 0xFFFFFFFF if message in WITH_DATA else 0
        return inp.INPUT(type=inp.INPUT_MOUSE, mi=inp.MOUSEINPUT(nx, ny, more, base | MOUSE_FLAGS.get(message, 0), 0,
                                                                 HANDED_ON))

    def key(vk: int, scan: int, flags: int, message: int) -> inp.INPUT:
        how = inp.KEYEVENTF_EXTENDEDKEY if flags & LLKHF_EXTENDED else 0
        if vk == VK_PACKET:  # a character that a program typed
            vk, how = 0, inp.KEYEVENTF_UNICODE
        if message in KEYS_UP:
            how |= inp.KEYEVENTF_KEYUP
        return inp.INPUT(type=inp.INPUT_KEYBOARD, ki=inp.KEYBDINPUT(vk, scan, how, 0, HANDED_ON))

    out = [key(x, y, data, message) if message in KEYS else at(x, y, swapped.get(message, message), data)
           for message, x, y, data in events]
    clicks = [(x, y) for message, x, y, _ in events if message not in KEYS]
    if clicks and now != clicks[-1]:
        out.append(at(*now))
    _theirs_until = 0.0 if by_program else clock() + 1.0
    user32.SendInput(len(out), (inp.INPUT * len(out))(*out), ctypes.sizeof(inp.INPUT))


class Press(NamedTuple):
    """A mouse press: the top-level window under it, and when (clock())."""
    hwnd: int
    pid: int
    program: str  # described at once: a menu is gone when it has been clicked
    at: float


def press_at(x: int, y: int) -> Press:
    hwnd = w.window_at(x, y)
    pid = w.pid_of(hwnd)
    return Press(hwnd, pid, w.program_of(pid), clock())


def switches_window(vk: int, alt: bool, ctrl: bool) -> bool:
    """Whether a key is one the person changes windows with: a Windows key, Alt+Tab, Alt+Esc, Ctrl+Esc."""
    return vk in (VK_LWIN, VK_RWIN) or (vk == VK_TAB and alt) or (vk == VK_ESCAPE and (alt or ctrl))


def kind_of_key(vk: int, ctrl: bool, alt: bool, win: bool, right_alt: bool) -> str:
    """What a key does with these held down: "text" if it writes or deletes some, "opens" if it may open a window or
    close one, as Enter and shortcuts do, else ""."""
    if vk in MODIFIER_KEYS:
        return ""
    altgr = ctrl and alt and right_alt  # Windows shows AltGr as these two, and it writes characters
    if win or (ctrl or alt) and not altgr:
        return "opens"
    return "text" if vk in TEXT_KEYS else "opens" if vk in OPENING_KEYS else ""


class PersonWatch:
    """While open, `seen` turns true on any mouse or keyboard event of the person, and `moved` on one of the mouse.

    `pressed` is their last mouse press. The times of their last keys are clock(), 0 for never:
    `switched_at` for one that changes windows, `typed_at` for one that writes text, `opened_at` for one that may
    open a window, and `entered_at` for Enter alone. `key_tick` is the time Windows gave their last key, up or down.
    on_press runs on every key and button they press, before Windows hands it to a window. With mouse=False only the
    keys do all that, and look_for_press() finds the presses.

    The hooks live on their own thread with a message loop, for as long as the watch is open. `ok` is
    false if they could not be installed; then only the watchdog's pause can tell.
    """

    def __init__(self, on_press: Callable[[], None] | None = None, mouse: bool = True):
        self.mouse = mouse
        self.seen = self.moved = False
        self.pressed: Press | None = None
        self.switched_at = self.typed_at = self.opened_at = self.entered_at = 0.0
        self.key_tick: int | None = None
        self.ok = False
        self._on_press = on_press
        self._down = False
        self._earlier: Press | None = None  # a press since anyone looked before this watch opened
        self._choosing = False  # Alt or Windows is still held after a key that changes windows
        self._tid = 0
        self._over = False
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> PersonWatch:
        self._thread = threading.Thread(target=self._run, name="person-watch", daemon=True)
        self._thread.start()
        self._ready.wait(2.0)
        return self

    def __exit__(self, *exc) -> bool:
        self._over = True
        if self._tid:
            user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
        if self._thread is not None:
            self._thread.join(2.0)
        return False

    def go_on_from(self, last: PersonWatch) -> None:
        """Take over what a watch saw that looked until this one opened: they may be on the way to a window."""
        for name in ("switched_at", "typed_at", "opened_at", "entered_at"):
            setattr(self, name, max(getattr(self, name), getattr(last, name)))
        # A button that is still held is no new press.
        self.pressed = last.pressed if last._down else self._earlier or last.pressed
        self.key_tick = last.key_tick if self.key_tick is None else self.key_tick
        self._choosing = self._choosing or last._choosing

    def _key(self, message: int, lparam) -> None:
        k = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
        if is_ours(k.dwExtraInfo):
            return
        self.key_tick = k.time
        self.seen = True
        vk = k.vkCode
        if message not in KEY_DOWN:
            if self._choosing and vk in (VK_MENU, VK_LMENU, VK_RMENU, VK_LWIN, VK_RWIN):
                self._choosing = False
                if self.switched_at:  # the window they chose comes only now, however long they looked
                    self.switched_at = clock()
            return
        ctrl, right_alt, lwin, rwin = (bool(user32.GetAsyncKeyState(x) & 0x8000)
                                       for x in (VK_CONTROL, VK_RMENU, VK_LWIN, VK_RWIN))
        alt = bool(k.flags & LLKHF_ALTDOWN)
        kind = kind_of_key(vk, ctrl, alt, lwin or rwin, right_alt)
        if kind == "text":
            self.typed_at = clock()
        if self._on_press:
            self._on_press()
        # Only after that: what is in front by now came before this key, so the key is not the reason.
        if switches_window(vk, alt, ctrl):
            self.switched_at, self._choosing = clock(), vk != VK_ESCAPE
        if kind == "opens":
            self.opened_at = clock()
            if vk == VK_RETURN and not (ctrl or alt):
                self.entered_at = self.opened_at

    def _mouse(self, message: int, lparam) -> None:
        m = ctypes.cast(lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
        if is_ours(m.dwExtraInfo) or (message == WM_MOUSEMOVE and not physical_mouse(lparam)):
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
        if self._over:  # it took so long to start that nobody waits for it any more, or tells it to stop
            return
        hmod = kernel32.GetModuleHandleW(None)
        hooks = [user32.SetWindowsHookExW(WH_KEYBOARD_LL, keys, hmod, 0)]
        if self.mouse:
            hooks.append(user32.SetWindowsHookExW(WH_MOUSE_LL, mouse, hmod, 0))
        else:
            self.look_for_press()
            self._earlier, self.pressed = self.pressed, None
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
