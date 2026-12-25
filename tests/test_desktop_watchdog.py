"""The gateway and the watchdog as the two programs they are: agents may act only while the watchdog runs and
has its panic key. CI runs this file on every change."""

import ctypes
import ctypes.wintypes as wt
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

pytestmark = [pytest.mark.desktop,
              pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")]

KEY = "ctrl+alt+shift+f12"
# The overshoulder command, on an account that is an administrator's, as CI's is. The gateway refuses those.
RUN = """from overshoulder.gateway import policy
policy.self_elevated = lambda: False
%s
from overshoulder.cli import main
main()"""


class Programs:
    """A gateway, and watchdogs for it, with a data folder and a port of their own."""

    def __init__(self, home, also=""):
        self.home, self.running, self.run = home, [], RUN % also
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.start("serve")
        self.until(lambda: self.paused() != "", 60)

    def start(self, *args):
        self.running.append(subprocess.Popen(
            [sys.executable, "-c", self.run, "--port", str(self.port), *args],
            env={**os.environ, "OVERSHOULDER_HOME": str(self.home)}))
        return self.running[-1]

    def paused(self):
        """Why agents may not act, None if they may, "" while no gateway answers."""
        try:
            key = (self.home / "operator.key").read_text(encoding="utf-8").strip()
            req = urllib.request.Request(f"http://127.0.0.1:{self.port}/operator/status",
                                         headers={"x-overshoulder-operator": key})
            with urllib.request.urlopen(req, timeout=5) as r:
                return json.loads(r.read())["paused"]
        except OSError:
            return ""

    def until(self, done, timeout, gateway=True):
        """How long it took until done()."""
        began = time.monotonic()
        while not done():
            assert not gateway or self.running[0].poll() is None, "the gateway ended"
            assert time.monotonic() - began < timeout, f"still {self.paused()!r}"
            time.sleep(0.05)
        return time.monotonic() - began


DRAG = """import os, sys, threading, time
from overshoulder.driver import input as inp
def drag():
    while not os.path.exists(os.environ["OVERSHOULDER_HOME"] + "/drag"):
        time.sleep(0.05)
    inp.drag(200, 300, 600, 300, steps=1000)
if "serve" in sys.argv:
    threading.Thread(target=drag, daemon=True).start()"""


@pytest.fixture
def programs(tmp_path, request):
    p = Programs(tmp_path / "home", getattr(request, "param", ""))
    yield p
    for each in p.running:
        each.kill()


def test_agents_may_act_only_while_a_watchdog_runs(programs):
    assert "the watchdog isn't running" in str(programs.paused())
    watchdog = programs.start("watchdog", "--hotkey", KEY)
    programs.until(lambda: programs.paused() is None, 30)
    watchdog.kill()
    assert programs.until(programs.paused, 5) > 1  # not at the first beat that is late
    programs.start("watchdog", "--hotkey", KEY)
    programs.until(lambda: programs.paused() is None, 30)


def test_agents_wait_while_another_program_holds_the_panic_key(programs):
    user32 = ctypes.windll.user32
    assert user32.RegisterHotKey(None, 1, 0x1 | 0x2 | 0x4, 0x7B)  # Ctrl+Alt+Shift+F12, for this program
    try:
        programs.start("watchdog", "--hotkey", KEY)
        programs.until(lambda: "another program holds the panic key" in str(programs.paused()), 30)
    finally:
        user32.UnregisterHotKey(None, 1)
    programs.until(lambda: programs.paused() is None, 5)


@pytest.mark.parametrize("programs", [DRAG], indirect=True, ids=["drag"])
def test_the_watchdog_lets_go_of_a_drag_whose_gateway_died(programs):
    """The person's next move of the mouse would drag something."""
    user32, at = ctypes.windll.user32, wt.POINT()

    def down():
        return bool(user32.GetAsyncKeyState(0x01) & 0x8000)

    programs.start("watchdog", "--hotkey", KEY)
    programs.until(lambda: programs.paused() is None, 30)
    try:
        (programs.home / "drag").touch()
        programs.until(down, 5)
        time.sleep(0.5)
        assert down()
        programs.running[0].kill()
        programs.running[0].wait()
        programs.until(lambda: not down(), 5, gateway=False)  # Windows would leave it down
        user32.GetCursorPos(ctypes.byref(at))
        assert abs(at.x - 200) <= 1 and abs(at.y - 300) <= 1
    finally:
        programs.running[0].kill()
        user32.mouse_event(0x0004, 0, 0, 0, 0)


LEND = """import json, os, sys, threading, time
from overshoulder.driver import background as bg
from overshoulder.gateway.lent import LENT_FILE, Lent
def lend():
    home = os.environ["OVERSHOULDER_HOME"]
    while not os.path.exists(home + "/lend"):
        time.sleep(0.05)
    theirs, agents = json.load(open(home + "/lend"))
    from pathlib import Path
    Lent(Path(home, LENT_FILE)).note(((300, 200), theirs), agents)
    bg.set_foreground(agents)
if "serve" in sys.argv:
    threading.Thread(target=lend, daemon=True).start()"""


@pytest.mark.parametrize("programs", [LEND], indirect=True, ids=["lend"])
def test_the_watchdog_gives_back_the_window_that_a_gateway_had_when_it_died(programs):
    from bghelpers import Win32App, cursor

    from overshoulder.driver import windows as w
    programs.start("watchdog", "--hotkey", KEY)
    programs.until(lambda: programs.paused() is None, 30)
    with Win32App("jumper") as app, Win32App("letter") as letter:
        letter.order("front")
        programs.until(lambda: w.foreground() == letter.hwnd["main"], 5)
        written = programs.home / "lend.new"
        written.write_text(json.dumps([letter.hwnd["main"], app.hwnd["main"]]))
        written.rename(programs.home / "lend")
        programs.until(lambda: w.foreground() == app.hwnd["main"], 5)
        time.sleep(1)
        assert w.foreground() == app.hwnd["main"]  # it may only take its time
        programs.running[0].kill()
        programs.until(lambda: w.foreground() == letter.hwnd["main"], 5, gateway=False)
        assert cursor() == (300, 200) and not (programs.home / "lent.json").exists()
