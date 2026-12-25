"""Marks: where they go, when the person sees them, what they need for that, and what a recording keeps of them."""

import sys
import time
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from test_mcp_server import call, daemon  # noqa: E402, F401
from test_several import Team  # noqa: E402
from test_sharing import Agent  # noqa: E402

from overshoulder import badge, brand  # noqa: E402
from overshoulder import painter as pt  # noqa: E402
from overshoulder import settings as st  # noqa: E402
from overshoulder.driver.windows import Rect  # noqa: E402
from overshoulder.gateway import errors as E  # noqa: E402
from overshoulder.gateway import marks as mk  # noqa: E402
from overshoulder.gateway import policy  # noqa: E402
from overshoulder.gateway.core import Target  # noqa: E402
from overshoulder.gateway.guard import widened_settings  # noqa: E402
from overshoulder.gateway.onscreen import Taken, View  # noqa: E402
from overshoulder.layer import Layer  # noqa: E402

SIZE, FIELD, NOTE = (800, 600), Rect(100, 100, 300, 130), (200, 50)


def placed(kind="text", at=FIELD, note=NOTE, scale=1.0, **kw):
    parts = {p["kind"]: p for p in mk.layout(kind, at, SIZE, scale, note, **kw)}
    return parts, Rect(*parts["note"]["rect"]) if note else None


# -- where they go ------------------------------------------------------------------------------------

@pytest.mark.parametrize("at, where", [
    (FIELD, "under"), (Rect(100, 560, 300, 590), "over"), (Rect(100, 20, 300, 580), "right"),
    (Rect(500, 20, 790, 580), "left"), (Rect(0, 0, 800, 600), "inside")])
def test_a_note_lies_beside_its_control_and_in_the_window(at, where):
    _, note = placed(at=at)
    side = {"under": note.top >= at.bottom, "over": note.bottom <= at.top, "right": note.left >= at.right,
            "left": note.right <= at.left, "inside": note.intersect(at) == note}
    assert side[where] and note.intersect(Rect(0, 0, *SIZE)) == note and (note.width, note.height) == NOTE


def test_a_box_goes_around_and_an_arrow_points_at_its_control():
    parts, note = placed("box")
    assert parts["box"]["rect"] == [94, 94, 306, 136] and note.top == 144
    parts, note = placed("arrow")
    (x, y), tail = parts["arrow"]["head"], parts["arrow"]["tail"]
    assert FIELD.left < x < FIELD.right and FIELD.bottom < y < FIELD.bottom + 5 and tail[1] > y
    assert note.contains(tail[0] + 1, tail[1])


@pytest.mark.parametrize("kind", mk.KINDS)
def test_none_comes_near_a_button_that_decides_something(kind):
    beside = Rect(310, 100, 390, 130)  # closer to the field than NEAR
    with pytest.raises(E.MarkRefused, match="too close to '(Pay now|OK|Yes|Send)'"):
        placed(kind, decisive=[("Pay now", beside), ("OK", Rect(10, 100, 90, 130)), ("Yes", Rect(100, 40, 300, 70)),
                               ("Send", Rect(100, 160, 300, 190))])


def test_a_note_goes_to_the_side_where_no_such_button_is():
    pay = Rect(100, 180, 300, 210)
    _, note = placed(decisive=[("Pay", pay)])
    assert note.bottom <= FIELD.top
    far = mk._grown(pay, mk.NEAR)
    assert note.intersect(far).empty
    _, note = placed(at=Rect(100, 100, 300, 130), scale=2.0, decisive=[("Pay", Rect(100, 235, 300, 260))])
    assert note.bottom <= FIELD.top  # at twice the scale twice as far


def test_without_room_it_is_refused_and_another_mark_is_left_free():
    with pytest.raises(E.MarkRefused, match="no room"):
        mk.layout("text", Rect(0, 0, 190, 50), (190, 50), 1.0, NOTE)
    _, first = placed()
    _, second = placed(taken=[first])
    assert second.intersect(first).empty
    corner = {tuple(placed("number", note=None, taken=t)[0]["number"]["at"]) for t in ((), [Rect(290, 90, 320, 110)])}
    assert corner == {(300, 100), (100, 100)}


# -- how they look ------------------------------------------------------------------------------------

def test_the_picture_holds_only_the_marks():
    parts = [{"kind": "box", "rect": [94, 94, 306, 136], "place": 1},
             {"kind": "note", "rect": [94, 144, 94 + 200, 194], "place": 1, "name": "agent 2", "text": "Look here"}]
    img, at = pt.draw(SIZE, parts, 1.0)
    assert at == (94, 94) and img.size == (212, 100)
    assert img.getpixel((0, 0))[:3] == (0xa2, 0x1c, 0xaf) and img.getpixel((50, 20)) == (0, 0, 0, 0)  # seen through
    assert img.getpixel((2, 60))[:3] == (0xa2, 0x1c, 0xaf) and img.getpixel((180, 95))[:3] == (0x11, 0x18, 0x27)


def test_a_spotlight_dims_all_but_its_control():
    img, at = pt.draw(SIZE, [{"kind": "light", "rect": [92, 92, 308, 138]}], 1.0)
    assert (at, img.size) == ((0, 0), SIZE) and img.getpixel((200, 110))[3] == 0
    r, g, b, alpha = img.getpixel((500, 500))
    assert alpha == pt.DIM and max(r, g, b) <= alpha  # its colours are multiplied by the opacity already


def test_a_long_note_is_wrapped_and_a_long_word_parted():
    wide = pt.note_size("agent 1", "x" * mk.TEXT_LEN, 1.0)
    assert wide[0] <= pt.NOTE_W + 40 and wide[1] > pt.note_size("agent 1", "short", 1.0)[1]


# -- while they are shown -----------------------------------------------------------------------------

class Painted:
    """Takes the place of the process that draws."""

    def __init__(self):
        self.windows, self.fault, self.n = [], "", 0

    def show(self, windows):
        self.windows, self.n = windows, self.n + 1
        return self.n

    def wait(self, n, timeout):
        return True

    def is_clear(self):
        return not self.windows

    def can_see(self, hwnd):
        return any(x["hwnd"] == hwnd for x in self.windows)

    @property
    def kinds(self):
        return [p["kind"] for x in self.windows for p in x["parts"]]


class Scene:
    """One window with a field in it, and what an agent marks there."""

    def __init__(self, monkeypatch):
        self.now, self.frame, self.field, self.buttons = 1000.0, Rect(50, 50, 850, 650), Rect(150, 150, 350, 180), []
        self.seen = self.answers = self.may = True
        self.searches = 0
        clock = SimpleNamespace(monotonic=lambda: self.now, time=lambda: self.now, sleep=time.sleep)
        monkeypatch.setattr(mk, "time", clock)
        monkeypatch.setattr(mk.Marks, "_run", lambda self: None)
        self.painted = Painted()
        self.marks = mk.Marks(self.painted, lambda m: self.may, self.find, SimpleNamespace(
            frame=lambda hwnd: self.frame, on_screen=lambda hwnd: self.seen, answers=lambda hwnd: self.answers,
            scale=lambda frame: 1.0, at=lambda x, y: 7, view=lambda hwnd, frame, near: self.picture))
        self.picture, self.near = None, None

    def find(self, hwnd, near, drawn):
        self.searches += 1
        self.near = near
        if isinstance(self.buttons, Exception):
            raise self.buttons
        return self.buttons

    def where(self):
        if isinstance(self.field, Exception):
            raise self.field
        return self.field

    def add(self, kind="box", lease="a", text="", **kw):
        mark = mk.Mark(lease, kind, 7, "agent 1", 0, self.where, lambda: self.frame, text=text, **kw)
        self.marks.add(mark)
        return mark

    def tick(self, seconds=0.2):
        self.now += seconds
        self.marks.look()
        return self.painted.kinds


@pytest.fixture
def scene(monkeypatch):
    return Scene(monkeypatch)


def test_a_mark_follows_its_control(scene):
    scene.add(text="Look")
    assert scene.painted.windows == [{"hwnd": 7, "size": [800, 600], "scale": 1.0, "parts": [
        {"kind": "box", "rect": [94, 94, 306, 136], "place": 0},
        {"kind": "note", "rect": scene.painted.windows[0]["parts"][1]["rect"], "place": 0, "name": "agent 1",
         "text": "Look"}]}]
    scene.frame, scene.field = Rect(150, 50, 950, 650), Rect(250, 150, 450, 180)  # the whole window has moved
    assert scene.tick() == ["box", "note"] and scene.painted.windows[0]["parts"][0]["rect"][:2] == [94, 94]
    scene.field = Rect(250, 250, 450, 280)
    assert scene.tick() == []  # while it moves
    assert scene.tick() == ["box", "note"] and scene.painted.windows[0]["parts"][0]["rect"][:2] == [94, 194]
    scene.frame = Rect(150, 50, 850, 650)
    assert scene.tick() == [] and scene.tick() == ["box", "note"] and scene.painted.windows[0]["size"] == [700, 600]


def test_it_hides_while_its_control_cannot_be_seen_and_goes_with_it(scene):
    mark = scene.add()
    shown, scene.field = scene.field, None  # scrolled away
    assert scene.tick() == [] and scene.tick() == [] and scene.marks.of("a") == [mark]
    scene.field = shown
    assert scene.tick() == [] and scene.tick() == ["box"]
    scene.field = RuntimeError("gone")
    assert scene.tick() == [] and scene.marks.of("a") == []


@pytest.mark.parametrize("what", ["seen", "answers", "may"])
def test_it_hides_while_the_window_is_away_or_busy_or_it_may_not_be_shown(scene, what):
    scene.add()
    setattr(scene, what, False)
    assert scene.tick() == [] and len(scene.marks.of("a")) == 1
    setattr(scene, what, True)
    assert scene.tick() == ["box"]


def test_it_goes_after_two_minutes_or_when_it_may_not_stay(scene):
    scene.add()
    assert scene.tick(mk.LIFE_S - 1) == ["box"] and scene.tick(2) == [] and not scene.marks.of("a")
    scene.add()
    scene.may = None
    assert scene.tick() == [] and not scene.marks.of("a")
    with pytest.raises(E.MarkRefused, match="this window any more"):
        scene.add()
    assert not scene.painted.windows and not scene.marks.of("a")


def test_an_agent_has_five_at_most(scene):
    ids = [scene.add("text", text=str(n)).id for n in range(mk.MOST)]
    with pytest.raises(E.MarkRefused, match="5 marks, which is the most"):
        scene.add()
    assert scene.add(lease="b").id and scene.marks.remove("b", ids[0]) == 0  # nobody clears those of another
    assert scene.marks.remove("a", ids[0]) == 1 and scene.add().id not in ids


def test_a_button_that_comes_up_beside_it_hides_it(scene):
    scene.add()
    scene.buttons = [("Send", Rect(360, 150, 440, 180))]
    assert scene.tick(mk.LOOK_S + 0.1) == [] and len(scene.marks.of("a")) == 1
    scene.buttons = []
    assert scene.tick(mk.LOOK_S + 0.1) == ["box"]
    scene.buttons = RuntimeError("it says nothing")
    assert scene.tick(mk.LOOK_S + 0.1) == []


def test_where_the_buttons_cannot_be_told_there_is_no_mark(scene):
    scene.buttons = RuntimeError("it says nothing")
    with pytest.raises(E.MarkRefused, match="it says nothing"):
        scene.add()
    assert not scene.marks.of("a")


def test_a_slow_window_is_searched_less_often(scene):
    def slow(hwnd, near, drawn, find=scene.find):
        scene.now += 1
        return find(hwnd, near, drawn)

    scene.marks._find = slow
    scene.add()
    for _ in range(19):
        scene.tick()
    assert scene.searches == 1
    scene.tick(0.4)
    assert scene.searches == 2


def test_a_window_that_looks_the_same_is_not_searched_again_and_again(scene):
    from PIL import Image
    scene.picture = Image.new("RGB", (400, 300), "white")
    scene.add()
    for _ in range(20):
        scene.tick(0.4)
    assert scene.searches == 1 and scene.near == Rect(50, 50, 474, 304)  # only what is near the field counts
    scene.picture = scene.picture.copy()
    scene.picture.paste("black", (100, 100, 102, 130))  # the text cursor
    scene.tick(mk.LOOK_S)
    assert scene.searches == 1
    scene.picture.paste("black", (100, 100, 140, 120))
    scene.buttons = [("Send", Rect(360, 150, 440, 180))]
    assert scene.tick(mk.LOOK_S) == [] and scene.searches == 2
    scene.tick(mk.SEARCH_S)
    assert scene.searches == 3


def test_what_a_new_mark_finds_goes_for_the_others_too(scene):
    scene.add()
    scene.buttons = [("Send", Rect(360, 150, 440, 180))]
    with pytest.raises(E.MarkRefused, match="too close to 'Send'"):
        scene.add("spotlight")
    assert not scene.painted.windows and len(scene.marks.of("a")) == 1
    scene.buttons = []
    assert scene.tick(mk.LOOK_S) == ["box"]
    scene.buttons = RuntimeError("it says nothing")
    with pytest.raises(E.MarkRefused, match="it says nothing"):
        scene.add()
    assert not scene.painted.windows


def test_a_slow_look_shows_none_beyond_its_time(scene):
    scene.add()
    scene.now += mk.LIFE_S - 0.5

    def slow(hwnd, near, drawn):
        scene.now += 1
        return []

    scene.marks._find = slow
    assert scene.tick(0) == []


def test_a_question_hides_them_all_at_once(scene):
    mark = scene.add()
    with scene.marks.hushed():
        assert not scene.painted.windows and "question" in scene.marks.unseen(mark) and scene.tick() == []
    assert not scene.painted.windows  # what was there before the question need not be there now
    assert scene.tick() == ["box"] and scene.marks.unseen(mark) == ""


def test_the_agent_hears_why_it_is_not_seen(scene):
    mark = scene.add()
    scene.marks._screen.at = lambda x, y: 9
    assert "covers it" in scene.marks.unseen(mark)
    scene.painted.fault = "no picture"
    assert "no picture" in scene.marks.unseen(mark)
    scene.seen = False
    assert "minimised" in scene.marks.unseen(mark)


def test_the_two_seconds_between_searches_do_not_hold_after_the_window_has_changed(scene):
    scene.add()
    scene.buttons, scene.frame = [("Pay", Rect(360, 150, 440, 180))], Rect(50, 50, 750, 650)
    assert scene.tick() == [] and scene.tick() == [] and scene.searches == 2


def test_a_place_is_looked_at_now_and_then_and_at_once_when_the_window_has_changed(scene):
    scene.add(every=60.0)
    scene.field = None
    assert scene.tick() == ["box"]  # each look takes a picture of the window
    scene.frame = Rect(50, 50, 750, 650)
    assert scene.tick() == [] and scene.tick() == []


# -- what decides something -----------------------------------------------------------------------------

@pytest.mark.parametrize("name, yes", [
    ("&Pay", True), ("Send", True), ("OK", True), ("Yes", True), ("Delete all", True), ("Save", False), ("Next", False),
    ("Folder", False), ("", False)])
def test_what_decides_something(name, yes):
    assert policy.decides(name) is yes


def test_a_drawn_button_is_read_from_the_picture(monkeypatch):
    from PIL import Image

    from overshoulder.driver import capture, ocr
    img, blank = Image.new("RGB", (300, 200), "white"), Image.new("RGB", (300, 200))
    said = [SimpleNamespace(text=t, box=Rect(100, y, 140, y + 10)) for t, y in (
        ("P ay", 50), ("Name", 80), ("Please send us what you think of this page", 110))]
    places = [mk.uia.Place(Rect(1000, 0, 1300, 200), ("App",), False, False),
              mk.uia.Place(Rect(1001, 1, 1009, 9), ("Send",), True, True),
              mk.uia.Place(Rect(1100, 80, 1140, 90), (), False, True),
              mk.uia.Place(Rect(1200, 0, 1205, 5), ("Next",), True, True)]
    monkeypatch.setattr(mk.uia, "places", lambda hwnd: places)
    monkeypatch.setattr(mk.w, "frame_bounds", lambda hwnd: Rect(1000, 0, 1300, 200))
    monkeypatch.setattr(capture, "window_image", lambda hwnd, rect: img)
    monkeypatch.setattr(capture, "printed_image", lambda hwnd, rect: blank)
    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr, "read", lambda picture, scale: picture)
    monkeypatch.setattr(ocr, "phrases", lambda picture: said if picture.getpixel((0, 0))[0] else [])
    near, sent, pays = Rect(1000, 0, 1300, 200), ("Send", Rect(1001, 1, 1009, 9)), ("P ay", Rect(1090, 40, 1150, 70))
    assert mk.deciding(7, near, True) == [sent, pays] == mk.deciding(7, near, False)  # drawn beside a control
    assert mk.deciding(7, near, False, reads=False) == [sent]
    with pytest.raises(RuntimeError, match="settings page"):
        mk.deciding(7, near, True, reads=False)
    monkeypatch.setattr(ocr, "available", lambda: False)
    with pytest.raises(RuntimeError, match="read text"):
        mk.deciding(7, near, True)
    monkeypatch.setattr(ocr, "available", lambda: True)
    places.append(mk.uia.Place(Rect(1095, 45, 1145, 65), ("Pay attention",), False, True))  # a text, and no button
    assert mk.deciding(7, near, False) == [sent] and mk.deciding(7, near, True) == [sent, pays]
    places.append(mk.uia.Place(Rect(1096, 46, 1144, 64), (), True, False))  # a button that doesn't say its name
    assert mk.deciding(7, near, False) == [sent, pays]
    places.insert(1, mk.uia.Place(near, ("Page",), False, True))  # in a page everything is told
    places.pop()
    monkeypatch.setattr(ocr, "read", None)
    assert mk.deciding(7, near, False) == [sent]


# -- what a recording keeps -----------------------------------------------------------------------------

def test_a_recording_keeps_them_as_items_of_its_layer(scene, tmp_path):
    started = scene.now
    scene.add("number", number=3, text="Look")
    scene.add("spotlight", lease="b")
    scene.tick(5)
    scene.field = Rect(150, 250, 350, 280)
    for _ in range(3):
        scene.tick(1)
    items = mk.layer_items(scene.marks.shown_of("a"), started + 2, started + 30)
    assert [(x["kind"], x["t0"], x["t1"]) for x in items] == [
        ("badge", 0, 4.0), ("text", 0, 4.0), ("badge", 5.0, 6.0), ("text", 5.0, 6.0)]
    assert items[0]["at"] == [300, 100] and items[0]["color"] == brand.AGENT_BLUE and items[1]["text"] == "Look"
    layer = Layer.for_recording(tmp_path)
    assert [layer.add(x)["id"] for x in items] == ["a1", "a2", "a3", "a4"]
    assert mk.layer_items(scene.marks.shown_of("b"), started, started + 30)[0]["kind"] == "spotlight"
    assert scene.marks.shown_of("a") == []


def test_a_mark_that_was_away_for_a_moment_stays_in_one_piece():
    span = {"id": "m1", "parts": [{"kind": "box", "rect": [1, 2, 3, 4], "place": 0}], "at": [10, 20]}
    items = mk.layer_items([{**span, "t0": 1.0, "t1": 2.0}, {**span, "t0": 2.3, "t1": 4.0},
                            {**span, "t0": 6.0, "t1": 7.0}], 0.0, 6.5)
    assert [(x["t0"], x["t1"]) for x in items] == [(1.0, 4.0), (6.0, 6.5)] and items[0]["rect"] == [11, 22, 13, 24]


# -- what they need, and what ends them -------------------------------------------------------------------

@pytest.fixture
def team(tmp_path, monkeypatch):
    team = Team(tmp_path)
    team.scene, team.asked, team.answer = Scene(monkeypatch), [], True
    team.g.marks = mk.Marks(team.scene.painted, team.g._may_show, team.scene.find, team.scene.marks._screen)

    def ask(request):
        team.asked.append((request["kind"], request["client"], list(team.scene.painted.windows)))
        return team.answer

    team.g.approver = policy.CallbackApprover(ask)
    return team


def show(agent, kind="box", at=(20, 20)):
    team, lease = agent.team, agent.now

    def perform(target, params):
        mark = mk.Mark(lease.id, kind, 1, lease.label, lease.place, team.scene.where, lease.scope.bounds)
        team.g.marks.add(mark)
        return {"id": mark.id}

    with team.g.turn:
        return team.g.run(team.token, lease.id, "mark", perform, target=Target("point", x=at[0], y=at[1]),
                          params={"kind": kind, "text": "secret"}, read_only=True)


@pytest.fixture
def two(team):
    one, other = Agent(team), Agent(team)
    one.take()
    other.take(watch=True)
    return one, other


def test_each_agent_is_allowed_marks_once_also_one_that_only_watches(team, two):
    one, other = two
    assert show(one)["ok"] and show(one)["ok"] and show(other)["ok"]
    assert [x[:2] for x in team.asked] == [("marks", "agent 1"), ("marks", "agent 2")]
    assert team.asked[1][2] == []  # none shows beside a question
    team.g.marks.look()
    assert team.scene.painted.kinds == ["box"] * 3
    assert "pointer" not in one.now.meta
    rows = team.g.log.path.read_text(encoding="utf-8")
    assert '"action": "mark"' in rows and "secret" not in rows


def test_who_clears_them_clears_also_what_was_just_asked_for(team, two):
    one, other = two
    show(one)
    key = Taken.key(one.now.scope)
    team.g.approver = policy.CallbackApprover(lambda request: team.g.clear_marks(key))
    with pytest.raises(E.MarkRefused, match="just cleared"):
        show(other)
    assert not team.scene.painted.windows and not other.now.meta.get("may_mark")


def test_after_a_no_there_is_no_mark(team, two):
    team.answer = False
    with pytest.raises(E.ApprovalDenied):
        show(two[0])
    assert not team.scene.painted.windows and not two[0].now.meta.get("may_mark")


def test_the_badge_clears_them_and_the_agent_has_to_ask_again(team, two):
    one, other = two
    show(one), show(one), show(other)
    view = team.g.shown()[0]
    assert (view.button, view.clear) == ("Take over", "Clear 3 marks")
    team.g.badge_pressed(View(**{**view.__dict__, "button": view.clear}))
    assert not team.scene.painted.windows and team.g.shown()[0].clear == ""
    assert one.now and not team.g.taken  # nothing else has happened
    show(one)
    assert len(team.asked) == 3 and team.g.shown()[0].clear == "Clear 1 mark"
    assert "marks_cleared" in team.g.log.path.read_text(encoding="utf-8")


@pytest.mark.parametrize("end", ["release", "panic", "take over", "hand over", "revoke"])
def test_they_go_with_what_the_agent_had(team, two, end):
    one, other = two
    show(one)
    assert team.scene.painted.windows
    if end == "release":
        team.g.release(team.token, one.now.id)
    elif end == "panic":
        team.g.panic()
    elif end == "take over":
        team.g.take_over("window:1")
    elif end == "hand over":
        one.take(watch=True)
        other.take()
    else:
        team.g.leases.revoke("its time is over")
    assert not team.scene.painted.windows and not any(a.meta.get("may_mark") for a in team.g.leases.all())


def test_they_can_be_turned_off(team, two):
    show(two[0])
    team.settings.marks = False
    team.g.marks.look()
    assert not team.scene.painted.windows
    with pytest.raises(E.Denied, match="settings page"):
        show(two[0])
    assert st.Settings().marks and not st.restrictive().marks
    assert "marks" in widened_settings({"marks": False}, {"marks": True})[0]
    assert not widened_settings({"marks": True}, {"marks": False})


def test_reading_turned_off_leaves_only_controls_to_mark(team):
    team.settings.ocr_enabled = False
    team.g.checks.deciding = lambda hwnd, near, drawn, reads: [reads]
    assert team.g._deciding(1, Rect(0, 0, 9, 9), False) == [False]


# -- the button on the badge ----------------------------------------------------------------------------

def test_the_badge_grows_by_the_button_and_the_rest_stays():
    view = View("k", 1, Rect(0, 0, 900, 600), "works", "agent 1", "clicking Next", 0, "Take over")
    img, button = badge.draw(view)
    more, clear = badge.with_clear(img, "Clear 3 marks")
    assert more.crop((0, 0, *img.size)).tobytes() == img.tobytes() and more.height == img.height
    assert clear.left > button.right and clear.right < more.width
    assert more.getpixel(clear.center()) and badge.with_clear(img, "Clear 3 marks", hot=True)[0] != more


# -- the tool ---------------------------------------------------------------------------------------------

@pytest.fixture
def tool(daemon, monkeypatch):  # noqa: F811
    """mark() as an agent calls it, on a window with one control that UI Automation knows."""
    from test_gateway import ok_checks

    from overshoulder import service

    d, port, token = daemon
    scene = Scene(monkeypatch)
    d.gw.marks = mk.Marks(scene.painted, d.gw._may_show, scene.find, scene.marks._screen)
    d.gw.checks = ok_checks()
    from test_several import scope_of
    d.gw.scope_factory = scope_of
    d.gw.approver = policy.CallbackApprover(lambda request: True)
    monkeypatch.setattr(service.uia, "seen_at", lambda el: (el, scene.where()))
    monkeypatch.setattr(d.svc, "_element_target", lambda lease_id, ref: Target(
        "element", rect=Rect(10, 10, 30, 30), name=ref, control_type="Button", hwnd=7, pid=1, ref=ref))
    monkeypatch.setattr(d.svc, "refs", lambda lease_id: SimpleNamespace(cache={"e1": "Next"}))
    key = call(port, token, "take_scope", {"scope": "window:7"})["session"]
    return lambda **kw: call(port, token, "mark", {"session": key, **kw}), scene


def test_the_tool_marks_a_control_and_clears_it(tool):
    mark, scene = tool
    out = mark(kind="box", ref="e1", text="  Press\nthis ")
    assert (out.get("shown"), out.get("seconds"), out.get("marks")) == (True, 120, [out.get("id")]), out
    assert scene.painted.windows[0]["parts"][1]["text"] == "Press this"
    assert mark(kind="number", ref="e1", number=0)["marks"] == [out["id"], "m2"]
    assert mark(kind="clear", id=out["id"]) == {"cleared": 1, "marks": ["m2"]}
    assert "no mark" in str(mark(kind="clear", id=out["id"]))
    assert mark(kind="clear")["cleared"] == 1 and not scene.painted.windows


@pytest.mark.parametrize("args, why", [
    ({"kind": "laser", "ref": "e1"}, "one of box, arrow"), ({"kind": "text", "ref": "e1"}, "needs text"),
    ({"kind": "box", "ref": "e1", "text": "x" * 81}, "81 characters"), ({"kind": "number", "ref": "e1"}, "0 to 99"),
    ({"kind": "box", "ref": "e1", "number": 1}, "0 to 99"), ({"kind": "arrow", "x": 5}, "needs a ref"),
    ({"kind": "box", "x": 5, "y": 5}, "to_x/to_y")])
def test_the_tool_says_what_is_wrong(tool, args, why):
    mark, scene = tool
    assert why in str(mark(**args)) and not scene.painted.windows
