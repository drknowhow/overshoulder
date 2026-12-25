"""Nothing is sent twice, live: an app right of every monitor with a button that keeps it busy, one that opens a
dialog, one that closes the window, a slow text field and a slow web page, one with fields that look the same after
they took a text, and a .NET one. Each must see one press or one text, and an agent that gets no answer must be told
to look, not to try again."""

import contextlib
import ctypes
import ctypes.wintypes as wt
import sys
import threading
import time
from types import SimpleNamespace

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


def test_a_click_at_a_point_that_keeps_the_app_busy_ends_without_the_app(slow, monkeypatch):
    """Posting it doesn't wait for the app, and a look at a busy app would last until it is done."""
    app, act, _ = slow
    post, posted = bg.post_click, []
    monkeypatch.setattr(bg, "post_click", lambda *a: posted.append(time.monotonic()) or post(*a))
    with pytest.raises(GatewayError, match="sent once.*look") as e:
        act("click", **_page_point(app, 30, on="slow"))
    assert e.value.code == "no_answer" and time.monotonic() - posted[0] < SLOW_S - 0.5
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
    with _net_agent(tmp_path) as got:
        yield got


@contextlib.contextmanager
def _net_agent(tmp_path, *app_args, **kw):
    if not NetApp.COMPILER.exists():
        pytest.skip("no .NET Framework here")
    s = live_service(tmp_path, **kw)
    token = s.gw.registry.add("agent", window="allow")
    with NetApp(tmp_path, *app_args) as app:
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
    with bg._keys_down(choice, [bg.VK_LBUTTON]):  # so that .NET doesn't press it as well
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
    bg.give_focus(_name_field(app))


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


@pytest.mark.parametrize("action", ["focus", "click"])
@pytest.mark.parametrize("name", ["Choice", "Plain choice"])
def test_a_net_radio_button_behind_such_a_dialog_is_chosen_when_that_is_answered(net, action, name):
    """.NET gives it the focus then, though the agent's step is long over, and it presses itself."""
    app, act = net
    _write_name(app, act, "odd")
    with pytest.raises(GatewayError, match="sent once.*look") as e:
        act(action, name)
    assert e.value.code == "no_answer" and app.pressed == []
    act("click", "Fine")
    pressed = app.wait_pressed(2)  # what keeps the one that Windows draws from it may be lifted a moment too late
    assert pressed == ["Fine", name] or (name, pressed) == ("Plain choice", ["Fine"])


def test_a_net_button_that_passes_the_focus_on_is_pressed(net):
    """The field before it has let go of it, and a person's click presses it as well. Its letters would go elsewhere."""
    app, act = net
    _write_name(app, act, "skip")
    with pytest.raises(GatewayError, match="keeps it"):
        act("focus", "Done")
    act("focus", "Name")
    act("click", "Done")
    assert app.wait_pressed() == ["Done"]


@pytest.mark.parametrize("before", ["has the focus", "had the focus", "is not known", "the window had it"])
@pytest.mark.parametrize("name", ["Done", "Check waits", "Choice", "Plain choice"])
def test_a_net_button_is_not_pressed_past_a_field_that_keeps_the_focus(net, monkeypatch, name, before):
    """As it does while its text is wrong. A person's click gets no further either."""
    app, act = net
    _write_name(app, act, "wrong")
    if before != "has the focus":  # as when the person's window is back in front
        _lose_focus(app)
    main = app.hwnd["main"]
    if before in ("is not known", "the window had it"):
        monkeypatch.setattr(bg, "_had_focus", [] if before == "is not known" else [main])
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
    done = SimpleNamespace(info=SimpleNamespace(control_type="Button"))
    assert not bg.give_focus(app.hwnd["done"], "Button", to_press=True)
    actions.Ladder(None, {"abort": lambda: None})._press_button(done, app.hwnd["done"])
    assert app.wait_pressed() == ["Done"]


@pytest.mark.parametrize("action, kw", [("click", {}), ("type", {"text": " "})])
def test_a_button_that_the_app_scrolls_to_is_the_one_the_person_said_yes_to(tmp_path, action, kw):
    """It gets the focus first, and is no other button for lying in another place then."""
    asked = []
    person = policy.CallbackApprover(lambda req: asked.append(req) or True)
    with _net_agent(tmp_path, "scrolls", approver=person) as (app, act):
        top = w.window_rect(app.hwnd["all"]).top
        act(action, "Delete all", method="background", **kw)
        assert app.wait_pressed(timeout=2 if action == "click" else 0) == ["Delete all"] * (action == "click")
        assert len(asked) == 1 and w.window_rect(app.hwnd["all"]).top < top


def test_a_net_button_that_the_field_before_it_renames_is_judged_again(net):
    app, act = net
    _write_name(app, act, "new")
    with pytest.raises(GatewayError, match="changed.*observe again") as e:
        act("click", "Fails")
    assert e.value.code == "target_changed" and app.pressed == []


# -- letters for a control --------------------------------------------------------------------------------

@pytest.fixture
def behind(monkeypatch):
    """The person's window is in front. UI Automation gives the focus by bringing the app there, and the app has lost it
    again as soon as the person's window is back."""
    monkeypatch.setattr(uia, "focus", lambda el: None)


def _name_field(app) -> int:
    return next(h for h in w._enum_children(app.hwnd["main"]) if ".edit." in w.class_name(h).lower())


def _lose_focus(app) -> None:
    """What happens to an app when the person's window is back in front."""
    with bg._keys_down(app.hwnd["main"], []):
        bg.user32.SetFocus(None)
    assert not bg.thread_focus(app.hwnd["main"])


def test_text_for_a_net_field_is_typed_there_and_presses_nothing(net, behind):
    """The form itself would take an "f" for the button "Fails"."""
    app, act = net
    act("type", "Name", text="ff")
    assert app.pressed == [] and bg.text_in(_name_field(app)) == "ff"


def test_text_for_a_net_field_replaces_what_it_holds(net):
    """It marks all its text when somebody comes there with the Tab key. After a click it does not."""
    app, act = net
    act("set_value", "Name", value="old")
    act("type", "Name", text="x")
    assert bg.text_in(_name_field(app)) == "x"


def test_a_net_field_keeps_the_focus_it_is_given(net, behind):
    app, act = net
    act("focus", "Name")
    assert bg.thread_focus(app.hwnd["main"]) == _name_field(app)
    act("type", text="ff")
    assert app.pressed == [] and bg.text_in(_name_field(app)) == "ff"


def test_text_for_a_net_field_arrives_though_the_person_is_back_already(net, monkeypatch):
    app, act = net
    monkeypatch.setattr(bg, "thread_focus", lambda top: 0)
    act("type", "Name", text="ff")
    assert app.pressed == [] and bg.text_in(_name_field(app)) == "ff"


@pytest.mark.parametrize("action", ["focus", "click"])
def test_the_next_letters_go_to_the_control_that_had_the_focus(net, action):
    """Its app has none any more once the person's window is back in front."""
    app, act = net
    act(action, "Fruits")
    _lose_focus(app)
    said = len(app.said)
    act("type", text="a")
    act("type", text="f")
    app.wait_idle()
    assert app.pressed == [] and app.said[said:][-1:] == ["chose fig"]


def test_the_next_letters_go_where_the_person_went_since(net):
    """They may click in the app between two steps of an agent, when nothing guards their window."""
    app, act = net
    act("focus", "Fruits")
    bg.ForegroundGuard.end()
    time.sleep(0.2)
    with bg._keys_down(app.hwnd["main"], []):
        bg.user32.SetFocus(_name_field(app))
    _lose_focus(app)
    act("type", text="ff")
    assert bg.text_in(_name_field(app)) == "ff"


def test_it_is_known_where_the_control_for_a_text_lies(net, monkeypatch):
    """For one that the app draws, that tells the window that gets the letters."""
    app, act = net
    asked, letters_for = [], actions.Ladder._letters_for
    monkeypatch.setattr(actions.Ladder, "_letters_for", lambda *a: asked.append(a[2]) or letters_for(*a))
    act("type", "Fruits", text="a")
    assert [(t.name, t.rect.empty) for t in asked] == [("Fruits", False)]


def test_text_for_a_box_does_not_get_into_the_password_field_in_it(tmp_path):
    """The box passes the focus on to it. Nothing else of the window is meant either."""
    with _net_agent(tmp_path, "signs in") as (app, act):
        with pytest.raises(GatewayError, match="password") as e:
            act("type", "Account", text="abc", method="background")
        assert e.value.code == "needs_real_input"
        assert bg.text_in(app.hwnd["secret"]) == "" and bg.is_password_edit(app.hwnd["secret"])
        act("type", "User", text="abc")
        assert bg.text_in(_name_field(app)) == "abc" and not bg.is_password_edit(_name_field(app))


@pytest.mark.parametrize("combo, marked", [("home", (0, 0)), ("shift+home", (0, 3)), ("ctrl+home", (0, 0))])
def test_a_shortcut_has_its_own_modifier_keys_and_no_others(fields, monkeypatch, combo, marked):
    """The app takes in what the person holds down for their own window as it is joined, and has to forget it."""
    app, act, _ = fields
    number, join, held = app.hwnd["number"], bg.user32.AttachThreadInput, (ctypes.c_ubyte * 256)()
    held[bg.VK_SHIFT] = held[0xA0] = held[bg.VK_LBUTTON] = 0x80
    monkeypatch.setattr(bg.user32, "AttachThreadInput",
                        lambda me, them, on: join(me, them, on) and (not on or bg.user32.SetKeyboardState(held)))
    bg.give_focus(number)
    ctypes.windll.user32.SendMessageW(wt.HWND(number), 0xB1, 3, 3)  # EM_SETSEL: behind "100"
    act("hotkey", combo=combo)
    assert _selection(number) == marked
    for key in (0x23, 0x24):  # and with End and Home it has no such key down any more either
        bg.user32.PostMessageW(number, bg.WM_KEYDOWN, key, 1)
    app.wait_idle()
    assert _selection(number) == (0, 0)


APP, DIALOG, THEIRS = 0x10, 0x11, 0x20  # a window of the agent's app, another one of its thread, the person's


class Keyboard:
    """Windows' part in which keys are down. An app sees what somebody has pressed for another window only once it asks
    for a key, and sees the keys then that are down at that moment. It takes its messages a moment later."""

    def __init__(self, held=(), used=(), front=THEIRS):
        self.held, self.new, self.front = set(held), {*held, *used}, front
        self.state, self.posted, self.joined, self.swapped = (ctypes.c_ubyte * 256)(), [], [], False
        self.taking: list[threading.Timer] = []

    def GetKeyState(self, key):  # noqa: N802
        while self.new:
            k = self.new.pop()
            self.state[k] = 0x80 if k in self.held else 0
        return -0x8000 if self.state[key] else 0

    def GetKeyboardState(self, buf):  # noqa: N802
        ctypes.memmove(buf, self.state, 256)

    def SetKeyboardState(self, buf):  # noqa: N802
        ctypes.memmove(self.state, buf, 256)

    def GetAsyncKeyState(self, key):  # noqa: N802
        return -0x8000 if (3 - key if self.swapped and key in (1, 2) else key) in self.held else 0

    def GetSystemMetrics(self, what):  # noqa: N802
        return self.swapped and what == bg.SM_SWAPBUTTON

    def AttachThreadInput(self, me, them, on):  # noqa: N802
        self.joined.append((them, on))
        if not on:
            self.new = set(self.held)
        return True

    def GetForegroundWindow(self):  # noqa: N802
        return self.front

    def GetGUIThreadInfo(self, thread, info):  # noqa: N802
        info._obj.hwndActive = self.front if thread == 7 and self.front in (APP, DIALOG) else None
        return True

    def PeekMessageW(self, *_):  # noqa: N802
        return 0

    def PostMessageW(self, hwnd, msg, wp, lp):  # noqa: N802
        self.taking.append(threading.Timer(0.02, lambda: self.posted.append((msg, self.down()))))
        self.taking[-1].start()
        return True

    def taken(self) -> list[tuple[int, set[int]]]:
        """The messages, each with the keys that were down when the app took it."""
        for t in self.taking:
            t.join()
        return sorted(self.posted, key=lambda m: m[0])

    def down(self) -> set[int]:
        """What the app finds to be down."""
        return {k for k in range(256) if self.GetKeyState(k)}


@pytest.fixture
def keyboard(monkeypatch):
    def set_up(**kw) -> Keyboard:
        keys = Keyboard(**kw)
        monkeypatch.setattr(bg, "user32", keys)
        monkeypatch.setattr(bg, "thread_of", lambda h: 7 if h in (APP, DIALOG) else 8)
        monkeypatch.setattr(bg, "root_of", lambda h: h)
        monkeypatch.setattr(bg, "deepest_child_at", lambda top, x, y: top)
        monkeypatch.setattr(bg, "_client_lparam", lambda h, x, y: 0)
        monkeypatch.setattr(bg, "_takes_the_keys", lambda h: None)
        monkeypatch.setattr(bg.w, "class_name", lambda h: "")
        monkeypatch.setattr(bg, "_ask", lambda *a, **k: 0)
        return keys
    return set_up


@pytest.mark.parametrize("held, used", [((), ()), ((bg.VK_SHIFT, 0xA0), ()), ((), (bg.VK_CONTROL, 0xA2)),
                                        ((bg.VK_CONTROL, 0xA2), ()), ((bg.VK_LBUTTON,), ())])
def test_a_shortcut_does_not_depend_on_the_keys_the_person_uses(keyboard, held, used):
    """0.1.0 sent a plain "s" for Ctrl+S when they had used Ctrl in their own window before."""
    keys = keyboard(held=held, used=used)
    bg.post_hotkey(APP, "ctrl+s")
    assert keys.taken() == [(m, {bg.VK_CONTROL, 0xA2}) for m in (bg.WM_KEYDOWN, bg.WM_KEYUP)]
    assert keys.down() == set(held) and keys.joined == [(7, True), (7, False)]


def test_a_shortcut_that_opens_a_dialog_lets_go_of_its_keys_at_once(keyboard, monkeypatch):
    """The person may type into it as soon as it is there."""
    keys, asked = keyboard(), []

    def answer(*a, **k):
        asked.append(keys.down())
        keys.front = DIALOG
        return 0

    monkeypatch.setattr(bg, "_ask", answer)
    bg.post_hotkey(APP, "ctrl+o")
    assert asked == [{bg.VK_CONTROL, 0xA2}] and keys.down() == set()


@pytest.mark.parametrize("held", [bg.VK_CONTROL, bg.VK_SHIFT, bg.VK_LBUTTON])
@pytest.mark.parametrize("click, messages", [("post_click", 3), ("click_button", 1), ("default_action", 1)])
def test_a_click_is_none_with_the_keys_that_the_person_holds(keyboard, monkeypatch, click, messages, held):
    """A click with Ctrl or Shift opens another window in a browser."""
    def press():
        keys = bg.user32
        monkeypatch.setattr(bg, "is_button", lambda h: True)
        monkeypatch.setattr(bg, "_sending", SimpleNamespace(SendNotifyMessageW=keys.PostMessageW))
        monkeypatch.setattr(bg, "in_app", lambda h, call, wait_s: keys.PostMessageW(h, bg.BM_CLICK, 0, 0))
        {"post_click": lambda: bg.post_click(APP, 5, 5), "click_button": lambda: bg.click_button(APP),
         "default_action": lambda: uia.default_action(APP)}[click]()
        return [down for _, down in keys.taken()]

    keyboard(held=[held])
    assert press() == [set()] * messages
    keys = keyboard(used=[held])
    assert press() == [set()] * messages and keys.joined == []  # nothing needs to be hidden


def test_a_letter_is_none_with_the_keys_that_the_person_holds(keyboard, monkeypatch):
    """A browser and WPF take none while Ctrl is down, and a line break with it for another one."""
    keys = keyboard(held=[bg.VK_CONTROL])
    monkeypatch.setattr(bg, "drops_keys", lambda h: True)
    bg.post_text(APP, "a\nb", delay=0)
    assert keys.taken() == [(m, set()) for m in (bg.WM_KEYDOWN, bg.WM_KEYUP, bg.WM_CHAR, bg.WM_CHAR)]
    assert keys.down() == {bg.VK_CONTROL}


def test_text_that_can_not_go_on_says_that_part_of_it_was_typed(keyboard, monkeypatch):
    """The person goes to another window of the app halfway, and has Ctrl down there."""
    keys, letters = keyboard(), iter("ab")
    monkeypatch.setattr(bg, "drops_keys", lambda h: True)

    def abort():
        if next(letters) == "b":
            keys.front = DIALOG
            keys.held.add(bg.VK_CONTROL)

    with pytest.raises(bg.NoAnswer, match="another window of this app.*Part of the text was typed"):
        bg.post_text(APP, "ab", abort, delay=0)
    assert len(keys.taken()) == 1


def test_a_click_waits_until_a_person_in_another_window_of_the_app_lets_go_of_their_keys(keyboard):
    """Nothing can hide them there, and to type a capital letter takes only a moment."""
    keys = keyboard(front=DIALOG, held=[bg.VK_SHIFT])
    threading.Timer(0.2, keys.held.clear).start()
    bg.post_click(APP, 5, 5)
    assert [down for _, down in keys.taken()] == [set()] * 3 and keys.joined == []


def test_an_agent_holds_no_keys_down_where_the_person_is_in_another_window_of_the_app(keyboard):
    """Both have one key state, so what they type would become a shortcut."""
    keys = keyboard(front=DIALOG, held=[bg.VK_SHIFT])
    for send in (lambda: bg.post_hotkey(APP, "ctrl+s"), lambda: bg.post_click(APP, 5, 5)):
        with pytest.raises(bg.BackgroundUnsupported, match="another window of this app"):
            send()
    assert keys.taken() == [] and keys.joined == []
    bg.post_hotkey(DIALOG, "ctrl+s")  # the one they have in front, where the gateway makes sure that they are idle
    assert len(keys.taken()) == 2


@pytest.mark.parametrize("swapped", [False, True])
@pytest.mark.parametrize("front, in_it", [(APP, True), (THEIRS, False), (0, False)])
def test_afterwards_an_app_has_the_keys_that_are_held_for_it(keyboard, front, in_it, swapped):
    """Which are those that the person holds if they are in it, and none otherwise."""
    held = {bg.VK_SHIFT, 0xA0, bg.VK_LBUTTON}
    keys = keyboard(held=held, front=front)
    keys.swapped = swapped  # the left button is on the right then
    with bg._joined(APP):
        bg._set_keys({bg.VK_CONTROL: True, 0x41: True})
        assert keys.down() == {bg.VK_CONTROL, 0x41} | held
        bg._let_go(APP, 0x41)
        assert keys.down() == (held if in_it else set())


def test_a_busy_app_still_takes_a_shortcut_with_its_ctrl(fields):
    """It looks for the Ctrl or Shift when it takes the key, which may be a while after that was sent."""
    app, _, _ = fields
    number = app.hwnd["number"]
    bg.give_focus(number)
    ctypes.windll.user32.SendMessageW(wt.HWND(number), 0xB1, 3, 3)  # EM_SETSEL: behind "100"
    bg.user32.PostMessageW(app.hwnd["main"], 0x8000, 700, 0)  # busy for so many ms
    bg.post_hotkey(number, "shift+home")
    assert _selection(number) == (0, 3)


def test_an_app_that_stays_busy_may_take_a_shortcut_without_its_ctrl(fields):
    app, _, _ = fields
    bg.user32.PostMessageW(app.hwnd["main"], 0x8000, 1500, 0)
    with pytest.raises(bg.NoAnswer, match="without its Ctrl"):
        bg.post_hotkey(app.hwnd["number"], "shift+home")
    app.wait_idle()


def test_a_click_inside_a_group_box_goes_to_what_lies_there(fields):
    """In classic dialogs such a frame lies over the controls in it. A person's click goes through it."""
    app, act, _ = fields
    r = w.window_rect(app.hwnd["number"])
    x, y = r.center()
    assert bg.deepest_child_at(app.hwnd["main"], x, y) == app.hwnd["number"]
    assert bg.deepest_child_at(app.hwnd["main"], r.right + 20, y) == app.hwnd["main"]  # nothing lies there
    act("click", x=x, y=y)
    app.wait_idle()
    assert bg.thread_focus(app.hwnd["main"]) == app.hwnd["number"]
    user32, number = ctypes.windll.user32, wt.HWND(app.hwnd["number"])
    style = user32.GetWindowLongW(number, bg.GWL_EXSTYLE)
    for close, reopen in ((lambda: user32.EnableWindow(number, False), lambda: user32.EnableWindow(number, True)),
                          (lambda: user32.ShowWindow(number, 0), lambda: user32.ShowWindow(number, 4)),
                          (lambda: user32.SetWindowLongW(number, bg.GWL_EXSTYLE, style | bg.WS_EX_TRANSPARENT),
                           lambda: user32.SetWindowLongW(number, bg.GWL_EXSTYLE, style))):
        close()
        assert bg.deepest_child_at(app.hwnd["main"], x, y) == app.hwnd["main"]  # it takes no click
        reopen()
        assert bg.deepest_child_at(app.hwnd["main"], x, y) == app.hwnd["number"]


def test_a_click_reaches_what_lies_in_a_transparent_frame():
    """WinForms shows a web page in one. One with nothing in it takes no click."""
    make, child = bg.user32.CreateWindowExW, 0x50000000  # WS_CHILD, WS_VISIBLE; the window around them is never shown
    top = make(0, "Static", None, bg.WS_POPUP, 0, 0, 200, 200, None, None, None, None)
    try:
        frame = make(bg.WS_EX_TRANSPARENT, "Static", None, child, 0, 0, 200, 200, top, None, None, None)
        page = make(0, "Static", None, child, 0, 0, 100, 100, frame, None, None, None)
        assert bg.deepest_child_at(top, 50, 50) == page and bg.deepest_child_at(top, 150, 150) == top
    finally:
        bg.user32.DestroyWindow(top)


def _selection(field: int) -> tuple[int, int]:
    got = ctypes.windll.user32.SendMessageW(wt.HWND(field), 0xB0, 0, 0)  # EM_GETSEL
    return got & 0xFFFF, got >> 16


@pytest.mark.parametrize("name", ["Choice", "Plain choice"])
def test_the_focus_alone_presses_no_radio_button(net, name):
    app, act = net
    act("focus", name)
    assert app.wait_pressed(timeout=0.5) == []
    assert bg.thread_focus(app.hwnd["main"]) == _child(app.hwnd["main"], name)


@pytest.mark.parametrize("action", ["focus", "type"])
def test_a_field_that_keeps_the_focus_gets_no_text_meant_for_another_control(net, action):
    app, act = net
    _write_name(app, act, "wrong")
    with pytest.raises(GatewayError, match="keeps it") as e:
        act(action, "Choice", **({"text": "x"} if action == "type" else {}))
    assert e.value.code == "unavailable" and app.pressed == [] and bg.text_in(_name_field(app)) == "wrong"


# -- what a person can't use ---------------------------------------------------------------------------

@pytest.mark.parametrize("action", ["invoke", "click", "focus", "type"])
def test_a_greyed_out_net_check_box_is_left_alone(net, action):
    app, act = net
    with pytest.raises(GatewayError, match="greyed out") as e:
        act(action, "Greyed", **({"text": "x"} if action == "type" else {}))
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


def test_keys_go_to_the_window_when_its_only_field_is_greyed_out(slow):
    """Its shortcuts work all the same."""
    app, act, _ = slow
    assert bg.input_window(app.hwnd["main"]) == app.hwnd["edit"]
    ctypes.windll.user32.EnableWindow(wt.HWND(app.hwnd["edit"]), False)
    assert act("hotkey", combo="ctrl+s")["result"]["method"] == "posted_keys"
    assert bg.input_window(app.hwnd["main"]) == app.hwnd["main"]


def test_the_person_in_another_window_of_the_app_keeps_the_focus(tmp_path, monkeypatch):
    if not NetApp.COMPILER.exists():
        pytest.skip("no .NET Framework here")
    with NetApp(tmp_path, "asks") as app:
        ok, cancel = (_child(app.hwnd["question"], name) for name in ("OK", "Cancel"))
        assert bg.give_focus(ok) and bg.thread_focus(ok) == ok
        with monkeypatch.context() as m:
            m.setattr(bg, "in_app", None)
            assert bg.give_focus(ok)  # nothing to do
        with monkeypatch.context() as m:  # no window here is in front, and none active
            m.setattr(bg.user32, "GetForegroundWindow", lambda: app.hwnd["main"])
            m.setattr(bg, "_gui", lambda h: SimpleNamespace(hwndActive=app.hwnd["main"], hwndFocus=ok))
            assert not bg.give_focus(cancel)
        assert bg.thread_focus(ok) == ok


def test_enter_may_press_any_button_that_net_draws(net):
    """They don't say which is the default one."""
    app, _ = net
    names = ("Waits", "Done", "Check waits", "Choice", "Key")
    assert dict(core._buttons(app.hwnd["main"])) == dict.fromkeys(names, "\r") | {"Fails": "F\r", "Plain choice": ""}


def test_the_letter_of_an_item_of_an_open_net_menu_asks_as_a_click_on_it_does(net):
    app, act = net
    act("click", "Menu")
    with pytest.raises(GatewayError, match="not approved.*'Delete everything'"):
        act("hotkey", combo="d")
    assert app.pressed == []
    act("hotkey", combo="i")
    assert app.wait_pressed() == ["Item waits"]


@pytest.mark.parametrize("action", ["invoke", "click"])
def test_a_button_whose_own_code_failed_is_not_pressed_again(net, monkeypatch, action):
    app, act = net
    in_app, calls = bg.in_app, []

    def noted(hwnd, call, wait_s):  # the first error in a .NET program can take longer than a press is waited for
        began, came_back = time.monotonic(), None
        try:
            came_back = in_app(hwnd, call, max(wait_s, 3.0))
            return came_back
        finally:
            calls.append((came_back, round(time.monotonic() - began, 2)))

    monkeypatch.setattr(bg, "in_app", noted)
    with pytest.raises(GatewayError, match="own code.*look") as e:
        out, said = act(action, "Fails"), list(app.said)
        time.sleep(1)
        print("No error came.", out, "The calls into the app:", calls, "It said", said, "and a second later", app.said)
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


def test_a_web_page_that_changes_late_gets_one_click(slow, monkeypatch):
    app, act, _ = slow
    # Now and then the other picture lacks what was painted last, on a busy PC, and then no change is seen.
    monkeypatch.setattr(capture, "window_image", capture.printed_image)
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


def _combo_field(app) -> int:
    return next(h for h in w._enum_children(app.hwnd["main"]) if w.class_name(bg.user32.GetParent(h)) == "ComboBox")


def test_text_for_a_combo_box_goes_into_its_field(fields):
    app, act, _ = fields
    act("type", text="ann", auto_id="303")
    assert bg.text_in(_combo_field(app)) == "ann" and _text(app) == ""


def test_a_greyed_out_combo_box_gets_no_text(fields):
    app, act, _ = fields
    bg.give_focus(app.hwnd["number"])
    ctypes.windll.user32.EnableWindow(bg.user32.GetParent(_combo_field(app)), False)
    with pytest.raises(GatewayError, match="greyed out") as e:
        act("type", text="ann", auto_id="303")
    assert e.value.code == "unavailable" and bg.text_in(_combo_field(app)) == ""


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
