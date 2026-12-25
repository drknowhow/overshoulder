"""Agents act only while the watchdog says that its panic key works: they stop within 5 seconds of it going away."""

import json
import os
import socketserver
import sys
import threading
import time
import urllib.request

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from test_gateway import FakeScope, gw  # noqa: E402,F401  (fixture reuse)
from test_mcp_server import _free_port, call, daemon  # noqa: E402,F401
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
    assert "--hotkey" in leases.paused_reason(for_person=True)  # the way out


def test_the_person_is_told_that_an_old_watchdog_may_hold_the_key(leases):
    """It never lets go of it, so to wait for the key would be the wrong advice."""
    leases.beat("ctrl+alt+p", held=False)
    told = leases.paused_reason(for_person=True)
    assert told == leases.panic_key()[1] == leases.pauses(for_person=True)["watchdog"]
    assert "watchdog from before an update" in told and "end that one" in told
    assert "update" not in leases.paused_reason() and "end that one" not in leases.paused_reason()


def test_another_key_that_is_taken_too_is_the_one_that_is_named(leases):
    """The person restarted the watchdog with another key."""
    leases.beat("ctrl+alt+p")
    leases.clock.now += 60
    leases.beat("ctrl+alt+o", held=False)
    key, problem = leases.panic_key()
    assert key == "ctrl+alt+o" and "another program holds the panic key ctrl+alt+o" in problem


def test_the_key_that_works_keeps_its_name_beside_one_that_is_taken(leases):
    leases.beat("ctrl+alt+p")
    leases.beat("ctrl+alt+o", held=False)
    assert leases.panic_key() == ("ctrl+alt+p", None)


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


def _names_a_way_out(text) -> bool:
    return any(x in text for x in ("overshoulder ", "`", "--", "autostart"))


@pytest.mark.parametrize("taken", [False, True])
def test_an_agent_is_told_that_only_the_person_can_fix_it_and_the_person_is_told_how(daemon, operator,  # noqa: F811
                                                                                     monkeypatch, taken):
    d, port, token = daemon
    d.gw.leases.need_watchdog()
    if taken:
        d.gw.beat("ctrl+alt+p", held=False)
        monkeypatch.setattr(d.gw.leases, "_taken_at", float("inf"))  # it goes on saying so
    fact = "another program holds the panic key" if taken else "the watchdog isn't running"
    with pytest.raises(E.Paused) as refused:
        d.gw.leases.acquire("a", FakeScope())
    waited = call(port, token, "wait_for", {"conditions": [{"kind": "file", "path": "C:/none", "event": "exists"}],
                                            "timeout_s": 20})
    status = call(port, token, "status")
    for told in (str(refused.value), waited["error"]["message"], status["paused"], status["pauses"]["watchdog"]):
        assert fact in told and "only the person can fix this" in told and not _names_a_way_out(told)
    shown = operator("status")[1]
    for told in (shown["paused"], shown["pauses"]["watchdog"], d.gw.leases.panic_key()[1],
                 operator("resume", {})[1]["status"]["paused"], d.gw.log.tail(1)[0]["still_paused"]):
        assert fact in told and _names_a_way_out(told) and "tell them" not in told


def test_the_settings_page_names_the_key_that_works_and_says_when_none_does(daemon):  # noqa: F811
    d, port, _ = daemon
    d.gw.leases.need_watchdog()
    base = f"http://127.0.0.1:{port}"
    d.port_ref["port"] = port
    link = _http("GET", f"{base}/settings?t={d.settings_sessions.new_link()}")
    cookie = {k.lower(): v for k, v in link[1].items()}["set-cookie"].split(";")[0]
    page = _http("GET", f"{base}/settings", cookie=cookie)[2]
    assert "Agents are stopped: the watchdog isn&#x27;t running" in page and "stops every agent" not in page
    d.gw.beat("ctrl+alt+o")
    page = _http("GET", f"{base}/settings", cookie=cookie)[2]
    assert "<b>Ctrl+Alt+O</b> stops every agent" in page and "Agents are stopped" not in page


def test_only_the_persons_status_names_the_version(daemon, operator):  # noqa: F811
    from overshoulder import __version__
    _, port, token = daemon
    assert operator("status")[1]["version"] == __version__ and operator("status")[1]["pid"] == os.getpid()
    assert "version" not in call(port, token, "status")


# -- a wait while the watchdog is silent, as after the PC slept ----------------------------------------------------

@pytest.fixture
def waiting(daemon, tmp_path):  # noqa: F811
    """waiting(timeout_s): an agent that waits for a file, and "file", "out" and "slept(s)" (the clock moves on by
    that much, as when the PC wakes: the last sign of life is old)."""
    from overshoulder import settings as st
    d, port, token = daemon
    st.save(st.Settings(poll_interval_ms=100))
    late = [0.0]
    d.gw.leases._clock = lambda: time.monotonic() + late[0]
    d.gw.leases.need_watchdog()
    d.gw.beat("ctrl+alt+p")

    class Waiting:
        file, out = tmp_path / "done.flag", {}

        def slept(self, s):
            late[0] += s

        def over(self, within):
            self.thread.join(within)
            return not self.thread.is_alive()

    def start(timeout_s=30):
        w = Waiting()
        w.thread = threading.Thread(target=lambda: w.out.update(call(port, token, "wait_for", {
            "conditions": [{"kind": "file", "path": str(w.file)}], "timeout_s": timeout_s})), daemon=True)
        w.thread.start()
        time.sleep(1)  # it has looked by now
        return w

    return start


def test_a_wait_goes_on_when_the_pc_wakes_and_the_watchdog_is_back_a_moment_later(daemon, waiting):  # noqa: F811
    d, _, _ = daemon
    w = waiting()
    w.slept(600)
    assert "watchdog" in d.gw.leases.pauses()
    assert not w.over(within=0.6), w.out
    other = threading.Thread(target=d.call, args=(lambda: None,), daemon=True)
    other.start()
    other.join(1)
    assert not other.is_alive(), "it holds up nobody meanwhile"
    d.gw.beat("ctrl+alt+p")
    w.file.write_text("x")
    assert w.over(within=5) and w.out["ok"] and w.out["fired"], w.out


def test_a_wait_sees_nothing_while_the_watchdog_is_silent(daemon, waiting):  # noqa: F811
    w = waiting()
    w.slept(600)
    time.sleep(0.3)
    w.file.write_text("x")
    assert not w.over(within=1), w.out
    daemon[0].gw.beat("ctrl+alt+p")
    assert w.over(within=5) and w.out["fired"], w.out


def test_a_wait_ends_when_the_watchdog_stays_away(daemon, waiting):  # noqa: F811
    w = waiting()
    w.slept(600)
    began = time.monotonic()
    assert w.over(within=BEAT_S + 3) and time.monotonic() - began > BEAT_S - 0.5
    assert w.out["error"]["code"] == "wait_refused" and "watchdog isn't running" in w.out["error"]["message"]


@pytest.mark.parametrize("stop", ["panic", "pause"])
def test_a_panic_or_a_pause_ends_a_wait_at_once_while_the_watchdog_is_silent(daemon, waiting, stop):  # noqa: F811
    w = waiting()
    w.slept(600)
    time.sleep(0.3)
    getattr(daemon[0].gw, stop)("stop")
    assert w.over(within=2) and "paused" in w.out["error"]["message"], w.out


def test_a_wait_ends_at_its_own_time_while_the_watchdog_is_silent(waiting):
    w = waiting(timeout_s=2)
    w.slept(600)
    assert w.over(within=2.5) and w.out["ok"] and w.out["fired"] is False, w.out


# -- the commands --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("pauses, need_a_yes", [({"watchdog": "the watchdog isn't running"}, False),
                                                ({"panic": "panic key", "watchdog": "no watchdog"}, True)])
def test_the_resume_command_says_what_still_holds_agents(monkeypatch, capsys, pauses, need_a_yes):
    from overshoulder import cli
    status = {"paused": next(iter(pauses.values())), "pauses": pauses}
    monkeypatch.setattr(cli, "_operator", lambda *a, **kw: {"ok": False, "status": status})
    assert cli.main(["resume"]) == 1
    err = capsys.readouterr().err
    assert f"still paused: {status['paused']}" in err and ("need your Yes" in err) is need_a_yes


def test_the_resume_command_understands_a_gateway_from_before_the_update(monkeypatch, capsys):
    from overshoulder import cli
    status = {"paused": "panic key; an operator must resume", "active": None, "queue": []}
    monkeypatch.setattr(cli, "_operator", lambda *a, **kw: {"ok": False, "status": status})
    assert cli.main(["resume"]) == 1
    assert "still paused: panic key" in capsys.readouterr().err


@pytest.mark.parametrize("version, says", [(None, "an older version"), ("9.8.7", "version 9.8.7"), ("own", None)])
def test_the_status_command_says_when_the_gateway_is_of_another_version(monkeypatch, capsys, version, says):
    from overshoulder import __version__, cli
    status = {"paused": None, **({"version": version.replace("own", __version__)} if version else {})}
    monkeypatch.setattr(cli, "_operator", lambda *a, **kw: status)
    assert cli.main(["status"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out) == status
    if says:
        assert says in err and __version__ in err and "`overshoulder autostart install`" in err
    else:
        assert err == ""


def _fails(args, capsys) -> str:
    """What a command that ends with exit code 1 says on stderr, in a line or two."""
    from overshoulder import cli
    with pytest.raises(SystemExit) as ended:
        cli.main(args)
    if isinstance(ended.value.code, str):  # Python prints it and exits with 1
        print(ended.value.code, file=sys.stderr)
    else:
        assert ended.value.code == 1
    said = capsys.readouterr().err
    assert 0 < len(said.splitlines()) < 4 and "Traceback" not in said
    return said


@pytest.mark.parametrize("verb", ["status", "panic", "pause", "resume", "settings"])
def test_a_command_says_what_to_do_when_no_gateway_answers(answering, capsys, verb):
    port, _ = answering(b"")
    said = _fails(["--port", str(port), verb], capsys)
    assert f"port {port}" in said and "`overshoulder serve`" in said and "serve.log" in said


def test_a_command_says_so_when_nothing_listens(capsys):
    said = _fails(["--port", str(_free_port()), "status"], capsys)
    assert "no gateway answers" in said


def test_a_command_says_when_the_gateway_is_not_this_persons(answering, capsys):
    port, _ = answering(b'HTTP/1.0 403 Forbidden\r\n\r\n{"error": "forbidden"}')
    said = _fails(["--port", str(port), "status"], capsys)
    assert "another Windows user" in said and "data folder" in said


@pytest.mark.parametrize("odd", ["not HTTP", "a list", "cut short"])
def test_a_command_says_when_another_program_has_the_port(answering, capsys, odd):
    port, _ = answering(ODD[odd])
    assert f"port {port}" in _fails(["--port", str(port), "status"], capsys)


def test_a_command_hides_no_error_of_its_own(monkeypatch):
    from overshoulder import cli, server

    def unreadable():
        raise PermissionError(13, "Permission denied", "operator.key")

    monkeypatch.setattr(server, "ensure_operator_key", unreadable)
    with pytest.raises(PermissionError):
        cli.main(["status"])


# -- the watchdog's side -----------------------------------------------------------------------------------------

GOOD = b'HTTP/1.0 200 OK\r\n\r\n{"ok": true, "status": {"paused": null}}'
ODD = {"cut short": b'HTTP/1.0 200 OK\r\nContent-Length: 90\r\n\r\n{"ok": tr', "not HTTP": b"SSH-2.0-other\r\n",
       "a list": b"HTTP/1.0 200 OK\r\n\r\n[1, 2]", "a number": b"HTTP/1.0 200 OK\r\n\r\n7", "nothing": b""}


@pytest.fixture
def answering():
    """answering(*replies): a program on the gateway's port that sends these bytes, one after the other and then
    the last one again. Returns its port and the requests it got."""
    servers = []

    def start(*replies):
        left, got = list(replies), []

        class Reply(socketserver.StreamRequestHandler):
            def handle(self):
                head = b""
                while not head.endswith(b"\r\n\r\n"):
                    head += self.rfile.read(1)
                length = [x for x in head.lower().split(b"\r\n") if x.startswith(b"content-length:")]
                self.rfile.read(int(length[0].split(b":")[1]) if length else 0)
                got.append(head.split(b" ")[1].decode())
                self.wfile.write(left.pop(0) if len(left) > 1 else left[0])

        servers.append(socketserver.ThreadingTCPServer(("127.0.0.1", 0), Reply))
        threading.Thread(target=servers[-1].serve_forever, daemon=True).start()
        return servers[-1].server_address[1], got

    yield start
    for s in servers:
        s.shutdown()
        s.server_close()


@pytest.mark.parametrize("odd", ODD)
def test_a_panic_is_sent_again_after_an_odd_reply(answering, odd):
    from overshoulder.watchdog import Operator, Panic
    port, got = answering(ODD[odd], GOOD)
    p = Panic(Operator(port, "key").panic, "ctrl+alt+p", retry_s=0.01)
    p.press()
    assert _until(lambda: len(got) == 2)
    time.sleep(0.05)
    p.press()  # the next press is sent too
    assert _until(lambda: len(got) == 3)


def test_a_panic_is_sent_again_after_any_error():
    from overshoulder.watchdog import Panic
    sent = []

    def send(reason):
        sent.append(reason)
        if len(sent) == 1:
            raise RuntimeError("odd")
        return {"ok": True}

    Panic(send, "ctrl+alt+p", retry_s=0.01).press()
    assert _until(lambda: len(sent) == 2)


@pytest.mark.parametrize("odd", ODD)
def test_an_odd_reply_to_a_sign_of_life_counts_as_none(answering, odd):
    from overshoulder.watchdog import Operator
    port, got = answering(ODD[odd], ODD[odd], GOOD)
    op = Operator(port, "key")
    state = {"hotkey": "ctrl+alt+p", "held": True, "age_s": 0.0}
    assert op.beat(state) is None and got == ["/operator/beat", "/operator/status"]
    assert op.beat(state) == {"paused": None}


@pytest.fixture
def beating(monkeypatch):
    """A watchdog that beats every 250 ms by a made-up clock, and `gateway`: what each path gets for an answer."""
    from types import SimpleNamespace

    from overshoulder import watchdog as wd
    now = [100.0]
    monkeypatch.setattr(wd, "time", SimpleNamespace(monotonic=lambda: now[0]))
    op = wd.Operator(1, "key")

    class Beating:
        gateway, sent = {}, []

        def go_on(self, seconds):
            self.sent.clear()
            for _ in range(int(seconds * 4)):
                op.beat({"hotkey": "ctrl+alt+p", "held": True, "age_s": 0.0})
                now[0] += 0.25
            return self.sent.count("beat")

    b = Beating()
    monkeypatch.setattr(op, "_req", lambda path, *a, **kw: b.sent.append(path) or b.gateway.get(path))
    return b


OLD, NEW = {"status": {"paused": None}}, {"beat": {"ok": True, "status": {"paused": None}},
                                          "status": {"paused": "no watchdog", "version": "0.1.1"}}


def test_the_watchdog_names_an_old_gateway_once_and_sends_it_few_beats(beating, capsys):
    """Each one it refuses puts a line into its log."""
    beating.gateway = OLD
    assert beating.go_on(60) <= 6 and beating.sent.count("status") == 240
    said = capsys.readouterr().out
    assert said.count("older version") == 1 and "`overshoulder autostart install`" in said


def test_a_new_gateway_in_an_old_ones_place_gets_its_beat_within_a_second(beating, capsys):
    beating.gateway = OLD
    beating.go_on(11)
    beating.gateway = {}  # it was stopped
    beating.go_on(2)
    beating.gateway = NEW
    assert beating.go_on(1) >= 3 and beating.go_on(10) == 40


def test_a_gateway_that_misses_a_beat_gets_the_next_one_in_time(beating, capsys):
    """Too busy to answer once is not old: agents would stop for no reason."""
    beating.gateway = {"status": NEW["status"]}
    assert beating.go_on(10) == 40 and capsys.readouterr().out == ""
    beating.gateway = {}
    assert beating.go_on(10) == 40 and capsys.readouterr().out == ""


def test_the_way_to_the_gateway_goes_through_no_proxy(answering, monkeypatch):
    from overshoulder import cli
    from overshoulder.watchdog import Operator
    port, got = answering(GOOD)
    for name in ("HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")  # nothing answers there
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(urllib.request, "_opener", None)  # urlopen keeps the one it made for earlier tests
    assert Operator(port, "key").panic("panic key") and cli._operator("status", port, method="GET")
    assert got == ["/operator/panic", "/operator/status"]


@pytest.fixture
def key(monkeypatch):
    """key(): a real panic key without the input hooks, so that no test holds up the person's own mouse and
    keyboard: Windows waits for a hook's thread at every key and mouse move."""
    from overshoulder import watchdog as wd
    made, hooks = [], []
    monkeypatch.setattr(wd.user32, "SetWindowsHookExW", lambda *a: hooks.append(a[0]) or 0)

    def make(hotkey="ctrl+alt+shift+f11"):
        k = wd.PanicKey(hotkey, on_panic=lambda: None, on_physical=lambda: None)
        made.append(k)
        k.start()
        return k

    yield make
    for k in made:
        k.stop()
    assert len(hooks) == 2 * len(made)  # it asked the stand-in for its keyboard and mouse hooks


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
