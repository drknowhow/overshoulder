"""Dialogs of a window scope, live: an app right of every monitor with an Open dialog and a "Delete 3 files?"
one. Every control in them must belong to its own dialog, so the questions about file dialogs and about what an
OK does come up however an agent reaches them."""

import ctypes
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from overshoulder import settings as st  # noqa: E402
from overshoulder.driver import uia  # noqa: E402
from overshoulder.driver import windows as w  # noqa: E402
from overshoulder.gateway import errors as E  # noqa: E402
from overshoulder.gateway.core import gateway_for_tests  # noqa: E402
from overshoulder.service import Service  # noqa: E402


class App:
    """The test app (dialogapp.py), its window handles and the buttons it saw pressed."""

    def __init__(self):
        self.proc = subprocess.Popen([sys.executable, str(Path(__file__).with_name("dialogapp.py"))],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                     creationflags=subprocess.CREATE_NO_WINDOW)
        self.hwnd = json.loads(self.proc.stdout.readline())
        self.pressed: list[str] = []
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self):
        for line in self.proc.stdout:
            self.pressed.append(line.strip().removeprefix("pressed "))

    def wait_pressed(self, n: int = 1, timeout: float = 5.0) -> list[str]:
        end = time.monotonic() + timeout
        while len(self.pressed) < n and time.monotonic() < end:
            time.sleep(0.02)
        time.sleep(0.1)  # a second press would follow at once
        return list(self.pressed)

    def close(self):
        self.proc.stdin.close()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()


@pytest.fixture
def app():
    before = w.foreground()
    a = App()
    try:
        yield a
        assert w.foreground() not in a.hwnd.values(), f"the test app took the foreground from {before:#x}"
    finally:
        a.close()


class Person:
    """Answers every question the same way (No at first) and keeps what was asked."""

    def __init__(self):
        self.yes = False
        self.asked: list[str] = []

    def approve(self, req) -> bool:
        self.asked.append(req["reason"])
        return self.yes


@pytest.fixture
def agent(app, tmp_path):
    """(service, token, lease id, person), with the test app's main window taken as the scope."""
    person = Person()
    s = Service(gateway_for_tests(tmp_path, approver=person), shots_dir=tmp_path / "shots")
    token = s.gw.registry.add("agent", window="allow")
    lease = s.acquire(token, f"window:{app.hwnd['main']}")["lease_id"]
    yield s, token, lease, person
    s.release(token, lease)


def _ref(s, token, lease, **by) -> str:
    [hit] = s.find(token, lease, **by)
    return hit["ref"]


# -- which window a control is in --------------------------------------------------------------------

def test_a_windows_dialogs_are_listed_before_it(app):
    h = app.hwnd
    *dialogs, last = uia.roots_for_window(h["main"])
    assert last == h["main"] and sorted(dialogs) == sorted([h["confirm"], h["open"]])
    assert uia.roots_for_window(h["open"]) == [h["open"]]


def test_a_control_belongs_to_its_own_dialog_not_to_the_window_behind_it(app, agent):
    s, token, lease, _ = agent
    s.observe(token, lease)  # an observe before a find must not leave them with the wrong window either
    where = {}
    for name in ("Bold", "Open", "OK"):
        where[name] = s.cache.get(_ref(s, token, lease, name=name, control_type="Button")).root_hwnd
    assert where == {"Bold": app.hwnd["main"], "Open": app.hwnd["open"], "OK": app.hwnd["confirm"]}


def test_a_control_found_by_automation_id_belongs_to_its_own_dialog_too(app):
    cache = uia.ElementCache()
    main, open_ = app.hwnd["main"], app.hwnd["open"]
    assert uia.by_automation_id(cache, main, "202") == []  # it is the dialog's, so it is found there
    [el] = uia.by_automation_id(cache, open_, "202")
    assert el.info.name == "Open" and el.root_hwnd == open_
    [bold] = uia.by_automation_id(cache, main, "101")
    assert bold.root_hwnd == main


def test_an_open_lists_items_stay_with_the_window_that_opened_it(app, agent):
    s, token, lease, person = agent
    ref = _ref(s, token, lease, name="two", control_type="ListItem")
    assert s.cache.get(ref).root_hwnd == app.hwnd["main"]
    assert s.act(token, lease, "select", ref=ref, method="background")["ok"] and person.asked == []


# -- a file dialog asks first, whichever way an agent reaches it ---------------------------------------

def test_pressing_open_in_a_file_dialog_asks_first(app, agent):
    s, token, lease, person = agent
    ref = _ref(s, token, lease, name="Open", control_type="Button")
    with pytest.raises(E.ApprovalDenied, match="file dialog"):
        s.act(token, lease, "invoke", ref=ref, method="background")
    assert len(person.asked) == 1 and app.wait_pressed(timeout=0.3) == []
    person.yes = True
    s.act(token, lease, "invoke", ref=ref, method="background")
    assert app.wait_pressed() == ["Open"]


@pytest.mark.parametrize("action, extra", [("set_value", {"value": r"C:\secret.txt"}),
                                           ("type", {"text": r"C:\secret.txt"})])
def test_writing_a_path_into_a_file_dialog_asks_first(app, agent, action, extra):
    s, token, lease, person = agent
    ref = _ref(s, token, lease, auto_id="201")
    with pytest.raises(E.ApprovalDenied, match="file dialog"):
        s.act(token, lease, action, ref=ref, method="background", **extra)
    assert len(person.asked) == 1 and uia.read(s.cache.get(ref))["value"] == ""


def test_a_click_at_a_point_in_a_file_dialog_asks_first_and_lands_there(app, agent):
    """Also while the person's window covers the app: the click goes to the app's own window at that point."""
    s, token, lease, person = agent
    s.gw.checks.window_under = lambda x, y: ctypes.windll.user32.GetDesktopWindow()  # someone else's window
    x, y = uia.element_state(s.cache.get(_ref(s, token, lease, name="Open", control_type="Button")))["rect"].center()
    with pytest.raises(E.ApprovalDenied, match="file dialog"):
        s.act(token, lease, "click", x=x, y=y, method="background")
    person.yes = True
    s.act(token, lease, "click", x=x, y=y, method="background")
    assert app.wait_pressed() == ["Open"]


def test_a_file_dialog_taken_as_the_scope_itself_asks_too(app, agent):
    s, token, _, person = agent
    lease = s.acquire(token, f"window:{app.hwnd['open']}")["lease_id"]
    with pytest.raises(E.ApprovalDenied, match="file dialog"):
        s.act(token, lease, "invoke", ref=_ref(s, token, lease, name="Open", control_type="Button"))
    assert app.wait_pressed(timeout=0.3) == []


# -- an OK is judged by what its dialog says -----------------------------------------------------------

def test_ok_in_a_dialog_that_deletes_asks_first(app, agent):
    s, token, lease, person = agent
    ref = _ref(s, token, lease, name="OK", control_type="Button")
    with pytest.raises(E.ApprovalDenied, match="Delete 3 files"):
        s.act(token, lease, "invoke", ref=ref, method="background")
    person.yes = True
    s.act(token, lease, "invoke", ref=ref, method="background")
    assert len(person.asked) == 2 and app.wait_pressed() == ["OK"]


# -- the window behind a dialog ------------------------------------------------------------------------

def test_a_control_behind_a_dialog_is_pressed_where_it_is(app, agent):
    """"Delete" in the main window lies under the Open dialog: by ref it is the main window's button, and a
    bare point there is the dialog's."""
    s, token, lease, person = agent
    ref = _ref(s, token, lease, name="Delete", control_type="Button")
    x, y = uia.element_state(s.cache.get(ref))["rect"].center()
    assert w.app_window_at(app.hwnd["main"], x, y) == app.hwnd["open"]
    person.yes = True
    s.act(token, lease, "click", ref=ref, method="background")
    assert app.wait_pressed() == ["Delete"]
    assert "Delete" in person.asked[0] and "file dialog" not in person.asked[0]


def test_a_point_under_an_open_list_is_judged_by_what_the_click_reaches(app, agent):
    """The list lies over "Send" and belongs to no window, so a click there goes to "Send": it asks as Send."""
    s, token, lease, person = agent
    s.gw.settings_source = lambda: st.Settings(input_mode="full", ocr_enabled=False)  # what UI Automation says
    item = uia.element_state(s.cache.get(_ref(s, token, lease, name="two", control_type="ListItem")))["rect"]
    send = uia.element_state(s.cache.get(_ref(s, token, lease, name="Send", control_type="Button")))["rect"]
    both = item.intersect(send)
    assert not both.empty and item.width * item.height < send.width * send.height
    x, y = both.center()
    with pytest.raises(E.ApprovalDenied, match="Send"):
        s.act(token, lease, "click", x=x, y=y, method="background")
    assert app.wait_pressed(timeout=0.3) == []


def test_real_input_is_refused_where_a_dialog_covers_the_target(app, agent):
    s, token, lease, person = agent
    person.yes = True
    clicks = []
    s.gw.checks.bring_forward = lambda h: True  # the test app must never come forward
    ref = _ref(s, token, lease, name="Delete", control_type="Button")
    with pytest.raises(E.TargetStale, match="covers the target"):
        s.gw.run(token, lease, "click", lambda t, p: _really(p, clicks), target=s._element_target(ref))
    assert clicks == []
    ref = _ref(s, token, lease, name="Open", control_type="Button")
    s.gw.run(token, lease, "click", lambda t, p: _really(p, clicks), target=s._element_target(ref))
    assert clicks == ["click"]


def _really(p, clicks):
    """A use of the person's mouse up to the click itself, which these tests never make."""
    with p["borrow"]() as b:
        b.check()
        clicks.append("click")


# -- what an action in a dialog changed ----------------------------------------------------------------

def test_an_action_that_closes_its_dialog_says_so(app, agent):
    s, token, lease, _ = agent
    ref = _ref(s, token, lease, auto_id="303")
    out = s.act(token, lease, "invoke", ref=ref, method="background", expect={"changed": True})
    assert out["verify"]["changed"] and out["verify"]["dialog_closed"]
    assert app.wait_pressed() == ["Close"] and not w.is_window(app.hwnd["confirm"])


def test_a_change_inside_a_dialog_is_seen(app, agent):
    """The main window's own picture never shows the dialog, so the dialog's is compared."""
    s, token, lease, person = agent
    person.yes = True
    ref = _ref(s, token, lease, auto_id="201")
    out = s.act(token, lease, "set_value", ref=ref, value="a much longer file name.txt", method="background")
    assert out["verify"]["changed"] and "dialog_closed" not in out["verify"]


def test_an_approval_about_a_dialog_shows_the_dialog(app, agent):
    s, token, lease, _ = agent
    shown = []
    s.gw.checks.picture = lambda scope, rect: shown.append((scope.binding.hwnd, scope.bounds())) or b"png"
    with pytest.raises(E.ApprovalDenied):
        s.act(token, lease, "invoke", ref=_ref(s, token, lease, name="Open", control_type="Button"))
    assert shown == [(app.hwnd["open"], w.frame_bounds(app.hwnd["open"]))]
