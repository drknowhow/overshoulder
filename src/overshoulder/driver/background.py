"""Acting on a window without the person's mouse, keyboard or foreground (see docs/SPIKE-phase2.md).

Everything here talks to the target window's own thread: posted mouse and character messages,
edit-control messages, and hotkeys whose modifiers are set in the target thread's key state. None of
that goes through SendInput, so the real cursor never moves and the person's foreground window keeps
keyboard focus. If an app grabs the foreground anyway, `ForegroundGuard` puts the person's window back;
for that it presses a key that no keyboard has.

A message that went out cannot be taken back, so a failure here says which of two things happened:
BackgroundUnsupported when nothing reached the window, and another method may be tried, or NoAnswer when
something did, and none may.

The caller (the gateway) decides whether a target may be touched; this module only does it.
"""

from __future__ import annotations

import collections
import contextlib
import ctypes
import ctypes.wintypes as wt
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from overshoulder.driver import input as inp
from overshoulder.driver import windows as w
from overshoulder.driver.person import PersonWatch, clock, wait_answering

log = logging.getLogger(__name__)

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
_sending = ctypes.WinDLL("user32", use_last_error=True)

ANSWER_S = 10.0  # an app that takes longer than this to answer a message is busy
WM_NULL, WM_SETTEXT, WM_GETTEXT, WM_GETDLGCODE = 0x0000, 0x000C, 0x000D, 0x0087
DLGC_WANTALLKEYS, DLGC_HASSETSEL, DLGC_WANTCHARS, DLGC_BUTTON = 0x0004, 0x0008, 0x0080, 0x2000
WM_KEYDOWN, WM_KEYUP, WM_CHAR, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0100, 0x0101, 0x0102, 0x0104, 0x0105
WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP, WM_LBUTTONDBLCLK = 0x0200, 0x0201, 0x0202, 0x0203
WM_RBUTTONDOWN, WM_RBUTTONUP = 0x0204, 0x0205
EM_REPLACESEL, BM_CLICK, BM_SETDONTCLICK = 0x00C2, 0x00F5, 0x00F8
MK_LBUTTON, MK_RBUTTON = 0x0001, 0x0002
SMTO_NORMAL = 0x0000
ERROR_ACCESS_DENIED, ERROR_TIMEOUT = 5, 1460
CWP_SKIPINVISIBLE, CWP_SKIPDISABLED, CWP_SKIPTRANSPARENT = 0x0001, 0x0002, 0x0004
GA_ROOT, GW_HWNDNEXT, GW_CHILD = 2, 2, 5
GWL_STYLE, GWL_EXSTYLE = -16, -20
WS_POPUP, WS_EX_TRANSPARENT, WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = 0x80000000, 0x00000020, 0x00000080, 0x08000000
BS_TYPE, BS_GROUPBOX = 0xF, 0x7
ES_PASSWORD, ES_READONLY, ES_WANTRETURN = 0x0020, 0x0800, 0x1000
SM_SWAPBUTTON = 23
VK_SHIFT, VK_CONTROL, VK_MENU = 0x10, 0x11, 0x12
LEFT = {VK_SHIFT: 0xA0, VK_CONTROL: 0xA2, VK_MENU: 0xA4}  # the left one of each
# The mouse buttons, Shift, Ctrl and Alt, also each side of them, and the Windows keys.
HELD = (0x01, 0x02, 0x04, 0x05, 0x06, *LEFT, *range(0xA0, 0xA6), 0x5B, 0x5C)
VK_UNASSIGNED, HOTKEY_ID, WM_HOTKEY, PM_REMOVE = 0xE8, 0x4F40, 0x0312, 1
FRONT_S = 0.1  # how long it is tried again to put a window in front
GUARD_S = 2.0  # how long after an action its app may still come in front because of it
GUARD_TRIES = 10  # an app that comes in front again more often than this is left there
MARGIN_S = 0.5  # someone who switches windows may type on for this long while the other one is on its way
ENTER_S = 0.5  # how long after Enter a launcher may bring a window in front
FOLDER_S = 10.0  # how long what they open in a folder window may take to come
SHELL = frozenset({"explorer.exe", "startmenuexperiencehost.exe", "searchhost.exe", "searchapp.exe",
                   "shellexperiencehost.exe"})
FOLDER_WINDOWS = frozenset({"CabinetWClass", "ExploreWClass"})
EVENT_OBJECT_FOCUS, OBJID_CLIENT = 0x8005, -4
WINEVENTPROC = ctypes.WINFUNCTYPE(None, wt.HANDLE, wt.DWORD, wt.HWND, wt.LONG, wt.LONG, wt.DWORD, wt.DWORD)

user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.PostMessageW.restype = wt.BOOL
_sending.SendMessageTimeoutW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, ctypes.c_void_p, wt.UINT, wt.UINT,
                                         ctypes.POINTER(ctypes.c_size_t)]
_sending.SendNotifyMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.ScreenToClient.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
user32.ChildWindowFromPointEx.argtypes = [wt.HWND, wt.POINT, wt.UINT]
user32.ChildWindowFromPointEx.restype = wt.HWND
user32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
user32.GetAncestor.restype = wt.HWND
user32.GetForegroundWindow.restype = wt.HWND
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.BringWindowToTop.argtypes = [wt.HWND]
user32.SetActiveWindow.argtypes = [wt.HWND]
user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, *[ctypes.c_int] * 4,
                                   wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
user32.CreateWindowExW.restype = wt.HWND
user32.DestroyWindow.argtypes = [wt.HWND]
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
user32.RealGetWindowClassW.argtypes = [wt.HWND, wt.LPWSTR, wt.UINT]
user32.FindWindowExW.argtypes = [wt.HWND, wt.HWND, wt.LPCWSTR, wt.LPCWSTR]
user32.FindWindowExW.restype = wt.HWND
user32.SetWinEventHook.argtypes = [wt.DWORD, wt.DWORD, wt.HMODULE, WINEVENTPROC, wt.DWORD, wt.DWORD, wt.DWORD]
user32.SetWinEventHook.restype = wt.HANDLE

# Window classes whose input does not come through posted mouse messages (UWP/XAML core windows).
NO_POSTED_MOUSE = frozenset({"Windows.UI.Core.CoreWindow", "ApplicationFrameInputSinkWindow"})
WEB_PAGE = "Chrome_RenderWidgetHostHWND"
CHROMIUM = frozenset({WEB_PAGE, "Chrome_WidgetWin_1", "Intermediate D3D Window"})
# Windows that follow the real mouse during a drag, so posted button messages cannot drag in them: the
# common list and tree views and Explorer's item view start drags with DragDetect or OLE drag and drop,
# and Tk polls the real cursor every 250 ms while it thinks a button is held (measured: a posted drag
# in a Tk canvas dropped its item at the person's cursor).
NO_POSTED_DRAG = frozenset({"SysListView32", "SysTreeView32", "DirectUIHWND", "TkChild", "TkTopLevel"})
VK_LBUTTON = 0x01
EDIT_CLASSES = ("edit", "richedit")


class BackgroundUnsupported(RuntimeError):
    """This method cannot reach that window; the caller should try the next rung."""
    code = "background_unsupported"


class NoAnswer(RuntimeError):
    """Something reached the app and no answer says what became of it; nothing may send it again."""
    code = "no_answer"


class Unavailable(RuntimeError):
    """A person could not do it there now either, so it was not done, and no other method may get past that."""
    code = "unavailable"


def _ask(hwnd: int, msg: int, wparam: int = 0, data=None, timeout_s: float | None = None) -> int:
    """Send a message and wait for the answer. Returns 0 or the Windows error."""
    timeout_s = ANSWER_S if timeout_s is None else timeout_s
    ctypes.set_last_error(0)
    if _sending.SendMessageTimeoutW(hwnd, msg, wparam, data, SMTO_NORMAL, int(timeout_s * 1000),
                                    ctypes.byref(ctypes.c_size_t())):
        return 0
    return ctypes.get_last_error() or ERROR_TIMEOUT


def dialog_code(hwnd: int, busy: int = 0) -> int:
    """Which keys a control wants for itself, as it tells its dialog (DLGC_...); busy if it doesn't answer in time."""
    code = ctypes.c_size_t()
    if not _sending.SendMessageTimeoutW(hwnd, WM_GETDLGCODE, 0, None, SMTO_NORMAL, 500, ctypes.byref(code)):
        return busy
    return code.value


GREYED_OUT = "it is disabled, which apps show greyed out"


def require_open(hwnd: int) -> None:
    """Unavailable if a person's mouse and keys don't get through to a window or control now."""
    closed = w.closed_to_input(hwnd)
    if closed and closed == root_of(closed):
        raise Unavailable("its window takes no mouse and no keys now, as while a dialog of the app waits for an "
                          "answer. Look for that and answer that first")
    if closed:
        raise Unavailable(GREYED_OUT)


def text_in(hwnd: int, limit: int = 2000) -> str:
    """The first characters of a control's text, asked from the control: windows.title gives none of an edit field in
    another program."""
    buf = ctypes.create_unicode_buffer(limit)
    if err := _ask(hwnd, WM_GETTEXT, limit, ctypes.cast(buf, ctypes.c_void_p), timeout_s=1.0):
        raise NoAnswer(f"window {hwnd:#x} did not give its text (error {err})")
    return buf.value


def answers(top: int, timeout_s: float | None = None) -> bool:
    """Whether the thread behind a top-level window takes messages now, and for a UWP app the one behind its
    content too. A window that is gone, or that takes none from us, is not waited for."""
    hwnds = [top, input_window(top)] if w.class_name(top) == "ApplicationFrameWindow" else [top]
    return all(_ask(h, WM_NULL, timeout_s=timeout_s) != ERROR_TIMEOUT for h in hwnds)


def root_of(hwnd: int) -> int:
    return user32.GetAncestor(hwnd, GA_ROOT) or 0


def thread_of(hwnd: int) -> int:
    return user32.GetWindowThreadProcessId(hwnd, None)


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("flags", wt.DWORD), ("hwndActive", wt.HWND), ("hwndFocus", wt.HWND),
                ("hwndCapture", wt.HWND), ("hwndMenuOwner", wt.HWND), ("hwndMoveSize", wt.HWND),
                ("hwndCaret", wt.HWND), ("rcCaret", wt.RECT)]


def _gui(hwnd: int) -> GUITHREADINFO:
    """What Windows says about the thread of a window: which of its windows is active, has the focus or shows a menu.
    Threads whose windows lie in each other share all of that, and which keys are down. Empty if the window is gone."""
    info = GUITHREADINFO(cbSize=ctypes.sizeof(GUITHREADINFO))
    if thread := thread_of(hwnd):  # 0 would stand for the one in front
        user32.GetGUIThreadInfo(thread, ctypes.byref(info))
    return info


def thread_focus(top_hwnd: int) -> int:
    """The window that has keyboard focus inside top_hwnd's own thread (kept even in the background)."""
    return _gui(top_hwnd).hwndFocus or 0


def _beside(hwnd: int) -> bool:
    """Whether the window in front is another one of the same app thread. Somebody who works there would get the keys
    that an agent holds down, and lose the focus that it moves."""
    front = user32.GetForegroundWindow() or 0
    return bool(front) and root_of(front) != root_of(hwnd) and _gui(hwnd).hwndActive == front


_had_focus: list[int] = []  # windows of any app that got the focus, the last one last
_had_lock = threading.Lock()
HAD_FOCUS = 500  # so many of them are remembered
_follower: threading.Thread | None = None
_follow_lock = threading.Lock()


def follow_focus() -> None:
    """From now on note which window gets the focus in any app, for as long as this process runs: the person moves it
    too, also while no agent acts."""
    global _follower
    with _follow_lock:
        if _follower is None or not _follower.is_alive():
            ready = threading.Event()
            _follower = threading.Thread(target=_follow, args=(ready,), name="focus-watch", daemon=True)
            _follower.start()
            ready.wait(2.0)


def _follow(ready: threading.Event) -> None:
    @WINEVENTPROC
    def got_it(_hook, _event, hwnd, part, child, _thread, _ms):
        try:
            if part == OBJID_CLIENT and not child:  # the window itself, not an item of a list or menu
                note_focus(hwnd)
        except Exception:
            log.exception("the watch for the focus failed")

    dll, msg = user32, wt.MSG()
    hook = dll.SetWinEventHook(EVENT_OBJECT_FOCUS, EVENT_OBJECT_FOCUS, None, got_it, 0, 0, 0)
    ready.set()
    while hook and dll.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        dll.DispatchMessageW(ctypes.byref(msg))


def note_focus(hwnd: int) -> None:
    """Remember a window that got the focus. When the person's window is in front the app has no focus any more, but the
    next keys that an agent sends there are for that window."""
    if thread_focus(hwnd) in (0, hwnd):
        _remember(hwnd)


def _remember(hwnd: int) -> None:
    with _had_lock:
        _had_focus[:] = [*(h for h in _had_focus if h != hwnd), hwnd][-HAD_FOCUS:]


def _takes_the_keys(clicked: int) -> None:
    """A click takes the keys along to the window of the app that it is in, where the control gets them that had them
    last. Some toolkits don't show that (Qt). When the click gives another control the focus, that is noted after this.
    One in a palette that is never activated takes nothing along."""
    top = root_of(clicked) or clicked
    if not user32.GetWindowLongW(top, GWL_EXSTYLE) & WS_EX_NOACTIVATE:
        _remember(next((h for h in reversed(list(_had_focus)) if root_of(h) == top and user32.IsWindowVisible(h)), top))


def focus_of(top: int) -> int:
    """The window that has the focus in the thread of a top-level window or, while none has it, the one in top or in a
    dialog of it that got it last and is still shown. 0 if that isn't known, or it can't get keys now."""
    if focus := thread_focus(top):
        return focus
    for last in reversed(list(_had_focus)):
        home = root_of(last)
        if home and (home == top or w.is_owned_by(home, top)) and user32.IsWindowVisible(last):
            return 0 if w.closed_to_input(last) else last
    return 0


def letters_to(control: int) -> int:
    """The window that gets the letters for a control: one inside it that has the focus, such as the field of a combo
    box, or the control itself."""
    focus = focus_of(root_of(control) or control)
    return focus if focus and user32.IsChild(control, focus) else control


GUI_INMENUMODE, GUI_SYSTEMMENUMODE, GUI_POPUPMENUMODE = 0x4, 0x8, 0x10


def in_menu_mode(top_hwnd: int) -> bool:
    """A Win32 menu (menu bar, popup or system menu) is open in top_hwnd's thread."""
    return bool(_gui(top_hwnd).flags & (GUI_INMENUMODE | GUI_SYSTEMMENUMODE | GUI_POPUPMENUMODE))


def open_menus(top_hwnd: int) -> list[int]:
    """The windows of the Win32 menus that are open in top_hwnd's thread. The first one has no owner."""
    out, h = [], 0
    while in_menu_mode(top_hwnd) and (h := user32.FindWindowExW(None, h, "#32768", None) or 0):
        if user32.IsWindowVisible(h) and thread_of(h) == thread_of(top_hwnd):
            out.append(h)
    return out


def _first_child(top: int, cls: str) -> int:
    found = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(h, _):
        if w.class_name(h) == cls and user32.IsWindowVisible(h):
            found.append(h)
            return False
        return True

    user32.EnumChildWindows(top, cb, 0)
    return found[0] if found else 0


# Windows whose keys go to one inside them, whatever has the focus.
HOSTS = ("ApplicationFrameWindow", "Chrome_WidgetWin_1")


def input_window(top: int) -> int:
    """Where keyboard messages for a top-level window should go, even while it is in the background.

    UWP apps take input in their CoreWindow (hosted by ApplicationFrameWindow, in another process);
    Chromium/Electron apps in their render widget; everything else in its thread's focus window.
    """
    cls = w.class_name(top)
    if cls == "ApplicationFrameWindow":
        return _first_child(top, "Windows.UI.Core.CoreWindow") or top
    if cls == "Chrome_WidgetWin_1":
        focus = thread_focus(top)
        if focus and w.class_name(focus) == "Chrome_RenderWidgetHostHWND":
            return focus
        return _first_child(top, "Chrome_RenderWidgetHostHWND") or top
    focus = focus_of(top)
    if focus and focus != top:
        return focus
    # A background window's thread may report the top-level itself as focused (seen on Win11 Notepad);
    # keys sent there go nowhere, so use the window's edit control when it has exactly one visible.
    edits = _visible_edit_children(top)
    return edits[0] if len(edits) == 1 and not w.closed_to_input(edits[0]) else (focus or top)


def _visible_edit_children(top: int) -> list[int]:
    found = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(h, _):
        if user32.IsWindowVisible(h) and is_edit_class(h):
            found.append(h)
        return True

    user32.EnumChildWindows(top, cb, 0)
    return found


def is_edit_class(hwnd: int) -> bool:
    return w.class_name(hwnd).lower().startswith(EDIT_CLASSES)


def is_wpf(hwnd: int) -> bool:
    return w.class_name(hwnd).startswith("HwndWrapper[")


def is_button_class(hwnd: int) -> bool:
    """Whether a window is a button, check box or the like by the name of its class, in any toolkit."""
    cls = w.class_name(hwnd).lower()
    return "button" in cls or "btn" in cls


def is_button(hwnd: int) -> bool:
    """A classic button, or one that a toolkit such as WinForms or Delphi has built its own on. With visual styles
    Windows no longer tells what such a one is built on, but the button does, unless its app is busy."""
    kind = ctypes.create_unicode_buffer(32)
    user32.RealGetWindowClassW(hwnd, kind, 32)
    return kind.value == "Button" or is_button_class(hwnd) and bool(dialog_code(hwnd, DLGC_BUTTON) & DLGC_BUTTON)


def is_group_box(hwnd: int) -> bool:
    """The frame around controls in a classic dialog, which is a kind of button to Windows."""
    return w.class_name(hwnd) == "Button" and user32.GetWindowLongW(hwnd, GWL_STYLE) & BS_TYPE == BS_GROUPBOX


def is_password_edit(hwnd: int) -> bool:
    """Also one that a toolkit such as WinForms or Delphi has built on that of Windows."""
    return "edit" in w.class_name(hwnd).lower() and bool(user32.GetWindowLongW(hwnd, GWL_STYLE) & ES_PASSWORD)


def deepest_child_at(top: int, x: int, y: int) -> int:
    """The innermost child of `top` that gets a mouse click at a screen point, even when `top` is covered. That is
    none that is disabled: the click goes to the window behind it."""
    h = top
    for _ in range(32):
        if not (c := _child_at(h, x, y)):
            return h
        h = c
    return h


def _child_at(parent: int, x: int, y: int) -> int:
    """The child of a window that gets a click at a screen point, or 0. A group box gets none itself. In classic dialogs
    it lies over the controls that it frames, which are not its children there. A transparent child counts only if it
    has one of its own at that point, as the frame around a web page in WinForms does."""
    if w.unseen(parent):  # the mouse goes through it, and Windows tells of no child in it then
        first = w.user32.GetWindow(parent, GW_CHILD)
        c = _first_there(first, x, y) or _first_there(first, x, y, clear=True)
    else:
        pt = wt.POINT(x, y)
        user32.ScreenToClient(parent, ctypes.byref(pt))
        c = user32.ChildWindowFromPointEx(parent, pt, CWP_SKIPINVISIBLE | CWP_SKIPDISABLED | CWP_SKIPTRANSPARENT)
        if c in (None, 0, parent):
            c = user32.ChildWindowFromPointEx(parent, pt, CWP_SKIPINVISIBLE | CWP_SKIPDISABLED)
    if c and c != parent and user32.GetWindowLongW(c, GWL_EXSTYLE) & WS_EX_TRANSPARENT and not _child_at(c, x, y):
        return 0
    while c and c != parent and is_group_box(c) and not _child_at(c, x, y):
        c = _first_there(w.user32.GetWindow(c, GW_HWNDNEXT), x, y)
    return 0 if c == parent else c or 0


def _first_there(c: int, x: int, y: int, clear: bool = False) -> int:
    """This child or the next one after it that gets a click at a screen point, or 0. clear: also a transparent one."""
    while c and not (user32.IsWindowVisible(c) and user32.IsWindowEnabled(c) and w.window_rect(c).contains(x, y)
                     and (clear or not user32.GetWindowLongW(c, GWL_EXSTYLE) & WS_EX_TRANSPARENT)):
        c = w.user32.GetWindow(c, GW_HWNDNEXT)
    return c or 0


def in_client(hwnd: int, x: int, y: int) -> bool:
    """Whether a screen point lies in the part of a window that the app draws, not in its title bar or frame."""
    pt, r = wt.POINT(x, y), wt.RECT()
    return bool(user32.ScreenToClient(hwnd, ctypes.byref(pt)) and user32.GetClientRect(hwnd, ctypes.byref(r))
                and 0 <= pt.x < r.right and 0 <= pt.y < r.bottom)


def _client_lparam(hwnd: int, x: int, y: int) -> int:
    pt = wt.POINT(x, y)
    user32.ScreenToClient(hwnd, ctypes.byref(pt))
    return ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)


def _post(hwnd: int, msg: int, wparam: int, lparam: int, begun: bool = False) -> None:
    """begun: part of the action was posted before this."""
    if not user32.PostMessageW(hwnd, msg, wparam, lparam):
        why = f"PostMessage to {hwnd:#x} failed (window gone or blocked)"
        raise NoAnswer(f"{why} after part of it was sent") if begun else BackgroundUnsupported(why)


def post_click(top: int, x: int, y: int, button: str = "left", count: int = 1) -> int:
    """Post a click to whatever child of `top` sits under (x, y). Returns the child that got it."""
    target = deepest_child_at(top, x, y)
    if w.class_name(target) in NO_POSTED_MOUSE:
        raise BackgroundUnsupported(f"{w.class_name(target)} ignores posted mouse input")
    lp = _client_lparam(target, x, y)
    down, up, mk = (WM_RBUTTONDOWN, WM_RBUTTONUP, MK_RBUTTON) if button == "right" else \
        (WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON)
    with without_their_keys(target):
        _post(target, WM_MOUSEMOVE, 0, lp)
        _takes_the_keys(target)
        _post(target, down, mk, lp)
        _post(target, up, 0, lp, begun=True)
        if count == 2 and button == "left":
            _post(target, WM_LBUTTONDBLCLK, MK_LBUTTON, lp, begun=True)
            _post(target, WM_LBUTTONUP, 0, lp, begun=True)
    return target


def post_drag(top: int, x0: int, y0: int, x1: int, y1: int, abort: Callable[[], object] | None = None,
              steps: int = 12, step_s: float = 0.015, hold_s: float = 0.15) -> int:
    """Drag from (x0, y0) to (x1, y1) inside `top` with posted messages. Returns the window that got them.

    All of it goes to the child under the start point, with points relative to that child, as it would
    while the child holds the mouse capture during a real drag. Many apps (Tk among them) read the left
    button from their thread's key state rather than from the message, so it is set down in that
    thread's state while the press and the moves are taken, and up again before the release is posted;
    a release taken while the state still says down would never be seen. If abort raises on the way, or
    the person goes to another window of the app, the button is let go at the start point, so nothing is
    dropped midway."""
    from overshoulder.driver.input import drag_path
    target = deepest_child_at(top, x0, y0)
    cls = w.class_name(target)
    if cls in NO_POSTED_MOUSE or cls in NO_POSTED_DRAG:
        raise BackgroundUnsupported(f"{cls} follows the real mouse during a drag; posted messages cannot drag in it")
    held = {k: k == VK_LBUTTON for k in HELD}
    with _keys_down(target, [VK_LBUTTON]):
        reached = False
        try:
            _post(target, WM_MOUSEMOVE, 0, _client_lparam(target, x0, y0))
            _takes_the_keys(target)
            _post(target, WM_LBUTTONDOWN, MK_LBUTTON, _client_lparam(target, x0, y0))
            time.sleep(step_s)
            for x, y in drag_path(x0, y0, x1, y1, steps):
                if abort:
                    abort()
                if _beside(target):
                    raise NoAnswer("the person went to another window of the app, so it was let go where it started")
                _set_keys(held)  # the person may have used their mouse or keys since
                _post(target, WM_MOUSEMOVE, MK_LBUTTON, _client_lparam(target, x, y), begun=True)
                time.sleep(step_s)
            time.sleep(hold_s)  # the app takes the last moves, and a drop target sees the hover, before the release
            if abort:
                abort()
            reached = True
        finally:
            ex, ey = (x1, y1) if reached else (x0, y0)
            if not reached:  # some apps leave the thing where the last move was
                user32.PostMessageW(target, WM_MOUSEMOVE, MK_LBUTTON, _client_lparam(target, x0, y0))
                time.sleep(step_s)
            _set_keys(dict.fromkeys(HELD, False))
            posted = user32.PostMessageW(target, WM_LBUTTONUP, 0, _client_lparam(target, ex, ey))
            time.sleep(0.2)  # let the app take the release while the state still matches it
        if not posted:
            raise NoAnswer(f"the release could not be posted to {target:#x}; the drag may be held")
    return target


def is_chromium(hwnd: int) -> bool:
    return w.class_name(hwnd) in CHROMIUM


def shows_pages(hwnd: int) -> bool:
    """Whether a top-level window is a browser's, or one that shows a web page in the same way."""
    return is_chromium(hwnd) or bool(_first_child(hwnd, WEB_PAGE))


def post_text(hwnd: int, text: str, abort: Callable[[], object] | None = None, delay: float = 0.004) -> None:
    """Post WM_CHAR for each UTF-16 unit; a line break becomes Enter (\\r). An app that drops_keys takes a line break
    from the key only, and no letter while the person holds Ctrl down in their own window."""
    from overshoulder.driver.input import say_part_typed, utf16_units
    begun, drops = False, drops_keys(hwnd)
    for ch in text.replace("\r\n", "\n"):
        if abort is not None:
            try:
                abort()
            except Exception as e:
                if begun:
                    say_part_typed(e)
                raise
        try:
            if drops and ch == "\n":
                post_hotkey(hwnd, "enter")  # comes back when the app has taken it, for letters would overtake it
                begun = True
                continue
            with without_their_keys(hwnd) if drops else contextlib.nullcontext():
                for unit in ([0x0D] if ch == "\n" else utf16_units(ch)):
                    _post(hwnd, WM_CHAR, unit, 1, begun)
                    begun = True
        except BackgroundUnsupported as e:
            if begun:
                raise NoAnswer(f"{e}. Part of the text was typed before that") from e
            raise
        if delay:
            time.sleep(delay)


def _send_text(hwnd: int, msg: int, wparam: int, text: str) -> None:
    if user32.GetWindowLongW(hwnd, GWL_STYLE) & ES_READONLY:
        raise Unavailable("the field can only be read")
    err = _ask(hwnd, msg, wparam, ctypes.cast(ctypes.create_unicode_buffer(text), ctypes.c_void_p))
    if err == ERROR_TIMEOUT:
        raise NoAnswer(f"the app has not answered for {ANSWER_S:g} s")  # it may still take the text
    if err:
        raise BackgroundUnsupported(f"window {hwnd:#x} takes no message (error {err})")


def replace_selection(hwnd: int, text: str) -> None:
    """EM_REPLACESEL: insert at the caret of a Win32 edit / rich edit, as one undoable change."""
    if not is_edit_class(hwnd):
        raise BackgroundUnsupported(f"{w.class_name(hwnd)} is not an edit control")
    _send_text(hwnd, EM_REPLACESEL, 1, text)


def set_text(hwnd: int, text: str) -> None:
    if not is_edit_class(hwnd):
        raise BackgroundUnsupported(f"{w.class_name(hwnd)} is not an edit control")
    _send_text(hwnd, WM_SETTEXT, 0, text)


def in_app(hwnd: int, call: Callable[[], object], wait_s: float) -> bool:
    """Make a call that comes back when the app has done all that follows from it. False if the app takes messages again
    and the call has not come back within wait_s: it waits for something then, such as the answer to a dialog.
    NoAnswer if the app is busy for longer than ANSWER_S."""
    failed: list[Exception] = []

    def run() -> None:
        try:
            call()
        except Exception as e:
            failed.append(e)

    caller, deadline = threading.Thread(target=run, name="in-app", daemon=True), clock() + ANSWER_S
    caller.start()
    caller.join(wait_s)
    while caller.is_alive():
        waits = answers(hwnd, 0.25)
        caller.join(0.25)
        if caller.is_alive() and waits:
            return False
        if caller.is_alive() and clock() > deadline:
            raise NoAnswer(f"the app has not answered for {ANSWER_S:g} s")
    if failed:
        raise failed[0]
    return True


def give_focus(hwnd: int, kind: str = "", to_press: bool = False) -> bool:
    """Give a control the focus inside its app, as a click on it does. The app stays where it is. False if that can't
    be: the window is minimized, or the person is in another one of the app, which would lose the focus. What has it may
    check its text as it goes, so it may keep the focus, or open a dialog that has to be answered first: Unavailable.
    kind: its control type. A radio button presses itself when it gets the focus, but not from a click: one that
    Windows draws can be told so, and one of .NET looks whether the mouse button is down. to_press: it is only to be
    pressed, for which it need not keep the focus."""
    top = root_of(hwnd)
    if user32.IsIconic(top) or _beside(hwnd):
        return False

    def there() -> bool:
        focus = thread_focus(hwnd)
        return focus == hwnd or bool(focus) and bool(user32.IsChild(hwnd, focus))

    if there():
        return True
    button, had_it, has_it = is_button(hwnd), focus_of(top), False

    def move() -> None:
        nonlocal has_it
        if button:
            _sending.SendNotifyMessageW(hwnd, BM_SETDONTCLICK, 1, 0)
        try:
            with _keys_down(hwnd, [VK_LBUTTON] if button else []):
                user32.SetFocus(hwnd)  # comes back when the app has done all it does then
                now = thread_focus(hwnd)
                # None has it if the app came in front with that, and the person's window is back there already.
                has_it = there() or not now or to_press and had_it not in (0, top, now)
        finally:
            if button:
                _sending.SendNotifyMessageW(hwnd, BM_SETDONTCLICK, 0, 0)

    try:
        moved = in_app(hwnd, move, 1)
    except NoAnswer:
        moved = False
    if not moved:
        with contextlib.suppress(BackgroundUnsupported), _joined(hwnd):
            _let_go(hwnd)  # no mouse button is down any more, now that the person may use the dialog
        if kind == "RadioButton":
            raise NoAnswer("the app seems to have opened a dialog about the control that had the focus, and may choose "
                           "this one as soon as that is answered")
        raise Unavailable("the control that has the focus does not let go of it, as when the app opens a dialog about "
                          "its text. Look for that first")
    if not has_it:
        raise Unavailable("the control that has the focus keeps it, as when its text is not accepted. Look at that "
                          "first; a click by x/y leaves the rest to the app")
    return True


def drops_keys(hwnd: int) -> bool:
    """Whether an app drops the letters that are sent to it while none of its windows is the active one, and takes a
    line break from the key only. Web pages do, also in a window of another kind (WebView2), and WPF."""
    return is_chromium(hwnd) or is_wpf(hwnd) or bool(_first_child(root_of(hwnd) or hwnd, WEB_PAGE))


def has_own_focus(top: int) -> bool:
    """Whether a top-level window is the active one of its app, with the focus in it."""
    gui = _gui(top)
    return gui.hwndActive == top and bool(gui.hwndFocus) and root_of(gui.hwndFocus) == top


def own_focus(hwnd: int, wanted: Callable[[], bool] = lambda: True) -> bool:
    """Make a window the active one of its app, as a click into it does, while the person's window stays in front: every
    app has a focus of its own. It stays active until leave_focus, because a list that opens while somebody types
    closes when its window isn't active any more. False if that can't be: the window is minimized, or the person is in
    another one of the app, which would lose the focus. wanted: whether an agent still needs it. A busy app may do all
    this only when nobody waits for it any more."""
    top = root_of(hwnd) or hwnd

    def take() -> None:
        with _joined(top):
            if wanted():
                user32.SetActiveWindow(top)
                if not has_own_focus(top):
                    user32.SetFocus(top)
        if not wanted():
            _no_focus(top)

    if has_own_focus(top):
        return True
    if user32.IsIconic(top) or _beside(top):
        return False
    in_app(top, take, 1)
    return has_own_focus(top)


def leave_focus(hwnd: int, wanted: Callable[[], bool] = lambda: False) -> None:
    """End own_focus: the app has no active window any more, unless the person is in it by now or, wanted, the next
    agent needs it. Windows may bring the app in front with that, if this process may change what is there."""
    if user32.IsWindow(hwnd) and _gui(hwnd).hwndActive == hwnd and not wanted():
        with contextlib.suppress(BackgroundUnsupported, NoAnswer), ForegroundGuard(hwnd, None):
            in_app(hwnd, lambda: _no_focus(hwnd, wanted), 1)


# The last windows that _no_focus made active for a moment. A guard may have seen one just before it was gone.
_nowhere: collections.deque[int] = collections.deque(maxlen=8)


def _no_focus(hwnd: int, wanted: Callable[[], bool] = lambda: False) -> None:
    nowhere = user32.CreateWindowExW(WS_EX_TOOLWINDOW, "Static", None, WS_POPUP, 0, 0, 1, 1, None, None, None, None)
    _nowhere.append(nowhere)
    try:
        with _joined(hwnd):
            if not wanted() and _gui(hwnd).hwndActive == hwnd != (user32.GetForegroundWindow() or 0):
                user32.SetActiveWindow(nowhere)  # it is never shown; there is no other way to say "none"
    finally:
        user32.DestroyWindow(nowhere)


def click_button(hwnd: int) -> None:
    """BM_CLICK, without waiting for its end: a button that opens a dialog ends only when that is closed. The app
    has taken the click once it answers the next message (answers)."""
    if not is_button(hwnd):
        raise BackgroundUnsupported("not a Win32 button")
    with without_their_keys(hwnd):
        if not _sending.SendNotifyMessageW(hwnd, BM_CLICK, 0, 0):
            raise BackgroundUnsupported(f"the button takes no message (error {ctypes.get_last_error()})")


_MOD_VKS = {VK_SHIFT, VK_CONTROL, VK_MENU, 0x5B, 0x5C}


def _is_held(key: int) -> bool:
    """Whether somebody holds a key or a button of the mouse down now, whatever window it is for."""
    if key in (0x01, 0x02) and user32.GetSystemMetrics(SM_SWAPBUTTON):
        key = 3 - key  # Windows tells which button that is on the mouse, apps mean what it stands for
    return bool(user32.GetAsyncKeyState(key) & 0x8000)


def _set_keys(down: dict[int, bool]) -> None:
    """Change keys in the key state of this thread and the one that it has joined."""
    for key in down:
        # What the person has pressed in their own window since shows in this state only when somebody asks for a key.
        # Without that the app would ask first, and see their keys in place of these.
        user32.GetKeyState(key)
    state = (ctypes.c_ubyte * 256)()
    user32.GetKeyboardState(state)
    for key, is_down in down.items():
        state[key] = 0x80 if is_down else 0
    user32.SetKeyboardState(state)


@contextlib.contextmanager
def _joined(hwnd: int):
    """Share the key state and the focus with the app thread of a window."""
    me, them = kernel32.GetCurrentThreadId(), thread_of(hwnd)
    _ensure_queue()
    if not user32.AttachThreadInput(me, them, True):
        raise BackgroundUnsupported("could not share the target thread's key state")
    try:
        yield
    finally:
        user32.AttachThreadInput(me, them, False)


def _let_go(hwnd: int, *keys: int) -> None:
    """No key is down any more in the key state of an app that we have joined, except those that somebody holds down in
    the app itself."""
    front = user32.GetForegroundWindow() or 0
    theirs = bool(front) and _gui(hwnd).hwndActive == front
    _set_keys({k: theirs and _is_held(k) for k in {*HELD, *keys}})


@contextlib.contextmanager
def _keys_down(hwnd: int, keys: list[int]):
    """Have these keys down in the key state that the app of a window sees, until the end, and none of those that the
    person holds down for their own window just then."""
    if _beside(hwnd):
        raise BackgroundUnsupported("the person is in another window of this app, which would get the same keys")
    with _joined(hwnd):
        _set_keys({k: k in keys for k in {*HELD, *keys}})
        try:
            yield
        finally:
            _let_go(hwnd, *keys)


@contextlib.contextmanager
def without_their_keys(hwnd: int):
    """For a click or a letter that is sent to an app: it would take it for one with the Ctrl, say, that the person
    holds down for their own window just then. Nothing hides that from another window of the same app, so give them a
    moment there."""
    def held() -> bool:
        return any(map(_is_held, HELD))

    until = clock() + 1
    while held() and _beside(hwnd) and clock() < until:
        time.sleep(0.01)
    if not held():
        yield
        return
    with _keys_down(hwnd, []):
        yield
        time.sleep(0.06)  # let the app take it before it can see their keys again


def _until_taken(hwnd: int) -> None:
    """Wait until the app has taken the keys it was just sent, for it looks only then which others are down with them.
    While it is busy it takes none."""
    began = clock()
    ready = began + 0.25
    while clock() < ready and not _beside(hwnd):
        if _ask(hwnd, WM_NULL, timeout_s=0.1) == ERROR_TIMEOUT:
            ready = clock() + 0.25
        if clock() - began > ANSWER_S:
            raise NoAnswer(f"the app has not answered for {ANSWER_S:g} s, and may take a letter without its Ctrl")
        time.sleep(0.01)


def post_hotkey(hwnd: int, combo: str) -> None:
    """Press a combo like "ctrl+s" in the target's thread only.

    Apps read Ctrl/Shift/Alt from their thread's key state, which posted modifier messages do not set.
    So this attaches to the target thread, sets those keys in its state, posts the key, then puts the
    state back. The thread of the window in front is attached only if that is the target's own window, so
    the keyboard of a person who works in another one is unaffected.
    """
    from overshoulder.driver.input import vk_for
    vks = [vk_for(p) for p in combo.split("+") if p.strip()]
    mods = [v for v in vks if v in _MOD_VKS]
    keys = [v for v in vks if v not in _MOD_VKS]
    if not keys:
        raise ValueError(f"hotkey {combo!r} has no key besides modifiers")
    alt = VK_MENU in mods
    with _keys_down(hwnd, [*mods, *(LEFT[v] for v in mods if v in LEFT)]):  # WPF asks for the left ones
        for i, k in enumerate(keys):
            _post(hwnd, WM_SYSKEYDOWN if alt else WM_KEYDOWN, k, 1 | (0x20000000 if alt else 0), begun=i > 0)
            _post(hwnd, WM_SYSKEYUP if alt else WM_KEYUP, k, 0xC0000001 | (0x20000000 if alt else 0), begun=True)
        _until_taken(hwnd)


# -- keeping the person's foreground --------------------------------------------------------------

def cursor_pos() -> tuple[int, int]:
    p = wt.POINT()
    user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


class _MSG(ctypes.Structure):
    _fields_ = [("hwnd", wt.HWND), ("message", wt.UINT), ("wParam", wt.WPARAM), ("lParam", wt.LPARAM),
                ("time", wt.DWORD), ("pt", wt.POINT)]


def _ensure_queue() -> None:
    """A thread gets its message queue, which hotkeys and AttachThreadInput need, when it first looks."""
    user32.PeekMessageW(ctypes.byref(_MSG()), None, 0, 0, 0)


_front_lock = threading.Lock()


def _take_turn() -> bool:
    """Windows lets the process that got the last input say which window is in front. So press a key that no
    keyboard has, registered as our own hotkey. Joining the input of the window in front would do as well, but
    then the person's keys wait, and get lost, for as long as that app is busy."""
    _ensure_queue()
    ids = [HOTKEY_ID + mods for mods in range(16)  # whatever the person holds down meanwhile
           if user32.RegisterHotKey(None, HOTKEY_ID + mods, mods, VK_UNASSIGNED)]
    try:
        inp.send([inp._key(VK_UNASSIGNED), inp._key(VK_UNASSIGNED, flags=inp.KEYEVENTF_KEYUP)])
        end = clock() + 0.1
        while clock() < end:
            if user32.PeekMessageW(ctypes.byref(_MSG()), None, WM_HOTKEY, WM_HOTKEY, PM_REMOVE):
                return True
            time.sleep(0.001)
        return False
    except inp.InputError:
        return False
    finally:
        for i in ids:
            user32.UnregisterHotKey(None, i)


def comes_front(hwnd: int, timeout_s: float) -> bool:
    end = clock() + timeout_s
    while user32.GetForegroundWindow() != hwnd:  # no window at all until its app has noticed
        if clock() >= end:
            return False
        time.sleep(0.001)
    return True


def set_foreground(hwnd: int) -> bool:
    """Put a window in front, whatever the app that is there now is doing. One that is still on its way there can
    undo it and leave no window in front at all, so one try is not enough."""
    end = clock() + FRONT_S
    if user32.GetForegroundWindow() == hwnd:
        return True
    if not wait_answering(lambda: _front_lock.acquire(blocking=False)):
        return user32.GetForegroundWindow() == hwnd
    try:
        while user32.GetForegroundWindow() != hwnd:
            if _take_turn():
                user32.SetForegroundWindow(hwnd)
                if comes_front(hwnd, 0.02):
                    return True
                if not answers(hwnd, timeout_s=0.02):
                    return False  # its app is busy: the keyboard is its own already, and it shows that later
            if clock() >= end:
                fg = user32.GetForegroundWindow()
                return bool(fg) and _ask(fg, WM_NULL, timeout_s=0.05) == 0 and _join_and_set(hwnd, fg)
        return True
    finally:
        _front_lock.release()


def _join_and_set(hwnd: int, fg: int) -> bool:
    """The way without a hotkey: share the input state of the window in front, which must be answering."""
    fg_tid = thread_of(fg) if fg else 0
    # Attach the thread that owns hwnd first. Attaching an unrelated thread (ours) instead leaves the
    # previous owner unable to take posted keyboard input afterwards (measured on VS Code).
    for mine in (thread_of(hwnd), kernel32.GetCurrentThreadId()):
        attached = bool(fg_tid) and mine != fg_tid and bool(user32.AttachThreadInput(mine, fg_tid, True))
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(mine, fg_tid, False)
        if user32.GetForegroundWindow() == hwnd:
            return True
    return False


def is_shell(hwnd: int) -> bool:
    """A window the person changes windows with: the taskbar, Start, Alt+Tab, a notification. The folder
    windows of the same program are not."""
    return w.program_of(w.pid_of(hwnd)).lower() in SHELL and w.class_name(hwnd) not in FOLDER_WINDOWS


def persons_window() -> int:
    """The window the person works in: the one in front, unless an app has just come there by itself and theirs is on
    its way back."""
    guard = ForegroundGuard._last
    if guard is not None and guard.theirs and clock() < guard._until:
        return guard.theirs
    return user32.GetForegroundWindow() or 0


def in_use(hwnd: int) -> bool:
    """The window is still there to go back to: not closed, hidden, minimized or left on another desktop."""
    return bool(hwnd) and w.is_shown(hwnd) and not user32.IsIconic(hwnd) and not w.is_cloaked(hwnd)


_jumped: set[int] = set()  # the processes of apps that came in front by themselves while on another desktop


def jumped(hwnd: int) -> bool:
    """Whether the app of a window has come in front by itself while it was on another desktop. Windows switches the
    person's screen there some 20 ms later (measured), if their window is not back by then."""
    return w.app_pid(hwnd) in _jumped


@dataclass
class GuardResult:
    stolen: bool = False  # the app came in front by itself, or another program while they typed
    restored: bool = False  # and the person's window is back there


class ForegroundGuard:
    """Keeps the person's window in front while an action works on another one.

    An app may come in front for what it was sent, also a moment after the action has returned, so the guard
    goes on for GUARD_S after it. The person's window is put back at once if they are using the PC, and before
    the next key they press is delivered. If they are not, that waits until the action is done: an app that is
    taken from the front halfway may drop a click or a drag. For an app on another desktop it never waits, as their
    screen would switch there. When they went there themselves, it stays.

    A window of another program may be there because of the action, or because they opened something that took its
    time. So it goes back only while they are typing.
    """

    _last: ForegroundGuard | None = None

    def __init__(self, hwnd: int, scope, theirs: int = 0):
        """hwnd: the window the action works on, 0 if unknown. theirs: the window the person has just been given
        back, which need not be in front yet."""
        self.hwnd, self.scope = hwnd, scope
        self.result = GuardResult()
        self.theirs = self._first = theirs  # the window the person works in, now and when this began
        self._app = 0  # the process of the app; its window may close while other ones open
        self._elsewhere = False  # the app is on another desktop
        self._typed = 0.0  # when they last typed into the window they work in
        self._away = (0, False)  # a window that came while they used nothing, and whether typing was their last act
        self._until = float("inf")
        self._done = False  # the action, not the guard
        self._lock = threading.Lock()
        self._giving = 0  # the thread that is putting their window back
        self._came = hwnd if theirs else 0  # the app's window that was there instead
        self._gave_at = clock()  # when their window was put back last
        self._tries = 0
        self._blank = 0  # tries with no window in front, as while Windows asks for a password

    def __enter__(self) -> ForegroundGuard:
        # With their window on its way back from the last action, what is in front may be the app, or nothing.
        last = ForegroundGuard._last
        looking = ForegroundGuard.end()
        self.theirs = self._first = looking or self.theirs or user32.GetForegroundWindow() or 0
        try:
            self._app, self._elsewhere = w.app_pid(self.hwnd), w.is_cloaked(self.hwnd)
        except Exception:  # the action it guards has its own result
            log.exception("the guard of the person's window failed")
        self._tick = inp.last_input_tick()
        self._watch = PersonWatch(on_press=self.look, mouse=False)
        self._watch.__enter__()
        if last is not None and looking:  # they may be typing, or on the way to a window
            self._typed = last._typed
            if last._opened_with_enter():
                self._first = last._first
            self._watch.go_on_from(last._watch)
        self._thread = threading.Thread(target=self._run, name="foreground-guard", daemon=True)
        ForegroundGuard._last = self
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.look()
        self._done, self._until = True, clock() + GUARD_S

    @classmethod
    def end(cls) -> int:
        """Stop looking after the last action: another one begins, or wants its window in front. Returns the window
        the person works in if that was still being looked after, else 0."""
        guard, cls._last = cls._last, None
        if guard is None:
            return 0
        looking = clock() < guard._until
        guard.look(last=True)  # its thread ends by itself: a hook that waited for it here could hold it up
        return guard.theirs if looking and in_use(guard.theirs) else 0

    def _run(self) -> None:
        try:
            while clock() < self._until:
                self._watch.look_for_press()
                self.look(away=not self._done and not self._elsewhere and inp.person_idle_s() >= GUARD_S)
                time.sleep(0.005)
        finally:
            self._watch.__exit__(None, None, None)

    def look(self, last: bool = False, away: bool = False) -> None:
        """Put the person's window back if the app has come in front of it by itself. last: and never again. away:
        they use nothing, so only note what comes."""
        if self._giving == threading.get_ident():
            return
        mine = wait_answering(lambda: self._lock.acquire(blocking=False))
        try:
            if mine and clock() < self._until:
                now = user32.GetForegroundWindow() or 0
                if now == self.theirs:
                    self._typed, self._away, self._blank = self._watch.typed_at, (0, False), 0
                    self.result.restored = 0 < self._tries <= GUARD_TRIES
                elif away:
                    if now != self._away[0]:
                        self._away = now, self._typing()
                elif now or (self._blank < GUARD_TRIES and (self._came or self._typing())
                             and answers(self.theirs, timeout_s=0.02)):
                    self._changed(now)
        except Exception:  # the action it guards has its own result
            log.exception("the guard of the person's window failed")
        finally:
            if last:
                self._until = 0.0
            if mine:
                self._giving = 0
                self._lock.release()

    def _changed(self, now: int) -> None:
        """now: the window in front, or 0 for none. Then one is on its way there, or the last try ended half way."""
        came = now or self._came
        self._watch.look_for_press()
        if self._elsewhere and now and self._is_target(now) and w.is_cloaked(now) and not in_use(self.theirs) \
                and not self._is_target(self.theirs):
            self.theirs = user32.GetShellWindow()  # theirs has closed, and the empty desktop keeps their screen here
        if not now and self._opened_something():
            return  # what that is, is judged when it is there
        if (self._is_target(self.theirs) or not in_use(self.theirs)
                or came and (self._went_to(came) if self._is_target(came) else not self._interrupts(came))):
            self._moved_to(now)
            return
        self.result.stolen, self._came = self.result.stolen or bool(came), came
        if self._elsewhere and self._app and came and self._is_target(came):
            _jumped.add(self._app)
        self._tries += bool(now)
        self._blank += not now
        if self._tries > GUARD_TRIES:  # it keeps coming: leave it, and say so
            self.result.restored = False
            self._moved_to(now)
            return
        self._giving = threading.get_ident()
        self.result.restored = set_foreground(self.theirs)
        self._gave_at = clock()

    def _in_scope(self, hwnd: int) -> bool:
        """The agent's own window or a dialog of it. In a screen scope that is only the window acted on."""
        return hwnd == self.hwnd or (getattr(self.scope, "binding", None) is not None
                                     and self.scope.owns_window(root_of(hwnd) or hwnd))

    def _is_target(self, hwnd: int) -> bool:
        """The scope's own windows, and others of the same app unless the person works in that app too: then
        nothing tells whose a new one is. The one that ends the focus of an app is never the person's."""
        return (hwnd in _nowhere or self._in_scope(hwnd)
                or bool(self._app) and w.app_pid(hwnd) == self._app != w.app_pid(self.theirs))

    def _typing(self) -> bool:
        """The last thing they did is typing text, and not right after something that may bring another window. The
        hooks do not see every touch and pen, but Windows knows when any input came last."""
        watch, press = self._watch, self._watch.pressed
        reason = max(watch.switched_at, watch.opened_at, press.at if press else 0.0)
        return (watch.ok and watch.typed_at > reason + MARGIN_S and watch.key_tick is not None
                and not inp.person_input_after(watch.key_tick))

    def _interrupts(self, hwnd: int) -> bool:
        """This window of another program came in front of someone who is typing, and is nothing they switch with."""
        if self._away == (hwnd, False):  # it came while they waited, perhaps for it, and they type only now
            return False
        return self._typing() and not is_shell(hwnd) and w.app_pid(hwnd) != w.app_pid(self.theirs)

    def _opened_something(self) -> bool:
        """Since their window was put back they did what may bring another one, and have not typed on."""
        watch, press = self._watch, self._watch.pressed
        return max(watch.opened_at, press.at if press else 0.0) > self._gave_at and not self._typing()

    def _opened_with_enter(self) -> bool:
        """They pressed Enter where that opens things: in a folder window, or in one that came in front after this
        guard began, as a launcher does. Elsewhere Enter is a line break."""
        watch = self._watch
        if watch.entered_at <= watch.typed_at:
            return False
        within = GUARD_S if w.class_name(self.theirs) in FOLDER_WINDOWS else ENTER_S * (self.theirs != self._first)
        return clock() - watch.entered_at < within

    def _opened_in_folder(self, now: int) -> bool:
        """This window of the app is none the agent had, and they pressed something in a folder window before it: a
        document may take its time to open."""
        watch, press = self._watch, self._watch.pressed
        at = max(watch.entered_at, press.at if press and press.hwnd == self.theirs else 0.0)
        return (w.class_name(self.theirs) in FOLDER_WINDOWS and not self._in_scope(now)
                and at > watch.typed_at and clock() - at < FOLDER_S)

    def _went_to(self, now: int) -> bool:
        """The person brought this window in front: with a key, by a press on the app, or by one on something
        that opens windows, such as the taskbar or a folder. A press in the window they work in is not that,
        unless what came is no window the agent had: a link or a button there may have opened it. When they typed on
        in their own window, they did not leave it with the key or press before that."""
        watch, since = self._watch, clock() - GUARD_S
        if not watch.ok:  # nothing tells what they pressed, so anything they did counts
            return inp.last_input_tick() != self._tick
        typed_on = self._typed - MARGIN_S
        if watch.switched_at > max(since, typed_on) or self._opened_with_enter() or self._opened_in_folder(now):
            return True
        if is_shell(self.theirs) and not self._typing() and not (self._elsewhere and inp.person_idle_s() >= GUARD_S):
            return True  # they may take their time to choose; to another desktop they go with what they do just then
        press = watch.pressed
        return press is not None and press.at > typed_on and (self._is_target(press.hwnd) or press.at > since and (
            press.pid != w.pid_of(self.theirs) or press.program.lower() in SHELL or not self._in_scope(now)))

    def _moved_to(self, hwnd: int) -> None:
        self.theirs, self._came = hwnd, 0
        if not is_shell(hwnd):  # they are there, and not on the way
            self._watch.pressed, self._watch.switched_at = None, 0.0
