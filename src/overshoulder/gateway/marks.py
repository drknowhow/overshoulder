"""The marks with which an agent shows the person something in its window: box, arrow, note, number or spotlight.

A mark belongs to a lease and ends with it, when what it marks is gone, and after LIFE_S. It follows its control. It is
out of sight while that moves or can't be seen, while the person has a question of Overshoulder's to answer or has the
window for themselves, and near a button that decides something: no mark says which one to press. Whatever isn't
certain hides it. painter.py draws what is left.
"""

from __future__ import annotations

import itertools
import logging
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field

from PIL import Image, ImageChops

from overshoulder import brand
from overshoulder import painter as pt
from overshoulder.driver import background as bg
from overshoulder.driver import display, overlay, uia
from overshoulder.driver import windows as w
from overshoulder.driver.windows import Rect
from overshoulder.gateway import policy
from overshoulder.gateway.errors import GatewayError, MarkRefused

log = logging.getLogger(__name__)

KINDS = ("box", "arrow", "text", "number", "spotlight")
MOST = 5  # an agent has at the same time
TEXT_LEN = 80
LIFE_S = 120.0
TICK_S = 0.15
DRAWN_S = 5.0  # the first mark waits this long at most for the process that draws it
NEAR = 24  # pixels at 96 dpi: no mark comes this close to a button that decides something
# How often it is looked whether there is a new one near a mark, and how many times longer than a search took that is
# at least. A window that looks the same near its marks is searched again after SEARCH_S only.
LOOK_S, LOOK_TIMES, SEARCH_S = 0.5, 4, 10.0
REACH = 124  # pixels at 96 dpi: how far from what it marks a mark goes, besides its note, with NEAR and half a button
CARET_PX, PIXEL_STEP = 6, 24  # a change that is no wider is the text cursor, which blinks
HUSH_S = 0.3  # a question waits this long at most until the marks are out of sight
GAP, AROUND, LIT = 8, 6, 8  # between a control and its note, its box and the edge of its light
ARROW = (60, 46)  # how far to the side and down an arrow comes from
LABEL_LEN = 30  # what is read on the screen and is longer than this is no label of a button
SPANS_KEPT, LEASES_KEPT = 200, 32  # of a lease, for its recording, and of so many leases
SAME_SPAN_S = 0.5  # a mark that was out of sight for less than this stays in one piece in a recording

Named = tuple[str, Rect]


def deciding(hwnd: int, near: Rect, drawn: bool, reads: bool = True) -> list[Named]:
    """The buttons in a window that decide something, on the screen. near: the part of the screen that marks may lie in.
    Where UI Automation doesn't say what is there, the app may draw a button itself, so what can be read there counts
    too. drawn: that goes for all of that part, and it has to be read. reads: whether text may be read. Raises if the
    buttons can't be told."""
    places = uia.places(hwnd)
    out = [(name, p.rect) for p in places if p.press for name in p.names if policy.decides(name)]
    if not drawn and not _may_draw(places, near):
        return out
    from overshoulder.driver import capture, ocr
    if not reads or not ocr.available():
        if drawn:
            raise RuntimeError("Windows can't read text on this PC" if reads
                               else "reading text on screen is turned off on the settings page")
        return out
    frame = w.frame_bounds(hwnd)
    part = near.intersect(frame)
    x, y = part.left, part.top
    box = x - frame.left, y - frame.top, part.right - frame.left, part.bottom - frame.top
    looks = [img.crop(box) for img in (capture.window_image(hwnd, frame), capture.printed_image(hwnd, frame)) if img]
    if not looks or part.empty:
        raise RuntimeError("it gives no picture of itself")
    for img in looks[:1] if looks[1:] == looks[:1] else looks:  # each can lack a label that the other has
        for ph in ocr.phrases(ocr.read(img, 2)):
            b, name = ph.box, ph.text
            if len(name) > LABEL_LEN or not (policy.decides(name) or policy.decides(name.replace(" ", ""))):
                continue
            around = _grown(b, b.height)  # the button is larger than what is written on it
            r = Rect(x + around.left, y + around.top, x + around.right, y + around.bottom)
            if drawn or not _told(places, *r.center()):
                out.append((name, r))
    return out


def _told(places: list[uia.Place], x: int, y: int) -> bool:
    """Whether UI Automation says what is at a point of the screen: the smallest thing there counts, and of several as
    large, the innermost, which is told last."""
    here = [p for p in reversed(places) if p.rect.contains(x, y)]
    return bool(here) and min(here, key=lambda p: p.rect.width * p.rect.height).told


def _may_draw(places: list[uia.Place], near: Rect, step: int = 24) -> bool:
    """Whether there is a spot in this part of the screen where the app may have drawn something itself."""
    there = [p for p in places if _touch(p.rect, near)]
    return any(not _told(there, x, y) for y in range(near.top + step // 2, near.bottom, step)
               for x in range(near.left + step // 2, near.right, step))


def _same(one: Image.Image | None, other: Image.Image | None) -> bool:
    """Whether two pictures show the same, but for a text cursor."""
    if one is None or other is None or one.size != other.size:
        return False
    off = ImageChops.difference(one.convert("L"), other.convert("L")).point(lambda v: 255 if v > PIXEL_STEP else 0)
    box = off.getbbox()
    return box is None or box[2] - box[0] <= CARET_PX


def _moved(r: Rect, frame: Rect) -> Rect:
    """A part of a window, on the screen."""
    return Rect(r.left + frame.left, r.top + frame.top, r.right + frame.left, r.bottom + frame.top)


def _from(r: Rect, frame: Rect) -> Rect:
    """A part of the screen, in the window."""
    return Rect(r.left - frame.left, r.top - frame.top, r.right - frame.left, r.bottom - frame.top)


# -- where they go ------------------------------------------------------------------------------------

def _grown(r: Rect, by: int) -> Rect:
    return Rect(r.left - by, r.top - by, r.right + by, r.bottom + by)


def _within(r: Rect, room: Rect) -> bool:
    return not r.empty and r.intersect(room) == r


def _touch(one: Rect, other: Rect) -> bool:
    return not one.intersect(other).empty


def _around(at: Rect, solid: Rect, size: tuple[int, int], room: Rect, gap: int) -> Iterable[Rect]:
    """Where a note may lie: under what it is about, over it, to its right or left, and in one that is large, inside."""
    (width, height), x = size, max(room.left, min(solid.left, room.right - size[0]))
    y = max(room.top, min(solid.top, room.bottom - height))
    for left, top in ((x, solid.bottom + gap), (x, solid.top - gap - height), (solid.right + gap, y),
                      (solid.left - gap - width, y)):
        yield Rect(left, top, left + width, top + height)
    if at.width > 1.5 * width and at.height > 3 * height:
        yield Rect(at.left + gap, at.bottom - gap - height, at.left + gap + width, at.bottom - gap)


def _arrows(at: Rect, note: tuple[int, int] | None, scale: float) -> Iterable[list[dict]]:
    """An arrow to a control from each of its corners, and the note at its other end."""
    for down, right in ((1, 1), (1, -1), (-1, 1), (-1, -1)):
        x, y = (at.left + at.right) // 2, at.bottom if down > 0 else at.top
        x += right * min(at.width // 4, round(ARROW[0] * scale))
        tail = x + right * round(ARROW[0] * scale), y + down * round(ARROW[1] * scale)
        parts = [{"kind": "arrow", "tail": list(tail), "head": [x, y + down * round(2 * scale)]}]
        if note:
            left, top = tail[0] - (note[0] if right < 0 else 0), tail[1] - note[1] // 2
            parts.append({"kind": "note", "rect": [left, top, left + note[0], top + note[1]]})
        yield parts


def _solid(kind: str, at: Rect, room: Rect, scale: float) -> Iterable[tuple[list[dict], Rect]]:
    """What a mark without its note may look like, and what the note goes around."""
    if kind in ("box", "spotlight"):
        r = _grown(at, round((AROUND if kind == "box" else LIT) * scale)).intersect(room)
        yield [{"kind": "box" if kind == "box" else "light", "rect": [r.left, r.top, r.right, r.bottom]}], r
    elif kind == "number":
        r = round((pt.RADIUS + 2) * scale)
        for x, y in ((at.right, at.top), (at.left, at.top), (at.right, at.bottom), (at.left, at.bottom)):
            yield [{"kind": "number", "at": [max(r, min(x, room.right - r)), max(r, min(y, room.bottom - r))]}], at
    else:
        yield [], at


def layout(kind: str, at: Rect, size: tuple[int, int], scale: float, note: tuple[int, int] | None = None,
           decisive: Iterable[Named] = (), taken: Iterable[Rect] = ()) -> list[dict]:
    """The parts of a mark on what lies at this place of a window of this size. note: how large its text is. decisive:
    the buttons that it has to keep away from. taken: where other marks are, which it leaves free if it can. Raises
    MarkRefused if there is no room for it."""
    room, gap = Rect(0, 0, *size), round(GAP * scale)
    wide = [(name, _grown(r, round(NEAR * scale))) for name, r in decisive]
    near = ""

    def clear(parts: list[dict]) -> bool:
        nonlocal near
        for part in parts:
            where = pt.area(part, scale)
            if not _within(where, room):
                return False
            if (name := next((name for name, r in wide if _touch(where, r)), None)) is not None:
                near = near or name
                return False
        return True

    ways: list[list[dict]] = []
    if kind == "arrow":
        ways = [parts for parts in _arrows(at, note, scale) if clear(parts)]
    else:
        for parts, solid in _solid(kind, at, room, scale):
            if not clear(parts):
                continue
            if note is None:
                ways.append(parts)
                continue
            number = [pt.area(p, scale) for p in parts if p["kind"] == "number"]
            ways += [way for r in _around(at, solid, note, room, gap) if not any(_touch(r, n) for n in number)
                     and clear(way := [*parts, {"kind": "note", "rect": [r.left, r.top, r.right, r.bottom]}])]
    if not ways:
        if near:
            raise MarkRefused(f"that is too close to {near!r}. No mark comes near a button that decides something: the "
                              "person decides that without a hint")
        raise MarkRefused("there is no room for it in the window. Try another kind, or a shorter text")
    others = list(taken)
    return min(ways, key=lambda way: sum(_touch(pt.area(p, scale), other) for p in way for other in others))


# -- the marks ----------------------------------------------------------------------------------------

@dataclass(eq=False)
class Mark:
    lease: str
    kind: str
    hwnd: int  # the window it lies in
    name: str  # of the agent, as its badge has it
    place: int
    where: Callable[[], Rect | None]  # what it marks, on the screen; None while that can't be seen. Raises if gone
    recorded: Callable[[], Rect]  # what a recording of its lease shows, on the screen
    drawn: bool = False  # whether the app may draw its controls itself there
    text: str = ""
    number: int = 0
    every: float = 0.0  # how often where() is asked at most, if that takes a while
    id: str = ""
    until: float = 0.0
    at: Rect | None = None  # what it marks, in the window
    due: float = 0.0  # when to ask where() again
    parts: list[dict] = field(default_factory=list)  # as it is drawn; empty while it is out of sight


def _reach(marks: list[Mark], shape: tuple[int, int, float]) -> Rect:
    """The part of a window that these marks may lie in, or be too near to."""
    width, height, scale = shape
    boxes = []
    for m in marks:
        across, down = (n + round(REACH * scale) for n in (pt.note_size(m.name, m.text, scale) if m.text else (0, 0)))
        boxes.append(Rect(m.at.left - across, m.at.top - down, m.at.right + across, m.at.bottom + down))
    return Rect(min((b.left for b in boxes), default=0), min((b.top for b in boxes), default=0),
                max((b.right for b in boxes), default=0), max((b.bottom for b in boxes), default=0)).intersect(
        Rect(0, 0, width, height))


class Screen:
    """What is asked of Windows, for tests to take its place."""
    frame = staticmethod(w.frame_bounds)
    on_screen = staticmethod(overlay.on_screen)
    answers = staticmethod(bg.answers)
    at = staticmethod(w.window_at)

    @staticmethod
    def view(hwnd: int, frame: Rect, near: Rect) -> Image.Image | None:
        """What a window shows in a part of the screen, also where something covers it."""
        from overshoulder.driver import capture
        img, r = capture.window_image(hwnd, frame), near.intersect(frame)
        return img and img.crop((r.left - frame.left, r.top - frame.top, r.right - frame.left, r.bottom - frame.top))

    @staticmethod
    def scale(frame: Rect) -> float:
        """Of the screen that most of a window is on."""
        def shared(m) -> int:
            r = frame.intersect(Rect(m.left, m.top, m.right, m.bottom))
            return 0 if r.empty else r.width * r.height
        return max(display.monitors(), key=shared).dpi / 96


@dataclass
class _Looked:
    """What was found in a window: its size and scale then, and the buttons to keep away from."""
    shape: tuple[int, int, float]
    decisive: list[Named] | None = None  # None: not known
    until: float = 0.0  # when to look again
    searched: float = 0.0  # when it was searched
    pause: float = LOOK_S  # between two looks
    near: Rect = Rect(0, 0, 0, 0)  # the part of the screen that counted then
    view: Image.Image | None = None  # what that showed


class Marks:
    """All marks of all agents. may_show(mark) says whether the person may see it now, or None if it is to go.
    find(hwnd, near, drawn) finds the buttons to keep away from, as deciding() does."""

    def __init__(self, painter: pt.Painter, may_show: Callable[[Mark], bool | None],
                 find: Callable[[int, Rect, bool], list[Named]] = deciding, screen=Screen):
        self._painter, self._may_show, self._find, self._screen = painter, may_show, find, screen
        self._ids = itertools.count(1)
        self._all: dict[str, Mark] = {}
        self._quiet = 0  # questions that are open
        # Held for a moment only, and nothing else is asked for meanwhile: a lease that ends takes its marks away here.
        self._lock = threading.Lock()
        self._looking = threading.Lock()  # held while windows are looked at, which may take a while
        self._looked: dict[int, _Looked] = {}
        self._spans: dict[str, list[dict]] = {}  # by lease: what was shown, where and when, for its recording
        self._thread: threading.Thread | None = None

    # -- what is asked of them ---------------------------------------------------------------------

    def of(self, *leases: str) -> list[Mark]:
        return [m for m in self._all.values() if m.lease in leases]

    def add(self, mark: Mark) -> int:
        """Show it. Returns the number for the painter's wait(). Raises MarkRefused if it can't be shown. It may take as
        long as looking for buttons in the window does."""
        with self._looking:
            if len(self.of(mark.lease)) >= MOST:
                raise MarkRefused(f"you have {MOST} marks, which is the most. Take one away first (kind \"clear\")")
            frame = self._screen.frame(mark.hwnd)
            shape = self._shape(frame)
            mark.at = self._place(mark, frame)
            if mark.at is None:
                raise MarkRefused("that can't be seen in its window now. Scroll to it first")
            others = [m for m in self._all.values() if m.hwnd == mark.hwnd]
            known = self._looked.get(mark.hwnd)
            looked, error = self._search([mark, *others], frame, shape)
            self._looked[mark.hwnd] = looked
            still = known is not None and known.shape == shape  # if not, they come back with the next look
            for n, m in enumerate(others):  # what was found now goes for them too
                if m.parts:
                    self._set(m, self._if_free(m, looked, others[:n]) if still else [], frame)
            self._send()
            if error is not None:
                raise error if isinstance(error, GatewayError) else MarkRefused(
                    "no mark comes near a button that decides something, and in this window it can't be told where "
                    f"those are ({error})") from error
            parts = self._drawn(mark, looked, others)  # raises if there is no room for it
            mark.id, mark.until = f"m{next(self._ids)}", time.monotonic() + LIFE_S
            with self._lock:
                self._all[mark.id] = mark
            may = self._may_show(mark)  # asked now that remove() finds it: a panic a moment ago didn't
            if may is None:
                self.remove(mark.lease, mark.id)
                raise MarkRefused("you don't have this window any more")
            if may:
                self._set(mark, parts, frame)
            n = self._send()
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="overshoulder-marks", daemon=True)
                self._thread.start()
        return n

    def remove(self, lease: str, mark_id: str | None = None) -> int:
        """Take one mark of a lease away, or all. Returns how many went."""
        with self._lock:
            gone = [m for m in self._all.values() if m.lease == lease and mark_id in (None, m.id)]
            for m in gone:
                del self._all[m.id]
                self._end_span(m)
            if gone:
                self._send_now()
            for old in list(self._spans)[:-LEASES_KEPT]:
                del self._spans[old]
        return len(gone)

    def wait(self, n: int) -> None:
        """Until the painter has what add() gave this number, or it takes too long."""
        self._painter.wait(n, DRAWN_S)

    def unseen(self, mark: Mark) -> str:
        """Why the person can't see it now, or "" if they can, as far as that can be told."""
        if self._quiet:
            return "the person has a question to answer. It shows after that"
        if not self._screen.on_screen(mark.hwnd):
            return "its window is minimised, covered or on another desktop. It shows when they bring it back"
        if self._painter.fault:
            return f"it can't be drawn on this PC now: {self._painter.fault}"
        try:
            frame, at = self._screen.frame(mark.hwnd), mark.at
            top = at and self._screen.at(frame.left + at.center()[0], frame.top + at.center()[1])
        except Exception:  # it is just closing
            top = None
        if not mark.parts or top is None:
            return "something moves there. It shows when that is still"
        if top != mark.hwnd or not self._painter.can_see(mark.hwnd):
            return "another window covers it. It shows when that is gone"
        return ""

    @contextmanager
    def hushed(self):
        """While the person has a question to answer they see no marks."""
        with self._lock:
            self._quiet += 1
            n = self._send_now()
        try:
            if not self._painter.is_clear():
                self._painter.wait(n, HUSH_S)
            yield
        finally:
            with self._lock:
                self._quiet -= 1
                for m in self._all.values():  # they come back with the next look, which sees what is there now
                    self._end_span(m)
                    m.parts = []
                self._send_now()

    def shown_of(self, lease: str) -> list[dict]:
        """What the person was shown of a lease's marks: {"id", "parts", "at", "t0", "t1"}, with the place of their
        window in the lease's recording and the time of day. They are forgotten with that."""
        now = time.time()
        with self._lock:
            return [{"t1": now, **span} for span in self._spans.pop(lease, [])]

    # -- looking after them ------------------------------------------------------------------------

    def _run(self) -> None:
        while True:
            time.sleep(TICK_S)
            try:
                self.look()
            except Exception:  # what can't be told is not shown: the painter hears nothing new meanwhile
                log.exception("the marks could not be looked after")
            with self._lock:
                if not self._all and self._painter.is_clear():
                    self._thread = None
                    return

    def look(self) -> None:
        """See where everything is now, and show what may be shown."""
        with self._looking:
            windows: dict[int, dict[Mark, bool]] = {}
            for m in list(self._all.values()):
                may = self._may_show(m) if time.monotonic() < m.until else None
                if may is None:
                    self.remove(m.lease, m.id)
                else:
                    windows.setdefault(m.hwnd, {})[m] = may
            for hwnd in self._looked.keys() - windows.keys():
                del self._looked[hwnd]
            for hwnd, marks in windows.items():
                self._look_at(hwnd, marks)
            self._send()

    def _look_at(self, hwnd: int, may_show: dict[Mark, bool]) -> None:
        marks = list(may_show)
        try:
            frame = self._screen.frame(hwnd)
            shape = self._shape(frame)
        except Exception:  # it is closed
            for m in marks:
                self.remove(m.lease, m.id)
            return
        looked, settled = self._looked.get(hwnd), self._screen.on_screen(hwnd) and self._screen.answers(hwnd)
        if settled:
            for m in list(marks):
                try:
                    at = self._place(m, frame)
                except Exception:
                    self.remove(m.lease, m.id)
                    marks.remove(m)
                    continue
                settled, m.at = settled and at == m.at, at
        if not settled or looked is None or looked.shape != shape:
            # Something moves. The marks come back when it is still, and at a place that is judged afresh.
            if looked is None or looked.shape != shape:
                for m in marks:
                    m.due = 0.0
            self._looked[hwnd] = _Looked(shape)
            for m in marks:
                self._set(m, [], frame)
            return
        now = time.monotonic()
        if now >= looked.until and any(m.at for m in marks):
            if looked.decisive is not None and now - looked.searched < SEARCH_S \
                    and _same(looked.view, self._screen.view(hwnd, frame, _moved(looked.near, frame))):
                looked.until = time.monotonic() + looked.pause
            else:
                looked = self._looked[hwnd] = self._search(marks, frame, shape)[0]
        for n, m in enumerate(marks):
            self._set(m, self._if_free(m, looked, marks[:n]) if may_show[m] else [], frame)

    def _shape(self, frame: Rect) -> tuple[int, int, float]:
        return frame.width, frame.height, self._screen.scale(frame)

    @staticmethod
    def _place(m: Mark, frame: Rect) -> Rect | None:
        """Where what it marks is in its window, or None if that can't be seen."""
        now = time.monotonic()
        if now < m.due:
            return m.at
        r = m.where()
        m.due = time.monotonic() + m.every if m.every else 0.0
        r = r and r.intersect(frame)
        return None if r is None or r.empty else _from(r, frame)

    def _search(self, marks: list[Mark], frame: Rect,
                shape: tuple[int, int, float]) -> tuple[_Looked, Exception | None]:
        """What there is near these marks of a window, and the error if that can't be told."""
        began, hwnd = time.monotonic(), marks[0].hwnd
        near = _reach([m for m in marks if m.at], shape)
        here = _moved(near, frame)
        looked, error = _Looked(shape, near=near), None
        try:
            looked.view = self._screen.view(hwnd, frame, here)  # before the search, so that no change is missed
            looked.decisive = [(name, _from(r, frame))
                               for name, r in self._find(hwnd, here, any(m.drawn for m in marks))]
        except Exception as e:
            error = e
        looked.searched = time.monotonic()
        looked.pause = max(LOOK_S, LOOK_TIMES * (looked.searched - began))
        looked.until = looked.searched + looked.pause
        return looked, error

    def _if_free(self, m: Mark, looked: _Looked, others: list[Mark]) -> list[dict]:
        """How it is drawn, or nothing while it can't be."""
        if m.at is None or looked.decisive is None:
            return []
        try:
            return self._drawn(m, looked, others)
        except MarkRefused:  # a button that decides something is near it now
            return []

    @staticmethod
    def _drawn(m: Mark, looked: _Looked, others: list[Mark]) -> list[dict]:
        width, height, scale = looked.shape
        taken = [pt.area(p, scale) for other in others for p in other.parts if p["kind"] != "light"]
        parts = layout(m.kind, m.at, (width, height), scale, pt.note_size(m.name, m.text, scale) if m.text else None,
                       looked.decisive or (), taken)
        for p in parts:
            p["place"] = m.place
            if p["kind"] == "note":
                p.update(name=m.name, text=m.text)
            elif p["kind"] == "number":
                p["number"] = m.number
        return parts

    def _set(self, m: Mark, parts: list[dict], frame: Rect | None) -> None:
        """From now on it is drawn like this. frame: its window's, None if that is not known now."""
        corner = None
        if parts and frame is not None:
            try:
                r = m.recorded()
                corner = [frame.left - r.left, frame.top - r.top]
            except Exception:  # it is just closing
                parts = []
        with self._lock:
            spans = self._spans.setdefault(m.lease, []) if m.id in self._all else []
            open_one = next((s for s in reversed(spans) if s["id"] == m.id and "t1" not in s), None)
            if open_one is None or open_one["parts"] != parts or open_one["at"] != corner:
                self._end_span(m)
                if parts:
                    spans.append({"id": m.id, "parts": parts, "at": corner, "t0": time.time()})
                    del spans[:-SPANS_KEPT]
            m.parts = parts

    def _end_span(self, m: Mark) -> None:
        for span in self._spans.get(m.lease, ()):
            if span["id"] == m.id:
                span.setdefault("t1", time.time())

    def _send(self) -> int:
        with self._lock:
            return self._send_now()

    def _send_now(self) -> int:
        windows: dict[int, dict] = {}
        now = time.monotonic()
        for m in () if self._quiet else self._all.values():
            looked = self._looked.get(m.hwnd)
            if m.parts and looked and now < m.until:
                one = windows.setdefault(m.hwnd, {"hwnd": m.hwnd, "size": list(looked.shape[:2]),
                                                  "scale": looked.shape[2], "parts": []})
                one["parts"] += m.parts
        return self._painter.show(list(windows.values()))


def layer_items(spans: list[dict], start: float, end: float) -> list[dict]:
    """What shown_of() gives as items of a recording's layer (layer.py). start and end: when it was recorded."""
    joined: list[dict] = []
    for span in spans:
        same = next((s for s in reversed(joined) if s["id"] == span["id"]), None)
        if same and (same["parts"], same["at"]) == (span["parts"], span["at"]) \
                and span["t0"] - same["t1"] < SAME_SPAN_S:
            same["t1"] = span["t1"]
        else:
            joined.append(dict(span))
    out = []
    for span in joined:
        t0, t1 = (round(min(max(span[k], start), end) - start, 2) for k in ("t0", "t1"))
        if t1 <= t0:
            continue
        for p in span["parts"]:
            item = {"t0": t0, "t1": t1, "note": "a mark the agent showed the person"}
            points = {k: [n + span["at"][i % 2] for i, n in enumerate(p[k])] for k in ("rect", "tail", "head", "at")
                      if k in p}
            if p["kind"] == "light":
                out.append({"kind": "spotlight", **points, **item})
                continue
            item["color"] = brand.agent_colour(p["place"])
            if p["kind"] == "note":
                out.append({"kind": "text", "at": points["rect"][:2], "text": p["text"], **item})
            elif p["kind"] == "number":
                out.append({"kind": "badge", **points, "text": str(p["number"]), **item})
            else:
                out.append({"kind": p["kind"], **points, **item})
    return out
