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
    controls: dict[int, list[Reading]] = field(default_factory=dict)  # of each of them; one that can't be read has none
    picture: Image.Image | None = None
    at: Rect = Rect(0, 0, 0, 0)  # where the picture was on the screen
    taken: float = 0.0


def look(roots: Iterable[int], read: Callable[[int], list[Reading]], title: Callable[[int], str],
         picture: Image.Image | None, at: Rect) -> Look:
    """roots: the windows, dialogs first. A window lists the controls of its dialogs too; each is told once, with the
    window it is in."""
    out = Look(picture=picture, at=at, taken=time.monotonic())
    told: set[tuple] = set()
    for hwnd in roots:
        out.windows[hwnd] = title(hwnd)
        try:
            controls = read(hwnd)
        except Exception:  # it has just closed, or doesn't answer
            continue
        out.controls[hwnd] = [c for c in controls if c.key not in told and c.kind != "TitleBar"]  # says the title again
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
    appeared, gone, changed, moved = [], [], [], 0
    for hwnd in now.controls:
        if hwnd in was.windows and hwnd not in was.controls:  # it could not be read then, so nothing can be said
            continue
        before = {c.key: c for c in was.controls.get(hwnd, ())}
        after = {c.key: c for c in now.controls.get(hwnd, ())}
        new = [c for k, c in after.items() if k not in before]
        left = [c for k, c in before.items() if k not in after]
        pairs = [(before[k], c) for k, c in after.items() if k in before]
        rebuilt = {}  # some apps make a control anew each time they draw it
        for c in left:
            rebuilt.setdefault((c.kind, c.name, c.rect), []).append(c)
        for c in new:
            if same := rebuilt.get((c.kind, c.name, c.rect)):
                pairs.append((same.pop(), c))
            else:
                appeared.append((c, hwnd))
        gone += [c for rest in rebuilt.values() for c in rest]
        for a, b in pairs:
            if a.name != b.name or a.state != b.state:
                changed.append((a, b, hwnd))
            elif a.rect != b.rect:
                moved += 1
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
    keys = [k for k in {**a.state, **b.state} if a.state.get(k, k == "enabled") != b.state.get(k, k == "enabled")]
    pairs = {k: (a.state.get(k, k == "enabled"), b.state.get(k, k == "enabled")) for k in keys}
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
