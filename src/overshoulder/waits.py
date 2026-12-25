"""Detect that the person finished something, so a waiting agent can carry on without being told.

A wait is a list of conditions; it returns as soon as any one holds. Conditions only read the
desktop (window list, UI Automation, file system); they never click or type, and need no lease.
Each kind can be switched off on the settings page, and window/element waits can be limited to
named processes.

Condition shapes (JSON):
  {"kind": "window_appears", "title_re": "Save As", "process": "notepad.exe"}
  {"kind": "window_closes", "title_re": "Installing"}          (or "hwnd": 1234)
  {"kind": "title_changes", "title_re": "Chrome", "to_re": "Order confirmed"}  (to_re optional)
  {"kind": "element_appears", "title_re": "Setup", "name": "Finish", "control_type": "Button"}
  {"kind": "element_gone", "title_re": "Setup", "name_re": "Installing.*"}
  {"kind": "text_contains", "title_re": "Calculator", "auto_id": "CalculatorResults", "text": "42"}
  {"kind": "file", "path": "C:/Users/me/Downloads/report.pdf", "event": "exists|modified|gone"}
"""

from __future__ import annotations

import contextlib
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from overshoulder.settings import WAIT_KINDS, Settings


class WaitError(ValueError):
    code = "wait_refused"


class NotNow(Exception):
    """From authorize(): no look at the desktop this time, but the wait goes on."""


BUSY_S = 0.25  # an app that takes longer to answer is left for the next poll


def _norm(path: str) -> str:
    import os
    return os.path.normcase(os.path.abspath(path))


def _under(path: str, root: str) -> bool:
    import os
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def checked_file(raw, roots: tuple[str, ...] | list[str] | None = None) -> Path:
    """The path a file wait may watch. Refused: network paths (looking at \\\\server\\share makes Windows sign
    in to that server with the person's account), relative paths, Overshoulder's own data folder, and,
    when the person limited this client's file waits to some folders (roots), anything outside them.
    `..` is folded before the checks; symbolic links are not followed."""
    s = str(raw or "")
    if s.startswith(("\\\\", "//", "\\/", "/\\")):
        raise WaitError("file waits watch local paths only, not network paths")
    p = Path(s)
    if not p.drive or not p.is_absolute():
        raise WaitError(f"file waits need a full path with a drive letter, got {s!r}")
    full = _norm(s)
    from overshoulder.gateway.clients import default_home
    if _under(full, _norm(str(default_home()))):
        raise WaitError("file waits may not watch Overshoulder's own data folder")
    if roots and not any(_under(full, _norm(r)) for r in roots):
        raise WaitError(f"the person limited this client's file waits to {', '.join(roots)}")
    return Path(full)


@dataclass
class Fired:
    index: int
    condition: dict
    detail: str
    hwnd: int = 0  # the window it was seen in
    process: str = ""  # and its program


def _windows(agents_desktop: bool = False):
    from overshoulder.driver import desktops
    from overshoulder.driver import windows as w
    return w.top_windows(desktops.is_for_agents) if agents_desktop else w.top_windows()


def _match_windows(cond: dict, settings: Settings, hidden=frozenset(), busy=None):
    rx = re.compile(cond["title_re"], re.IGNORECASE) if cond.get("title_re") else None
    out = []
    allowed = settings.wait_processes
    for info in _windows(settings.agents_desktop):
        if busy and busy(info.hwnd):
            continue
        if allowed and info.process.lower() not in allowed:
            continue
        if info.process.lower() in hidden:
            continue
        if cond.get("process") and info.process.lower() != cond["process"].lower():
            continue
        if cond.get("hwnd") and info.hwnd != int(cond["hwnd"]):
            continue
        if rx and not rx.search(info.title):
            continue
        out.append(info)
    return out


def _elements(win_hwnd: int, cond: dict):
    from overshoulder.driver import uia
    from overshoulder.driver import windows as w
    cache = uia.ElementCache()
    els = []
    for root in uia.roots_for_window(win_hwnd):
        if root == win_hwnd or w.pid_of(root) == w.pid_of(win_hwnd):  # another program's dialog may be a hidden one's
            els += uia.walk(cache, root, max_nodes=3000)
    return uia.find(els, cond.get("name"), cond.get("name_re"), cond.get("control_type"), cond.get("auto_id"))


class Waiter:
    def __init__(self, conditions: list[dict], settings: Settings, hidden: frozenset[str] = frozenset(),
                 file_roots: tuple[str, ...] | None = None, busy=None):
        """hidden: programs (lower-case image names) the waiting client may not see; their windows
        never match. file_roots: the folders the person allows this client's file waits in (None: any
        local folder but Overshoulder's own)."""
        if not conditions:
            raise WaitError("give at least one condition")
        self.conditions = conditions
        self.refresh(settings, hidden, file_roots, busy)
        self.state: list[dict] = []
        for c in conditions:
            kind = c.get("kind")
            if kind == "file" and not c.get("path"):
                raise WaitError("file waits need a path")
            if kind in ("window_closes", "title_changes", "element_appears", "element_gone",
                        "text_contains") and not (c.get("title_re") or c.get("hwnd") or c.get("process")):
                raise WaitError(f"{kind} needs title_re, hwnd or process to pick the window")
            self.state.append(self._baseline(c))

    def refresh(self, settings: Settings, hidden: frozenset[str] = frozenset(),
                file_roots: tuple[str, ...] | None = None, busy=None) -> None:
        """Apply the person's settings, the client's hidden programs and its file wait folders as they are
        now; raises WaitError if they no longer allow this wait."""
        if not settings.waits_enabled:
            raise WaitError("detection is switched off on the settings page")
        for c in self.conditions:
            kind = c.get("kind")
            if kind not in WAIT_KINDS:
                raise WaitError(f"unknown condition kind {kind!r}; one of {sorted(WAIT_KINDS)}")
            if kind not in settings.wait_kinds:
                raise WaitError(f"{kind} waits are switched off on the settings page")
            if kind == "file":
                c["_path"] = checked_file(c.get("path"), file_roots)
        self.settings = settings
        self.hidden = frozenset(hidden)
        self.busy = busy

    def _baseline(self, c: dict) -> dict:
        kind = c["kind"]
        if kind == "window_appears":
            # A window becoming free is not a new window.
            return {"seen": {i.hwnd for i in _match_windows(c, self.settings, self.hidden)}}
        if kind in ("window_closes", "title_changes"):
            wins = _match_windows(c, self.settings, self.hidden, self.busy)
            if not wins:
                raise WaitError(f"no window matches {c}; it has to exist when the wait starts")
            return {"windows": wins}
        if kind == "file":
            p = c["_path"]
            return {"exists": p.exists(), "mtime": p.stat().st_mtime if p.exists() else None}
        return {}

    def check(self) -> Fired | None:
        for i, (c, st) in enumerate(zip(self.conditions, self.state, strict=True)):
            if found := self._check_one(c, st):
                return Fired(i, c, *found)
        return None

    def may_tell(self, fired: Fired) -> bool:
        """Whether that window may still be seen, after a refresh()."""
        return self._may_see(fired.hwnd, fired.process)

    def _may_see(self, hwnd: int, process: str) -> bool:
        """Whether the client may know of a window, by the settings and limits as they are now. One that has closed has
        no handle any more (0)."""
        from overshoulder.driver import desktops
        name, allowed = process.lower(), self.settings.wait_processes
        return not (name in self.hidden or allowed and name and name not in allowed
                    or hwnd and (self.busy and self.busy(hwnd)
                                 or not self.settings.agents_desktop and desktops.is_for_agents(hwnd)))

    def _check_one(self, c: dict, st: dict) -> tuple[str, int, str] | tuple[str] | None:
        """What happened, and in which window of which program."""
        kind = c["kind"]
        if kind == "window_appears":
            for info in _match_windows(c, self.settings, self.hidden):
                if info.hwnd not in st["seen"]:
                    if not self.busy or not self.busy(info.hwnd):
                        return f"window opened: {info.title!r} ({info.process})", info.hwnd, info.process
                    st["seen"].add(info.hwnd)
            return None
        if kind == "window_closes":
            from overshoulder.driver import windows as w
            gone = next((i for i in st["windows"] if not w.is_window(i.hwnd) and self._may_see(0, i.process)
                         and not (self.busy and self.busy(i.hwnd))), None)
            return (f"window closed: {gone.title!r}", 0, gone.process) if gone else None
        if kind == "title_changes":
            from overshoulder.driver import windows as w
            to = re.compile(c["to_re"], re.IGNORECASE) if c.get("to_re") else None
            for i in st["windows"]:
                if not w.is_window(i.hwnd) or not self._may_see(i.hwnd, i.process):
                    continue
                now = w.title(i.hwnd)
                if (to and to.search(now)) or (not to and now != i.title):
                    return f"title changed: {i.title!r} -> {now!r}", i.hwnd, i.process
            return None
        if kind == "file":
            p = c["_path"]
            event = c.get("event", "exists")
            if event == "exists" and p.exists() and not st["exists"]:
                return (f"file appeared: {p}",)
            if event == "gone" and not p.exists():
                return (f"file gone: {p}",)
            if event == "modified" and p.exists() and p.stat().st_mtime != st["mtime"]:
                return (f"file changed: {p}",)
            return None
        # element and text kinds look inside matching windows
        from overshoulder.driver import background as bg
        from overshoulder.driver import uia
        for win in _match_windows(c, self.settings, self.hidden, self.busy):
            if uia.unreadable(win.hwnd) or not bg.answers(win.hwnd, BUSY_S):
                continue  # reading a busy app would hold the desktop until it is back; look again next poll
            try:
                hits = _elements(win.hwnd, c)
            except Exception:
                continue  # window changed mid-walk; try again next poll
            if kind == "element_appears" and hits:
                what = f"{hits[0].info.control_type} {hits[0].info.name!r}"
                return f"{what} appeared in {win.title!r}", win.hwnd, win.process
            if kind == "element_gone" and not hits:
                return f"element gone from {win.title!r}", win.hwnd, win.process
            if kind == "text_contains":
                for el in hits or []:
                    try:
                        got = uia.read(el)
                    except Exception:
                        continue
                    hay = " ".join(str(v) for v in got.values())
                    if c.get("text", "") in hay:
                        return f"{c.get('text')!r} shown in {win.title!r}", win.hwnd, win.process
        return None


def wait(conditions: list[dict], settings: Settings, timeout_s: float | None = None,
         on_poll=None, lock=None, hidden: frozenset[str] = frozenset(),
         authorize: Callable[[], tuple] | None = None) -> dict:
    """Block until a condition holds or the timeout passes. Returns {"fired": bool, ...}.

    lock: held around each look at the desktop (UI Automation is not safe from many threads at once)
    and released while sleeping, so a long wait does not hold up other callers.
    authorize: called before the first look and every later one; returns the settings, hidden programs
    and (optionally) the client's file wait folders that apply now, or raises to end the wait (a removed
    token, a panic), or NotNow to skip the look. The timeout stays the one from the settings the wait started
    with."""
    lock = lock or contextlib.nullcontext()
    waiter = fired = None
    limit = settings.max_wait_minutes * 60
    timeout_s = limit if timeout_s is None else min(float(timeout_s), limit)
    t0 = time.monotonic()
    period = settings.poll_interval_ms / 1000
    while True:
        try:
            with lock:
                if waiter is None:
                    access = ()
                    if authorize is not None:
                        settings, hidden, *access = authorize()
                    waiter = Waiter(conditions, settings, hidden, *access)
                    continue
                if authorize is not None:
                    waiter.refresh(*authorize())
                fired = waiter.check()
                if fired and authorize is not None:  # a look takes a while, and the person may have taken the window
                    seen, fired = fired, None
                    waiter.refresh(*authorize())
                    fired = seen if waiter.may_tell(seen) else None
        except NotNow:
            pass
        if fired:
            if settings.beep_on_detect:
                import winsound
                winsound.MessageBeep()
            return {"fired": True, "condition": fired.index, "detail": fired.detail,
                    "after_s": round(time.monotonic() - t0, 1)}
        if time.monotonic() - t0 >= timeout_s:
            return {"fired": False, "timeout_s": timeout_s}
        if on_poll:
            on_poll()
        time.sleep(period)


def parse_conditions(text: str) -> list[dict]:
    data = json.loads(text)
    return data if isinstance(data, list) else [data]
