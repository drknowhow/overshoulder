"""Dialogs of a window scope, live: an app right of every monitor with an Open dialog and a "Delete 3 files?"
one. Every control in them must belong to its own dialog, so the questions about file dialogs and about what an
OK does come up however an agent reaches them."""

import contextlib
import ctypes
import sys
import time
import types

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from bghelpers import NetApp, Win32App, live_service  # noqa: E402

from overshoulder import settings as st  # noqa: E402
from overshoulder.driver import background as bg  # noqa: E402
from overshoulder.driver import ocr, uia  # noqa: E402
from overshoulder.driver import windows as w  # noqa: E402
from overshoulder.gateway import core  # noqa: E402
from overshoulder.gateway import errors as E  # noqa: E402


@pytest.fixture
def app():
    with Win32App("dialogs") as a:
        yield a


class Person:
    """Answers every question the same way (No at first) and keeps what was asked."""

    def __init__(self):
        self.yes = False
        self.asked: list[str] = []

    def approve(self, req) -> bool:
        self.asked.append(req["reason"])
        return self.yes


@contextlib.contextmanager
def _agent_on(app, tmp_path):
    """(service, token, lease id, person), with the test app's main window taken as the scope."""
    person = Person()
    s = live_service(tmp_path, approver=person)
    token = s.gw.registry.add("agent", window="allow")
    lease = s.acquire(token, f"window:{app.hwnd['main']}")["lease_id"]
    yield s, token, lease, person
    s.release(token, lease)


@pytest.fixture
def agent(app, tmp_path):
    with _agent_on(app, tmp_path) as got:
        yield got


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
        where[name] = s.refs(lease).cache.get(_ref(s, token, lease, name=name, control_type="Button")).root_hwnd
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
    assert s.refs(lease).cache.get(ref).root_hwnd == app.hwnd["main"]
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
    assert len(person.asked) == 1 and uia.read(s.refs(lease).cache.get(ref))["value"] == ""


def test_a_click_at_a_point_in_a_file_dialog_asks_first_and_lands_there(app, agent):
    """Also while the person's window covers the app: the click goes to the app's own window at that point."""
    s, token, lease, person = agent
    s.gw.checks.window_under = lambda x, y: ctypes.windll.user32.GetDesktopWindow()  # someone else's window
    ref = _ref(s, token, lease, name="Open", control_type="Button")
    x, y = uia.element_state(s.refs(lease).cache.get(ref))["rect"].center()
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


@pytest.fixture(params=["#32770", "SomeToolkitDialog"])
def question(request, tmp_path):
    """(app, act, person): an app that asks "Delete 3 files?", in a standard dialog and in another toolkit's."""
    with Win32App("asks", request.param) as app, _agent_on(app, tmp_path) as (s, token, lease, person):
        def act(action, name=None, **kw):
            if name:
                kw["ref"] = _ref(s, token, lease, name=name, control_type="Button")
            return s.act(token, lease, action, method="background", **kw)

        yield app, act, person


def test_yes_is_judged_by_the_question_whatever_drew_it(question):
    app, act, person = question
    with pytest.raises(E.ApprovalDenied, match="Delete 3 files"):
        act("invoke", "Yes")
    assert app.wait_pressed(timeout=0.3) == []
    act("invoke", "No")
    assert app.wait_pressed() == ["No"] and len(person.asked) == 1


@pytest.mark.parametrize("action, keys", [("hotkey", {"combo": "enter"}), ("hotkey", {"combo": "space"}),
                                          ("hotkey", {"combo": "alt+y"}), ("hotkey", {"combo": "y"}),
                                          ("type", {"text": "y"})])
def test_a_key_that_presses_yes_asks_as_a_press_does(question, action, keys):
    app, act, person = question
    with pytest.raises(E.ApprovalDenied, match="Delete 3 files"):
        act(action, **keys)
    assert app.wait_pressed(timeout=0.3) == []
    person.yes = True
    act(action, **keys)
    assert len(person.asked) == 2 and app.wait_pressed() == ["Yes"]


def test_keys_that_press_no_or_nothing_go_through(question):
    app, act, person = question
    for combo in ("tab", "right", "ctrl+b", "shift+tab", "tab"):
        act("hotkey", combo=combo)
    act("hotkey", combo="space")
    assert app.wait_pressed() == ["No"] and person.asked == []


def test_a_drag_from_yes_to_yes_asks_as_a_press_does(tmp_path):
    with Win32App("asks") as app, _agent_on(app, tmp_path) as (s, token, lease, person):
        yes = _ref(s, token, lease, name="Yes", control_type="Button")
        with pytest.raises(E.ApprovalDenied, match="Delete 3 files"):
            s.act(token, lease, "drag", ref=yes, to_ref=yes, method="background")
        x, y = uia.element_state(s.refs(lease).cache.get(yes))["rect"].center()
        with pytest.raises(E.ApprovalDenied, match="Delete 3 files"):
            s.act(token, lease, "drag", x=x - 5, y=y, to_x=x + 5, to_y=y, method="background")
        assert app.wait_pressed(timeout=0.3) == []


@pytest.fixture
def press(tmp_path):
    with Win32App("press") as app, _agent_on(app, tmp_path) as got:
        yield app, *got


@pytest.mark.parametrize("by", ["the window's ref", "a word on it", "a point"])
def test_a_click_that_lands_on_delete_asks_whatever_it_is_aimed_at(press, by):
    app, s, token, lease, person = press
    if by == "a word on it":
        if not ocr.available():
            pytest.skip("Windows OCR is not installed")
        for _ in range(20):  # a picture can be taken before the button is painted again
            if hits := [h for h in s.find(token, lease, text="these") if h["source"] == "ocr"]:
                break
        at = {"ref": hits[0]["ref"]}
    else:
        root = next(e for e in s.observe(token, lease)["elements"] if e["depth"] == 0
                    and e["name"] == "Overshoulder press test")
        x, y = uia.element_state(s.refs(lease).cache.get(root["ref"]))["rect"].center()
        at = {"ref": root["ref"]} if by == "the window's ref" else {"x": x, "y": y}
    ends = {"to_" + k: v for k, v in at.items()}
    for action, kw in (("click", at), ("drag", {**at, **ends})):
        with pytest.raises(E.ApprovalDenied, match="'Delete these files'"):
            s.act(token, lease, action, method="background", **kw)
    assert app.wait_pressed(timeout=0.3) == []


def test_a_question_in_a_read_only_field_counts_as_the_dialogs_text(press):
    app, s, token, lease, person = press
    text = core._dialog_text(app.hwnd["question"])
    assert "Nobody can bring them back" in text and "hidden" not in text
    with pytest.raises(E.ApprovalDenied, match="Details: Delete 3 files"):
        s.act(token, lease, "invoke", ref=_ref(s, token, lease, name="OK", control_type="Button"))
    s.act(token, lease, "invoke", ref=_ref(s, token, lease, name="Cancel", control_type="Button"))
    assert app.wait_pressed() == ["Cancel"] and len(person.asked) == 1


def test_a_question_in_a_read_only_field_of_a_net_dialog_counts_too(tmp_path):
    if not NetApp.COMPILER.exists():
        pytest.skip("no .NET Framework here")
    with NetApp(tmp_path, "asks") as app, _agent_on(app, tmp_path) as (s, token, lease, _):
        assert core._dialog_text(app.hwnd["question"]) == "Confirm Details: All 3 files will be permanently deleted."
        with pytest.raises(E.ApprovalDenied, match="All 3 files"):
            s.act(token, lease, "invoke", ref=_ref(s, token, lease, name="OK", control_type="Button"))
        s.act(token, lease, "invoke", ref=_ref(s, token, lease, name="Cancel", control_type="Button"))
        assert app.wait_pressed() == ["Cancel"]


def test_enter_asks_for_the_ok_of_a_dialog_that_marks_no_default_button(press):
    app, s, token, lease, person = press
    person.yes = True
    s.act(token, lease, "hotkey", combo="enter", method="background")
    assert app.wait_pressed() == ["OK"] and "'OK'" in person.asked[0]


@pytest.mark.parametrize("by", ["the focus", "its ref"])
def test_letters_for_a_list_box_are_its_own(press, by):
    app, s, token, lease, person = press
    [files] = [e["ref"] for e in s.observe(token, lease)["elements"] if e["type"] == "List"]
    s.act(token, lease, "type", text="c", method="background", **({"ref": files} if by == "its ref" else {}))
    assert app.wait_pressed(timeout=0.3) == [] and person.asked == []
    assert ctypes.windll.user32.SendMessageW(app.hwnd["files"], 0x188, 0, 0) == 1  # LB_GETCURSEL: "c.txt"


def test_a_password_that_a_dialog_shows_is_never_read():
    with Win32App("press", "hunter2") as app:
        text = core._dialog_text(app.hwnd["question"])
        assert "Delete 3 files" in text and "hunter2" not in text


def test_the_buttons_that_keys_can_press_are_the_enabled_ones_in_sight(app, press):
    """Classic buttons are windows and say for themselves whether they have the focus."""
    assert {name for name, _ in core._buttons(app.hwnd["main"])} == {"Bold", "Delete", "Send"}
    assert not {"Bold", "Delete", "Send"} & {name for b in uia.shown_buttons(app.hwnd["main"]) for name in b.names}
    press_app, *_ = press
    assert dict(core._buttons(press_app.hwnd["question"])) == {"OK": "\r", "Cancel": "C"}  # not "Delete", disabled


def test_a_link_may_have_the_focus_only_when_the_window_it_is_in_has_it(press):
    app, *_ = press
    for window, may in (("files", False), ("note", True)):
        [link] = [b for b in uia.shown_buttons(app.hwnd["question"], app.hwnd[window]) if b.kind == "hyperlink"]
        assert link.names == ("bring them back",) and link.focus is may


def test_enter_on_a_link_with_the_focus_asks_for_the_link(press):
    """To UI Automation a text with links is a pane with the links in it, and tells which one has the focus only by
    being the window that has it."""
    app, s, token, lease, person = press
    app.order("focus link")
    end = time.monotonic() + 5
    while bg.thread_focus(app.hwnd["main"]) != app.hwnd["link"] and time.monotonic() < end:
        time.sleep(0.02)
    with pytest.raises(E.ApprovalDenied, match="can press 'Remove them for good'"):
        s.act(token, lease, "hotkey", combo="enter", method="background")
    assert app.wait_pressed(timeout=0.3) == []
    person.yes = True
    s.act(token, lease, "hotkey", combo="enter", method="background")
    assert app.wait_pressed() == ["the link"]


# -- the window behind a dialog ------------------------------------------------------------------------

def test_a_control_behind_a_dialog_is_pressed_where_it_is(app, agent):
    """"Delete" in the main window lies under the Open dialog: by ref it is the main window's button, and a
    bare point there is the dialog's."""
    s, token, lease, person = agent
    ref = _ref(s, token, lease, name="Delete", control_type="Button")
    x, y = uia.element_state(s.refs(lease).cache.get(ref))["rect"].center()
    assert w.app_window_at(app.hwnd["main"], x, y) == app.hwnd["open"]
    person.yes = True
    s.act(token, lease, "click", ref=ref, method="background")
    assert app.wait_pressed() == ["Delete"]
    assert "Delete" in person.asked[0] and "file dialog" not in person.asked[0]


def test_a_dialogs_button_is_not_the_one_at_a_point_of_the_window_behind(app, agent):
    s, token, lease, _ = agent
    ref = _ref(s, token, lease, name="Open", control_type="Button")
    x, y = uia.element_state(s.refs(lease).cache.get(ref))["rect"].center()
    assert uia.element_in_window_at(app.hwnd["open"], x, y)["pressed"] == ["Open"]
    assert (uia.element_in_window_at(app.hwnd["main"], x, y) or {"pressed": []})["pressed"] == []


def test_a_point_under_an_open_list_is_judged_by_what_the_click_reaches(app, agent):
    """The list lies over "Send" and belongs to no window, so a click there goes to "Send": it asks as Send."""
    s, token, lease, person = agent
    s.gw.settings_source = lambda: st.Settings(input_mode="full", ocr_enabled=False)  # what UI Automation says
    two = _ref(s, token, lease, name="two", control_type="ListItem")
    item = uia.element_state(s.refs(lease).cache.get(two))["rect"]
    send = uia.element_state(s.refs(lease).cache.get(_ref(s, token, lease, name="Send", control_type="Button")))["rect"]
    both = item.intersect(send)
    assert not both.empty and item.width * item.height < send.width * send.height
    x, y = both.center()
    with pytest.raises(E.ApprovalDenied, match="Send"):
        s.act(token, lease, "click", x=x, y=y, method="background")
    assert app.wait_pressed(timeout=0.3) == []


@pytest.mark.parametrize("action", ["double_click", "right_click", "drag"])
def test_a_click_on_an_open_lists_item_never_reaches_what_lies_under_the_list(app, agent, action):
    """The list lies over "Send" and is a window of its own, though UI Automation shows it inside the main one."""
    s, token, lease, person = agent
    kw = {"ref": _ref(s, token, lease, name="two", control_type="ListItem")}
    if action == "drag":
        kw["to_ref"] = _ref(s, token, lease, name="one", control_type="ListItem")
    with pytest.raises(E.PatternUnsupported, match="select or invoke"):
        s.act(token, lease, action, **kw)
    assert app.wait_pressed(timeout=0.3) == [] and person.asked == []


def test_real_input_is_refused_where_a_dialog_covers_the_target(app, agent):
    s, token, lease, person = agent
    person.yes = True
    clicks = []
    s.gw.checks.bring_forward = lambda h: True  # the test app must never come forward
    ref = _ref(s, token, lease, name="Delete", control_type="Button")
    with pytest.raises(E.TargetStale, match="covers the target"):
        s.gw.run(token, lease, "click", lambda t, p: _really(p, clicks), target=s._element_target(lease, ref))
    assert clicks == []
    ref = _ref(s, token, lease, name="Open", control_type="Button")
    s.gw.run(token, lease, "click", lambda t, p: _really(p, clicks), target=s._element_target(lease, ref))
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
    ref, tries = _ref(s, token, lease, auto_id="201"), []
    for name in ("a much longer file name.txt", "x.txt", "another long file name.txt"):  # a busy PC may paint late
        out = s.act(token, lease, "set_value", ref=ref, value=name, method="background")
        tries.append(out["verify"]["changed"])
        assert "dialog_closed" not in out["verify"]
    assert sum(tries) >= 2


def test_an_approval_about_a_dialog_shows_the_dialog(app, agent):
    s, token, lease, _ = agent
    shown = []
    s.gw.checks.picture = lambda scope, rect: shown.append((scope.binding.hwnd, scope.bounds())) or b"png"
    with pytest.raises(E.ApprovalDenied):
        s.act(token, lease, "invoke", ref=_ref(s, token, lease, name="Open", control_type="Button"))
    assert shown == [(app.hwnd["open"], w.frame_bounds(app.hwnd["open"]))]


def test_a_full_cache_drops_the_oldest_refs_and_never_a_fresh_one():
    cache = uia.ElementCache(limit=20)
    info = types.SimpleNamespace()
    refs = [cache.put(info, 1, 0, (n,)).ref for n in range(20)]
    assert cache.put(info, 1, 0, (0,)).ref == refs[0]  # seen again, so it is not among the oldest
    fresh = [cache.put(info, 1, 0, (100 + n,)).ref for n in range(5)]
    assert all(cache.get(ref) for ref in [refs[0], *fresh])
    assert cache.get(refs[1]) is None and cache.put(info, 1, 0, (1,)).ref not in refs
