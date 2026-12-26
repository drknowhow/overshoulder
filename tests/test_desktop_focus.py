"""Live, on a desktop nobody is using: the person writes a letter while an agent works in another app. Whatever that
app does, their keys must arrive in the letter, and only their own hands may take them out of it.

CI runs this file on every change. At a desk it takes the mouse and keyboard for about a minute."""

import contextlib
import ctypes
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

pytestmark = [pytest.mark.desktop,
              pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")]

from bghelpers import Hands, NetApp, Win32App, WpfApp, cursor, live_service  # noqa: E402

from overshoulder import approvals, phone  # noqa: E402
from overshoulder import settings as st  # noqa: E402
from overshoulder.driver import background as bg  # noqa: E402
from overshoulder.driver import input as inp  # noqa: E402
from overshoulder.driver import pen, uia, unseen  # noqa: E402
from overshoulder.driver import windows as w  # noqa: E402
from overshoulder.driver.acts import acts  # noqa: E402
from overshoulder.driver.windows import Rect  # noqa: E402
from overshoulder.gateway import core, policy  # noqa: E402
from overshoulder.gateway.errors import GatewayError  # noqa: E402

LETTER = "the quick brown fox jumps over the lazy dog and types on without looking up " * 3


def without_one(text, written):
    """text with one letter left out of it, where the two part."""
    i = len(os.path.commonprefix([text, written]))
    return text[:i] + text[i + 1:]


class Desk:
    """The letter in front, the agent's app beside it, the person's hands, and an agent."""

    def __init__(self, letter, app, hands, svc, token):
        self.letter, self.app, self.hands, self.svc, self.token = letter, app, hands, svc, token
        self.lease = svc.acquire(token, f"window:{app.hwnd['main']}")["lease_id"]
        self.back()

    def work_in(self, app):
        """Take another window for the agent."""
        self.svc.release(self.token, self.lease)
        self.lease = self.svc.acquire(self.token, f"window:{app.hwnd['main']}")["lease_id"]

    def ref(self, name):
        [ref] = [f["ref"] for f in self.svc.find(self.token, self.lease, name=name) if f["name"] == name]
        return ref

    def back(self):
        self.letter.order("front")
        self.until_front(self.letter)

    def until_front(self, app, timeout=5.0):
        end = time.time() + timeout
        while w.foreground() != app.hwnd["main"] and time.time() < end:
            time.sleep(0.005)
        assert self.front() == app.hwnd["main"], f"{w.title(w.foreground())!r} is in front"

    @staticmethod
    def front():
        return w.foreground()

    def act(self, action, name=None, **kw):
        if name:
            kw["ref"] = self.svc.find(self.token, self.lease, name=name, control_type="Button")[0]["ref"]
        return self.svc.act(self.token, self.lease, action, **kw)

    def borrow(self, action, **kw):
        """A step with the person's own mouse or keyboard, as if the agent had tried it without them and then looked."""
        self.svc.gw.leases.all()[0].meta["steps"] = [SimpleNamespace(looked=True, again=lambda step: True)]
        return self.act(action, method="input", **kw)

    def read(self, name):
        return self.svc.read(self.token, self.lease, self.ref(name)).get("value")

    def assert_all_arrived(self, text=LETTER, but_one=False):
        """but_one: except one key that Windows was delivering at the very moment the app came in front."""
        time.sleep(0.3)
        written, strays = self.letter.text(), [x for x in self.app.said if x.startswith("key ")]
        if but_one and written != text:
            text, strays = without_one(text, written), strays[1:]
        assert (written, strays) == (text, [])
        assert self.front() == self.letter.hwnd["main"]


@pytest.fixture
def desk(tmp_path):
    svc = live_service(tmp_path, settings_source=lambda: st.Settings(input_mode="borrow", borrow_idle_s=0.5))
    with Win32App("letter") as letter, Win32App("jumper") as app, Hands() as hands:
        d = Desk(letter, app, hands, svc, svc.gw.registry.add("agent", window="allow"))
        yield d
        svc.release(d.token, d.lease)


@pytest.mark.parametrize("button", ["Jump", "Hang", "New", "Later"])
def test_their_keys_do_not_go_to_an_app_that_jumps_in_front(desk, button):
    text = LETTER.replace(" ", "")  # a space that got there would press the button again
    desk.hands.start(type=text, gap=0.015)
    time.sleep(0.4)
    desk.act("invoke", button)
    desk.hands.done()
    assert desk.app.pressed == [button]
    desk.assert_all_arrived(text, but_one=True)


def test_text_for_a_field_of_a_net_app_arrives_there_while_they_type(desk, tmp_path):
    """The app needs no place in front for it. In 0.1.0 it took that place and kept it."""
    with NetApp(tmp_path) as net:
        desk.work_in(net)
        ref = desk.ref("Name")
        desk.hands.start(type=LETTER, gap=0.015)
        time.sleep(0.4)
        for _ in range(3):
            desk.act("type", ref=ref, text="fifty ")  # an "f" that goes to the form presses "Fails"
        desk.hands.done()
        [field] = [h for h in w._enum_children(net.hwnd["main"]) if ".edit." in w.class_name(h).lower()]
        assert (bg.text_in(field), net.pressed) == ("fifty " * 3, [])
        desk.assert_all_arrived()


PAGE = """<!doctype html><meta charset=utf-8><title>Overshoulder page</title>
<p><input aria-label=Subject> <input aria-label=Active>
<p><textarea aria-label=Message></textarea>
<p><input aria-label=City> <span hidden><button>Berlin</button></span>
<script>
const by = name => document.querySelector(`[aria-label=${name}]`), list = document.querySelector('span')
by('City').oninput = () => { list.hidden = false }
by('City').onblur = () => { list.hidden = true }
list.onclick = () => { by('City').value = 'Berlin' }
setInterval(() => { by('Active').value = document.hasFocus() }, 100)
</script>"""


@contextlib.contextmanager
def browser(folder, html=PAGE):
    """Edge, with a profile of its own, on a page: one that shows a list only while its window is active."""
    page = folder / "page.html"
    page.write_text(html, encoding="utf-8")
    edge = subprocess.Popen([os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
                             f"--user-data-dir={folder / 'profile'}", "--no-first-run", "--disable-sync",
                             "--window-position=500,150", "--window-size=700,500", f"--app={page.as_uri()}"])
    try:
        end, main = time.time() + 60, 0
        while not main:
            assert time.time() < end, [x.title for x in w.top_windows()]
            time.sleep(0.2)
            main = next((x.hwnd for x in w.top_windows() if "Overshoulder page" in x.title), 0)
        yield SimpleNamespace(hwnd={"main": main})
    finally:
        edge.kill()


def test_an_agent_fills_in_a_web_page_while_they_type(desk, tmp_path, monkeypatch):
    """A browser takes keys only for a window that is active. In 0.1.1 that took the person's own keyboard."""
    monkeypatch.setattr(desk.svc.gw, "approver", policy.CallbackApprover(lambda req: True))  # Enter may send a form
    with browser(tmp_path) as page:
        desk.work_in(page)
        end = time.time() + 30
        while not desk.svc.find(desk.token, desk.lease, name="City") and time.time() < end:
            time.sleep(0.2)
        desk.back()
        desk.hands.start(type=LETTER * 2, gap=0.015)
        desk.act("type", ref=desk.ref("Subject"), text="Hello")
        desk.act("type", ref=desk.ref("Message"), text="one\ntwo")
        desk.act("type", ref=desk.ref("City"), text="Ber")
        desk.act("click", "Berlin")
        desk.hands.done()
        page_says = [desk.read(name) for name in ("Subject", "Message", "City", "Active")]
        assert page_says == ["Hello", "one\ntwo", "Berlin", "true"]
        desk.hands.start(keys=["ctrl"], hold=2.0)
        time.sleep(0.3)
        desk.act("type", ref=desk.ref("Subject"), text=" again")
        desk.hands.done()
        assert desk.read("Subject") == "Hello again"
        desk.assert_all_arrived(LETTER * 2)
        assert bg.set_foreground(page.hwnd["main"])
        subject, message = (desk.svc.refs(desk.lease).cache.get(desk.ref(name)) for name in ("Subject", "Message"))
        uia.focus(subject)
        time.sleep(0.3)
        assert uia.has_focus(subject) and not uia.focus_elsewhere(subject) and uia.focus_elsewhere(message)
        desk.act("type", ref=desk.ref("Message"), text=" three")
        assert (desk.read("Subject"), desk.read("Message")) == ("Hello again", "one\ntwo three")
        desk.back()
        desk.work_in(desk.app)
        end = time.time() + 5
        while bg._gui(page.hwnd["main"]).hwndActive and time.time() < end:
            time.sleep(0.05)
        assert not bg._gui(page.hwnd["main"]).hwndActive  # the page is no longer told that somebody works in it


def test_their_window_stays_in_front_when_an_agent_leaves_a_browser(desk, tmp_path):
    """They only read just then. Windows let the browser in front for good, and what they typed next went there."""
    with browser(tmp_path) as page:
        top = page.hwnd["main"]
        for _ in range(4):
            desk.work_in(page)
            end = time.time() + 30
            while not desk.svc.find(desk.token, desk.lease, name="City") and time.time() < end:
                time.sleep(0.2)
            desk.back()
            desk.act("type", ref=desk.ref("Message"), text="x")
            time.sleep(bg.GUARD_S + 0.3)  # nothing looks after their window any more
            assert bg._gui(top).hwndActive == top and desk.front() == desk.letter.hwnd["main"]
            desk.work_in(desk.app)
            time.sleep(0.5)
            assert desk.front() == desk.letter.hwnd["main"] and not bg._gui(top).hwndActive
        desk.hands.start(type="and on", gap=0.015)
        desk.hands.done()
        desk.assert_all_arrived("and on")


def test_three_agents_type_at_once_while_they_type(desk, tmp_path):
    """Each in a window of its own, and every letter in the window it is for."""
    svc, written = desk.svc, {}
    client = svc.gw.registry.authenticate(desk.token)

    def agent(app, field, word):
        lease = svc.acquire(desk.token, f"window:{app.hwnd['main']}",
                            request=svc.gw.leases.request(client, None, start=True))["lease_id"]
        end, found = time.time() + 30, []
        while not found and time.time() < end:
            found = svc.find(desk.token, lease, **field)
            time.sleep(0.1)

        def work():
            for n in range(8):
                with svc.gw.turn:
                    svc.act(desk.token, lease, "type", ref=found[0]["ref"], text=f"{word}{n} ")
            written[word] = svc.read(desk.token, lease, found[0]["ref"]).get("value", "").strip()

        return lease, threading.Thread(target=work, name=word)

    svc.release(desk.token, desk.lease)
    with NetApp(tmp_path) as net, browser(tmp_path) as page:
        agents = [agent(net, {"name": "Name"}, "net"), agent(page, {"name": "Subject"}, "web"),
                  agent(desk.app, {"control_type": "Document"}, "plain")]
        assert [a["place"] for a in svc.gw.status()["agents"]] == [0, 1, 2]
        desk.back()
        desk.hands.start(type=LETTER * 3, gap=0.015)
        for _, t in agents:
            t.start()
        for _, t in agents:
            t.join(60)
        desk.hands.done()
        assert written == {word: " ".join(f"{word}{n}" for n in range(8)) for word in ("net", "web", "plain")}
        desk.assert_all_arrived(LETTER * 3)
        for lease, _ in agents:
            svc.release(desk.token, lease)
    desk.lease = svc.acquire(desk.token, f"window:{desk.app.hwnd['main']}")["lease_id"]


@contextlib.contextmanager
def canvas_app():
    with Win32App("canvas") as app:
        time.sleep(1.5)  # a window that has just opened can miss a stroke
        yield app


def strokes_in(app, count):
    """What the pen did in the canvas app, each kind once: ["down", "move", "up"] is a whole stroke. count: how many
    strokes it waits for."""
    time.sleep(0.2)
    end = time.time() + 5
    while True:
        kinds = [x.split()[1] for x in app.said if x.startswith("pen ")]
        if len([k for k in kinds if k in ("up", "canceled")]) >= count or time.time() > end:
            return [k for i, k in enumerate(kinds) if kinds[i - 1:i] != [k]]
        time.sleep(0.02)


def test_an_agent_draws_with_its_own_pen_while_they_type(desk):
    """A canvas such as Paint's takes no mouse messages. A pen press brings its window in front, as a click does."""
    with canvas_app() as app:
        desk.work_in(app)
        desk.back()
        r, at = w.window_rect(app.hwnd["canvas"]), cursor()
        desk.hands.start(type=LETTER, gap=0.015)
        time.sleep(0.4)
        line = desk.act("drag", x=r.left + 30, y=r.top + 30, to_x=r.left + 130, to_y=r.top + 90, method="background")
        dot = desk.act("click", x=r.left + 200, y=r.top + 60)
        desk.hands.done()
        assert [x["result"]["method"] for x in (line, dot)] == ["pen_drag", "pen_tap"]
        assert (strokes_in(app, 2), "mouse" in app.said) == (["down", "move", "up", "down", "up"], False)
        assert line["result"]["background"] and line["verify"]["changed"] and dot["verify"]["changed"], (line, dot)
        assert f"pen down {r.left + 30} {r.top + 30}" in app.said and f"pen up {r.left + 130} {r.top + 90}" in app.said
        assert cursor() == at
        desk.assert_all_arrived()
        assert not bg.user32.GetWindowLongW(app.hwnd["main"], bg.GWL_EXSTYLE) & bg.WS_EX_NOACTIVATE


@contextlib.contextmanager
def covered(desk, app):
    """The letter lies over the whole of an app's window, and is as large as that. Yields the canvas's place."""
    letter, at = desk.letter.hwnd["main"], w.window_rect(desk.letter.hwnd["main"])
    r = w.window_rect(app.hwnd["main"])
    desk.back()
    bg.user32.SetWindowPos(letter, None, r.left - 20, r.top - 20, r.width + 40, r.height + 40, 0x10)  # and on top
    bg.user32.SetWindowPos(desk.letter.hwnd["edit"], None, 0, 0, r.width + 20, r.height, 0x14)
    try:
        yield w.window_rect(app.hwnd.get("canvas", app.hwnd["main"]))
    finally:
        bg.user32.SetWindowPos(letter, None, at.left, at.top, at.width, at.height, 0x14)


class Seen:
    """What changes on the screen in a place, for as long as this is open: the most by which a colour does."""

    def __init__(self, r):
        self.area, self.most, self.over = {"left": r.left, "top": r.top, "width": r.width, "height": r.height}, 0, False

    def __enter__(self):
        ready = threading.Event()
        self.thread = threading.Thread(target=self.look, args=(ready,))
        self.thread.start()
        ready.wait(5)
        return self

    def __exit__(self, *exc):
        self.over = True
        self.thread.join()

    def look(self, ready):
        import mss
        with mss.MSS() as screen:
            first = bytes(screen.grab(self.area).raw)
            ready.set()
            while not self.over:
                if (now := bytes(screen.grab(self.area).raw)) != first:
                    self.most = max(self.most, *(abs(a - b) for a, b in zip(now[::13], first[::13], strict=True)))


def as_it_was(app, style):
    top = app.hwnd["main"]
    return w.user32.GetWindowLongW(top, w.GWL_EXSTYLE) == style and not w.unseen(top) and not unseen.WINDOWS._open


def test_the_pen_draws_in_a_window_that_they_have_covered(desk):
    with canvas_app() as app:
        desk.work_in(app)
        style = w.user32.GetWindowLongW(app.hwnd["main"], w.GWL_EXSTYLE)
        with covered(desk, app) as r:
            below = Rect(r.left + 10, r.top + 110, r.right - 10, r.bottom - 10)  # none of the letter's text is there
            assert w.window_at(r.left + 30, r.top + 30) == desk.letter.hwnd["main"]
            desk.hands.start(type=LETTER, gap=0.015)
            time.sleep(0.4)
            with Seen(below) as seen:
                line = desk.act("drag", x=r.left + 30, y=r.top + 130, to_x=r.left + 130, to_y=r.top + 190,
                                method="background")
                dot = desk.act("double_click", x=r.left + 200, y=r.top + 160, method="background")
            desk.hands.done()
            assert [x["result"]["method"] for x in (line, dot)] == ["pen_drag", "pen_tap"]
            assert strokes_in(app, 3) == ["down", "move", "up", "down", "up", "down", "up"]
            assert line["verify"]["changed"] and seen.most <= 1
            assert w.window_at(r.left + 30, r.top + 30) == desk.letter.hwnd["main"] and as_it_was(app, style)
            desk.assert_all_arrived()


def test_their_clicks_go_to_their_own_window_while_the_pen_draws_under_it(desk):
    """For the press the agent's window is on top. A click then waits until theirs is again."""
    clicks, noticed = 0, []
    end = acts.watch(lambda hwnd, scrolled: noticed.append(hwnd))
    with canvas_app() as app:
        desk.work_in(app)
        with covered(desk, app) as r:
            stop = threading.Event()

            def click():
                nonlocal clicks
                while not stop.is_set():
                    desk.hands.do(click=[r.left + 150, r.top + 160])
                    clicks += 1

            t = threading.Thread(target=click)
            t.start()
            for n in range(8):
                pen.drag(app.hwnd["main"], r.left + 30, r.top + 100 + 10 * n, r.left + 130, r.top + 100 + 10 * n)
            stop.set()
            t.join()
            time.sleep(0.5)
            assert strokes_in(app, 8) == ["down", "move", "up"] * 8 and "mouse" not in app.said
            assert desk.letter.said.count("click") == clicks > 8
            assert set(noticed) == {desk.letter.hwnd["main"]}  # none was taken for a step into the agent's window
            assert cursor() == (r.left + 150, r.top + 160)
    end()


def minimize(desk, app):
    """As the person does, who then goes on in their letter."""
    bg.user32.PostMessageW(app.hwnd["main"], 0x112, 0xF020, 0)  # WM_SYSCOMMAND, SC_MINIMIZE
    until(lambda: bg.user32.IsIconic(app.hwnd["main"]))
    desk.back()


def until(what, timeout=5.0):
    end = time.time() + timeout
    while not what() and time.time() < end:
        time.sleep(0.02)
    assert what()


@pytest.mark.parametrize("maximized", [False, True])
def test_an_agent_works_in_a_window_that_they_have_minimized(desk, maximized):
    with canvas_app() as app:
        top = app.hwnd["main"]
        desk.work_in(app)
        beside_the_letter = w.window_rect(app.hwnd["canvas"])
        if maximized:
            bg.user32.ShowWindow(top, 3)
            time.sleep(0.5)
        r, style = w.window_rect(app.hwnd["canvas"]), w.user32.GetWindowLongW(top, w.GWL_EXSTYLE)
        minimize(desk, app)
        with Seen(beside_the_letter) as seen:
            time.sleep(0.3)
            desk.hands.start(type=LETTER, gap=0.015)
            time.sleep(0.4)
            looked = desk.svc.observe(desk.token, desk.lease)
            assert not bg.user32.IsIconic(top) and w.window_rect(app.hwnd["canvas"]) == r, looked
            for n in range(3):
                y = r.top + 30 + 40 * n
                line = desk.act("drag", x=r.left + 30, y=y, to_x=r.left + 130, to_y=y + 30, method="background")
                assert line["verify"]["changed"], (n, app.said[-4:], line)
            assert w.window_at(r.left + 200, r.top + 160) != top  # their mouse goes through it
            desk.hands.done()
            desk.svc.release(desk.token, desk.lease)
            until(lambda: bg.user32.IsIconic(top) and as_it_was(app, style))
            time.sleep(0.5)
        assert strokes_in(app, 3) == ["down", "move", "up"] * 3 and seen.most <= 1
        desk.assert_all_arrived()
        bg.user32.ShowWindow(top, 9)  # they open it again, as they left it
        until(lambda: w.foreground() == top)
        assert bool(bg.user32.IsZoomed(top)) == maximized
        desk.back()
        desk.lease = desk.svc.acquire(desk.token, f"window:{desk.app.hwnd['main']}")["lease_id"]


def test_an_agent_fills_in_a_web_page_that_they_have_covered(desk, tmp_path, monkeypatch):
    """A browser that is wholly covered takes itself for hidden too. In 0.2.2 it came in front for a moment for each
    text, and in some rounds took none."""
    monkeypatch.setattr(desk.svc.gw, "approver", policy.CallbackApprover(lambda req: True))
    with browser(tmp_path) as page:
        top = page.hwnd["main"]
        desk.work_in(page)
        until(lambda: desk.svc.find(desk.token, desk.lease, name="City"), 30)
        style = w.user32.GetWindowLongW(top, w.GWL_EXSTYLE)
        with covered(desk, page) as r:
            time.sleep(1.0)
            with Seen(Rect(r.left + 10, r.top + 200, r.right - 10, r.bottom - 10)) as seen:
                time.sleep(0.2)
                desk.svc.observe(desk.token, desk.lease)
                assert w.unseen(top) == w.BEHIND
                desk.hands.start(type=LETTER * 2, gap=0.015)
                desk.act("type", ref=desk.ref("Subject"), text="Hello")
                desk.act("type", ref=desk.ref("Message"), text="one\ntwo")
                desk.act("type", ref=desk.ref("Subject"), text=" again")
                desk.hands.done()
                assert [desk.read(name) for name in ("Subject", "Message")] == ["Hello again", "one\ntwo"]
                assert w.unseen(top) == w.BEHIND and seen.most <= 1
            desk.assert_all_arrived(LETTER * 2)
        until(lambda: as_it_was(page, style), 1.0)  # their letter has gone back beside it
        assert w.window_at(r.left + 300, r.top + 300) == top and desk.front() == desk.letter.hwnd["main"]
        with covered(desk, page):
            desk.svc.observe(desk.token, desk.lease)
            assert w.unseen(top) == w.BEHIND
            desk.svc.release(desk.token, desk.lease)
            until(lambda: as_it_was(page, style))
            assert w.window_at(r.left + 300, r.top + 300) == desk.letter.hwnd["main"]
    desk.lease = desk.svc.acquire(desk.token, f"window:{desk.app.hwnd['main']}")["lease_id"]


@pytest.mark.parametrize("ends", ["the agent is done", "they open it"])
def test_a_dialog_that_opens_out_of_sight_does_not_stay_on_top_of_all(desk, ends):
    """Windows puts it there with its window."""
    top = desk.app.hwnd["main"]
    minimize(desk, desk.app)
    desk.svc.observe(desk.token, desk.lease)
    desk.act("invoke", "Ask")
    until(lambda: w.owned_windows(top))
    [(dialog, r)] = w.owned_windows(top)
    until(lambda: w.unseen(dialog) == w.ALONG)

    def is_on_top(h):
        return bool(w.user32.GetWindowLongW(h, w.GWL_EXSTYLE) & w.WS_EX_TOPMOST)

    assert is_on_top(top) and is_on_top(dialog) and desk.front() == desk.letter.hwnd["main"]
    if ends == "they open it":
        time.sleep(bg.GUARD_S + 0.2)
        at = w.window_rect(desk.letter.hwnd["edit"])
        desk.hands.do(click=[at.left + 100, at.top + 60])
        desk.letter.order(f"open {top}")
    else:
        desk.svc.release(desk.token, desk.lease)
        until(lambda: bg.user32.IsIconic(top) and not w.unseen(top))
        bg.user32.ShowWindow(top, 9)
    until(lambda: not w.unseen(top) and not w.unseen(dialog) and bg.user32.IsWindowVisible(dialog))
    assert not is_on_top(top) and not is_on_top(dialog) and w.window_at(*r.center()) == dialog
    assert not w.user32.GetWindowLongW(dialog, w.GWL_EXSTYLE) & unseen.LAYERED
    desk.back()
    assert not is_on_top(dialog)
    if ends != "they open it":
        desk.lease = desk.svc.acquire(desk.token, f"window:{top}")["lease_id"]


def test_a_minimized_window_that_is_open_catches_nothing_that_is_for_the_ones_under_it(desk):
    """It lies on top, out of sight: over the person's window, and over the one that another agent draws in."""
    with canvas_app() as app, canvas_app() as other:
        minimize(desk, other)
        assert unseen.WINDOWS.open(other.hwnd["main"])
        try:
            desk.work_in(app)
            desk.back()
            r, at = w.window_rect(app.hwnd["canvas"]), w.window_rect(desk.letter.hwnd["edit"])
            bg.user32.SetWindowPos(other.hwnd["main"], None, r.left - 30, r.top - 40, 0, 0, 0x15)
            assert w.user32.GetWindowLongW(other.hwnd["main"], w.GWL_EXSTYLE) & w.WS_EX_TOPMOST
            desk.act("drag", x=r.left + 30, y=r.top + 30, to_x=r.left + 130, to_y=r.top + 90, method="background")
            assert strokes_in(app, 1) == ["down", "move", "up"]
            bg.user32.SetWindowPos(other.hwnd["main"], None, at.left - 30, at.top - 60, 0, 0, 0x15)
            desk.hands.do(click=[at.left + 100, at.top + 60])
            time.sleep(0.3)
            assert other.said == [] and desk.front() == desk.letter.hwnd["main"]
        finally:
            unseen.WINDOWS.close(other.hwnd["main"])
        until(lambda: bg.user32.IsIconic(other.hwnd["main"]))


def test_an_agent_fills_in_a_web_page_that_they_have_minimized(desk, tmp_path, monkeypatch):
    """A browser that something covers takes itself for hidden, and no longer says what its fields hold."""
    monkeypatch.setattr(desk.svc.gw, "approver", policy.CallbackApprover(lambda req: True))
    with browser(tmp_path) as page:
        top = page.hwnd["main"]
        desk.work_in(page)
        until(lambda: desk.svc.find(desk.token, desk.lease, name="City"), 30)
        bg.user32.PostMessageW(top, 0x112, 0xF020, 0)
        until(lambda: bg.user32.IsIconic(top))
        desk.back()
        desk.svc.observe(desk.token, desk.lease)
        assert w.unseen(top) == w.OPEN
        desk.hands.start(type=LETTER * 2, gap=0.015)
        desk.act("type", ref=desk.ref("Subject"), text="Hello")
        desk.act("type", ref=desk.ref("Message"), text="one\ntwo")
        desk.act("type", ref=desk.ref("City"), text="Ber")
        desk.act("click", "Berlin")
        desk.act("type", ref=desk.ref("Subject"), text=" again")
        desk.hands.done()
        page_says = [desk.read(name) for name in ("Subject", "Message", "City")]
        assert page_says == ["Hello again", "one\ntwo", "Berlin"] and w.unseen(top) == w.OPEN
        desk.assert_all_arrived(LETTER * 2)
        desk.svc.release(desk.token, desk.lease)
        until(lambda: bg.user32.IsIconic(top) and not w.unseen(top))
    desk.lease = desk.svc.acquire(desk.token, f"window:{desk.app.hwnd['main']}")["lease_id"]


def test_it_shows_as_soon_as_they_open_it(desk):
    with canvas_app() as app:
        top = app.hwnd["main"]
        desk.work_in(app)
        r = w.window_rect(app.hwnd["canvas"])
        style = w.user32.GetWindowLongW(top, w.GWL_EXSTYLE)
        minimize(desk, app)
        desk.svc.observe(desk.token, desk.lease)
        assert w.unseen(top) == w.OPEN
        time.sleep(bg.GUARD_S + 0.2)  # until then the guard takes it for an app that came in front by itself
        at = w.window_rect(desk.letter.hwnd["edit"])
        desk.hands.do(click=[at.left + 100, at.top + 60])
        desk.letter.order(f"open {top}")
        until(lambda: as_it_was(app, style))
        assert desk.front() == top
        assert w.window_at(r.left + 30, r.top + 30) == top
        desk.svc.release(desk.token, desk.lease)
        time.sleep(0.5)
        assert not bg.user32.IsIconic(top)  # it is theirs now
        desk.back()
        desk.lease = desk.svc.acquire(desk.token, f"window:{desk.app.hwnd['main']}")["lease_id"]


def test_a_click_with_ctrl_is_still_one_when_it_had_to_wait(desk):
    """They let go of Ctrl right after it, while the click still waits. In a list it would else undo a selection."""
    clicks = 0
    with canvas_app() as app:
        desk.work_in(app)
        with covered(desk, app) as r:
            stop = threading.Event()

            def click():
                nonlocal clicks
                while not stop.is_set():
                    desk.hands.do(click=[r.left + 150, r.top + 160], **{"with": "ctrl"})
                    clicks += 1

            t = threading.Thread(target=click)
            t.start()
            for n in range(8):
                pen.drag(app.hwnd["main"], r.left + 30, r.top + 100 + 10 * n, r.left + 130, r.top + 100 + 10 * n)
            stop.set()
            t.join()
            time.sleep(0.5)
            assert [x for x in desk.letter.said if "click" in x] == ["ctrl click"] * clicks and clicks > 8
            assert strokes_in(app, 8) == ["down", "move", "up"] * 8
            assert not bg.user32.GetAsyncKeyState(0x11) & 0x8000


def test_an_app_that_a_press_keeps_busy_keeps_neither_their_clicks_nor_the_agents(desk):
    with canvas_app() as app:
        top = app.hwnd["main"]
        style = w.user32.GetWindowLongW(top, w.GWL_EXSTYLE)
        with covered(desk, app) as r:
            at, began = (r.left + 150, r.top + 160), time.time()

            def down():
                app.busy(4)
                desk.hands.start(click=at)

            unseen.press(top, r.left + 30, r.top + 130, down)
            assert time.time() - began < 2.5
            desk.hands.done()
            until(lambda: "click" in desk.letter.said, timeout=0.5)
            assert unseen.CHANGES.wait(top) and w.window_at(*at) == desk.letter.hwnd["main"]
            until(lambda: not unseen.CHANGES.wait(top), timeout=8)
            assert as_it_was(app, style) and w.window_at(*at) == desk.letter.hwnd["main"]
            pen.tap(top, r.left + 30, r.top + 130)
            assert strokes_in(app, 1) == ["down", "up"] and "mouse" not in app.said


def test_it_stays_out_of_sight_when_they_minimize_the_window_that_they_work_in(desk):
    """Windows then brings the next window in front that is not minimized, however far down it is."""
    with canvas_app() as app:
        top, letter = app.hwnd["main"], desk.letter.hwnd["main"]
        desk.work_in(app)
        minimize(desk, app)
        desk.svc.observe(desk.token, desk.lease)
        time.sleep(bg.GUARD_S + 0.2)  # until then the guard puts theirs in front
        others = [x.hwnd for x in w.top_windows() if x.hwnd not in (top, letter) and x.class_name != "Progman"]
        for h in others:
            bg.user32.ShowWindow(h, 7)  # SW_SHOWMINNOACTIVE
        at = w.window_rect(desk.letter.hwnd["edit"])
        try:
            desk.hands.do(click=[at.left + 100, at.top + 60])
            bg.user32.PostMessageW(letter, 0x112, 0xF020, 0)  # WM_SYSCOMMAND, SC_MINIMIZE
            until(lambda: bg.user32.IsIconic(letter))
            fronts = set()
            for _ in range(20):
                fronts.add(w.foreground())
                time.sleep(0.05)
            assert top not in fronts and w.unseen(top) == w.OPEN
        finally:
            for h in (*others, letter):
                bg.user32.ShowWindow(h, 4)  # SW_SHOWNOACTIVATE
            desk.back()
        desk.svc.release(desk.token, desk.lease)
        until(lambda: bg.user32.IsIconic(top))
        desk.lease = desk.svc.acquire(desk.token, f"window:{desk.app.hwnd['main']}")["lease_id"]


GATEWAY_THAT_ENDS = """
import os, sys
from overshoulder.driver import unseen
hwnd, x, y = map(int, sys.argv[2:])
if sys.argv[1] == "open":
    assert unseen.WINDOWS.open(hwnd)
    os._exit(0)
with unseen.stays_behind(hwnd):
    unseen.press(hwnd, x, y, lambda: os._exit(0))
"""


@pytest.mark.parametrize("ends", ["open", "lifted"])
def test_the_watchdog_puts_a_window_back_that_a_gateway_left_unseen(desk, ends):
    with canvas_app() as app:
        top = app.hwnd["main"]
        r = w.window_rect(app.hwnd["canvas"])
        style = w.user32.GetWindowLongW(top, w.GWL_EXSTYLE)
        if ends == "open":
            minimize(desk, app)
        with covered(desk, app) if ends == "lifted" else contextlib.nullcontext():
            subprocess.run([sys.executable, "-c", GATEWAY_THAT_ENDS, ends, str(top), str(r.left + 30),
                            str(r.top + 30)], check=True, timeout=30)
            assert w.unseen(top) == (w.OPEN if ends == "open" else w.LIFTED)
            assert unseen.put_back() == 1
            assert as_it_was(app, style) and bool(bg.user32.IsIconic(top)) == (ends == "open")
            if ends == "lifted":
                assert w.window_at(r.left + 30, r.top + 30) == desk.letter.hwnd["main"]
        assert desk.front() == desk.letter.hwnd["main"]


def test_a_stroke_that_is_stopped_is_canceled_in_the_app(desk):
    asked = []

    def stop():
        asked.append(1)
        if len(asked) > 5:
            raise GatewayError("stopped")

    with canvas_app() as app:
        r = w.window_rect(app.hwnd["canvas"])
        with pytest.raises(GatewayError, match="stopped"):
            pen.drag(app.hwnd["main"], r.left + 30, r.top + 30, r.left + 130, r.top + 90, abort=stop)
        assert strokes_in(app, 1) == ["down", "move", "canceled"]


def test_the_agents_pen_is_not_taken_for_the_person(desk):
    with canvas_app() as app:
        r = w.window_rect(app.hwnd["canvas"])
        time.sleep(1.0)
        idle = inp.person_idle_s()
        pen.drag(app.hwnd["main"], r.left + 30, r.top + 30, r.left + 130, r.top + 90)
        assert idle >= 1.0 and inp.person_idle_s() > idle


def test_an_agent_fills_in_a_wpf_window_while_they_type(desk, tmp_path):
    with WpfApp(tmp_path, "on desk") as app:
        desk.work_in(app)
        desk.back()
        desk.hands.start(type=LETTER, gap=0.015)
        for name, text in (("Title", "one"), ("Notes", "two"), ("Title", " more")):
            desk.act("type", ref=desk.ref(name), text=text)
        desk.act("click", "Bold")
        desk.hands.done()
        assert app.wait_pressed() == ["Bold"] and {"Title: one more", "Notes: two"} <= set(app.said)
        desk.assert_all_arrived()


@pytest.mark.parametrize("theirs", ["used before", "held"])
def test_their_keys_are_no_part_of_an_agents_shortcut(desk, theirs):
    """Ctrl and Home go to the start of the text. With their Shift they would mark it all, for the next text to replace.
    Without the Ctrl they go to the start of the line, as in 0.1.0 when the person had used theirs before."""
    edit = ctypes.wintypes.HWND(desk.app.hwnd["edit"])
    ctypes.windll.user32.SendMessageW(edit, 0x0C, 0, "one\r\ntwo")  # WM_SETTEXT
    ctypes.windll.user32.SendMessageW(edit, 0xB1, 8, 8)  # EM_SETSEL: to its end
    if theirs == "held":
        desk.hands.start(keys=["shift"], hold=2.0)
        time.sleep(0.5)
    else:
        desk.hands.do(keys=["ctrl", "end"], hold=0.05)
    desk.act("hotkey", combo="ctrl+home")
    if theirs == "held":
        desk.hands.done()
    desk.act("type", text="now ")
    assert desk.app.text() == "now one\r\ntwo"
    assert desk.front() == desk.letter.hwnd["main"]


@pytest.mark.parametrize("held", ["ctrl", "shift"])
def test_a_click_of_an_agent_is_none_with_the_key_they_hold(desk, tmp_path, held):
    """Such a click opens another window in a browser, or marks more of a list."""
    with NetApp(tmp_path, "keys") as net:
        desk.work_in(net)
        x, y = w.window_rect(net.hwnd["done"]).center()
        for n, target in enumerate(({"x": x, "y": y}, {"ref": desk.ref("Done")}), 1):
            desk.hands.start(keys=[held], hold=2.0)
            time.sleep(0.5)
            desk.act("click", **target)
            desk.hands.done()
            assert net.wait_pressed(n) == ["Done"] * n


def test_a_radio_button_is_pressed_once_after_a_click_of_theirs(desk, tmp_path):
    """It presses itself when it gets the focus, unless the mouse button is down, and theirs has just gone up."""
    with NetApp(tmp_path) as net:
        desk.work_in(net)
        x, y = w.window_rect(desk.letter.hwnd["edit"]).center()
        for n, name in enumerate(("Choice", "Plain choice"), 1):
            desk.hands.do(click=[x, y])
            desk.act("invoke", ref=desk.ref(name))
            assert net.wait_pressed(n) == ["Choice", "Plain choice"][:n]


def test_an_agents_shortcut_takes_no_keys_from_them_in_another_window_of_its_app(desk):
    """Both windows have one key state, so what the person types would become shortcuts too."""
    desk.act("invoke", "New")
    other = next(x.hwnd for x in w.top_windows() if x.title == "Overshoulder jumper test 2")
    desk.hands.do(click=[*w.window_rect(other).center()])
    assert desk.front() == other
    desk.hands.start(type=LETTER, gap=0.015)
    for _ in range(8):
        time.sleep(0.2)
        with contextlib.suppress(bg.BackgroundUnsupported):
            bg.post_hotkey(desk.app.hwnd["edit"], "ctrl+home")
    desk.hands.done()
    time.sleep(0.3)
    [desk.app.hwnd["edit"]] = w._enum_children(other)
    assert desk.app.text() == LETTER


@pytest.mark.parametrize("first", ["focus", "click"])
def test_the_next_text_goes_to_the_control_that_had_the_focus_in_an_app_that_came_in_front(desk, tmp_path, first):
    """It comes there with the focus, and has none any more when their window is back. The first field of the form gets
    it before the one that was clicked."""
    with NetApp(tmp_path, "on desk") as net:
        desk.back()
        desk.work_in(net)
        for name, letters in (("Fruits", "af"), ("Name", "ff")):
            desk.act(first, ref=desk.ref(name))
            for letter in letters:
                desk.act("type", text=letter)
        [field] = [h for h in w._enum_children(net.hwnd["main"]) if ".edit." in w.class_name(h).lower()]
        assert (bg.text_in(field), net.pressed, net.said[-1]) == ("ff", [], "chose fig")
        time.sleep(0.3)
        assert desk.front() == desk.letter.hwnd["main"]


def test_no_key_answers_a_question(desk):
    """It opens while they type, and "y", Enter and the space bar are among what they type. A click on it that is
    not on a button changes nothing about that."""
    stop, got = threading.Event(), []
    req = {"client": "agent", "reason": "click on 'Delete'"}
    q = phone.Question("id", req["reason"], "", time.time() + 30, req)
    text = "yes yes\nno\n" * 20
    desk.hands.start(type=text, gap=0.015)
    time.sleep(0.4)
    asked = threading.Thread(target=lambda: got.append(approvals.DesktopBox().ask(q, stop)))
    asked.start()
    time.sleep(0.6)
    box = next(x.hwnd for x in w.top_windows() if x.title == approvals.BOX_TITLE)
    with Hands() as mouse:
        r = w.window_rect(box)
        mouse.do(click=[r.left + 40, r.top + 60])
    desk.hands.done()
    stop.set()
    asked.join(5)
    assert got == [None]
    desk.assert_all_arrived(text.replace("\n", "\r\n"))


def test_a_click_answers_it_and_takes_no_keyboard(desk):
    from overshoulder import askbox
    box, got = askbox._Box("Overshoulder test question", "agent asks to:\n\n    click on 'Delete'", None), []
    asked = threading.Thread(target=lambda: got.append(box.run(threading.Event(), time.time() + 30)))
    asked.start()
    time.sleep(0.5)
    desk.hands.start(type=LETTER, gap=0.015)

    def middle_of_yes():
        r, p = box.buttons[askbox.YES], ctypes.wintypes.POINT()
        ctypes.windll.user32.ClientToScreen(ctypes.wintypes.HWND(box.hwnd), ctypes.byref(p))
        return [p.x + (r.left + r.right) // 2, p.y + (r.top + r.bottom) // 2]

    with Hands() as mouse:
        before = w.window_rect(box.hwnd)
        x, y = before.left + 150, before.top + 15  # its title bar
        mouse.do(drag=[x, y, x + 60, y + 90])
        after = w.window_rect(box.hwnd)
        assert (after.left - before.left, after.top - before.top) == (60, 90)
        mouse.do(click=middle_of_yes())  # too soon after it moved
        time.sleep(askbox.WAKE_S + 0.2)
        inp.click(*middle_of_yes())  # by an agent, if the gateway ever let one
        time.sleep(0.3)
        assert not got
        mouse.do(click=middle_of_yes())
    asked.join(5)
    assert got == [(True, True)]  # clicked, and by a program: that is what these hands are
    desk.hands.done()
    desk.assert_all_arrived()


def test_a_window_they_go_to_themselves_stays_in_front(desk):
    for go in (lambda x, y: desk.hands.do(click=[x + 200, y + 200]),  # into it
               lambda x, y: desk.hands.do(keys=["alt", "tab"], hold=0.3),
               lambda x, y: desk.hands.do(keys=["alt", "tab"], hold=3.0)):  # they take their time to choose
        desk.act("invoke", "Later")
        r = w.window_rect(desk.app.hwnd["main"])
        go(r.left, r.top)
        desk.until_front(desk.app)
        time.sleep(1.5)
        assert desk.front() == desk.app.hwnd["main"]
        desk.back()
        time.sleep(2.5)


def test_they_can_step_into_the_agents_window(desk, monkeypatch):
    """A click or a key there stops the agent, and it has to look again. Moving the mouse over it does neither."""
    monkeypatch.setattr(core, "STILL_S", 0.5)
    desk.svc.gw.human_wait_s = 0
    r = w.window_rect(desk.app.hwnd["main"])

    def look():
        return desk.svc.find(desk.token, desk.lease, control_type="Document")[0]["ref"]

    def step(refused=""):
        with pytest.raises(GatewayError) if refused else contextlib.nullcontext() as e:
            desk.act("type", ref=field, text="a")
        assert not refused or e.value.code == refused

    field = look()
    desk.hands.do(move=[r.left + 200, r.top + 200])
    step()
    for go_in in (dict(click=[r.left + 200, r.top + 200]), dict(type="b", gap=0.02)):
        if "type" in go_in:
            desk.hands.do(keys=["alt", "tab"], hold=0.3)
            desk.until_front(desk.app)
            step()  # only looking at it
        desk.hands.do(**go_in)
        time.sleep(0.2)
        step("person_active")
        desk.back()
        time.sleep(1.2)
        step("look_first")
        field = look()
        step()
    assert desk.app.text().count("a") == 4


def test_when_they_come_back_every_key_is_theirs(desk):
    """The agent types with the person's own keyboard, borrowed while they were still."""
    def come_back():
        while "agent" not in desk.app.text():
            time.sleep(0.05)
        desk.hands.start(type="hello there", gap=0.05)

    time.sleep(0.6)
    r = w.window_rect(desk.app.hwnd["main"])
    desk.borrow("click", x=r.left + 200, y=r.top + 200)
    back = threading.Thread(target=come_back, daemon=True)
    back.start()
    with pytest.raises(GatewayError, match="started using"):
        desk.borrow("type", text="agent " * 200)
    back.join(5)
    desk.hands.done()
    time.sleep(0.3)
    agents = desk.app.text()
    assert desk.front() == desk.letter.hwnd["main"]
    assert desk.letter.text() == "hello there", agents
    assert "agent" in agents and ("agent " * 200).startswith(agents)


def test_a_menu_left_open_for_the_agent_goes_when_they_type(desk):
    time.sleep(0.6)
    r = w.window_rect(desk.app.hwnd["main"])
    at = cursor()
    out = desk.borrow("click", x=r.left + 25, y=r.top + 42)  # the File menu
    assert out["result"]["borrow"].get("kept_in_front"), out
    assert desk.front() == desk.app.hwnd["main"]
    desk.hands.do(type=LETTER, gap=0.015)
    desk.assert_all_arrived()
    assert cursor() == at


def test_the_letter_of_a_menu_item_asks_as_a_click_on_it_does(desk):
    time.sleep(0.6)
    r = w.window_rect(desk.app.hwnd["main"])
    desk.borrow("click", x=r.left + 25, y=r.top + 42)  # the File menu
    with pytest.raises(GatewayError, match="not approved.*'Delete everything'"):
        desk.act("hotkey", combo="d")
    assert desk.app.pressed == []
    desk.act("hotkey", combo="n")
    assert desk.app.wait_pressed() == ["Nothing"]


def test_the_outline_and_the_agents_pointer_take_no_keyboard(desk, monkeypatch):
    """The real watchdog, asking a gateway that moves its scope and pointer about."""
    asked = [0]

    class Gateway(BaseHTTPRequestHandler):
        def do_GET(self):
            asked[0] += 1
            x = 100 + asked[0] % 7 * 40
            self.answer({"active": {"bounds": [x, 100, x + 300, 400]} if asked[0] % 4 else None, "paused": None,
                         "pointer": {"x": x, "y": 200, "at": time.time()}})

        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length") or 0))
            self.answer({"ok": True})

        def answer(self, d):
            body = json.dumps(d).encode()
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Gateway)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    code = f"from overshoulder import watchdog; watchdog.run({server.server_port}, 'ctrl+alt+shift+f11')"
    dog, typed = subprocess.Popen([sys.executable, "-c", code]), ""
    try:
        while asked[0] < 12 and len(typed) < 10 * len(LETTER):
            desk.hands.do(type=LETTER, gap=0.015)
            typed += LETTER
        assert asked[0] >= 12, "the watchdog did not run"
        desk.assert_all_arrived(typed)
    finally:
        dog.kill()
        server.shutdown()
