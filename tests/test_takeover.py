"""The badge on an agent's window, and the window that the person takes from the agent and hands back."""

import ctypes
import sys
import threading
import time
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from test_gateway import ok_checks  # noqa: E402
from test_mcp_server import call, daemon  # noqa: E402, F401
from test_several import Team, in_thread, scope_of  # noqa: E402

from overshoulder import approvals, badge, brand  # noqa: E402
from overshoulder import scope as sc  # noqa: E402
from overshoulder import settings as st  # noqa: E402
from overshoulder.askbox import INJECTED  # noqa: E402
from overshoulder.driver import overlay  # noqa: E402
from overshoulder.driver import windows as w  # noqa: E402
from overshoulder.driver.windows import Rect  # noqa: E402
from overshoulder.gateway import errors as E  # noqa: E402
from overshoulder.gateway.guard import widened_settings  # noqa: E402
from overshoulder.gateway.onscreen import TAKEN_FILE, Taken, View, doing, plain  # noqa: E402
from overshoulder.watchdog import is_shown, outline_colour  # noqa: E402


@pytest.fixture
def team(tmp_path):
    return Team(tmp_path)


def lease_of(team, session):
    return team.g.leases.of(team.session(session).session)


def take(team, spec):
    """An agent with this window: the key of its session, and its lease."""
    request = team.session()
    return request.session.key, team.take(spec, request)


def look(team, lease):
    with team.g.turn:
        return team.g.run(team.token, lease, "observe", lambda t, p: [], read_only=True)


# -- taking a window over, and handing it back ---------------------------------------------------------

def test_a_window_that_the_person_takes_is_theirs_until_they_hand_it_back(team):
    key, lease = take(team, "window:1")
    assert team.click(lease)["ok"] and team.g.take_over("window:1")
    held = lease_of(team, key)
    for one in (lease, held.id):  # by what it had, and by what it has now
        with pytest.raises(E.TakenOver, match="hand it back"):
            team.click(one, window=1)
        with pytest.raises(E.TakenOver):
            look(team, one)
    with pytest.raises(E.TakenOver):  # nor may another agent have it
        team.take("window:1")
    assert team.take("window:2")

    assert team.g.hand_back("window:1") and lease_of(team, key) is held and held.id != lease
    with pytest.raises(E.LookFirst):  # whatever they did there, the agent has not seen
        team.click(held.id)
    look(team, held.id)
    assert team.click(held.id)["ok"]
    with pytest.raises(E.TakenOver):  # what it had before stays gone
        team.click(lease, window=1)


def test_an_agent_keeps_its_name_and_colour_but_nothing_it_was_allowed(team):
    team.take("window:1")
    key, lease = take(team, "window:2")
    before = team.g.leases.get(lease)
    before.meta.update(file_dialogs={7}, steps=["a step"], pointer={"x": 1})
    team.g.take_over("window:2")
    now = lease_of(team, key)
    assert (now.place, now.label, now.scope) == (before.place, before.label, before.scope) == (1, "agent 2", now.scope)
    assert not {"file_dialogs", "steps", "pointer"} & now.meta.keys()


def test_what_an_agent_is_just_typing_stops(team):
    key, lease = take(team, "window:1")
    begun, typed = threading.Event(), []

    def keys(target, params):
        for _ in range(200):
            params["abort"]()
            typed.append("a")
            begun.set()
            time.sleep(0.01)

    step, got = in_thread(team.click, lease, keys)
    begun.wait(5)
    team.g.take_over("window:1")
    n = len(typed)
    step.join(5)
    assert isinstance(got["error"], E.TakenOver) and len(typed) <= n + 1


def test_the_question_about_it_closes(tmp_path):
    shown = threading.Event()

    def box(q, stop):
        shown.set()
        stop.wait(10)

    chain = approvals.ApproverChain(lambda: [SimpleNamespace(name="screen", ask=box)], 60)
    team = Team(tmp_path, approver=chain)
    _, lease = take(team, "window:1")
    step, got = in_thread(team.click, lease, name="Send")
    assert shown.wait(5) and team.g.shown()[0].say == "waits for your answer"
    team.g.take_over("window:1")
    step.join(5)
    assert isinstance(got["error"], E.TakenOver) and not chain.asking


def test_a_pause_does_not_close_a_question(tmp_path):
    shown, answer = threading.Event(), threading.Event()

    def box(q, stop):
        shown.set()
        return answer.wait(10)

    team = Team(tmp_path, approver=approvals.ApproverChain(lambda: [SimpleNamespace(name="screen", ask=box)], 60))
    _, lease = take(team, "window:1")
    step, got = in_thread(team.click, lease, name="Send")
    assert shown.wait(5)
    team.g.leases.pause("an operator", kind="operator")
    time.sleep(0.3)
    assert step.is_alive()
    team.g.leases.resume()
    answer.set()
    step.join(5)
    assert got["result"]["ok"]


def test_a_window_they_have_is_hidden_from_an_agent_with_the_whole_screen(team, monkeypatch):
    take(team, "window:7")
    team.g.take_over("window:7")
    screen = team.g.leases.get(team.take("screen:all")).scope
    screen._visible_windows = lambda: [(7, Rect(0, 0, 50, 50)), (8, Rect(60, 0, 90, 50))]
    assert screen.hidden_rects() == [Rect(0, 0, 50, 50)]
    assert screen.owns_window(8) and not screen.owns_window(7)
    team.g.hand_back("window:7")
    assert screen.owns_window(7) and not screen.hidden_rects()


def test_the_one_that_waited_does_not_go_on_beside_an_agent_with_the_whole_screen(team):
    key, _ = take(team, "window:1")
    team.g.take_over("window:1")
    held = lease_of(team, key).id
    team.take("screen:all")
    team.g.hand_back("window:1")
    with pytest.raises(E.LeaseRevoked, match="another agent works there now"):
        team.click(held, window=1)


def test_the_whole_screen_can_be_theirs(team):
    key, _ = take(team, "screen:all")
    assert team.g.shown()[0].hwnd == 0 and team.g.take_over("screen:all")
    with pytest.raises(E.TakenOver):
        team.take("window:3")
    team.g.hand_back("screen:all")
    with pytest.raises(E.LeaseBusy):  # the agent has it again
        team.take("window:3")


def test_one_that_waits_for_them_keeps_its_place(tmp_path):
    """Or more agents than the person allows would work once they hand the window back."""
    team = Team(tmp_path, agents=1)
    take(team, "window:1")
    team.g.take_over("window:1")
    with pytest.raises(E.LeaseBusy, match="as many agents work already"):
        team.take("window:2")


def test_a_panic_ends_the_agents_but_the_window_stays_theirs(team):
    take(team, "window:1")
    take(team, "window:2")
    team.g.take_over("window:1")
    team.g.panic("the panic key")
    assert {(v.key, v.kind) for v in team.g.shown()} == {("window:1", "yours"), ("window:2", "stopped")}
    team.g.leases.unpause("panic")
    with pytest.raises(E.TakenOver):
        team.take("window:1")
    team.g.hand_back("window:1")
    assert team.take("window:1") and [v.kind for v in team.g.shown()] == ["works"]


def test_it_stays_theirs_when_the_gateway_starts_again(tmp_path):
    team = Team(tmp_path)
    take(team, "window:1")
    team.g.take_over("window:1")
    path = team.g.registry.path.parent / TAKEN_FILE
    assert Taken(path, scope_of).holds(1)

    def another_program(spec):
        s = scope_of(spec)
        s.binding.owner_pid = 5  # Windows gave its number to a window of another program
        return s

    assert not Taken(path, another_program).holds(1)
    team.g.hand_back("window:1")
    assert not path.exists()


def test_a_file_that_makes_no_sense_takes_nothing(tmp_path):
    for text in ("{", "[1]", '[{"scope": "window:1"}]', "{}"):
        (tmp_path / TAKEN_FILE).write_text(text, encoding="utf-8")
        assert not Taken(tmp_path / TAKEN_FILE, scope_of)


def test_a_window_that_is_closed_is_nobodys(team):
    take(team, "window:1")
    team.g.take_over("window:1")

    def gone():
        raise RuntimeError("the window is gone")

    next(iter(team.g.taken.all().values())).check_alive = gone
    assert not team.g.taken.all() and not team.g.taken


def test_agents_over_mcp_do_not_see_it(daemon, monkeypatch):  # noqa: F811
    d, port, token = daemon
    monkeypatch.setattr(sc.w, "top_windows", lambda: [w.WindowInfo(n, f"Window {n}", "Win", 1, "app.exe", BOUNDS)
                                                      for n in (16, 32)])
    d.gw.checks, d.gw.scope_factory = ok_checks(), scope_of
    d.gw.taken.add(scope_of("window:16"))
    listed = str(call(port, token, "windows"))
    assert "Window 32" in listed and "Window 16" not in listed
    assert d.svc.busy_windows(None)(16) and not d.svc.busy_windows(None)(32)  # nor does a wait look at it
    assert "taken_over" in str(call(port, token, "take_scope", {"scope": "window:16"}))


# -- what the badge says -------------------------------------------------------------------------------

def test_the_badge_says_what_the_agent_does(team):
    _, lease = take(team, "window:1")
    assert team.g.shown()[0].say == "has this window"
    during = []
    team.click(lease, lambda t, p: during.append(team.g.shown()[0]) or {"background": True})
    assert (during[0].say, during[0].kind, during[0].button) == ("clicking Next", "works", "Take over")
    team.g.leases.get(lease).meta["presence"] = SimpleNamespace(here=lambda: True)
    assert (team.g.shown()[0].kind, team.g.shown()[0].say) == ("waits", "waits while you work here")


@pytest.mark.parametrize("args, words", [
    (("type", "Address"), "typing in Address"), (("type",), "typing"), (("invoke", "Save"), "clicking Save"),
    (("hotkey", "Address", "ctrl+s"), "pressing Ctrl+S"), (("screenshot", "Address"), "looking"),
    (("click", "Total\u202e\n sum " + "x" * 40), "clicking Total sum xxxxxxxxxxxxxxx\u2026")])
def test_it_says_that_in_a_few_words(args, words):
    assert doing(*args) == words and len(plain("y" * 80)) == 26


def test_the_colour_tells_the_agents_apart():
    assert outline_colour({"state": "works", "place": 1}, {}) == brand.AGENT_COLOURS[1] != brand.AGENT_COLOURS[0]
    assert outline_colour({"state": "waits", "place": 1}, {}) == brand.PAUSED_AMBER
    assert outline_colour({"state": "stopped"}, {}) == brand.STOP_RED
    assert outline_colour({"place": 0}, {"paused": "panic"}) == brand.STOP_RED  # from a gateway of 0.1
    assert not is_shown({"outlined": False}) and is_shown({"state": "works"})


def contrast(a, b):
    from PIL import ImageColor

    def light(colour):
        parts = [c / 255 for c in ImageColor.getrgb(colour)]
        r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in parts)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    hi, lo = sorted((light(a), light(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_its_writing_can_be_read():
    assert all(contrast(c, "white") >= 4.5 for c in brand.AGENT_COLOURS)
    assert all(contrast(c, brand.INK) >= 4.5 for c in (brand.PAUSED_AMBER, brand.STOP_RED, "white"))


BOUNDS = Rect(-8800, -8800, -8100, -8300)
WORKS = View("window:1", 0, BOUNDS, "works", "agent 1", "typing", 0, "Take over")
YOURS = View("window:1", 0, BOUNDS, "yours", "Yours", "no agent acts or looks here", 0, "Hand back")


def test_the_picture_has_the_button_where_it_is_pressed():
    img, button = badge.draw(WORKS)
    assert img.height == 38 and button.contains(button.left + 5, 19) and button.right < img.width
    assert img.getpixel((2, 2)) == (0x25, 0x63, 0xEB) and img.getpixel((button.left + 8, 10)) == (255, 255, 255)
    twice, _ = badge.draw(WORKS, 2.0)
    assert twice.height == 76 and abs(twice.width - 2 * img.width) < 8
    assert badge.draw(View("k", 0, BOUNDS, "stopped", "Stopped", "you pressed Ctrl+Alt+P"))[1] is None


@pytest.mark.parametrize("bounds, at", [
    (Rect(200, 200, 900, 700), (195, 157)),  # on top of the window
    (Rect(200, 20, 900, 700), (195, 705)),  # no room there: under it
    (Rect(0, 0, 1920, 1040), (810, 0)),  # nor there: inside, at the top
    (Rect(1800, 200, 1900, 700), (1620, 157))])  # never past the edge of the screen
def test_where_it_goes(bounds, at):
    assert badge.place(bounds, (300, 38), Rect(0, 0, 1920, 1040), 5) == at


def test_the_person_can_move_it_to_the_side():
    work = Rect(0, 0, 1920, 1040)
    assert badge.place(Rect(0, 0, 1920, 1040), (300, 38), work, 5, shift=-200) == (610, 0)
    assert badge.place(Rect(0, 0, 1920, 1040), (300, 38), work, 5, shift=5000) == (1620, 0)


# -- pressing it --------------------------------------------------------------------------------------

@pytest.fixture
def one(monkeypatch):
    """A badge on screen, with the clicks of a hand and a clock that stands still."""
    now, presses = [1000.0], []
    monkeypatch.setattr(badge.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(badge, "_click_origin", lambda: b.origin)
    monkeypatch.setattr(badge, "_monitor", lambda bounds: (Rect(-9000, -9000, -7000, -7000), 1.0))  # out of sight
    group = badge.Badges(lambda: [], lambda *a: None)
    proc = badge.WNDPROC(group._proc)
    cls = badge._WNDCLASS(proc=proc, name=badge.CLASS)
    assert badge.user32.RegisterClassW(ctypes.byref(cls))
    b = badge.Badge(WORKS, lambda view, by_program: presses.append((view.button, by_program)))
    b.origin, b.now, b.presses = badge.HARDWARE, now, presses
    b.show(WORKS)
    yield b
    b.close()
    badge.user32.UnregisterClassW(badge.CLASS, None)


def click(b, between=lambda: None):
    x, y = b.button.center()
    b.mouse(badge.WM_LBUTTONDOWN, x, y)
    between()
    b.mouse(badge.WM_LBUTTONUP, x, y)


def test_a_press_counts_once_it_has_been_there_a_moment(one):
    click(one)
    assert not one.presses  # it was meant for what was there before
    one.now[0] += 0.5
    click(one)
    assert one.presses == [("Take over", False)]


def test_a_double_click_does_not_hand_the_window_back(one):
    one.now[0] += 5
    click(one)
    one.show(YOURS)
    one.now[0] += 0.5
    click(one)
    assert len(one.presses) == 1
    one.now[0] += 0.6
    click(one)
    assert one.presses[1] == ("Hand back", False)


def test_a_press_that_began_on_another_button_does_nothing(one):
    one.now[0] += 5
    click(one, between=lambda: one.show(YOURS))
    assert not one.presses


def test_an_agent_cannot_press_it(one):
    one.now[0] += 5
    one.origin = badge.NO_INPUT  # a message that a program posted, or a click that we made for an agent
    click(one)
    assert not one.presses
    one.origin = INJECTED  # a click from a remote-control app may be the person's, and the log says so
    click(one)
    assert one.presses == [("Take over", True)]


def test_after_it_has_moved_it_sleeps_again(one):
    one.now[0] += 5
    one.show(View(**{**WORKS.__dict__, "bounds": Rect(-8700, -8700, -8100, -8300)}))
    click(one)
    assert not one.presses


def test_it_is_no_window_that_an_agent_can_see(one):
    user32 = ctypes.WinDLL("user32")
    assert user32.IsWindowVisible(one.hwnd) and w.is_overlay(one.hwnd)
    assert one.hwnd not in [h for h, _ in w.visible_windows()] + [x.hwnd for x in w.top_windows()]
    how = ctypes.c_uint32()
    assert user32.GetWindowDisplayAffinity(one.hwnd, ctypes.byref(how)) and how.value == overlay.WDA_EXCLUDEFROMCAPTURE


def test_the_badge_works_when_a_look_fails(monkeypatch):
    looks = []

    def source():
        looks.append(1)
        if len(looks) == 1:
            raise RuntimeError("a scope was just closing")
        return []

    group = badge.Badges(source, lambda *a: None)
    group.start()
    end = time.time() + 5
    while len(looks) < 3 and time.time() < end:
        time.sleep(0.02)
    group.stop()
    assert len(looks) >= 3


def test_the_press_goes_to_the_gateway(team):
    take(team, "window:1")
    team.g.badge_pressed(team.g.shown()[0])
    view, = team.g.shown()
    assert (view.kind, view.button) == ("yours", "Hand back")
    team.g.badge_pressed(view, by_program=True)
    assert team.g.shown()[0].kind == "works"
    rows = [r for r in team.g.log.tail() if r["event"] in ("taken_over", "handed_back")]
    assert [(r["event"], r.get("by_program")) for r in rows] == [("taken_over", None), ("handed_back", True)]


def test_without_badges_a_window_can_still_be_handed_back(team):
    take(team, "window:1")
    take(team, "window:2")
    team.g.take_over("window:1")
    team.settings.show_badge = False
    assert [v.kind for v in team.g.shown()] == ["yours"]
    assert "badge" in widened_settings({}, {"show_badge": False})[0] and st.Settings().show_badge


def test_an_agent_with_the_whole_screen_is_told_whose_window_it_is(team):
    take(team, "window:7")
    team.g.take_over("window:7")
    lease = team.take("screen:all")
    with pytest.raises(E.TakenOver):
        team.click(lease, window=7)
    assert team.click(lease, window=8)["ok"]


def test_a_window_taken_while_a_step_is_checked(team):
    _, lease = take(team, "window:1")
    team.g.checks.desktop = lambda: team.g.take_over("window:1")  # after the check of the lease
    with pytest.raises(E.TakenOver):
        team.click(lease)
