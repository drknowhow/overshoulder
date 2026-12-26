"""Windows of Overshoulder's own that lie over an agent's window: badge, outline, marks and the agent's pointer.

They are kept right over that window in the order of windows, so that whatever covers it covers them too, and are
left out of every picture of the screen.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt

from overshoulder.driver import windows as w

GW_HWNDPREV = 3
GWL_EXSTYLE, WS_EX_TOPMOST = -20, 0x8
HWND_TOPMOST, HWND_NOTOPMOST = -1, -2
SWP = 0x1 | 0x2 | 0x10 | 0x200  # no size, no move, not activated, and an owner keeps its place
WDA_EXCLUDEFROMCAPTURE = 0x11

user32 = ctypes.WinDLL("user32", use_last_error=True)  # this module's own, so its types stay its own
user32.SetPropW.argtypes = [wt.HWND, wt.LPCWSTR, wt.HANDLE]
user32.GetWindow.argtypes, user32.GetWindow.restype = [wt.HWND, wt.UINT], wt.HWND
user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, *[ctypes.c_int] * 4, wt.UINT]
user32.SetWindowDisplayAffinity.argtypes = [wt.HWND, wt.DWORD]
user32.IsWindowVisible.argtypes = user32.IsIconic.argtypes = user32.IsWindow.argtypes = [wt.HWND]
user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]


def claim(hwnd: int) -> bool:
    """Make a window one of these. Returns whether pictures of the screen leave it out from now on."""
    user32.SetPropW(hwnd, w.OVERLAY, 1)
    return bool(user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE))


def on_screen(hwnd: int) -> bool:
    """Whether a window can be seen at all: shown, not minimised or open for agents only, and on the desktop that is
    in view."""
    return bool(user32.IsWindowVisible(hwnd)) and not user32.IsIconic(hwnd) and not w.is_cloaked(hwnd) \
        and w.unseen(hwnd) not in (w.OPEN, w.ALONG, w.BEHIND)


def is_over(own: int, target: int) -> bool:
    """Whether own lies over the target with nothing between them but others of these."""
    h = target
    for _ in range(200):
        h = user32.GetWindow(h, GW_HWNDPREV)
        if not h or h == own:
            return bool(h)
        if user32.IsWindowVisible(h) and not w.is_overlay(h):
            return False
    return False


def _topmost(hwnd: int) -> bool:
    return bool(user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST)


def put_over(own: int, target: int) -> None:
    """Put own right over the target. Without a target (a whole screen) it goes over everything."""
    if not target:
        if not _topmost(own):
            _place(own, HWND_TOPMOST)
        return
    if w.unseen(target):  # it is on top of everything for a moment, and nobody is to see that
        return
    top = _topmost(target)
    if _topmost(own) == top and is_over(own, target):
        return
    above = user32.GetWindow(target, GW_HWNDPREV)
    while above and (above == own or w.is_overlay(above) or not user32.IsWindowVisible(above)):
        above = user32.GetWindow(above, GW_HWNDPREV)
    if above and _topmost(above) == top:
        if _topmost(own) and not top:
            _place(own, HWND_NOTOPMOST)
        _place(own, above)  # right under what lies over the target
    else:  # the target is the first of its kind; a window is put over all others that are not topmost in two steps
        _place(own, HWND_TOPMOST)
        if not top:
            _place(own, HWND_NOTOPMOST)


def _place(own: int, after: int) -> None:
    user32.SetWindowPos(own, after, 0, 0, 0, 0, SWP)
