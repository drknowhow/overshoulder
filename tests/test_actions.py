import contextlib
import subprocess
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from _ctypes import COMError  # noqa: E402

from pywinauto.uia_defines import NoPatternInterfaceError  # noqa: E402

from overshoulder import actions as A  # noqa: E402
from overshoulder.driver import background as bg  # noqa: E402
from overshoulder.driver.windows import Rect  # noqa: E402
from overshoulder.gateway.core import Target  # noqa: E402
from overshoulder.gateway.errors import (  # noqa: E402
    NoAnswer,
    PatternUnsupported,
    TargetChanged,
    TargetStale,
    Unavailable,
)
from overshoulder.scope import OutOfScope  # noqa: E402


class FakeScope:
    kind = "window"

    class binding:  # noqa: N801
        hwnd = 0x10
        pid = 1
        process = "app.exe"

    def owns_window(self, h):
        return True


class Calls(list):
    def hook(self, name, ret=None):
        def f(*a, **k):
            self.append(name)
            return ret
        return f


class FakeBorrow:
    """Stands in for the gateway's Borrow: records when it opens, checks and closes."""

    def __init__(self, calls):
        self.calls, self.report = calls, {"mode": "full", "waited_s": 0.0}
        calls.append("borrow")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.calls.append("borrow_end")
        return False

    def check(self):
        self.calls.append("real_input")
        return 0x10

    def abort(self):
        pass


@pytest.fixture
def env(monkeypatch):
    calls = Calls()
    p = {"abort": lambda: None, "borrow": lambda: FakeBorrow(calls),
         "background_target": calls.hook("background_target"), "scope_focus": {"hwnd": 0x20, "type": "Document"},
         "tried": True}
    monkeypatch.setattr(A.uia, "_focus_quietly", lambda el: False)
    monkeypatch.setattr(A.w, "app_window_at", lambda main, x, y: main)
    monkeypatch.setattr(A.w, "is_shown", lambda h: True)
    monkeypatch.setattr(A.w, "closed_to_input", lambda h: 0)
    monkeypatch.setattr(A.bg, "deepest_child_at", lambda top, x, y: 0x30)
    monkeypatch.setattr(A.bg, "thread_focus", lambda top: 0x20)
    monkeypatch.setattr(A.bg, "input_window", lambda top: 0x20)
    monkeypatch.setattr(A.capture, "window_image", lambda h, r=None: None)
    monkeypatch.setattr(A.inp, "click", calls.hook("real_click"))
    monkeypatch.setattr(A.inp, "type_text", calls.hook("real_typing"))
    monkeypatch.setattr(A.inp, "hotkey", calls.hook("real_keys"))
    monkeypatch.setattr(A.time, "sleep", lambda s: None)
    monkeypatch.setattr(A.bg, "is_chromium", lambda h: False)
    monkeypatch.setattr(A.uia, "password_rects", lambda h: [])
    monkeypatch.setattr(A.bg, "answers", lambda h, timeout_s=None: True)
    monkeypatch.setattr(A, "LANDED_WAIT_S", 0.0)

    class NoGuard:
        def __init__(self, hwnd, scope):
            self.result = bg.GuardResult()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

    monkeypatch.setattr(A.bg, "ForegroundGuard", NoGuard)
    return calls, p


POINT = Target("point", x=50, y=60)


def test_background_click_posts_and_never_uses_real_input(env, monkeypatch):
    calls, p = env
    monkeypatch.setattr(A.bg, "post_click", calls.hook("posted_click"))
    monkeypatch.setattr(A.bg, "is_chromium", lambda h: False)
    out = A.Ladder(FakeScope(), p, "background").press(None, POINT).to_dict()
    assert out["method"] == "posted_click" and out["background"]
    assert "real_input" not in calls and "real_click" not in calls
    assert calls.count("posted_click") == 1


def test_unreachable_window_falls_back_to_real_click_only_in_auto(env, monkeypatch):
    calls, p = env

    def unsupported(*a, **k):
        raise bg.BackgroundUnsupported("CoreWindow ignores posted mouse input")

    monkeypatch.setattr(A.bg, "post_click", unsupported)
    with pytest.raises(A.NeedsRealInput):
        A.Ladder(FakeScope(), p, "background").press(None, POINT)
    assert "real_click" not in calls
    out = A.Ladder(FakeScope(), p, "auto").press(None, POINT).to_dict()
    assert out["method"] == "real_click" and not out["background"]
    assert calls.index("real_input") < calls.index("real_click")


@pytest.mark.parametrize("chromium", [True, False])
def test_a_click_that_changes_nothing_visible_is_not_sent_again(env, monkeypatch, chromium):
    calls, p = env
    monkeypatch.setattr(A.bg, "post_click", calls.hook("posted_click"))
    monkeypatch.setattr(A.bg, "is_chromium", lambda h: chromium)
    out = A.Ladder(FakeScope(), p, "auto").press(None, POINT).to_dict()
    assert calls.count("posted_click") == 1 and "real_click" not in calls
    assert "look first" in out["note"]


def _error(hresult):
    def fails(*a, **k):
        raise COMError(hresult - (1 << 32), "text", (None,) * 5)
    return fails


class Wrapped:
    """A control whose patterns fail with this error code when they are used."""

    def __init__(self, hresult):
        fails = _error(hresult)
        self.iface_invoke = self.iface_toggle = self.iface_selection_item = self.iface_value = self
        self.Invoke = self.Toggle = self.Select = self.SetValue = fails

    @property
    def iface_range_value(self):
        raise NoPatternInterfaceError


# A time-out, a broken connection, a control gone during the call, an error that says nothing, and one in its own code.
NO_PROPER_ANSWER = [0x80131505, 0x800706BE, 0x80040201, 0x80004005, 0x80020009]
# What a .NET app also says when the button's own code raised, for which it had to run first.
RAN_AND_FAILED = [0x80131509, 0x80070005, 0x80070057, 0x80131515, 0x80004001, 0x80004002]


@pytest.mark.parametrize("hresult", NO_PROPER_ANSWER + RAN_AND_FAILED)
def test_nothing_follows_a_press_that_may_have_worked(env, monkeypatch, hresult):
    calls, p = env
    monkeypatch.setattr(A.bg, "post_click", calls.hook("posted_click"))
    monkeypatch.setattr(A.uia, "_wrapper", lambda el: Wrapped(hresult))
    monkeypatch.setattr(A.w, "is_window", lambda h: True)
    button = Target("element", rect=Rect(0, 0, 10, 10), control_type="Button", name="Send")
    monkeypatch.setattr(A.uia, "toggle", calls.hook("uia_toggle"))
    for act in (lambda b: b.invoke(object()), lambda b: b.press(object(), button), lambda b: b.select(object())):
        with pytest.raises(NoAnswer, match="sent once.*look first"):
            act(A.Ladder(FakeScope(), p, "auto"))
    assert not {"uia_toggle", "posted_click", "real_click"} & set(calls)


@pytest.mark.parametrize("hresult, left", [*((h, NoAnswer) for h in NO_PROPER_ANSWER),
                                           *((h, A.NeedsRealInput) for h in RAN_AND_FAILED)])
def test_a_value_that_was_refused_leaves_the_next_method_free(env, monkeypatch, hresult, left):
    calls, p = env
    monkeypatch.setattr(A.uia, "_wrapper", lambda el: Wrapped(hresult))
    monkeypatch.setattr(A.w, "is_window", lambda h: True)
    with pytest.raises(left):
        A.Ladder(FakeScope(), p, "auto").set_value(object(), "5")


@pytest.mark.parametrize("act", [
    lambda L: L.invoke(object()), lambda L: L.select(object()), lambda L: L.set_value(object(), "5"),
    lambda L: L.press(object(), Target("element", rect=Rect(0, 0, 10, 10), control_type="Button"))])
def test_a_control_that_says_it_takes_no_input_now_is_left_alone(env, monkeypatch, act):
    """Greyed out, or a field that can only be read. No other method may get past that."""
    calls, p = env
    monkeypatch.setattr(A.bg, "post_click", calls.hook("posted_click"))
    monkeypatch.setattr(A.uia, "_wrapper", lambda el: Wrapped(0x80040200))
    with pytest.raises(Unavailable, match="greyed out.*only be read"):
        act(A.Ladder(FakeScope(), p, "auto"))
    assert not {"posted_click", "borrow"} & set(calls)


@pytest.mark.parametrize("hresult", [0x80040204, 0x80010001])
def test_a_control_that_refused_leaves_the_next_method_free(env, monkeypatch, hresult):
    calls, p = env
    monkeypatch.setattr(A.uia, "_wrapper", lambda el: Wrapped(hresult))
    monkeypatch.setattr(A.uia, "toggle", calls.hook("uia_toggle"))
    assert A.Ladder(FakeScope(), p, "background").invoke(object()).to_dict()["method"] == "uia_toggle"


def test_no_other_method_follows_an_error_that_nobody_expected(env, monkeypatch):
    """It doesn't say whether something had gone out by then."""
    calls, p = env

    def breaks_off(*a, **k):
        raise OSError("access violation")

    monkeypatch.setattr(A.uia, "invoke", breaks_off)
    monkeypatch.setattr(A.uia, "toggle", calls.hook("uia_toggle"))
    monkeypatch.setattr(A.w, "is_window", lambda h: True)
    with pytest.raises(NoAnswer, match="broke off .OSError: access violation.*sent once.*look first"):
        A.Ladder(FakeScope(), p, "auto").invoke(object())
    monkeypatch.setattr(A.bg, "post_text", breaks_off)
    with pytest.raises(NoAnswer, match="broke off"):
        A.Ladder(FakeScope(), p, "auto").type_text(None, "abc")
    assert not {"uia_toggle", "borrow", "real_typing"} & set(calls)


def test_a_press_that_closed_its_window_is_an_answer(env, monkeypatch):
    _, p = env
    monkeypatch.setattr(A.uia, "_wrapper", lambda el: Wrapped(0x80040201))
    monkeypatch.setattr(A.w, "is_window", lambda h: False)
    assert A.Ladder(FakeScope(), p, "background").invoke(object()).to_dict()["method"] == "uia_invoke"


def test_the_last_look_is_right_before_something_is_sent(monkeypatch):
    """The checks of the gateway take a while, and so does getting ready to put the person's window back."""
    order = []
    monkeypatch.setattr(A.bg, "answers", lambda *a: True)
    monkeypatch.setattr(A.bg, "require_open", lambda hwnd: None)
    ladder = A.Ladder(None, {"gate": lambda: order.append("gate"), "abort": lambda: order.append("abort")})
    ladder._send("try", 1, lambda: order.append("sent"))
    assert order[:3] == ["gate", "abort", "sent"]


def test_ui_automation_is_used_from_any_thread():
    """pywinauto sets COM up for use from any thread unless comtypes was imported before it; then it only warns."""
    code = "import sys, overshoulder.server; print(sys.coinit_flags)"
    out = subprocess.run([sys.executable, "-W", "error::UserWarning", "-c", code], capture_output=True, text=True)
    assert out.stdout.strip() == "0", out.stderr[-400:]


def test_a_toggle_whose_new_state_cannot_be_read_still_happened(monkeypatch):
    class Box:
        toggled = 0

        def Toggle(self):
            self.toggled += 1

        CurrentToggleState = property(_error(0x80040201))

    box = Box()
    box.iface_toggle = box
    monkeypatch.setattr(A.uia, "_wrapper", lambda el: box)
    assert A.uia.toggle(object()) is None and box.toggled == 1


def test_a_click_that_broke_off_half_way_is_not_sent_again(monkeypatch):
    posted = []

    def post(hwnd, msg, wparam, lparam):
        posted.append(msg)
        return msg != bg.WM_LBUTTONUP

    monkeypatch.setattr(bg, "_is_held", lambda key: False)
    monkeypatch.setattr(bg, "user32", type("U", (), {"PostMessageW": staticmethod(post)}))
    monkeypatch.setattr(bg, "deepest_child_at", lambda top, x, y: top)
    monkeypatch.setattr(bg, "_client_lparam", lambda h, x, y: 0)
    monkeypatch.setattr(bg, "_takes_the_keys", lambda h: None)
    with pytest.raises(bg.NoAnswer):
        bg.post_click(0x10, 5, 5)
    monkeypatch.setattr(bg, "user32", type("U", (), {"PostMessageW": staticmethod(lambda *a: False)}))
    with pytest.raises(bg.BackgroundUnsupported):  # nothing got there: the next method may try
        bg.post_click(0x10, 5, 5)


def test_an_error_after_the_action_does_not_read_as_if_it_had_failed(tmp_path):
    from test_gateway import FakeScope as Scope
    from test_gateway import ok_checks

    from overshoulder.gateway.core import gateway_for_tests
    g = gateway_for_tests(tmp_path, checks=ok_checks(), scope_factory=lambda spec: Scope())
    token = g.registry.add("agent-a", window="allow")
    lease = g.acquire(token, "window:16")["lease_id"]

    def verify(t, p, r):
        raise OSError("no picture")

    with pytest.raises(NoAnswer, match="sent once.*no picture.*look"):
        g.run(token, lease, "click", lambda t, p: {}, target=POINT, verify=verify)


def test_text_stopped_on_the_way_says_that_part_of_it_is_in(monkeypatch):
    from overshoulder.driver import input as inp
    from overshoulder.gateway.errors import Paused

    def stop_after(n):
        seen = iter([None] * n)

        def abort():
            try:
                next(seen)
            except StopIteration:
                raise Paused("driving is paused: operator pause") from None
        return abort

    monkeypatch.setattr(bg, "_post", lambda *a: None)
    monkeypatch.setattr(inp, "send", lambda events: None)
    monkeypatch.setattr(inp, "require_foreground", lambda *a: None)
    for typing in (lambda abort: bg.post_text(0x10, "abc", abort=abort, delay=0),
                   lambda abort: inp.type_text(0x10, "abc", per_char_delay=0, abort=abort, key_state=lambda vk: 0)):
        with pytest.raises(Paused, match="read the field before typing again"):
            typing(stop_after(2))
        with pytest.raises(Paused) as e:
            typing(stop_after(0))
        assert "read the field" not in str(e.value)


def test_pressable_element_uses_uia_patterns_first(env, monkeypatch):
    calls, p = env
    monkeypatch.setattr(A.uia, "invoke", calls.hook("uia_invoke"))
    monkeypatch.setattr(A.bg, "post_click", calls.hook("posted_click"))
    target = Target("element", rect=Rect(0, 0, 10, 10), control_type="Button", name="OK")
    out = A.Ladder(FakeScope(), p, "background").press(object(), target).to_dict()
    assert out["method"] == "uia_invoke" and calls == ["uia_invoke"]


def _no_pattern(*a, **k):
    raise NoPatternInterfaceError()


def test_invoke_falls_back_to_toggle_and_select_then_refuses(env, monkeypatch):
    calls, p = env
    monkeypatch.setattr(A.uia, "invoke", _no_pattern)
    monkeypatch.setattr(A.uia, "toggle", calls.hook("uia_toggle", "1"))
    out = A.Ladder(FakeScope(), p, "background").invoke(object()).to_dict()
    assert out["method"] == "uia_toggle"
    assert [a["method"] for a in out["attempts"]] == ["uia_invoke", "uia_toggle"]
    monkeypatch.setattr(A.uia, "toggle", _no_pattern)
    monkeypatch.setattr(A.uia, "select", _no_pattern)
    with pytest.raises(PatternUnsupported, match="use click"):
        A.Ladder(FakeScope(), p, "auto").invoke(object())
    assert "real_click" not in calls  # invoke never reaches for the mouse


@pytest.mark.parametrize("method", ["input", "auto", "background"])
def test_invoke_clicks_a_menu_item_only_in_the_background(env, monkeypatch, method):
    """The gateway has not checked what lies at that point of the screen, as it does for a click."""
    calls, p = env
    monkeypatch.setattr(A.uia, "takes_a_click", lambda el: True)
    monkeypatch.setattr(A.uia, "window_of", lambda el: 0x10)
    monkeypatch.setattr(A.uia, "toggle", _no_pattern)
    monkeypatch.setattr(A.uia, "select", _no_pattern)
    monkeypatch.setattr(A.bg, "post_click", calls.hook("posted_click"))
    assert A.Ladder(FakeScope(), p, method).invoke(NativeEl(0), BUTTON).method == "posted_click"

    def takes_none(*a):
        raise bg.BackgroundUnsupported("it takes no posted click")

    monkeypatch.setattr(A.bg, "post_click", takes_none)
    with pytest.raises(PatternUnsupported, match="takes no posted click.*use click"):
        A.Ladder(FakeScope(), p, method).invoke(NativeEl(0), BUTTON)
    assert "borrow" not in calls and "real_click" not in calls


def test_select_falls_back_to_invoke(env, monkeypatch):
    calls, p = env
    monkeypatch.setattr(A.uia, "select", _no_pattern)
    monkeypatch.setattr(A.uia, "invoke", calls.hook("uia_invoke"))
    assert A.Ladder(FakeScope(), p, "background").select(object()).to_dict()["method"] == "uia_invoke"


def test_a_missing_pattern_is_refused_with_a_code_not_raised_raw(env):
    calls, p = env
    with pytest.raises(PatternUnsupported) as e:
        A.Ladder(FakeScope(), p, "background").pattern("uia_toggle", _no_pattern)
    assert e.value.code == "pattern_unsupported" and "Toggle" in str(e.value)


def test_patterns_go_through_the_interface_so_a_missing_one_is_refused(env, monkeypatch):
    calls, p = env

    class ListItem:  # like pywinauto's ListItemWrapper: no toggle() method, and no Toggle pattern
        @property
        def iface_toggle(self):
            raise NoPatternInterfaceError()

    monkeypatch.setattr(A.uia, "_wrapper", lambda el: ListItem())
    with pytest.raises(PatternUnsupported):
        A.Ladder(FakeScope(), p, "background").pattern("uia_toggle", lambda: A.uia.toggle(object()))


def test_set_value_sets_a_slider_through_range_value(env, monkeypatch):
    calls, p = env
    monkeypatch.setattr(A.bg, "is_edit_class", lambda h: False)
    monkeypatch.setattr(A.uia, "set_value", _no_pattern)
    got = []
    monkeypatch.setattr(A.uia, "set_range_value", lambda el, v: got.append(v))
    out = A.Ladder(FakeScope(), p, "background").set_value(object(), "12").to_dict()
    assert out["method"] == "uia_range_value" and got == [12.0]
    with pytest.raises(A.NeedsRealInput):  # not a number: no rung takes it
        A.Ladder(FakeScope(), p, "background").set_value(object(), "large")

    def out_of_range(el, v):
        raise ValueError("99 is outside this control's range, 1 to 30")

    monkeypatch.setattr(A.uia, "set_range_value", out_of_range)
    with pytest.raises(ValueError, match="1 to 30"):
        A.Ladder(FakeScope(), p, "background").set_value(object(), "99")


def test_typing_posts_chars_to_the_scopes_focus_window(env, monkeypatch):
    calls, p = env
    sent = []
    monkeypatch.setattr(A.bg, "post_text", lambda h, text, abort=None: sent.append((h, text)))
    reads = iter(["hello", "hello world"])
    monkeypatch.setattr(A.Ladder, "_read", staticmethod(lambda el, h: next(reads)))
    out = A.Ladder(FakeScope(), p, "background").type_text(None, " world").to_dict()
    assert sent == [(0x20, " world")] and out["method"] == "posted_chars"
    assert "real_input" not in calls


@pytest.mark.parametrize("method", ["background", "auto"])
def test_text_that_does_not_show_is_not_typed_again(env, monkeypatch, method):
    calls, p = env
    monkeypatch.setattr(A.bg, "post_text", calls.hook("posted_chars"))
    monkeypatch.setattr(A.bg, "is_edit_class", lambda h: False)
    monkeypatch.setattr(A.Ladder, "_read", staticmethod(lambda el, h: "unchanged"))
    with pytest.raises(NoAnswer, match="sent once.*look first.*method='input'"):
        A.Ladder(FakeScope(), p, method).type_text(None, "abc")
    assert calls.count("posted_chars") == 1 and "real_typing" not in calls


def test_typing_goes_on_to_real_keys_when_the_window_takes_no_messages(env, monkeypatch):
    calls, p = env

    def refused(*a, **k):
        raise bg.BackgroundUnsupported("takes no message")

    monkeypatch.setattr(A.bg, "post_text", refused)
    with pytest.raises(A.NeedsRealInput):
        A.Ladder(FakeScope(), p, "background").type_text(None, "abc")
    assert A.Ladder(FakeScope(), p, "auto").type_text(None, "abc").method == "real_typing"


class Field:
    """A text field that UI Automation gives, which is no Win32 one."""
    root_hwnd = 0x10
    info = None


def _no_focus(el):
    raise COMError(0x80131509 - 2**32, "", (None, None, None, 0, None))


@pytest.mark.parametrize("why", ["no focus", "focus in a dialog", "perhaps a password"])
def test_text_is_posted_only_when_the_field_has_the_focus(env, monkeypatch, why):
    """Posted characters go to whatever has it, so without it the text takes the way that checks it: real keys."""
    calls, p = env
    p["focus_now"] = lambda: {"password": None if why == "perhaps a password" else False}
    monkeypatch.setattr(A.bg, "post_text", calls.hook("posted_chars"))
    monkeypatch.setattr(A.uia, "focus", _no_focus if why == "no focus" else lambda el: None)
    monkeypatch.setattr(A.uia, "has_focus", lambda el: False)
    monkeypatch.setattr(A.bg, "root_of", lambda h: 0x77 if why == "focus in a dialog" else 0x10)
    with pytest.raises(A.NeedsRealInput):
        A.Ladder(FakeScope(), p, "background").type_text(Field(), "abc")
    monkeypatch.setattr(A.uia, "focus", lambda el: None)
    monkeypatch.setattr(A.Ladder, "_real_type", calls.hook("real"))
    A.Ladder(FakeScope(), p, "auto").type_text(Field(), "abc") if why != "no focus" else None
    assert "posted_chars" not in calls


@pytest.mark.parametrize("el, focus, says_so, goes_to", [
    ("control", 0, False, 0x40),  # the person's window is in front again, and the app has no focus any more
    ("control", 0x20, True, 0x40),
    ("control", 0x41, False, 0x41),  # the field inside a combo box
    ("drawn", 0, False, 0x30),
    ("drawn", 0x20, False, 0x30),
    ("drawn", 0x31, False, 0x30),
    ("drawn", 0x20, True, 0x20),
    ("nowhere", 0, False, 0x10),
    ("window", 0, False, 0x20),  # as when no ref is given
    ("in a browser", 0, False, 0x20)])
def test_letters_go_to_the_control_they_are_for(env, monkeypatch, el, focus, says_so, goes_to):
    """And not to the only text field of the window or, where a letter could press a button, to the window itself."""
    calls, p = env
    sent = []
    p["focus_now"] = lambda: {"password": False}
    monkeypatch.setattr(A.bg, "post_text", lambda h, text, abort=None: sent.append(h))
    monkeypatch.setattr(A.bg, "root_of", lambda h: 0x10)
    monkeypatch.setattr(A.bg, "thread_focus", lambda top: focus)
    monkeypatch.setattr(A.bg.user32, "IsChild", lambda parent, h: h == parent + 1)
    monkeypatch.setattr(A.w, "class_name", lambda h: "Chrome_WidgetWin_1" if el == "in a browser" else "Any")
    monkeypatch.setattr(A.uia, "give_focus", lambda el: None)
    monkeypatch.setattr(A.uia, "has_focus", lambda el: says_so)
    monkeypatch.setattr(A.Ladder, "_read", staticmethod(lambda el, h: None))
    rect = Rect(0, 0, 0, 0) if el == "nowhere" else Rect(5, 5, 25, 15)
    of = {"control": NativeEl(0x40), "window": NativeEl(0x10)}.get(el, Field())
    A.Ladder(FakeScope(), p, "background").type_text(of, "x", Target("element", rect=rect))
    assert sent == [goes_to]


@pytest.mark.parametrize("password", [[Rect(5, 5, 25, 15)], None])
def test_letters_for_a_box_do_not_go_where_a_password_may_be(env, monkeypatch, password):
    """The box has passed the focus on to a field in it, or draws one."""
    calls, p = env
    monkeypatch.setattr(A.bg, "post_text", calls.hook("posted_chars"))
    monkeypatch.setattr(A.bg, "root_of", lambda h: 0x10)
    monkeypatch.setattr(A.uia, "give_focus", lambda el: None)
    monkeypatch.setattr(A.uia, "password_rects", lambda h: password)
    with pytest.raises(A.NeedsRealInput, match="may be a password field"):
        A.Ladder(FakeScope(), p, "background").type_text(NativeEl(0x40), "abc", BUTTON)
    assert "posted_chars" not in calls


def test_letters_are_judged_by_the_window_that_gets_them(env, monkeypatch):
    calls, p = env
    asked = []

    def judge(hwnd):
        asked.append(hwnd)
        raise TargetChanged("changed")

    monkeypatch.setattr(A.bg, "root_of", lambda h: 0x10)
    monkeypatch.setattr(A.uia, "give_focus", lambda el: None)
    p["judge"] = judge
    with pytest.raises(TargetChanged):
        A.Ladder(FakeScope(), p, "auto").type_text(NativeEl(0x40), "x")
    assert asked == [0x40] and not MUTATIONS & set(calls) and "borrow" not in calls


@pytest.mark.parametrize("own, is_one", [(0x40, True), (0x10, False), (0x50, False), (0x60, False), (None, False)])
def test_a_control_that_is_a_window_is_known(monkeypatch, own, is_one):
    """The window itself is none, nor an open list, which is a window of its own, nor the page in a browser."""
    monkeypatch.setattr(A.bg, "root_of", lambda h: 0x50 if h == 0x50 else 0x10)
    monkeypatch.setattr(A.bg, "is_chromium", lambda h: h == 0x60)
    assert A.uia.control_window(NativeEl(own)) == (own if is_one else 0)
    assert A.uia.control_window(Field()) == A.uia.control_window(None) == 0


@pytest.mark.parametrize("own, focusable, inside, quietly, ways", [
    (0x40, True, True, True, ["inside"]), (0x40, True, False, True, ["inside", "quietly"]),
    (0x40, True, bg.BackgroundUnsupported("no"), True, ["inside", "quietly"]),
    (0x40, False, True, True, ["quietly"]), (0, True, True, True, ["quietly"]),
    (0, True, True, False, ["quietly", "in front"])])
def test_the_focus_moves_inside_the_app_where_it_can(monkeypatch, own, focusable, inside, quietly, ways):
    """The last way brings the app in front. It is for what offers no other."""
    el, went = NativeEl(own), []
    el.info.element = type("E", (), {"CurrentIsKeyboardFocusable": focusable})

    def give(hwnd, kind):
        went.append("inside")
        if isinstance(inside, Exception):
            raise inside
        return inside

    monkeypatch.setattr(A.uia, "control_window", lambda e: own)
    monkeypatch.setattr(A.uia, "_focus_quietly", lambda e: went.append("quietly") or quietly)
    monkeypatch.setattr(A.uia, "focus", lambda e: went.append("in front"))
    monkeypatch.setattr(A.bg, "give_focus", give)
    A.uia.give_focus(el)
    assert went == ways


def test_real_keys_need_the_fields_own_window_in_front(env, monkeypatch):
    calls, p = env
    monkeypatch.setattr(A.uia, "focus", lambda el: None)
    monkeypatch.setattr(A.bg, "root_of", lambda h: 0x77)  # a dialog of the app has opened
    with pytest.raises(TargetStale, match="another window"):
        A.Ladder(FakeScope(), p, "input").type_text(Field(), "abc")
    monkeypatch.setattr(A.uia, "focus", _no_focus)
    with pytest.raises(PatternUnsupported, match="focus"):
        A.Ladder(FakeScope(), p, "input").type_text(Field(), "abc")
    assert "real_typing" not in calls


def test_the_gate_knows_that_a_field_has_got_the_focus_for_real_keys(env, monkeypatch):
    """The app may have scrolled to it, so it may be in another place than when it was approved."""
    calls, p = env
    seen = []
    p["gate"] = lambda: seen.append(p.get("focused"))
    monkeypatch.setattr(A.uia, "focus", lambda el: None)
    monkeypatch.setattr(A.bg, "root_of", lambda h: 0x10)
    A.Ladder(FakeScope(), p, "input").type_text(Field(), "abc")
    assert seen == [True] and "real_typing" in calls


def test_slow_app_is_given_time_before_concluding_nothing_arrived(env, monkeypatch):
    calls, p = env
    monkeypatch.setattr(A.bg, "post_text", calls.hook("posted_chars"))
    monkeypatch.setattr(A, "LANDED_WAIT_S", 5.0)
    reads = iter(["x = 1", "x = 1", "x = 1", "x = 1y = 2"])
    monkeypatch.setattr(A.Ladder, "_read", staticmethod(lambda el, h: next(reads)))
    out = A.Ladder(FakeScope(), p, "auto").type_text(None, "y = 2").to_dict()
    assert out["method"] == "posted_chars" and "real_typing" not in calls


def test_typing_never_double_types_when_read_back_is_unavailable(env, monkeypatch):
    calls, p = env
    monkeypatch.setattr(A.bg, "post_text", calls.hook("posted_chars"))
    monkeypatch.setattr(A.Ladder, "_read", staticmethod(lambda el, h: None))
    out = A.Ladder(FakeScope(), p, "auto").type_text(None, "abc").to_dict()
    assert out["method"] == "posted_chars" and "real_typing" not in calls


def test_typing_checks_the_target_window_as_a_typing_target(env, monkeypatch):
    calls, p = env
    seen = []
    p["background_target"] = lambda h, typing=False: seen.append((h, typing))
    monkeypatch.setattr(A.bg, "post_text", lambda *a, **k: None)
    monkeypatch.setattr(A.Ladder, "_read", staticmethod(lambda el, h: None))
    A.Ladder(FakeScope(), p, "background").type_text(None, "x")
    assert seen == [(0x20, True)]


def test_hotkey_is_posted_and_never_retried_with_real_keys(env, monkeypatch):
    calls, p = env
    monkeypatch.setattr(A.bg, "post_hotkey", calls.hook("posted_keys"))
    out = A.Ladder(FakeScope(), p, "auto").hotkey("ctrl+s").to_dict()
    assert out["method"] == "posted_keys" and "real_keys" not in calls


@pytest.mark.parametrize("method", ["background", "auto"])
@pytest.mark.parametrize("keys", ["hotkey", "posted_chars", "replace_selection"])
def test_keys_are_not_sent_once_the_focus_has_moved(env, monkeypatch, keys, method):
    """They were judged for the control that had it; a dialog that has just opened may have it now."""
    calls, p = env
    monkeypatch.setattr(A.bg, "is_edit_class", lambda h: keys == "replace_selection")
    for name in ("post_hotkey", "post_text", "replace_selection"):
        monkeypatch.setattr(A.bg, name, calls.hook("sent"))
    monkeypatch.setattr(A.Ladder, "_read", staticmethod(lambda el, h: None))
    ladder = A.Ladder(FakeScope(), p, method)
    act = (lambda: ladder.hotkey("space")) if keys == "hotkey" else (lambda: ladder.type_text(None, "abc"))
    p["gate"] = lambda: monkeypatch.setattr(A.bg, "input_window", lambda top: 0x44)  # during the last checks
    with pytest.raises(TargetChanged, match="focus moved to another control"):
        act()
    assert not {"sent", "borrow", "real_keys", "real_typing"} & set(calls)
    monkeypatch.setattr(A.bg, "input_window", lambda top: 0x20)
    del p["gate"]
    act()
    assert calls.count("sent") == 1


@pytest.mark.parametrize("keys", ["hotkey", "type"])
def test_keys_in_a_screen_scope_go_to_the_window_in_front(env, monkeypatch, keys):
    """To the control in it that takes them. They were judged for that one, so another window that has come in front
    since gets none."""
    calls, p = env
    front, sent = [0x10], []
    monkeypatch.setattr(FakeScope, "binding", None)
    monkeypatch.setattr(A.w, "foreground", lambda: front[0])
    monkeypatch.setattr(A.bg, "input_window", lambda top: {0x10: 0x20, 0x11: 0x21}.get(top, top))
    monkeypatch.setattr(A.bg, "post_text", lambda h, text, abort=None: sent.append(h))
    monkeypatch.setattr(A.bg, "post_hotkey", lambda h, combo: sent.append(h))
    monkeypatch.setattr(A.Ladder, "_read", staticmethod(lambda el, h: None))
    ladder = A.Ladder(FakeScope(), p, "background")
    act = (lambda: ladder.hotkey("ctrl+s")) if keys == "hotkey" else (lambda: ladder.type_text(None, "abc"))
    act()
    p["gate"] = lambda: front.__setitem__(0, 0x11)
    with pytest.raises(TargetChanged):
        act()
    assert sent == [0x20]


def test_input_method_goes_straight_to_real_input(env, monkeypatch):
    calls, p = env
    monkeypatch.setattr(A.bg, "post_click", calls.hook("posted_click"))
    out = A.Ladder(FakeScope(), p, "input").press(None, POINT).to_dict()
    assert out["method"] == "real_click" and "posted_click" not in calls


def test_empty_document_counts_as_readable(monkeypatch):
    monkeypatch.setattr(A.uia, "read", lambda el: {"name": "Text editor", "value": ""})
    assert A.Ladder._read(object(), 0) == ""
    assert A._landed("", "abc", "abc") is True


def test_landed_detection():
    assert A._landed("ab", "abxyz", "xyz") is True
    assert A._landed("ab", "ab", "xyz") is False
    assert A._landed(None, "ab", "x") is None
    assert A._landed("ab", "ab\rcd", "\ncd") is True
    for line_break in ("\n", "\r\n"):  # an edit field gives back both characters, whatever was typed
        assert A._landed("", "one\r\ntwo", f"one{line_break}two") is True
    assert A._landed("", "onetwo", "one\ntwo") == A.MISMATCH
    assert A._landed("ab", "abyxz", "xyz") == A.MISMATCH  # changed, but not into the typed text



def _stealing_guard(monkeypatch):
    class StealingGuard:
        def __init__(self, hwnd, scope):
            self.result = bg.GuardResult(stolen=True, restored=True)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

    monkeypatch.setattr(A.bg, "ForegroundGuard", StealingGuard)


def test_a_focus_steal_is_restored_and_reported_but_not_refused(env, monkeypatch):
    calls, p = env
    _stealing_guard(monkeypatch)
    monkeypatch.setattr(A.uia, "invoke", calls.hook("uia_invoke"))
    for _ in range(2):
        out = A.Ladder(FakeScope(), p, "background").pattern("uia_invoke", lambda: A.uia.invoke(None))
        assert out.to_dict()["focus"] == {"stolen": True, "restored": True}
    assert calls.count("uia_invoke") == 2


@pytest.mark.parametrize("step, direct, real", [
    (lambda ladder: ladder.type_text(None, "abc"), "posted_chars", "real_typing"),
    (lambda ladder: ladder.hotkey("ctrl+b"), "posted_keys", "real_keys")])
def test_an_app_that_drops_keys_gets_them_with_a_focus_of_its_own(env, monkeypatch, step, direct, real):
    calls, p = env
    in_front, takes_it, holds = False, [True, True], []
    p["take_focus"] = lambda top: holds.append(top) or A.bg.own_focus(top)
    p["gate"] = calls.hook("gate")
    monkeypatch.setattr(A.bg, "drops_keys", lambda h: True)
    monkeypatch.setattr(A.bg, "has_own_focus", lambda h: False)  # the guard has brought the person's window back
    monkeypatch.setattr(A.bg, "own_focus",
                        lambda h: calls.append("own_focus") or takes_it[calls.count("own_focus") - 1])
    monkeypatch.setattr(A.Ladder, "_scope_in_front", lambda self: in_front)
    monkeypatch.setattr(A.Ladder, "_read", staticmethod(lambda el, h: None))
    for name in ("post_text", "post_hotkey"):
        monkeypatch.setattr(A.bg, name, calls.hook("sent"))

    def act(method):
        del calls[:]
        return step(A.Ladder(FakeScope(), p, method)).to_dict()["method"]

    # The second time is right before they go, and after it a panic is looked for once more.
    assert act("background") == direct and calls[-3:] == ["own_focus", "gate", "sent"]
    assert calls.count("own_focus") == 2 and holds == [0x20, 0x20]
    for answers in ([False], [True, False]):
        takes_it = answers
        with pytest.raises(A.NeedsRealInput, match="this app drops keys|did not stay active"):
            act("background")
        assert "sent" not in calls
        assert act("auto") == real and "sent" not in calls
    takes_it = [True, True]

    def panicked():
        if calls.count("own_focus") == 2:
            raise A.GatewayError("a panic")

    p["gate"] = panicked
    with pytest.raises(A.GatewayError, match="a panic"):
        act("background")
    assert "sent" not in calls
    p["gate"] = lambda: None

    def busy(h):
        raise A.bg.NoAnswer("busy")

    monkeypatch.setattr(A.bg, "own_focus", busy)
    monkeypatch.setattr(A.w, "is_window", lambda h: True)
    with pytest.raises(A.AppBusy):  # not NoAnswer, which means that something was sent
        act("background")
    in_front = True
    assert act("background") == direct and "own_focus" not in calls


@pytest.mark.parametrize("own, says, sent", [(0, [True], True), (0, [False, True], True), (0, [False, False], False),
                                             (0x30, [], True)])
def test_text_goes_out_only_while_its_own_field_has_the_focus(env, monkeypatch, own, says, sent):
    """The app may give the focus to another field of the same window as it gets it back."""
    calls, p = env
    p["gate"] = lambda: None
    ladder, field = A.Ladder(FakeScope(), p, "background"), object()
    ladder.active = 0x20
    monkeypatch.setattr(A.bg, "has_own_focus", lambda h: True)
    monkeypatch.setattr(A.uia, "control_window", lambda el: own)  # one that has a window gets its letters there
    monkeypatch.setattr(A.uia, "has_focus", lambda el: says.pop(0))
    monkeypatch.setattr(A.uia, "give_focus", lambda el: calls.append("give_focus"))
    with contextlib.nullcontext() if sent else pytest.raises(A.bg.BackgroundUnsupported, match="this field"):
        ladder._keep_own_focus(field)
    assert not says


@pytest.mark.parametrize("in_front", [True, False])
def test_with_the_window_in_front_another_field_that_has_the_focus_gets_no_text(env, monkeypatch, in_front):
    """Nor do real keys go there. Behind another window nothing says for certain which field has it."""
    calls, p = env
    p["focus_now"] = lambda: {"password": False}
    monkeypatch.setattr(A.Ladder, "_scope_in_front", lambda self: in_front)
    monkeypatch.setattr(A.uia, "focus", lambda el: None)
    monkeypatch.setattr(A.uia, "has_focus", lambda el: False)
    monkeypatch.setattr(A.uia, "focus_elsewhere", lambda el: True)
    monkeypatch.setattr(A.bg, "root_of", lambda h: 0x10)
    monkeypatch.setattr(A.bg, "post_text", calls.hook("posted_chars"))
    monkeypatch.setattr(A.Ladder, "_wait_landed", lambda self, *a: True)
    if in_front:
        with pytest.raises(A.PatternUnsupported, match="another control kept the focus"):
            A.Ladder(FakeScope(), p, "auto").type_text(Field(), "abc")
        assert not {"posted_chars", "real_typing"} & set(calls)
    else:
        assert A.Ladder(FakeScope(), p, "auto").type_text(Field(), "abc").method == "posted_chars"


def test_an_app_that_hangs_as_a_field_gets_the_focus_was_sent_no_text(env, monkeypatch):
    calls, p = env
    p["gate"] = lambda: None
    ladder = A.Ladder(FakeScope(), p, "background")
    ladder.active = 0x20

    def hangs(el):
        raise A.bg.NoAnswer("busy")

    monkeypatch.setattr(A.bg, "has_own_focus", lambda h: True)
    monkeypatch.setattr(A.uia, "has_focus", lambda el: False)
    monkeypatch.setattr(A.uia, "give_focus", hangs)
    with pytest.raises(A.AppBusy):
        ladder._keep_own_focus(object())


@pytest.mark.parametrize("step, direct, real", [
    (lambda ladder: ladder.press(None, POINT), "posted_click", "real_click"),
    (lambda ladder: ladder.drag(POINT, POINT), "posted_drag", "real_drag"),
    (lambda ladder: ladder.type_text(None, "abc"), "posted_chars", "real_typing"),
    (lambda ladder: ladder.hotkey("ctrl+b"), "posted_keys", "real_keys")])
def test_an_agent_that_chooses_the_persons_input_gets_the_direct_way_first(env, monkeypatch, step, direct, real):
    calls, p = env
    for name in ("post_click", "post_drag", "post_text", "post_hotkey"):
        monkeypatch.setattr(A.bg, name, calls.hook(name))
    for name in ("click", "drag", "hotkey", "type_text"):
        monkeypatch.setattr(A.inp, name, calls.hook("real"))
    monkeypatch.setattr(A.Ladder, "_read", staticmethod(lambda el, h: None))
    p["tried"] = False
    out = step(A.Ladder(FakeScope(), p, "input")).to_dict()
    assert out["method"] == direct and "borrow" not in calls and "look" in out["input"]
    p["tried"] = True
    out = step(A.Ladder(FakeScope(), p, "input")).to_dict()
    assert out["method"] == real and "input" not in out


def test_the_persons_input_goes_on_at_once_where_there_is_no_direct_way(env, monkeypatch):
    calls, p = env
    p["tried"] = False

    def no(*a):
        raise bg.BackgroundUnsupported("no posted mouse here")
    monkeypatch.setattr(A.bg, "post_click", no)
    out = A.Ladder(FakeScope(), p, "input").press(None, POINT).to_dict()
    assert out["method"] == "real_click" and "input" not in out


def test_real_typing_opens_the_borrow_before_focusing_anything(env, monkeypatch):
    calls, p = env
    monkeypatch.setattr(A.uia, "focus", calls.hook("uia_focus"))
    out = A.Ladder(FakeScope(), p, "input").type_text(object(), "abc").to_dict()
    assert calls.index("borrow") < calls.index("uia_focus") < calls.index("real_input") \
        < calls.index("real_typing") < calls.index("borrow_end")
    assert out["borrow"] == {"mode": "full", "waited_s": 0.0}


def test_a_refused_input_mode_leaves_the_persons_foreground_alone(env, monkeypatch):
    calls, p = env
    monkeypatch.setattr(A.uia, "focus", calls.hook("uia_focus"))

    def never():
        raise A.NeedsRealInput("input mode is never")

    p["borrow"] = never
    with pytest.raises(A.NeedsRealInput):
        A.Ladder(FakeScope(), p, "input").type_text(object(), "abc")
    assert "uia_focus" not in calls and "real_typing" not in calls


def test_real_clicks_and_keys_happen_inside_a_borrow(env):
    calls, p = env
    A.Ladder(FakeScope(), p, "input").press(None, POINT)
    A.Ladder(FakeScope(), p, "input").hotkey("ctrl+s")
    assert calls == ["borrow", "real_input", "real_click", "borrow_end",
                     "borrow", "real_input", "real_keys", "borrow_end"]


def test_nothing_slow_comes_between_the_last_check_and_real_input(env, monkeypatch):
    calls, p = env
    p["gate"] = calls.hook("gate")
    monkeypatch.setattr(A.inp, "drag", calls.hook("real_drag"))
    ladder = A.Ladder(FakeScope(), p, "input")
    ladder.press(None, POINT)
    ladder.drag(POINT, POINT)
    ladder.type_text(None, "abc")
    ladder.hotkey("ctrl+s")
    for did in ("real_click", "real_drag", "real_typing", "real_keys"):
        i = calls.index(did)
        assert calls[i - 2:i] == ["gate", "real_input"]


def test_a_person_who_is_back_while_a_field_gets_the_focus_is_noticed_at_once(env, monkeypatch):
    calls, p = env
    waits = []
    monkeypatch.setattr(A.inp, "time", SimpleNamespace(sleep=waits.append))  # its own, not that of other threads
    monkeypatch.setattr(A.uia, "focus", calls.hook("uia_focus"))
    back = {"after": 0}

    class Borrow(FakeBorrow):
        def abort(self):
            if len(waits) >= back["after"]:
                raise A.NeedsRealInput("they are back")

    p["borrow"] = lambda: Borrow(calls)
    for back["after"] in (0, 1, 3):
        waits.clear()
        with pytest.raises(A.NeedsRealInput):
            A.Ladder(FakeScope(), p, "input").type_text(object(), "abc")
        assert len(waits) == back["after"] and all(s <= 0.02 for s in waits)
    back["after"] = 100
    A.Ladder(FakeScope(), p, "input").type_text(object(), "abc")
    assert sum(waits[3:]) == pytest.approx(0.15) and "real_typing" in calls


def test_edit_controls_get_the_whole_text_in_one_message(env, monkeypatch):
    calls, p = env
    monkeypatch.setattr(A.bg, "is_edit_class", lambda h: True)
    monkeypatch.setattr(A.bg, "replace_selection", calls.hook("replace_selection"))
    monkeypatch.setattr(A.bg, "post_text", calls.hook("posted_chars"))
    reads = iter(["x = 1", "x = 1{y}"])
    monkeypatch.setattr(A.Ladder, "_read", staticmethod(lambda el, h: next(reads)))
    out = A.Ladder(FakeScope(), p, "background").type_text(None, "{y}").to_dict()
    assert out["method"] == "replace_selection" and "posted_chars" not in calls


def test_line_breaks_go_as_posted_characters_so_enter_keeps_its_meaning(env, monkeypatch):
    calls, p = env
    monkeypatch.setattr(A.bg, "is_edit_class", lambda h: True)
    monkeypatch.setattr(A.bg, "replace_selection", calls.hook("replace_selection"))
    monkeypatch.setattr(A.bg, "post_text", calls.hook("posted_chars"))
    reads = iter(["", "a\rb"])
    monkeypatch.setattr(A.Ladder, "_read", staticmethod(lambda el, h: next(reads)))
    out = A.Ladder(FakeScope(), p, "background").type_text(None, "a\nb").to_dict()
    assert out["method"] == "posted_chars" and "replace_selection" not in calls


def test_text_that_arrives_garbled_is_an_error_not_a_success(env, monkeypatch):
    calls, p = env
    monkeypatch.setattr(A.bg, "post_text", calls.hook("posted_chars"))
    monkeypatch.setattr(A, "LANDED_WAIT_S", 0.0)
    reads = iter(["print() ", "print() x{}"])  # typed "{x}", characters swapped on the way
    monkeypatch.setattr(A.Ladder, "_read", staticmethod(lambda el, h: next(reads)))
    with pytest.raises(A.TypingMismatch):
        A.Ladder(FakeScope(), p, "auto").type_text(None, "{x}")
    assert "real_typing" not in calls  # part of it arrived, so nothing is typed again


def test_partial_text_is_waited_for_not_reported_as_garbled(env, monkeypatch):
    calls, p = env
    monkeypatch.setattr(A.bg, "post_text", calls.hook("posted_chars"))
    monkeypatch.setattr(A, "LANDED_WAIT_S", 5.0)
    reads = iter(["x = 1", "x = 1y", "x = 1y =", "x = 1y = 2"])
    monkeypatch.setattr(A.Ladder, "_read", staticmethod(lambda el, h: next(reads)))
    out = A.Ladder(FakeScope(), p, "auto").type_text(None, "y = 2").to_dict()
    assert out["method"] == "posted_chars" and out["attempts"][-1]["detail"] == "read back"


class NativeEl:
    """A UI Automation element backed by a Win32 window handle."""
    root_hwnd = 0x10

    def __init__(self, handle):
        self.info = type("Info", (), {"handle": handle, "control_type": ""})()


def test_win32_buttons_are_pressed_with_bm_click_before_ui_automation(env, monkeypatch):
    calls, p = env
    monkeypatch.setattr(A.w, "class_name", lambda h: "Button")
    monkeypatch.setattr(A.bg, "is_button", lambda h: True)
    monkeypatch.setattr(A.bg, "click_button", calls.hook("bm_click"))
    monkeypatch.setattr(A.uia, "invoke", calls.hook("uia_invoke"))
    target = Target("element", rect=Rect(0, 0, 10, 10), control_type="Button", name="Select")
    assert A.Ladder(FakeScope(), p, "background").press(NativeEl(0x40), target).method == "button_message"
    assert A.Ladder(FakeScope(), p, "background").invoke(NativeEl(0x40)).method == "button_message"
    assert "uia_invoke" not in calls and calls.count("bm_click") == 2


def test_controls_without_a_win32_button_still_use_ui_automation(env, monkeypatch):
    calls, p = env
    monkeypatch.setattr(A.w, "class_name", lambda h: "Windows.UI.Core.CoreWindow")
    monkeypatch.setattr(A.uia, "invoke", calls.hook("uia_invoke"))
    assert A.Ladder(FakeScope(), p, "background").invoke(NativeEl(0)).method == "uia_invoke"


def test_win32_edits_get_wm_settext_before_ui_automation(env, monkeypatch):
    calls, p = env
    monkeypatch.setattr(A.bg, "is_edit_class", lambda h: True)
    monkeypatch.setattr(A.bg, "set_text", calls.hook("wm_settext"))
    monkeypatch.setattr(A.uia, "set_value", calls.hook("uia_value"))
    out = A.Ladder(FakeScope(), p, "background").set_value(NativeEl(0x50), "abc")
    assert out.method == "set_text_message" and "uia_value" not in calls


# -- the gate before every mutation --------------------------------------------------------------

class Revoked(Exception):
    pass


def _revoked():
    raise Revoked("revoked")


@pytest.mark.parametrize("check, error, ends_with", [
    ("gate", TargetChanged("changed"), TargetChanged), ("judge", TargetChanged("changed"), TargetChanged),
    ("judge", OutOfScope("hidden now"), OutOfScope),
    ("judge", COMError(0x80131505 - 2**32, "", (None, None, None, 0, None)), TargetStale),
    ("closed", None, Unavailable)])
def test_a_press_is_checked_again_when_the_focus_moved_before_it(env, monkeypatch, check, error, ends_with):
    """The app may take its time to move it: a panic may have come by then, the button be called something else, or
    its window be closed off by a dialog. No other method gets past a check that fails."""
    calls, p = env

    def refuse():
        raise error

    def give_focus(hwnd, kind, to_press):
        if check == "closed":
            monkeypatch.setattr(A.w, "closed_to_input", lambda h: h)
        else:
            p[check] = refuse
        return True

    monkeypatch.setattr(A.bg, "is_button", lambda h: True)
    monkeypatch.setattr(A.bg, "give_focus", give_focus)
    monkeypatch.setattr(A.bg, "click_button", calls.hook("bm_click"))
    monkeypatch.setattr(A.uia, "invoke", calls.hook("uia_invoke"))
    with pytest.raises(ends_with):
        A.Ladder(FakeScope(), p, "background").invoke(NativeEl(0x40))
    assert "bm_click" not in calls and "uia_invoke" not in calls


BUTTON = Target("element", rect=Rect(0, 0, 10, 10), control_type="Button")


@pytest.mark.parametrize("gone", [False, True])
def test_a_click_goes_to_where_the_app_has_scrolled_the_button(env, monkeypatch, gone):
    """It did when the button got the focus, after which nothing but a click by position works on this one."""
    calls, p = env
    clicked, now = [], None if gone else replace(BUTTON, rect=Rect(100, 200, 110, 210))
    p["judge"] = calls.hook("judged")
    monkeypatch.setattr(A.bg, "is_button", lambda h: True)
    monkeypatch.setattr(A.bg, "give_focus", lambda *a, **k: True)
    monkeypatch.setattr(A.bg, "post_click", lambda top, x, y, *a: clicked.append((x, y)))
    for module, name in ((A.bg, "click_button"), (A.uia, "invoke"), (A.uia, "toggle"), (A.uia, "select")):
        monkeypatch.setattr(module, name, _no_pattern)
    ladder = A.Ladder(FakeScope(), p, "background")
    if gone:
        with pytest.raises(TargetStale, match="gone"):
            ladder.press(NativeEl(0x40), replace(BUTTON, revalidate=lambda: now))
    else:
        ladder.press(NativeEl(0x40), replace(BUTTON, revalidate=lambda: now))
    assert clicked == ([] if gone else [(105, 205)]) and calls.count("judged") == 2 - gone


def test_letters_go_to_where_the_app_has_scrolled_the_field(env, monkeypatch):
    calls, p = env
    p["focus_now"] = lambda: {"password": False}
    places = []
    monkeypatch.setattr(A.bg, "deepest_child_at", lambda top, x, y: places.append((x, y)) or 0x30)
    monkeypatch.setattr(A.bg, "root_of", lambda h: 0x10)
    monkeypatch.setattr(A.bg, "post_text", calls.hook("posted_chars"))
    monkeypatch.setattr(A.uia, "give_focus", lambda el: None)
    monkeypatch.setattr(A.uia, "has_focus", lambda el: False)
    monkeypatch.setattr(A.Ladder, "_read", staticmethod(lambda el, h: None))
    field = replace(BUTTON, control_type="Edit", revalidate=lambda: replace(BUTTON, rect=Rect(100, 200, 110, 210)))
    A.Ladder(FakeScope(), p, "background").type_text(Field(), "x", field)
    assert places == [(105, 205)] and "posted_chars" in calls


class Drawn:
    """An element that the app draws itself, greyed out."""

    class info:  # noqa: N801
        handle = None
        control_type = "Button"
        element = type("E", (), {"CurrentIsEnabled": 0})


@pytest.mark.parametrize("closed, act", [
    (True, lambda L: L.invoke(NativeEl(0x40))),
    (True, lambda L: L.press(NativeEl(0x40), BUTTON)),
    (True, lambda L: L.press(None, POINT)),
    (False, lambda L: L.invoke(Drawn())),
    (False, lambda L: L.press(Drawn(), BUTTON)),
    (False, lambda L: L.press(Drawn(), BUTTON, button="right")),
    (False, lambda L: L.select(Drawn())),
    (False, lambda L: L.set_value(Drawn(), "5")),
    (False, lambda L: L.type_text(Drawn(), "x", BUTTON)),
    (False, lambda L: L.pattern("uia_toggle", lambda: A.uia.toggle(None), Drawn()))])
def test_what_keeps_a_person_out_keeps_every_method_out(env, monkeypatch, closed, act):
    """One further down, or the real mouse, might get past it."""
    calls, p = _gated(env, monkeypatch)
    p["gate"] = lambda: None
    monkeypatch.setattr(A.bg, "is_button", lambda h: True)
    monkeypatch.setattr(A.w, "closed_to_input", lambda h: h if closed else 0)
    with pytest.raises(Unavailable, match="not done"):
        act(A.Ladder(FakeScope(), p, "auto"))
    assert not MUTATIONS & set(calls) and "borrow" not in calls


def _gated(env, monkeypatch):
    calls, p = env
    p["gate"] = _revoked
    for name in ("invoke", "toggle", "select", "set_value", "set_range_value", "focus"):
        monkeypatch.setattr(A.uia, name, calls.hook(f"uia_{name}"))
    for name in ("click_button", "post_click", "post_drag", "post_text", "replace_selection", "set_text",
                 "post_hotkey"):
        monkeypatch.setattr(A.bg, name, calls.hook(name))
    monkeypatch.setattr(A.inp, "drag", calls.hook("real_drag"))
    return calls, p


MUTATIONS = {"uia_invoke", "uia_toggle", "uia_select", "uia_set_value", "uia_set_range_value", "uia_focus",
             "click_button", "post_click", "post_drag", "post_text", "replace_selection", "set_text",
             "post_hotkey", "real_click", "real_typing", "real_keys", "real_drag"}


@pytest.mark.parametrize("method", ["background", "input", "auto"])
@pytest.mark.parametrize("run", [
    lambda L: L.invoke(object()),
    lambda L: L.select(object()),
    lambda L: L.pattern("uia_toggle", lambda: A.uia.toggle(object())),
    lambda L: L.pattern("uia_focus", lambda: A.uia.focus(object())),
    lambda L: L.set_value(object(), "x"),
    lambda L: L.press(object(), Target("element", rect=Rect(0, 0, 10, 10), control_type="Button")),
    lambda L: L.press(None, POINT),
    lambda L: L.drag(POINT, Target("point", x=70, y=80)),
    lambda L: L.type_text(None, "hi"),
    lambda L: L.hotkey("ctrl+s"),
], ids=["invoke", "select", "toggle", "focus", "set_value", "press_element", "press_point", "drag", "type",
        "hotkey"])
def test_a_revoked_lease_stops_every_rung_before_it_changes_anything(env, monkeypatch, method, run):
    calls, p = _gated(env, monkeypatch)
    monkeypatch.setattr(A.bg, "is_edit_class", lambda h: True)
    with pytest.raises((Revoked, A.NeedsRealInput, PatternUnsupported)):
        run(A.Ladder(FakeScope(), p, method))
    assert not MUTATIONS & set(calls), calls
