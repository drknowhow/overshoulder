"""Approval prompts: the box on the desk, and the person's phone when they set one up.

The box (askbox.py) is a window of the Overshoulder process, which the gateway never lets an agent click or
type into. It takes a mouse click and leaves the keyboard where it is. A question about a box a vision model
drew comes with a picture of it (request["picture"]), shown under the text. With phone channels on
(phone.py), every channel is asked at once: the first answer wins, the other prompts are closed, and no
answer before the deadline is "No". A panic closes the question that is open and those that wait.
"""

from __future__ import annotations

import ctypes
import json
import logging
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import replace

from overshoulder import askbox, phone
from overshoulder.driver import windows as w
from overshoulder.gateway import policy

log = logging.getLogger(__name__)

MB_ICONWARNING = 0x30

PHONE_GAP_S = 10.0  # between two questions on the phone: a tap meant for the first must not land on the next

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
        self._lock = threading.Lock()  # held while a question is open; the next ones wait here
        self._state = threading.Lock()
        self.panics = 0  # how often cancel() was called
        self._open: threading.Event | None = None  # set to close the question that is open
        self.last: dict = {}

    @property
    def asking(self) -> bool:
        return self._lock.locked()

    def cancel(self) -> None:
        """Close the question that is open and those that wait. Nobody has answered them."""
        with self._state:
            self.panics += 1
            if self._open is not None:
                self._open.set()

    def approve(self, request: dict) -> bool:
        """request["panics"]: how many there had been when the one who asks was last known to be allowed to.
        request["still"]: whether they still are. The question closes when they are not."""
        panics, still = request.pop("panics", self.panics), request.pop("still", lambda: True)
        with self._lock:
            return self._ask(request, panics, still)

    def _ask(self, request: dict, panics: int, still: Callable[[], bool]) -> bool:
        channels = list(self._channels())
        q = self._question(request, float(self._timeout()))
        stop, got = threading.Event(), queue.Queue()
        with self._state:
            if self.panics != panics or not still():
                request.update(answered_by=None, cancelled=True)
                return False
            self._open = stop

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
        while pending and answer is None and not stop.is_set() and still() \
                and (left := q.expires_at - time.time()) > 0:
            try:
                name, a, err = got.get(timeout=min(left, 0.05))
            except queue.Empty:
                continue
            pending -= 1
            if err:
                errors[name] = err
            if a is not None:
                answer, by = a, name
        with self._state:
            self._open = None
            if self.panics != panics or not still():  # an answer that came with the panic counts no more
                answer, by, request["cancelled"] = None, None, True
        stop.set()
        for t in threads:
            t.join(timeout=0.2 if request.get("cancelled") else 5)
        self.last = {"id": q.id, "answer": answer, "by": by, "seconds": round(time.time() - t0, 1),
                     "errors": errors}
        request["answered_by"] = by
        return bool(answer)


class _Spaced:
    """A phone channel that leaves PHONE_GAP_S between two questions."""

    def __init__(self, channel, rang: dict[str, float]):
        self._channel, self._rang = channel, rang

    def __getattr__(self, name: str):
        return getattr(self._channel, name)

    def ask(self, q: phone.Question, stop: threading.Event) -> bool | None:
        wait = self._rang.get(self.name, float("-inf")) + PHONE_GAP_S - time.monotonic()
        if wait > 0 and stop.wait(wait):
            return None
        self._rang[self.name] = time.monotonic()
        try:
            return self._channel.ask(q, stop)
        finally:  # a slow line may have let it ring much later
            self._rang[self.name] = max(self._rang[self.name], getattr(self._channel, "sent_at", 0.0))


class MessageBoxApprover(ApproverChain):
    """The box on the desk alone."""

    def __init__(self, timeout_s: int = 60):
        super().__init__(lambda: [DesktopBox()], timeout_s)


class SettingsApprover(ApproverChain):
    """The box on the desk plus whatever phone channels the person has set up, read at every question
    so a change on the settings page applies to the next one. Whether agents that were stopped go on is asked on
    the desk alone: what the phone needs to answer is in a file that a program in the same account can read. So is
    what can't be undone, unless the person wants that on the phone too."""

    def __init__(self, load: Callable[[], phone.PhoneSettings] = phone.load):
        self._load = load
        self._settings = phone.PhoneSettings()
        self._rang: dict[str, float] = {}  # when each phone channel got its last question
        super().__init__(self._make_channels, lambda: self._settings.timeout_s,
                         lambda req, t: phone.make_question(req, self._settings, t))

    def approve(self, request: dict) -> bool:
        panics, still = request.pop("panics", self.panics), request.pop("still", lambda: True)
        with self._lock:
            self._settings = phone.PhoneSettings() if request.get("kind") == "resume" else self._load()
            if self._settings.channels and not self._settings.ask_final and policy.cannot_be_undone(request):
                self._settings = replace(self._settings, ntfy_enabled=False, webhook_enabled=False)
                request["only_here"] = True
            return self._ask(request, panics, still)

    def _make_channels(self) -> list:
        extra = phone.channels_for(self._settings)
        also = " and ".join({"ntfy": "your phone (ntfy)", "webhook": "your webhook"}[c.name] for c in extra)
        return [DesktopBox(also=also), *(_Spaced(c, self._rang) for c in extra)]


def try_phone(s: phone.PhoneSettings, timeout_s: float = 60) -> dict:
    """Ask the phone channels alone a test question; returns who answered what, or the errors."""
    chain = ApproverChain(lambda: phone.channels_for(s), timeout_s,
                          lambda req, t: phone.make_question(req, phone.PhoneSettings(), t))
    if not phone.channels_for(s):
        return {"answer": None, "by": None, "errors": {"phone": "no phone channel is turned on"}}
    chain.approve({"kind": "test", "reason": "a test question from the settings page"})
    return chain.last
