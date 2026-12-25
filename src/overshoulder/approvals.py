"""Approval prompts: the box on the desk, and the person's phone when they set one up.

The box (askbox.py) is a window of the Overshoulder process, which the gateway never lets an agent click or
type into. It takes a mouse click and leaves the keyboard where it is. A question about a box a vision model
drew comes with a picture of it (request["picture"]), shown under the text. With phone channels on
(phone.py), every channel is asked at once: the first answer wins, the other prompts are closed, and no
answer before the deadline is "No".
"""

from __future__ import annotations

import ctypes
import json
import logging
import queue
import threading
import time
from collections.abc import Callable

from overshoulder import askbox, phone
from overshoulder.driver import windows as w

log = logging.getLogger(__name__)

MB_ICONWARNING = 0x30

BOX_TITLE = "Overshoulder: approve agent action?"


def _short(text: object, limit: int = 200) -> str:
    """On one line, and cut where it gets long: words from an app must not pass for lines of the question, nor
    push the rest of it off the screen."""
    s = " ".join(str(text).split())
    return s if len(s) <= limit else f"{s[:limit]}... ({len(s)} characters)"


def _summary(request: dict, also: str = "") -> str:
    # Changed settings come as one change a line, with a count of any left out (guard.py): a Yes accepts them all.
    # A line has room for every program that is denied by default.
    reason, changes = str(request.get("reason", "?")), request.get("kind") == "config"
    said = [_short(s, 600) for s in reason.split("\n")] if changes else [_short(reason, 400)]
    lines = [f"{request.get('client', 'An agent')} asks to:", "", *(f"    {s}" for s in said), ""]
    if request.get("process"):
        lines.append(f"Program: {request['process']}")
    if request.get("hwnd"):
        try:
            title = w.title(int(request["hwnd"]))
        except Exception:  # the window may have closed; the question still stands
            title = ""
        if title:
            lines.append(f"Window: {_short(title, 120)}")
    if request.get("target"):
        t = request["target"]
        # The name is whatever the app calls the control, so a hostile page can name a Pay button "Close";
        # it is quoted as the app's words, and the picture (when there is one) shows the control itself.
        named = f"{_short(t['name'], 120)!r} (the app's name for it)" if t.get("name") else t.get("kind", "")
        lines.append(f"Target: {named} {t.get('control_type', '')}".rstrip())
    if request.get("scope"):
        lines.append(f"Scope: {_short(json.dumps(request['scope']))}")
    if also:
        lines += ["", f"Also asked on {also}; the first answer counts."]
    lines += ["", "Allow this once?"]
    return "\n".join(lines)


class DesktopBox:
    """The Yes/No box on the desk (askbox.py), which closes itself when another channel answers first."""

    name = "desktop"

    def __init__(self, also: str = ""):
        self.also = also
        self.last_error = ""

    def ask(self, q: phone.Question, stop: threading.Event) -> bool | None:
        ctypes.windll.user32.MessageBeep(MB_ICONWARNING)
        answer, by_program = askbox.ask(BOX_TITLE, _summary(q.request, self.also), q.request.get("picture"), stop,
                                        q.expires_at)
        if by_program and answer is not None:  # the log tells it from the person's own mouse
            self.name = "desktop (clicked by a program)"
        return answer


class ApproverChain:
    """Asks every channel at once. The first answer wins and the others are told to stop; no answer by
    the deadline is No. One question at a time. `last` says who answered the latest question."""

    def __init__(self, channels: Callable[[], list], timeout_s: Callable[[], float] | float = 60,
                 question: Callable[[dict, float], phone.Question] | None = None):
        self._channels = channels
        self._timeout = timeout_s if callable(timeout_s) else (lambda: timeout_s)
        self._question = question or (lambda req, t: phone.make_question(req, phone.PhoneSettings(), t))
        self._lock = threading.Lock()
        self.last: dict = {}

    def approve(self, request: dict) -> bool:
        with self._lock:
            return self._ask(request)

    def _ask(self, request: dict) -> bool:
        channels = list(self._channels())
        q = self._question(request, float(self._timeout()))
        stop, got = threading.Event(), queue.Queue()

        def run(ch):
            try:
                a = ch.ask(q, stop)
            except Exception as e:  # a broken channel must not decide anything
                log.warning("approval channel %s failed: %s", getattr(ch, "name", ch), e)
                ch_error = f"{type(e).__name__}: {e}"
                a = None
            else:
                ch_error = getattr(ch, "last_error", "")
            got.put((ch.name, a, ch_error))

        threads = [threading.Thread(target=run, args=(ch,), daemon=True) for ch in channels]
        t0 = time.time()
        for t in threads:
            t.start()
        answer, by, errors, pending = None, None, {}, len(threads)
        while pending and answer is None:
            try:
                name, a, err = got.get(timeout=max(0.0, q.expires_at - time.time()))
            except queue.Empty:
                break
            pending -= 1
            if err:
                errors[name] = err
            if a is not None:
                answer, by = a, name
        stop.set()
        for t in threads:
            t.join(timeout=5)
        self.last = {"id": q.id, "answer": answer, "by": by, "seconds": round(time.time() - t0, 1),
                     "errors": errors}
        request["answered_by"] = by
        return bool(answer)


class MessageBoxApprover(ApproverChain):
    """The box on the desk alone."""

    def __init__(self, timeout_s: int = 60):
        super().__init__(lambda: [DesktopBox()], timeout_s)


class SettingsApprover(ApproverChain):
    """The box on the desk plus whatever phone channels the person has set up, read at every question
    so a change on the settings page applies to the next one. Whether a panic ends is asked on the desk
    alone: what the phone needs to answer is in a file that a program in the same account can read."""

    def __init__(self, load: Callable[[], phone.PhoneSettings] = phone.load):
        self._load = load
        self._settings = phone.PhoneSettings()
        super().__init__(self._make_channels, lambda: self._settings.timeout_s,
                         lambda req, t: phone.make_question(req, self._settings, t))

    def approve(self, request: dict) -> bool:
        with self._lock:
            self._settings = phone.PhoneSettings() if request.get("kind") == "resume" else self._load()
            return self._ask(request)

    def _make_channels(self) -> list:
        extra = phone.channels_for(self._settings)
        also = " and ".join({"ntfy": "your phone (ntfy)", "webhook": "your webhook"}[c.name] for c in extra)
        return [DesktopBox(also=also), *extra]


def try_phone(s: phone.PhoneSettings, timeout_s: float = 60) -> dict:
    """Ask the phone channels alone a test question; returns who answered what, or the errors."""
    chain = ApproverChain(lambda: phone.channels_for(s), timeout_s,
                          lambda req, t: phone.make_question(req, phone.PhoneSettings(), t))
    if not phone.channels_for(s):
        return {"answer": None, "by": None, "errors": {"phone": "no phone channel is turned on"}}
    chain.approve({"kind": "test", "reason": "a test question from the settings page"})
    return chain.last
