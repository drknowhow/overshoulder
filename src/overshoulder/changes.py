"""What changed in a window between two looks: how an agent follows it without reading all of it each time."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from os.path import commonprefix

from PIL import Image, ImageChops

from overshoulder.driver.uia import Reading
from overshoulder.driver.windows import Rect

MOST = 40  # controls told of one kind of change; the rest are counted
VALUE_LEN = 200
BLOCK = 16  # pixels: areas are found on a grid of this
AREAS = 4
PIXEL_STEP = 24  # as in capture.changed_fraction
SPEAKS = frozenset({"value", "on", "selected", "open", "enabled"})
CARET_PX = 6  # a change no wider than this is taken for the text cursor, which blinks


@dataclass
class Look:
    """What a scope showed at one moment."""
    windows: dict[int, str] = field(default_factory=dict)  # its window and the dialogs open in it, with their titles
    controls: dict[int, list[Reading]] = field(default_factory=dict)  # of each of them that could be read so far
    unread: set[int] = field(default_factory=set)  # those that could not be read now
    picture: Image.Image | None = None
    at: Rect = Rect(0, 0, 0, 0)  # where the picture was on the screen
    taken: float = 0.0


def look(roots: Iterable[int], read: Callable[[int], list[Reading]], title: Callable[[int], str],
         picture: Image.Image | None, at: Rect, was: Look | None = None) -> Look:
    """roots: the windows, dialogs first. A window lists the controls of its dialogs too; each is told once, with the
    window it is in. was: a look before. What can't be seen now is taken from there, so that it is told as soon as it
    can be seen that it has changed."""
    out = Look(picture=picture, at=at, taken=time.monotonic())
    if picture is None and was is not None:
        out.picture, out.at = was.picture, was.at
    told: set[tuple] = set()
    for hwnd in roots:
        out.windows[hwnd] = title(hwnd)
        try:
            controls = read(hwnd)
        except Exception:  # it has just closed, or doesn't answer
            out.unread.add(hwnd)
            if was is None or hwnd not in was.controls:
                continue
            controls = was.controls[hwnd]
        out.controls[hwnd] = [c for c in controls if c.key and c.key not in told
                              and c.kind != "TitleBar"]  # says the title again
        told.update(c.key for c in controls)
    return out


def compare(was: Look, now: Look, ref: Callable[[Reading, int], str] = lambda c, hwnd: "", most: int = MOST,
            areas: bool = True) -> dict:
    """What is different now, or {} if nothing is. ref: a ref for a control that is there now. most: controls told of
    each kind of change. areas: whether to say where the picture is different."""
    out: dict = {}
    if opened := [{"hwnd": h, "title": t} for h, t in now.windows.items() if h not in was.windows]:
        out["windows_opened"] = opened
    if closed := [t for h, t in was.windows.items() if h not in now.windows]:
        out["windows_closed"] = closed
    if titles := [{"was": was.windows[h], "now": t} for h, t in now.windows.items() if was.windows.get(h, t) != t]:
        out["titles"] = titles
    before = {c.key: c for of in was.controls.values() for c in of}
    after = {c.key: c for of in now.controls.values() for c in of}
    appeared, changed, moved = [], [], 0
    rebuilt: dict[tuple, list[Reading]] = {}  # some apps make a control anew each time they draw it
    for hwnd in now.windows:
        for c in was.controls.get(hwnd, ()):
            if c.key not in after:
                rebuilt.setdefault((c.kind, c.name, c.rect), []).append(c)
    for hwnd, of in now.controls.items():
        for c in of:
            same = rebuilt.get((c.kind, c.name, c.rect))
            old = before.get(c.key) or (same.pop() if same else None)
            if old is None:
                if hwnd not in was.windows or hwnd in was.controls:  # if not, it may have been there unread
                    appeared.append((c, hwnd))
            elif old.name != c.name or old.state != c.state:
                changed.append((old, c, hwnd))
            elif old.rect != c.rect:
                moved += 1
    gone = [c for rest in rebuilt.values() for c in rest]
    said = [(c, h) for c, h in appeared if _says_something(c)]
    if said:
        out["appeared"] = [{"ref": ref(c, h), **_told(c)} for c, h in said[:most]]
    if gone := [c for c in gone if _says_something(c)]:
        out["gone"] = [{"name": _short(c.name), "type": c.kind} for c in gone[:most]]
    if changed:
        out["changed"] = [{"ref": ref(b, h), "name": _short(b.name), "type": b.kind, **_difference(a, b)}
                          for a, b, h in changed[:most]]
    if more := {k: len(v) - most for k, v in (("appeared", said), ("gone", gone), ("changed", changed))
                if len(v) > most}:
        out["not_told"] = more
    if moved:
        out["moved"] = moved
    if areas and (places := changed_areas(was, now)):
        out["areas"] = [[r.left, r.top, r.right, r.bottom] for r in places]
    return out


def _says_something(c: Reading) -> bool:
    return bool(c.name.strip() or c.state.keys() & SPEAKS)


def _short(value, start: int = 0):
    """A long text from start on."""
    if not isinstance(value, str) or len(value) <= VALUE_LEN:
        return value
    cut = value[start:start + VALUE_LEN]
    return "\u2026" * (start > 0) + cut + "\u2026" * (start + VALUE_LEN < len(value))


def _told(c: Reading) -> dict:
    r = c.rect
    return {"name": _short(c.name), "type": c.kind, "rect": [r.left, r.top, r.right, r.bottom],
            **{k: _short(v) for k, v in c.state.items() if v != ""}, **({"password": True} if c.password else {})}


def _difference(a: Reading, b: Reading) -> dict:
    pairs = {}
    for k in {**a.state, **b.state}:
        missing = True if k == "enabled" else None  # what goes without saying; the rest it did not have
        if (x := a.state.get(k, missing)) != (y := b.state.get(k, missing)):
            pairs[k] = x, y
    if a.name != b.name:
        pairs["name"] = a.name, b.name
    was, now = {}, {}
    for k, (x, y) in pairs.items():
        start = 0
        if isinstance(x, str) and isinstance(y, str):  # of a long text, the part that is different
            start = max(0, len(commonprefix((x, y))) - VALUE_LEN // 4)
        was[k], now[k] = _short(x, start), _short(y, start)
    return {"was": was, "now": now}


def changed_areas(was: Look, now: Look) -> list[Rect]:
    """Where the picture is different, on the screen: at most AREAS boxes, the largest first."""
    a, b = was.picture, now.picture
    if a is None or b is None:
        return []
    if a.size != b.size:
        return [now.at]
    off = ImageChops.difference(a.convert("L"), b.convert("L")).point(lambda v: 255 if v > PIXEL_STEP else 0)
    grid, found = _blocks(off), []
    while grid:
        r = _spread(grid, next(iter(grid)))
        box = off.crop((r.left * BLOCK, r.top * BLOCK, r.right * BLOCK, r.bottom * BLOCK)).getbbox()
        if box and box[2] - box[0] > CARET_PX:
            found.append(Rect(r.left * BLOCK + box[0], r.top * BLOCK + box[1], r.left * BLOCK + box[2],
                              r.top * BLOCK + box[3]))
    found = sorted(_joined(found), key=lambda r: -r.width * r.height)[:AREAS]
    x, y = now.at.left, now.at.top
    return [Rect(r.left + x, r.top + y, r.right + x, r.bottom + y) for r in found]


def _blocks(off: Image.Image) -> set[tuple[int, int]]:
    """The blocks of the grid that have a pixel that is different, by column and row."""
    wide, high = -(-off.width // BLOCK), -(-off.height // BLOCK)
    whole = Image.new("L", (wide * BLOCK, high * BLOCK))
    whole.paste(off)
    return {(i % wide, i // wide) for i, v in enumerate(whole.reduce(BLOCK).tobytes()) if v}


def _spread(grid: set[tuple[int, int]], start: tuple[int, int]) -> Rect:
    """The box around a block and all that touch it, which are taken off the grid."""
    grid.discard(start)
    todo, box = [start], [start]
    while todo:
        x, y = todo.pop()
        near = {(i, j) for i in (x - 1, x, x + 1) for j in (y - 1, y, y + 1)} & grid
        grid -= near
        todo += near
        box += near
    return Rect(min(x for x, _ in box), min(y for _, y in box), max(x for x, _ in box) + 1, max(y for _, y in box) + 1)


def _joined(boxes: list[Rect]) -> list[Rect]:
    """Boxes that overlap as one."""
    out: list[Rect] = []
    for box in boxes:
        while hit := next((o for o in out if not o.intersect(box).empty), None):
            out.remove(hit)
            box = Rect(min(hit.left, box.left), min(hit.top, box.top), max(hit.right, box.right),
                       max(hit.bottom, box.bottom))
        out.append(box)
    return out
