"""The method ladder: do each action without the person's input when the app allows it.

Rungs, per action (docs/SPIKE-phase2.md has the measurements behind them):
  press a control   BM_CLICK for a Win32 button -> UIA Invoke/Toggle/Select -> posted click -> real click
  invoke            BM_CLICK for a Win32 button -> UIA Invoke -> Toggle -> Select (Paint's tool buttons
                    only toggle); never the mouse, so a control with none of them is refused
  select            UIA SelectionItem -> Invoke (Paint's colour swatches are list items that only invoke)
  click a point     posted click (a tap with a pen of the agent's own in WinUI 3 windows, which ignore those:
                    driver/pen.py) -> real click
  type              EM_REPLACESEL for edit controls (one message, so nothing arrives out of order) ->
                    WM_CHAR posted to the scope's input window -> real typing
                    (Chromium/Electron windows in the background go straight to real typing)
  set a value       WM_SETTEXT for a Win32 edit -> UIA ValuePattern -> UIA RangeValue for a number
                    (sliders and spinners)
A control without the UI Automation pattern an action needs is refused with pattern_unsupported,
naming the action to use instead.
  (UI Automation on Win32 controls was seen to bring the app forward for a moment, as on Character Map,
  so a native control gets its own window message first.)
  hotkey            keys posted with modifiers in the target thread's key state -> (real, only if asked)
  drag              button down, moves and up posted to the window under the start, with the left button
                    set in the target thread's key state (in WinUI 3 windows a stroke with the agent's
                    own pen) -> real drag (needed for OLE drag and drop,
                    list and tree views, and drags from one window to another)

The method argument picks how far down the ladder an action may go:
  "background"  never the person's mouse or keyboard; fail instead
  "auto"        background first, real input only when a rung reports that it cannot reach the window
  "input"       real input, for a step that the agent has done without it in this scope and looked at since
                (p["tried"], from the gateway). Any other step is done as with "auto"
Nothing is done twice. The next rung is tried only when the one before it reached nothing: the control has
no such pattern, or the window takes no such message. Once something was sent, a missing answer or an effect
that does not show is told to the agent, which looks and decides (_send). Text that does not show may have
arrived all the same: a message field empties itself when it sends. An app that is not answering is sent
nothing: it would take it when it wakes, on whatever is there by then. Nor is anything sent to a control or
window that is disabled. Windows keeps a person's mouse and keys away from it, but lets messages through.

An app's profile may change the order of the background rungs (order=, from hints.order): a method that
keeps failing in that app is tried after the others. It never adds, removes or skips a rung, and real
input stays last.

Every rung asks the gateway first: p["background_target"](hwnd) before messaging a window, and
p["borrow"]() around any use of the person's mouse or keyboard. A borrow follows their input mode: it
waits until they are idle, brings the window forward, and afterwards puts their cursor and foreground
back. A ForegroundGuard wraps each background attempt and puts the person's foreground window back if
the app grabs it.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from overshoulder.driver import background as bg
from overshoulder.driver import capture, pen, uia
from overshoulder.driver import input as inp
from overshoulder.driver import windows as w
from overshoulder.driver.windows import Rect
from overshoulder.gateway.errors import (
    AppBusy,
    GatewayError,
    NeedsRealInput,
    NoAnswer,
    PatternUnsupported,
    TargetChanged,
    TargetStale,
    TypingMismatch,
    Unavailable,
)
from overshoulder.scope import ScopeError

METHODS = ("auto", "background", "input")
PRESSABLE = {"button", "menuitem", "hyperlink", "splitbutton", "checkbox", "radiobutton", "tabitem", "listitem",
             "treeitem"}
REGION = 90  # half-size of the area checked for a visible change around a posted click
# Posted input is processed asynchronously (Chromium hands it to a renderer process), so the agent is told
# that its text does not show only after the field reads the same for this long.
LANDED_WAIT_S = 2.0
SEEN_WAIT_S = 1.5  # how long a posted click or drag has to show around it; web pages answer late
LOOK_FIRST = ("It was sent once and may have worked, or still be working: look first (observe, screenshot, or "
              "wait_for what it should bring) and send it again only if that shows it did nothing")
DIRECT_FIRST = ("method='input' was not used, because this step can be done without the person's mouse and keyboard. "
                "If a look (observe, find, read or screenshot) shows that it did nothing, the same step with "
                "method='input' uses theirs")
MISMATCH = "mismatch"  # read-back: the field changed, but does not hold the typed text
PATTERNS = {"uia_invoke": "invoke", "uia_toggle": "toggle", "uia_select": "select"}  # rung -> uia function
# What to use instead when a control lacks the patterns an action tries.
INSTEAD = {"invoke": "use click, which can also click its centre", "select": "use click",
           "toggle": "use click or invoke", "focus": "use click"}


class _NotSent(Exception):
    """A background method that reached nothing, so the next one may be tried. Its cause says why."""


@dataclass
class Outcome:
    method: str = ""
    background: bool = True
    attempts: list[dict] = field(default_factory=list)
    guards: list = field(default_factory=list)  # one bg.ForegroundGuard for each thing sent
    note: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def focus(self) -> dict:
        """Whether the app came in front of the person's window, and whether that one is back."""
        stolen = [g.result for g in self.guards if g.result.stolen]
        return {"stolen": True, "restored": stolen[-1].restored} if stolen else {}

    def to_dict(self) -> dict:
        d = {"method": self.method, "background": self.background, "attempts": self.attempts}
        if self.focus:
            d["focus"] = self.focus
        if self.note:
            d["note"] = self.note
        d.update(self.extra)
        return d


class Ladder:
    def __init__(self, scope, p: dict, method: str = "auto", order=None):
        if method not in METHODS:
            raise ValueError(f"method must be one of {METHODS}")
        self.scope = scope
        self.p = p
        self.direct_first = method == "input" and not p.get("tried")
        self.method = "auto" if self.direct_first else method
        self.order = order  # [rung names] -> the same names, maybe reordered; None keeps the ladder's order
        self.out = Outcome()
        self.active = 0  # the window that has its own focus for this action (_own_focus)

    # -- shared pieces ---------------------------------------------------------------------------

    def _guarded(self, hwnd: int, fn):
        # Whether an app may take the foreground depends on Windows' state at that moment (which
        # process is in front, which one got the last input), so the same UIA call can bring an app
        # forward in one run and not the next. Nothing is refused for it: the guard puts the person's
        # window back and the outcome reports what happened.
        guard = bg.ForegroundGuard(hwnd, self.scope)
        self.out.guards.append(guard)
        with guard:
            self.p["abort"]()  # the last thing before it goes out: a panic, or the person in the window
            return fn()

    def _send(self, name: str, hwnd: int, fn, control: int = 0, el=None):
        """Run one background method on a window, or on a control in it that is a window too, once, after the
        gateway's checks. el: the element it is for. _NotSent means that it reached nothing. If something went out and
        nothing says what became of it, NoAnswer ends the action, and so does Unavailable, where a person's mouse and
        keys get no further."""
        if not self._answers(hwnd, bg.ANSWER_S):
            raise AppBusy(f"it has not answered for {bg.ANSWER_S:g} s")
        self._gate()
        try:
            bg.require_open(control or hwnd)
            if uia.greyed_out(el):
                raise bg.Unavailable(bg.GREYED_OUT)
            result = self._guarded(hwnd, fn)
        except (GatewayError, ScopeError, ValueError):  # stopped on the way, or a value the control can't take
            raise
        except bg.Unavailable as e:
            self._attempt(name, False, "unavailable")
            raise Unavailable(f"{name}: not done: {e}") from e
        except (bg.BackgroundUnsupported, uia.COMError, uia.NoPatternInterfaceError) as e:
            self._attempt(name, False, str(e) if isinstance(e, bg.BackgroundUnsupported) else type(e).__name__)
            raise _NotSent(str(e)) from e
        except Exception as e:  # NoAnswer, or an error that nobody expected and that doesn't say how far it got
            if not w.is_window(hwnd):
                return None  # it closed its window, which is an answer
            why = str(e) if isinstance(e, bg.NoAnswer) else f"it broke off ({type(e).__name__}: {e})"
        else:
            if self._took_it(hwnd):
                return result
            why = "the app has stopped answering"
        raise self._no_answer(name, why)

    def _no_answer(self, name: str, why: str) -> NoAnswer:
        self._attempt(name, False, "no answer")
        return NoAnswer(f"{name}: {why}. {LOOK_FIRST}")

    def _answers(self, hwnd: int, timeout_s: float) -> bool:
        """Whether the app takes messages, at the window something goes to and at the scope's own."""
        main = getattr(getattr(self.scope, "binding", None), "hwnd", 0)
        return all(bg.answers(h, timeout_s) for h in dict.fromkeys((hwnd, main)) if h)

    def _took_it(self, hwnd: int) -> bool:
        """Wait until the app answers again after something was sent. A panic or a pause ends the wait."""
        deadline = time.monotonic() + bg.ANSWER_S
        while not self._answers(hwnd, 0.25):
            try:
                self.p["abort"]()
            except Exception:  # what was sent stays sent, so this must not read as if it had been stopped
                return False
            if time.monotonic() >= deadline:
                return False
        return True

    def _shows(self, name: str, top: int, region: Rect, before) -> bool:
        """Whether the area around the action changes within SEEN_WAIT_S, or once the app has done with it: posting
        doesn't wait for the app, so it may have got busy only now."""
        deadline = time.monotonic() + SEEN_WAIT_S
        while True:
            time.sleep(0.25)
            if not self._took_it(top):
                raise self._no_answer(name, "the app has stopped answering")
            if not w.is_shown(top):  # a menu closes when an item is chosen
                return True
            try:
                after = capture.window_image(top, region)
            except Exception:  # the action is done; a picture that fails does not make it a failure
                after = None
            if before is None or after is None:
                return False
            if capture.changed_fraction(before, after) > 0.002:
                return True
            if time.monotonic() >= deadline:
                return False

    def _gate(self) -> None:
        """The gateway's checks again, right before a driver call that changes something (Gateway._gate).
        Without a gateway (unit tests of the ladder alone) the stop check stands in for it. An app may scroll to a
        control that gets the focus, so from then on (p["focused"]) its place is no part of them."""
        (self.p.get("gate") or self.p["abort"])()

    def _attempt(self, name: str, ok: bool, detail: str = "") -> None:
        self.out.attempts.append({"method": name, "ok": ok, **({"detail": detail} if detail else {})})

    def _borrowed(self, b, name: str) -> None:
        self._attempt(name, True)
        self.out.extra["borrow"] = b.report

    def _ordered(self, rungs: list[str]) -> list[str]:
        """The rungs in the order the profile suggests, or as given if the suggestion is not a reordering."""
        if self.order is None or len(rungs) < 2:
            return rungs
        try:
            got = list(self.order(list(rungs)))
        except Exception:  # a hint never fails an action
            return rungs
        return got if sorted(got) == sorted(rungs) else rungs

    def _done(self, name: str, background: bool = True) -> Outcome:
        self.out.method, self.out.background = name, background
        if self.direct_first and background:
            self.out.extra["input"] = DIRECT_FIRST
        return self.out

    def _real_allowed(self) -> bool:
        return self.method in ("auto", "input")

    def _no_background_left(self, why: str) -> None:
        if not self._real_allowed():
            raise NeedsRealInput(f"{why}; this needs the person's mouse or keyboard (method='background')")

    def _scope_in_front(self) -> bool:
        fg = w.foreground()
        try:
            return bool(fg) and self.scope.owns_window(bg.root_of(fg) or fg)
        except Exception:
            return False

    def window_of(self, target) -> int:
        """The top-level window a click on the target goes to: the one the gateway judged it in, so neither a
        dialog over it nor one that has just opened gets the click instead. A bare point the gateway bound to
        no window (a screen scope's) goes to whatever is on top there."""
        if target.hwnd:
            return bg.root_of(target.hwnd) or target.hwnd
        binding = getattr(self.scope, "binding", None)
        x, y = target.point()
        return w.app_window_at(binding.hwnd, x, y) if binding is not None else w.window_at(x, y)

    def focus_window(self, top: int) -> int:
        return bg.input_window(top)

    def _keys_window(self) -> int:
        """Where keys without a target go: the control with the focus in the scope's window, or in the window in front
        if the scope is a screen. 0 if there is none."""
        top = getattr(getattr(self.scope, "binding", None), "hwnd", 0) or w.foreground()
        return self.focus_window(top) if top else 0

    def _judged_window(self) -> int:
        """The window with the focus that the gateway judged the keys for; 0 if it judged none."""
        return (self.p.get("scope_focus") or {}).get("hwnd") or 0

    def _require_same_focus(self) -> None:
        """Right before keys go out: a dialog that has opened since they were judged may have the focus by now."""
        if self._judged_window() and self._keys_window() != self._judged_window():
            raise TargetChanged("the focus moved to another control since the keys were checked; observe again")

    # -- actions ---------------------------------------------------------------------------------

    @staticmethod
    def _window(el) -> int:
        return getattr(el, "root_hwnd", 0) or 0

    @staticmethod
    def _native(el) -> int:
        return (getattr(getattr(el, "info", None), "handle", None) or 0) if el is not None else 0

    def _rungs(self, el, rungs: list[str]) -> Outcome | None:
        """Try a Win32 button message and UIA patterns in turn; None if the control took none of them."""
        native = self._native(el)
        for name in self._ordered(rungs):
            if name == "button_message":  # a background press that leaves the foreground alone
                if self.method == "input" or not native or not bg.is_button(native):
                    continue
                self.p["background_target"](native)
                hwnd, fn = bg.root_of(native) or native, lambda: self._press_button(el, native)
            elif name == "uia_invoke" and uia.takes_a_click(el):
                continue
            else:
                pattern = getattr(uia, PATTERNS[name])  # looked up per call, so a patched uia function is used
                hwnd, fn = self._window(el), lambda f=pattern: f(el)
            try:
                self._send(name, hwnd, fn, native, el)
            except _NotSent:
                continue
            self._attempt(name, True)
            return self._done(name)
        return None

    def _press_button(self, el, hwnd: int) -> None:
        """Windows' own buttons take the focus when they get the message, as from a click. Those of a toolkit such as
        WinForms leave that out, so they get it first."""
        cls, press = w.class_name(hwnd).lower(), bg.click_button
        kind = getattr(el.info, "control_type", None) or ""
        if cls != "button" and bg.give_focus(hwnd, kind, to_press=True):
            self.p["focused"] = True
            try:  # the app has checked and stored what was typed, and may have changed the button with that
                self._gate()
                if judge := self.p.get("judge"):
                    judge()
            except (GatewayError, ScopeError):
                raise
            except Exception as e:  # which must not read as if this method had reached nothing
                raise TargetStale(f"the control could not be checked again ({type(e).__name__}: {e}); observe "
                                  "again") from e
            bg.require_open(hwnd)
            if cls.startswith("windowsforms10.button.") and kind == "Button":
                press = uia.default_action
        press(hwnd)

    def _where_now(self, target):
        """The target in the place that it is in now: an app may scroll to a control that gets the focus."""
        if not self.p.get("focused") or target is None or target.revalidate is None:
            return target
        if (now := target.revalidate()) is None:
            raise TargetStale(f"{target.name!r} is gone; observe again")
        if judge := self.p.get("judge"):
            judge()
        return now

    def invoke(self, el, target=None) -> Outcome:
        done, why = self._rungs(el, ["button_message", "uia_invoke", "uia_toggle", "uia_select"]), ""
        if done is None and target is not None and uia.takes_a_click(el):
            try:
                return self._click_posted(el, self._where_now(target))
            except _NotSent as e:
                why = f", nor a click that is sent to its window ({e})"
        if done is None:
            raise PatternUnsupported(f"this control takes none of Invoke, Toggle or Select through UI "
                                     f"Automation{why}; {INSTEAD['invoke']}")
        return done

    def select(self, el) -> Outcome:
        done = self._rungs(el, ["uia_select", "uia_invoke"])
        if done is None:
            raise PatternUnsupported(f"this control takes neither SelectionItem nor Invoke through UI "
                                     f"Automation; {INSTEAD['select']}")
        return done

    def press(self, el, target, button: str = "left", count: int = 1) -> Outcome:
        """click / double_click / right_click."""
        kind = (target.control_type or "").lower()
        rungs = []
        if button == "left" and count == 1 and self.method != "input":
            native = self._native(el)
            if native and bg.is_button(native):
                rungs.append("button_message")
            if el is not None and kind in PRESSABLE:
                rungs += ["uia_invoke", "uia_toggle", "uia_select"]
        if rungs and (done := self._rungs(el, rungs)) is not None:
            return done
        target = self._where_now(target)
        if self.method != "input":
            try:
                return self._click_posted(el, target, button, count)
            except _NotSent as e:
                self._no_background_left(str(e))
        with self.p["borrow"]() as b:
            self._gate()
            b.check()
            inp.click(*target.point(), button=button, count=count)
        self._borrowed(b, "real_click")
        return self._done("real_click", background=False)

    def _click_posted(self, el, target, button: str = "left", count: int = 1) -> Outcome:
        """Post a click to the window that the target lies in, or tap there with the agent's pen. _NotSent if that one
        takes none."""
        x, y = target.point()
        top = self._shown_in(self.window_of(target), el, menus=count == 1)
        child = bg.deepest_child_at(top, x, y)
        self.p["background_target"](child, menu_of=self._window(el))
        region = Rect(x - REGION, y - REGION, x + REGION, y + REGION)
        before = capture.window_image(top, region)
        name, click = "posted_click", lambda: bg.post_click(top, x, y, button, count)
        if button == "left" and pen.is_for(child):
            name, click = "pen_tap", lambda: pen.tap(top, x, y, count)
        self._send(name, top, click, self._native(el), el)
        return self._posted(name, top, region, before)

    @staticmethod
    def _shown_in(top: int, el, menus: bool = False) -> int:
        """Where posted mouse messages for an element go: to top, the window it was found with, if that one shows
        it. menus: or to the open menu that does, where that is a window which takes them (WinForms)."""
        shown = uia.window_of(el) if el is not None else 0
        if shown in (0, top):
            return top
        if menus and uia.takes_a_click(el):
            return shown
        raise PatternUnsupported("this control is in a list or menu that opened as a window of its own, and a click "
                                 "sent to the app would reach what lies under it; use select or invoke")

    def _posted(self, name: str, top: int, region: Rect, before) -> Outcome:
        """A posted click or drag that went out: whether anything shows around it."""
        seen = self._shows(name, top, region, before)
        self._attempt(name, True, "visible change" if seen else "no visible change")
        if not seen:
            way = "a pen" if name.startswith("pen") else "posted mouse messages"
            self.out.note = (f"no visible change around it. {LOOK_FIRST}. An app can ignore {way}; "
                             "then, after that look, use a ref with invoke or select, or method='input'")
        return self._done(name)

    def drag(self, src, dst, els=()) -> Outcome:
        """Press at src, move to dst, let go there. Both are bound targets the gateway checked; els are their
        elements, if they have some."""
        x0, y0 = src.point()
        x1, y1 = dst.point()
        if self.method != "input":
            top = self.window_of(src)
            if self.window_of(dst) != top:
                why = "the drop point is in another window"
                self._attempt("posted_drag", False, why)
                self._no_background_left(why)
            else:
                for el in els:
                    self._shown_in(top, el)
                child = bg.deepest_child_at(top, x0, y0)
                self.p["background_target"](child)
                self.p["background_target"](bg.deepest_child_at(top, x1, y1))
                region = Rect(min(x0, x1) - REGION, min(y0, y1) - REGION, max(x0, x1) + REGION,
                              max(y0, y1) + REGION)
                before = capture.window_image(top, region)
                name, drag = ("pen_drag", pen.drag) if pen.is_for(child) else ("posted_drag", bg.post_drag)
                try:
                    self._send(name, top, lambda: drag(top, x0, y0, x1, y1, abort=self.p["abort"]))
                    return self._posted(name, top, region, before)
                except _NotSent as e:
                    self._no_background_left(str(e))
        with self.p["borrow"]() as b:
            self._gate()
            b.check()
            inp.drag(x0, y0, x1, y1, abort=b.abort)
        self._borrowed(b, "real_drag")
        return self._done("real_drag", background=False)

    def type_text(self, el, text: str, target=None) -> Outcome:
        if self.method == "input":
            return self._real_type(el, text)
        if el is not None:
            hwnd, why = self._letters_for(el, target)
            if why:
                self._attempt("posted_chars", False, why)
                self._no_background_left(f"posted text goes to whatever has the focus, and {why}")
                return self._real_type(el, text)
        else:
            hwnd = self._judged_window() or self._keys_window()
        if not hwnd:
            self._no_background_left("no window to send keys to")
            return self._real_type(el, text)
        self.p["background_target"](hwnd, typing=True)
        if el is not None and (judge := self.p.get("judge")):
            judge(hwnd)  # only now it is known which window gets them
        if why := self._own_focus(hwnd):
            self._attempt("posted_chars", False, why)
            self._no_background_left(why)
            return self._real_type(el, text)
        before = self._read(el, hwnd)
        # One message (replace_selection) inserts the whole text at the caret, so no character can arrive
        # out of order (posted characters were seen to swap in Windows 11 Notepad: "{x}" read back as
        # "x{}"). Line breaks go as posted characters instead, where Enter keeps its meaning.
        one_message = bg.is_edit_class(hwnd) and "\n" not in text and "\r" not in text
        sends = {"replace_selection": lambda: bg.replace_selection(hwnd, text),
                 "posted_chars": lambda: bg.post_text(hwnd, text, abort=self.p["abort"])}

        def send(name: str):
            self._keep_own_focus(el)
            if el is None:
                self._require_same_focus()
            return sends[name]()

        why = "the app did not accept posted characters"
        for name in self._ordered(["replace_selection", "posted_chars"] if one_message else ["posted_chars"]):
            root = bg.root_of(hwnd) or hwnd
            try:
                self._send(name, root, lambda n=name: send(n), hwnd)
            except _NotSent as e:
                why = str(e)
                continue
            landed = self._wait_landed(el, hwnd, before, text)
            self._attempt(name, landed is not False, _landed_detail(landed))
            if landed is False:
                raise NoAnswer(f"{name}: the field reads as before. {LOOK_FIRST}. An app can ignore posted "
                               "characters; then, after that look, use set_value or method='input'")
            return self._typed(name, landed)
        self._no_background_left(why)
        return self._real_type(el, text)

    def _letters_for(self, el, target) -> tuple[int, str]:
        """(the window that letters for an element go to, ""), or (0, why they might reach another control). It is the
        control itself, or the window in which the app draws it. No other field of the app is meant, nor the app's main
        window, where a letter could press a button."""
        native, top, own = self._native(el), self._window(el), uia.control_window(el)
        if native and bg.is_edit_class(native):
            return native, ""  # it takes them without the focus
        if why := self._not_focused(el, own):
            return 0, why
        if own:  # a box passes the focus on to a control in it, and nobody can tell which one it has drawn itself
            to = bg.letters_to(own)
            return (to, "") if uia.password_rects(to) == [] else (0, "that may be a password field of the window")
        if native == top or w.class_name(top) in bg.HOSTS:
            return self.focus_window(top), ""
        focus, now = bg.focus_of(top), self._where_now(target)
        shown = now is not None and now.rect is not None and not now.rect.empty
        if shown and not (focus and uia.has_focus(el)):
            return bg.deepest_child_at(top, *now.point()), ""
        return focus or top, ""

    def _own_focus(self, hwnd: int) -> str:
        """Have an app take keys that are sent to it behind the person's window, where it drops them otherwise. Returns
        why it doesn't, "" if it does."""
        if not bg.drops_keys(hwnd) or self._scope_in_front():
            return ""
        top = bg.root_of(hwnd) or hwnd
        try:
            taken = self._send("own_focus", top, lambda: self._take_focus(top))
        except _NotSent as e:
            return str(e)
        except NoAnswer as e:  # no key has gone out, so this is no step that was done
            raise AppBusy("it did not answer when it was to take keys behind the person's window") from e
        if not taken:
            return ("this app drops keys unless one of its windows is active, and this one can't be: it is minimized, "
                    "or the person works in another window of the app. set_value with a field's ref needs neither")
        self.active = top
        return ""

    def _take_focus(self, top: int) -> bool:
        """own_focus, which the gateway ends with the lease."""
        return self.p.get("take_focus", bg.own_focus)(top)

    def _keep_own_focus(self, el=None) -> None:
        """Right before the keys go out: the app may have lost its own focus again. While nobody types, Windows can let
        an app come in front as it gets that, and then the guard puts the person's window back. el: the field the keys
        are for. If it has no window of its own, another one in the same window may have the focus."""
        try:
            if self.active and not bg.has_own_focus(self.active) and not self._take_focus(self.active):
                raise bg.BackgroundUnsupported("the app did not stay active behind the person's window")
            if el is not None and not uia.control_window(el) and self._not_there(el):
                uia.give_focus(el)
                if self._not_there(el):
                    raise bg.BackgroundUnsupported("this field did not get the focus")
        except bg.NoAnswer as e:  # no key has gone out
            raise AppBusy("it did not answer when it was to take keys") from e
        self._gate()  # that can have taken a while, with a panic in between

    def _not_there(self, el) -> bool:
        """Whether another control has the focus, as far as that can be known: an app that is active names it, others
        only while they are in front."""
        return not uia.has_focus(el) if self.active else self._scope_in_front() and uia.focus_elsewhere(el)

    def _not_focused(self, el, own: int) -> str:
        """Give an element the focus inside its window. Returns why letters might go to another control all the same, ""
        if they can't. own: the window it is itself, to which they are sent."""
        top = self._window(el)
        if not own and (why := self._own_focus(top)):
            return why
        try:
            self._send("uia_focus", top, lambda: uia.give_focus(el), own, el)
        except _NotSent as e:
            return f"this control did not take it ({type(e.__cause__).__name__})"
        self.p["focused"] = True
        if own:
            return ""
        time.sleep(0.15)
        if why := self._own_focus(top):  # the app may have come in front with that, and the person's window is back
            return why
        if bg.root_of(self.focus_window(top)) != top:
            return "another window of the app has it"
        if not uia.has_focus(el) and (self.p["focus_now"]() or {}).get("password") is not False:
            return "that may be a password field of the window"
        return ""

    def _typed(self, name: str, landed) -> Outcome:
        if landed == MISMATCH:
            raise TypingMismatch("the field changed but does not read back as the typed text (characters may "
                                 "have been lost or reordered); read it and correct it before going on")
        if landed is None:
            self.out.note = ("typed, but the text could not be read back to confirm it; check the result "
                             "(observe/read), and pass ref of the field next time")
        return self._done(name)

    def _real_type(self, el, text: str) -> Outcome:
        # The borrow opens before focusing: focusing can bring the window forward, so the mode must allow
        # it and the person's own foreground must be saved first.
        with self.p["borrow"]() as b:
            if el is not None:
                try:
                    uia.focus(el)
                except bg.NoAnswer as e:
                    raise self._no_answer("uia_focus", str(e)) from e
                except Exception as e:
                    raise PatternUnsupported(f"this control did not take the focus ({type(e).__name__}), so the text "
                                             "would go to another one; use the ref of the field itself") from e
                self.p["focused"] = True
                b.abort()  # the focus can take a while, and they may be back
                inp.pause(0.15, b.abort)
            self._gate()
            fg = b.check()
            if el is not None and self._window(el) not in (0, bg.root_of(fg) or fg):
                raise TargetStale("another window of the app is in front of the target's, and the text would go "
                                  "there; observe again")
            if el is not None and uia.focus_elsewhere(el):
                raise PatternUnsupported("another control kept the focus, and the text would go there; use the ref of "
                                         "the field itself, or click it first")
            inp.type_text(fg, text, abort=b.abort)
        self._borrowed(b, "real_typing")
        return self._done("real_typing", background=False)

    def set_value(self, el, value: str) -> Outcome:
        native = self._native(el)
        edit = bool(native) and bg.is_edit_class(native)
        rungs = ["set_text_message", "uia_value"] if edit else ["uia_value", "uia_range_value"]
        for name in self._ordered(rungs):
            if name == "set_text_message":
                self.p["background_target"](native, typing=True)
                hwnd, fn = bg.root_of(native) or native, lambda: bg.set_text(native, value)
            else:
                setter, arg = uia.set_value, value
                if name == "uia_range_value":  # a slider or spinner takes a number
                    try:
                        setter, arg = uia.set_range_value, float(value)
                    except ValueError:
                        self._attempt(name, False, "not a number")
                        continue
                hwnd, fn = self._window(el), lambda f=setter, a=arg: f(el, a)
            try:
                self._send(name, hwnd, fn, native, el)
            except _NotSent:
                continue
            self._attempt(name, True)
            return self._done(name)
        raise NeedsRealInput("this control takes no value through UI Automation or edit messages; "
                             "focus it and use type instead")

    def hotkey(self, combo: str) -> Outcome:
        if self.method != "input":
            hwnd = self._judged_window() or self._keys_window()
            self.p["background_target"](hwnd)

            def send() -> None:
                self._keep_own_focus()
                self._require_same_focus()
                bg.post_hotkey(hwnd, combo)

            try:
                if why := self._own_focus(hwnd):
                    self._attempt("posted_keys", False, why)
                    raise _NotSent(why)
                self._send("posted_keys", bg.root_of(hwnd) or hwnd, send, hwnd)
                self._attempt("posted_keys", True)
                self.out.note = f"posted to the app's own thread; nothing says whether it did anything. {LOOK_FIRST}"
                return self._done("posted_keys")
            except _NotSent as e:
                self._no_background_left(str(e))
        with self.p["borrow"]() as b:
            self._gate()
            fg = b.check()
            inp.hotkey(fg, combo)
        self._borrowed(b, "real_keys")
        return self._done("real_keys", background=False)

    def give_focus(self, el) -> Outcome:
        """The focus action. An app that drops keys behind the person's window has to be active for this as well."""
        if not uia.control_window(el) and (why := self._own_focus(self._window(el))):
            self._attempt("own_focus", False, why)
        return self.pattern("uia_focus", lambda: uia.give_focus(el), el)

    def pattern(self, name: str, fn, el=None) -> Outcome:
        """toggle / focus through UI Automation on a control, with the foreground guard. One without the pattern is
        refused with pattern_unsupported."""
        try:
            result = self._send(name, self._window(el), fn, uia.control_window(el), el)
        except _NotSent as e:
            if not isinstance(e.__cause__, uia.NoPatternInterfaceError):
                raise GatewayError(f"the control refused {name} ({type(e.__cause__).__name__}: {e})") from e
            action = name.removeprefix("uia_")
            raise PatternUnsupported(f"this control has no {action.capitalize()} pattern in UI Automation; "
                                     f"{INSTEAD.get(action, 'use click')}") from e
        self._attempt(name, True)
        out = self._done(name)
        if result is not None:
            out.extra["result"] = result
        return out

    # -- read-back -------------------------------------------------------------------------------

    def _wait_landed(self, el, hwnd: int, before: str | None, text: str):
        """Poll read-back until the text is there or cannot be read. Nothing yet, or only part of it
        (MISMATCH), is concluded only at the deadline: slow apps take characters in over time."""
        deadline = time.monotonic() + LANDED_WAIT_S
        while True:
            time.sleep(0.15)
            landed = _landed(before, self._read(el, hwnd), text)
            if landed is True or landed is None or time.monotonic() >= deadline:
                return landed

    @staticmethod
    def _read(el, hwnd: int) -> str | None:
        """Text of the target, for proving whether typing landed; None if it cannot be read."""
        try:
            if el is not None:
                got = uia.read(el)
            else:
                from pywinauto.uia_element_info import UIAElementInfo
                got = uia.read(uia.Element("", UIAElementInfo(hwnd), hwnd, 0))
            parts = [x for x in (got.get("text"), got.get("value")) if isinstance(x, str)]
            # An empty document reads as "", which is real read-back, not "unreadable".
            return "\n".join(parts) if parts else None
        except Exception:
            return None


def _landed(before: str | None, after: str | None, text: str):
    """True if the text arrived; False if the field reads as before; MISMATCH if it changed but does not hold the
    text; None if it cannot be read."""
    if before is None or after is None:
        return None
    # Controls give a line break back in their own way, whichever way it was typed.
    was, now, end = (s.replace("\r\n", "\n").replace("\r", "\n") for s in (before, after, text))
    end = end[-40:]
    if end and now.count(end) > was.count(end):
        return True
    return False if after == before else MISMATCH


def _landed_detail(landed) -> str:
    return {True: "read back", False: "the field reads as before", None: "could not read back",
            MISMATCH: "read-back differs from the typed text"}[landed]
