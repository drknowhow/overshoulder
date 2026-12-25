"""Windows that the person moved to a Windows desktop named "Agents": they are found, and worked in only where the
person's own screen stays as it is."""

import sys
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from bghelpers import NetApp, Win32App, WpfApp  # noqa: E402
from test_gateway import gateway_for_tests, ok_checks  # noqa: E402
from test_several import Team, borrow  # noqa: E402

from overshoulder import scope as sc  # noqa: E402
from overshoulder import settings as st  # noqa: E402
from overshoulder import waits  # noqa: E402
from overshoulder.driver import desktops  # noqa: E402
from overshoulder.driver import windows as w  # noqa: E402
from overshoulder.driver.windows import Rect, WindowInfo  # noqa: E402
from overshoulder.gateway import errors as E  # noqa: E402
from overshoulder.gateway.guard import widened_settings  # noqa: E402
from overshoulder.service import Service  # noqa: E402

HERE, THERE, OTHER = 0x10, 0x20, 0x30


# -- which desktop a window is on ---------------------------------------------------------------

@pytest.fixture
def windows_says(monkeypatch):
    """What Windows says of a window: who hides it, whether it is on the desktop in view, and the name of its own."""
    says = SimpleNamespace(cloak=w.BY_SHELL, in_view=False, name="Agents", asked=0)

    def create(*_, **__):
        says.asked += 1
        if says.name is None:
            raise OSError("no such service")
        return SimpleNamespace(IsWindowOnCurrentVirtualDesktop=lambda h: says.in_view,
                               GetWindowDesktopId=lambda h: "{1}")

    import comtypes
    monkeypatch.setattr(comtypes, "CoCreateInstance", create)
    monkeypatch.setattr(w, "cloak", lambda hwnd: says.cloak)
    monkeypatch.setattr(desktops, "_name", lambda desktop: says.name)
    return says


@pytest.mark.parametrize("name,its", [("Agents", True), (" agents ", True), ("Work", False), ("", False)])
def test_the_desktop_for_agents_goes_by_its_name(windows_says, name, its):
    windows_says.name = name
    assert desktops.elsewhere(THERE) and desktops.is_for_agents(THERE) is its


def test_a_window_in_view_is_on_no_other_desktop(windows_says):
    windows_says.cloak = 0
    assert not desktops.elsewhere(HERE) and not desktops.is_for_agents(HERE) and windows_says.asked == 0


def test_an_app_that_windows_put_to_sleep_is_on_no_other_desktop(windows_says):
    windows_says.in_view = True
    assert not desktops.elsewhere(THERE) and not desktops.is_for_agents(THERE)


def test_if_windows_does_not_say_a_hidden_window_counts_as_elsewhere_but_is_not_offered(windows_says):
    windows_says.name = None
    assert desktops.elsewhere(THERE) and not desktops.is_for_agents(THERE)


def test_the_real_service_answers():
    assert desktops._ask(lambda manager: isinstance(manager, desktops._interface()), unsaid=None)
    assert desktops._ask(lambda manager: manager.GetWindowDesktopId(0), unsaid="no such window") == "no such window"
    assert desktops._name("{00000000-0000-0000-0000-000000000000}") == ""


@pytest.mark.parametrize("fails", [False, True])
def test_com_ends_after_its_object_is_let_go_of(monkeypatch, fails):
    import comtypes
    steps = []

    class Manager:
        def __del__(self):
            steps.append("released")

    def question(manager):
        steps.append("asked")
        if fails:
            raise OSError("the service is gone")
        return "said"

    monkeypatch.setattr(comtypes, "CoInitializeEx", lambda mode: steps.append("begun"))
    monkeypatch.setattr(comtypes, "CoUninitialize", lambda: steps.append("ended"))
    monkeypatch.setattr(comtypes, "CoCreateInstance", lambda *_, **__: Manager())
    assert desktops._ask(question, unsaid="not said") == ("not said" if fails else "said")
    assert steps == ["begun", "asked", "released", "ended"]


# -- finding them -------------------------------------------------------------------------------

@pytest.fixture
def three(monkeypatch):
    """Three windows with a dialog each: in view, on "Agents" and on another desktop."""
    infos = {h: WindowInfo(h, f"App {h}", "App", 1, "app.exe", Rect(0, 0, 10, 10)) for h in (HERE, THERE, OTHER)}
    monkeypatch.setattr(desktops, "is_for_agents", lambda hwnd: hwnd == THERE)
    monkeypatch.setattr(w, "top_windows", lambda also=lambda h: False: [
        x for x in infos.values() if x.hwnd == HERE or also(x.hwnd)])
    return infos


def test_agents_find_the_windows_on_their_desktop_and_no_other(tmp_path, three):
    settings = st.Settings()
    g = gateway_for_tests(tmp_path, checks=ok_checks(), settings_source=lambda: settings)
    svc, token = Service(g, shots_dir=tmp_path / "shots"), g.registry.add("agent", window="allow")
    assert [(x["hwnd"], x.get("desktop")) for x in svc.windows(token)] == [(HERE, None), (THERE, "Agents")]
    settings.agents_desktop = False
    assert [x["hwnd"] for x in svc.windows(token)] == [HERE]


def test_a_wait_sees_them_too(three):
    del three[THERE]
    waiter = waits.Waiter([{"kind": "window_appears", "process": "app.exe"}], st.Settings())
    three[THERE] = WindowInfo(THERE, "Done", "App", 1, "app.exe", Rect(0, 0, 10, 10))
    assert waiter.check().hwnd == THERE
    with pytest.raises(waits.WaitError, match="no window"):
        waits.Waiter([{"kind": "window_closes", "title_re": "Done"}], st.Settings(agents_desktop=False))
    with pytest.raises(waits.WaitError, match="no window"):
        waits.Waiter([{"kind": "window_closes", "title_re": f"App {OTHER}"}], st.Settings())


def test_a_wait_tells_nothing_more_of_a_window_that_the_agent_may_not_see_by_now(three, monkeypatch):
    monkeypatch.setattr(w, "is_window", lambda hwnd: hwnd not in gone)
    monkeypatch.setattr(w, "title", lambda hwnd: "Another title")
    gone = set()
    title, closes = ([{"kind": kind, "title_re": f"App {THERE}"}] for kind in ("title_changes", "window_closes"))
    for left in (st.Settings(agents_desktop=False), st.Settings(wait_processes=["other.exe"]), "hidden"):
        settings, hidden = (st.Settings(), frozenset({"app.exe"})) if left == "hidden" else (left, frozenset())
        waiter = waits.Waiter(title, st.Settings())
        seen = waiter.check()
        assert seen.hwnd == THERE and waiter.may_tell(seen)
        waiter.refresh(settings, hidden)
        assert waiter.check() is None and not waiter.may_tell(seen)
    waiter = waits.Waiter(closes, st.Settings())
    gone.add(THERE)
    seen = waiter.check()
    assert "window closed" in seen.detail and waiter.may_tell(seen)
    waiter.refresh(st.Settings(), frozenset({"app.exe"}))
    assert waiter.check() is None and not waiter.may_tell(seen)


def test_the_dialogs_of_a_window_there_are_its_own(monkeypatch):
    """Windows hides them with it. One that an app in view hides is not shown to anybody."""
    from ctypes import wintypes as wt
    hidden = {THERE, THERE + 1, HERE + 1}

    def enum(callback, _):
        for h in (HERE, HERE + 1, THERE, THERE + 1):
            callback(wt.HWND(h).value, 0)
        return True

    monkeypatch.setattr(w, "user32", SimpleNamespace(EnumWindows=enum, IsWindowVisible=lambda h: True))
    monkeypatch.setattr(w, "is_owned_by", lambda h, owner: h == owner + 1)
    monkeypatch.setattr(w, "is_cloaked", lambda h: h in hidden)
    monkeypatch.setattr(w, "frame_bounds", lambda h: Rect(0, 0, 9, 9))
    assert [h for h, _ in w.owned_windows(THERE)] == [THERE + 1] and w.owned_windows(HERE) == []


# -- working in them ----------------------------------------------------------------------------

@pytest.fixture
def away(tmp_path):
    """An agent in a window that the person moved to another desktop, and what is known of the app."""
    team = Team(tmp_path, checks={"elsewhere": lambda h: team.away, "shows_pages": lambda h: team.browser,
                                  "jumped": lambda h: team.jumped})
    team.away, team.browser, team.jumped = True, False, False
    return team


def test_an_app_there_is_worked_in_in_the_background(away):
    assert away.click(away.take("window:16"))["ok"]


@pytest.mark.parametrize("mode", ["borrow", "full"])
def test_the_persons_mouse_and_keyboard_are_not_used_there(away, mode):
    """Their screen would switch to that desktop."""
    away.settings.input_mode = mode
    lease, done = away.take("window:16"), []
    with pytest.raises(E.NeedsRealInput, match="another desktop"):
        away.click(lease, borrow(done, "click"))
    away.away = False
    assert away.click(lease, borrow(done, "click"))["ok"] and done == ["click"]


def test_a_browser_there_is_left_alone_until_it_is_back(away):
    away.browser = True
    with pytest.raises(E.OtherDesktop, match="browser.*Ask the person to move it"):
        away.take("window:16")
    away.away = False
    lease = away.take("window:16")
    assert away.click(lease)["ok"]
    away.away, sent = True, []
    with pytest.raises(E.OtherDesktop) as e:
        away.click(lease, lambda t, p: sent.append(1))
    assert e.value.code == "other_desktop" and not sent
    away.away = False
    assert away.click(lease)["ok"]


@pytest.mark.parametrize("check", ["abort", "gate"])
def test_a_browser_that_is_moved_there_in_the_middle_of_a_step_gets_nothing_more(away, check):
    away.away, away.browser, sent = False, True, []

    def perform(_, p):
        p[check]()
        sent.append("one")
        away.away = True  # as while the person is asked, or between two letters
        p[check]()
        sent.append("two")

    with pytest.raises(E.OtherDesktop):
        away.click(away.take("window:16"), perform)
    assert sent == ["one"]


def test_a_window_that_is_moved_there_while_the_agent_waits_for_the_mouse_does_not_come_in_front(away, monkeypatch):
    away.away, front, done = False, [], []
    away.settings.input_mode = "borrow"
    monkeypatch.setattr(away.g, "_wait_for_person", lambda *_: setattr(away, "away", True) or 0.0)
    monkeypatch.setattr(away.g, "_bring_scope_forward", lambda *_: front.append(1))
    with pytest.raises(E.NeedsRealInput, match="another desktop"):
        away.click(away.take("window:16"), borrow(done, "click"))
    assert not front and not done


def test_the_mouse_stops_when_its_window_is_moved_there(away):
    away.away, away.settings.input_mode, sent = False, "full", []

    def perform(_, p):
        with p["borrow"]() as b:
            b.check()
            away.away = True
            b.abort()
            sent.append(1)

    with pytest.raises(E.NeedsRealInput, match="another desktop"):
        away.click(away.take("window:16"), perform)
    assert not sent


def test_a_screen_does_not_show_a_window_that_was_moved_there(away):
    """An agent may still know a control of it from before."""
    away.away, screen = False, away.take("screen:all")
    assert away.click(screen, window=16)["ok"]
    away.away = True
    with pytest.raises(E.OtherDesktop, match="screen"):
        away.click(screen, window=16)


@pytest.mark.parametrize("action", ["unmark", "record_stop"])
def test_what_an_agent_began_it_can_end_wherever_the_window_is(away, action):
    away.away, away.browser = False, True
    lease = away.take("window:16")
    away.away = True
    with away.g.turn:
        assert away.g.run(away.token, lease, action, lambda t, p: {}, read_only=True)["ok"]
        with pytest.raises(E.OtherDesktop):
            away.g.run(away.token, lease, "observe", lambda t, p: {}, read_only=True)


def test_a_browser_is_moved_there_while_an_agent_waits_for_something_in_it(away):
    away.away, away.browser = False, True
    lease = away.take("window:16")
    scope = away.g.leases.get(lease).scope
    with away.g.turn:
        away.g._rest(away.token, lease, scope, 0)
        away.away = True
        with pytest.raises(E.OtherDesktop):
            away.g._rest(away.token, lease, scope, 0)


def test_an_app_that_came_in_front_from_there_is_left_alone_until_it_is_back(away):
    lease = away.take("window:16")
    assert away.click(lease)["ok"]
    away.jumped = True
    with pytest.raises(E.OtherDesktop, match="comes in front by itself"):
        away.click(lease)
    away.away = False
    assert away.click(lease)["ok"]


def test_switching_it_on_gives_agents_more():
    on, off = {"agents_desktop": True}, {"agents_desktop": False}
    assert widened_settings(off, on) and not widened_settings(on, off)


def test_the_kinds_of_apps_that_stay_with_the_person(monkeypatch):
    from overshoulder.driver import background as bg
    monkeypatch.setattr(w, "class_name", {1: "Notepad", 2: "Chrome_WidgetWin_1", 3: "Shell"}.get)
    monkeypatch.setattr(bg, "_first_child", lambda top, cls: 9 if top == 3 and cls == bg.WEB_PAGE else 0)
    assert [bg.shows_pages(h) for h in (1, 2, 3)] == [False, True, True]


def test_find_windows_takes_those_out_of_view_only_when_asked(three):
    assert [x.hwnd for x in sc.find_windows(process="app.exe")] == [HERE]
    assert [x.hwnd for x in sc.find_windows(process="app.exe", also=lambda h: h == OTHER)] == [HERE, OTHER]


# -- reading them -------------------------------------------------------------------------------

def told_of(window):
    """What agents, and the checks before an action, get to know of a window."""
    from overshoulder.driver import uia
    walked = uia.walk(uia.ElementCache(), window)
    points = [r for r in (uia._rect(e.info) for e in walked[1:]) if not r.empty]
    return {
        "walk": sorted((e.info.name or "", e.info.control_type or "", str(uia._rect(e.info))) for e in walked),
        "read_all": sorted(str((c.name, c.kind, c.rect, c.state, c.password)) for c in uia.read_all(window)),
        "buttons": sorted(map(str, uia.shown_buttons(window))), "places": sorted(map(str, uia.places(window))),
        "passwords": uia.password_rects(window),
        "at": [uia.element_in_window_at(window, *r.center()) for r in points]}


@pytest.fixture(params=["classic", "net", "wpf"])
def app(request, tmp_path):
    if request.param != "classic" and not NetApp.COMPILER.exists():
        pytest.skip("no .NET Framework here")
    make = {"classic": lambda: Win32App("press", "hunter2"), "net": lambda: NetApp(tmp_path),
            "wpf": lambda: WpfApp(tmp_path, "Go", "asks")}[request.param]
    with make() as app:
        yield app


def test_a_window_that_closes_during_the_walk_takes_no_other_along(monkeypatch):
    from overshoulder.driver import uia

    def info(hwnd):
        if hwnd == 2:
            raise OSError("it has closed")
        return SimpleNamespace(element=SimpleNamespace(CurrentNativeWindowHandle=hwnd), children=lambda: [])

    monkeypatch.setattr(uia, "UIAElementInfo", info)
    kids = uia._children(info(9), {9: [1, 2, 3], 3: [4]})
    assert [k.element.CurrentNativeWindowHandle for k in kids] == [1, 3]


def test_a_window_there_tells_as_much_as_in_view(app, monkeypatch):
    """UI Automation leaves the dialogs of such a window and the windows inside it out of its tree, and each has to be
    asked itself. Here the window is in view, so that nothing may be told twice either."""
    main = app.hwnd["main"]
    tops = [main, *(h for h, _ in w.owned_windows(main))]
    in_view = {h: told_of(h) for h in tops}
    monkeypatch.setattr(w, "is_cloaked", lambda hwnd: True)
    there = {h: told_of(h) for h in tops}
    if isinstance(app, NetApp):  # items of its menus and lists have no id by which to tell that they were there before
        in_view, there = ({h: {k: v if k == "at" else set(map(str, v)) for k, v in told.items()}
                           for h, told in x.items()} for x in (in_view, there))
    assert there == in_view


def test_what_ui_automation_leaves_out_of_a_window_there_is_asked_for(app, monkeypatch):
    from overshoulder.driver import uia
    main = app.hwnd["main"]
    in_view = {h: told_of(h) for h in uia.roots_for_window(main)}
    if not w.windows_inside(main):
        pytest.skip("the app draws all of its controls in one window")
    real = uia.UIAElementInfo

    class Info(real):
        """What it says of a window on another desktop."""
        def children(self, **kw):
            return [k for k in super().children(**kw) if not k.element.CurrentNativeWindowHandle]

    monkeypatch.setattr(uia, "UIAElementInfo", Info)
    assert len(uia.walk(uia.ElementCache(), main)) < len(in_view[main]["walk"])
    monkeypatch.setattr(w, "is_cloaked", lambda hwnd: True)
    assert {h: told_of(h)["walk"] for h in in_view} == {h: x["walk"] for h, x in in_view.items()}
