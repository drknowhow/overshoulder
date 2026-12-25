"""Several steps in a row, each checked, and what ends such a run early (Service.steps)."""

from __future__ import annotations

import re
import time

from overshoulder.driver.uia import Reading

MOST_STEPS = 10
RUN_S = 45.0  # what a run waits for controls and windows, all steps together
WAIT_S = 5.0  # what a step waits for its control or window, unless it says otherwise
MOST_WAIT_S = 20.0
WATCH_S = 50.0  # the longest watch: some clients give up on a call after a minute
EVERY_S = 0.25  # between two looks
CALM_S = 0.2  # a window that shows the same again after this has settled
SETTLE_S = 2.0  # what a watch waits for that, and then tells what it has
ACT_MOST = 12  # controls of each kind of change that the result of one action tells

NOTHING = "nothing changed"
TARGET = ("ref", "find", "x", "y")
KEYS = frozenset({"action", *TARGET, "text", "combo", "value", "expect", "method", "to_ref", "to_x", "to_y", "opens",
                  "wait_s"})
FIND = frozenset({"name", "name_re", "control_type", "auto_id"})


def checked(steps, actions: tuple[str, ...]) -> list[dict]:
    """The steps of a run, or a ValueError that says what is wrong with which, before any of them is done."""
    if not isinstance(steps, list) or not 1 <= len(steps) <= MOST_STEPS:
        raise ValueError(f"steps takes a list of 1 to {MOST_STEPS} steps")
    for n, step in enumerate(steps, 1):
        if not isinstance(step, dict):
            raise ValueError(f"step {n} is not an object such as {{\"action\": \"click\", \"ref\": \"e3\"}}")
        if unknown := step.keys() - KEYS:
            raise ValueError(f"step {n} has {', '.join(sorted(map(str, unknown)))}, which no step takes")
        if step.get("action") not in actions:
            raise ValueError(f"step {n}: unknown action {step.get('action')!r}; one of {', '.join(actions)}")
        spots = [k for k in ("x", "y", "to_x", "to_y") if step.get(k) is not None]
        if spots and n > 1:
            raise ValueError(f"step {n} has {', '.join(spots)}. What is there after the step before it is not known "
                             "yet, so only the first step takes a place; use ref or find")
        if sum((step.get("ref") is not None, step.get("find") is not None, "x" in spots)) > 1:
            raise ValueError(f"step {n} takes one of ref, find and x/y")
        find = step.get("find")
        if find is not None:
            if not isinstance(find, dict) or not find or find.keys() - FIND or not all(
                    isinstance(v, str) and v for v in find.values()):
                raise ValueError(f"step {n}: find takes {', '.join(sorted(FIND))}, such as {{\"name\": \"Next\", "
                                 "\"control_type\": \"Button\"}")
            if "name_re" in find:
                try:
                    re.compile(find["name_re"])
                except re.error as e:
                    raise ValueError(f"step {n}: name_re is no regular expression ({e})") from e
        if not isinstance(step.get("opens", ""), str) or step.get("opens") == "":
            raise ValueError(f"step {n}: opens takes a part of the title of the window that is to open")
        wait = step.get("wait_s", WAIT_S)
        if not isinstance(wait, int | float) or not 0 <= wait <= MOST_WAIT_S:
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


def surprise(step: dict, opened: list[str], verdict: dict, changes: dict) -> str | None:
    """Why the next step must not follow this one, though this one went well, or None. opened: the titles of the windows
    that opened with it."""
    if verdict.get("window_closed"):
        return "the window closed"
    wanted = step.get("opens")
    if other := [t for t in opened if wanted is None or wanted.lower() not in t.lower()]:
        return f"a window opened: {', '.join(map(repr, other))}"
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
