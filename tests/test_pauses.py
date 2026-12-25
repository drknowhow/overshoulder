"""Pauses stand side by side: none that comes, ends or is lifted takes another with it, and a panic goes only
with the person's Yes to that very panic."""

import json
import sys
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from test_gateway import FakeScope, gw, ok_checks  # noqa: E402,F401  (fixture reuse)
from test_mcp_server import daemon  # noqa: E402,F401
from test_settings_http import _http  # noqa: E402

from overshoulder.gateway import errors as E  # noqa: E402
from overshoulder.gateway import policy  # noqa: E402
from overshoulder.gateway.clients import ClientRegistry  # noqa: E402
from overshoulder.gateway.core import gateway_for_tests  # noqa: E402
from overshoulder.gateway.guard import CONFIG_PAUSE  # noqa: E402
from overshoulder.gateway.lease import HUMAN_PAUSE, LeaseManager  # noqa: E402
from overshoulder.watchdog import WatchdogState  # noqa: E402


def _held(g, token) -> bool:
    """Whether agents are stopped: none can take a scope."""
    try:
        g.acquire(token, "window:16")
    except E.Paused:
        return True
    return False


def _answers_yes(g) -> list[dict]:
    asked: list[dict] = []
    g.approver = policy.CallbackApprover(lambda req: asked.append(req) or True)
    return asked


@pytest.fixture
def settings_question(gw, tmp_path):  # noqa: F811
    """ask(answer): a client added behind the gateway's back, wired as the running gateway does it. The
    question gets this answer, or stays open for None."""
    from overshoulder.server import Daemon
    from overshoulder.service import Service
    g = gw[0]
    d, done = Daemon(Service(g, shots_dir=tmp_path / "shots")), threading.Event()

    def ask(answer):
        def person(req):
            if "no saved copy" in req["reason"]:  # the first start's question about the files as they are
                return True
            return answer if answer is not None else done.wait(30) and None

        guard = d.start_config_guard(ask=person, poll_s=60)
        guard.wait(5)
        ClientRegistry(g.registry.path).add("intruder", window="allow")
        assert guard.check()
        if answer is not None:
            guard.wait(5)

    yield ask
    done.set()
    d.stop()


# -- a panic -------------------------------------------------------------------------------------------

def test_a_person_active_pause_after_a_panic_does_not_undo_it(gw):  # noqa: F811
    """The watchdog had just seen the person type, so its pause arrives after the panic, and 5 s later its
    resume."""
    g, token, _, _ = gw
    g.panic()
    g.pause(HUMAN_PAUSE)
    assert "panic" in g.status()["paused"]
    g.resume(only_if=HUMAN_PAUSE)
    assert "panic" in g.status()["paused"] and _held(g, token)


def test_a_settings_question_during_a_panic_does_not_undo_it(gw, settings_question):  # noqa: F811
    g, token, _, _ = gw
    g.panic()
    settings_question(True)
    assert "panic" in g.status()["paused"] and _held(g, token)


@pytest.mark.parametrize("what", ["panic", "settings"])
def test_no_reason_text_lifts_a_panic_or_the_settings_pause(gw, settings_question, what):  # noqa: F811
    """The reason stands in the status for anyone to read, so sending it back proves nothing."""
    g, _, _, _ = gw
    asked = _answers_yes(g)
    if what == "panic":
        g.panic()
    else:
        settings_question(None)
    was = g.status()["paused"]
    assert was and not g.resume(only_if=was)
    assert g.status()["paused"] == was and asked == []


def test_a_yes_to_one_panic_does_not_lift_a_later_one_with_the_same_words(gw):  # noqa: F811
    g, _, _, _ = gw
    g.panic("panic key")
    g.approver = policy.CallbackApprover(lambda req: g.panic("panic key") or True)
    assert not g.resume()
    assert "panic" in g.status()["paused"]


def test_a_panic_outlives_a_restart_of_the_gateway(tmp_path):
    def start():
        return gateway_for_tests(tmp_path, checks=ok_checks(), scope_factory=lambda s: FakeScope())

    g = start()
    token = g.registry.add("agent-a", window="allow")
    g.panic("panic hotkey ctrl+alt+p")
    g = start()
    assert "panic hotkey ctrl+alt+p" in (g.status()["paused"] or "") and _held(g, token)
    _answers_yes(g)
    assert g.resume()
    assert not start().status()["paused"]  # lifted for good


def test_a_panic_record_that_cannot_be_read_still_holds(tmp_path):
    (tmp_path / "panic.json").write_text("{half", encoding="utf-8")
    g = gateway_for_tests(tmp_path, checks=ok_checks(), scope_factory=lambda s: FakeScope())
    assert "panic" in g.status()["paused"]


def test_no_client_gets_in_between_the_end_of_the_lease_and_the_pause(gw):  # noqa: F811
    """Another agent asks for the desktop at the moment the panic ends the lease it was waiting for."""
    g, _, _, _ = gw
    g.registry.add("agent-b", window="allow")
    got = []

    def try_now(lease, reason):
        t = threading.Thread(target=lambda: got.append(_try(g.leases)))
        t.start()
        t.join(0.5)  # it waits for the manager's lock, or it gets in

    g.leases.on_end = try_now
    pause = LeaseManager.pause

    def slow_pause(self, *a, **k):  # as when Windows switches threads right there
        time.sleep(0.3)
        return pause(self, *a, **k)

    g.leases.pause = slow_pause.__get__(g.leases)
    g.panic()
    end = time.monotonic() + 3
    while not got and time.monotonic() < end:
        time.sleep(0.01)
    assert got == ["paused"]


def _try(leases) -> str:
    try:
        leases.acquire("agent-b", FakeScope())
        return "driving"
    except E.Paused:
        return "paused"


# -- the other pauses ------------------------------------------------------------------------------------

def test_an_operators_pause_outlives_the_person_going_idle(gw):  # noqa: F811
    g, token, _, _ = gw
    g.pause("operator pause")
    g.pause(HUMAN_PAUSE)
    g.resume(only_if=HUMAN_PAUSE)
    assert g.status()["paused"] == "operator pause" and _held(g, token)


def test_a_plain_resume_leaves_the_settings_question_open(gw, settings_question):  # noqa: F811
    g, _, _, _ = gw
    settings_question(None)
    g.pause("operator pause")
    assert not g.resume()  # agents are still held
    assert g.status()["paused"] == CONFIG_PAUSE and list(g.status()["pauses"]) == ["config"]


def test_a_yes_lifts_the_panic_and_the_operators_pause_with_it(gw):  # noqa: F811
    g, token, _, _ = gw
    g.pause("operator pause")
    g.panic()
    _answers_yes(g)
    assert g.resume() and not g.status()["paused"] and not _held(g, token)


def test_the_log_says_who_lifted_a_panic(gw):  # noqa: F811
    g, _, _, _ = gw
    g.pause("operator pause")
    assert g.resume() and "answered_by" not in g.log.tail(1)[0]  # nobody was asked
    g.panic()

    def program_clicks(req):
        req["answered_by"] = "desktop (clicked by a program)"
        return True

    g.approver = policy.CallbackApprover(program_clicks)
    assert g.resume()
    row = g.log.tail(1)[0]
    assert row["event"] == "resumed" and row["answered_by"] == "desktop (clicked by a program)"


def test_a_no_leaves_everything_as_it_was(gw):  # noqa: F811
    g, _, _, _ = gw
    g.pause("operator pause")
    g.panic()
    assert not g.resume()  # DenyAll
    assert list(g.status()["pauses"]) == ["panic", "operator"]


# -- over the operator route -------------------------------------------------------------------------------

def test_the_operator_route_lifts_no_panic_by_its_text(daemon):  # noqa: F811
    d, port, _ = daemon
    asked = _answers_yes(d.gw)

    def operator(verb, body=None):
        _, _, text = _http("GET" if body is None else "POST", f"http://127.0.0.1:{port}/operator/{verb}",
                           None if body is None else json.dumps(body).encode(),
                           {"x-overshoulder-operator": d.operator_key, "content-type": "application/json"})
        return json.loads(text)

    operator("panic", {"reason": "panic key"})
    shown = operator("status")["paused"]
    assert not operator("resume", {"only_if": shown})["ok"] and asked == []
    assert operator("status")["paused"] == shown
    assert operator("resume", {})["ok"] and len(asked) == 1


# -- the watchdog's side --------------------------------------------------------------------------------------

def test_the_watchdog_ends_its_own_pause_beside_a_panic():
    s = WatchdogState(idle_resume_s=5)
    s.on_physical_input(100.0)
    both = {"paused": "panic key; an operator must resume", "active": None,
            "pauses": {"panic": "panic key; an operator must resume", "human": HUMAN_PAUSE}}
    assert s.decide(103.0, both) is None
    assert s.decide(106.0, both) == "resume"  # only its own: the panic stays


def test_a_restarted_watchdog_ends_the_pause_the_last_one_left():
    s = WatchdogState(idle_resume_s=5)
    left = {"paused": HUMAN_PAUSE, "active": {"client": "a"}, "pauses": {"human": HUMAN_PAUSE}}
    assert s.decide(1000.0, left) == "resume"


def test_a_panic_is_sent_again_until_the_gateway_takes_it():
    from overshoulder.watchdog import Panic
    answers = [None, None, {"ok": True}]
    sent = []
    p = Panic(lambda reason: sent.append(reason) or answers.pop(0), "ctrl+alt+p", retry_s=0.01)
    p.press()
    end = time.monotonic() + 5
    while answers and time.monotonic() < end:
        time.sleep(0.01)
    time.sleep(0.05)
    assert sent == ["panic hotkey ctrl+alt+p"] * 3
