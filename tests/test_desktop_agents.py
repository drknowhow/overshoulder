"""A Windows desktop named "Agents", on a machine nobody is using: an agent works in apps there while the person types
on their own desktop.

CI runs this file on every change. It never runs at a desk: it adds a Windows desktop and switches between the two."""

import os
import sys
import time
import winreg

import pytest

pytestmark = [pytest.mark.desktop,
              pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver"),
              pytest.mark.skipif(not os.environ.get("CI"), reason="adds a Windows desktop")]

from bghelpers import Hands, Win32App, live_service, user32  # noqa: E402
from test_desktop_focus import LETTER, browser  # noqa: E402

from overshoulder import settings as st  # noqa: E402
from overshoulder.driver import background as bg  # noqa: E402
from overshoulder.driver import desktops, uia  # noqa: E402
from overshoulder.driver import windows as w  # noqa: E402
from overshoulder.gateway import errors as E  # noqa: E402

CTRL, WIN, LEFT, RIGHT, F4 = 0x11, 0x5B, 0x25, 0x27, 0x73


def until(true, what, timeout=10.0):
    end = time.time() + timeout
    while not true():
        assert time.time() < end, what
        time.sleep(0.05)


def press(*keys):
    for up, order in ((0, keys), (2, keys[::-1])):
        for vk in order:
            user32.keybd_event(vk, 0, up, 0)
            time.sleep(0.03)


class Two:
    """The person's desktop with their letter in front, and an agent whose app is on the one beside it."""

    def __init__(self, letter, hands, tmp_path):
        self.letter, self.hands = letter, hands
        self.svc = live_service(tmp_path, settings_source=lambda: st.Settings(input_mode="full"))
        self.token, self.lease = self.svc.gw.registry.add("agent", window="allow"), None
        press(CTRL, WIN, ord("D"))
        until(lambda: desktops.elsewhere(letter.hwnd["main"]), "no second desktop")

    def go_back(self, app):
        """Name the desktop that the app is on, and go to the person's."""
        desktop = desktops._ask(lambda manager: str(manager.GetWindowDesktopId(app.hwnd["main"])), unsaid="")
        assert desktop
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"{desktops._NAMES}\{desktop}") as key:
            winreg.SetValueEx(key, "Name", 0, winreg.REG_SZ, "Agents")
        press(CTRL, WIN, LEFT)
        until(lambda: not desktops.elsewhere(self.letter.hwnd["main"]), "not back on the first desktop")
        self.letter.order("front")
        until(self.is_as_it_was, "the letter is not in front")
        assert desktops.is_for_agents(app.hwnd["main"])

    def is_as_it_was(self):
        letter = self.letter.hwnd["main"]
        return w.foreground() == letter and not w.is_cloaked(letter)

    def listed(self):
        return {x["hwnd"]: x.get("desktop") for x in self.svc.windows(self.token)}

    def take(self, app):
        self.lease = self.svc.acquire(self.token, f"window:{app.hwnd['main']}")["lease_id"]

    def ref(self, name=None, kind=None):
        until(lambda: self.svc.find(self.token, self.lease, name=name, control_type=kind), f"no {name or kind}")
        return self.svc.find(self.token, self.lease, name=name, control_type=kind)[0]["ref"]

    def act(self, action, name=None, kind=None, **kw):
        return self.svc.act(self.token, self.lease, action, ref=self.ref(name, kind), **kw)


@pytest.fixture
def two(tmp_path):
    with Win32App("letter") as letter, Hands() as hands:
        desk = Two(letter, hands, tmp_path)
        yield desk
        press(CTRL, WIN, RIGHT)
        time.sleep(1)
        press(CTRL, WIN, F4)
        until(lambda: not desktops.elsewhere(letter.hwnd["main"]), "the second desktop is still there")


def test_an_agent_works_there_while_they_type(two):
    with Win32App("jumper") as app:
        two.go_back(app)
        assert two.listed()[app.hwnd["main"]] == "Agents" and two.listed()[two.letter.hwnd["main"]] is None
        two.take(app)
        two.hands.start(type=LETTER, gap=0.015)
        two.act("type", kind="Document", text="Hello")
        two.act("invoke", "Ask")
        [dialog] = [h for h, _ in w.owned_windows(app.hwnd["main"])]
        assert w.is_cloaked(dialog) and len(uia.password_rects(dialog)) == 1
        two.act("click", "Done")  # in the dialog that this opened there
        two.hands.done()
        assert app.text() == "Hello" and app.wait_pressed(2) == ["Ask", "Done"]
        time.sleep(0.3)
        assert two.letter.text() == LETTER and two.is_as_it_was() and desktops.is_for_agents(app.hwnd["main"])
        shot = two.svc.screenshot(two.token, two.lease)
        assert shot
        with pytest.raises(E.NeedsRealInput, match="another desktop"):
            two.svc.act(two.token, two.lease, "activate")
        assert two.is_as_it_was()


def test_an_app_that_comes_in_front_there_brings_nobody_along(two):
    with Win32App("jumper") as app:
        two.go_back(app)
        two.take(app)
        two.act("invoke", "Later")  # it comes when the action is long done
        until(lambda: bg.jumped(app.hwnd["main"]), "it did not come in front")
        time.sleep(1)
        assert two.is_as_it_was()
        with pytest.raises(E.OtherDesktop, match="comes in front by itself"):
            two.act("invoke", "Ask")


def test_a_browser_there_stays_with_the_person(two, tmp_path):
    with browser(tmp_path) as page:
        two.go_back(page)
        assert two.listed()[page.hwnd["main"]] == "Agents"
        with pytest.raises(E.OtherDesktop, match="Ask the person to move it"):
            two.take(page)
        assert two.is_as_it_was()
