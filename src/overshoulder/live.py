"""Several steps in a row, each checked, and what ends such a run early (Service.steps)."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable

from overshoulder.changes import Look
from overshoulder.driver.uia import Reading

MOST_STEPS = 10
RUN_S = 45.0  # what a run waits for controls and windows, all steps together
WAIT_S = 5.0  # what a step waits for its control or window, unless it says otherwise
MOST_WAIT_S = 20.0
WATCH_S = 50.0  # the longest watch: some clients give up on a call after a minute
EVERY_S = 0.25  # between two looks
CALM_S = 0.2  # a window that shows the same again after this has settled
LATE_S = 0.7  # what only the picture shows may be a control: a browser lists a new one some time after it is drawn
SETTLE_S = 2.0  # what a watch waits for all that, and then tells what it has
ACT_MOST = 12  # controls of each kind of change that the result of one action tells
READ_S = 3.0  # what one look at all windows of a scope may take, and one that an action waits for
QUICK_S = 1.0
SLOW_S = 5.0  # a window that took longer is left alone for so long

NOTHING = "nothing changed"
TARGET = ("ref", "find", "x", "y")
KEYS = frozenset({"action", *TARGET, "text", "combo", "value", "expect", "method", "to_ref", "to_x", "to_y", "opens",
                  "wait_s"})
FIND = frozenset({"name", "name_re", "control_type", "auto_id"})
TEXTS = ("ref", "to_ref", "text", "combo", "value", "opens")
SPOTS = ("x", "y", "to_x", "to_y")


def checked(steps, actions: tuple[str, ...], methods: tuple[str, ...]) -> list[dict]:
    """The steps of a run without what they leave open, or a ValueError that says what is wrong with which, before any
    of them is done."""
    if not isinstance(steps, list) or not 1 <= len(steps) <= MOST_STEPS:
        raise ValueError(f"steps takes a list of 1 to {MOST_STEPS} steps")
    if not all(isinstance(step, dict) for step in steps):
        raise ValueError("a step is an object such as {\"action\": \"click\", \"ref\": \"e3\"}")
    steps = [{k: v for k, v in step.items() if v is not None} for step in steps]
    for n, step in enumerate(steps, 1):
        if unknown := step.keys() - KEYS:
            raise ValueError(f"step {n} has {', '.join(sorted(map(str, unknown)))}, which no step takes")
        if step.get("action") not in actions:
            raise ValueError(f"step {n}: unknown action {step.get('action')!r}; one of {', '.join(actions)}")
        if wrong := [k for k in TEXTS if not isinstance(step.get(k, ""), str)]:
            raise ValueError(f"step {n}: {', '.join(wrong)} takes a text")
        spots = [k for k in SPOTS if k in step]
        if wrong := [k for k in spots if isinstance(step[k], bool) or not isinstance(step[k], int | float)]:
            raise ValueError(f"step {n}: {', '.join(wrong)} takes a number")
        if not isinstance(step.get("expect", {}), dict):
            raise ValueError(f"step {n}: expect takes an object")
        if step.get("method", "auto") not in methods:
            raise ValueError(f"step {n}: method must be one of {', '.join(methods)}")
        if spots and n > 1:
            raise ValueError(f"step {n} has {', '.join(spots)}. What is there after the step before it is not known "
                             "yet, so only the first step takes a place; use ref or find")
        if sum(("ref" in step, "find" in step, "x" in spots)) > 1:
            raise ValueError(f"step {n} takes one of ref, find and x/y")
        if "find" in step:
            find = step["find"]
            if not isinstance(find, dict) or not find or find.keys() - FIND or not all(
                    isinstance(v, str) and v for v in find.values()):
                raise ValueError(f"step {n}: find takes {', '.join(sorted(FIND))}, such as {{\"name\": \"Next\", "
                                 "\"control_type\": \"Button\"}")
            if "name_re" in find:
                try:
                    re.compile(find["name_re"])
                except re.error as e:
                    raise ValueError(f"step {n}: name_re is no regular expression ({e})") from e
        if step.get("opens") == "":
            raise ValueError(f"step {n}: opens takes a part of the title of the window that is to open")
        wait = step.get("wait_s", WAIT_S)
        if isinstance(wait, bool) or not isinstance(wait, int | float) or not 0 <= wait <= MOST_WAIT_S:
            raise ValueError(f"step {n}: wait_s goes from 0 to {MOST_WAIT_S:g}")
    return steps


def the_one(shown: list[tuple[int, Reading]], find: dict) -> tuple[int, Reading] | str:
    """The control that is meant, with its window, or why it can't be told. shown: what the windows of a scope show."""
    pattern = re.compile(find["name_re"], re.IGNORECASE) if "name_re" in find else None
    hits = [(h, c) for h, c in shown if not c.rect.empty
            and ("name" not in find or c.name == find["name"]) and (pattern is None or pattern.search(c.name))
            and ("control_type" not in find or c.kind.lower() == find["control_type"].lower())
            and ("auto_id" not in find or c.auto_id == find["auto_id"])]
    # The text on a button is a control of its own.
    hits = [x for x in hits if x[1].kind not in ("Text", "Image")] or hits
    if not hits:
        return "it is not there"
    if len(hits) > 1:
        return f"{len(hits)} controls match; say more with control_type or auto_id, or use a ref"
    return hits[0] if hits[0][1].state.get("enabled", True) else "it is disabled"


class Row:
    """A row of steps as it goes. windows: those that the agent knows of. before, after: what its windows showed right
    before the step that was sent last, and what they show since. changes: what that step changed. sent: whether some
    of the step that is on may have gone out."""

    def __init__(self, windows: Iterable[int] | None):
        self.windows = None if windows is None else set(windows)
        self.before: Look | None = None
        self.after: Look | None = None
        self.changes: dict = {}
        self.sent = False

    def sends(self, gate: Callable[[], None]) -> Callable[[], None]:
        """The last check before something goes out, with a note that it does."""
        def checked_and_noted() -> None:
            gate()
            self.sent = True
        return checked_and_noted

    def opened(self, look: Look | None) -> list[str]:
        """The titles of the windows that the agent doesn't know of."""
        if self.windows is None and look is not None:
            self.windows = set(look.windows)
        return [t for h, t in look.windows.items() if h not in self.windows] if look is not None else []

    def go_on(self) -> None:
        """What opened was announced."""
        if self.after is not None:
            self.opened(self.after)
            self.windows |= self.after.windows.keys()


def opened_too(titles: list[str]) -> str:
    return f"a window opened: {', '.join(map(repr, titles))}"


def surprise(step: dict, opened: list[str], verdict: dict, changes: dict) -> str | None:
    """Why the next step must not follow this one, though this one went well, or None. opened: the titles of the windows
    that opened with it."""
    if verdict.get("window_closed"):
        return "the window closed"
    wanted = step.get("opens")
    if other := [t for t in opened if wanted is None or wanted.lower() not in t.lower()]:
        return opened_too(other)
    if not (verdict.get("changed") or changes or step.get("expect") or opened or step["action"] == "focus"):
        return NOTHING
    return None


class Clock:
    """What is left of the time that a run may wait."""

    def __init__(self, seconds: float = RUN_S):
        self.left = seconds

    def until(self, wait_s: float) -> float:
        return time.monotonic() + min(wait_s, max(0.0, self.left))

    def waited(self, since: float) -> None:
        self.left -= time.monotonic() - since
