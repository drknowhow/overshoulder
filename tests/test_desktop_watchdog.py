"""The gateway and the watchdog as the two programs they are: agents may act only while the watchdog runs and
has its panic key. CI runs this file on every change."""

import ctypes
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
from overshoulder.cli import main
main()"""


class Programs:
    """A gateway, and watchdogs for it, with a data folder and a port of their own."""

    def __init__(self, home):
        self.home, self.running = home, []
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.start("serve")
        self.until(lambda: self.paused() != "", 60)

    def start(self, *args):
        self.running.append(subprocess.Popen(
            [sys.executable, "-c", RUN, "--port", str(self.port), *args],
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

    def until(self, done, timeout):
        """How long it took until done()."""
        began = time.monotonic()
        while not done():
            assert self.running[0].poll() is None, "the gateway ended"
            assert time.monotonic() - began < timeout, f"still {self.paused()!r}"
            time.sleep(0.05)
        return time.monotonic() - began


@pytest.fixture
def programs(tmp_path):
    p = Programs(tmp_path / "home")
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
