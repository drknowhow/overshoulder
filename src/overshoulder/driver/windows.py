"""Top-level window queries via Win32: enumeration, identity, bounds and ownership."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
from collections.abc import Callable
from dataclasses import dataclass

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
dwmapi = ctypes.windll.dwmapi
advapi32 = ctypes.windll.advapi32

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
TOKEN_QUERY, TOKEN_ELEVATION = 0x0008, 20
ERROR_INVALID_PARAMETER = 87  # OpenProcess: there is no such process
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
GA_PARENT, GA_ROOTOWNER = 1, 3
GW_OWNER = 4
OVERLAY = "OvershoulderOverlay"  # the window property that marks one of our own
UNSEEN = "OvershoulderUnseen"  # and the one of a window that is there for agents without showing (unseen.py)
# Its states: for as long as they work in one that is minimized, for one press of a pen, a menu or dialog that goes with
# the window it belongs to, and for as long as they work in a browser that others cover.
OPEN, LIFTED, ALONG, BEHIND = 1, 2, 3, 4
GWL_STYLE, GWL_EXSTYLE = -16, -20
WS_POPUP, WS_CAPTION, WS_EX_TOPMOST = 0x80000000, 0x00C00000, 0x8
CLICK_THROUGH = 0x80000 | 0x20  # WS_EX_LAYERED with WS_EX_TRANSPARENT: the mouse goes to what is under it

user32.GetForegroundWindow.restype = wt.HWND
user32.GetAncestor.restype = wt.HWND
user32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
user32.GetWindow.restype = wt.HWND
user32.GetWindow.argtypes = [wt.HWND, wt.UINT]
user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
user32.IsWindow.argtypes = [wt.HWND]
user32.GetPropW.argtypes, user32.GetPropW.restype = [wt.HWND, wt.LPCWSTR], wt.HANDLE
user32.IsChild.argtypes = [wt.HWND, wt.HWND]
user32.IsWindowVisible.argtypes = [wt.HWND]
user32.IsWindowEnabled.argtypes = [wt.HWND]
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
user32.GetWindowTextLengthW.argtypes = [wt.HWND]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.GetCurrentProcess.restype = wt.HANDLE
advapi32.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
advapi32.GetTokenInformation.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD,
                                         ctypes.POINTER(wt.DWORD)]
kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
kernel32.GetProcessTimes.argtypes = [wt.HANDLE] + [ctypes.c_void_p] * 4
kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
dwmapi.DwmGetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    @property
    def empty(self) -> bool:
        return self.width <= 0 or self.height <= 0

    def contains(self, x: int, y: int) -> bool:
        return self.left <= x < self.right and self.top <= y < self.bottom

    def contains_rect(self, other: Rect) -> bool:
        return (self.left <= other.left and self.top <= other.top
                and other.right <= self.right and other.bottom <= self.bottom)

    def intersect(self, other: Rect) -> Rect:
        r = Rect(max(self.left, other.left), max(self.top, other.top),
                 min(self.right, other.right), min(self.bottom, other.bottom))
        return r if not r.empty else Rect(0, 0, 0, 0)

    def center(self) -> tuple[int, int]:
        return (self.left + self.width // 2, self.top + self.height // 2)


def is_window(hwnd: int) -> bool:
    return bool(user32.IsWindow(hwnd))


def app_pid(hwnd: int) -> int:
    """The process of the app a window shows: for a Store app not the one that frames all of them."""
    return hosted_app_pid(hwnd) or pid_of(hwnd)


def is_shown(hwnd: int) -> bool:
    """The window exists and is shown (it may still be covered, minimized or off screen)."""
    return bool(user32.IsWindow(hwnd) and user32.IsWindowVisible(hwnd))


def closed_to_input(hwnd: int) -> int:
    """The disabled window that keeps a person's mouse and keys away from a control: the control itself, which apps show
    greyed out, or one that it is in, as the window of an app is while a dialog waits for an answer. 0 if there is
    none. Messages from another program get through all the same."""
    while hwnd and is_window(hwnd):
        if not user32.IsWindowEnabled(hwnd):
            return hwnd
        hwnd = user32.GetAncestor(hwnd, GA_PARENT) or 0
    return 0


def pid_of(hwnd: int) -> int:
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def title(hwnd: int) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def window_rect(hwnd: int) -> Rect:
    r = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    return Rect(r.left, r.top, r.right, r.bottom)


def frame_bounds(hwnd: int) -> Rect:
    """Visible frame without the invisible resize border Windows 10/11 adds around windows."""
    r = wt.RECT()
    if dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(r), ctypes.sizeof(r)):
        return window_rect(hwnd)
    return Rect(r.left, r.top, r.right, r.bottom)


BY_SHELL = 2  # on another desktop, or an app that Windows has put to sleep


def cloak(hwnd: int) -> int:
    """Who hides a window that says it is shown (BY_SHELL), or 0."""
    v = wt.DWORD()
    if dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(v), ctypes.sizeof(v)):
        return 0
    return v.value


def is_cloaked(hwnd: int) -> bool:
    return bool(cloak(hwnd))


def root_owner(hwnd: int) -> int:
    return user32.GetAncestor(hwnd, GA_ROOTOWNER) or 0


def is_owned_by(hwnd: int, owner: int) -> bool:
    """Whether hwnd is a dialog or popup of owner: its own owner, or that one's, and so on, is owner. A child
    window (a control) has no owner, and neither has the list a combo box opens."""
    h = hwnd
    for _ in range(32):
        h = user32.GetWindow(h, GW_OWNER) or 0
        if not h or h == owner:
            return bool(h)
    return False


def is_overlay(hwnd: int) -> bool:
    """Whether it is one of Overshoulder's own that lie over an agent's window (overlay.py)."""
    return bool(user32.GetPropW(hwnd, OVERLAY))


def mark_of(hwnd: int) -> tuple[int, int]:
    """What unseen.py has noted on a window that it changed: the gateway's pid, and the state with some flags. (0, 0)
    for a window that is as its app made it."""
    value = user32.GetPropW(hwnd, UNSEEN) or 0
    return value >> 8, value & 0xFF


def unseen(hwnd: int) -> int:
    """OPEN, LIFTED, ALONG or BEHIND if a window is there for agents without showing, else 0."""
    return mark_of(hwnd)[1] & 0xF


def marked() -> list[int]:
    """All top-level windows that unseen.py has changed."""
    out: list[int] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _cb(h, _lp):
        if user32.GetPropW(h, UNSEEN):
            out.append(h)
        return True

    user32.EnumWindows(_cb, 0)
    return out


def is_minimized(hwnd: int) -> bool:
    return bool(user32.IsIconic(hwnd))


def token_elevated(process_handle) -> bool | None:
    tok = wt.HANDLE()
    if not advapi32.OpenProcessToken(process_handle, TOKEN_QUERY, ctypes.byref(tok)):
        return None
    try:
        val, size = wt.DWORD(), wt.DWORD()
        if not advapi32.GetTokenInformation(tok, TOKEN_ELEVATION, ctypes.byref(val), ctypes.sizeof(val),
                                            ctypes.byref(size)):
            return None
        return bool(val.value)
    finally:
        kernel32.CloseHandle(tok)


def process_elevated(pid: int) -> bool | None:
    """True/False, or None when the process cannot be inspected."""
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        return token_elevated(h)
    finally:
        kernel32.CloseHandle(h)


def takes_our_input(hwnd: int) -> bool:
    """Whether Windows lets us send input to a window: not to one that runs as administrator, unless we do too."""
    return token_elevated(kernel32.GetCurrentProcess()) or process_elevated(pid_of(hwnd)) is False


def in_one_line(a: int, b: int) -> bool:
    """Whether two windows are the same, or one lies in the other."""
    return a in (0, b) or bool(user32.IsChild(a, b) or user32.IsChild(b, a))


def shown_owner(hwnd: int) -> int:
    """The window that owns this one, or 0. Some programs give their main window an owner that shows nothing."""
    owner = user32.GetWindow(hwnd, GW_OWNER) or 0
    return owner if owner and is_shown(owner) and not window_rect(owner).empty else 0


def foreground() -> int:
    return user32.GetForegroundWindow() or 0


class _FILETIME(ctypes.Structure):
    _fields_ = [("lo", wt.DWORD), ("hi", wt.DWORD)]


def is_running(pid: int) -> bool:
    """Whether a process has not ended yet. True if that can't be told."""
    h = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
    if not h:
        return ctypes.GetLastError() != ERROR_INVALID_PARAMETER
    try:
        return kernel32.WaitForSingleObject(h, 0) != 0
    finally:
        kernel32.CloseHandle(h)


def process_identity(pid: int) -> tuple[int, str] | None:
    """(creation time as FILETIME ticks, image path) for pid, or None if the process is gone."""
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        c, e, k, u = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
        times = [ctypes.byref(t) for t in (c, e, k, u)]
        if not kernel32.GetProcessTimes(h, *times):
            return None
        size = wt.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        path = buf.value if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)) else ""
        return ((c.hi << 32) | c.lo, path)
    finally:
        kernel32.CloseHandle(h)


def program_of(pid: int) -> str:
    """The image file name of a process, such as "notepad.exe", or "" if it is gone or can't be read."""
    ident = process_identity(pid) if pid else None
    return ident[1].rsplit("\\", 1)[-1] if ident else ""


def _enum_children(hwnd: int) -> list[int]:
    out: list[int] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _cb(h, _lp):
        out.append(h)
        return True

    user32.EnumChildWindows(hwnd, _cb, 0)
    return out


def windows_inside(hwnd: int) -> dict[int, list[int]]:
    """The windows inside a window that are not hidden, at any depth, by the window that each is right in."""
    out: dict[int, list[int]] = {}
    for h in _enum_children(hwnd):
        if user32.IsWindowVisible(h):
            out.setdefault(user32.GetAncestor(h, GA_PARENT), []).append(h)
    return out


def hosted_app_pid(hwnd: int) -> int | None:
    """For a UWP window hosted by ApplicationFrameHost, the pid of the app's CoreWindow."""
    if class_name(hwnd) != "ApplicationFrameWindow":
        return None
    host = pid_of(hwnd)
    for child in _enum_children(hwnd):
        if class_name(child) == "Windows.UI.Core.CoreWindow" and pid_of(child) != host:
            return pid_of(child)
    return None


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    title: str
    class_name: str
    pid: int
    process: str  # image file name, e.g. "notepad.exe"
    bounds: Rect


def top_windows(also: Callable[[int], bool] = lambda hwnd: False) -> list[WindowInfo]:
    """Visible, uncloaked, titled top-level windows in z-order (topmost first). also: which cloaked ones to list."""
    out: list[WindowInfo] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _cb(h, _lp):
        if user32.IsWindowVisible(h) and not user32.GetWindow(h, GW_OWNER) and not is_overlay(h):
            t = title(h)
            if t and (not is_cloaked(h) or also(h)):
                pid = app_pid(h)
                out.append(WindowInfo(h, t, class_name(h), pid, program_of(pid), frame_bounds(h)))
        return True

    user32.EnumWindows(_cb, 0)
    return out


def visible_windows(also_cloaked: bool = False) -> list[tuple[int, Rect]]:
    """Every visible, uncloaked top-level window with its frame, owned and untitled ones too (menus,
    dialogs, tooltips), in z-order. top_windows() lists what an agent can pick; this is what is on screen. Neither
    has the badges and outlines of Overshoulder itself. also_cloaked: and those on other desktops."""
    out: list[tuple[int, Rect]] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _cb(h, _lp):
        if user32.IsWindowVisible(h) and (also_cloaked or not is_cloaked(h)) and not is_overlay(h):
            out.append((h, frame_bounds(h)))
        return True

    user32.EnumWindows(_cb, 0)
    return out


def owned_windows(hwnd: int) -> list[tuple[int, Rect]]:
    """The visible dialogs and popups a window owns, directly or through another, with their frames,
    topmost first. Those of a window on another desktop are hidden with it, and count."""
    out: list[tuple[int, Rect]] = []
    hidden = is_cloaked(hwnd)

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _cb(h, _lp):
        if user32.IsWindowVisible(h) and is_owned_by(h, hwnd) and (hidden or not is_cloaked(h)):
            r = frame_bounds(h)
            if not r.empty:
                out.append((h, r))
        return True

    user32.EnumWindows(_cb, 0)
    return out


def _takes_clicks(hwnd: int) -> bool:
    """Not a tooltip, nor a window that the mouse goes through, unless that is our doing."""
    return "tooltips_class32" not in class_name(hwnd) and (
        user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & CLICK_THROUGH != CLICK_THROUGH or unseen(hwnd) != 0)


def is_menu_of(hwnd: int, window: int) -> bool:
    """Whether hwnd looks like an open menu of a window's app: no title bar, always on top, of the same thread. A
    WinForms menu has no owner to tell whose it is while its app is not the active one (measured)."""
    style = user32.GetWindowLongW(hwnd, GWL_STYLE)
    return bool(style & WS_POPUP and style & WS_CAPTION != WS_CAPTION and is_shown(hwnd)
                and user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST and _takes_clicks(hwnd)
                and user32.GetWindowThreadProcessId(hwnd, None) == user32.GetWindowThreadProcessId(window, None))


def menus_of(window: int) -> list[int]:
    """The windows that look like open menus of a window's app, topmost first."""
    out: list[int] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _cb(h, _lp):
        if is_menu_of(h, window):
            out.append(h)
        return True

    user32.EnumWindows(_cb, 0)
    return out


def menu_at(window: int, x: int, y: int) -> int:
    """The topmost open menu of a window's app at (x, y), or 0."""
    return next((h for h in menus_of(window) if window_rect(h).contains(x, y)), 0)


def app_window_at(hwnd: int, x: int, y: int) -> int:
    """The window of an app that a click at (x, y) is for, whatever covers the app: the topmost dialog or
    popup of its window `hwnd` there, or `hwnd` itself. Tooltips and click-through windows are passed over."""
    return next((h for h, r in owned_windows(hwnd) if r.contains(x, y) and _takes_clicks(h)), hwnd)


GA_ROOT = 2
user32.WindowFromPoint.restype = wt.HWND
user32.WindowFromPoint.argtypes = [wt.POINT]


def window_at(x: int, y: int) -> int:
    """Top-level window that would receive a click at (x, y), or 0."""
    h = user32.WindowFromPoint(wt.POINT(x, y))
    return (user32.GetAncestor(h, GA_ROOT) or 0) if h else 0
