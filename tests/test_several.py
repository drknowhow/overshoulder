"""Several agents at once, each in a window of its own (LeaseManager, Gateway.turn)."""

import sys
import threading
import time
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from test_gateway import Clock, FakeScope, FakeWatch, ok_checks  # noqa: E402
from test_mcp_server import call, daemon  # noqa: E402, F401

from overshoulder import settings as st  # noqa: E402
from overshoulder.driver.windows import Rect  # noqa: E402
from overshoulder.gateway import core  # noqa: E402
from overshoulder.gateway import errors as E  # noqa: E402
from overshoulder.gateway.core import Target, Turn, gateway_for_tests, in_the_way  # noqa: E402
from overshoulder.gateway.guard import widened_settings  # noqa: E402
from overshoulder.gateway.lease import QUEUE_STALE_S, LeaseManager  # noqa: E402
from overshoulder.scope import OutOfScope  # noqa: E402


def scope_of(spec):
    """window:16 is a window of its own, and screen:all the whole screen."""
    kind, _, which = spec.partition(":")
    if kind == "screen":
        s = FakeScope(owned=range(1, 100))
        s.kind, s.binding = "screen", None
        return s
    s = FakeScope(owned=[int(which)])
    s.binding = SimpleNamespace(hwnd=int(which), pid=1, process="app.exe", app=None)
    return s


class Team:
    def __init__(self, tmp_path, agents=4, **kw):
        self.settings = st.Settings(input_mode="full", max_agents=agents)
        checks = ok_checks(**{"window_at_point": lambda s, x, y: s.binding.hwnd, **kw.pop("checks", {})})
        self.g = gateway_for_tests(tmp_path, checks=checks, scope_factory=scope_of,
                                   settings_source=lambda: self.settings, **kw)
        self.g.require_answer = lambda hwnd: None
        self.token = self.g.registry.add("agent", window="allow", screen="allow")
        self.client = self.g.registry.authenticate(self.token)

    def session(self, key=None):
        return self.g.leases.request(self.client, key, start=key is None)

    def take(self, spec, request=None):
        request = request or self.session()
        try:
            return self.g.acquire(self.token, spec, request=request)["lease_id"]
        finally:
            self.g.leases.finish(request)

    def click(self, lease, perform=lambda t, p: {"background": True}, name="Next", window=None):
        window = window or self.g.leases.get(lease).scope.binding.hwnd
        target = Target("element", rect=Rect(10, 10, 30, 30), name=name, control_type="Button", hwnd=window, pid=1)
        with self.g.turn:
            return self.g.run(self.token, lease, "click", perform, target=target)


@pytest.fixture
def team(tmp_path):
    return Team(tmp_path)


def in_thread(fn, *args, **kw):
    """fn in a thread of its own, and what came of it once it is joined."""
    got = {}

    def run():
        try:
            got["result"] = fn(*args, **kw)
        except Exception as e:
            got["error"] = e

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, got


# -- who gets a window ---------------------------------------------------------------------------

def test_agents_work_side_by_side_each_in_its_window(team):
    leases = [team.take(f"window:{n}") for n in (16, 32, 48, 64)]
    assert [team.click(x)["ok"] for x in leases] == [True] * 4
    with pytest.raises(E.LeaseBusy, match="as the person allows at once .4."):
        team.take("window:80")
    shown = team.g.status()
    assert [(a["client"], a["place"]) for a in shown["agents"]] == [(f"agent {n + 1}", n) for n in range(4)]
    assert shown["queue"] == ["agent 5"] and shown["places"] == 4


def test_a_window_belongs_to_one_agent(team):
    team.take("window:16")
    with pytest.raises(E.LeaseBusy, match="lease held by agent 1") as busy:
        team.take("window:16")
    assert busy.value.holder == "agent 1"


def test_no_step_reaches_the_window_of_another(team):
    first, _ = team.take("window:16"), team.take("window:32")
    with pytest.raises(OutOfScope, match="not in scope"):
        team.click(first, lambda t, p: pytest.fail("it is the other one's"), window=32)


@pytest.mark.parametrize("held, wanted", [("window:16", "screen:all"), ("screen:all", "window:16")])
def test_an_agent_with_the_whole_screen_works_alone(team, held, wanted):
    team.take(held)
    with pytest.raises(E.LeaseBusy):
        team.take(wanted)


def test_a_dialog_belongs_to_the_window_it_was_opened_from(monkeypatch):
    monkeypatch.setattr(core.w, "root_owner", lambda hwnd: {17: 16}.get(hwnd, 0))
    main, dialog, other = (scope_of(f"window:{n}") for n in (16, 17, 32))
    assert in_the_way(main, dialog) and in_the_way(dialog, main) and in_the_way(main, main)
    assert not in_the_way(main, other)


def test_one_agent_at_a_time_when_the_person_wants_that(tmp_path):
    team = Team(tmp_path, agents=1)
    first = team.session()
    team.take("window:16", first)
    with pytest.raises(E.LeaseBusy, match="as the person allows at once .1."):
        team.take("window:32")
    assert team.take("window:48", team.session(first.session.key)), "it may change its own window"


def test_the_queue_keeps_a_place_only_for_one_who_can_take_it(tmp_path):
    clock = Clock()
    leases = LeaseManager(clock, places=lambda: 2, clash=in_the_way)
    leases.acquire("a", scope_of("window:16"))
    with pytest.raises(E.LeaseBusy):
        leases.acquire("b", scope_of("window:16"))
    c = leases.acquire("c", scope_of("window:32"))  # b can't use that place, so c need not wait for it
    with pytest.raises(E.LeaseBusy):
        leases.acquire("d", scope_of("window:48"))
    leases.release(c.id, "c")
    with pytest.raises(E.LeaseBusy, match="first in the queue") as busy:
        leases.acquire("e", scope_of("window:64"))
    assert busy.value.holder == "d"
    assert leases.acquire("d", scope_of("window:48")).place == 1
    clock.t += QUEUE_STALE_S + 1
    assert leases.status()["queue"] == []


def test_an_agent_keeps_its_place_when_it_changes_its_window(team):
    first = team.session()
    team.take("window:16", first)
    second = team.session()
    team.take("window:32", second)
    team.take("window:48", team.session(first.session.key))
    places = {a.session.label: a.place for a in team.g.leases.all()}
    assert places == {"agent 1": 0, "agent 2": 1}
    team.g.release(team.token, team.g.leases.of(first.session).id)
    team.take("window:64")
    assert sorted(a.place for a in team.g.leases.all()) == [0, 1]


# -- while one waits for the person ----------------------------------------------------------------

class Desk:
    """An approver whose question stays open until answer is set, or a panic closes it."""

    def __init__(self):
        self.open, self.go, self.answer, self.panics = threading.Event(), threading.Event(), True, 0

    def cancel(self):
        self.panics += 1
        self.go.set()

    def approve(self, req):
        panics = req.pop("panics", self.panics)
        self.open.set()
        self.go.wait(10)
        if self.panics != panics:
            req["cancelled"] = True
            return False
        req["answered_by"] = "desktop"
        return self.answer


def test_a_question_for_one_agent_stops_no_other(tmp_path):
    desk = Desk()
    team = Team(tmp_path, approver=desk)
    first, second = team.take("window:16"), team.take("window:32")
    asking, got = in_thread(team.click, first, name="Delete")
    assert desk.open.wait(5)
    began = time.monotonic()
    assert team.click(second)["ok"] and time.monotonic() - began < 2
    assert asking.is_alive()
    desk.go.set()
    asking.join(5)
    assert got["result"]["ok"]


def test_a_panic_with_three_agents_and_an_open_question_stops_all_within_a_second(tmp_path):
    desk = Desk()
    team = Team(tmp_path, approver=desk)
    asks, types, idles = (team.take(f"window:{n}") for n in (16, 32, 48))
    asking, asked = in_thread(team.click, asks, lambda t, p: pytest.fail("nobody said Yes"), name="Delete")
    assert desk.open.wait(5)
    typed = []

    def keys(target, params):
        while True:
            params["abort"]()
            typed.append(time.monotonic())
            time.sleep(0.01)

    typing, stopped = in_thread(team.click, types, keys)
    while not typed:
        time.sleep(0.01)
    began = time.monotonic()
    team.g.panic("test")
    for t in (asking, typing):
        t.join(2)
    assert time.monotonic() - began < 1 and typed[-1] - began < 0.1
    assert isinstance(asked["error"], E.LeaseRevoked) and isinstance(stopped["error"], E.LeaseRevoked)
    assert not team.g.leases.all()
    with pytest.raises(E.GatewayError):
        team.click(idles, window=48)
    rows = [r for r in team.g.log.tail(20) if r["event"] == "lease_revoked"]
    assert {r["client"] for r in rows} == {"agent 1", "agent 2", "agent 3"}


def test_someone_in_one_agents_window_stops_no_other(tmp_path, monkeypatch):
    told, front = [], [32]
    team = Team(tmp_path, checks={"watch_acts": lambda did: told.append(did) or (lambda: None),
                                  "foreground": lambda: front[0], "person_idle_s": lambda: 0.0}, human_wait_s=5.0)
    first, second = team.take("window:16"), team.take("window:32")
    for did in told:
        did(32, False)
    waiting, got = in_thread(team.click, second)
    time.sleep(0.2)
    assert team.click(first)["ok"] and waiting.is_alive()
    front[0] = 0x99
    for did in told:
        did(0x99, False)
    waiting.join(3)
    assert isinstance(got["error"], E.LookFirst)


# -- the person's own mouse and keyboard, for one at a time ----------------------------------------

def borrowing(tmp_path, monkeypatch, **kw):
    monkeypatch.setattr(core, "KEEP_FOR_OTHERS_S", 0.6)
    team = Team(tmp_path, human_wait_s=kw.pop("human_wait_s", 5.0), **kw)
    team.settings.input_mode = "borrow"
    return team


def borrow(done, name):
    def perform(target, params):
        with params["borrow"]() as b:
            b.check()
            done.append(name)
        return {}
    return perform


def test_nothing_is_borrowed_while_a_question_is_open(tmp_path, monkeypatch):
    desk, done = Desk(), []
    team = borrowing(tmp_path, monkeypatch, approver=desk)
    first, second = team.take("window:16"), team.take("window:32")
    asking, _ = in_thread(team.click, first, name="Delete")
    assert desk.open.wait(5)
    waiting, got = in_thread(team.click, second, borrow(done, "second"))
    time.sleep(0.5)
    assert not done and waiting.is_alive()
    desk.go.set()
    waiting.join(5)
    asking.join(5)
    assert done == ["second"] and got["result"]["ok"]


def test_a_second_step_of_the_same_agent_waits_for_the_answer_to_the_first(tmp_path):
    """Else it could change what the person is being asked about."""
    desk, done = Desk(), []
    team = Team(tmp_path, approver=desk)
    lease = team.take("window:16")
    asking, _ = in_thread(team.click, lease, lambda t, p: done.append("Delete") or {"background": True}, name="Delete")
    assert desk.open.wait(5)
    second, got = in_thread(team.click, lease, lambda t, p: done.append("Next") or {"background": True})
    time.sleep(0.3)
    assert not done and second.is_alive()
    desk.go.set()
    for t in (asking, second):
        t.join(5)
    assert done == ["Delete", "Next"] and got["result"]["ok"]


def change_mode(team):
    team.settings = st.Settings(input_mode="never", max_agents=4)


def make_read_only(team):
    team.g.registry.set_limits("agent", read_only=True)


@pytest.mark.parametrize("change, error", [(change_mode, E.NeedsRealInput), (make_read_only, E.Narrowed)])
def test_what_the_person_changes_while_an_agent_waits_for_their_mouse_counts(tmp_path, monkeypatch, change, error):
    desk, done, front = Desk(), [], []
    team = borrowing(tmp_path, monkeypatch, approver=desk, checks={
        "foreground": lambda: 0x99, "bring_forward": front.append})
    first, second = team.take("window:16"), team.take("window:32")
    asking, _ = in_thread(team.click, first, name="Delete")
    assert desk.open.wait(5)
    waiting, got = in_thread(team.click, second, borrow(done, "second"))
    time.sleep(0.3)
    change(team)
    desk.go.set()
    waiting.join(5)
    asking.join(5)
    assert isinstance(got["error"], error) and not done and not front


def test_nothing_is_borrowed_while_the_person_is_asked_whether_an_agent_goes_on(tmp_path, monkeypatch):
    desk, done = Desk(), []
    team = borrowing(tmp_path, monkeypatch, approver=desk)
    first, second = team.take("window:16"), team.take("window:32")
    desk.answer = False
    desk.go.set()
    for _ in range(2):
        with pytest.raises(E.ApprovalDenied):
            team.click(first, name="Delete")
    desk.go.clear()
    desk.open.clear()
    desk.answer = True
    resuming, _ = in_thread(team.g.resume)
    assert desk.open.wait(5)
    waiting, _ = in_thread(team.click, second, borrow(done, "second"))
    time.sleep(0.4)
    assert not done
    desk.go.set()
    waiting.join(5)
    resuming.join(5)
    assert done == ["second"]


def test_nothing_is_borrowed_while_a_window_goes_back_to_the_person(tmp_path, monkeypatch):
    order, going = [], threading.Event()

    def slow_restore(saved):
        going.set()
        time.sleep(0.6)
        order.append("back")
        return {"cursor": True, "foreground": True}

    team = borrowing(tmp_path, monkeypatch, checks={
        "left_open": lambda s, front: s.binding.hwnd == 16, "person_watch": FakeWatch, "restore_desk": slow_restore})
    first, second = team.take("window:16"), team.take("window:32")
    team.click(first, borrow([], "first"))
    threading.Thread(target=team.g._give_back, args=(first,), daemon=True).start()
    assert going.wait(5)
    team.click(second, borrow(order, "second"))
    assert order[:2] == ["back", "second"]


def test_a_grant_that_the_person_takes_away_while_they_are_asked_is_gone(tmp_path):
    desk = Desk()
    team = Team(tmp_path, approver=desk)
    team.g.registry.set_grants("agent", window="approve")
    taking, got = in_thread(team.take, "window:16")
    assert desk.open.wait(5)
    team.g.registry.set_grants("agent", window="deny")
    desk.go.set()
    taking.join(5)
    assert isinstance(got["error"], E.NotGranted) and not team.g.leases.all()


def test_an_agent_with_a_window_that_waits_for_another_takes_no_second_place(tmp_path):
    team = Team(tmp_path, agents=2)
    first, second, third = team.session(), team.session(), team.session()
    team.take("window:16", first)
    held = team.take("window:32", second)
    with pytest.raises(E.LeaseBusy):
        team.take("window:32", team.session(first.session.key))
    team.g.release(team.token, held)
    assert team.take("window:48", third)
    team.g.release(team.token, team.g.leases.of(first.session).id)
    with pytest.raises(E.LeaseInvalid):  # it has gone, and its place in the queue with it
        team.session(first.session.key)


def test_the_clock_of_a_lease_stands_still_until_its_last_question_is_answered():
    clock = Clock()
    leases = LeaseManager(clock)
    lease = leases.acquire("a", scope_of("window:16"), ttl_s=60)
    one, other = leases.question("a"), leases.question("a")
    one.__enter__()
    clock.t += 10
    other.__enter__()
    one.__exit__(None, None, None)
    clock.t += 100
    assert leases.get(lease.id)
    other.__exit__(None, None, None)
    clock.t += 59
    assert leases.get(lease.id)
    clock.t += 2
    assert not leases.get(lease.id)


def test_an_agent_that_waits_for_the_mouse_gives_up_in_the_end(tmp_path, monkeypatch):
    desk = Desk()
    team = borrowing(tmp_path, monkeypatch, approver=desk, human_wait_s=0.3)
    first, second = team.take("window:16"), team.take("window:32")
    asking, _ = in_thread(team.click, first, name="Delete")
    assert desk.open.wait(5)
    with pytest.raises(E.PersonActive, match="a question to the person is open"):
        team.click(second, borrow([], "second"))
    desk.go.set()
    asking.join(5)


def test_a_menu_that_one_agent_opened_in_front_stays_a_moment(tmp_path, monkeypatch):
    done, back = [], []
    team = borrowing(tmp_path, monkeypatch, checks={
        "left_open": lambda s, front: s.binding.hwnd == 16, "person_watch": FakeWatch,
        "restore_desk": lambda s: back.append(time.monotonic()) or {"cursor": True, "foreground": True}})
    first, second = team.take("window:16"), team.take("window:32")
    team.click(first, borrow(done, "first"))
    began = time.monotonic()
    assert not back
    team.click(second, borrow(done, "second"))
    assert 0.3 < back[0] - began < 3 and done == ["first", "second"]


def test_the_turn_is_given_only_by_the_one_who_has_it():
    turn = Turn()
    with turn.given():
        pass
    with turn:
        with turn.given():
            t, _ = in_thread(lambda: turn.__enter__() or turn.__exit__())
            t.join(2)
            assert not t.is_alive()
        t, _ = in_thread(lambda: turn.__enter__() or turn.__exit__())
        t.join(0.2)
        assert t.is_alive()
    t.join(2)
    assert not t.is_alive()


# -- as an MCP client sees it ----------------------------------------------------------------------

def test_two_sessions_of_one_client_over_mcp(daemon):  # noqa: F811
    d, port, token = daemon
    d.gw.checks, d.gw.scope_factory = ok_checks(), scope_of
    d.gw.require_answer = lambda hwnd: None
    one, two = (call(port, token, "take_scope", {"scope": f"window:{n}"}) for n in (16, 32))
    assert one["ok"] and two["ok"]
    refs = [d.svc.refs(d.gw.leases.of(s).id).cache.put(SimpleNamespace(runtime_id=(n,)), n, 0).ref
            for n, s in ((16, d.gw.leases.all()[0].session), (32, d.gw.leases.all()[1].session))]
    assert refs == ["e1", "e2"], "a ref names one control, whoever asks"
    refused = call(port, token, "read", {"session": one["session"], "ref": refs[1]})
    assert "unknown ref" in str(refused)
    shown = call(port, token, "status")
    assert shown["agents"] == ["mcp-test 1", "mcp-test 2"] and shown["places"] == 4
    assert one["session"] not in str(shown)
    assert call(port, token, "release_scope", {"session": one["session"]})["released"]
    assert [a.label for a in d.gw.leases.all()] == ["mcp-test 2"]


def test_a_wait_sees_no_window_of_another_agent(daemon):  # noqa: F811
    d, port, token = daemon
    d.gw.checks, d.gw.scope_factory = ok_checks(), scope_of
    client = d.gw.registry.authenticate(token)
    requests = []
    for n in (16, 32):
        requests.append(d.gw.leases.request(client, None, start=True))
        d.svc.acquire(token, f"window:{n}", request=requests[-1])
    busy = d.svc.busy_windows(d.gw.leases.request(client, requests[0].session.key))
    assert not busy(16) and busy(32)
    everyone = d.svc.busy_windows(None)
    assert everyone(16) and everyone(32) and not everyone(48)


# -- the setting -----------------------------------------------------------------------------------

def test_how_many_is_the_persons_choice():
    assert [st.Settings(max_agents=n).clamp().max_agents for n in (0, 1, 3, 9)] == [1, 1, 3, 4]
    assert st.restrictive().max_agents == 1
    assert widened_settings({"max_agents": 1}, {"max_agents": 3}) == ["agents at the same time 1 -> 3"]
    assert not widened_settings({"max_agents": 3}, {"max_agents": 1})
