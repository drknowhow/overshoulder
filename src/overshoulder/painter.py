"""Draws the marks that agents show the person (gateway/marks.py), in a process of its own: a fault here can take
neither the gateway nor the panic key down.

The gateway sends all there is to show, one JSON line at a time, and each line is answered with what is shown of it.
A window with marks gets one of ours right over it. Clicks go through that, whatever covers the window covers it too,
and no picture of the screen shows it. It is hidden when something lies between the two, and when the gateway has been
silent for SILENT_S. It is gone with this process, which ends when the gateway does.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress

from PIL import Image, ImageDraw

from overshoulder import brand
from overshoulder.drawing import FINE, font, smooth, wrap
from overshoulder.driver import display, overlay
from overshoulder.driver import windows as w
from overshoulder.driver.windows import Rect

log = logging.getLogger(__name__)

TICK_MS = 30
SILENT_S = 2.0
LINE, HEAD, HEAD_W, RADIUS = 4, 26, 13, 17  # a box's line, an arrow's head and half its width, a number's circle
DIM = 158  # of 255: how dark a spotlight makes the rest
NOTE_W, NOTE_BAR, NOTE_PAD, NOTE_NAME, NOTE_TEXT = 340, 6, 12, 13, 16  # a note: widest text, its bar, room, letters
CLASS = "OvershoulderMarks"
STYLE = 0x80000000  # WS_POPUP
EX_STYLE = 0x80000 | 0x20 | 0x80 | 0x8000000  # layered, clicks go through, no button on the taskbar, never active


# -- how they look ------------------------------------------------------------------------------------

def _note(text: str, scale: float) -> tuple[list[str], int, int]:
    """The lines of a note, and how high the one with the name and each of the others is."""
    face = font(round(NOTE_TEXT * scale), False)
    return wrap(face, text, round(NOTE_W * scale)), round(NOTE_NAME * 1.4 * scale), round(NOTE_TEXT * 1.4 * scale)


def note_size(name: str, text: str, scale: float) -> tuple[int, int]:
    lines, first, each = _note(text, scale)
    widest = max(font(round(NOTE_NAME * scale), True).getlength(name),
                 *(font(round(NOTE_TEXT * scale), False).getlength(line) for line in lines))
    return (round((NOTE_BAR + 2 * NOTE_PAD) * scale) + round(widest),
            first + each * len(lines) + round(NOTE_PAD * scale))


def area(part: dict, scale: float) -> Rect:
    """Where a part of a mark is painted."""
    if "rect" in part:
        return Rect(*part["rect"])
    if part["kind"] == "number":
        r, (x, y) = round((RADIUS + 2) * scale), part["at"]
        return Rect(x - r, y - r, x + r, y + r)
    (x0, y0), (x1, y1), r = part["tail"], part["head"], round(HEAD_W * scale) + 1
    return Rect(min(x0, x1) - r, min(y0, y1) - r, max(x0, x1) + r, max(y0, y1) + r)


def draw(size: tuple[int, int], parts: list[dict], scale: float) -> tuple[Image.Image, tuple[int, int]]:
    """The picture of the marks on a window of this size, no larger than it has to be, and where it lies in the window.
    Its colours are multiplied by their opacity, as Windows wants them."""
    window, lights = Rect(0, 0, *size), [Rect(*p["rect"]) for p in parts if p["kind"] == "light"]
    all_of = [window] if lights else [area(p, scale).intersect(window) for p in parts]
    left, top = min(r.left for r in all_of), min(r.top for r in all_of)
    width, height = max(r.right for r in all_of) - left, max(r.bottom for r in all_of) - top
    shade = tuple(int(brand.INK[i:i + 2], 16) * DIM // 255 for i in (1, 3, 5))
    img = Image.new("RGBA", (max(width, 1), max(height, 1)), (*shade, DIM) if lights else (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    for r in lights:
        d.rectangle((r.left - left, r.top - top, r.right - left - 1, r.bottom - top - 1), fill=(0, 0, 0, 0))
    for p in parts:
        colour = brand.agent_colour(p.get("place", 0))
        if p["kind"] == "box":
            r = Rect(*p["rect"])
            d.rectangle((r.left - left, r.top - top, r.right - left - 1, r.bottom - top - 1), outline=colour,
                        width=max(2, round(LINE * scale)))
        elif p["kind"] == "arrow":
            _arrow(img, colour, area(p, scale), p, (left, top), scale)
        elif p["kind"] == "number":
            _number(img, colour, area(p, scale), str(p["number"]), (left, top), scale)
        elif p["kind"] == "note":
            _write(d, colour, Rect(*p["rect"]), p, (left, top), scale)
    return img, (left, top)


def _arrow(img: Image.Image, colour: str, r: Rect, part: dict, corner: tuple[int, int], scale: float) -> None:
    (x0, y0), (x1, y1) = (((x - r.left) * FINE, (y - r.top) * FINE) for x, y in (part["tail"], part["head"]))
    long = max(1.0, ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5)
    dx, dy = (x1 - x0) / long, (y1 - y0) / long
    head, half = min(HEAD * scale * FINE, long), HEAD_W * scale * FINE
    bx, by = x1 - dx * head, y1 - dy * head

    def shape(m) -> None:
        m.line((x0, y0, bx + dx * FINE, by + dy * FINE), fill=255, width=round(5.5 * scale * FINE))
        m.polygon([(x1, y1), (bx - dy * half, by + dx * half), (bx + dy * half, by - dx * half)], fill=255)

    smooth(img, colour, (r.left - corner[0], r.top - corner[1]), (r.width, r.height), shape)


def _number(img: Image.Image, colour: str, r: Rect, number: str, corner: tuple[int, int], scale: float) -> None:
    at, size = (r.left - corner[0], r.top - corner[1]), (r.width, r.height)
    for fill, inset in ((colour, 0), ("white", 2), (colour, 4)):
        inset = round(inset * scale * FINE)
        box = (inset, inset, r.width * FINE - 1 - inset, r.height * FINE - 1 - inset)
        smooth(img, fill, at, size, lambda m, box=box: m.ellipse(box, fill=255))
    ImageDraw.Draw(img).text((at[0] + r.width // 2, at[1] + r.height // 2), number, fill="white", anchor="mm",
                             font=font(round(18 * scale), True))


def _write(d: ImageDraw.ImageDraw, colour: str, r: Rect, part: dict, corner: tuple[int, int], scale: float) -> None:
    x, y = r.left - corner[0], r.top - corner[1]
    d.rectangle((x, y, x + r.width - 1, y + r.height - 1), fill=brand.INK)
    d.rectangle((x, y, x + round(NOTE_BAR * scale) - 1, y + r.height - 1), fill=colour)
    pale = tuple(round(int(colour[i:i + 2], 16) * 0.3 + 255 * 0.7) for i in (1, 3, 5))
    lines, first, each = _note(part["text"], scale)
    x, y = x + round((NOTE_BAR + NOTE_PAD) * scale), y + round(NOTE_PAD * scale / 2)
    d.text((x, y + first // 2), part["name"], font=font(round(NOTE_NAME * scale), True), fill=pale, anchor="lm")
    for n, line in enumerate(lines):
        d.text((x, y + first + each * n + each // 2), line, font=font(round(NOTE_TEXT * scale), False), fill="white",
               anchor="lm")


# -- the windows --------------------------------------------------------------------------------------

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
WM_TIMER, WM_APP, WM_CLOSE = 0x113, 0x8000, 0x10
SW_HIDE = 0
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x1, 0x2, 0x4, 0x10, 0x40


class _Class(ctypes.Structure):
    _fields_ = [("style", wt.UINT), ("proc", WNDPROC), ("extra", ctypes.c_int), ("more", ctypes.c_int),
                ("instance", wt.HINSTANCE), ("icon", wt.HICON), ("cursor", wt.HANDLE), ("brush", wt.HBRUSH),
                ("menu", wt.LPCWSTR), ("name", wt.LPCWSTR)]


class _Blend(ctypes.Structure):
    _fields_ = [("op", ctypes.c_ubyte), ("flags", ctypes.c_ubyte), ("alpha", ctypes.c_ubyte),
                ("format", ctypes.c_ubyte)]


user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, *[ctypes.c_int] * 4, wt.HWND, wt.HMENU,
                                   wt.HINSTANCE, wt.LPVOID]
user32.CreateWindowExW.restype = wt.HWND
user32.DestroyWindow.argtypes = user32.IsWindow.argtypes = [wt.HWND]
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, *[ctypes.c_int] * 4, wt.UINT]
user32.GetDC.argtypes, user32.GetDC.restype = [wt.HWND], wt.HDC
user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
user32.UpdateLayeredWindow.argtypes = [wt.HWND, wt.HDC, ctypes.POINTER(wt.POINT), ctypes.POINTER(wt.SIZE), wt.HDC,
                                       ctypes.POINTER(wt.POINT), wt.DWORD, ctypes.POINTER(_Blend), wt.DWORD]
user32.SetTimer.argtypes = [wt.HWND, ctypes.c_size_t, wt.UINT, wt.LPVOID]
user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
gdi32.CreateCompatibleDC.argtypes, gdi32.CreateCompatibleDC.restype = [wt.HDC], wt.HDC
gdi32.CreateDIBSection.argtypes = [wt.HDC, wt.LPVOID, wt.UINT, ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD]
gdi32.CreateDIBSection.restype = wt.HBITMAP
gdi32.SelectObject.argtypes, gdi32.SelectObject.restype = [wt.HDC, wt.HGDIOBJ], wt.HGDIOBJ
gdi32.DeleteObject.argtypes, gdi32.DeleteDC.argtypes = [wt.HGDIOBJ], [wt.HDC]


def _show_picture(hwnd: int, img: Image.Image) -> None:
    width, height = img.size
    header = (ctypes.c_uint32 * 10)(40, width, 2**32 - height, 32 << 16 | 1)  # BITMAPINFOHEADER
    screen, bits = user32.GetDC(None), ctypes.c_void_p()
    dc = gdi32.CreateCompatibleDC(screen)
    bitmap = gdi32.CreateDIBSection(dc, header, 0, ctypes.byref(bits), None, 0)
    try:
        if not bitmap:
            raise ctypes.WinError(ctypes.get_last_error())
        ctypes.memmove(bits, img.tobytes("raw", "BGRA"), width * height * 4)
        before = gdi32.SelectObject(dc, bitmap)
        done = user32.UpdateLayeredWindow(hwnd, screen, None, ctypes.byref(wt.SIZE(width, height)), dc,
                                          ctypes.byref(wt.POINT(0, 0)), 0, ctypes.byref(_Blend(0, 0, 255, 1)), 2)
        error = ctypes.get_last_error()
        gdi32.SelectObject(dc, before)
        if not done:
            raise ctypes.WinError(error)
    finally:
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(dc)
        user32.ReleaseDC(None, screen)


@WNDPROC
def _proc(hwnd, msg, wp, lp):
    return 0 if msg == WM_CLOSE else user32.DefWindowProcW(hwnd, msg, wp, lp)  # any program can ask one to close


def register() -> None:
    """Before the first Pane of a process."""
    if not user32.RegisterClassW(ctypes.byref(_Class(proc=_proc, name=CLASS))):
        raise ctypes.WinError(ctypes.get_last_error())


class Pane:
    """Our window right over one that has marks."""

    def __init__(self, target: int):
        self.target, self.has, self.corner, self.size = target, None, (0, 0), (0, 0)
        self.at: tuple[int, int] | None = None  # where it is; None while it is hidden
        self.hwnd = user32.CreateWindowExW(EX_STYLE, CLASS, "Overshoulder marks", STYLE, 0, 0, 1, 1, None, None, None,
                                           None)
        if not self.hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        if not overlay.claim(self.hwnd):
            self.close()
            raise OSError("Windows would show the marks in pictures of the screen, so there are none")

    def close(self) -> None:
        user32.DestroyWindow(self.hwnd)

    def give(self, window: dict) -> None:
        """What is to be seen on the target from now on."""
        if window != self.has:
            self.size = tuple(window["size"])
            img, self.corner = draw(self.size, window["parts"], window["scale"])
            _show_picture(self.hwnd, img)
            self.has = window

    def hide(self) -> None:
        if self.at is not None:
            user32.ShowWindow(self.hwnd, SW_HIDE)
            self.at = None

    def follow(self) -> None:
        """Keep to the target. Out of sight when that is, when its size is not the one the marks are for, and when
        something lies between the two."""
        if not user32.IsWindow(self.target) or not overlay.on_screen(self.target):
            return self.hide()
        r = w.frame_bounds(self.target)
        if (r.width, r.height) != self.size:
            return self.hide()
        at = r.left + self.corner[0], r.top + self.corner[1]
        if at != self.at:
            user32.SetWindowPos(self.hwnd, None, *at, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
        overlay.put_over(self.hwnd, self.target)
        if not overlay.is_over(self.hwnd, self.target):
            return self.hide()
        if self.at is None:
            user32.SetWindowPos(self.hwnd, None, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE
                                | SWP_SHOWWINDOW)
        self.at = at


class Panes:
    """All of them. say() tells the gateway what can be seen."""

    def __init__(self, say: Callable[[dict], None]):
        self._say, self.panes = say, {}
        self.said: dict | None = None

    def step(self, message: dict, age: float, new: bool) -> None:
        """message: the newest from the gateway, age seconds old. new: it hasn't been answered yet."""
        windows = {x["hwnd"]: x for x in message["windows"]} if age <= SILENT_S else {}
        for target in self.panes.keys() - windows.keys():
            self.panes.pop(target).close()
        for target, window in windows.items():
            if target not in self.panes:
                self.panes[target] = Pane(target)
            self.panes[target].give(window)
            self.panes[target].follow()
        now = {"n": message["n"], "seen": sorted(t for t, pane in self.panes.items() if pane.at is not None)}
        if new or now != self.said:
            self._say(now)
            self.said = now


def main() -> int:
    display.enable_dpi_awareness()
    newest: list = [({"n": 0, "windows": []}, time.monotonic())]
    unread = threading.Event()
    me = ctypes.windll.kernel32.GetCurrentThreadId()

    def read() -> None:
        for line in sys.stdin.buffer:
            newest[0] = json.loads(line), time.monotonic()
            unread.set()
            user32.PostThreadMessageW(me, WM_APP, 0, 0)
        os._exit(0)  # the gateway has ended, or has no more for this one

    def say(message: dict) -> None:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()

    register()
    say({"pid": os.getpid()})  # a virtual environment starts another process than the gateway knows of
    threading.Thread(target=read, name="overshoulder-marks-read", daemon=True).start()
    panes, msg = Panes(say), wt.MSG()
    user32.SetTimer(None, 0, TICK_MS, None)
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        if msg.message in (WM_TIMER, WM_APP) and not msg.hWnd:
            new = unread.is_set()
            unread.clear()
            message, came = newest[0]
            try:
                panes.step(message, time.monotonic() - came, new)
            except Exception as e:  # it ends this process, and the marks with it
                say({"fault": f"{type(e).__name__}: {e}"})
                return 1
        user32.DispatchMessageW(ctypes.byref(msg))
    return 0


# -- the gateway's end --------------------------------------------------------------------------------

BEAT_S = 0.5  # between two lines to the process, also when nothing is new
STALE_S = 1.5  # what the gateway has not said again for so long is no longer shown
HUNG_S = 3.0  # a process that has not answered for so long is ended
IDLE_S = 30.0  # and one that has had nothing to show for so long
MOST_WAIT_S = 10.0  # between two starts, when it fails each time
START_S = 10.0  # it has so long to say its number


class Painter:
    """Starts the process when there is something to show, and tells it all there is to show."""

    def __init__(self, started: Callable[[int], None] = lambda pid: None, command: list[str] | None = None):
        """started() is told the number of each new process, whose windows no agent may touch."""
        self._started = started
        self._command = command or [sys.executable, "-P", "-m", "overshoulder.painter"]
        self._news = threading.Condition()
        self._want: list[dict] = []
        self._n, self._at = 0, 0.0  # what is wanted has this number, and was last asked for then
        self._has, self._seen = 0, frozenset()  # the number that the process last answered, and what can be seen of it
        self._asked = 0.0  # when it was told the first thing that it has not answered; 0 if it has answered all
        self._process: subprocess.Popen | None = None
        self._known: subprocess.Popen | None = None  # the last one that has said its number
        self._ended: subprocess.Popen | None = None  # and that has ended
        self._thread: threading.Thread | None = None
        self.fault = ""  # why the last process ended

    def show(self, windows: list[dict]) -> int:
        """From now on this is all there is to show; never waits. It has to be said again before STALE_S are over.
        Returns the number for wait()."""
        with self._news:
            now = time.monotonic()
            if windows != self._want:
                self._want, self._n = windows, self._n + 1
            self._at = now
            if self._process is not None and self._asked and now - self._asked > HUNG_S:
                log.warning("the process that draws the marks hangs, so it is ended")
                self._asked = 0.0
                self._process.kill()
            if windows and self._thread is None:
                self._thread = threading.Thread(target=self._run, name="overshoulder-marks-send", daemon=True)
                self._thread.start()
            self._news.notify_all()
            return self._n

    def wait(self, n: int, timeout: float) -> bool:
        """Whether the process has what show() gave this number, at once or in time."""
        with self._news:
            return self._news.wait_for(lambda: self._has >= n, timeout)

    def is_clear(self) -> bool:
        """Whether nothing is shown, for certain."""
        with self._news:
            return not self._want and (self._process is None or self._has >= self._n)

    def can_see(self, hwnd: int) -> bool:
        """Whether the marks on this window are shown, as far as the process can tell."""
        return hwnd in self._seen

    def _run(self) -> None:
        sent, idle, tries = 0, 0.0, 0
        while True:
            with self._news:
                if self._n == sent:
                    self._news.wait(BEAT_S)
                now = time.monotonic()
                n, windows = self._n, self._want if now - self._at <= STALE_S else []
                idle = 0.0 if windows else idle or now
                process = self._process
                if idle and now - idle > IDLE_S:
                    self._process = self._thread = None
                    break
            if process is None:
                sent = n
                if windows:
                    time.sleep(min(tries * BEAT_S, MOST_WAIT_S))
                    tries += 1
                    self._start()
                    sent = 0  # by now something else may be wanted, or nothing
                continue
            sent = n
            if self._has >= n:
                tries = 0
            with self._news:
                self._asked = self._asked or time.monotonic()
            try:
                process.stdin.write(json.dumps({"n": n, "windows": windows}).encode() + b"\n")
                process.stdin.flush()
            except (OSError, ValueError):  # it has ended
                self._over(process)
                time.sleep(0.05)
                sent = 0
        if process is not None:
            with suppress(OSError):
                process.stdin.close()

    def _start(self) -> None:
        try:
            process = subprocess.Popen(self._command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        except OSError as e:
            self.fault = str(e)
            log.exception("the marks can't be shown")
            return
        threading.Thread(target=self._listen, args=(process,), name="overshoulder-marks-listen", daemon=True).start()
        with self._news:  # it makes no window before it has something to show, and that waits until its number is known
            self._news.wait_for(lambda: process in (self._known, self._ended), START_S)
            if self._known is not process or self._ended is process:
                process.kill()
                return
            self._process, self._has, self._seen, self._asked = process, 0, frozenset(), 0.0

    def _listen(self, process: subprocess.Popen) -> None:
        for line in process.stdout:
            said = json.loads(line)
            if "pid" in said:
                self._started(said["pid"])
                with self._news:
                    self._known = process
                    self._news.notify_all()
            elif "fault" in said:
                self.fault = said["fault"]
                log.error("the marks can't be shown: %s", self.fault)
            else:
                with self._news:
                    if self._process is process:
                        self._has, self._seen, self._asked = said["n"], frozenset(said["seen"]), 0.0
                        self.fault = ""
                        self._news.notify_all()
        self._over(process)

    def _over(self, process: subprocess.Popen) -> None:
        with self._news:
            self._ended = process
            if self._process is process:
                self._process, self._seen = None, frozenset()
            self._news.notify_all()
        with suppress(OSError):  # what it was not told any more goes nowhere
            process.stdin.close()


if __name__ == "__main__":
    raise SystemExit(main())
