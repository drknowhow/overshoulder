"""An agent follows its window live: what changed since it last looked, the wait for the next change, and several steps
in a row."""

import json
import sys
import threading
import time
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from PIL import Image  # noqa: E402
from test_gateway import FakeScope, ok_checks  # noqa: E402
from test_mcp_server import call, daemon  # noqa: E402, F401

from overshoulder import changes, live, service  # noqa: E402
from overshoulder import settings as st  # noqa: E402
from overshoulder.driver import uia  # noqa: E402
from overshoulder.driver.uia import Reading  # noqa: E402
from overshoulder.driver.windows import Rect  # noqa: E402
from overshoulder.gateway import errors as E  # noqa: E402
from overshoulder.gateway import policy  # noqa: E402
from overshoulder.gateway.core import Target, gateway_for_tests  # noqa: E402

MAIN, DIALOG = 0x10, 0x11


def control(key, name="", kind="Button", at=(10, 10, 60, 30), auto_id="", password=False, **state):
    return Reading((key,), kind, name, Rect(*at), state, auto_id, password, None)


def seen(*controls, windows=None, unread=(), picture=None):
    windows = windows or {MAIN: "App"}
    of = {h: [c for c in controls if (c.key[0] >= 100) == (h != MAIN)] for h in windows if h not in unread}
    return changes.Look(windows, of, set(unread), picture, Rect(100, 50, 300, 150))


def compare(was, now, **how):
    return changes.compare(was, now, lambda c, hwnd: f"e{c.key[0]}", **how)


# -- what changed ---------------------------------------------------------------------------------------

def test_it_tells_what_appeared_is_gone_and_changed():
    was = seen(control(1, "Next"), control(2, "Name", "Edit", value="An"), control(3, "Agree", "CheckBox", on="off"),
               control(4, "Loading", "Text"))
    now = seen(control(1, "Next", enabled=False), control(2, "Name", "Edit", value="Ann"),
               control(3, "Agree", "CheckBox", on="on", at=(10, 40, 60, 60)), control(5, "Help", "Hyperlink"))
    assert compare(was, now) == {
        "appeared": [{"ref": "e5", "name": "Help", "type": "Hyperlink", "rect": [10, 10, 60, 30]}],
        "gone": [{"name": "Loading", "type": "Text"}],
        "changed": [
            {"ref": "e1", "name": "Next", "type": "Button", "was": {"enabled": True}, "now": {"enabled": False}},
            {"ref": "e2", "name": "Name", "type": "Edit", "was": {"value": "An"}, "now": {"value": "Ann"}},
            {"ref": "e3", "name": "Agree", "type": "CheckBox", "was": {"on": "off"}, "now": {"on": "on"}}]}
    assert compare(now, now) == {}


def test_what_moved_is_counted_and_what_was_made_anew_is_the_same():
    was = seen(control(1, "Next"), control(2, "Back", at=(70, 10, 120, 30)), control(3, "", "Group"))
    assert compare(was, seen(control(1, "Next", at=(10, 90, 60, 110)), control(9, "Back", at=(70, 10, 120, 30)),
                             control(4, "", "Group", at=(0, 0, 9, 9)))) == {"moved": 1}


def test_a_window_that_opens_is_told_with_what_it_shows():
    was, both = seen(control(1, "Next")), {DIALOG: "Save as", MAIN: "App *"}
    now = seen(control(1, "Next"), control(100, "Save"), windows=both)
    told = compare(was, now)
    assert told["windows_opened"] == [{"hwnd": DIALOG, "title": "Save as"}]
    assert told["titles"] == [{"was": "App", "now": "App *"}] and [c["name"] for c in told["appeared"]] == ["Save"]
    assert compare(now, was)["windows_closed"] == ["Save as"]


def test_nothing_is_said_of_a_window_that_could_not_be_read():
    whole = seen(control(1, "Next"), control(2, "Back"))
    assert compare(seen(unread=[MAIN]), whole) == {}


def look(shown, was=None, picture=None):
    """shown: the controls by window; None for one that can't be read now."""
    def read(hwnd):
        if shown[hwnd] is None:
            raise RuntimeError("busy")
        return shown[hwnd]
    return changes.look(list(shown), read, {MAIN: "App", DIALOG: "Sure?"}.get, picture, Rect(0, 0, 200, 100), was)


def test_what_a_busy_window_showed_before_is_kept_until_it_can_be_read_again():
    page = Image.new("RGB", (200, 100), "white")
    first = look({MAIN: [control(1, "Next")]}, picture=page)
    busy = look({MAIN: None}, first)
    assert busy.unread == {MAIN} and busy.picture is page and compare(first, busy) == {}
    after = look({MAIN: [control(1, "Next"), control(2, "Done")]}, busy)
    assert not after.unread and [c["name"] for c in compare(busy, after)["appeared"]] == ["Done"]


def test_a_control_is_the_same_whichever_window_lists_it():
    """A window lists the controls of its dialogs too, so they are the window's while the dialog can't be read."""
    ok, main = control(7, "OK"), control(1, "Next")
    apart, busy = look({DIALOG: [ok], MAIN: [main, ok]}), look({DIALOG: None, MAIN: [main, ok]})
    assert compare(apart, busy) == {} == compare(busy, apart)


def test_a_state_that_a_control_did_not_have_is_told_as_such():
    was, now = seen(control(1, "Volume", "Slider")), seen(control(1, "Volume", "Slider", value="7", enabled=False))
    assert compare(was, now)["changed"][0] | {"ref": ""} == {
        "ref": "", "name": "Volume", "type": "Slider", "was": {"value": None, "enabled": True},
        "now": {"value": "7", "enabled": False}}


def test_long_texts_and_long_lists_are_cut_to_what_is_new():
    text = "x" * 5000
    was, now = seen(control(1, "Log", "Edit", value=text)), seen(control(1, "Log", "Edit", value=text + " Saved"))
    told = compare(was, now)["changed"][0]["now"]["value"]
    assert told.endswith("x Saved") and len(told) < 300
    many = compare(seen(), seen(*(control(n, f"Item {n}") for n in range(60))), most=5)
    assert len(many["appeared"]) == 5 and many["not_told"] == {"appeared": 55}


def test_a_password_field_is_named_as_one_and_its_text_is_not_there():
    told = compare(seen(), seen(control(1, "Password", "Edit", password=True)))
    assert told["appeared"][0]["password"] is True and "value" not in told["appeared"][0]


def test_what_is_in_a_password_field_is_not_read(monkeypatch):
    ids = uia._uia_ids()

    def field(password):
        has = {ids.UIA_IsValuePatternAvailablePropertyId: True, ids.UIA_ValueValuePropertyId: "4711",
               ids.UIA_RuntimeIdPropertyId: (1, password)}
        return SimpleNamespace(CachedName="PIN", CachedAutomationId="", CachedControlType=0, CachedIsEnabled=True,
                               CachedIsPassword=password, GetCachedPropertyValue=has.get,
                               CachedBoundingRectangle=SimpleNamespace(left=0, top=0, right=9, bottom=9))

    monkeypatch.setattr(uia, "_all_that", lambda *args: [field(True), field(False)])
    assert [(c.password, c.state) for c in uia.read_all(MAIN)] == [(True, {}), (False, {"value": "4711"})]


def test_the_picture_tells_where_something_else_is_shown():
    def picture(*boxes):
        img = Image.new("RGB", (200, 100), "white")
        for b in boxes:
            img.paste("black", b)
        return img

    blank = seen(picture=picture())
    assert compare(blank, seen(picture=picture((20, 20, 60, 40), (150, 70, 170, 80)))) == {
        "areas": [[120, 70, 160, 90], [250, 120, 270, 130]]}  # on the screen, the larger one first
    assert compare(blank, seen(picture=picture((20, 20, 22, 40)))) == {}  # the text cursor
    assert compare(blank, seen(picture=picture((20, 20, 60, 40))), areas=False) == {}
    assert compare(blank, seen(picture=Image.new("RGB", (100, 100)))) == {"areas": [[100, 50, 300, 150]]}


# -- the rules of a row of steps ------------------------------------------------------------------------

@pytest.mark.parametrize("steps,why", [
    ([], "1 to 10"), ([{"action": "click", "ref": "e1"}] * 11, "1 to 10"), ("click", "1 to 10"),
    (["click"], "is an object"), ([{"action": "click", "reff": "e1"}], "reff"),
    ([{"action": "explode"}], "unknown action"), ([{"action": "click", "ref": "e1", "x": 1, "y": 1}], "one of ref"),
    ([{"action": "click", "ref": "e1"}, {"action": "click", "x": 5, "y": 5}], "only the first step"),
    ([{"action": "click", "find": {}}], "find takes"), ([{"action": "click", "find": {"text": "Next"}}], "find takes"),
    ([{"action": "click", "find": {"name_re": "("}}], "no regular"),
    ([{"action": "click", "ref": "e1", "opens": ""}], "opens"),
    ([{"action": "click", "ref": "e1", "wait_s": 99}], "wait_s"),
    ([{"action": "click", "ref": "e1"}, {"action": "click", "ref": 3}], "step 2: ref takes a text"),
    ([{"action": "drag", "ref": "e1", "to_x": "9", "to_y": 9}], "to_x takes a number"),
    ([{"action": "click", "ref": "e1", "expect": "Saved"}], "expect takes"),
    ([{"action": "click", "ref": "e1", "method": "magic"}], "method must be"),
    ([{"action": "click", "ref": "e1", "wait_s": True}], "wait_s")])
def test_a_wrong_step_is_refused_before_the_first_is_done(steps, why):
    with pytest.raises(ValueError, match=why):
        live.checked(steps, service.ACTIONS, service.METHODS)


def test_what_a_step_leaves_open_counts_as_not_given():
    given = {"action": "click", "ref": "e1", "find": None, "x": None, "opens": None, "expect": None, "wait_s": None}
    assert live.checked([{"action": "focus", "ref": "e1"}, given], service.ACTIONS, service.METHODS)[1] == {
        "action": "click", "ref": "e1"}


def test_find_means_exactly_one_control():
    shown = [(MAIN, c) for c in (
        control(1, "Next"), control(2, "Next", "Text"), control(3, "Delete", auto_id="a"), control(4, "Delete"),
        control(5, "Save", enabled=False), control(6, "Hidden", at=(0, 0, 0, 0)))]
    assert live.the_one(shown, {"name": "Next"})[1].key == (1,)  # not the text on it
    assert live.the_one(shown, {"name_re": "^nex", "control_type": "button"})[1].key == (1,)
    assert live.the_one(shown, {"name": "Delete", "auto_id": "a"})[1].key == (3,)
    assert "2 controls match" in live.the_one(shown, {"name": "Delete"})
    assert "disabled" in live.the_one(shown, {"name": "Save"})
    assert "not there" in live.the_one(shown, {"name": "Hidden"})


# -- in an app ------------------------------------------------------------------------------------------

class App:
    """A window whose buttons do what `on` says."""

    def __init__(self):
        self.titles, self.on, self.pressed = {MAIN: "App"}, {}, []
        self.controls = [control(1, "Next"), control(2, "Back")]
        self.picture, self.reads = Image.new("RGB", (100, 100), "white"), 0

    def read(self, hwnd, timeout_s=3.0):
        self.reads += 1
        return [c for c in self.controls if (c.key[0] >= 100) == (hwnd == DIALOG)]

    def show(self, *controls):
        self.controls = self.controls + list(controls)

    def open(self, title="Sure?", *controls):
        self.titles = {DIALOG: title, **self.titles}
        self.show(*controls)

    def press(self, ref):
        self.pressed.append(ref)
        self.on.get(ref, lambda: None)()


class Scope(FakeScope):
    class binding:  # noqa: N801
        hwnd, pid, process = MAIN, 1, "app.exe"

    def for_window(self, hwnd):
        return self


@pytest.fixture
def app(tmp_path, monkeypatch):
    app = App()

    class Ladder:
        def __init__(self, scope, p, method, order=None):
            self.p = p

        def press(self, el, t, button="left", count=1):
            self.p["gate"]()
            app.press(t.name)
            return SimpleNamespace(to_dict=lambda: {"method": "posted_click", "background": True})

    monkeypatch.setattr(service, "Ladder", Ladder)
    monkeypatch.setattr(service.uia, "read_all", app.read)
    monkeypatch.setattr(service.uia, "ref_of", lambda cache, c, hwnd: c.name or f"e{c.key[0]}")
    monkeypatch.setattr(service, "_roots", lambda scope: list(app.titles))
    monkeypatch.setattr(service.w, "title", lambda h: app.titles.get(h, ""))
    for name, value in (("EVERY_S", 0.01), ("CALM_S", 0.01), ("LATE_S", 0.1), ("SETTLE_S", 0.3), ("WAIT_S", 0.3),
                        ("SLOW_S", 5.0)):
        monkeypatch.setattr(live, name, value)
    app.settings, app.scope = st.Settings(input_mode="full"), Scope()
    checks = ok_checks(answers=lambda h: True, unreadable=lambda h: False)
    s = app.s = service.Service(gateway_for_tests(tmp_path, checks=checks, scope_factory=lambda spec: app.scope,
                                                  settings_source=lambda: app.settings), shots_dir=tmp_path / "shots")
    s._snap = s._pixels = lambda scope, settled=False: app.picture.copy()
    s._aimed = lambda token, lease, action, ref: Target("element", rect=Rect(10, 10, 60, 30), name=ref,
                                                        control_type="Button", hwnd=MAIN, pid=1)
    monkeypatch.setattr(service.uia.ElementCache, "get", lambda self, ref: SimpleNamespace(password=False))
    monkeypatch.setattr(service.uia, "element_state", lambda el: None)
    app.token = s.gw.registry.add("agent", window="allow")
    app.lease = s.acquire(app.token, "window:16")["lease_id"]

    def do(name, *args, **kw):
        with s.gw.turn:
            return getattr(s, name)(app.token, app.lease, *args, **kw)

    app.do = do
    app.look = lambda: do("steps", [{"action": "click", "ref": "Look"}])
    app.log = lambda: s.gw.log.path.read_text(encoding="utf-8")
    return app


def clicks(*refs, **more):
    return [{"action": "click", "ref": n, **more} for n in refs]


def names(out):
    return [c["name"] for c in out["changes"]["appeared"]]


def test_the_result_of_an_action_says_what_changed(app):
    app.on["Next"] = lambda: app.show(control(3, "Card number", "Edit", value="secret 4111"))
    out = app.do("act", "click", ref="Next")
    assert names(out) == ["Card number"]
    assert "changes" not in app.do("act", "click", ref="Back")  # and that was all
    assert "4111" not in app.log() and "Card number" not in app.log()


def test_steps_run_in_a_row_and_the_agent_hears_once_what_changed(app):
    app.on = {"Next": lambda: app.show(control(3, "Finish")), "Finish": lambda: app.show(control(4, "Thanks", "Text"))}
    out = app.do("steps", [*clicks("Next"), {"action": "click", "find": {"name": "Finish"}}])
    assert out["ok"] and out["done"] == 2 and app.pressed == ["Next", "Finish"]
    assert names(out) == ["Finish", "Thanks"]
    assert [s["changed"] for s in out["steps"]] == [True, True]
    assert "Thanks" not in app.log()


def test_a_step_waits_for_its_control(app):
    app.on["Next"] = lambda: (app.show(control(5, "Loading", "Text")), threading.Timer(
        0.1, lambda: app.show(control(3, "Finish"))).start())
    out = app.do("steps", [*clicks("Next"), {"action": "click", "find": {"name": "Finish"}}, *clicks("Back")])
    assert app.pressed[:2] == ["Next", "Finish"] and out["done"] == 2
    assert out["stopped"] == {"step": 3, "why": "nothing changed"}
    app.pressed.clear()
    out = app.do("steps", [{"action": "click", "find": {"name": "Never"}, "wait_s": 0.05}, *clicks("Next")])
    assert not out["ok"] and out["done"] == 0 and out["stopped"]["error"]["code"] == "not_there" and not app.pressed


def test_a_page_that_answers_late_does_not_end_the_row(app):
    app.on["Next"] = lambda: threading.Timer(0.1, lambda: app.show(control(3, "Thanks", "Text"))).start()
    out = app.do("steps", clicks("Next", "Back"))
    assert out["ok"] and app.pressed == ["Next", "Back"] and names(out) == ["Thanks"]
    app.on["Next"] = lambda: threading.Timer(0.1, lambda: app.open("Are you there?")).start()
    out = app.do("steps", clicks("Next", "Back"))
    assert out["stopped"] == {"step": 2, "why": "a window opened: 'Are you there?'"}


def test_a_window_that_nobody_announced_ends_the_row(app):
    app.on["Next"] = lambda: app.open("Delete everything?", control(100, "Yes"))
    out = app.do("steps", clicks("Next", "Back"))
    assert app.pressed == ["Next"] and out["stopped"] == {
        "step": 2, "why": "a window opened: 'Delete everything?'"}
    assert out["changes"]["windows_opened"][0]["title"] == "Delete everything?"


def test_a_window_that_opens_right_before_a_step_stops_it(app):
    app.on["Next"] = lambda: app.show(control(3, "Working", "Text"))
    aimed = app.s._aimed

    def late(token, lease, action, ref):
        if ref == "Back":
            app.open("Update now?")
        return aimed(token, lease, action, ref)

    app.s._aimed = late
    out = app.do("steps", clicks("Next", "Back"))
    assert app.pressed == ["Next"] and out["stopped"] == {"step": 2, "why": "a window opened: 'Update now?'"}
    assert "Update now?" not in app.log()


def test_a_control_in_a_window_that_nobody_announced_is_not_used(app):
    """It opens while the next step waits for its control, and has one of that name."""
    app.on["Next"] = lambda: (app.show(control(5, "Loading", "Text")), threading.Timer(
        0.1, lambda: app.open("Delete everything?", control(100, "Finish"))).start())
    out = app.do("steps", [*clicks("Next"), {"action": "click", "find": {"name": "Finish"}, "wait_s": 5}])
    assert app.pressed == ["Next"] and out["done"] == 1
    assert out["stopped"] == {"step": 2, "why": "a window opened: 'Delete everything?'"}


def test_a_window_that_nobody_announced_ends_the_wait_for_a_control(app):
    threading.Timer(0.1, lambda: app.open("Update now?")).start()
    began = time.monotonic()
    out = app.do("steps", [{"action": "click", "find": {"name": "Finish"}, "wait_s": 10}])
    assert out["stopped"] == {"step": 1, "why": "a window opened: 'Update now?'"} and time.monotonic() - began < 5


def test_what_changed_before_a_step_is_not_what_it_did(app):
    app.look()
    app.show(control(3, "News", "Text"))  # by itself, since the agent looked
    out = app.do("steps", clicks("Next", "Back", wait_s=0.05))
    assert app.pressed == ["Look", "Next"] and out["stopped"] == {"step": 2, "why": "nothing changed"}
    assert out["steps"][0]["changed"] is False and names(out) == ["News"]


def test_a_step_that_was_sent_says_so_when_it_ends_the_row(app):
    out = app.do("steps", clicks("Next", opens="Save as", wait_s=0.05) + clicks("Back"))
    assert out["done"] == 1 and out["stopped"]["step"] == 1 and out["stopped"]["sent"] is True
    assert "was sent" in out["stopped"]["why"]

    def fails(error):
        def press():
            raise error("something")
        app.on["Next"] = press
        return app.do("steps", clicks("Next", "Back"))

    for error, sent in ((E.NoAnswer, True), (E.PersonActive, True), (E.Unavailable, False), (E.NeedsRealInput, False)):
        out = fails(error)
        assert out["done"] == 0 and out["stopped"].get("sent", False) is sent
        assert out["stopped"]["error"]["code"] == error.code
    out = app.do("steps", [*clicks("Back", expect={"changed": True}), *clicks("Next")])
    assert out["stopped"]["error"]["code"] == "verify_failed" and out["stopped"]["sent"] is True
    app.on["Next"] = lambda: app.show(control(4, "Loading", "Text"))
    out = app.do("steps", [*clicks("Next"), {"action": "click", "find": {"name": "Never"}, "wait_s": 0}])
    assert out["done"] == 1 and "sent" not in out["stopped"]  # the second one was not


def test_a_row_ends_when_it_is_switched_off(app):
    app.on["Next"] = lambda: (app.picture.paste("black", (20, 20, 60, 40)), setattr(app.settings, "live", False))
    out = app.do("steps", clicks("Next", "Finish"))
    assert app.pressed == ["Next"] and out["stopped"]["error"]["code"] == "switched_off"
    assert out["changes_unread"]["code"] == "switched_off"


def test_a_row_ends_with_what_was_done_when_the_lease_goes(app):
    app.on["Next"] = lambda: app.show(control(3, "Finish"))
    act = app.s.act

    def then_gone(*args, **kw):
        out = act(*args, **kw)
        app.s.gw.leases.revoke("the person said so")
        return out

    app.s.act = then_gone
    out = app.do("steps", clicks("Next", "Finish"))
    assert out["done"] == 1 and out["stopped"]["step"] == 2 and out["stopped"]["error"] and app.pressed == ["Next"]
    with pytest.raises(E.LeaseRevoked):  # and what is on its way then is refused properly
        app.s._look(app.lease)


def test_a_step_can_say_which_window_it_opens(app):
    app.on["Next"] = lambda: threading.Timer(0.1, lambda: app.open("Save as", control(100, "Name it"))).start()
    app.on["Name it"] = lambda: app.show(control(7, "Saved", "Text"))
    out = app.do("steps", [*clicks("Next", opens="save as"), {"action": "click", "find": {"name": "Name it"}}])
    assert out["ok"] and app.pressed == ["Next", "Name it"]
    app.titles.pop(DIALOG)
    app.on["Next"] = lambda: app.open("Error")
    app.do("watch", 0)
    out = app.do("steps", clicks("Next", opens="Save as", wait_s=0.05) + clicks("Back"))
    assert out["stopped"]["step"] == 1 and "Save as" in out["stopped"]["why"] and app.pressed[-1] == "Next"


def test_every_step_is_asked_about_and_a_no_ends_the_row(app):
    asked = []
    app.s.gw.approver = policy.CallbackApprover(lambda request: asked.append(request["reason"]) and False)
    app.on["Next"] = lambda: app.show(control(3, "Delete"))
    out = app.do("steps", clicks("Next", "Delete", "Back"))
    assert asked and app.pressed == ["Next"]
    assert out["stopped"]["step"] == 2 and out["stopped"]["error"]["code"] == "approval_denied"


def test_a_row_ends_when_the_person_takes_the_window(app):
    app.on["Next"] = lambda: app.show(control(3, "Finish"))
    rest = app.s.gw._rest

    def taken(*args):
        app.s.gw.leases.hold(app.lease)
        rest(*args)

    app.s.gw._rest = taken
    out = app.do("steps", [*clicks("Next"), {"action": "click", "find": {"name": "Never"}}, *clicks("Back")])
    assert app.pressed == ["Next"] and out["stopped"]["error"]["code"] == "taken_over"
    assert out["changes_unread"]["code"] == "taken_over"  # nothing of it is told any more


def test_a_row_ends_with_the_window(app):
    app.on["Next"] = lambda: setattr(app.scope, "alive", False)
    out = app.do("steps", clicks("Next", "Back"))
    assert out["done"] == 1 and out["stopped"] == {"step": 2, "why": "the window closed"}


def test_to_find_a_control_for_a_step_is_not_to_look(app):
    app.look()
    app.s.gw.leases.get(app.lease).meta["unseen"] = True  # the person or another agent did something there
    out = app.do("steps", [{"action": "click", "find": {"name": "Back"}}])
    assert out["stopped"]["error"]["code"] == "look_first" and app.pressed == ["Look"]


def test_no_other_step_of_the_agent_comes_between(app):
    app.on = {"Next": lambda: app.show(control(3, "Finish")), "Finish": lambda: app.show(control(4, "Thanks"))}
    other = threading.Thread(target=lambda: app.do("act", "click", ref="Back"), daemon=True)
    press = app.press
    app.press = lambda ref: press(ref) or (other.start(), time.sleep(0.05)) if ref == "Next" else press(ref)
    app.do("steps", clicks("Next", "Finish"))
    other.join(5)
    assert app.pressed == ["Next", "Finish", "Back"]


# -- waiting for the next change ------------------------------------------------------------------------

def test_a_watch_tells_the_next_change_and_only_that(app):
    with pytest.raises(E.LookFirst):
        app.do("watch", 0)
    app.look()
    threading.Timer(0.1, lambda: app.show(control(3, "Done", "Text"))).start()
    out = app.do("watch", 5)
    assert out["changed"] and out["after_s"] < 3 and names(out) == ["Done"]
    assert app.do("watch", 0.05) == {"changed": False, "after_s": pytest.approx(0.05, abs=0.1), "changes": {}}
    assert "Done" not in app.log()


def test_a_change_is_told_again_if_the_agent_did_not_get_the_answer(app):
    app.look()
    app.show(control(3, "Done", "Text"))
    with pytest.raises(E.VerifyFailed):
        app.do("act", "click", ref="Back", expect={"text_contains": "Never"})
    picture_of = app.s._picture_of
    app.s._picture_of = lambda *args: (_ for _ in ()).throw(OSError("the disk is full"))
    app.picture.paste("black", (20, 20, 60, 40))
    with pytest.raises(OSError):
        app.do("watch", 0.05, picture=True)
    app.s._picture_of = picture_of
    assert names(app.do("watch", 0.05)) == ["Done"]


def test_a_watch_ends_when_it_is_switched_off(app):
    app.look()
    threading.Timer(0.1, lambda: setattr(app.settings, "live", False)).start()
    began = time.monotonic()
    with pytest.raises(E.SwitchedOff):
        app.do("watch", 20)
    assert time.monotonic() - began < 5


def test_it_waits_until_the_window_has_settled(app):
    app.look()
    for n in range(3, 8):
        threading.Timer(0.02 * n, lambda n=n: app.show(control(n, f"Row {n}", "Text"))).start()
    live.CALM_S = 0.05
    assert len(app.do("watch", 5)["changes"]["appeared"]) == 5


def test_a_control_that_is_listed_after_it_is_drawn_is_told_with_its_picture(app):
    app.look()
    live.LATE_S = live.SETTLE_S = 5.0
    app.picture.paste("black", (20, 20, 60, 40))
    threading.Timer(0.2, lambda: app.show(control(3, "Finish"))).start()
    out = app.do("watch", 5)
    assert names(out) == ["Finish"] and "areas" in out["changes"] and out["after_s"] < 3


def test_what_only_the_picture_shows_can_be_left_out(app):
    app.look()
    app.picture.paste("black", (20, 20, 60, 40))
    assert not app.do("watch", 0.05, pixels=False)["changed"]
    app.look()
    app.picture.paste("red", (20, 20, 60, 40))
    out = app.do("watch", 1, picture=True)
    assert out["changes"] == {"areas": [[20, 20, 60, 40]]} and out["picture"]["rect"] == [0, 0, 84, 64]
    assert Image.open(out["picture"]["path"]).size == (84, 64)


def test_others_have_the_turn_while_it_waits_and_the_agents_next_step_ends_it(app):
    app.look()
    out = {}
    t = threading.Thread(target=lambda: out.update(app.do("watch", 20)), daemon=True)
    t.start()
    time.sleep(0.1)
    began = time.monotonic()
    with app.s.gw.turn:  # another agent's
        assert time.monotonic() - began < 3
    app.do("act", "click", ref="Back")
    t.join(5)
    assert out["changed"] is False and time.monotonic() - began < 5 and app.pressed[-1] == "Back"


def test_a_watch_ends_with_the_lease(app):
    app.look()
    threading.Timer(0.1, lambda: app.s.gw.leases.panic("panic key")).start()
    with pytest.raises(E.GatewayError) as e:
        app.do("watch", 20)
    assert e.value.code in ("lease_revoked", "paused")


def test_a_picture_of_the_screen_never_stands_in_for_the_windows_own(app, monkeypatch):
    """What covers the window is the person's."""
    app.look()
    del app.s._snap
    screen = Image.new("RGB", (100, 100), "red")
    monkeypatch.setattr(service, "masked", lambda scope, bounds, take: take(bounds))
    monkeypatch.setattr(service, "capture_rects", lambda scope: [])
    monkeypatch.setattr(service.capture, "window_image", lambda hwnd, rect: None)
    monkeypatch.setattr(service.capture, "grab", lambda rect: screen)
    assert app.s._snap(app.scope) is screen  # for comparing
    app.show(control(3, "Done", "Text"))
    out = app.do("watch", 0.05, picture=True)
    assert names(out) == ["Done"] and "picture" not in out and "areas" not in out["changes"]


# -- the setting, and the tools ---------------------------------------------------------------------------

def test_it_can_be_switched_off(app):
    app.look()
    app.settings.live = False
    reads = app.reads
    app.on["Next"] = lambda: app.show(control(3, "Finish"))
    assert "changes" not in app.do("act", "click", ref="Next") and app.reads == reads
    for name, args in (("watch", (0,)), ("steps", (clicks("Next"),))):
        with pytest.raises(E.SwitchedOff, match="settings page"):
            app.do(name, *args)
    assert app.pressed == ["Look", "Next"]


def test_a_window_that_is_slow_to_read_holds_no_action_up(app):
    def slow(hwnd, timeout_s=3.0):
        app.reads += 1
        raise RuntimeError("it takes too long")

    service.uia.read_all = slow
    for _ in range(5):
        assert app.do("act", "click", ref="Back")["ok"]
    assert app.reads == 1
    live.SLOW_S = 0
    app.s.refs(app.lease).slow.clear()
    app.do("act", "click", ref="Back")
    assert app.reads > 1  # it gets another chance later


def test_all_windows_together_take_no_longer_than_one(app):
    given = []

    def slowly(hwnd, timeout_s=3.0):
        given.append(timeout_s)
        time.sleep(0.05)
        return []

    service.uia.read_all = slowly
    app.titles = {n: f"Window {n}" for n in range(20)} | {MAIN: "App"}
    looked = app.s._look(app.lease, False, 0.2)
    assert len(given) < 10 and given == sorted(given, reverse=True) and looked.unread and max(given) <= 0.2


def test_a_watch_that_leaves_the_picture_out_takes_none(app):
    app.look()
    app.s._snap = lambda scope: pytest.fail("no picture is needed")
    assert not app.do("watch", 0.05, pixels=False)["changed"]


def test_a_wrong_call_of_the_tools_is_answered(daemon):  # noqa: F811
    d, port, token = daemon
    d.gw.checks = ok_checks()
    d.gw.scope_factory = lambda spec: FakeScope(owned=[int(spec.split(":")[1])])
    key = call(port, token, "take_scope", {"scope": "window:16"})["session"]
    out = call(port, token, "steps", {"session": key, "steps": [{"action": "click", "x": 1}, {"action": "nope"}]})
    assert out["error"]["code"] == "bad_request" and "step 2" in out["error"]["message"]
    out = call(port, token, "watch", {"session": key})
    assert out["error"]["code"] == "look_first"
    assert json.dumps(out)
