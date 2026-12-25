"""The person's window and pointer while an agent has their mouse or keyboard, on disk. If the gateway ends before it
has given them back, the watchdog does, or its next start."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from overshoulder.driver import windows as w

LENT_FILE = "lent.json"
OLD_S = 120.0  # nothing is given back after this: a borrow is shorter, and the person has long gone on


class Lent:
    """The gateway's side. Only one agent has them at a time."""

    def __init__(self, path: Path):
        self.path = path

    def note(self, theirs: tuple[tuple[int, int], int], agents: int, drag: tuple[int, int] | None = None) -> None:
        """theirs: their pointer and window. agents: the window that comes in front. drag: where one begins."""
        with suppress(OSError):  # it is needed only if the gateway ends right now
            self.path.write_text(json.dumps({"gateway": os.getpid(), "at": time.time(), "pointer": theirs[0],
                                             "window": theirs[1], "agents": agents, "drag": drag}), encoding="utf-8")

    def clear(self) -> None:
        with suppress(OSError):
            self.path.unlink(missing_ok=True)


def give_back(path: Path, let_go: Callable[[int, int], None]) -> bool:
    """For the watchdog, again and again: whether the window was given back just now. let_go: lets go of the left mouse
    button at a place. Nothing comes in front when the person has gone to another window by now."""
    try:
        note = json.loads(path.read_text(encoding="utf-8"))
        gateway, at, pointer, window, agents = (note[k] for k in ("gateway", "at", "pointer", "window", "agents"))
    except (OSError, ValueError, KeyError, TypeError):  # there is none, or the gateway ended while it wrote it
        return False
    if w.is_running(gateway):
        return False
    from overshoulder.driver import background as bg
    from overshoulder.driver import input as inp
    with suppress(OSError):
        path.unlink()
    if time.time() - at > OLD_S:
        return False
    if note.get("drag") and inp.left_is_down():
        let_go(*note["drag"])
    front = w.foreground()
    if front and w.app_pid(front) != w.app_pid(agents) or not w.is_window(window):
        return False
    inp.move_cursor(*pointer)
    return bg.set_foreground(window)
