"""Agents that share a window: one acts, the others watch, and the turn passes from one to the next."""

import sys
import threading
import time
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from test_gateway import Clock, ok_checks  # noqa: E402
from test_mcp_server import call, daemon  # noqa: E402, F401
from test_several import Team, in_thread, scope_of  # noqa: E402

from overshoulder import approvals, badge, brand  # noqa: E402
from overshoulder.driver.windows import Rect  # noqa: E402
from overshoulder.gateway import errors as E  # noqa: E402
from overshoulder.gateway.lease import IDLE_S, LeaseManager  # noqa: E402
from overshoulder.gateway.onscreen import Taken, View, both_windows, in_the_way  # noqa: E402
from overshoulder.watchdog import is_shown  # noqa: E402


class Agent:
    """One session, and what it asks of the gateway."""

    def __init__(self, team):
        self.team, self.key = team, None

    def take(self, spec="window:1", **kw):
        request = self.team.session(self.key)
        self.key = request.session.key
        try:
            self.lease = self.team.g.acquire(self.team.token, spec, request=request, **kw)["lease_id"]
            return self.lease
        finally:
            self.team.g.leases.finish(request)

    @property
    def now(self):
        """Its lease as it is now, which the tools find by the session."""
        return self.team.g.leases.of(self.team.session(self.key).session)

    def click(self, *args, **kw):
        return self.team.click(self.now.id, *args, window=1, **kw)

    def look(self):
        with self.team.g.turn:
            return self.team.g.run(self.team.token, self.now.id, "observe", lambda t, p: [], read_only=True)


@pytest.fixture
def team(tmp_path):
    return Team(tmp_path)


@pytest.fixture
def two(team):
    """One that acts in window 1, and one that watches it."""
    one, other = Agent(team), Agent(team)
    one.take()
    other.take(watch=True)
    return one, other


def test_one_acts_and_the_other_watches(two):
    one, other = two
    assert one.click()["ok"] and other.look()["ok"]
    with pytest.raises(E.NotYourTurn, match="take_scope"):
        other.click()
    assert one.click()["ok"]


def test_the_turn_passes_when_it_is_handed_over(two):
    one, other = two
    with pytest.raises(E.LeaseBusy, match="agent 1"):
        other.take()
    assert one.click()["waiting_for_your_turn"] == ["agent 2"]  # so that it knows
    had, refs = one.now.id, other.now.id
    one.take(watch=True)
    other.take()
    with pytest.raises(E.LookFirst):  # it has to see first what the other did
        other.click()
    other.look()
    assert other.click()["ok"] and "waiting_for_your_turn" not in other.click()
    with pytest.raises(E.NotYourTurn):
        one.click()
    assert one.look()["ok"]
    assert not {had, refs} & {one.now.id, other.now.id}, "nothing it knew or was allowed goes on"


def test_the_one_that_waited_first_gets_the_turn(team, two):
    one, other = two
    third = Agent(team)
    for agent in (third, other, third):
        with pytest.raises(E.LeaseBusy):
            agent.take()
    one.take(watch=True)
    with pytest.raises(E.LeaseBusy, match="first in the queue"):
        other.take()
    assert third.take()


def test_the_turn_passes_after_two_idle_minutes_if_another_waits():
    clock = Clock()
    leases = LeaseManager(clock, places=lambda: 4, clash=in_the_way, shares=both_windows)
    window = scope_of("window:1")
    one = leases.acquire("one", window, ttl_s=600)
    clock.t += IDLE_S - 1
    with pytest.raises(E.LeaseBusy):
        leases.acquire("two", window)
    leases.touch(one.id)  # it does something
    clock.t += IDLE_S - 1
    with pytest.raises(E.LeaseBusy):
        leases.acquire("two", window)
    with leases.question("one"):  # to wait for the person is not to be idle
        clock.t += 500
        with pytest.raises(E.LeaseBusy):
            leases.acquire("two", window)
    clock.t += IDLE_S - 1
    with pytest.raises(E.LeaseBusy):
        leases.acquire("two", window)
    leases.touch(one.id, busy=True)  # nor is a step that takes long
    clock.t += 200
    with pytest.raises(E.LeaseBusy):
        leases.acquire("two", window)
    leases.touch(one.id, busy=False)
    leases.heartbeat(one.id, "one")
    clock.t += IDLE_S
    two = leases.acquire("two", window, ttl_s=600)
    assert not two.watches and leases.of("one").watches
    with pytest.raises(E.NotYourTurn):
        leases.check(one.id, "one")
    clock.t += IDLE_S * 2
    assert leases.of("two").id == two.id, "nobody waits, so it keeps the turn"


def test_a_step_counts_and_so_does_the_person_in_the_window(two):
    one, _ = two
    g, seen = one.team.g, []
    one.now.acted_at = 0.0
    one.click(lambda t, p: seen.append(one.now.busy) or {"background": True})
    assert seen == [True] and not one.now.busy and one.now.acted_at > 0
    one.now.acted_at = 0.0
    g.shown()
    assert one.now.acted_at == 0.0
    one.now.meta["presence"] = SimpleNamespace(here=lambda: True)
    g.shown()
    assert one.now.acted_at > 0


def test_one_that_gets_the_turn_without_having_watched_looks_first_too(team):
    one, other = Agent(team), Agent(team)
    one.take()
    with pytest.raises(E.LeaseBusy):
        other.take()
    one.take(watch=True)
    other.take()
    with pytest.raises(E.LookFirst):
        other.click()
    other.look()
    assert other.click()["ok"]


def test_new_limits_do_not_replace_the_look(two):
    one, other = two
    with pytest.raises(E.LeaseBusy):
        other.take()
    one.take(watch=True)
    other.take()
    one.team.g.release(one.team.token, one.now.id)
    other.take(limits={"no_typing": True})
    with pytest.raises(E.LookFirst):
        other.click()


def test_one_that_watches_is_not_passed_over_in_the_queue(team, two):
    one, other = two
    third = Agent(team)
    with pytest.raises(E.LeaseBusy):
        other.take()
    one.take(watch=True)
    with pytest.raises(E.LeaseBusy, match="first in the queue"):
        third.take()
    assert other.take()


def test_the_turn_does_not_pass_while_the_person_works_in_the_window(two):
    one, other = two
    lease = one.now
    lease.acted_at -= IDLE_S + 1  # and no badge has been drawn since they came
    lease.meta["presence"] = SimpleNamespace(here=lambda windows=(): True, unseen=lambda windows=(): False)
    with pytest.raises(E.LeaseBusy):
        other.take()


def test_one_with_a_place_does_not_wait_for_one_that_can_have_none(tmp_path):
    team = Team(tmp_path, agents=2)
    one, other, third = Agent(team), Agent(team), Agent(team)
    one.take(), other.take(watch=True)
    for agent in (third, other):
        with pytest.raises(E.LeaseBusy):
            agent.take()
    one.take(watch=True)
    with pytest.raises(E.LeaseBusy):
        third.take()
    assert other.take() and not other.now.watches  # or nobody would act


def test_a_lease_that_moves_to_a_window_takes_the_turn_there():
    leases = LeaseManager(clock := Clock(), places=lambda: 4, clash=in_the_way, shares=both_windows)
    leases.acquire("one", scope_of("window:1"), ttl_s=600)
    clock.t += IDLE_S
    leases.acquire("two", scope_of("window:2"), ttl_s=600)
    leases.acquire("two", scope_of("window:1"), ttl_s=600)
    assert [a.client for a in leases.all() if not a.watches] == ["two"]


@pytest.mark.parametrize("before", ["new", "queued", "watches"])
def test_one_that_comes_as_the_person_takes_over_gets_nothing(team, monkeypatch, before):
    one, other = Agent(team), Agent(team)
    one.take()
    if before == "queued":
        with pytest.raises(E.LeaseBusy):
            other.take()
    elif before == "watches":
        other.take(watch=True)
        one.take(watch=True)
    key = Taken.key(one.now.scope)
    acquire = team.g.leases.acquire
    monkeypatch.setattr(team.g.leases, "acquire", lambda *args, **kw: team.g.take_over(key) and acquire(*args, **kw))
    with pytest.raises(E.TakenOver):
        other.take(watch=before != "watches")
    monkeypatch.undo()
    assert all(a.held for a in team.g.leases.all())
    assert len(team.g.leases.all()) == (1 if before == "new" else 2)  # a new one has no key to come back with
    team.g.hand_back(key)
    if before != "new":
        assert other.look()["ok"]


def test_a_step_under_way_stops_when_the_turn_passes(two):
    one, other = two
    begun = threading.Event()

    def keys(target, params):
        begun.set()
        for _ in range(300):
            params["abort"]()
            time.sleep(0.01)

    lease = one.now.id
    step, got = in_thread(one.team.click, lease, keys)
    begun.wait(5)
    one.take(watch=True)
    step.join(5)
    assert isinstance(got["error"], E.NotYourTurn)


def test_a_question_about_a_step_closes_when_the_turn_passes(tmp_path):
    shown = threading.Event()

    def box(q, stop):
        shown.set()
        stop.wait(10)

    chain = approvals.ApproverChain(lambda: [SimpleNamespace(name="screen", ask=box)], 60)
    one = Agent(Team(tmp_path, approver=chain))
    step, got = in_thread(one.team.click, one.take(), name="Send")
    assert shown.wait(5)
    one.take(watch=True)
    step.join(5)
    assert isinstance(got["error"], E.NotYourTurn) and not chain.asking


def test_one_that_waits_for_the_person_is_not_idle(daemon):  # noqa: F811
    d, port, token = daemon
    d.gw.checks, d.gw.scope_factory = ok_checks(), scope_of
    session = call(port, token, "take_scope", {"scope": "window:16"})["session"]
    [lease] = d.gw.leases.all()
    lease.acted_at = 0.0
    call(port, token, "wait_for", {"conditions": [{"kind": "window_appears", "title_re": "no such window"}],
                                   "timeout_s": 0.1, "session": session})
    assert lease.acted_at > 0


def test_watching_asks_the_person_too_but_handing_over_does_not(tmp_path):
    asked = []

    class Yes:
        def approve(self, req):
            asked.append(req["reason"])
            return True

    team = Team(tmp_path, approver=Yes())
    team.token = team.g.registry.add("careful", window="approve")
    team.client = team.g.registry.authenticate(team.token)
    one, other = Agent(team), Agent(team)
    one.take()
    other.take(watch=True)
    assert len(asked) == 2 and "only to look at window scope" in asked[1]
    one.take(watch=True)
    assert len(asked) == 2
    other.take()
    assert len(asked) == 3 and "only to look" not in asked[2]


def test_one_that_may_only_watch_does_not_get_more_by_asking_again(tmp_path):
    class No:
        def approve(self, req):
            req["answered_by"] = "desktop"
            return "only to look" in req["reason"]

    team = Team(tmp_path, approver=No())
    team.token = team.g.registry.add("careful", window="approve")
    team.client = team.g.registry.authenticate(team.token)
    agent = Agent(team)
    agent.take(watch=True)
    with pytest.raises(E.ApprovalDenied):
        agent.take()
    with pytest.raises(E.NotYourTurn):
        agent.click()


def test_the_person_takes_a_shared_window_from_all(two):
    one, other = two
    one.team.g.take_over("window:1")
    with pytest.raises(E.TakenOver):
        one.click()
    with pytest.raises(E.TakenOver):
        other.look()
    view, = one.team.g.shown()
    assert view.kind == "yours"
    one.team.g.hand_back("window:1")
    assert other.look()["ok"]
    with pytest.raises(E.NotYourTurn):
        other.click()
    one.look()
    assert one.click()["ok"]


def test_only_a_window_is_shared(team):
    agent = Agent(team)
    agent.take("screen:all")
    with pytest.raises(E.LeaseBusy):
        Agent(team).take(watch=True)
    with pytest.raises(E.GatewayError, match="only a window"):
        Agent(team).take("screen:all", watch=True)
    agent.take("window:1", watch=True)
    with pytest.raises(E.LeaseBusy):  # one with the whole screen works alone
        Agent(team).take("screen:all")


def test_one_that_watches_has_a_place(tmp_path):
    team = Team(tmp_path, agents=2)
    for watch in (False, True):
        Agent(team).take(watch=watch)
    with pytest.raises(E.LeaseBusy, match="as many agents work already"):
        Agent(team).take(watch=True)


def test_a_wait_sees_the_window_that_its_agent_shares(daemon):  # noqa: F811
    d, port, token = daemon
    d.gw.checks, d.gw.scope_factory = ok_checks(), scope_of
    d.gw.require_answer = lambda hwnd: None
    one = call(port, token, "take_scope", {"scope": "window:16"})
    refused = call(port, token, "take_scope", {"scope": "window:16"})
    assert "watch=true" in refused["error"]["message"]
    two = call(port, token, "take_scope", {"scope": "window:16", "watch": True, "session": refused["session"]})
    assert two["ok"] and two["watch"] and one["label"] != two["label"]
    client = d.gw.registry.authenticate(token)
    for key in (one["session"], two["session"]):
        assert not d.svc.busy_windows(d.gw.leases.request(client, key))
    third = d.gw.leases.request(client, None, start=True)
    assert d.svc.busy_windows(third)(16)
    act = call(port, token, "act", {"session": two["session"], "action": "click", "x": 20, "y": 20})
    assert act["error"]["code"] == "not_your_turn"


# -- what the person sees -----------------------------------------------------------------------------

def test_the_badge_names_both_and_says_who_watches(two):
    one, other = two
    view, = one.team.g.shown()
    assert (view.name, view.kind, view.others, view.say) == ("agent 1", "works", (("agent 2", 1),), "agent 2 watches")
    one.click()
    assert one.team.g.shown()[0].say == "clicking Next"
    one.take(watch=True)
    view, = one.team.g.shown()
    assert (view.kind, view.name, len(view.others)) == ("watches", "agent 1", 1)
    other.take()
    view, = one.team.g.shown()
    assert (view.kind, view.name, view.others) == ("works", "agent 2", (("agent 1", 0),))


def test_a_shared_window_has_one_outline(two):
    one, other = two
    agents = one.team.g.status()["agents"]
    assert [a["outlined"] for a in agents] == [True, False]
    assert [is_shown({**a, "scope": {}}) for a in agents] == [True, False]
    one.team.g.release(one.team.token, one.now.id)
    assert [a["outlined"] for a in one.team.g.status()["agents"]] == [True]


def test_the_picture_has_the_names_in_their_colours():
    from PIL import ImageColor
    b = Rect(0, 0, 9, 9)
    one, _ = badge.draw(View("k", 1, b, "works", "agent 1", "agent 2 watches", 0, "Take over"))
    both, button = badge.draw(View("k", 1, b, "works", "agent 1", "agent 2 watches", 0, "Take over", (("agent 2", 1),)))
    assert both.width > one.width and button.right < both.width
    colours = {c for _, c in both.getcolors(1 << 16)}
    assert {ImageColor.getrgb(c) for c in brand.AGENT_COLOURS[:2]} <= colours
