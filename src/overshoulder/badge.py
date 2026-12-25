"""The badge on an agent's window: who works there, what they do, and "Take over" or "Hand back".

It runs in the gateway, as the question box does, so what a click means never passes through a call that an agent
could make. Like the box it never takes the keyboard, and only a real press of the mouse counts: not a message that a
program posts, and not a click Overshoulder makes for an agent. A badge lies right over its window, under everything
that covers that window, and no picture that is taken of the screen shows it.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import replace

from PIL import Image, ImageDraw

from overshoulder import brand
from overshoulder.askbox import (
    _PAINT,
    _WNDCLASS,
    HARDWARE,
    IDC_ARROW,
    MA_NOACTIVATE,
    NO_INPUT,
    WM_CAPTURECHANGED,
    WM_ERASEBKGND,
    WM_LBUTTONDOWN,
    WM_LBUTTONUP,
    WM_MOUSEACTIVATE,
    WM_MOUSEMOVE,
    WM_PAINT,
    WM_TIMER,
    WNDPROC,
    _click_origin,
    _cursor,
    gdi32,
    shcore,
    user32,
)
from overshoulder.drawing import FINE, fit, font, smooth
from overshoulder.driver import overlay
from overshoulder.driver.windows import Rect
from overshoulder.gateway.onscreen import View

log = logging.getLogger(__name__)

WM_CLOSE, WM_NCDESTROY = 0x10, 0x82
TICK_MS = 100
HEIGHT, PAD, BUTTON_H, FONT_PX = 38, 15, 28, 15  # at 96 dpi
GAP = 5  # between the window and the badge: the outline lies there
WAKE_S = 0.4  # a press this soon after the badge came or moved was meant for something else
WAKE_BACK_S = 1.0  # and for "Hand back", which comes up where "Take over" has just been pressed
STYLE = 0x80000000  # WS_POPUP
EX_STYLE = 0x08000000 | 0x00000080  # WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
SWP_NOACTIVATE, SWP_NOZORDER, SWP_SHOWWINDOW = 0x10, 0x4, 0x40
SW_HIDE = 0
CLASS = "OvershoulderBadge"

user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.MonitorFromRect.argtypes, user32.MonitorFromRect.restype = [ctypes.POINTER(wt.RECT), wt.DWORD], wt.HMONITOR


# -- how it looks -------------------------------------------------------------------------------------

def draw(view: View, scale: float = 1.0, hot: bool = False, pressed: bool = False,
         wide: int = 0) -> tuple[Image.Image, Rect | None]:
    """The badge's picture, and where its button is in it. wide: how wide it has to be, 0 for as wide as it needs."""
    def px(n: float) -> int:
        return round(n * scale)

    own = (brand.agent_colour(view.place), "white")
    colour, ink = {"works": own, "watches": own, "waits": (brand.PAUSED_AMBER, brand.INK),
                   "yours": ("white", brand.INK), "stopped": (brand.STOP_RED, brand.INK)}[view.kind]
    bold, plain = font(px(FONT_PX), True), font(px(FONT_PX), False)
    pointer = px(21) if view.kind == "works" else 0
    who_w = end = px(12) + pointer + round(bold.getlength(view.name)) + px(13)
    fields = []  # of those that watch: name, colour, left and right
    for name, at in view.others:
        left, end = end + px(2), end + px(2) + 2 * px(12) + round(bold.getlength(name))
        fields.append((name, brand.agent_colour(at), left, end))
    button_w = round(plain.getlength(view.button)) + 2 * px(13) if view.button else 0
    rest = end + (button_w and button_w + px(6))
    say = fit(plain, view.say, wide - rest - 2 * px(PAD)) if wide else view.say
    say_w = wide - rest if wide else px(PAD) + round(plain.getlength(say)) + px(PAD)
    width, height = rest + say_w, px(HEIGHT)
    img = Image.new("RGB", (width, height), brand.INK)
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, who_w - 1, height), fill=colour)
    if pointer:
        shape = [(x * scale * FINE, y * scale * FINE) for x, y in brand.POINTER_POINTS]
        smooth(img, "white", (px(11), (height - px(17)) // 2), (px(13), px(18)), lambda m: m.polygon(shape, fill=255))
    middle = height // 2
    d.text((px(12) + pointer, middle), view.name, font=bold, fill=ink, anchor="lm")
    for name, theirs, left, right in fields:
        d.rectangle((left, 0, right - 1, height), fill=theirs)
        d.text((left + px(12), middle), name, font=bold, fill="white", anchor="lm")
    d.text((end + px(PAD), middle), say, font=plain, fill="white", anchor="lm")
    if not view.button:
        return img, None
    face = "#cbd5e1" if pressed and hot else "#e2e8f0" if hot else "white"
    return img, _button(img, end + say_w, button_w, view.button, ("#94a3b8", face, brand.INK), scale)


def with_clear(img: Image.Image, label: str, scale: float = 1.0, hot: bool = False,
               pressed: bool = False) -> tuple[Image.Image, Rect]:
    """The same badge with a quieter button at its right, and where that is. The rest stays where it was."""
    width = round(font(round(FONT_PX * scale), False).getlength(label)) + 2 * round(13 * scale)
    out = Image.new("RGB", (img.width + width + round(6 * scale), img.height), brand.INK)
    out.paste(img)
    face = "#475569" if pressed and hot else "#334155" if hot else brand.INK
    return out, _button(out, img.width, width, label, ("#64748b", face, "white"), scale)


def _button(img: Image.Image, left: int, width: int, label: str, colours: tuple[str, str, str], scale: float) -> Rect:
    """Paint a button there. colours: of its edge, its face and what is written on it."""
    high = round(BUTTON_H * scale)
    top = (img.height - high) // 2
    for colour, inset in ((colours[0], 0), (colours[1], max(1, round(scale)))):
        box = [n * FINE for n in (inset, inset, width - inset, high - inset)]
        box[2:], radius = [box[2] - 1, box[3] - 1], (round(4 * scale) - inset) * FINE
        smooth(img, colour, (left, top), (width, high),
               lambda m, box=box, radius=radius: m.rounded_rectangle(box, radius, fill=255))
    ImageDraw.Draw(img).text((left + width // 2, img.height // 2), label, font=font(round(FONT_PX * scale), False),
                             fill=colours[2], anchor="mm")
    return Rect(left, top, left + width, top + high)


def place(bounds: Rect, size: tuple[int, int], work: Rect, gap: int, shift: int = 0) -> tuple[int, int]:
    """Where a badge goes: on top of its window at the left. Without room there, under the window, and in one that
    fills the screen, inside it at the top, in the middle. shift: how far the person has moved it to the side."""
    w, h = size
    x, y = bounds.left - gap, bounds.top - gap - h
    if y < work.top:
        y = bounds.bottom + gap
        if y + h > work.bottom:
            x, y = (bounds.left + bounds.right - w) // 2, max(bounds.top, work.top)
    return max(work.left, min(x + shift, work.right - w)), y


def _monitor(bounds: Rect) -> tuple[Rect, float]:
    """The usable part of the screen that a window is on, and its scale."""
    from overshoulder.askbox import _MONITORINFO
    r = wt.RECT(bounds.left, bounds.top, bounds.right, bounds.bottom)
    mon = user32.MonitorFromRect(ctypes.byref(r), 2)  # the nearest
    info = _MONITORINFO(size=ctypes.sizeof(_MONITORINFO))
    user32.GetMonitorInfoW(mon, ctypes.byref(info))
    x, y = wt.UINT(96), wt.UINT(96)
    shcore.GetDpiForMonitor(wt.HMONITOR(mon), 0, ctypes.byref(x), ctypes.byref(y))
    return Rect(info.work.left, info.work.top, info.work.right, info.work.bottom), x.value / 96


def _which(view: View) -> tuple:
    """What its button is for. A press that began on another one doesn't count."""
    return view.kind, view.name, view.place, view.button


# -- the windows --------------------------------------------------------------------------------------

class Badge:
    """The window of one badge."""

    def __init__(self, view: View, press: Callable[[View, bool], None]):
        self.view, self._press = view, press
        self.shift = 0
        self.at: tuple[int, int] | None = None  # where it is; None while it is hidden
        self.spot: tuple[int, int, int] | None = None  # where its button is on the screen, and how wide
        self.awake_at = float("inf")
        self.hot = self.pressed = ""  # the button under the mouse, and the one it was pressed on: "main" or "clear"
        self.injected = False
        self.drag: tuple[int, int] | None = None  # where the mouse held it, and the shift then
        self.drawn: tuple | None = None
        self.size, self.rows, self.button, self.clear = (0, 0), b"", None, None
        self.wide = 0  # without the button for the marks
        self.hwnd = user32.CreateWindowExW(EX_STYLE, CLASS, "Overshoulder badge", STYLE, 0, 0, 1, 1, None, None, None,
                                           None)
        if not self.hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        overlay.claim(self.hwnd)

    def close(self) -> None:
        user32.DestroyWindow(self.hwnd)

    def show(self, view: View) -> None:
        if _which(view) != _which(self.view):
            self.awake_at, self.pressed = self._later(view), ""
        self.view = view
        if view.hwnd and not overlay.on_screen(view.hwnd):
            if self.at is not None:
                user32.ShowWindow(self.hwnd, SW_HIDE)
                self.at = self.spot = None
            return
        work, scale = _monitor(view.bounds)
        # Under the mouse it keeps its width, whatever the agent does next, so that the button stays where it is.
        same = (*_which(view), view.others, scale)
        width = self.wide if self.drawn and self.drawn[-1] == same and self._has_mouse() else 0
        look = (*view.look, self.hot, self.pressed, width, same)
        if look != self.drawn:
            img, self.button = draw(view, scale, self.hot == "main", self.pressed == "main", width)
            self.wide, self.clear = img.width, None
            if view.clear:
                img, self.clear = with_clear(img, view.clear, scale, self.hot == "clear", self.pressed == "clear")
            self.size, self.rows, self.drawn = img.size, img.convert("RGB").tobytes("raw", "BGRX"), look
            user32.InvalidateRect(self.hwnd, None, False)
        at = place(view.bounds, self.size, work, round(GAP * scale), self.shift)
        spot = self.button and (at[0] + self.button.left, at[1] + self.button.top, self.button.right - self.button.left)
        if spot != self.spot and not self.drag:
            self.awake_at, self.pressed = max(self.awake_at if self.spot else 0.0, self._later(view)), ""
        self.spot = spot
        user32.SetWindowPos(self.hwnd, None, *at, *self.size, SWP_NOACTIVATE | SWP_NOZORDER | SWP_SHOWWINDOW)
        self.at = at
        overlay.put_over(self.hwnd, view.hwnd)

    @staticmethod
    def _later(view: View) -> float:
        return time.monotonic() + (WAKE_BACK_S if view.kind == "yours" else WAKE_S)

    def paint(self) -> None:
        ps = _PAINT()
        dc = user32.BeginPaint(self.hwnd, ctypes.byref(ps))
        try:
            width, height = self.size
            if self.rows:
                header = (ctypes.c_uint32 * 10)(40, width, 2**32 - height, 32 << 16 | 1)  # BITMAPINFOHEADER
                gdi32.SetDIBitsToDevice(dc, 0, 0, width, height, 0, 0, 0, height, self.rows, header, 0)
        finally:
            user32.EndPaint(self.hwnd, ctypes.byref(ps))

    def mouse(self, msg: int, x: int, y: int) -> None:
        origin = _click_origin()
        over = next((which for which, r in (("main", self.button), ("clear", self.clear)) if r and r.contains(x, y)),
                    "")
        if msg == WM_CAPTURECHANGED:
            self.drag, self.pressed = None, ""
        elif msg == WM_LBUTTONDOWN and origin != NO_INPUT:
            user32.SetCapture(self.hwnd)
            if not over:
                self.drag = (_cursor().x, self.shift)
            elif time.monotonic() >= self.awake_at:
                self.pressed, self.injected = over, origin != HARDWARE
        elif msg == WM_LBUTTONUP and origin != NO_INPUT:
            was, view = self.pressed, self.view
            user32.ReleaseCapture()
            if was and over == was and time.monotonic() >= self.awake_at:
                self._press(view if was == "main" else replace(view, button=view.clear),
                            self.injected or origin != HARDWARE)
        elif self.drag is not None:
            self.shift = self.drag[1] + _cursor().x - self.drag[0]
        self.hot = over
        self.show(self.view)

    def _has_mouse(self) -> bool:
        return user32.WindowFromPoint(_cursor()) == self.hwnd

    def look_for_mouse(self) -> None:
        """Whether the mouse is still over the button."""
        if self.hot and not self._has_mouse():
            self.hot = ""


class Badges:
    """All badges, on a thread of their own. source() says what there is to show; press(view, by_program) is called
    when the person has pressed the button of one."""

    def __init__(self, source: Callable[[], list[View]], press: Callable[[View, bool], None]):
        self._source, self._on_press = source, press
        self.shown: dict[str, Badge] = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="overshoulder-badges", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(2)

    def _press(self, view: View, by_program: bool) -> None:
        # On a thread of its own: it may have to wait for a step that is just being done.
        threading.Thread(target=self._on_press, args=(view, by_program), name="overshoulder-badge-press",
                         daemon=True).start()

    def look(self) -> None:
        views = {v.key: v for v in self._source()}
        for key in self.shown.keys() - views.keys():
            self.shown.pop(key).close()
        for key, view in views.items():
            badge = self.shown.get(key)
            if badge is None:
                badge = self.shown[key] = Badge(view, self._press)
            badge.look_for_mouse()
            badge.show(view)

    def _run(self) -> None:
        proc = WNDPROC(self._proc)
        cls = _WNDCLASS(proc=proc, cursor=user32.LoadCursorW(None, IDC_ARROW), name=CLASS)
        if not user32.RegisterClassW(ctypes.byref(cls)):
            log.error("the badges can't be shown: %s", ctypes.WinError(ctypes.get_last_error()))
            return
        timer, msg = user32.SetTimer(None, 0, TICK_MS, None), wt.MSG()
        try:
            while not self._stop.is_set() and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_TIMER and not msg.hWnd:
                    try:
                        self.look()
                    except Exception:  # the next look may do better
                        log.exception("the badges could not be drawn")
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            user32.KillTimer(None, timer)
            for key in list(self.shown):
                self.shown.pop(key).close()
            user32.UnregisterClassW(CLASS, None)

    def _proc(self, hwnd, msg, wp, lp):
        try:
            badge = next((b for b in self.shown.values() if b.hwnd == hwnd), None)
            if msg == WM_MOUSEACTIVATE:
                return MA_NOACTIVATE
            if msg == WM_CLOSE:  # any program can ask for that
                return 0
            if msg == WM_NCDESTROY and badge is not None:  # its number may be another window's from now on
                self.shown.pop(badge.view.key, None)
            if msg == WM_ERASEBKGND:
                return 1
            if badge is not None and msg == WM_PAINT:
                badge.paint()
                return 0
            if badge is not None and msg in (WM_LBUTTONDOWN, WM_LBUTTONUP, WM_MOUSEMOVE, WM_CAPTURECHANGED):
                badge.mouse(msg, ctypes.c_short(lp & 0xFFFF).value, ctypes.c_short(lp >> 16 & 0xFFFF).value)
                return 0
        except Exception:  # an error must not turn into a press
            log.exception("a badge failed on message %#x", msg)
        return user32.DefWindowProcW(hwnd, msg, wp, lp)
