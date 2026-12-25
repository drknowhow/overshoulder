"""Windows in which the app draws its own controls, live: which keys press what there, and what a button says. The
apps lie right of every monitor and are never activated."""

import contextlib
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from bghelpers import WpfApp, live_service  # noqa: E402

from overshoulder import settings as st  # noqa: E402
from overshoulder.driver import background as bg  # noqa: E402
from overshoulder.driver import uia  # noqa: E402
from overshoulder.driver import windows as w  # noqa: E402
from overshoulder.gateway import errors as E  # noqa: E402


class Agent:
    """An agent with the app's main window as its scope, and the person who answers its questions, No at first."""

    def __init__(self, app, folder):
        self.app, self.yes, self.asked = app, False, []
        self.s = live_service(folder, approver=self)
        self.token = self.s.gw.registry.add("agent", window="allow")
        self.lease = self.s.acquire(self.token, f"window:{app.hwnd['main']}")["lease_id"]

    def approve(self, req) -> bool:
        self.asked.append(req["reason"])
        return self.yes

    def ref(self, name=None, kind=None, **by) -> str:
        [hit] = self.s.find(self.token, self.lease, name=name, control_type=kind, **by)
        return hit["ref"]

    def act(self, action, name=None, kind=None, **kw) -> dict:
        if name:
            kw["ref"] = self.ref(name, kind)
        return self.s.act(self.token, self.lease, action, method="background", **kw)

    def in_front(self, **focus) -> None:
        """From here on the app seems to be in front, where UI Automation tells which control has the focus."""
        self.s.gw.checks.foreground = lambda: self.app.hwnd["main"]
        self.s.gw.checks.focused_element = lambda: {"pid": self.app.proc.pid, "password": False, "texts": [], **focus}


@pytest.fixture(scope="module")
def folder(tmp_path_factory):
    if not WpfApp.COMPILER.exists():
        pytest.skip("no .NET Framework here")
    return tmp_path_factory.mktemp("apps")  # compiled once


@pytest.fixture
def wpf(folder, tmp_path, monkeypatch):
    with contextlib.ExitStack() as apps:
        def start(*args):
            app = apps.enter_context(WpfApp(folder, *args))
            monkeypatch.setattr(uia, "focus", lambda el: pytest.fail("it would bring the app in front"))
            agent = Agent(app, tmp_path / "-".join(args))
            apps.callback(agent.s.release, agent.token, agent.lease)
            return app, agent
        yield start


def test_what_can_be_pressed_in_a_window_is_read_with_its_letters(wpf):
    app, _ = wpf("Search", "asks")
    shown = {b.names[0]: b for b in uia.shown_buttons(app.hwnd["main"]) if b.wpf}
    assert {"Yes", "No", "Discard draft", "File"}.isdisjoint(shown)  # in the dialog, disabled, only opens a menu
    assert (shown["Delete files"].key, shown["Erase disk"].key) == ("D", "E")
    assert [shown[name].default for name in ("Search", "Discard", "Bold")] == [True, False, None]
    assert (shown["Erase disk"].kind, shown["Remove account"].kind) == ("checkbox", "hyperlink")
    assert "Delete" in shown[""].names and "Delete" in shown["Command"].names
    for hwnd, timeout_s in ((app.hwnd["main"], 0.0), (0xDEAD, 3.0)):  # too slow, gone
        with pytest.raises(RuntimeError, match="could not be read"):
            uia.shown_buttons(hwnd, timeout_s=timeout_s)


def test_a_letter_that_presses_delete_asks_or_is_refused(wpf):
    app, agent = wpf("Search")
    agent.act("focus", "one", "ListItem")
    with pytest.raises(E.ApprovalDenied, match="can press 'Delete files'"):
        agent.act("hotkey", combo="alt+d")
    for text in ("d", "odd"):
        with pytest.raises(E.Denied, match="'Delete files'.*ref of the field"):
            agent.act("type", text=text)
    with pytest.raises(E.ApprovalDenied, match="'Erase disk'"):
        agent.act("hotkey", combo="alt+e")
    assert app.wait_pressed(timeout=0.5) == [] and len(agent.asked) == 2
    agent.yes = True
    agent.act("hotkey", combo="alt+d")
    assert app.wait_pressed() == ["Delete files"]


def test_text_for_a_field_is_typed_there(wpf):
    app, agent = wpf("Search")
    agent.act("type", "Title", "Edit", text="odd one")
    agent.act("type", text=" by Jo")  # it still has the focus
    assert app.wait_pressed(timeout=0.5) == [] and agent.asked == [] and "Title: odd one by Jo" in app.said


def test_a_shortcut_gets_there_with_its_ctrl(wpf):
    """WPF looks for the left or the right key, as a keyboard has them."""
    app, agent = wpf("Search")
    agent.act("type", "Title", "Edit", text="one two")
    agent.act("hotkey", combo="ctrl+a")
    agent.act("type", text="Jo")
    assert "Title: Jo" in app.said


def test_text_that_wpf_would_drop_is_not_sent(wpf, monkeypatch):
    """The person is in another window of the app, and only one can be active."""
    app, agent = wpf("Search")
    monkeypatch.setattr(bg, "_beside", lambda hwnd: True)
    with pytest.raises(E.NeedsRealInput, match="drops keys unless one of its windows is active"):
        agent.act("type", "Title", "Edit", text="one two")
    agent.act("set_value", "Title", "Edit", value="one two")
    assert app.said == ["Title: one two"]


@pytest.mark.parametrize("name, kind, combo", [("Remove account", "Hyperlink", "enter"),
                                               ("Erase disk", "CheckBox", "space")])
def test_a_link_or_check_box_with_the_focus_is_not_pressed_unasked(wpf, name, kind, combo):
    app, agent = wpf("Search")
    agent.act("focus", name, kind)
    with pytest.raises(E.ApprovalDenied, match="can press"):
        agent.act("hotkey", combo=combo)
    assert app.wait_pressed(timeout=0.5) == []
    agent.yes = True
    agent.act("hotkey", combo=combo)
    assert app.wait_pressed() == [name]


def test_enter_in_front_is_judged_by_the_default_button(wpf):
    for default in ("Search", "Delete all"):
        app, agent = wpf(default)
        agent.act("focus", "one", "ListItem")
        agent.in_front(name="one", type="ListItem")
        agent.yes = True
        agent.act("hotkey", combo="enter")
        assert app.wait_pressed() == [default]
        # "Delete files" may be it as well: WPF says so only of a button without a letter.
        assert len(agent.asked) == 1


@pytest.mark.parametrize("name, kind", [("Overshoulder test app (WPF)", "Window"), ("Bold", "Button")])
def test_a_line_break_presses_the_default_button_whatever_ref_it_is_typed_at(wpf, name, kind):
    app, agent = wpf("Delete all")
    agent.act("focus", "one", "ListItem")
    with pytest.raises((E.ApprovalDenied, E.Denied), match="'Delete"):
        agent.act("type", name, kind, text="\n")
    assert app.wait_pressed(timeout=0.5) == []


@pytest.mark.parametrize("which", ["picture", "template"])
@pytest.mark.parametrize("action", ["invoke", "click"])
def test_a_button_that_says_delete_only_in_a_text_asks(wpf, which, action):
    app, agent = wpf("Search")
    ref = agent.ref(auto_id=which)
    with pytest.raises(E.ApprovalDenied, match="'Delete'"):
        agent.act(action, ref=ref)
    assert app.wait_pressed(timeout=0.5) == []


def test_a_click_beside_the_text_in_a_button_is_judged_by_it(wpf):
    app, agent = wpf("Search")
    agent.s.gw.settings_source = lambda: st.Settings(input_mode="full", ocr_enabled=False)  # what UI Automation says
    for which in ("picture", "template"):
        button = uia.element_state(agent.s.refs(agent.lease).cache.get(agent.ref(auto_id=which)))["rect"]
        with pytest.raises(E.ApprovalDenied, match="'Delete'"):
            agent.act("click", x=button.left + 3, y=button.top + 3)
    assert app.wait_pressed(timeout=0.5) == []


def test_a_click_on_a_field_under_a_button_asks_for_the_button(wpf):
    app, agent = wpf("Search")
    with pytest.raises(E.ApprovalDenied, match="'Discard'"):
        agent.act("click", "Notes", "Edit")
    agent.act("click", "Title", "Edit")
    assert app.wait_pressed(timeout=0.5) == [] and len(agent.asked) == 1


@pytest.mark.parametrize("action", ["click", "right_click", "invoke", "focus"])
def test_a_greyed_out_button_gets_nothing(wpf, action):
    """The app draws it, so Windows can't tell. A person's click there does nothing either."""
    app, agent = wpf("Search")
    agent.yes = True
    with pytest.raises(E.Unavailable, match="greyed out"):
        agent.act(action, "Discard draft", "Button")
    assert app.wait_pressed(timeout=0.5) == []


def test_an_app_has_a_focus_of_its_own_while_an_agent_types_in_it(wpf):
    """It drops the letters otherwise. Its window stays where it is, and afterwards the app has no active one."""
    app, agent = wpf("Search")
    main, front = app.hwnd["main"], w.foreground()
    assert not bg._gui(main).hwndActive
    agent.act("type", "Title", "Edit", text="one")
    agent.act("type", "Title", "Edit", text=" two")
    assert "Title: one two" in app.said and bg._gui(main).hwndActive == main and w.foreground() == front
    agent.s.release(agent.token, agent.lease)
    end = time.monotonic() + 5
    while bg._gui(main).hwndActive and time.monotonic() < end:
        time.sleep(0.01)
    assert not bg._gui(main).hwndActive and w.foreground() == front


def test_a_call_that_a_busy_app_does_late_leaves_the_focus_as_the_agents_want_it(wpf):
    main = wpf("Search")[0].hwnd["main"]

    def active():
        return bg._gui(main).hwndActive == main

    assert not bg.own_focus(main, lambda: False) and not active()  # its lease has ended
    assert bg.own_focus(main) and active()
    bg.leave_focus(main, lambda: True)  # the next agent has the window by now
    assert active()
    bg.leave_focus(main)
    ends = iter([True, False])
    assert not active() and not bg.own_focus(main, lambda: next(ends)) and not active()


def test_a_dialog_the_app_draws_gets_a_name_but_no_yes(wpf):
    app, agent = wpf("Search", "asks")
    agent.act("focus", "Name", "Edit")
    agent.act("type", text="John")  # though "n" is marked on "No"
    with pytest.raises(E.Denied, match="'Yes'.*ref of the field"):
        agent.act("type", text="Joy")
    agent.act("type", "Name", "Edit", text=" Joy")
    for combo in ("alt+y", "enter"):
        with pytest.raises(E.ApprovalDenied, match="'Yes', in a dialog that says 'Confirm Delete 3 files"):
            agent.act("hotkey", combo=combo)
    assert app.wait_pressed(timeout=0.5) == [] and "Name: John Joy" in app.said
