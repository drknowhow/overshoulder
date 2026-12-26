"""Live, on a desktop nobody is using: the badge on an agent's window. The person takes the window while the agent
types in it and hands it back, and goes on with their letter all the while.

CI runs this file on every change. At a desk it takes the mouse and keyboard for half a minute."""

import ctypes
import sys
import threading
import time

import pytest

pytestmark = [pytest.mark.desktop,
              pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")]

from bghelpers import Hands  # noqa: E402
from test_desktop_focus import LETTER, desk  # noqa: E402, F401

from overshoulder.badge import WAKE_BACK_S, Badges  # noqa: E402
from overshoulder.driver import input as inp  # noqa: E402
from overshoulder.driver import overlay  # noqa: E402
from overshoulder.driver import windows as w  # noqa: E402
from overshoulder.gateway.errors import GatewayError  # noqa: E402

user32 = ctypes.WinDLL("user32")


def until(what, timeout=5.0):
    end = time.time() + timeout
    while not what() and time.time() < end:
        time.sleep(0.02)
    assert what()


@pytest.fixture
def badges(desk):  # noqa: F811
    group = Badges(desk.svc.gw.shown, desk.svc.gw.badge_pressed)
    group.start()
    until(lambda: any(b.at for b in group.shown.values()))
    yield group
    group.stop()


def the_one(badges, says=""):
    until(lambda: any(says in b.view.button for b in badges.shown.values()))
    badge, = badges.shown.values()
    return badge


def middle(badge):
    x, y = badge.button.center()
    return [badge.at[0] + x, badge.at[1] + y]


def test_the_person_takes_the_window_and_hands_it_back(desk, badges):  # noqa: F811
    key, app = desk.svc.gw.leases.all()[0], desk.app.hwnd["main"]
    field, errors = desk.svc.find(desk.token, desk.lease, control_type="Document")[0]["ref"], []

    def work():
        while not errors:
            try:
                desk.act("type", ref=field, text="a")
            except GatewayError as e:
                errors.append(e.code)

    agent = threading.Thread(target=work, daemon=True)
    agent.start()
    until(lambda: desk.app.text().count("a") > 3)
    badge = the_one(badges, "Take over")
    until(lambda: time.monotonic() > badge.awake_at)
    text = LETTER * 2
    desk.hands.start(type=text, gap=0.015)
    with Hands() as mouse:
        mouse.do(click=middle(badge))
        until(lambda: errors)
        assert errors == ["taken_over"] and not agent.join(5)
        typed = desk.app.text()
        assert app not in [x["hwnd"] for x in desk.svc.windows(desk.token)]
        the_one(badges, "Hand back")
        mouse.do(click=middle(badge))  # as if they had clicked twice
        time.sleep(WAKE_BACK_S + 0.2)
        inp.click(*middle(badge))  # by an agent, if the gateway ever let one
        time.sleep(0.4)
        assert desk.svc.gw.taken.holds(app) and desk.app.text() == typed
        mouse.do(click=middle(badge))
        until(lambda: not desk.svc.gw.taken.holds(app))
    desk.hands.done()
    desk.assert_all_arrived(text)  # none of these clicks took the keyboard from them

    desk.lease = desk.svc.gw.leases.of(key.owner).id
    assert app in [x["hwnd"] for x in desk.svc.windows(desk.token)]
    with pytest.raises(GatewayError) as e:
        desk.act("click", x=w.window_rect(app).center()[0], y=w.window_rect(app).center()[1])
    assert e.value.code == "look_first"
    desk.act("type", ref=desk.svc.find(desk.token, desk.lease, control_type="Document")[0]["ref"], text="b")
    assert desk.app.text().count("b") == 1


def in_order(*windows):
    """These windows, the one on top first."""
    found, h = [], user32.GetTopWindow(None)
    while h:
        found += [h] if h in windows else []
        h = user32.GetWindow(h, 2)
    return found


def test_it_lies_right_over_the_window_it_is_for(desk, badges):  # noqa: F811
    """What covers the window covers its badge, and what the person brings to the front is never under one."""
    badge, app, letter = the_one(badges), desk.app.hwnd["main"], desk.letter.hwnd["main"]
    for front, order in ((desk.letter, [letter, badge.hwnd, app]), (desk.app, [badge.hwnd, app, letter])):
        front.order("front")
        desk.until_front(front)
        until(lambda: overlay.is_over(badge.hwnd, app))
        assert in_order(badge.hwnd, app, letter) == order
    user32.ShowWindow(app, 6)  # minimised
    until(lambda: not user32.IsWindowVisible(badge.hwnd))
    user32.ShowWindow(app, 3)  # as large as the screen: the badge lies in it, at the top
    until(lambda: user32.IsWindowVisible(badge.hwnd) and badge.at and w.frame_bounds(app).contains(*middle(badge)))
    user32.ShowWindow(app, 9)


def test_no_picture_shows_it(desk, badges, tmp_path):  # noqa: F811
    from overshoulder.driver import capture
    badge = the_one(badges)
    desk.app.order("front")
    desk.until_front(desk.app)
    until(lambda: overlay.is_over(badge.hwnd, desk.app.hwnd["main"]))

    def in_a_picture():
        x, y = badge.at
        shot = capture.grab(w.Rect(x, y, x + badge.size[0], y + badge.size[1]))
        return (0x25, 0x63, 0xEB) in {c for _, c in shot.convert("RGB").getcolors(1 << 20)}

    assert not in_a_picture()
    user32.SetWindowDisplayAffinity(badge.hwnd, 0)
    until(in_a_picture)  # which shows that the badge is there to be seen


def test_two_agents_share_a_window(desk):  # noqa: F811
    """One types and the other watches; then they change places. Each text arrives once, whoever sent it."""
    svc, app = desk.svc, desk.app.hwnd["main"]
    second = svc.gw.registry.add("second", window="allow")

    def field(token, lease):
        return svc.find(token, lease, control_type="Document")[0]["ref"]

    desk.act("type", ref=field(desk.token, desk.lease), text="one ")
    watcher = svc.acquire(second, f"window:{app}", watch=True)["lease_id"]
    ref = field(second, watcher)
    assert "one" in str(svc.read(second, watcher, ref))
    with pytest.raises(GatewayError) as e:
        svc.act(second, watcher, "type", ref=ref, text="no ")
    assert e.value.code == "not_your_turn"
    desk.act("type", ref=field(desk.token, desk.lease), text="two ")

    was, desk.lease = desk.lease, svc.acquire(desk.token, f"window:{app}", watch=True)["lease_id"]
    now = svc.acquire(second, f"window:{app}")["lease_id"]
    with pytest.raises(GatewayError) as e:
        svc.act(second, now, "click", x=w.window_rect(app).center()[0], y=w.window_rect(app).center()[1])
    assert e.value.code == "look_first"
    svc.act(second, now, "type", ref=field(second, now), text="three ")
    with pytest.raises(GatewayError, match="unknown ref"):  # those of an earlier turn are gone
        svc.act(desk.token, was, "type", ref="e1", text="no ")
    assert "three" in str(svc.read(desk.token, desk.lease, field(desk.token, desk.lease)))
    assert sorted(desk.app.text().split()) == ["one", "three", "two"] and "no" not in desk.app.text()
    svc.release(second, now)
