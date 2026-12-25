"""The two login tasks: installing again restarts both, and the panic key stays the one the person chose."""

import json
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from overshoulder import autostart

WATCHDOG = "Overshoulder Watchdog"


@pytest.fixture(autouse=True)
def gateway(monkeypatch):
    """No gateway runs, whatever does on this PC. gateway(answer) starts a stand-in on a port of its own:
    answer(request handler) sends its reply to the status."""
    from overshoulder import server, watchdog
    monkeypatch.setattr(server, "DEFAULT_PORT", 1)
    asked = watchdog.Operator._req
    # Without a call: Windows takes 2 s to find a port closed.
    monkeypatch.setattr(watchdog.Operator, "_req", lambda self, *a, **kw: None)
    running = []

    def start(answer):
        class Reply(BaseHTTPRequestHandler):
            def do_GET(self):
                answer(self)

            def log_message(self, *a):
                pass

        running.append(ThreadingHTTPServer(("127.0.0.1", 0), Reply))
        threading.Thread(target=running[-1].serve_forever, daemon=True).start()
        monkeypatch.setattr(server, "DEFAULT_PORT", running[-1].server_port)
        monkeypatch.setattr(watchdog.Operator, "_req", asked)

    yield start
    for s in running:
        s.shutdown()
        s.server_close()


def _says(status, code=200):
    def answer(request):
        request.send_response(code)
        request.end_headers()
        request.wfile.write(json.dumps(status).encode())
    return answer


@pytest.fixture
def tasks(monkeypatch):
    """PowerShell with two registered tasks: `args` is what each starts, `scripts` everything it ran."""
    class Tasks:
        scripts, args = [], {}

    def ps(script):
        Tasks.scripts.append(script)
        name = re.search(r"-TaskName '([^']+)'", script).group(1)
        if new := re.search(r"-Argument '([^']+)'", script):
            Tasks.args[name] = new.group(1)
        return subprocess.CompletedProcess(script, 0, Tasks.args.get(name, ""), "")

    monkeypatch.setattr(autostart, "_ps", ps)
    return Tasks


def test_the_chosen_panic_key_stays_when_it_is_installed_again(tasks):
    out = autostart.install(hotkey="Ctrl + Alt + O")
    assert out["panic_key"] == "ctrl+alt+o"
    assert tasks.args == {"Overshoulder Gateway": "-m overshoulder.launch serve",
                          WATCHDOG: "-m overshoulder.launch watchdog --hotkey ctrl+alt+o"}
    autostart.install()  # after an update
    assert tasks.args[WATCHDOG].endswith("--hotkey ctrl+alt+o")
    autostart.install(hotkey="ctrl+alt+p")
    assert tasks.args[WATCHDOG].endswith("--hotkey ctrl+alt+p")


def test_a_first_install_uses_the_usual_key(tasks):
    assert autostart.install()["panic_key"] == "ctrl+alt+p"


@pytest.mark.parametrize("wrong", ["p", "ctrl+alt", "ctrl+win+p", "ctrl+a+p", "ctrl+alt+nosuchkey",
                                   "ctrl+alt+'; calc; '"])
def test_a_key_that_cannot_work_changes_nothing(tasks, wrong):
    with pytest.raises(ValueError):
        autostart.install(hotkey=wrong)
    assert not tasks.args


def test_installing_again_restarts_what_runs(tasks):
    """Otherwise the programs from before an update run on, and a new gateway waits for a new watchdog."""
    autostart.install()
    scripts = [s for s in tasks.scripts if "Register-ScheduledTask" in s]
    assert len(scripts) == 2
    for s in scripts:
        assert s.index("Stop-ScheduledTask") < s.index("Register-ScheduledTask") < s.index("\nStart-ScheduledTask")


def test_the_commands_say_what_is_wrong_with_the_key_and_start_nothing(tasks, monkeypatch, capsys):
    from overshoulder import cli, watchdog
    monkeypatch.setattr(watchdog, "run", lambda *a: pytest.fail("the watchdog started"))
    for args in (["watchdog", "--hotkey", "ctrl+win+p"], ["autostart", "install", "--hotkey", "ctrl+win+p"]):
        assert cli.main(args) == 2
        assert "one other key" in capsys.readouterr().err
    tasks.args[WATCHDOG] = "-m overshoulder.launch watchdog --hotkey ctrl+win+p"  # chosen when it was still taken
    assert cli.main(["autostart", "install"]) == 2
    err = capsys.readouterr().err
    assert "'ctrl+win+p'" in err and "--hotkey" in err
    assert not any("Register-ScheduledTask" in s for s in tasks.scripts)


# -- a panic that is on while Overshoulder is updated --------------------------------------------------------

# What 0.1.0 answers. It holds a panic in memory only.
PANIC_0_1_0 = {"paused": "panic hotkey ctrl+alt+p; an operator must resume", "active": None, "queue": [],
               "pointer": None, "agent_box": {}}


def _kept():
    """The panic the next gateway starts with."""
    from overshoulder.gateway.clients import default_home
    from overshoulder.gateway.core import gateway_for_tests
    return gateway_for_tests(default_home()).leases.panicked()


def test_a_panic_in_a_gateway_that_keeps_none_outlives_the_update(tasks, gateway, monkeypatch):
    gateway(_says(PANIC_0_1_0))
    ps, before_the_stop = autostart._ps, []
    monkeypatch.setattr(autostart, "_ps", lambda s: before_the_stop.append(_kept()) or ps(s))
    out = autostart.install()
    assert before_the_stop[1][1] == _kept()[1] == PANIC_0_1_0["paused"]  # [0] only reads the chosen key
    assert "overshoulder resume" in out["panic"] and len(tasks.args) == 2


def test_a_panic_that_is_recorded_already_keeps_its_record(tasks, gateway):
    from overshoulder.gateway.clients import default_home
    record = default_home() / "panic.json"
    record.write_text('{"reason": "the first one", "at": 1}', encoding="utf-8")
    gateway(_says(PANIC_0_1_0))
    autostart.install()
    assert record.read_text(encoding="utf-8") == '{"reason": "the first one", "at": 1}'


@pytest.mark.parametrize("status", [{"paused": None}, {"paused": "operator pause"}, {"paused": "human input"},
                                    {"paused": ["; an operator must resume"]}, {}, [1], "text", None])
def test_nothing_but_a_panic_is_taken_for_one(tasks, gateway, status):
    gateway(_says(status))
    assert "panic" not in autostart.install() and _kept() is None and len(tasks.args) == 2


def test_a_panic_that_cannot_be_recorded_is_said_and_the_update_goes_on(tasks, gateway, monkeypatch):
    from overshoulder.gateway.core import Gateway

    def full(path, reason):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Gateway, "write_panic", full)
    gateway(_says(PANIC_0_1_0))
    out = autostart.install()
    assert "press the panic key again" in out["panic"] and len(tasks.args) == 2


def test_installing_does_not_wait_for_a_program_that_goes_on_answering(tasks, gateway):
    """Each piece comes in time; the answer has no end."""
    done = threading.Event()

    def drip(request):
        request.send_response(200)
        request.end_headers()
        while not done.wait(0.1):
            request.wfile.write(b" ")

    gateway(drip)
    began = time.monotonic()
    try:
        autostart.install()
        assert time.monotonic() - began < 10 and len(tasks.args) == 2
    finally:
        done.set()


def test_installing_goes_on_when_the_gateway_belongs_to_somebody_else_or_the_key_is_missing(tasks, gateway):
    from overshoulder.server import operator_key_path
    gateway(_says({"error": "forbidden"}, 403))
    assert not operator_key_path().exists()
    autostart.install()
    assert _kept() is None and len(tasks.args) == 2
