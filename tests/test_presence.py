"""The person in an agent's window: it stops, and looks before it goes on (gateway.presence)."""

import threading
import time
from dataclasses import replace

import pytest
from test_gateway import Clock, FakeScope, ok_checks

from overshoulder import settings as st
from overshoulder.driver import acts
from overshoulder.driver.input import OURS
from overshoulder.driver.windows import Rect
from overshoulder.gateway import errors as E
from overshoulder.gateway import policy
from overshoulder.gateway.core import Target, gateway_for_tests
from overshoulder.gateway.limits import Limits
from overshoulder.gateway.presence import LEFT_S, SWITCH_S, Presence

THEIRS, AGENTS, DIALOG, BOX = 0x99, 0x10, 0x11, 0x77


class Desk:
    """The window in front, what the person does, and when they last touched the mouse or keyboard."""

    def __init__(self, clock=time.monotonic):
        self.window, self.clock, self.at, self.told = THEIRS, clock, float("-inf"), []

    def watch(self, did):
        self.told.append(did)
        return lambda: did in self.told and self.told.remove(did)

    def move(self):
        self.at = self.clock()

    def use(self, window=None, in_front=True, scrolled=False):
        """Click in a window, type in it or turn the wheel over it."""
        self.move()
        for did in list(self.told):
            did(window or self.window, scrolled)
        self.window = window if window and in_front else self.window

    def idle_s(self):
        return self.clock() - self.at


def presence(owned=(AGENTS, DIALOG), window_scope=True):
    clock = Clock()
    desk, scope = Desk(clock), FakeScope(owned=owned)
    scope.binding = object() if window_scope else None
    p = Presence(scope, lambda: desk.window, desk.idle_s, clock)
    desk.watch(p.did)
    return p, desk, clock


def test_they_are_there_from_their_first_click_until_they_leave():
    p, desk, clock = presence()
    desk.use()
    assert not p.here() and not p.unseen()
    clock.t += 5
    desk.use(AGENTS)
    assert p.here() and p.unseen()
    clock.t += 1
    desk.use(THEIRS)
    assert not p.here() and p.unseen(), "what they did there is still news to the agent"
    before = p.count
    desk.use(AGENTS)
    p.looked(before)
    assert p.unseen(), "they did more while it looked, in the same tick of the clock"
    p.looked(p.count)
    assert not p.unseen()


def test_someone_who_sits_still_has_left_after_a_while():
    p, desk, clock = presence()
    clock.t += 1
    desk.use(AGENTS)
    clock.t += LEFT_S - 1
    assert p.here()
    desk.move()
    clock.t += LEFT_S - 1
    assert p.here(), "moving the mouse is not sitting still"
    clock.t += 1
    assert not p.here() and p.unseen()
    desk.move()
    assert not p.here(), "but it does not bring them back"
    desk.use()
    assert p.here()


def test_only_what_they_do_in_it_counts():
    """The agent's window is in front, and they watch, move the mouse and answer a question in Overshoulder's box."""
    p, desk, clock = presence()
    clock.t += 1
    desk.window = AGENTS
    desk.move()
    desk.use(BOX, in_front=False)
    assert desk.window == AGENTS and not p.here() and not p.unseen()


def test_going_away_without_a_click_is_leaving_too():
    p, desk, clock = presence()
    clock.t += 1
    desk.use(AGENTS)
    desk.window = THEIRS  # as with Alt+Tab, or because the window they clicked on is not in front yet
    assert p.here()
    clock.t += SWITCH_S + 0.1
    assert not p.here() and p.unseen()


def test_the_wheel_brings_nothing_in_front_and_they_are_there_all_the_same():
    p, desk, clock = presence()
    desk.use(AGENTS, in_front=False, scrolled=True)
    clock.t += SWITCH_S + 5
    assert p.here(), "their own window was in front before and still is"
    desk.window = 0x55
    assert not p.here()


def test_a_look_at_one_window_of_the_screen_says_nothing_about_the_next():
    p, desk, clock = presence(owned=(AGENTS, DIALOG), window_scope=False)
    desk.use(AGENTS)
    desk.use(DIALOG)
    p.looked(p.count, [DIALOG])
    assert p.unseen([AGENTS]) and not p.unseen([DIALOG])
    p.looked(p.count)
    assert not p.unseen([AGENTS])


def test_a_new_lease_for_the_window_goes_on_where_the_last_one_was():
    before, desk, clock = presence()
    clock.t += 1
    desk.use(AGENTS)
    elsewhere, now, later = (Presence(before._scope, lambda: desk.window, desk.idle_s, clock) for _ in range(3))
    elsewhere._scope = FakeScope(owned=(0x55,))
    elsewhere.take_over(before, there=True)
    assert not elsewhere.here() and not elsewhere.unseen()
    now.take_over(before, there=True)
    assert now.here() and now.unseen()
    later.take_over(before, there=False)
    assert not later.here() and not later.unseen(), "the one before has it now"


def test_a_dialog_of_the_app_is_the_same_place():
    p, desk, clock = presence()
    clock.t += 1
    desk.use(AGENTS)
    clock.t += SWITCH_S + 5
    desk.window = DIALOG  # it opened while they waited for it
    assert p.here()


def test_on_a_whole_screen_only_the_window_they_are_in_counts():
    p, desk, clock = presence(owned=(THEIRS, AGENTS, DIALOG), window_scope=False)
    clock.t += 1
    desk.use(AGENTS)
    assert p.here([AGENTS]) and p.unseen([AGENTS])
    assert not p.here([DIALOG]) and not p.unseen([DIALOG])
    desk.window = DIALOG
    clock.t += SWITCH_S + 0.1
    assert not p.here([AGENTS])


# -- which of their input is for which window ----------------------------------------------------

def _mouse(buttons, extra=0):
    raw = acts.RAWINPUT()
    raw.header.type, raw.body.mouse.buttons, raw.body.mouse.extra = 0, buttons, extra
    return raw


def _key(vk, flags=0, extra=0):
    raw = acts.RAWINPUT()
    raw.header.type = 1
    raw.body.keyboard.vk, raw.body.keyboard.flags, raw.body.keyboard.extra = vk, flags, extra
    return raw


def test_a_click_is_for_the_window_under_it_and_a_key_for_the_one_they_work_in(monkeypatch):
    monkeypatch.setattr(acts.w, "window_at", lambda x, y: AGENTS)
    monkeypatch.setattr(acts.bg, "persons_window", lambda: THEIRS)
    down, wheel, up, a, tab, ctrl, alt = 0x01, 0x0400, 0x02, 0x41, 0x09, 0xA2, 0x12

    def of(raw, *held):
        return acts.window_of(raw, lambda vk: vk in held)

    assert of(_mouse(down)) == of(_mouse(wheel)) == AGENTS
    assert not of(_mouse(0)) and not of(_mouse(up)) and not of(_mouse(down, extra=OURS))
    assert of(_key(a)) == of(_key(tab)) == THEIRS
    assert not of(_key(a, flags=1)) and not of(_key(a, extra=OURS)) and not of(_key(ctrl))
    assert not of(_key(tab), alt), "they are on their way to another window"


def test_the_watch_runs_for_as_long_as_someone_wants_it():
    def threads():
        return [t for t in threading.enumerate() if t.name == "overshoulder-acts"]

    watch, seen = acts.Acts(), []
    first, second = watch.watch(lambda hwnd, scrolled: seen.append(hwnd)), watch.watch(lambda hwnd, scrolled: None)
    assert first and second and len(threads()) == 1
    first()
    first()
    assert threads()
    second()
    again = watch.watch(lambda hwnd, scrolled: seen.append(hwnd))  # at once, while the last thread may still be there
    assert again
    deadline = time.monotonic() + 5
    while len(threads()) > 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(threads()) == 1
    again()


def test_what_was_on_its_way_to_the_last_watch_does_not_reach_the_next_one(monkeypatch):
    began, go_on, seen = threading.Event(), threading.Event(), []

    def slow(raw):
        began.set()
        go_on.wait(5)
        return AGENTS

    watch = acts.Acts()
    monkeypatch.setattr(watch, "_run", lambda ready, told: (setattr(watch, "_tid", 1), ready.set()))
    monkeypatch.setattr(acts.user32, "PostThreadMessageW", lambda *a: 1)
    monkeypatch.setattr(acts, "window_of", slow)
    end = watch.watch(lambda *a: seen.append("last"))
    t = threading.Thread(target=watch._tell, args=(_mouse(0x01), watch._told))
    t.start()
    assert began.wait(5)
    end()
    watch.watch(lambda *a: seen.append("next"))
    go_on.set()
    t.join(5)
    assert not seen


# -- what the gateway makes of it ----------------------------------------------------------------

@pytest.fixture
def driven(tmp_path):
    desk, scope = Desk(), FakeScope()
    scope.binding = type("Binding", (), {"hwnd": AGENTS, "pid": 1, "process": "app.exe"})()
    chosen = st.Settings(input_mode="full")
    g = gateway_for_tests(tmp_path, checks=ok_checks(foreground=lambda: desk.window, person_idle_s=desk.idle_s,
                                                     watch_acts=desk.watch),
                          scope_factory=lambda spec: scope, settings_source=lambda: chosen, human_wait_s=0.0)
    g.require_answer = lambda hwnd: None
    token = g.registry.add("agent-a", window="allow")
    lease = g.acquire(token, "window:16")["lease_id"]
    button = Target("element", rect=scope.bounds(), name="Next", control_type="Button", hwnd=AGENTS, pid=1)

    def act(perform=lambda t, p: {"background": True}, action="click", read_only=False, name="Next"):
        return g.run(token, lease, action, perform, target=None if read_only else replace(button, name=name),
                     read_only=read_only)

    return g, desk, act, chosen


def test_a_step_waits_until_they_have_left_and_then_the_agent_has_to_look(driven):
    g, desk, act, _ = driven
    sent = []
    act(lambda t, p: sent.append(1))
    desk.use(AGENTS)
    threading.Timer(0.3, lambda: desk.use(THEIRS)).start()
    began = time.monotonic()
    with pytest.raises(E.LookFirst):
        act(lambda t, p: sent.append(2))
    assert 0.25 < time.monotonic() - began < 5 and sent == [1]
    with pytest.raises(E.LookFirst):  # asking again is no look
        act(lambda t, p: sent.append(3))
    act(action="screenshot", read_only=True)
    act(lambda t, p: sent.append(4))
    assert sent == [1, 4]


def test_a_step_gives_up_on_someone_who_stays(driven, monkeypatch):
    g, desk, act, _ = driven
    monkeypatch.setattr("overshoulder.gateway.core.STILL_S", 0.2)
    desk.use(AGENTS)
    with pytest.raises(E.PersonActive, match="working in this window"):
        act(lambda t, p: pytest.fail("they are in it"))
    act(action="screenshot", read_only=True)  # looking is no disturbance


def test_a_step_that_runs_stops_when_they_step_in(driven):
    g, desk, act, _ = driven
    typed = []

    def perform(target, params):
        for letter in "abcdef":
            params["abort"]()
            typed.append(letter)
            if letter == "c":
                desk.use(AGENTS)

    with pytest.raises(E.PersonActive, match="so the agent stopped"):
        act(perform)
    assert "".join(typed) == "abc"


def test_the_last_check_before_a_press_sees_them_too(driven):
    g, desk, act, _ = driven

    def perform(target, params):
        desk.use(AGENTS)
        params["gate"]()
        pytest.fail("they are in it")

    with pytest.raises(E.PersonActive):
        act(perform)


def test_what_they_do_between_two_steps_is_noted(tmp_path):
    desk, scope = Desk(), FakeScope()
    g = gateway_for_tests(tmp_path, checks=ok_checks(foreground=lambda: desk.window, person_idle_s=desk.idle_s,
                                                     watch_acts=desk.watch), scope_factory=lambda spec: scope)
    token = g.registry.add("agent-a", window="allow")
    lease = g.acquire(token, "window:16")["lease_id"]
    desk.use(AGENTS)
    desk.use(THEIRS)
    target = Target("element", rect=scope.bounds(), name="Next", control_type="Button", hwnd=AGENTS, pid=1)
    with pytest.raises(E.LookFirst):
        g.run(token, lease, "click", lambda t, p: pytest.fail("they were in it"), target=target)
    g.release(token, lease)
    assert not desk.told


def test_it_can_be_switched_off(driven):
    g, desk, act, chosen = driven
    chosen.yield_window = False
    desk.use(AGENTS)
    act()


def test_a_yes_in_front_of_the_agents_window_lets_the_step_go_on(driven):
    """Their click on Yes, and the mouse they move afterwards, are not work in the window that the box is over."""
    g, desk, act, _ = driven
    desk.window = AGENTS

    def yes(req):
        desk.use(BOX, in_front=False)
        return True

    g.approver = policy.CallbackApprover(yes)
    g.checks.pid_process = lambda pid: "app.exe"

    def perform(t, p):
        desk.move()
        p["gate"]()
        return {"background": True}

    assert act(perform, name="Delete")["ok"]


@pytest.mark.parametrize("last_check", ["gate", "abort"])
def test_a_panic_during_the_last_checks_still_stops_the_step(driven, last_check):
    g, desk, act, _ = driven

    def perform(target, params):
        if last_check == "gate":
            g.checks.desktop = lambda: g.panic("test")  # one that takes a while, after the look at the lease
        else:
            g.panic("test")
        params[last_check]()
        pytest.fail("agents are paused")

    with pytest.raises(E.LeaseRevoked):
        act(perform)


def test_a_yes_does_not_cover_what_they_did_in_the_window_meanwhile(driven):
    g, desk, act, _ = driven

    def yes(req):
        desk.use(AGENTS)
        desk.use(THEIRS)
        return True

    g.approver = policy.CallbackApprover(yes)
    with pytest.raises(E.LookFirst):
        act(lambda t, p: p["gate"]() or pytest.fail("the window is another one now"), name="Delete")


def test_their_own_mouse_is_not_borrowed_for_a_window_they_have_changed(driven):
    g, desk, act, chosen = driven

    def perform(target, params):
        g._wait_for_person = lambda *a: desk.use(AGENTS) or desk.use(THEIRS) or 0.0
        with params["borrow"]():
            pytest.fail("the window is another one now")

    with pytest.raises(E.LookFirst):
        act(perform)


def test_taking_the_window_again_does_not_send_them_away(tmp_path, monkeypatch):
    monkeypatch.setattr("overshoulder.gateway.core.STILL_S", 0.2)
    desk, scope = Desk(), FakeScope()
    scope.binding = type("Binding", (), {"hwnd": AGENTS, "pid": 1, "process": "app.exe"})()
    g = gateway_for_tests(tmp_path, checks=ok_checks(foreground=lambda: desk.window, person_idle_s=desk.idle_s,
                                                     watch_acts=desk.watch),
                          scope_factory=lambda spec: scope, human_wait_s=0.0,
                          settings_source=lambda: st.Settings(input_mode="full"))
    g.require_answer = lambda hwnd: None
    token = g.registry.add("agent-a", window="allow")
    client = g.registry.authenticate(token)
    first = g.leases.request(client, None, start=True)
    g.acquire(token, "window:16", request=first)
    desk.use(AGENTS)
    again = g.acquire(token, "window:16", limits=Limits(no_typing=True),
                      request=g.leases.request(client, first.session.key))
    assert again["lease_id"] != first.lease_id and len(desk.told) == 1
    button = Target("element", rect=Rect(10, 10, 30, 30), name="Next", control_type="Button", hwnd=AGENTS, pid=1)
    with pytest.raises((E.PersonActive, E.LookFirst)):
        g.run(token, again["lease_id"], "click", lambda t, p: pytest.fail("they are in it"), target=button)


def test_on_the_screen_a_point_belongs_to_the_window_under_it(tmp_path, monkeypatch):
    monkeypatch.setattr("overshoulder.gateway.core.STILL_S", 0.2)
    desk, scope = Desk(), FakeScope(owned=(AGENTS, DIALOG))
    scope.kind, scope.binding = "screen", None
    under = {20: AGENTS, 60: DIALOG}
    g = gateway_for_tests(tmp_path, checks=ok_checks(foreground=lambda: desk.window, person_idle_s=desk.idle_s,
                                                     watch_acts=desk.watch, window_under=lambda x, y: under[x]),
                          scope_factory=lambda spec: scope, human_wait_s=0.0,
                          settings_source=lambda: st.Settings(input_mode="full"))
    token = g.registry.add("agent-a", window="allow", screen="allow")
    lease = g.acquire(token, "screen:all")["lease_id"]
    desk.use(AGENTS)

    def click(x, sent):
        return g.run(token, lease, "click", lambda t, p: sent.append(x) or {}, target=Target("point", x=x, y=20))

    sent = []
    with pytest.raises(E.PersonActive):
        click(20, sent)
    click(60, sent)
    assert sent == [60]
