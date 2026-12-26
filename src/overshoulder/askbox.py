"""The question box on the desk: Yes or No, answered with the mouse and with nothing else.

It never takes the keyboard. What the person is typing when it opens goes on into their own window, and no
key answers it. Only a press and release of the mouse on the same button does; a click message that a program
posts to the window is not one, and neither is a click Overshoulder makes for an agent. The buttons wake up
WAKE_S after the box opened or moved, or after the last window that lay over a button went away, because the
box may appear under a click meant for something else. Closing the box is No.
"""

from __future__ import annotations

import bisect
import ctypes
import ctypes.wintypes as wt
import io
import logging
import re
import threading
import time

from overshoulder.driver.input import is_ours
from overshoulder.driver.person import is_theirs_again

log = logging.getLogger(__name__)

WAKE_S = 1.0
UNSEEN_S = 0.5  # the box looks ten times a second whether its buttons are covered; after a longer gap it can't know
HINT = "Answer with the mouse. Your keys go to your own window."
COVERED = "Another window lies over Yes or No. Move this box."  # shown in its place, so no longer than that
CUT = "(The question is longer than fits here. If in doubt, answer No.)"

user32 = ctypes.WinDLL("user32", use_last_error=True)  # this module's own, so its types stay its own
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
uxtheme = ctypes.WinDLL("uxtheme", use_last_error=True)
shcore = ctypes.WinDLL("shcore", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class _WNDCLASS(ctypes.Structure):
    _fields_ = [("style", wt.UINT), ("proc", WNDPROC), ("cls_extra", ctypes.c_int), ("wnd_extra", ctypes.c_int),
                ("instance", wt.HINSTANCE), ("icon", wt.HANDLE), ("cursor", wt.HANDLE), ("brush", wt.HANDLE),
                ("menu", wt.LPCWSTR), ("name", wt.LPCWSTR)]


class _PAINT(ctypes.Structure):
    _fields_ = [("hdc", wt.HDC), ("erase", wt.BOOL), ("rect", wt.RECT), ("restore", wt.BOOL), ("update", wt.BOOL),
                ("reserved", ctypes.c_byte * 32)]


_LOGFONT = ctypes.c_byte * 92


class _NONCLIENTMETRICS(ctypes.Structure):
    _fields_ = [("size", wt.UINT), ("widths", ctypes.c_int * 5), ("caption", _LOGFONT),
                ("small_w", ctypes.c_int), ("small_h", ctypes.c_int), ("small", _LOGFONT),
                ("menu_w", ctypes.c_int), ("menu_h", ctypes.c_int), ("menu", _LOGFONT),
                ("status", _LOGFONT), ("message", _LOGFONT), ("padded", ctypes.c_int)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("size", wt.DWORD), ("monitor", wt.RECT), ("work", wt.RECT), ("flags", wt.DWORD)]


class _SOURCE(ctypes.Structure):
    _fields_ = [("device", wt.DWORD), ("origin", wt.DWORD)]


for _name, _result, _args in (
        ("DefWindowProcW", LRESULT, [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]),
        ("SendMessageW", LRESULT, [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]),
        ("CreateWindowExW", wt.HWND, [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, *[ctypes.c_int] * 4, wt.HWND,
                                      wt.HMENU, wt.HINSTANCE, wt.LPVOID]),
        ("DestroyWindow", wt.BOOL, [wt.HWND]),
        ("UnregisterClassW", wt.BOOL, [wt.LPCWSTR, wt.HINSTANCE]),
        ("SetWindowPos", wt.BOOL, [wt.HWND, wt.HWND, *[ctypes.c_int] * 4, wt.UINT]),
        ("SetTimer", ctypes.c_size_t, [wt.HWND, ctypes.c_size_t, wt.UINT, wt.LPVOID]),
        ("GetMessageW", ctypes.c_int, [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]),
        ("BeginPaint", wt.HDC, [wt.HWND, ctypes.POINTER(_PAINT)]),
        ("EndPaint", wt.BOOL, [wt.HWND, ctypes.POINTER(_PAINT)]),
        ("InvalidateRect", wt.BOOL, [wt.HWND, ctypes.POINTER(wt.RECT), wt.BOOL]),
        ("GetClientRect", wt.BOOL, [wt.HWND, ctypes.POINTER(wt.RECT)]),
        ("GetWindowRect", wt.BOOL, [wt.HWND, ctypes.POINTER(wt.RECT)]),
        ("ScreenToClient", wt.BOOL, [wt.HWND, ctypes.POINTER(wt.POINT)]),
        ("ClientToScreen", wt.BOOL, [wt.HWND, ctypes.POINTER(wt.POINT)]),
        ("WindowFromPoint", wt.HWND, [wt.POINT]),
        ("SetCapture", wt.HWND, [wt.HWND]),
        ("GetDC", wt.HDC, [wt.HWND]),
        ("ReleaseDC", ctypes.c_int, [wt.HWND, wt.HDC]),
        ("DrawTextW", ctypes.c_int, [wt.HDC, wt.LPCWSTR, ctypes.c_int, ctypes.POINTER(wt.RECT), wt.UINT]),
        ("DrawIconEx", wt.BOOL, [wt.HDC, ctypes.c_int, ctypes.c_int, wt.HANDLE, ctypes.c_int, ctypes.c_int,
                                 wt.UINT, wt.HANDLE, wt.UINT]),
        ("DrawFrameControl", wt.BOOL, [wt.HDC, ctypes.POINTER(wt.RECT), wt.UINT, wt.UINT]),
        ("FillRect", ctypes.c_int, [wt.HDC, ctypes.POINTER(wt.RECT), wt.HANDLE]),
        ("GetSysColorBrush", wt.HANDLE, [ctypes.c_int]),
        ("LoadIconW", wt.HANDLE, [wt.HINSTANCE, ctypes.c_void_p]),
        ("LoadCursorW", wt.HANDLE, [wt.HINSTANCE, ctypes.c_void_p]),
        ("GetForegroundWindow", wt.HWND, []),
        ("GetMessageExtraInfo", LRESULT, []),
        ("MonitorFromWindow", wt.HMONITOR, [wt.HWND, wt.DWORD]),
        ("GetMonitorInfoW", wt.BOOL, [wt.HMONITOR, ctypes.POINTER(_MONITORINFO)]),
        ("GetCurrentInputMessageSource", wt.BOOL, [ctypes.POINTER(_SOURCE)])):
    _f = getattr(user32, _name)
    _f.restype, _f.argtypes = _result, _args
gdi32.CreateFontIndirectW.restype = wt.HANDLE
gdi32.SelectObject.argtypes = [wt.HDC, wt.HANDLE]
gdi32.SelectObject.restype = wt.HANDLE
gdi32.DeleteObject.argtypes = [wt.HANDLE]
gdi32.SetBkMode.argtypes = [wt.HDC, ctypes.c_int]
gdi32.SetTextColor.argtypes = [wt.HDC, wt.COLORREF]
gdi32.SetDIBitsToDevice.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, wt.DWORD, wt.DWORD, ctypes.c_int,
                                    ctypes.c_int, wt.UINT, wt.UINT, ctypes.c_char_p, ctypes.c_void_p, wt.UINT]
uxtheme.OpenThemeData.restype = wt.HANDLE
uxtheme.OpenThemeData.argtypes = [wt.HWND, wt.LPCWSTR]
uxtheme.CloseThemeData.argtypes = [wt.HANDLE]
uxtheme.DrawThemeBackground.argtypes = [wt.HANDLE, wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.POINTER(wt.RECT),
                                        wt.LPVOID]

# Never activated, always on top; the taskbar button makes it findable when something else covers it.
EX_STYLE = 0x08000000 | 0x00000008 | 0x00040000  # WS_EX_NOACTIVATE | WS_EX_TOPMOST | WS_EX_APPWINDOW
STYLE = 0x80000000 | 0x00C00000 | 0x00080000  # WS_POPUP | WS_CAPTION | WS_SYSMENU
WM_SETFONT, WM_CTLCOLORSTATIC, WM_CLOSE = 0x0030, 0x0138, 0x0010
WM_ERASEBKGND, WM_PAINT, WM_TIMER, WM_WINDOWPOSCHANGED = 0x0014, 0x000F, 0x0113, 0x0047
WM_MOUSEACTIVATE, WM_CAPTURECHANGED = 0x0021, 0x0215
WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0200, 0x0201, 0x0202
WM_NCLBUTTONDOWN, WM_NCXBUTTONDBLCLK = 0x00A1, 0x00AD  # the first and the last about a button on the frame
MA_NOACTIVATE, HTCAPTION, HTSYSMENU = 3, 2, 3
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x1, 0x2, 0x4, 0x10, 0x40
DT_CENTER, DT_VCENTER, DT_WORDBREAK, DT_SINGLELINE, DT_CALCRECT = 0x1, 0x4, 0x10, 0x20, 0x400
DT_NOPREFIX, DT_EDITCONTROL = 0x800, 0x2000  # the second also breaks a word that is longer than the line
SS_NOPREFIX, SS_EDITCONTROL = 0x80, 0x2000
COLOR_WINDOW, COLOR_WINDOWTEXT, COLOR_GRAYTEXT, COLOR_BTNFACE, COLOR_BTNTEXT = 5, 8, 17, 15, 18
IDI_WARNING, IDC_ARROW = 32515, 32512
BP_PUSHBUTTON, PBS_NORMAL, PBS_HOT, PBS_PRESSED, PBS_DISABLED = 1, 1, 2, 3, 4
DFC_BUTTON, DFCS_BUTTONPUSH, DFCS_INACTIVE, DFCS_PUSHED = 4, 0x10, 0x100, 0x200
# Where Windows says a click came from: a message a program posted, a mouse, or input a program made.
NO_INPUT, HARDWARE, INJECTED = 0, 1, 2
YES, NO = "Yes", "No"


def _click_origin() -> int:
    """Where the mouse message being handled came from. One that we sent for an agent counts for nothing."""
    extra = user32.GetMessageExtraInfo()
    if is_ours(extra):
        return NO_INPUT
    if is_theirs_again(extra):  # the person's own click, which had to wait a moment
        return HARDWARE
    s = _SOURCE()
    return s.origin if user32.GetCurrentInputMessageSource(ctypes.byref(s)) else NO_INPUT


def _work_area() -> tuple[wt.RECT, int]:
    """The usable part of the monitor the person works on, and its DPI."""
    mon = user32.MonitorFromWindow(user32.GetForegroundWindow(), 1)  # the primary one if there is no window
    info = _MONITORINFO(size=ctypes.sizeof(_MONITORINFO))
    user32.GetMonitorInfoW(mon, ctypes.byref(info))
    x, y = wt.UINT(96), wt.UINT(96)
    shcore.GetDpiForMonitor(wt.HMONITOR(mon), 0, ctypes.byref(x), ctypes.byref(y))
    return info.work, x.value


def _shown(text: str) -> str:
    """The text without what would hide a part of it: a NUL ends the text of a window, other controls turn the writing
    round or can't be measured. Joiners stay, because emoji and some scripts are made with them."""
    return "".join(c if c.isprintable() or c in "\n\u200c\u200d" else " " if c.isspace() else "\ufffd" for c in text)


def _place(work: wt.RECT, width: int, height: int) -> tuple[int, int]:
    return (work.left + (work.right - work.left - width) // 2, work.top + (work.bottom - work.top - height) // 2)


def ask(title: str, text: str, picture: bytes | None, stop: threading.Event,
        expires_at: float) -> tuple[bool | None, bool]:
    """Show the question until it is answered, `stop` is set or `expires_at` (time.time()) passes. Returns
    the answer (None if there was none) and whether a program made the click, as a remote-control app does.
    Runs on the calling thread."""
    return _Box(title, text, picture).run(stop, expires_at)


class _Box:
    def __init__(self, title: str, text: str, picture: bytes | None):
        self.title, self.text = title, _shown(text)
        self.hwnd = 0
        self.answer: bool | None = None
        self.injected = False  # whether a program made the click
        self.over = self.covered = False  # answered or given up; whether something lies over a button
        self.awake_at = self.watched_at = float("inf")
        self.pressed = self.hot = None  # the button held down, and the one under the mouse
        self.drag = None  # while the box is dragged: where the mouse holds it
        self.look = None  # what the buttons were last drawn as
        self.work, self.dpi = _work_area()
        self.picture = self._picture(picture) if picture else None  # as it came; _open draws it smaller

    def px(self, n: float) -> int:
        return round(n * self.dpi / 96)

    def _picture(self, png: bytes):
        from PIL import Image
        try:
            return Image.open(io.BytesIO(png)).convert("RGB")
        except Exception:  # the question is asked in words alone
            log.warning("the picture for the question can't be shown", exc_info=True)
            return None

    # -- the window -----------------------------------------------------------------------------------

    def run(self, stop: threading.Event, expires_at: float) -> tuple[bool | None, bool]:
        self.stop, self.expires_at = stop, expires_at
        proc = WNDPROC(self._proc)
        name = f"OvershoulderQuestion{id(self):x}"
        icon = user32.LoadIconW(None, IDI_WARNING)
        cls = _WNDCLASS(proc=proc, icon=icon, cursor=user32.LoadCursorW(None, IDC_ARROW), name=name)
        if not user32.RegisterClassW(ctypes.byref(cls)):
            raise ctypes.WinError(ctypes.get_last_error())
        self.icon, self.font = icon, self._message_font()
        try:
            self._open(name)
            msg = wt.MSG()
            while not self.over and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self.over = True
            if self.hwnd:
                user32.DestroyWindow(self.hwnd)
            user32.UnregisterClassW(name, None)
            gdi32.DeleteObject(self.font)
        return self.answer, self.injected

    def _message_font(self):
        m = _NONCLIENTMETRICS(size=ctypes.sizeof(_NONCLIENTMETRICS))
        user32.SystemParametersInfoForDpi(0x29, m.size, ctypes.byref(m), 0, self.dpi)
        return gdi32.CreateFontIndirectW(ctypes.byref(m.message))

    def _layout(self) -> tuple[int, int]:
        """Decide where everything goes and return the window's width and height, which fit in the work area. The
        question comes before the picture: the picture gets the height that is left, and where that is too little,
        the box gets wider, then the picture is left out, and only then the question is cut."""
        px, gap = self.px, self.px(16)
        frame = wt.RECT()
        user32.AdjustWindowRectExForDpi(ctypes.byref(frame), STYLE, False, EX_STYLE, self.dpi)
        frame_w, frame_h = frame.right - frame.left, frame.bottom - frame.top
        most_w = self.work.right - self.work.left - frame_w
        most_h = self.work.bottom - self.work.top - frame_h
        left = gap + px(32) + gap  # the icon stands beside the text
        bw, bh = px(88), self._size(YES)[1] + px(11)
        beside_hint = 2 * gap + 2 * bw + px(16)
        least = max(left + px(440) + gap, beside_hint + self._size(HINT)[0] + px(8))

        def widths(narrow):
            narrow = min(narrow, most_w)
            return narrow, (narrow + most_w) // 2, most_w

        tries = [(None, w) for w in widths(least)]
        if self.picture:
            full = self._scaled(min(900, most_w - 2 * gap), (self.work.bottom - self.work.top) * 55 // 100)
            tries = [(full, w) for w in widths(max(least, full[0] + 2 * gap))] + tries
        self.shown = self.text
        for picture, width in tries:
            text_w, hint_w = width - left - gap, width - beside_hint
            hint_h = self._size(HINT, hint_w)[1]  # on a narrow screen it takes several lines
            strip = max(bh, hint_h) + px(24)
            text_h = self._size(self.text, text_w)[1] + px(2)
            room = most_h - strip - 2 * gap - max(text_h, px(32))
            if room >= (gap + min(px(120), picture[1]) if picture else 0):
                break
        else:
            text_h = most_h - strip - 2 * gap
            self.shown = self._cut(text_w, text_h - px(2))
        self.text_box = (left, gap, text_w, text_h)
        self.strip = gap + max(text_h, px(32)) + gap
        self.picture_size = self.picture_at = None
        if picture:
            self.picture_size = self._scaled(picture[0], room - gap)
            self.picture_at = ((width - self.picture_size[0]) // 2, self.strip)
            self.strip += self.picture_size[1] + gap
        top = self.strip + (strip - bh) // 2
        self.buttons = {YES: wt.RECT(width - gap - 2 * bw - px(8), top, width - gap - bw - px(8), top + bh),
                        NO: wt.RECT(width - gap - bw, top, width - gap, top + bh)}
        top = self.strip + (strip - hint_h) // 2
        self.hint = wt.RECT(gap, top, gap + hint_w, top + hint_h)
        return width + frame_w, self.strip + strip + frame_h

    def _scaled(self, width: int, height: int) -> tuple[int, int]:
        """The picture's size when it has to fit in this much room. It is never enlarged."""
        w, h = self.picture.size
        scale = min(1, width / w, height / h)
        return max(1, round(w * scale)), max(1, round(h * scale))

    def _cut(self, width: int, height: int) -> str:
        """As many of the question's words as fit, which fill whole lines, and then the note that there are more."""
        ends = [0, *(m.end() for m in re.finditer(r"\S{1,40}", self.text))]
        fit = bisect.bisect_right(ends, height, key=lambda end: self._size(f"{self.text[:end]}\n{CUT}", width)[1])
        return f"{self.text[:ends[max(fit - 1, 0)]]}\n{CUT}"

    def _open(self, name: str) -> None:
        w, h = self._layout()
        if self.picture_size:
            self.rows = self.picture.resize(self.picture_size, reducing_gap=2.0).tobytes("raw", "BGRX")
        x, y = _place(self.work, w, h)
        self.hwnd = user32.CreateWindowExW(EX_STYLE, name, self.title, STYLE, x, y, w, h, None, None, None, None)
        if not self.hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        # A text control rather than drawn text, so a screen reader can read the question.
        static = user32.CreateWindowExW(0, "Static", self.shown, 0x50000000 | SS_NOPREFIX | SS_EDITCONTROL,
                                        *self.text_box, self.hwnd, None, None, None)
        user32.SendMessageW(static, WM_SETFONT, self.font, 0)
        user32.SetTimer(self.hwnd, 1, 100, None)
        user32.SetWindowPos(self.hwnd, -1, 0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE | SWP_SHOWWINDOW)

    def _size(self, text: str, width: int = 0) -> tuple[int, int]:
        """How much room a text takes: on one line, or in lines no longer than width."""
        r = wt.RECT(0, 0, width, 0)
        dc = user32.GetDC(None)
        old = gdi32.SelectObject(dc, self.font)
        user32.DrawTextW(dc, text, -1, ctypes.byref(r), DT_CALCRECT | DT_NOPREFIX
                         | (DT_WORDBREAK | DT_EDITCONTROL if width else DT_SINGLELINE))
        gdi32.SelectObject(dc, old)
        user32.ReleaseDC(None, dc)
        return r.right, r.bottom

    def _done(self, answer: bool | None) -> None:
        if not self.over:
            self.answer, self.over = answer, True

    def _proc(self, hwnd, msg, wp, lp):
        try:
            got = self._handle(hwnd, msg, wp, lp)
        except Exception:  # an error must not turn into an answer
            log.exception("the question box failed on message %#x", msg)
            got = None
        return user32.DefWindowProcW(hwnd, msg, wp, lp) if got is None else got

    def _handle(self, hwnd, msg, wp, lp) -> int | None:
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        if WM_NCLBUTTONDOWN <= msg <= WM_NCXBUTTONDBLCLK and wp in (HTCAPTION, HTSYSMENU):
            if msg == WM_NCLBUTTONDOWN and _click_origin() != NO_INPUT:  # Windows' own way would activate the box
                self._drag()
            return 0
        if msg == WM_TIMER:
            if self.stop.is_set() or time.time() >= self.expires_at:
                self._done(None)
            else:
                self._refresh()
            return 0
        if msg == WM_CLOSE:
            self._done(False)
            return 0
        if msg == WM_WINDOWPOSCHANGED:  # it opened, or something moved it
            self.watched_at = time.monotonic()
            self.awake_at = self.watched_at + WAKE_S
            return None
        if msg == WM_CTLCOLORSTATIC:
            gdi32.SetTextColor(wp, user32.GetSysColor(COLOR_WINDOWTEXT))
            gdi32.SetBkMode(wp, 1)
            return user32.GetSysColorBrush(COLOR_WINDOW)
        if msg == WM_ERASEBKGND:
            return 1
        if msg == WM_PAINT:
            self._paint(hwnd)
            return 0
        if msg in (WM_LBUTTONDOWN, WM_LBUTTONUP, WM_MOUSEMOVE, WM_CAPTURECHANGED):
            self._mouse(msg, ctypes.c_short(lp & 0xFFFF).value, ctypes.c_short(lp >> 16 & 0xFFFF).value)
            return 0
        return None

    # -- the mouse ------------------------------------------------------------------------------------

    def _awake(self) -> bool:
        return time.monotonic() >= self.awake_at

    def _covered(self, r: wt.RECT) -> bool:
        """Whether another window lies over a button, or over an edge or a corner of it."""
        for x in (r.left, (r.left + r.right) // 2, r.right - 1):
            for y in (r.top, (r.top + r.bottom) // 2, r.bottom - 1):
                p = wt.POINT(x, y)
                user32.ClientToScreen(self.hwnd, ctypes.byref(p))
                if user32.WindowFromPoint(p) != self.hwnd:
                    return True
        return False

    def _watch(self) -> None:
        """Put the buttons to sleep while a window lies over one of them: the second click of a double-click on
        that window would otherwise answer this question."""
        now = time.monotonic()
        self.covered = any(self._covered(r) for r in self.buttons.values())
        if self.covered or now - self.watched_at > UNSEEN_S:
            self.awake_at = now + WAKE_S
        self.watched_at = now

    def _button_at(self, x: int, y: int) -> str | None:
        return next((n for n, r in self.buttons.items() if r.left <= x < r.right and r.top <= y < r.bottom), None)

    def _mouse(self, msg: int, x: int, y: int) -> None:
        origin = _click_origin()
        self._watch()  # a click is handled before a timer message that is due
        if msg == WM_CAPTURECHANGED:
            self.drag = self.pressed = None
        elif msg == WM_LBUTTONDOWN and origin != NO_INPUT:
            button = self._button_at(x, y)
            if button is None:
                self._drag()
            elif self._awake():
                user32.SetCapture(self.hwnd)
                self.pressed, self.injected = button, origin != HARDWARE
        elif msg == WM_LBUTTONUP and origin != NO_INPUT:
            button = self.pressed
            user32.ReleaseCapture()
            if button and button == self._button_at(x, y) and self._awake():
                self.injected |= origin != HARDWARE
                self._done(button == YES)
        elif self.drag is not None:
            p = _cursor()
            user32.SetWindowPos(self.hwnd, None, p.x - self.drag[0], p.y - self.drag[1], 0, 0,
                                SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
        self._refresh()

    def _drag(self) -> None:
        """The box follows the mouse from here until the button is let go."""
        p, r = _cursor(), wt.RECT()
        user32.GetWindowRect(self.hwnd, ctypes.byref(r))
        user32.SetCapture(self.hwnd)
        self.drag = (p.x - r.left, p.y - r.top)

    def _refresh(self) -> None:
        """Draw the lower part again when it looks different: buttons awake, under the mouse, held down, covered."""
        self._watch()
        p = _cursor()
        over = user32.WindowFromPoint(p) == self.hwnd
        user32.ScreenToClient(self.hwnd, ctypes.byref(p))
        self.hot = self._button_at(p.x, p.y) if over else None
        look = (self._awake(), self.hot, self.pressed, self.covered)
        if look != self.look:
            self.look = look
            for r in (*self.buttons.values(), self.hint):
                user32.InvalidateRect(self.hwnd, ctypes.byref(r), False)

    # -- drawing --------------------------------------------------------------------------------------

    def _paint(self, hwnd) -> None:
        ps = _PAINT()
        dc = user32.BeginPaint(hwnd, ctypes.byref(ps))
        try:
            self._draw(dc)
        finally:
            user32.EndPaint(hwnd, ctypes.byref(ps))

    def _draw(self, dc) -> None:
        area = wt.RECT()
        user32.GetClientRect(self.hwnd, ctypes.byref(area))
        user32.FillRect(dc, ctypes.byref(wt.RECT(0, 0, area.right, self.strip)), user32.GetSysColorBrush(COLOR_WINDOW))
        user32.FillRect(dc, ctypes.byref(wt.RECT(0, self.strip, area.right, area.bottom)),
                        user32.GetSysColorBrush(COLOR_BTNFACE))
        px = self.px
        user32.DrawIconEx(dc, px(16), px(16), self.icon, px(32), px(32), 0, None, 3)
        if self.picture_size:
            (x, y), (width, height) = self.picture_at, self.picture_size
            header = (ctypes.c_uint32 * 10)(40, width, 2**32 - height, 32 << 16 | 1)  # BITMAPINFOHEADER, top row first
            gdi32.SetDIBitsToDevice(dc, x, y, width, height, 0, 0, 0, height, self.rows, header, 0)
        old = gdi32.SelectObject(dc, self.font)
        gdi32.SetBkMode(dc, 1)
        gdi32.SetTextColor(dc, user32.GetSysColor(COLOR_GRAYTEXT))
        user32.DrawTextW(dc, COVERED if self.covered else HINT, -1, ctypes.byref(self.hint),
                         DT_WORDBREAK | DT_EDITCONTROL | DT_NOPREFIX)
        theme = uxtheme.OpenThemeData(self.hwnd, "Button")
        awake = self._awake()
        for name, r in self.buttons.items():
            down = awake and self.pressed == name == self.hot
            if theme:
                live = PBS_PRESSED if down else PBS_HOT if self.hot == name else PBS_NORMAL
                state = live if awake else PBS_DISABLED
                uxtheme.DrawThemeBackground(theme, dc, BP_PUSHBUTTON, state, ctypes.byref(r), None)
            else:
                user32.DrawFrameControl(dc, ctypes.byref(r), DFC_BUTTON, DFCS_BUTTONPUSH
                                        | (0 if awake else DFCS_INACTIVE) | (DFCS_PUSHED if down else 0))
            gdi32.SetTextColor(dc, user32.GetSysColor(COLOR_BTNTEXT if awake else COLOR_GRAYTEXT))
            user32.DrawTextW(dc, name, -1, ctypes.byref(r), DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
        if theme:
            uxtheme.CloseThemeData(theme)
        gdi32.SelectObject(dc, old)


def _cursor() -> wt.POINT:
    p = wt.POINT()
    user32.GetCursorPos(ctypes.byref(p))
    return p
