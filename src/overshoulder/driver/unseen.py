"""Work in windows that the person doesn't see: something covers them, or they have minimized them.

Most of what an agent does goes to the app itself and needs no window in view (background.py). For two things a window
has to be there after all, so it is there without showing: so transparent that it changes the screen by 1 of 255.

- A pen lands on whatever is on top at a point. press() lifts the agent's window over all others for the press, and
  puts it back right after it: the rest of the stroke goes to the app wherever its window is by then.
- A minimized window has no size and shows no controls. WINDOWS.open() opens it at the bottom, behind everything, and
  the mouse goes through it. It is minimized again when the agent is done, and shows as soon as the person opens it.

Measured on Windows Server 2025 with Paint 11.2609, wholly covered by a window that somebody typed in:
- Windows looks up what is under the pen a frame or more after the windows changed. Hit 0.02 s after it was lifted, one
  press of three reached the window; after 0.05 s or two frames all did, 60 of 60.
- With an alpha of 0 the window counts as the one on top, and the pen still goes through it.
- A click of the person in that moment is for the lifted window too. Windows has picked that before a hook sees the
  click, so it can't be steered away, only taken out and sent again (person.HeldClicks).
- An app may come in front when its window opens, which Windows lets it do if it got the last input, from a pen too.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wt
import json
import logging
import os
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from overshoulder.driver import background as bg
from overshoulder.driver import input as inp
from overshoulder.driver import windows as w
from overshoulder.driver.background import (
    GWL_EXSTYLE,
    WS_EX_NOACTIVATE,
    WS_EX_TOOLWINDOW,
    BackgroundUnsupported,
)
from overshoulder.driver.person import BUTTONS, HeldClicks

log = logging.getLogger(__name__)

UNSEEN_FILE = "unseen.json"
LAYERED, THROUGH, WS_EX_APPWINDOW = 0x80000, 0x20, 0x40000
ALPHA, LWA_ALPHA = 1, 2
HITTABLE_S, FRAMES = 0.1, 3  # both, at least: how long a window is on top before the press
HELD_BUTTON_S = 3.0  # how long a mouse button that the person holds down is waited for
OPENS_S, AGAIN_S = 4.0, 0.5  # how long a window may take to open, and when it is asked again
DRAWS_S, READY_S = 0.5, 1.5  # how long after that it is looked at, and a pen used in it (pen.py)
LOOK_S = 0.05
GW_HWNDPREV, GW_OWNER = 3, 4
HWND_TOPMOST, HWND_NOTOPMOST, HWND_BOTTOM = -1, -2, 1
KEEP = 0x1 | 0x2 | 0x10  # no size, no move, not activated
SW_SHOWNOACTIVATE, SW_SHOWMINNOACTIVE = 4, 7
COVERED = "another window covers this one there, and "


user32 = ctypes.WinDLL("user32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")
user32.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]
user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.GetWindow.argtypes, user32.GetWindow.restype = [wt.HWND, wt.UINT], wt.HWND
user32.IsIconic.argtypes = user32.IsWindowVisible.argtypes = [wt.HWND]
user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, *[ctypes.c_int] * 4, wt.UINT]
user32.SetLayeredWindowAttributes.argtypes = [wt.HWND, wt.DWORD, ctypes.c_ubyte, wt.DWORD]
user32.ShowWindowAsync.argtypes = [wt.HWND, ctypes.c_int]
user32.SetPropW.argtypes = [wt.HWND, wt.LPCWSTR, wt.HANDLE]
user32.RemovePropW.argtypes = [wt.HWND, wt.LPCWSTR]


def _style(hwnd: int, on: int = 0, off: int = 0) -> int:
    """Set and clear these bits only: the app may change others. Returns those it has then."""
    now = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
    if (new := (now | on) & ~off) != now:
        user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, new)
        now = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
    return now


def _place(hwnd: int, after: int) -> None:
    user32.SetWindowPos(hwnd, after, 0, 0, 0, 0, KEEP)


def _frames(count: int) -> None:
    """Wait until Windows has drawn the screen this many times."""
    for _ in range(count):
        if dwmapi.DwmFlush():
            time.sleep(0.03)


def _is_busy(hwnd: int) -> bool:
    return bg._ask(hwnd, bg.WM_NULL, timeout_s=1.0) == bg.ERROR_TIMEOUT


def _opaque(hwnd: int, more: int = 0) -> None:
    """Take our transparency off a window again."""
    user32.SetLayeredWindowAttributes(hwnd, 0, 255, LWA_ALPHA)
    _style(hwnd, off=LAYERED | THROUGH | more)
    user32.RemovePropW(hwnd, w.UNSEEN)


@contextlib.contextmanager
def stays_behind(top: int) -> Iterator[None]:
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
        if not _style(top, on=ours) & WS_EX_NOACTIVATE:
            raise BackgroundUnsupported("its window can't be kept from coming in front")
        yield
    finally:
        _style(top, off=ours)


# -- the press of a pen --------------------------------------------------------------------------

def press(top: int, x: int, y: int, down: Callable[[], None]) -> None:
    """Run down(), a press of the agent's pen at a screen point of a window that something covers there."""
    if user32.GetWindow(top, GW_OWNER) or w.owned_windows(top):  # they would come along, and show
        raise BackgroundUnsupported(COVERED + "the pen reaches a covered window only while it has no dialog or menu "
                                    "open, and is none itself")
    if w.is_cloaked(top):
        raise BackgroundUnsupported("the pen doesn't reach a window on another desktop")
    if user32.GetWindowLongPtrW(top, GWL_EXSTYLE) & LAYERED and not w.unseen(top):
        raise BackgroundUnsupported(COVERED + "its app draws it in a way that the pen can't be let through to")
    if not w.window_rect(top).contains(x, y):
        raise BackgroundUnsupported("this point is not in the window any more")
    end = time.monotonic() + HELD_BUTTON_S
    while any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in BUTTONS):  # what they drag must not end up there
        if time.monotonic() > end:
            raise BackgroundUnsupported("the person holds a mouse button down")
        time.sleep(0.005)
    WINDOWS.wait_ready(top)
    with WINDOWS.lock, HeldClicks() as clicks:  # the lock: it is not to show in the middle of this
        if not clicks.ok:
            raise BackgroundUnsupported(COVERED + "Windows doesn't let us keep the person's clicks out of it")
        kept, under, front = w.unseen(top) == w.OPEN, _above(top), w.foreground()
        WINDOWS.note(top, lifted=True)
        try:
            if not kept:
                user32.SetPropW(top, w.UNSEEN, w.LIFTED)
            _style(top, on=LAYERED, off=THROUGH)
            user32.SetLayeredWindowAttributes(top, 0, ALPHA, LWA_ALPHA)
            _place(top, HWND_TOPMOST)
            since = time.perf_counter()
            _frames(FRAMES)
            time.sleep(max(0.0, HITTABLE_S - (time.perf_counter() - since)))
            if w.window_at(x, y) != top:
                raise BackgroundUnsupported(COVERED + "it can't be reached under that one")
            down()
            time.sleep(0.01)
        finally:
            _style(top, on=THROUGH)
            _put_under(top, under, front)
            _frames(FRAMES)  # only now do clicks go where they did before
            clicks.hand_on()
            if not kept:
                _opaque(top)
            WINDOWS.note(top, lifted=False)


def _is_topmost(hwnd: int) -> bool:
    return bool(user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE) & w.WS_EX_TOPMOST)


def _above(top: int) -> int:
    """The next window over this one that is shown and of the same kind, always on top or not. 0 if there is none."""
    kind, h = _is_topmost(top), top
    for _ in range(500):
        h = user32.GetWindow(h, GW_HWNDPREV) or 0
        if not h or _is_topmost(h) != kind:
            return 0
        if user32.IsWindowVisible(h):
            return h
    return 0


def _put_under(top: int, under: int, front: int) -> None:
    """Put a lifted window back where it was: under this window, or 0 if it was the first of its kind. front: the one
    that was in front then."""
    if under and _is_topmost(under):
        if w.is_window(under):
            _place(top, under)
        return
    _place(top, HWND_NOTOPMOST)  # over all the others that are not always on top
    now = w.foreground()
    if not (under and w.is_window(under) and not _is_topmost(under)):
        # They closed it, or none was there. Then only a window that they went to meanwhile belongs over this one.
        under = now if now != top and (under or now != front) and now and not _is_topmost(now) else 0
    if under:
        _place(top, under)


# -- minimized windows ---------------------------------------------------------------------------

class Windows:
    """The minimized windows that are open for agents, by handle. What is changed in any window is noted on disk, so
    that the watchdog can undo it if this process ends (put_back)."""

    def __init__(self, path: Path | None = None):
        self.path = path
        self.lock = threading.RLock()
        self._open: dict[int, float] = {}  # and since when, on time.monotonic()'s clock
        self._lifted: set[int] = set()
        self._watch: threading.Thread | None = None

    def open(self, hwnd: int) -> bool:
        """Open a window that is minimized, for agents only. Returns whether it is open like that now."""
        with self.lock:
            if not user32.IsIconic(hwnd):
                return hwnd in self._open
            if _is_busy(hwnd):
                return False
            if hwnd not in self._open:
                if user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE) & LAYERED:
                    return False  # its app does that itself, and then it can't be made transparent
                self._open[hwnd] = 0.0
                self.note(hwnd, lifted=False)
            try:
                self._show_to_agents(hwnd)
            except BackgroundUnsupported:
                self.close(hwnd)
                return False
            self._open[hwnd] = time.monotonic()
            time.sleep(DRAWS_S)
            if self._watch is None or not self._watch.is_alive():
                self._watch = threading.Thread(target=self._look, name="overshoulder-unseen", daemon=True)
                self._watch.start()
            return True

    def _show_to_agents(self, hwnd: int) -> None:
        user32.SetPropW(hwnd, w.UNSEEN, w.OPEN)
        _style(hwnd, on=LAYERED | THROUGH)
        if not user32.SetLayeredWindowAttributes(hwnd, 0, ALPHA, LWA_ALPHA):
            raise BackgroundUnsupported("its window can't be made transparent")
        with bg.ForegroundGuard(hwnd, None), stays_behind(hwnd):
            bg._take_turn()  # now the app did not get the last input, and may not come in front
            if not _until_iconic(hwnd, False, SW_SHOWNOACTIVATE):  # as large as the screen if it was
                raise BackgroundUnsupported("its window doesn't open")
            _place(hwnd, HWND_BOTTOM)

    def wait_ready(self, hwnd: int) -> None:
        """An app can miss what a pen does right after its window has opened."""
        since = self._open.get(hwnd)
        if since is not None:
            time.sleep(max(0.0, since + READY_S - time.monotonic()))

    def show(self, hwnd: int) -> None:
        """The person opened it, or their mouse is needed there: from now on it is a window like any other."""
        with self.lock:
            if hwnd not in self._open:
                return
            del self._open[hwnd]
            if w.is_window(hwnd):
                _opaque(hwnd)
            self.note(hwnd, lifted=False)

    def close(self, hwnd: int) -> None:
        """The agents are done with it: it is minimized again, as the person left it."""
        with self.lock:
            if hwnd in self._open:
                del self._open[hwnd]
                _minimize(hwnd)
                self.note(hwnd, lifted=False)

    def _look(self) -> None:
        """Whether the person has opened one of them, from the taskbar for example: then it comes in front. An app that
        comes there by itself is sent back at once while they use the PC (ForegroundGuard)."""
        last = 0
        while True:
            time.sleep(LOOK_S)
            with self.lock:
                if not self._open:
                    self._watch = None
                    return
                front = w.foreground()
                top = next((h for h in (front, w.root_owner(front)) if h in self._open), 0) if front else 0
                try:
                    if top and top == last and inp.person_idle_s() < 1.0:
                        self.show(top)
                    for hwnd in [h for h in self._open if not w.is_window(h)]:
                        del self._open[hwnd]
                        self.note(hwnd, lifted=False)
                except Exception:
                    log.exception("the watch for windows that the person opens failed")
                last = top

    def note(self, hwnd: int, lifted: bool) -> None:
        with self.lock:
            (self._lifted.add if lifted else self._lifted.discard)(hwnd)
            if self.path is None:
                return
            changed = [{"hwnd": h, "pid": w.pid_of(h), "open": h in self._open}
                       for h in {*self._open, *self._lifted}]
            with contextlib.suppress(OSError):  # it is needed only if this process ends right now
                if changed:
                    self.path.write_text(json.dumps({"gateway": os.getpid(), "windows": changed}), encoding="utf-8")
                else:
                    self.path.unlink(missing_ok=True)


WINDOWS = Windows()


def _until_iconic(hwnd: int, iconic: bool, how: int) -> bool:
    """Ask an app to show its window like this until it is minimized, or no longer. Whether it is in time."""
    end, again = time.monotonic() + OPENS_S, 0.0
    while bool(user32.IsIconic(hwnd)) != iconic:
        now = time.monotonic()
        if now > end:
            return False
        if now >= again:
            user32.ShowWindowAsync(hwnd, how)
            again = now + AGAIN_S
        time.sleep(0.01)
    return True


def _minimize(hwnd: int) -> None:
    if not w.is_window(hwnd):
        return
    if not user32.IsIconic(hwnd) and _until_iconic(hwnd, True, SW_SHOWMINNOACTIVE):
        time.sleep(0.3)  # Windows shows how it shrinks
    _opaque(hwnd)


def put_back(path: Path) -> int:
    """For the watchdog: undo what a gateway that has ended left changed. Returns in how many windows."""
    try:
        note = json.loads(path.read_text(encoding="utf-8"))
        gateway, changed = int(note["gateway"]), [(int(x["hwnd"]), int(x["pid"]), x["open"]) for x in note["windows"]]
    except (OSError, ValueError, KeyError, TypeError):  # there is none, or the gateway ended while it wrote it
        return 0
    if w.is_running(gateway):
        return 0
    with contextlib.suppress(OSError):
        path.unlink()
    done = 0
    for hwnd, pid, was_open in changed:
        if not w.is_window(hwnd) or w.pid_of(hwnd) != pid:
            continue
        done += 1
        if was_open:
            _place(hwnd, HWND_NOTOPMOST)
            _minimize(hwnd)
        else:
            _put_under(hwnd, 0, 0)
            _opaque(hwnd, WS_EX_NOACTIVATE)
    return done
