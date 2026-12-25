"""Agents act only while the watchdog says that its panic key works: they stop within 5 seconds of it going away."""

import json
import sys
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from test_gateway import FakeScope, gw  # noqa: E402,F401  (fixture reuse)
from test_mcp_server import daemon  # noqa: E402,F401
from test_settings_http import _http  # noqa: E402

from overshoulder.gateway import errors as E  # noqa: E402
from overshoulder.gateway.lease import BEAT_S, HUMAN_PAUSE, LeaseManager  # noqa: E402


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def leases():
    clock = Clock()
    m = LeaseManager(clock=clock)
    m.clock = clock
    m.need_watchdog()
    return m


def _may_act(m) -> bool:
    try:
        m.acquire("a", FakeScope())
    except E.Paused:
        return False
    return True


def test_agents_wait_for_the_first_beat(leases):
    assert not _may_act(leases) and list(leases.pauses()) == ["watchdog"]
    leases.beat("ctrl+alt+p")
    assert _may_act(leases)


def test_they_stop_within_5_seconds_of_the_last_beat_and_go_on_with_the_next(leases):
    leases.beat("ctrl+alt+p")
    lease = leases.acquire("a", FakeScope())
    leases.clock.now += BEAT_S - 0.1
    leases.check(lease.id, "a")
    leases.clock.now += 0.2
    assert BEAT_S + 0.1 < 5
    with pytest.raises(E.Paused, match="watchdog"):
        leases.check(lease.id, "a", human_ok=True)  # what a running action asks between its steps
    leases.beat("ctrl+alt+p")
    leases.check(lease.id, "a")


def test_a_watchdog_without_its_key_does_not_count(leases):
    leases.beat("ctrl+alt+p", held=False)
    assert not _may_act(leases)
    assert "another program holds the panic key ctrl+alt+p" in leases.paused_reason()
    assert "--hotkey" in leases.paused_reason()  # the way out


def test_a_watchdog_whose_keyboard_thread_hangs_counts_from_when_it_last_ran(leases):
    leases.beat("ctrl+alt+p")
    lease = leases.acquire("a", FakeScope())
    for hung_s in (1.0, 2.0, 3.0, 4.0):  # it goes on sending, and says so
        leases.clock.now += 1
        leases.beat("ctrl+alt+p", age_s=hung_s)
    with pytest.raises(E.Paused, match="watchdog"):
        leases.check(lease.id, "a")


def test_one_working_watchdog_is_enough(leases):
    """A second one, started by hand, can't have the key that the first one holds."""
    leases.beat("ctrl+alt+p")
    leases.beat("ctrl+alt+p", held=False)
    assert _may_act(leases)


def test_the_watchdogs_return_lifts_no_other_pause(leases):
    leases.panic("panic key")
    leases.pause(HUMAN_PAUSE)
    leases.beat("ctrl+alt+p")
    assert list(leases.pauses()) == ["panic", "human"]


def test_resume_does_not_stand_in_for_the_watchdog(leases):
    leases.pause("operator pause")
    leases.resume()
    assert list(leases.pauses()) == ["watchdog"]


def test_a_running_action_stops_when_the_watchdog_goes(gw):  # noqa: F811
    g, token, lease_id, _ = gw
    g.leases.need_watchdog()
    g.leases.beat("ctrl+alt+p")
    steps = []

    def long_typing(_t, p):
        while len(steps) < 1000:
            steps.append(time.monotonic())
            p["abort"]()
            time.sleep(0.01)

    began = time.monotonic()
    with pytest.raises(E.Paused, match="watchdog"):
        g.run(token, lease_id, "click", long_typing, params={"x": 1, "y": 1})
    assert BEAT_S - 0.5 < time.monotonic() - began < 5


# -- over the operator route -------------------------------------------------------------------------------------

@pytest.fixture
def operator(daemon):  # noqa: F811
    d, port, _ = daemon

    def ask(verb, body=None, key=None):
        status, _, text = _http("GET" if body is None else "POST", f"http://127.0.0.1:{port}/operator/{verb}",
                                None if body is None else json.dumps(body).encode(),
                                {"x-overshoulder-operator": key or d.operator_key, "content-type": "application/json"})
        return status, json.loads(text)

    return ask


def test_a_beat_needs_the_operator_key_and_answers_with_the_status(daemon, operator):  # noqa: F811
    d, _, _ = daemon
    d.gw.leases.need_watchdog()
    well = {"hotkey": "ctrl+alt+p", "held": True, "age_s": 0.1, "pid": 4711}
    assert operator("beat", well, key="wrong")[0] == 403
    for missing in well:
        assert operator("beat", {k: v for k, v in well.items() if k != missing})[0] == 400
    assert operator("status")[1]["pauses"].keys() == {"watchdog"}
    code, out = operator("beat", well)
    assert code == 200 and out["status"]["paused"] is None
    assert 4711 in d.gw.protected_pids  # agents never drive its windows
    assert operator("status")[1]["panic_key"] == "ctrl+alt+p"


def test_the_settings_page_names_the_key_that_works_and_says_when_none_does(daemon):  # noqa: F811
    d, port, _ = daemon
    d.gw.leases.need_watchdog()
    base = f"http://127.0.0.1:{port}"
    d.port_ref["port"] = port
    link = _http("GET", f"{base}/settings?t={d.settings_sessions.new_link()}")
    cookie = {k.lower(): v for k, v in link[1].items()}["set-cookie"].split(";")[0]
    page = _http("GET", f"{base}/settings", cookie=cookie)[2]
    assert "Agents are stopped: the watchdog isn&#x27;t running" in page and "stops the driving agent" not in page
    d.gw.beat("ctrl+alt+o")
    page = _http("GET", f"{base}/settings", cookie=cookie)[2]
    assert "<b>Ctrl+Alt+O</b> stops the driving agent" in page and "Agents are stopped" not in page


@pytest.mark.parametrize("pauses, need_a_yes", [({"watchdog": "the watchdog isn't running"}, False),
                                                ({"panic": "panic key", "watchdog": "no watchdog"}, True)])
def test_the_resume_command_says_what_still_holds_agents(monkeypatch, capsys, pauses, need_a_yes):
    from overshoulder import cli
    status = {"paused": next(iter(pauses.values())), "pauses": pauses}
    monkeypatch.setattr(cli, "_operator", lambda *a, **kw: {"ok": False, "status": status})
    assert cli.main(["resume"]) == 1
    err = capsys.readouterr().err
    assert f"still paused: {status['paused']}" in err and ("need your Yes" in err) is need_a_yes


# -- the watchdog's side -----------------------------------------------------------------------------------------

@pytest.fixture
def key():
    from overshoulder import watchdog as wd
    made = []

    def make(hotkey="ctrl+alt+shift+f11"):
        k = wd.PanicKey(hotkey, on_panic=lambda: None, on_physical=lambda: None)
        made.append(k)
        k.start()
        return k

    yield make
    for k in made:
        k.stop()


def _until(done, timeout=5.0):
    end = time.monotonic() + timeout
    while not done() and time.monotonic() < end:
        time.sleep(0.02)
    return done()


def test_a_key_that_is_taken_is_a_problem_until_it_is_free(key):
    first = key()
    assert _until(lambda: first.held)
    second = key()
    time.sleep(0.4)
    assert second.state()["held"] is False
    first.stop()
    assert _until(lambda: second.held)


def test_a_keyboard_thread_that_hangs_shows_by_its_age(key):
    from overshoulder import watchdog as wd
    k, hang = key(), threading.Event()
    assert _until(lambda: k.held)
    time.sleep(0.6)
    assert k.state()["age_s"] < 0.5  # it comes round without any input
    k.on_panic = lambda: hang.wait(5)
    wd.user32.PostThreadMessageW(k._tid, wd.WM_HOTKEY, 1, 0)  # what Windows posts when the key is pressed
    try:
        assert _until(lambda: k.state()["age_s"] > 0.8, 2)
    finally:
        hang.set()
    assert _until(lambda: k.state()["age_s"] < 0.5)


def test_a_wrong_hotkey_ends_the_watchdog_at_once():
    from overshoulder import watchdog as wd
    with pytest.raises(ValueError, match="needs a modifier"):
        wd.PanicKey("p", on_panic=lambda: None, on_physical=lambda: None)
