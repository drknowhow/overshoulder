"""Live, on a desktop nobody is using: an agent follows a real window, and does several steps in a row in it. All of it
in the background, without the mouse or the keyboard.

CI runs this file on every change. At a desk its windows come up for some seconds."""

import sys
import threading
import time

import pytest

pytestmark = [pytest.mark.desktop,
              pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")]

from bghelpers import Win32App, live_service  # noqa: E402
from test_desktop_focus import browser  # noqa: E402

from overshoulder.driver import uia  # noqa: E402

FORM = """<!doctype html><title>Overshoulder page</title>
<p><input aria-label=Name> <input type=checkbox aria-label=Agree> <input type=password aria-label=Secret value=hidden>
<p><button onclick="setTimeout(() => more.innerHTML = '<button onclick=ready()>Finish</button>', 400)">Next</button>
<div id=more></div><p id=end>
<script>function ready() { end.textContent = 'All set, ' + document.querySelector('input').value }</script>"""


class Agent:
    def __init__(self, svc, hwnd):
        self.svc, self.token = svc, svc.gw.registry.add("agent", window="allow")
        self.lease = svc.acquire(self.token, f"window:{hwnd}")["lease_id"]

    def do(self, tool, *args, **kw):
        with self.svc.gw.turn:
            return getattr(self.svc, tool)(self.token, self.lease, *args, **kw)


@pytest.fixture
def page(tmp_path):
    svc = live_service(tmp_path)
    with browser(tmp_path, FORM) as app:
        end = time.time() + 20
        while not any(c.name == "Agree" for c in uia.read_all(app.hwnd["main"])) and time.time() < end:
            time.sleep(0.2)
        yield Agent(svc, app.hwnd["main"])


def names(changes, kind="appeared"):
    return [c["name"] for c in changes.get(kind, ())]


def test_a_form_in_a_page_is_filled_in_one_go(page):
    page.do("observe")
    out = page.do("steps", [
        {"action": "set_value", "find": {"name": "Name"}, "value": "Ann"},
        {"action": "toggle", "find": {"name": "Agree"}},
        {"action": "invoke", "find": {"name": "Next", "control_type": "Button"}},  # it answers after a while
        {"action": "invoke", "find": {"name": "Finish"}}])
    assert out["ok"], out
    told = out["changes"] if "All set, Ann" in names(out["changes"]) else page.do("watch", 5)["changes"]
    assert "All set, Ann" in names(told)
    assert "hidden" not in str(out)


def test_a_change_in_a_page_reaches_an_agent_that_watches(page):
    page.do("observe")
    ref = page.do("find", name="Next")[0]["ref"]
    told = names(page.do("act", "invoke", ref=ref).get("changes", {}))  # on a slow PC it is there by now
    out = page.do("watch", 10)
    assert (told + names(out["changes"])).count("Finish") == 1 and out["after_s"] < 8
    assert page.do("watch", 0.5, pixels=False)["changed"] is False


def test_a_classic_window_that_changes_by_itself(tmp_path):
    svc = live_service(tmp_path)
    with Win32App("jumper") as app:
        agent = Agent(svc, app.hwnd["main"])
        agent.do("observe")
        agent.do("watch", 1)  # until it is drawn
        assert agent.do("watch", 0.5)["changes"] == {}
        threading.Timer(0.3, lambda: uia.w.user32.SetWindowTextW(app.hwnd["main"], "Another title")).start()
        assert agent.do("watch", 10)["changes"]["titles"][0]["now"] == "Another title"
