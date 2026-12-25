"""Live, on a desktop nobody is using: marks over a real window, drawn by the real process.

CI runs this file on every change. At a desk its windows come up for half a minute, and one test takes the mouse."""

import ctypes
import json
import shutil
import sys
import time

import pytest

pytestmark = [pytest.mark.desktop,
              pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")]

from bghelpers import Hands, Win32App, live_service  # noqa: E402
from test_desktop_focus import browser  # noqa: E402

from overshoulder import painter as pt  # noqa: E402
from overshoulder.driver import capture, overlay  # noqa: E402
from overshoulder.driver import windows as w  # noqa: E402
from overshoulder.gateway import policy  # noqa: E402
from overshoulder.gateway.errors import GatewayError  # noqa: E402

user32 = ctypes.WinDLL("user32")
ORDER = """<!doctype html><title>Overshoulder page</title><style>p { margin: 40px 0 }</style>
<p><input aria-label=Name> <button onclick="this.parentNode.remove()">Next</button>
<p><br><br><br>
<p><input aria-label=Card> <button>Pay now</button>"""
BLUE = (0x25, 0x63, 0xEB)


def until(what, timeout=5.0):
    end = time.time() + timeout
    while not (got := what()) and time.time() < end:
        time.sleep(0.02)
    assert got
    return got


def panes():
    """The windows with marks that can be seen now."""
    found, h = [], user32.GetTopWindow(None)
    while h:
        if w.class_name(h) == pt.CLASS and user32.IsWindowVisible(h):
            found.append(h)
        h = user32.GetWindow(h, 2)
    return found


class Shown:
    """An app in front, and an agent that has its window and may mark things in it."""

    def __init__(self, svc, app):
        """app: with its window uncovered."""
        self.svc, self.app, self.main = svc, app, app.hwnd["main"]
        self.token = svc.gw.registry.add("agent", window="allow")
        self.asked = []
        svc.gw.approver = policy.CallbackApprover(lambda request: self.asked.append(request["reason"]) or True)
        self.lease = svc.acquire(self.token, f"window:{self.main}")["lease_id"]
        until(lambda: w.window_at(*w.window_rect(self.main).center()) == self.main)

    def ref(self, **kw):
        return self.svc.find(self.token, self.lease, **kw)[0]["ref"]

    def mark(self, kind, name=None, **kw):
        if name:
            kw["ref"] = self.ref(name=name, control_type="Button")
        return self.svc.mark(self.token, self.lease, kind, **kw)


@pytest.fixture
def shown(tmp_path):
    svc = live_service(tmp_path)
    with Win32App("jumper") as app:
        app.order("front")
        s = Shown(svc, app)
        yield s
        svc.gw.leases.revoke("the test is over")
        until(lambda: not panes())


def test_a_mark_lies_right_over_its_window_and_moves_with_it(shown):
    out = shown.mark("box", "Later", text="Press this one")
    assert out["shown"] and out["marks"] == [out["id"]] and len(shown.asked) == 1
    pane, = panes()
    affinity = ctypes.c_uint()
    user32.GetWindowDisplayAffinity(pane, ctypes.byref(affinity))
    assert affinity.value == 0x11 and w.is_overlay(pane) and overlay.is_over(pane, shown.main)
    frame, before = w.frame_bounds(shown.main), w.window_rect(pane)
    user32.SetWindowPos(shown.main, 0, frame.left - 90, frame.top + 40, 0, 0, 0x1 | 0x4 | 0x10)
    moved = w.frame_bounds(shown.main)
    until(lambda: (r := w.window_rect(panes()[0]) if panes() else before)
          and (r.left - before.left, r.top - before.top) == (moved.left - frame.left, moved.top - frame.top))
    user32.ShowWindow(shown.main, 6)  # minimised
    until(lambda: not panes())
    marks = shown.svc.gw.marks
    assert "minimised" in marks.unseen(marks.of(shown.lease)[0])
    user32.ShowWindow(shown.main, 4)  # back, but not active
    until(panes)


def test_agents_neither_see_nor_reach_them(shown):
    shown.mark("spotlight", "Hang", text="Look")
    pane, = panes()
    assert pane not in [x["hwnd"] for x in shown.svc.windows(shown.token)]
    shot = capture.Image.open(shown.svc.screenshot(shown.token, shown.lease)["path"]).convert("RGB")
    assert BLUE not in {c for _, c in shot.getcolors(1 << 20)}
    x, y = w.window_rect(pane).center()
    assert w.window_at(x, y) == shown.main  # what a click there is for
    with pytest.raises(GatewayError, match="Overshoulder"):
        shown.svc.acquire(shown.token, f"window:{pane}")


def test_no_picture_of_the_screen_shows_them(shown):
    """Drawn in this process, since only the one that made a window can let pictures show it."""
    pt.register()
    pane = pt.Pane(shown.main)
    r = w.frame_bounds(shown.main)
    pane.give({"hwnd": shown.main, "size": [r.width, r.height], "scale": 1.0,
               "parts": [{"kind": "box", "rect": [20, 60, 200, 200], "place": 0}]})
    pane.follow()
    try:
        assert pane.at

        def in_a_picture():
            pane.follow()  # as the process that draws does all the time
            return BLUE in {c for _, c in capture.grab(r).convert("RGB").getcolors(1 << 20)}

        time.sleep(0.2)
        assert not in_a_picture()
        user32.SetWindowDisplayAffinity(pane.hwnd, 0)
        until(in_a_picture)  # which shows that it is there to be seen
    finally:
        pane.close()


def test_a_click_goes_through_to_the_window(shown):
    shown.mark("spotlight", ref=shown.ref(control_type="Document"))
    button = shown.svc.find(shown.token, shown.lease, name="Later", control_type="Button")[0]["rect"]
    x, y = (button[0] + button[2]) // 2, (button[1] + button[3]) // 2
    assert w.window_rect(panes()[0]).contains(x, y)
    with Hands() as mouse:
        mouse.do(click=[x, y])
    assert shown.app.wait_pressed() == ["Later"]


def test_one_goes_with_its_control_and_all_at_a_panic(shown):
    shown.mark("arrow", "Later", text="Here")
    shown.mark("text", x=w.frame_bounds(shown.main).left + 40, y=w.frame_bounds(shown.main).top + 200, text="And here")
    assert len(shown.svc.gw.marks.of(shown.lease)) == 2 and len(panes()) == 1
    began = time.monotonic()
    shown.svc.gw.panic()
    until(lambda: not panes())
    assert time.monotonic() - began < 1


def test_when_the_process_that_draws_dies_none_stays_and_they_come_back(shown):
    shown.mark("box", "Jump")
    pane, = panes()
    shown.svc.gw.marks._painter._process.kill()
    until(lambda: not user32.IsWindow(pane))
    until(lambda: panes(), 10)
    assert shown.svc.gw.checks.pid_of(panes()[0]) in shown.svc.gw.protected_pids


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg on PATH")
def test_a_recording_keeps_them_in_its_layer(shown):
    shown.svc.record_start(shown.token, shown.lease, fps=5)
    shown.mark("number", "New", number=1, text="First")
    time.sleep(1)
    out = shown.svc.record_stop(shown.token, shown.lease)
    items = json.loads((shown.svc.recordings_dir / out["recording"] / "annotations.json").read_text(encoding="utf-8"))
    kinds = [x["kind"] for x in items["items"]]
    assert kinds == ["badge", "text"] and items["items"][1]["text"] == "First"


def test_in_a_web_page_none_comes_near_the_button_that_pays(tmp_path):
    svc = live_service(tmp_path)
    with browser(tmp_path, ORDER) as page:
        shown = Shown(svc, page)
        until(lambda: svc.find(shown.token, shown.lease, name="Card"), 30)
        out = shown.mark("box", ref=shown.ref(name="Name"), text="Your name goes here")
        assert out["shown"] and panes(), out
        with pytest.raises(GatewayError, match="Pay now") as e:
            shown.mark("box", ref=shown.ref(name="Card"))
        assert e.value.code == "mark_refused"
        svc.act(shown.token, shown.lease, "invoke", ref=shown.ref(name="Next", control_type="Button"))
        until(lambda: not svc.gw.marks.of(shown.lease) or not panes())  # the field is gone
        svc.gw.leases.revoke("the test is over")
