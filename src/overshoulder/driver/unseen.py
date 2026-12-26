"""Work in windows that the person doesn't see: something covers them, or they have minimized them.

Most of what an agent does goes to the app itself and needs no window in view (background.py). For two things a window
has to be there after all, so it is there without showing: so transparent that it changes the screen by 1 of 255.

- A pen lands on whatever is on top at a point. press() lifts the agent's window over all others for the press, and
  puts it back right after it: the rest of the stroke goes to the app wherever its window is by then.
- A minimized window has no size and shows no controls. WINDOWS.open() opens it at the bottom, behind everything, and
  the mouse goes through it. It is minimized again when the agent is done, and shows as soon as the person opens it.

The menus and dialogs of such a window are windows of their own that lie over it. They go with it, just as unseen.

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
EVENT_OBJECT_SHOW, QS_ALLINPUT = 0x8002, 0x04FF
GW_HWNDPREV, GW_OWNER = 3, 4
HWND_TOPMOST, HWND_NOTOPMOST, HWND_BOTTOM = -1, -2, 1
KEEP, ALONE = 0x1 | 0x2 | 0x10, 0x200  # no size, no move, not activated; and without those that belong to it
PLACED_S = 0.5  # how long Windows is asked to put a window in its place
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
user32.ShowWindow.argtypes = user32.ShowWindowAsync.argtypes = [wt.HWND, ctypes.c_int]
user32.SetPropW.argtypes = [wt.HWND, wt.LPCWSTR, wt.HANDLE]
user32.RemovePropW.argtypes = [wt.HWND, wt.LPCWSTR]
user32.MsgWaitForMultipleObjects.argtypes = [wt.DWORD, wt.LPVOID, wt.BOOL, wt.DWORD, wt.DWORD]
user32.SetWinEventHook.argtypes = [wt.DWORD, wt.DWORD, wt.HMODULE, bg.WINEVENTPROC, wt.DWORD, wt.DWORD, wt.DWORD]
user32.SetWinEventHook.restype = wt.HANDLE
user32.UnhookWinEvent.argtypes = [wt.HANDLE]


def _style(hwnd: int, on: int = 0, off: int = 0) -> int:
    """Set and clear these bits only: the app may change others. Returns those it has then."""
    now = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
    if (new := (now | on) & ~off) != now:
        user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, new)
        now = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
    return now


def _place(hwnd: int, after: int, is_there: Callable[[], bool] = lambda: True) -> bool:
    """Move a window to a place in the order of all, and return whether it is there. Windows can say that it moved one
    and leave it as it was, three times in a row in a classic app. Asked to move it alone, it did (measured)."""
    end, flags = time.monotonic() + PLACED_S, KEEP
    while True:
        user32.SetWindowPos(hwnd, after, 0, 0, 0, 0, flags)
        if is_there():
            return True
        if time.monotonic() > end:
            return False
        flags ^= ALONE
        time.sleep(0.01)


def _pin(hwnd: int, on: bool) -> bool:
    """Have a window always on top, or no longer."""
    return _place(hwnd, HWND_TOPMOST if on else HWND_NOTOPMOST, lambda: _is_topmost(hwnd) == on)


def _frames(count: int) -> None:
    """Wait until Windows has drawn the screen this many times."""
    for _ in range(count):
        if dwmapi.DwmFlush():
            time.sleep(0.03)


def _is_busy(hwnd: int) -> bool:
    return bg._ask(hwnd, bg.WM_NULL, timeout_s=1.0) == bg.ERROR_TIMEOUT


def _is_layered(hwnd: int) -> bool:
    """Whether an app makes its window transparent itself: then we can't."""
    return bool(user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE) & LAYERED) and not w.unseen(hwnd)


def _fade(hwnd: int, state: int, through: int = 0) -> bool:
    """Make a window transparent, so that nobody sees it. through: and let the mouse and a pen through it."""
    user32.SetPropW(hwnd, w.UNSEEN, state)
    _style(hwnd, on=LAYERED | through, off=THROUGH & ~through)
    return bool(user32.SetLayeredWindowAttributes(hwnd, 0, ALPHA, LWA_ALPHA))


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
    if user32.GetWindow(top, GW_OWNER):  # the window that it belongs to would come along
        raise BackgroundUnsupported(COVERED + "the pen doesn't reach a dialog under it")
    if w.is_cloaked(top):
        raise BackgroundUnsupported("the pen doesn't reach a window on another desktop")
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
        owned = [h for h, _ in w.owned_windows(top)]
        if any(_is_layered(h) for h in (top, *owned)):
            raise BackgroundUnsupported(COVERED + "its app draws it in a way that the pen can't be let through to")
        kept = {h for h in (top, *owned) if w.unseen(h) == w.OPEN}
        pinned = [h for h in owned if _is_topmost(h)]
        on_top, under, front = _is_topmost(top), _above(top), w.foreground()
        WINDOWS.lifts(top, owned)
        try:
            for h in (*owned, top):
                _fade(h, w.OPEN if h in kept else w.LIFTED)
            if not all([_pin(h, True) for h in (top, *reversed(owned))]):
                raise BackgroundUnsupported(COVERED + "Windows doesn't let it on top")
            since = time.perf_counter()
            _frames(FRAMES)
            time.sleep(max(0.0, HITTABLE_S - (time.perf_counter() - since)))
            if (there := w.window_at(x, y)) != top:
                raise BackgroundUnsupported(
                    "a menu or dialog of the app is open there" if there in owned else
                    COVERED + "it can't be reached under that one")
            down()
            time.sleep(0.01)
        finally:
            for h in (top, *owned):
                _style(h, on=THROUGH)
            _put_under(top, under, front, on_top)
            for h in reversed(owned):  # they come down with it, or don't
                _pin(h, h in pinned)
            _frames(FRAMES)  # only now do clicks go where they did before
            clicks.hand_on()
            for h in (top, *owned):
                if h not in kept:
                    _opaque(h)
            WINDOWS.lifts(top, None)


def _is_topmost(hwnd: int) -> bool:
    return bool(user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE) & w.WS_EX_TOPMOST)


def _above(top: int) -> int:
    """The next window over this one that is shown and of the same kind, always on top or not. 0 if there is none."""
    kind, h = _is_topmost(top), top
    for _ in range(500):
        h = user32.GetWindow(h, GW_HWNDPREV) or 0
        if not h or _is_topmost(h) != kind:
            return 0
        if user32.IsWindowVisible(h) and not w.is_owned_by(h, top):
            return h
    return 0


def _put_under(top: int, under: int, front: int, on_top: bool) -> None:
    """Put a lifted window back where it was: under this window, or 0 if it was the first of its kind. front: the one
    that was in front then. on_top: it is one that is always on top."""
    def goes_under(h: int) -> None:
        _place(top, h, lambda: _above(top) == h or not w.is_window(h))

    if on_top:
        if under and w.is_window(under) and _is_topmost(under):
            goes_under(under)
        return
    _pin(top, False)  # over all the others that are not always on top
    now = w.foreground()
    if not (under and w.is_window(under) and not _is_topmost(under)):
        # They closed it, or none was there. Then only a window that they went to meanwhile belongs over this one.
        under = now if now != top and (under or now != front) and now and not _is_topmost(now) else 0
    if under:
        goes_under(under)


# -- minimized windows ---------------------------------------------------------------------------

class Windows:
    """The minimized windows that are open for agents, by handle. What is changed in any window is noted on disk, so
    that the watchdog can undo it if this process ends (put_back)."""

    def __init__(self, path: Path | None = None):
        self.path = path
        self.lock = threading.RLock()  # for as long as a window is being changed
        self._books = threading.RLock()  # for what follows, and never for long
        self._open: dict[int, float] = {}  # and since when, on time.monotonic()'s clock
        self._with: dict[int, int] = {}  # their menus and dialogs, and which of them each goes with
        self._lifted: dict[int, list[int]] = {}  # and those that are lifted along
        self._watch: threading.Thread | None = None
        self._watched: set[int] = set()

    def open(self, hwnd: int) -> bool:
        """Open a window that is minimized, for agents only. Returns whether it is open like that now."""
        with self.lock:
            if not user32.IsIconic(hwnd):
                return hwnd in self._open
            if _is_busy(hwnd) or _is_layered(hwnd):
                return False
            with self._books:
                self._open.setdefault(hwnd, 0.0)
                self._note()
                if self._watch is None or not self._watch.is_alive():
                    self._watch = threading.Thread(target=self._look, name="overshoulder-unseen", daemon=True)
                    self._watch.start()
            end = time.monotonic() + 1.0
            while hwnd not in self._watched and time.monotonic() < end:  # a dialog that it has shows with it
                time.sleep(0.005)
            try:
                self._show_to_agents(hwnd)
            except BackgroundUnsupported:
                user32.ShowWindowAsync(hwnd, SW_SHOWMINNOACTIVE)  # for when it gets to that
                self.close(hwnd)
                return False
            self._open[hwnd] = time.monotonic()
            time.sleep(DRAWS_S)
            return True

    def _show_to_agents(self, hwnd: int) -> None:
        if not _fade(hwnd, w.OPEN, THROUGH):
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
            if hwnd in self._open:
                self._end(hwnd)

    def close(self, hwnd: int) -> None:
        """The agents are done with it: it is minimized again, as the person left it."""
        with self.lock:
            if hwnd in self._open:
                _minimize(hwnd)
                self._end(hwnd)

    def _end(self, hwnd: int) -> None:
        with self._books:
            del self._open[hwnd]
            for h in [hwnd, *(h for h, top in self._with.items() if top == hwnd)]:
                self._with.pop(h, None)
                if w.is_window(h) and w.unseen(h):
                    _opaque(h)
            self._note()

    def _look(self) -> None:
        """Whether the person has opened one of them, from the taskbar for example: then it comes in front. An app that
        comes there by itself is sent back at once while they use the PC (ForegroundGuard). And whether one opens a
        menu or a dialog."""
        last, hooks, msg = 0, {}, wt.MSG()

        @bg.WINEVENTPROC
        def shown(_hook, _event, hwnd, part, child, _thread, _ms):
            try:
                if hwnd and not part and not child:
                    self._goes_along(hwnd)
            except Exception:
                log.exception("a menu or dialog of a window that is out of sight may show")

        try:
            while True:
                with self._books:
                    tops = list(self._open)
                    for top in set(tops) - set(hooks):
                        hooks[top] = user32.SetWinEventHook(EVENT_OBJECT_SHOW, EVENT_OBJECT_SHOW, None, shown,
                                                            w.pid_of(top), 0, 0)
                        self._watched.add(top)
                    for top in set(hooks) - set(tops):
                        user32.UnhookWinEvent(hooks.pop(top))
                        self._watched.discard(top)
                    if not tops:
                        self._watch = None
                        return
                user32.MsgWaitForMultipleObjects(0, None, False, int(LOOK_S * 1000), QS_ALLINPUT)
                while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    user32.DispatchMessageW(ctypes.byref(msg))
                front = w.foreground()
                top = next((h for h in (front, w.root_owner(front)) if h in tops), 0) if front else 0
                try:
                    if top and top == last and inp.person_idle_s() < 1.0:
                        self.show(top)
                    for hwnd in tops:
                        if not w.is_window(hwnd):
                            self.show(hwnd)
                except Exception:
                    log.exception("the watch for windows that the person opens failed")
                last = top
        finally:
            for top, hook in hooks.items():
                user32.UnhookWinEvent(hook)
                self._watched.discard(top)

    def _goes_along(self, hwnd: int) -> None:
        """A menu or dialog that a window shows which is open for agents only is not to be seen either."""
        top = next((h for h in list(self._open) if w.is_owned_by(hwnd, h)), 0) or self._menu_of(hwnd)
        if not top or w.unseen(hwnd) or _is_layered(hwnd):
            return
        _fade(hwnd, w.OPEN, THROUGH)
        with self._books:
            if top in self._open:
                self._with = {h: t for h, t in self._with.items() if w.is_window(h)} | {hwnd: top}
                self._note()
            else:
                _opaque(hwnd)

    def _menu_of(self, hwnd: int) -> int:
        """Some menus have no owner. While the person works in another app, the menu of this one is not theirs."""
        return next((h for h in list(self._open) if w.is_menu_of(hwnd, h)
                     and w.app_pid(w.foreground()) != w.app_pid(h)), 0)

    def lifts(self, top: int, owned: list[int] | None) -> None:
        """press() has these on top of everything for a moment, or no longer (None)."""
        with self._books:
            if owned is None:
                self._lifted.pop(top, None)
            else:
                self._lifted[top] = [h for h in owned if h not in self._with]
            self._note()

    def _note(self) -> None:
        if self.path is None:
            return
        along = {h for owned in self._lifted.values() for h in owned} | set(self._with)
        changed = [{"hwnd": h, "pid": w.pid_of(h),
                    "was": "minimized" if h in self._open else "with" if h in along else "covered"}
                   for h in {**self._open, **self._lifted, **dict.fromkeys(along)}]
        with contextlib.suppress(OSError):  # it is needed only if this process ends right now
            if changed:
                self.path.write_text(json.dumps({"gateway": os.getpid(), "windows": changed}), encoding="utf-8")
            else:
                self.path.unlink(missing_ok=True)


WINDOWS = Windows()


def _until_iconic(hwnd: int, iconic: bool, how: int) -> bool:
    """Ask an app to show its window like this until it is minimized, or no longer. Whether it is in time. ShowWindow
    waits for the app, so it gets a thread of its own. ShowWindowAsync doesn't wait, but in 4 runs of 16 it returned that
    all was well and Paint stayed minimized, up to ten calls in a row (measured)."""
    end, again = time.monotonic() + OPENS_S, 0.0
    while bool(user32.IsIconic(hwnd)) != iconic:
        now = time.monotonic()
        if now > end:
            return False
        if now >= again:
            threading.Thread(target=user32.ShowWindow, args=(hwnd, how), name="overshoulder-show", daemon=True).start()
            again = now + AGAIN_S
        time.sleep(0.01)
    return True


def _minimize(hwnd: int) -> None:
    if w.is_window(hwnd) and not user32.IsIconic(hwnd) and _until_iconic(hwnd, True, SW_SHOWMINNOACTIVE):
        time.sleep(0.3)  # Windows shows how it shrinks


def put_back(path: Path) -> int:
    """For the watchdog: undo what a gateway that has ended left changed. Returns in how many windows, not counting
    their menus and dialogs."""
    try:
        note = json.loads(path.read_text(encoding="utf-8"))
        gateway, changed = int(note["gateway"]), [(int(x["hwnd"]), int(x["pid"]), x["was"]) for x in note["windows"]]
    except (OSError, ValueError, KeyError, TypeError):  # there is none, or the gateway ended while it wrote it
        return 0
    if w.is_running(gateway):
        return 0
    with contextlib.suppress(OSError):
        path.unlink()
    done = 0
    for hwnd, pid, was in changed:
        if not w.is_window(hwnd) or w.pid_of(hwnd) != pid:
            continue
        if was == "with":
            _opaque(hwnd)
            continue
        done += 1
        if was == "minimized":
            _pin(hwnd, False)
            _minimize(hwnd)
            _opaque(hwnd)
        else:
            _put_under(hwnd, 0, 0, False)
            _opaque(hwnd, WS_EX_NOACTIVATE)
    return done
