"""What the person sees of the agents on their screen, and the windows they have taken from them.

"Take over" on an agent's badge ends its lease on the spot. Until the person presses "Hand back", that window is gone
from everything agents can use: lists, waits, recordings, checks and pictures of the whole screen. The agent keeps its
place meanwhile, and goes on with a new lease, so that nothing it was allowed, had asked or knew of the window before
counts any more.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from overshoulder.driver import windows as w
from overshoulder.driver.windows import Rect

TAKEN_FILE = "taken.json"
HAS_IT = "has this window"
IDLE_S = 10.0  # an agent that has done nothing for this long only has the window
STOPPED_S = 20.0  # how long a window says after a panic that its agent was stopped
NAME_LEN = 26

# What an agent does, in the words of the badge: without the name of a control, and with it.
DOING = {"type": ("typing", "typing in"), "set_value": ("filling in a field", "filling in"),
         "drag": ("dragging", "dragging to"), "focus": ("choosing a field", "going to"),
         "activate": ("coming to the front", "going to"),
         **dict.fromkeys(("click", "double_click", "right_click", "invoke", "toggle", "select"),
                         ("clicking", "clicking"))}


def same_window(scope, hwnd: int) -> bool:
    """Whether a window belongs to a window scope or shares its main window, dialogs included, or lies on the screen
    of a screen scope."""
    binding = getattr(scope, "binding", None)
    return scope.owns_window(hwnd) or \
        binding is not None and (w.root_owner(hwnd) or hwnd) == (w.root_owner(binding.hwnd) or binding.hwnd)


def in_the_way(one, other) -> bool:
    """Whether two agents can't have these scopes at the same time: both are for one window of an app, dialogs
    included, or one is for a whole screen."""
    a, b = (getattr(s, "binding", None) for s in (one, other))
    return a is None or b is None or (w.root_owner(a.hwnd) or a.hwnd) == (w.root_owner(b.hwnd) or b.hwnd)


def both_windows(one, other) -> bool:
    """Whether both scopes are for a window. Of agents that share one, only one acts."""
    return getattr(one, "binding", None) is not None and getattr(other, "binding", None) is not None


def plain(text: str, most: int = NAME_LEN) -> str:
    """A name from an app on one line, without what turns the writing round, and not too long for the badge."""
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text if len(text) <= most else text[:most - 1].rstrip() + "\u2026"


def _keys(combo: str) -> str:
    return "+".join(k.strip().capitalize() for k in combo.split("+"))


def doing(action: str, name: str = "", combo: str = "") -> str:
    """What an agent does right now, in the words of the badge. Never what it types."""
    if action == "hotkey":
        return f"pressing {plain(_keys(combo))}" if combo else "pressing keys"
    if action not in DOING:
        return "looking"
    alone, with_name = DOING[action]
    name = plain(name)
    return f"{with_name} {name}" if name else alone


@dataclass(frozen=True)
class View:
    """One badge. key names it from one look to the next; hwnd is the window it sits on, 0 for a whole screen. others:
    the names and places of the agents that only watch the window."""
    key: str
    hwnd: int
    bounds: Rect
    kind: str  # "works", "watches", "waits", "yours" or "stopped"
    name: str
    say: str
    place: int = 0
    button: str = ""
    others: tuple[tuple[str, int], ...] = ()

    @property
    def look(self) -> tuple:
        return self.kind, self.name, self.say, self.place, self.button, self.others


class Taken:
    """The windows that are the person's until they hand them back. Kept on disk, so that a gateway that starts again
    doesn't give them to an agent."""

    def __init__(self, path: Path, scope_of: Callable[[str], object], note: Callable[..., None] = lambda *a, **k: None):
        self._path, self._note = path, note
        self._lock = threading.Lock()
        self._scopes: dict[str, object] = {}
        for spec, who in self._kept():
            try:
                scope = scope_of(spec)
            except Exception:  # it was closed meanwhile
                continue
            if self._who(scope) == who:
                self._scopes[self.key(scope)] = scope

    @staticmethod
    def key(scope) -> str:
        binding = getattr(scope, "binding", None)
        return f"window:{binding.hwnd}" if binding else f"screen:{getattr(scope, 'monitor', None) or 'all'}"

    @staticmethod
    def _who(scope) -> list[int]:
        """Which process the window belongs to. Windows gives the number of a closed one to another."""
        b = getattr(scope, "binding", None)
        return [getattr(b, "owner_pid", 0), getattr(b, "created", 0)] if b else []

    def _kept(self) -> list[tuple[str, list[int]]]:
        try:
            return [(str(x["scope"]), list(x["who"])) for x in json.loads(self._path.read_text(encoding="utf-8"))]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, KeyError, TypeError):
            return []

    def _keep(self) -> None:
        try:
            if self._scopes:
                self._path.write_text(json.dumps([{"scope": k, "who": self._who(s)} for k, s in self._scopes.items()]),
                                      encoding="utf-8")
            else:
                self._path.unlink(missing_ok=True)
        except OSError as e:  # they stay the person's all the same, until the gateway stops
            self._note("taken_file_error", error=str(e))

    def add(self, scope) -> str:
        with self._lock:
            key = self.key(scope)
            self._scopes = {**self._scopes, key: scope}
            self._keep()
            return key

    def remove(self, key: str):
        """Returns its scope, or None if the person didn't have it."""
        with self._lock:
            scope = self._scopes.get(key)
            if scope is not None:
                self._scopes = {k: s for k, s in self._scopes.items() if k != key}
                self._keep()
            return scope

    def all(self) -> dict[str, object]:
        """Those that are still open, by key."""
        for key, scope in list(self._scopes.items()):
            try:
                scope.check_alive()
            except Exception:
                self.remove(key)
        return self._scopes

    def __bool__(self) -> bool:
        return bool(self._scopes)

    def holds(self, hwnd: int) -> bool:
        """Whether this window is the person's now."""
        return any(same_window(scope, hwnd) for scope in self._scopes.values())

    def refuses(self, scope) -> bool:
        """Whether an agent may not have this scope now: it is for a window of the person's, or they have the whole
        screen. A screen on which they have a window is another matter: that window is hidden on it."""
        window = getattr(scope, "binding", None) is not None
        return any(in_the_way(scope, theirs) for theirs in self._scopes.values()
                   if window or getattr(theirs, "binding", None) is None)


def state_of(a, stopped: list[str], paused: str | None, now: float | None = None) -> tuple[str, str]:
    """What the badge says about a lease: its kind (View.kind) and the words."""
    now = time.monotonic() if now is None else now
    if a.held:
        return "yours", ""
    if paused:
        return "stopped", "agents are stopped"
    if a.label in stopped:
        return "stopped", "you said No twice"
    if a.asking_since is not None:
        return "waits", "waits for your answer"
    if a.watches:
        return "watches", "only looks at it"
    presence, (say, at) = a.meta.get("presence"), a.meta.get("doing", ("", 0.0))
    if presence is not None and presence.here():
        return "waits", "waits while you work here"
    return "works", say if say and now - at < IDLE_S else HAS_IT


def by_window(leases: Iterable) -> list[tuple]:
    """The agents at work, window by window: the one that acts there, or the first if they all only watch it, and the
    others."""
    left = sorted((a for a in leases if not a.held), key=lambda a: (a.watches, a.place))
    out = []
    while left:
        first, *rest = left
        others = [b for b in rest if both_windows(first.scope, b.scope) and in_the_way(first.scope, b.scope)]
        left = [b for b in rest if b not in others]
        out.append((first, others))
    return out


def views(leases: Iterable, taken: dict[str, object], stopped: list[str], paused: str | None,
          panicked: Iterable[tuple[object, int]], hotkey: str, now: float | None = None) -> list[View]:
    """Every badge there is to show. paused: why no agent may do anything, if so. panicked: the scopes and places of
    the agents that the panic ended a moment ago."""
    now = time.monotonic() if now is None else now
    out = []

    def add(scope, kind: str, name: str, say: str, place: int = 0, button: str = "", others=()) -> None:
        binding = getattr(scope, "binding", None)
        try:
            bounds = scope.bounds()
        except Exception:  # it is just closing
            return
        out.append(View(Taken.key(scope), binding.hwnd if binding else 0, bounds, kind, name, say, place, button,
                        others))

    for scope in taken.values():
        add(scope, "yours", "Yours", "no agent acts or looks here", button="Hand back")
    for a, others in by_window(leases):
        kind, words = state_of(a, stopped, paused, now)
        if others and words == HAS_IT:
            words = f"{plain(others[0].label)} watches" if len(others) == 1 else f"{len(others)} agents watch"
        add(a.scope, kind, plain(a.label), words, a.place, "Take over",
            tuple((plain(b.label), b.place) for b in others))
    shown = {v.key for v in out}
    for scope, place in panicked:
        if Taken.key(scope) not in shown:
            why = f"you pressed {_keys(hotkey)}" if hotkey else "you stopped all agents"
            add(scope, "stopped", "Stopped", why, place)
    return out
