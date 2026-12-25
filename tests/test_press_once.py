"""Nothing is sent twice, live: an app right of every monitor with a button that keeps it busy, one that opens a
dialog, one that closes the window, a slow text field and a slow web page, one with fields that look the same after
they took a text, and a .NET one. Each must see one press or one text, and an agent that gets no answer must be told
to look, not to try again."""

import contextlib
import ctypes
import ctypes.wintypes as wt
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from bghelpers import NetApp, Win32App, live_service  # noqa: E402

from overshoulder import actions  # noqa: E402
from overshoulder.driver import background as bg  # noqa: E402
from overshoulder.driver import capture, uia  # noqa: E402
from overshoulder.driver import windows as w  # noqa: E402
from overshoulder.gateway import core, policy  # noqa: E402
from overshoulder.gateway.errors import GatewayError  # noqa: E402

SLOW_S = 3.4  # 0.1.0 pressed again after 3 s
ITEM = "Item waits, with a name long enough to lie over the tool bar"


@pytest.fixture
def slow(tmp_path, monkeypatch):
    """(app, act, look): the slow app, act(action, ...) and look() on it as an agent."""
    with _agent(tmp_path, monkeypatch, "slow", SLOW_S) as got:
        yield got


@pytest.fixture
def fields(tmp_path, monkeypatch):
    """The same with a message field that sends and empties itself on Enter, and a number field that holds "100"."""
    with _agent(tmp_path, monkeypatch, "fields") as got:
        yield got


@contextlib.contextmanager
def _agent(tmp_path, monkeypatch, *app_args):
    monkeypatch.setattr(bg, "ANSWER_S", 1.0, raising=False)
    # At a desk somebody uses, the real keyboard would type into whatever is in front.
    monkeypatch.setattr(actions.Ladder, "_real_type", lambda *a: pytest.fail("typed again, with the real keyboard"))
    s = live_service(tmp_path, approver=policy.CallbackApprover(lambda req: True))
    token = s.gw.registry.add("agent", window="allow")
    with Win32App(*app_args) as app:
        lease = s.acquire(token, f"window:{app.hwnd['main']}")["lease_id"]

        def act(action, name=None, **kw):
            if name:
                kw["ref"] = s.find(token, lease, name=name)[0]["ref"]
            elif action in ("type", "set_value"):
                kw["ref"] = s.find(token, lease, auto_id=kw.pop("auto_id", "301"))[0]["ref"]
            return s.act(token, lease, action, **kw)

        yield app, act, lambda: s.observe(token, lease)


def _page_point(app, x: int, on: str = "page") -> dict:
    r = wt.RECT()
    ctypes.windll.user32.GetWindowRect(wt.HWND(app.hwnd[on]), ctypes.byref(r))
    return {"x": r.left + x, "y": r.top + (40 if on == "page" else 10)}


def _text(app, field: str = "edit") -> str:
    buf = ctypes.create_unicode_buffer(100)
    ctypes.windll.user32.SendMessageW(wt.HWND(app.hwnd[field]), 0x0D, 100, buf)  # WM_GETTEXT
    return buf.value


@pytest.mark.parametrize("action", ["invoke", "click"])
def test_a_button_that_keeps_the_app_busy_is_pressed_once(slow, action):
    app, act, _ = slow
    with pytest.raises(GatewayError, match="sent once.*look") as e:
        act(action, "Slow")
    assert e.value.code == "no_answer"
    app.wait_idle()
    assert app.pressed == ["Slow"]


def test_a_click_at_a_point_that_keeps_the_app_busy_ends_without_the_app(slow):
    """Posting it doesn't wait for the app, and a look at a busy app would last until it is done."""
    app, act, _ = slow
    t0 = time.monotonic()
    with pytest.raises(GatewayError, match="sent once.*look") as e:
        act("click", **_page_point(app, 30, on="slow"))
    assert e.value.code == "no_answer" and time.monotonic() - t0 < SLOW_S - 0.5
    app.wait_idle()
    assert app.pressed == ["Slow"]


def test_a_busy_app_gives_no_picture_and_holds_nobody_up(slow, monkeypatch):
    app, _, _ = slow
    monkeypatch.setattr(capture, "ANSWER_S", 0.3)
    assert capture.window_image(app.hwnd["main"]) is not None
    app.busy(2)
    t0 = time.monotonic()
    assert capture.window_image(app.hwnd["main"]) is None and time.monotonic() - t0 < 1.5


def test_the_look_at_what_an_action_did_does_not_wait_for_a_busy_app(slow, monkeypatch):
    app, act, _ = slow
    monkeypatch.setattr(actions.Ladder, "_took_it", lambda self, hwnd: True)  # it got busy only after that
    t0 = time.monotonic()
    with pytest.raises(GatewayError, match="sent once.*look") as e:
        act("invoke", "Slow")
    assert e.value.code == "no_answer" and time.monotonic() - t0 < SLOW_S - 0.5


def test_a_button_that_opens_a_dialog_did_its_work(slow):
    """The press returns only when the dialog is answered, which is no reason to press again or to say no."""
    app, act, _ = slow
    assert act("invoke", "Ask")["result"]["attempts"] == [{"method": "button_message", "ok": True}]
    assert act("invoke", "Done")["verify"]["changed"]
    assert app.wait_pressed(2) == ["Ask", "Done"]


@pytest.fixture
def net(tmp_path):
    """(app, act): the WinForms app, and act(action, name, ...) on it as an agent."""
    if not NetApp.COMPILER.exists():
        pytest.skip("no .NET Framework here")
    s = live_service(tmp_path)
    token = s.gw.registry.add("agent", window="allow")
    with NetApp(tmp_path) as app:
        lease = s.acquire(token, f"window:{app.hwnd['main']}")["lease_id"]
        yield app, lambda action, name=None, **kw: s.act(
            token, lease, action, ref=s.find(token, lease, name=name)[0]["ref"] if name else None, **kw)


@pytest.mark.parametrize("name,method", [("Waits", "button_message"), ("Tool waits", "posted_click")])
@pytest.mark.parametrize("action", ["invoke", "click"])
def test_a_net_button_that_opens_a_dialog_leaves_the_app_open_to_the_agent(net, action, name, method):
    """UI Automation's Invoke would come back only when the dialog is answered, and until then nobody could read it."""
    app, act = net
    t0 = time.monotonic()
    assert act(action, name)["result"]["method"] == method
    act("invoke", "Done")
    assert app.wait_pressed(2) == [name, "Done"] and time.monotonic() - t0 < 8


@pytest.mark.parametrize("action", ["invoke", "click"])
def test_an_item_of_an_open_net_menu_is_clicked_in_the_menu(net, action):
    """UI Automation lists it under the menu bar, and a click sent to that window reaches the tool bar below it. A
    double click is refused: the menu closes at the first one."""
    app, act = net
    act("click", "Menu")
    with pytest.raises(GatewayError, match="a window of its own"):
        act("double_click", ITEM)
    assert act(action, ITEM)["result"]["method"] == "posted_click"
    assert app.wait_pressed() == ["Item waits"]
    act("invoke", "Done")
    assert app.wait_pressed(2) == ["Item waits", "Done"]


def test_a_net_button_is_known_as_one_with_and_without_visual_styles(net, tmp_path):
    with NetApp(tmp_path, "plain") as plain:
        for app in (net[0], plain):
            buttons = [h for h in w._enum_children(app.hwnd["main"]) if bg.is_button_class(h)]
            assert len(buttons) == 8 and all(map(bg.is_button, buttons)) and not bg.is_button(app.hwnd["main"])


def test_a_net_button_is_known_as_one_while_its_app_is_busy(net, monkeypatch):
    """Otherwise UI Automation would press it, and a dialog that it opens could not be read."""
    app, _ = net
    monkeypatch.setattr(bg, "_sending", type("Busy", (), {"SendMessageTimeoutW": lambda *a: 0}))
    assert bg.is_button(app.hwnd["done"]) and not bg.is_button(app.hwnd["main"])


def _child(top: int, title: str) -> int:
    return next(h for h in w._enum_children(top) if w.title(h) == title)


@pytest.mark.parametrize("action", ["invoke", "click"])
def test_a_net_button_gets_the_focus_as_from_a_click(net, action):
    """The next key an agent sends may be meant for it. .NET does not move the focus for a button message."""
    app, act = net
    assert act(action, "Done")["result"]["method"] == "button_message"
    assert app.wait_pressed() == ["Done"] and bg.thread_focus(app.hwnd["main"]) == app.hwnd["done"]


@pytest.mark.parametrize("action", ["invoke", "click"])
@pytest.mark.parametrize("name", ["Choice", "Plain choice"])
def test_a_net_radio_button_is_pressed_once(net, action, name):
    """It presses itself when it gets the focus, and one that Windows draws only if it isn't chosen yet."""
    app, act = net
    order = [name, name, "Done", name]
    for one in order:
        act(action, one)
    assert app.wait_pressed(4) == order


def test_a_radio_button_that_windows_draws_still_presses_itself_for_the_person(net):
    """As when they come to it with the Tab key. Only the agent's own step tells it not to."""
    app, _ = net
    choice = _child(app.hwnd["main"], "Plain choice")
    assert bg.give_focus(choice) and bg.give_focus(app.hwnd["done"]) and app.pressed == []
    with bg._keys_down(bg.thread_of(choice), [bg.VK_LBUTTON]):  # so that .NET doesn't press it as well
        bg.user32.SetFocus(choice)
    assert app.wait_pressed() == ["Plain choice"]


@pytest.mark.parametrize("action", ["invoke", "click"])
def test_a_net_button_that_never_takes_the_focus_is_pressed(net, action):
    """The keys of a keypad on screen don't. .NET does nothing with the button message there."""
    app, act = net
    act(action, "Key")
    act(action, "Key")
    assert app.wait_pressed(2) == ["Key", "Key"]


def _write_name(app, act, text: str) -> None:
    """Fill in the field "Name", which has the focus then and looks at its text as it loses it."""
    act("set_value", "Name", value=text)
    bg.give_focus(next(h for h in w._enum_children(app.hwnd["main"]) if ".edit." in w.class_name(h).lower()))


def test_a_net_button_is_not_pressed_behind_a_dialog_about_the_field_before_it(net):
    """The field is checked when the focus leaves it. A person who clicked the button would get that dialog too."""
    app, act = net
    _write_name(app, act, "odd")
    with pytest.raises(GatewayError, match="not done.*does not let go of it") as e:
        act("click", "Done")
    assert e.value.code == "unavailable" and app.pressed == []
    end = time.monotonic() + 2
    while (sees := [x for x in app.said if x.startswith("mouse button")][-1:]) == ["mouse button down"]:
        assert time.monotonic() < end, sees  # nor does the person who answers it hold one
        time.sleep(0.02)
    act("click", "Fine")
    act("click", "Done")
    assert app.wait_pressed(2) == ["Fine", "Done"]


@pytest.mark.parametrize("name", ["Done", "Check waits", "Choice", "Plain choice"])
def test_a_net_button_is_not_pressed_past_a_field_that_keeps_the_focus(net, name):
    """As it does while its text is wrong. A person's click gets no further either."""
    app, act = net
    _write_name(app, act, "wrong")
    with pytest.raises(GatewayError, match="not done.*keeps it") as e:
        act("click", name)
    assert e.value.code == "unavailable" and app.pressed == []
    act("set_value", "Name", value="right")
    act("click", name)
    assert app.wait_pressed() == [name]


def test_a_net_button_of_a_minimized_window_is_pressed(net):
    """Windows moves no focus there."""
    app, _ = net
    ctypes.windll.user32.ShowWindow(wt.HWND(app.hwnd["main"]), 7)  # SW_SHOWMINNOACTIVE
    actions.Ladder(None, {"abort": lambda: None})._press_button(None, app.hwnd["done"])
    assert app.wait_pressed() == ["Done"]


def test_a_net_button_that_the_field_before_it_renames_is_judged_again(net):
    app, act = net
    _write_name(app, act, "new")
    with pytest.raises(GatewayError, match="changed.*observe again") as e:
        act("click", "Fails")
    assert e.value.code == "target_changed" and app.pressed == []


# -- what a person can't use ---------------------------------------------------------------------------

@pytest.mark.parametrize("action", ["invoke", "click"])
def test_a_greyed_out_net_check_box_is_left_alone(net, action):
    app, act = net
    with pytest.raises(GatewayError, match="greyed out") as e:
        act(action, "Greyed")
    assert e.value.code == "unavailable" and app.wait_pressed(timeout=0.3) == []


@pytest.mark.parametrize("way", ["ref", "point"])
def test_a_greyed_out_classic_button_is_left_alone(slow, way):
    app, act, _ = slow
    ctypes.windll.user32.EnableWindow(wt.HWND(app.hwnd["slow"]), False)
    if way == "ref":
        with pytest.raises(GatewayError, match="greyed out") as e:
            act("click", "Slow")
        assert e.value.code == "unavailable"
    else:
        act("click", **_page_point(app, 30, on="slow"))  # it goes to the window behind it, as a person's click does
    assert app.wait_pressed(timeout=0.3) == []


@pytest.mark.parametrize("doing", ["press", "click", "write", "key"])
def test_nothing_gets_into_a_window_whose_dialog_waits_for_an_answer(slow, doing):
    app, act, _ = slow
    act("invoke", "Ask")
    with pytest.raises(GatewayError, match="answer that first") as e:
        if doing == "press":
            act("invoke", "Slow")
        elif doing == "click":
            act("click", **_page_point(app, 30, on="slow"))
        elif doing == "write":
            act("type", text="abc")
        else:
            act("hotkey", combo="space")
    assert e.value.code == "unavailable" and app.said == ["pressed Ask"]


@pytest.mark.parametrize("action", ["type", "set_value"])
@pytest.mark.parametrize("why", ["greyed out", "only be read"])
def test_a_field_that_a_person_cannot_write_in_is_left_alone(fields, action, why):
    app, act, _ = fields
    field = wt.HWND(app.hwnd["number"])
    if why == "greyed out":
        ctypes.windll.user32.EnableWindow(field, False)
    else:
        ctypes.windll.user32.SendMessageW(field, 0xCF, 1, 0)  # EM_SETREADONLY
    with pytest.raises(GatewayError, match=why) as e:
        act(action, auto_id="302", **{"text" if action == "type" else "value": "7"})
    assert e.value.code == "unavailable" and _text(app, "number") == "100"


def test_the_person_in_another_window_of_the_app_keeps_the_focus(tmp_path, monkeypatch):
    if not NetApp.COMPILER.exists():
        pytest.skip("no .NET Framework here")
    with NetApp(tmp_path, "asks") as app:
        ok, cancel = (_child(app.hwnd["question"], name) for name in ("OK", "Cancel"))
        assert bg.give_focus(ok) and bg.thread_focus(ok) == ok
        with monkeypatch.context() as m:
            m.setattr(bg, "in_app", None)
            assert bg.give_focus(ok)  # nothing to do
        with monkeypatch.context() as m:
            m.setattr(bg.user32, "GetForegroundWindow", lambda: app.hwnd["main"])
            assert not bg.give_focus(cancel) and bg.thread_focus(ok) == ok


def test_enter_may_press_any_button_that_net_draws(net):
    """They don't say which is the default one."""
    app, _ = net
    names = ("Waits", "Done", "Fails", "Check waits", "Choice", "Key")
    assert dict(core._buttons(app.hwnd["main"])) == dict.fromkeys(names, "\r") | {"Plain choice": ""}


def test_the_letter_of_an_item_of_an_open_net_menu_asks_as_a_click_on_it_does(net):
    app, act = net
    act("click", "Menu")
    with pytest.raises(GatewayError, match="not approved.*'Delete everything'"):
        act("hotkey", combo="d")
    assert app.pressed == []
    act("hotkey", combo="i")
    assert app.wait_pressed() == ["Item waits"]


@pytest.mark.parametrize("action", ["invoke", "click"])
def test_a_button_whose_own_code_failed_is_not_pressed_again(net, action):
    app, act = net
    with pytest.raises(GatewayError, match="own code.*look") as e:
        act(action, "Fails")
    assert e.value.code == "no_answer" and app.wait_pressed() == ["Fails"]


def test_a_call_that_does_not_come_back_is_given_up_and_the_app_left_alone(net):
    """A check box is switched by a call that waits for the app's code, which waits here as for a dialog."""
    app, act = net
    t0 = time.monotonic()
    with pytest.raises(GatewayError, match="sent once.*look") as e:
        act("toggle", "Check waits")
    assert e.value.code == "no_answer"
    with pytest.raises(GatewayError, match="not done with what it was sent before.*Ask the person") as e:
        act("invoke", "Done")
    assert e.value.code == "app_busy" and time.monotonic() - t0 < 6
    app.press_done()  # as the person would answer it
    end = time.monotonic() + 5
    while uia.unreadable(app.hwnd["main"]) and time.monotonic() < end:
        time.sleep(0.05)
    act("invoke", "Done")
    assert app.pressed == ["Check waits", "Done", "Done"]


def test_a_button_that_closes_its_window_did_its_work(slow):
    app, act, _ = slow
    assert act("click", "Quit")["verify"]["window_closed"]
    assert app.wait_pressed() == ["Quit"]


def test_a_web_page_that_changes_late_gets_one_click(slow):
    app, act, _ = slow
    out = act("click", **_page_point(app, 40))
    assert app.wait_pressed() == ["page"]
    assert out["verify"]["changed"] and "note" not in out["result"]


def test_a_click_that_shows_nothing_is_left_to_the_agents_eyes(slow):
    app, act, _ = slow
    out = act("click", **_page_point(app, 140))
    assert app.wait_pressed() == ["page"]
    assert "sent once" in out["result"]["note"] and "look" in out["result"]["note"]


def test_text_a_field_takes_late_arrives_once(slow):
    app, act, _ = slow
    with pytest.raises(GatewayError) as e:
        act("type", text="abc")
    assert e.value.code == "no_answer"
    app.wait_idle()
    assert _text(app) == "abc" and app.said == ["text abc"]


def test_a_message_that_enter_sends_is_sent_once(fields):
    """The field is empty again afterwards, as if nothing had arrived."""
    app, act, _ = fields
    with pytest.raises(GatewayError, match="sent once.*look") as e:
        act("type", text="hello\n")
    assert e.value.code == "no_answer" and app.said == ["sent hello"]


def test_text_typed_over_the_same_text_is_typed_once(fields):
    app, act, _ = fields
    ctypes.windll.user32.SendMessageW(wt.HWND(app.hwnd["number"]), 0xB1, 0, -1)  # EM_SETSEL: all of it
    with pytest.raises(GatewayError, match="reads as before") as e:
        act("type", text="100", auto_id="302")
    assert e.value.code == "no_answer" and _text(app, "number") == "100"


def test_waiting_for_a_busy_app_leaves_the_desktop_to_others(slow, monkeypatch):
    from overshoulder import settings as st
    from overshoulder import waits
    app, _, _ = slow
    held = []

    class Desk:
        def __enter__(self):
            self.since = time.monotonic()

        def __exit__(self, *exc):
            held.append(time.monotonic() - self.since)

    window = type("W", (), {"hwnd": app.hwnd["main"], "title": "slow", "process": "python.exe"})
    monkeypatch.setattr(waits, "_match_windows", lambda *a: [window])  # tool windows are not listed
    app.busy(2)
    out = waits.wait([{"kind": "element_appears", "hwnd": app.hwnd["main"], "name": "Slow"}],
                     st.Settings(poll_interval_ms=100), 10, lock=Desk())
    assert out["fired"] and out["after_s"] > 1 and max(held) < 1


def test_a_busy_app_is_sent_nothing_and_says_so_at_once(slow):
    """What it is sent now, it would take when it wakes, on whatever is there by then."""
    app, act, look = slow
    [ref] = [e["ref"] for e in look()["elements"] if e["name"] == "Slow"]
    app.busy(SLOW_S + 2)
    t0 = time.monotonic()
    for doing in (lambda: act("click", **_page_point(app, 140)), lambda: act("click", ref=ref), look):
        with pytest.raises(GatewayError) as e:
            doing()
        assert e.value.code == "app_busy"
    assert time.monotonic() - t0 < SLOW_S + 1.5
    app.wait_idle()
    assert app.pressed == []
