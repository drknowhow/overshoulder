"""Work in windows that the person doesn't see: something covers them, or they have minimized them.

Most of what an agent does goes to the app itself and needs no window in view (background.py). For two things a window
has to be there after all, so it is there without showing: so transparent that it changes the screen by 1 of 255.

- A pen lands on whatever is on top at a point. press() lifts the agent's window over all others for the press, and
  puts it back right after it: the rest of the stroke goes to the app wherever its window is by then.
- A minimized window has no size and shows no controls. WINDOWS.open() opens it on top of everything, because a browser
  that something covers takes itself for hidden, and the mouse goes through it. It is minimized again when the agent is
  done, and shows as soon as the person opens it.
- So does a browser's window that others cover wholly. It goes back to its place under them when the agent is done, and
  at once when a part of it would show there.

The menus and dialogs of such a window are windows of their own that lie over it. They go with it, just as unseen, but
for those that their app makes transparent itself. An app that does so with its main window, or lets nobody do it, as
WPF does, can't be opened like this and stays minimized.

What we change in a window is noted on the window itself (_mark), so that the watchdog can undo it if this process ends.
Nearly every change waits for the app, so one that hangs would take us along. CHANGES makes them when it answers.

Measured on Windows Server 2025 with Paint 11.2609, wholly covered by a window that somebody typed in:
- Windows looks up what is under the pen a frame or more after the windows changed. Hit 0.02 s after it was lifted, one
  press of three reached the window; after 0.05 s or two frames all did, 60 of 60.
- With an alpha of 0 the window counts as the one on top, and the pen still goes through it.
- A click of the person in that moment is for the lifted window too. Windows has picked that before a hook sees the
  click, so it can't be steered away, only taken out and sent again (person.HeldClicks).
- An app may come in front when its window opens, which Windows lets it do if it got the last input, from a pen too.
- Edge stops drawing, and telling what its fields say, while windows that aren't transparent cover all of it. With its
  own window at the bottom, letters arrived and could not be read back in 18 of 18 rounds; on top, all 18 went well.
  Meanwhile the page (Chrome_RenderWidgetHostHWND) lies in a hidden window that is disabled and not the browser's.
- When the person closes or minimizes their last window, the next one comes in front, be it at the bottom and unseen.
  With WS_EX_NOACTIVATE it doesn't, and it still opens from the taskbar.
- SetWindowLongPtr and SetWindowPos wait for a busy app. SetLayeredWindowAttributes and SetProp don't, and with an alpha
  of 0 clicks go through the window at once.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wt
import logging
import os
import threading
import time
from collections.abc import Callable, Iterator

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

LAYERED, THROUGH, WS_EX_APPWINDOW = 0x80000, 0x20, 0x40000
ALPHA, LWA_ALPHA = 1, 2
# What _mark notes beside the state: it was always on top, and which of these two styles are ours.
ON_TOP, NO_ACTIVATE, APP_WINDOW = 0x10, 0x20, 0x40
HITTABLE_S, FRAMES = 0.1, 3  # both, at least: how long a window is on top before the press
HELD_BUTTON_S = 3.0  # how long a mouse button that the person holds down is waited for
ANSWERS_S, WAITS_S = 0.3, 2.0  # how long an app may take to answer: for a change, and before a press
OPENS_S, AGAIN_S = 4.0, 0.5  # how long a window may take to open, and when it is asked again
REFUSED_S = 30.0  # how long one that did not open is left alone
DRAWS_S, READY_S = 0.5, 1.5  # how long after that it is looked at, and a pen used in it (pen.py)
LOOK_S = 0.05
SETTLES_S = 1.0  # how long after a change of desktops the windows of the one in view may still be coming
EVENT_OBJECT_SHOW, QS_ALLINPUT = 0x8002, 0x04FF
GW_HWNDPREV, GW_OWNER = 3, 4
HWND_TOPMOST, HWND_NOTOPMOST, HWND_BOTTOM = -1, -2, 1
KEEP, ALONE = 0x1 | 0x2 | 0x10, 0x200  # no size, no move, not activated; and without those that belong to it
PLACED_S = 0.5  # how long Windows is asked to put a window in its place
SW_SHOWNOACTIVATE, SW_SHOWMINNOACTIVE = 4, 7
HIDES_WHEN_COVERED = "Chrome_WidgetWin_1"  # the windows of Edge, Chrome and apps built on them
MENU = "#32768"
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79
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
user32.GetWindowRgnBox.argtypes = [wt.HWND, wt.LPRECT]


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


def _is_busy(hwnd: int, timeout_s: float | None = None) -> bool:
    return not bg.answers(hwnd, ANSWERS_S if timeout_s is None else timeout_s)


def _is_layered(hwnd: int) -> bool:
    """Whether an app makes its window transparent itself: then we can't."""
    return bool(user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE) & LAYERED) and not w.unseen(hwnd)


def _mark(hwnd: int, state: int | None = None, on: int = 0, off: int = 0) -> None:
    """Note on a window what we change in it, and that it was this process. state: w.OPEN and so on, or 0."""
    with _marking:
        flags = (w.mark_of(hwnd)[1] | on) & ~off
        if state is not None:
            flags = flags & ~0xF | state
        if flags:
            user32.SetPropW(hwnd, w.UNSEEN, os.getpid() << 8 | flags)
        else:
            user32.RemovePropW(hwnd, w.UNSEEN)


_marking = threading.Lock()


def _alpha(hwnd: int, alpha: int) -> bool:
    return bool(user32.SetLayeredWindowAttributes(hwnd, 0, alpha, LWA_ALPHA))


def _fade(hwnd: int, state: int, through: int = 0) -> bool:
    """Make a window transparent, so that nobody sees it. through: and let the mouse and a pen through it."""
    _mark(hwnd, state, on=ON_TOP if not w.unseen(hwnd) and _is_topmost(hwnd) and (
        state != w.ALONG or _is_so_itself(hwnd)) else 0)
    _style(hwnd, on=LAYERED | through, off=THROUGH & ~through)
    return _alpha(hwnd, ALPHA)


def _is_so_itself(hwnd: int) -> bool:
    """Whether a menu or dialog that is always on top would be so without its owner, which takes it along."""
    owner = user32.GetWindow(hwnd, GW_OWNER)
    return not owner or not _is_topmost(owner) or w.class_name(hwnd) == MENU


def _opaque(hwnd: int) -> None:
    """Take our transparency off a window again."""
    _alpha(hwnd, 255)
    _style(hwnd, off=LAYERED | THROUGH)
    _mark(hwnd, 0, off=ON_TOP)


def _hold_back(hwnd: int) -> bool:
    """Have a window not come in front by itself: when it is pressed, or when the person closes the one in front. It
    has no button in the taskbar then unless it asks for one, and Paint's went away for each stroke."""
    before = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
    if before & WS_EX_NOACTIVATE:
        return True
    ours, noted = WS_EX_NOACTIVATE, NO_ACTIVATE
    if not before & (WS_EX_TOOLWINDOW | WS_EX_APPWINDOW) and not user32.GetWindow(hwnd, GW_OWNER):
        ours, noted = ours | WS_EX_APPWINDOW, noted | APP_WINDOW
    _mark(hwnd, on=noted)
    return bool(_style(hwnd, on=ours) & WS_EX_NOACTIVATE)


def _let_go(hwnd: int) -> None:
    """It may come in front again."""
    noted = w.mark_of(hwnd)[1]
    _style(hwnd, off=(WS_EX_NOACTIVATE if noted & NO_ACTIVATE else 0) | (WS_EX_APPWINDOW if noted & APP_WINDOW else 0))
    _mark(hwnd, off=NO_ACTIVATE | APP_WINDOW)


class Changes:
    """Changes to windows. Windows waits for the app with nearly all of them, so those of one that is busy are made
    as soon as it answers, in their order."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._waiting: dict[int, list[Callable[[], None]]] = {}

    def wait(self, hwnd: int) -> bool:
        """Whether some are still to be made in this window."""
        return hwnd in self._waiting

    def make(self, hwnd: int, change: Callable[[], None]) -> bool:
        """Returns whether it is made. If not, it will be."""
        if not self._is_after_others(hwnd, change):
            if not _is_busy(hwnd):
                change()
                return True
            with self._lock:
                first = hwnd not in self._waiting
                self._waiting.setdefault(hwnd, []).append(change)
            if first:
                threading.Thread(target=self._later, args=(hwnd,), name="overshoulder-changes", daemon=True).start()
        return False

    def _is_after_others(self, hwnd: int, change: Callable[[], None]) -> bool:
        with self._lock:
            if hwnd in self._waiting:
                self._waiting[hwnd].append(change)
            return hwnd in self._waiting

    def _later(self, hwnd: int) -> None:
        while True:
            while w.is_window(hwnd) and _is_busy(hwnd):
                time.sleep(LOOK_S)
            with self._lock:
                if not self._waiting[hwnd] or not w.is_window(hwnd):
                    del self._waiting[hwnd]
                    return
                change = self._waiting[hwnd].pop(0)
            try:
                change()
            except Exception:
                log.exception("a window could not be put back as it was")


CHANGES = Changes()


@contextlib.contextmanager
def stays_behind(top: int) -> Iterator[None]:
    """Meanwhile a press in the window does not bring it in front."""
    if user32.GetWindowLongPtrW(top, GWL_EXSTYLE) & WS_EX_NOACTIVATE:
        yield
        return
    if CHANGES.wait(top) or _is_busy(top, WAITS_S):
        raise BackgroundUnsupported("its app doesn't answer now")
    try:
        if not _hold_back(top):
            raise BackgroundUnsupported("its window can't be kept from coming in front")
        yield
    finally:
        CHANGES.make(top, lambda: _let_go(top))


# -- the press of a pen --------------------------------------------------------------------------

def press(top: int, x: int, y: int, down: Callable[[], None]) -> None:
    """Run down(), a press of the agent's pen at a screen point of a window that something covers there."""
    if user32.GetWindow(top, GW_OWNER):  # the window that it belongs to would come along
        raise BackgroundUnsupported(COVERED + "the pen doesn't reach a dialog under it")
    if w.is_cloaked(top):
        raise BackgroundUnsupported("the pen doesn't reach a window on another desktop")
    if not w.window_rect(top).contains(x, y):
        raise BackgroundUnsupported("this point is not in the window any more")
    if any(h and not w.takes_our_input(h) for h in (w.window_at(*bg.cursor_pos()), w.foreground())):
        # What they click now is kept back for a moment, and could not be handed on to that one.
        raise BackgroundUnsupported(COVERED + "the person works in a program that runs as administrator")
    end = time.monotonic() + HELD_BUTTON_S
    while any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in BUTTONS):  # what they drag must not end up there
        if time.monotonic() > end:
            raise BackgroundUnsupported("the person holds a mouse button down")
        time.sleep(0.005)
    WINDOWS.wait_ready(top)
    if CHANGES.wait(top) or _is_busy(top, WAITS_S):
        raise BackgroundUnsupported(COVERED + "its app doesn't answer now")
    lifted: list[int] = []

    def let_clicks_through() -> None:
        """At once, whatever the app does."""
        for h in lifted:
            _alpha(h, 0)
        _frames(FRAMES)

    with WINDOWS.lock_of(top), HeldClicks(let_clicks_through) as clicks:  # the lock: it is not to show in this moment
        if not clicks.ok:
            raise BackgroundUnsupported(COVERED + "Windows doesn't let us keep the person's clicks out of it")
        owned = [h for h, _ in w.owned_windows(top)]
        if any(_is_layered(h) for h in (top, *owned)):
            raise BackgroundUnsupported(COVERED + "its app draws it in a way that the pen can't be let through to")
        kept = {h: state for h in (top, *owned) if (state := w.unseen(h)) in (w.OPEN, w.ALONG, w.BEHIND)}
        pinned = [h for h in owned if _is_topmost(h)]
        on_top, under, front = _is_topmost(top), _above(top), w.foreground()

        def lower() -> None:
            for h in lifted:
                _style(h, on=THROUGH)
            _put_under(top, under, front, on_top)
            _bring_down(top, owned, pinned)
            _frames(FRAMES)  # only now do clicks go where they did before

        def show_again() -> None:
            for h in lifted:
                if h in kept and w.unseen(h):
                    _alpha(h, ALPHA)
                else:
                    _opaque(h)

        lifted += [top, *owned]
        try:
            for h in (*owned, top):
                _fade(h, kept.get(h, w.LIFTED))
            if not all([_pin(h, True) for h in (top, *reversed(owned))]):
                raise BackgroundUnsupported(COVERED + "Windows doesn't let it on top")
            since = time.perf_counter()
            _frames(FRAMES)
            time.sleep(max(0.0, HITTABLE_S - (time.perf_counter() - since)))
            if (there := w.window_at(x, y)) != top:
                raise BackgroundUnsupported(
                    "a menu or dialog of the app is open there" if there in owned else
                    COVERED + "it can't be reached under that one")
            if not clicks.more_time():
                raise BackgroundUnsupported(COVERED + "its app takes too long")
            down()
            time.sleep(0.01)
        finally:
            if not CHANGES.make(top, lower):  # the press may well be what keeps the app busy
                let_clicks_through()
            clicks.hand_on()
            CHANGES.make(top, show_again)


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
    if now == top != front:  # they went to this one meanwhile, and are to see what they type in
        return
    if not (under and w.is_window(under) and not _is_topmost(under)):
        # They closed it, or none was there. Then only a window that they went to meanwhile belongs over this one.
        under = now if (now != top and (under or now != front) and now and not _is_topmost(now)
                        and not bg.is_shell(now)) else 0  # the empty desktop: nothing shows under that
    if under:
        goes_under(under)


def _bring_down(top: int, owned: list[int], pinned: list[int]) -> None:
    """Its menus and dialogs, topmost first, came down with a window, or didn't. pinned: those that stay on top."""
    over = _above(top)
    for h in owned:
        if h not in pinned:
            if _is_topmost(h):
                _pin(h, False)  # over all the others that are not always on top
                if over:
                    _place(h, over)
            over = h
    for h in reversed(pinned):
        _pin(h, True)


# -- windows that are minimized, and browsers that are covered -------------------------------------

def _without(area: w.Rect, r: w.Rect) -> list[w.Rect]:
    """What is left of an area that this lies over."""
    c = area.intersect(r)
    if c.empty:
        return [area]
    parts = (w.Rect(area.left, area.top, area.right, c.top), w.Rect(area.left, c.bottom, area.right, area.bottom),
             w.Rect(area.left, c.top, c.left, c.bottom), w.Rect(c.right, c.top, area.right, c.bottom))
    return [p for p in parts if not p.empty]


def _screen() -> w.Rect:
    x, y, width, height = map(user32.GetSystemMetrics, (SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN,
                                                        SM_CYVIRTUALSCREEN))
    return w.Rect(x, y, x + width, y + height)


def _under(hwnd: int) -> set[int]:
    """The windows that lie under this one, on any desktop."""
    order = [h for h, _ in w.visible_windows(also_cloaked=True)]
    return set(order[order.index(hwnd) + 1:]) if hwnd in order else set()


def _is_covered(hwnd: int, below: set[int]) -> bool:
    """Whether nothing of a window shows where it belongs: over those in below, and under all the others. Only those
    count that nothing shows through, as far as Windows can tell."""
    left = [w.frame_bounds(hwnd).intersect(_screen())]
    for h, r in w.visible_windows():
        see_through = (user32.GetWindowLongPtrW(h, GWL_EXSTYLE) & (LAYERED | THROUGH | WS_EX_TOOLWINDOW)
                       or user32.GetWindowRgnBox(h, wt.RECT()))  # one with a shape of its own
        if h != hwnd and h not in below and not see_through and not w.is_owned_by(h, hwnd):
            left = [p for area in left for p in _without(area, r)]
        if not left:
            return True
    return False


class Windows:
    """The windows that are open for agents only, by handle."""

    def __init__(self) -> None:
        self._books = threading.RLock()  # for what follows, and never for long
        self._locks: dict[int, threading.RLock] = {}
        self._open: dict[int, float] = {}  # and since when, on time.monotonic()'s clock
        self._below: dict[int, set[int]] = {}  # the covered ones among them, and what lies under each in its place
        self._away: dict[int, float] = {}  # those that were on another desktop, and when last
        self._with: dict[int, int] = {}  # their menus and dialogs, and which of them each goes with
        self._lent: dict[int, float] = {}  # those that an agent needed the person's mouse in, and since when they show
        self._refused: dict[int, float] = {}  # those that didn't open, and until when they are left alone
        self._watch: threading.Thread | None = None
        self._watched: set[int] = set()

    def lock_of(self, hwnd: int) -> threading.RLock:
        """Held while this window is being changed."""
        with self._books:
            return self._locks.setdefault(hwnd, threading.RLock())

    def open(self, hwnd: int) -> bool:
        """Open a window that is minimized, or a browser's that is wholly covered, for agents only. Returns whether it
        is open like that now."""
        with self.lock_of(hwnd):
            if hwnd in self._open and not user32.IsIconic(hwnd):
                return True
            if not self._opens(hwnd):
                return False
        time.sleep(DRAWS_S)  # without the lock: the person may open it, or uncover it, right now
        return hwnd in self._open

    def _opens(self, hwnd: int) -> bool:
        covered = not user32.IsIconic(hwnd)
        if (covered and self._hides(hwnd) is None or time.monotonic() < self._refused.get(hwnd, 0.0)
                or CHANGES.wait(hwnd) or _is_busy(hwnd, 1.0) or _is_layered(hwnd)):
            return False
        with self._books:
            self._lent.pop(hwnd, None)
            self._below.pop(hwnd, None)  # if they have minimized it since
            self._open.setdefault(hwnd, 0.0)
            if self._watch is None or not self._watch.is_alive():
                self._watch = threading.Thread(target=self._look, name="overshoulder-unseen", daemon=True)
                self._watch.start()
        end = time.monotonic() + 1.0
        while hwnd not in self._watched and time.monotonic() < end:  # a dialog that it has shows with it
            time.sleep(0.005)
        try:
            opened = self._put_on_top(hwnd) if covered else self._show_to_agents(hwnd)
        except BackgroundUnsupported:
            self._refused[hwnd] = time.monotonic() + REFUSED_S
            opened = False
        if opened:
            self._open[hwnd] = time.monotonic()
        else:
            self._end(hwnd, closing=True)
        return opened

    def _hides(self, hwnd: int) -> set[int] | None:
        """What lies under a window that takes itself for hidden, because others cover it and its dialogs wholly. None
        for any other window."""
        if (w.class_name(hwnd) != HIDES_WHEN_COVERED or user32.GetWindow(hwnd, GW_OWNER) or w.is_cloaked(hwnd)
                or w.foreground() == hwnd):
            return None
        if not all(_is_covered(h, _under(h)) for h in (hwnd, *(h for h, _ in w.owned_windows(hwnd)))):
            return None
        # Those of other agents are on top now, and belong under this one if it doesn't lie under them.
        return _under(hwnd) | {h for h, below in list(self._below.items()) if h != hwnd and hwnd not in below}

    def _put_on_top(self, hwnd: int) -> bool:
        """Returns False if something of it has come to show meanwhile. Then it is left as it is."""
        below = self._hides(hwnd)
        with self._books:
            self._below[hwnd] = below or set()
        if below is None:
            return False
        for h, _ in w.owned_windows(hwnd):
            self._goes_along(h)
            if not w.unseen(h):
                raise BackgroundUnsupported("a dialog of it can't be made transparent")
        if not (_fade(hwnd, w.BEHIND, THROUGH) and _hold_back(hwnd) and _pin(hwnd, True)):
            raise BackgroundUnsupported("its window can't be on top without showing")
        return True

    def _show_to_agents(self, hwnd: int) -> bool:
        if not _fade(hwnd, w.OPEN, THROUGH):
            raise BackgroundUnsupported("its window can't be made transparent")
        if not _hold_back(hwnd):
            raise BackgroundUnsupported("its window can't be kept from coming in front")
        with bg.ForegroundGuard(hwnd, None):
            bg._take_turn()  # now the app did not get the last input, and may not come in front
            if not _until_iconic(hwnd, False, SW_SHOWNOACTIVATE):  # as large as the screen if it was
                raise BackgroundUnsupported("its window doesn't open")
            _pin(hwnd, True)
        return True

    def wait_ready(self, hwnd: int) -> None:
        """An app can miss what a pen does right after its window has opened."""
        since = self._open.get(hwnd)
        if since is not None:
            time.sleep(max(0.0, since + READY_S - time.monotonic()))

    def show(self, hwnd: int, lent: bool = False) -> None:
        """The person opened it: from now on it is a window like any other. lent: an agent needs their mouse there, and
        it is minimized again after all when the agents are done, unless the person has gone to it by then."""
        with self.lock_of(hwnd):
            with self._books:
                self._lent.pop(hwnd, None)
                if hwnd not in self._open:
                    return
                if lent and hwnd not in self._below:
                    self._lent[hwnd] = time.monotonic()
            self._end(hwnd)

    def close(self, hwnd: int) -> None:
        """The agents are done with it: it is minimized or covered again, as the person left it."""
        with self.lock_of(hwnd):
            with self._books:
                lent = self._lent.pop(hwnd, None)
            if hwnd in self._open:
                self._end(hwnd, closing=True)
            elif lent and hwnd not in (front := w.foreground(), w.root_owner(front)):
                CHANGES.make(hwnd, lambda: _minimize(hwnd))

    def _end(self, hwnd: int, closing: bool = False) -> None:
        """closing: it is as the person left it again, minimized or in its place under others."""
        with self._books:
            del self._open[hwnd]
            below = self._below.pop(hwnd, None)
            self._away.pop(hwnd, None)
            along = [h for h, top in self._with.items() if top == hwnd]
            for h in along:
                del self._with[h]

        def as_it_was() -> None:
            if closing and below is None:  # its app may get to it only now
                _minimize(hwnd)
            if w.is_window(hwnd) and w.unseen(hwnd):
                owned = [h for h in reversed(along) if w.is_window(h) and w.is_owned_by(h, hwnd)]
                if closing and below is not None:
                    on_top = bool(w.mark_of(hwnd)[1] & ON_TOP)
                    _put_under(hwnd, _lowest_over(hwnd, below, on_top), 0, on_top)
                else:
                    _take_down(hwnd, to_the_bottom=closing)
                _bring_down(hwnd, owned, [h for h in owned if w.mark_of(h)[1] & ON_TOP])
            for h in (hwnd, *along):
                if w.is_window(h) and w.unseen(h):
                    _opaque(h)
                    _let_go(h)

        CHANGES.make(hwnd, as_it_was)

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
                    tops, seen = list(self._open), list(self._lent)
                    for top in set(tops) - set(hooks):
                        hooks[top] = user32.SetWinEventHook(EVENT_OBJECT_SHOW, EVENT_OBJECT_SHOW, None, shown,
                                                            w.pid_of(top), 0, 0)
                        self._watched.add(top)
                    for top in set(hooks) - set(tops):
                        user32.UnhookWinEvent(hooks.pop(top))
                        self._watched.discard(top)
                    if not tops and not seen:
                        self._watch = None
                        return
                user32.MsgWaitForMultipleObjects(0, None, False, int(LOOK_S * 1000), QS_ALLINPUT)
                while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    user32.DispatchMessageW(ctypes.byref(msg))
                front = w.foreground()
                top = next((h for h in (front, w.root_owner(front)) if h in (*tops, *seen)), 0) if front else 0
                try:
                    if top and top == last and self._went_there(top):
                        self.show(top)
                    for hwnd in (*tops, *seen):
                        if not w.is_window(hwnd):
                            self.show(hwnd)
                    self._look_at_covered(front)
                except Exception:
                    log.exception("the watch for windows that the person opens failed")
                last = top
        finally:
            for top, hook in hooks.items():
                user32.UnhookWinEvent(hook)
                self._watched.discard(top)

    def _look_at_covered(self, front: int) -> None:
        """Put a covered window back in its place as soon as a part of it would show there."""
        for hwnd, below in list(self._below.items()):
            if front in below and not bg.is_shell(front):
                # That one has come up, over this one, and its dialogs and owner with it. When the person minimizes what
                # lay over this window, Windows picks one like that too, as this one doesn't come in front by itself.
                below -= {h for h in below if w.root_owner(h) == w.root_owner(front)}
            if w.is_cloaked(hwnd):  # another desktop is in view, and what covers this window is not among those shown
                self._away[hwnd] = time.monotonic()
            elif (time.monotonic() - self._away.get(hwnd, -SETTLES_S) >= SETTLES_S and front != hwnd
                  and not user32.IsIconic(hwnd) and not _is_covered(hwnd, below)):
                with self.lock_of(hwnd):
                    if hwnd in self._below:
                        self._end(hwnd, closing=True)

    def _went_there(self, top: int) -> bool:
        """Whether this window is in front for the person: they opened it, or something did for them, as a link does.
        One that comes by itself while an agent works in it is on its way back (ForegroundGuard), and one that an agent
        borrowed their mouse in came for that."""
        since, theirs = self._lent.get(top), bg.persons_window()
        if since is None:
            return top in (theirs, w.root_owner(theirs))
        idle = inp.person_idle_s()
        return idle < 1.0 and idle < time.monotonic() - since

    def _goes_along(self, hwnd: int) -> None:
        """A menu or dialog that a window shows which is open for agents only is not to be seen either."""
        top = next((h for h in list(self._open) if w.is_owned_by(hwnd, h)), 0) or self._menu_of(hwnd)
        if not top or w.unseen(hwnd) or _is_layered(hwnd):
            return
        with self._books:
            if top not in self._open:
                return
            self._with = {h: t for h, t in self._with.items() if w.is_window(h)} | {hwnd: top}

        def fade() -> None:
            _fade(hwnd, w.ALONG, THROUGH)
            if hwnd not in self._with:  # the person opened the window right now
                _opaque(hwnd)

        CHANGES.make(hwnd, fade)

    def _menu_of(self, hwnd: int) -> int:
        """Some menus have no owner. While the person works in another app, the menu of this one is not theirs."""
        return next((h for h in list(self._open) if w.is_menu_of(hwnd, h)
                     and w.app_pid(w.foreground()) != w.app_pid(h)), 0)


WINDOWS = Windows()


def _until_iconic(hwnd: int, iconic: bool, how: int) -> bool:
    """Ask an app to show its window like this until it is minimized, or no longer. Whether it is in time. ShowWindow
    waits for the app, so it gets a thread of its own. ShowWindowAsync doesn't wait, but in 4 runs of 16 it returned
    that all was well and Paint stayed minimized, up to ten calls in a row (measured)."""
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


def _lowest_over(hwnd: int, below: set[int], on_top: bool) -> int:
    """The window right over the place of one that lies over those in below. on_top: it is always on top."""
    cloaked = w.is_cloaked(hwnd)  # when another desktop is in view, what lies over it is cloaked too
    return next((h for h, r in reversed(w.visible_windows(also_cloaked=True))
                 if h != hwnd and h not in below and not user32.IsIconic(h) and not w.unseen(h) and not r.empty
                 and _is_topmost(h) == on_top and w.is_cloaked(h) == cloaked and not w.is_owned_by(h, hwnd)
                 and not bg.is_shell(h)), 0)


def _take_down(hwnd: int, to_the_bottom: bool) -> None:
    """One that was open for agents is no longer on top of everything, unless it was before. to_the_bottom: it belongs
    minimized, so if its app hasn't done that, it goes where it covers nothing."""
    if to_the_bottom and not user32.IsIconic(hwnd):
        _place(hwnd, HWND_BOTTOM)
    elif not w.mark_of(hwnd)[1] & ON_TOP:
        _pin(hwnd, False)


def _minimize(hwnd: int) -> None:
    if w.is_window(hwnd) and not user32.IsIconic(hwnd) and _until_iconic(hwnd, True, SW_SHOWMINNOACTIVE):
        time.sleep(0.3)  # Windows shows how it shrinks


def put_back() -> int:
    """For the watchdog, again and again: undo what a gateway that has ended left changed. Returns in how many windows,
    not counting their menus and dialogs. An app that doesn't answer keeps its window as it is until the next time."""
    done = 0
    for hwnd in sorted(w.marked(), key=lambda h: bool(user32.GetWindow(h, GW_OWNER))):  # those go with their owners
        gateway, noted = w.mark_of(hwnd)
        if not noted or w.is_running(gateway) or _is_busy(hwnd):
            continue
        state, on_top = noted & 0xF, bool(noted & ON_TOP)
        if state == w.OPEN:
            _minimize(hwnd)
            _take_down(hwnd, to_the_bottom=True)
        elif state == w.BEHIND and on_top:
            _put_under(hwnd, _lowest_over(hwnd, set(), True), 0, True)
        elif state == w.BEHIND:  # nobody knows its place any more, and others covered it
            _place(hwnd, HWND_BOTTOM)
        elif state == w.LIFTED and not user32.GetWindow(hwnd, GW_OWNER):
            _put_under(hwnd, 0, 0, on_top)
        elif state == w.LIFTED and _is_topmost(hwnd) != on_top:
            _pin(hwnd, on_top)
        done += state in (w.OPEN, w.LIFTED, w.BEHIND) and not user32.GetWindow(hwnd, GW_OWNER)
        _opaque(hwnd)
        _let_go(hwnd)
    return done
