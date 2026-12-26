"""Windows that an agent works in while the person doesn't see them: what is changed in one and put back, and where
their clicks go meanwhile. Windows' part is a stand-in here. The real one is in test_desktop_focus.py."""

import json
import os
import sys
from types import SimpleNamespace

import pytest

if sys.platform != "win32":
    pytest.skip("Windows-only driver", allow_module_level=True)

from overshoulder.driver import acts, overlay, person, unseen  # noqa: E402
from overshoulder.driver import background as bg  # noqa: E402
from overshoulder.driver import windows as w  # noqa: E402

APP, OTHER, THEIRS, PINNED, MENU = 0x10, 0x20, 0x30, 0x40, 0x50
ORDINARY, TOPMOST = 0x200100, 0x8
AT = (50, 60)


class Desk:
    """A desk with some windows, topmost first, and all that unseen.py asks and does. seen: what was on top at AT, the
    alpha and the style of the app's window whenever the desk was drawn."""

    def __init__(self):
        self.order = [PINNED, THEIRS, OTHER, APP]
        self.style = {PINNED: ORDINARY | TOPMOST, THEIRS: ORDINARY, OTHER: ORDINARY, APP: ORDINARY}
        self.alpha, self.props, self.iconic, self.placed = {}, {}, set(), []
        self.front, self.pid, self.buttons, self.opens = THEIRS, 700, 0, 1  # opens: when asked that many times
        self.owner, self.elsewhere = {}, set()  # those that are not at AT
        self.hook, self.shown = None, []
        self.ignored = 0  # so many calls that move a window do nothing, although they return that they did
        self.happens = lambda: None  # what happens while the window is lifted
        self.seen = []

    def shows(self, h, style=ORDINARY | TOPMOST, owner=APP):
        """The app opens a menu."""
        self.order.insert(0, h)
        self.style[h], self.owner[h] = style, owner
        self.shown.append(h)

    # user32
    def SetWinEventHook(self, first, last, module, proc, pid, thread, flags):
        assert (first, last, pid, flags) == (unseen.EVENT_OBJECT_SHOW, unseen.EVENT_OBJECT_SHOW, 700, 0)
        self.hook = proc
        return 1

    def UnhookWinEvent(self, _):
        self.hook = None

    def MsgWaitForMultipleObjects(self, *_):
        unseen.time.sleep(0.005)
        while self.shown:
            self.hook(None, 0x8002, self.shown.pop(0), 0, 0, 0, 0)

    def PeekMessageW(self, *_):
        return 0

    def GetWindowLongPtrW(self, h, _):
        return self.style[h]

    def SetWindowLongPtrW(self, h, _, style):
        self.style[h] = style

    def GetWindow(self, h, which):
        if which == unseen.GW_OWNER:
            return self.owner.get(h, 0)
        i = self.order.index(h)
        return self.order[i - 1] if i else 0

    def IsWindowVisible(self, h):
        return h in self.order

    def IsIconic(self, h):
        return h in self.iconic

    def SetWindowPos(self, h, after, *more):
        if self.ignored and not more[-1] & unseen.ALONE:
            self.ignored -= 1
            return 1
        self.place(h, after)
        for x in [x for x in self.order if self.owner.get(x) == h]:  # those it owns go with it, and lie over it
            if after in (unseen.HWND_TOPMOST, unseen.HWND_NOTOPMOST):
                self.style[x] = self.style[x] & ~TOPMOST | self.style[h] & TOPMOST
            if not (self.style[x] ^ self.style[h]) & TOPMOST:
                self.order.remove(x)
                self.order.insert(self.order.index(h), x)

    def place(self, h, after):
        self.order.remove(h)
        pinned = [x for x in self.order if self.style[x] & TOPMOST]
        if after == unseen.HWND_TOPMOST:
            self.style[h] |= TOPMOST
            self.order.insert(0, h)
        elif after == unseen.HWND_NOTOPMOST:
            self.style[h] &= ~TOPMOST
            self.order.insert(len([x for x in pinned if x != h]), h)
        elif after == unseen.HWND_BOTTOM:
            self.style[h] &= ~TOPMOST
            self.order.append(h)
        else:
            self.order.insert(self.order.index(after) + 1, h)

    def SetLayeredWindowAttributes(self, h, _, alpha, __):
        self.alpha[h] = alpha
        return 1

    def ShowWindow(self, h, how):
        self.placed.append(how)
        if how == unseen.SW_SHOWMINNOACTIVE:
            self.iconic.add(h)
        elif len(self.placed) >= self.opens:
            self.iconic.discard(h)

    ShowWindowAsync = ShowWindow

    def SetPropW(self, h, name, value):
        self.props[h] = value

    def RemovePropW(self, h, name):
        self.props.pop(h, None)

    def GetAsyncKeyState(self, _):
        self.buttons -= self.buttons > 0
        return 0x8000 * bool(self.buttons)

    # windows.py
    def at(self, x, y):
        return next(h for h in self.order if h not in self.iconic and not self.style[h] & unseen.THROUGH
                    and h not in self.elsewhere)

    def drawn(self, count):
        self.seen.append((self.at(*AT), self.alpha.get(APP, 255), self.style[APP] & unseen.LAYERED))

    def quiet(self):
        """Nothing of it is left."""
        return (self.style[APP], self.alpha.get(APP, 255), self.props) == (ORDINARY, 255, {})


@pytest.fixture
def desk(monkeypatch, tmp_path):
    d = Desk()
    held = SimpleNamespace(ok=True, log=[])

    class Held:
        ok = True

        def __enter__(self):
            held.log.append("held")
            self.ok = held.ok
            return self

        def hand_on(self):
            held.log.append(("handed on", d.at(*AT)))

        def __exit__(self, *exc):
            held.log.append("done")

    d.clicks = held
    monkeypatch.setattr(unseen, "user32", d)
    monkeypatch.setattr(unseen, "HeldClicks", Held)
    monkeypatch.setattr(unseen, "_frames", d.drawn)
    monkeypatch.setattr(unseen, "_is_busy", lambda h: False)
    monkeypatch.setattr(unseen, "WINDOWS", unseen.Windows(tmp_path / unseen.UNSEEN_FILE))
    for name in ("HITTABLE_S", "DRAWS_S", "READY_S", "AGAIN_S"):
        monkeypatch.setattr(unseen, name, 0.0)
    monkeypatch.setattr(unseen, "OPENS_S", 0.05)
    monkeypatch.setattr(unseen, "HELD_BUTTON_S", 0.05)
    for name, does in {"window_at": d.at, "foreground": lambda: d.front, "is_window": lambda h: h in d.order,
                       "is_cloaked": lambda h: False, "pid_of": lambda h: d.pid,
                       "owned_windows": lambda h: [(x, None) for x in d.order if d.owner.get(x) == h],
                       "is_owned_by": lambda h, owner: d.owner.get(h) == owner, "is_menu_of": lambda h, top: False,
                       "window_rect": lambda h: w.Rect(0, 0, 100, 100), "unseen": lambda h: d.props.get(h, 0),
                       "root_owner": lambda h: h, "is_running": lambda pid: False}.items():
        monkeypatch.setattr(unseen.w, name, does)
    monkeypatch.setattr(bg, "_take_turn", lambda: True)

    class Guard:
        def __init__(self, *a):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

    monkeypatch.setattr(bg, "ForegroundGuard", Guard)
    return d


def noted():
    path = unseen.WINDOWS.path
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def test_a_covered_window_is_on_top_for_the_press_without_showing_and_then_back_in_its_place(desk):
    pressed = []

    def down():
        pressed.append((desk.at(*AT), desk.alpha[APP], desk.props[APP], noted()["windows"][0]["hwnd"]))

    unseen.press(APP, *AT, down)
    assert pressed == [(APP, 1, w.LIFTED, APP)]
    assert desk.order == [PINNED, THEIRS, OTHER, APP] and desk.quiet() and noted() is None
    # It was never drawn on top otherwise than transparent, and is opaque only when it is back.
    assert desk.seen == [(APP, 1, unseen.LAYERED), (PINNED, 1, unseen.LAYERED)]


def test_their_clicks_wait_until_they_can_go_to_their_own_window(desk):
    unseen.press(APP, *AT, lambda: desk.clicks.log.append("press"))
    assert desk.clicks.log == ["held", "press", ("handed on", PINNED), "done"]


def test_a_window_that_cannot_be_reached_is_put_back_and_nothing_is_pressed(desk, monkeypatch):
    monkeypatch.setattr(unseen.w, "window_at", lambda x, y: THEIRS)
    with pytest.raises(bg.BackgroundUnsupported, match="can't be reached"):
        unseen.press(APP, *AT, lambda: pytest.fail("pressed"))
    assert desk.order == [PINNED, THEIRS, OTHER, APP] and desk.quiet() and noted() is None
    assert desk.clicks.log[-2:] == [("handed on", PINNED), "done"]


def test_a_press_that_fails_leaves_nothing_behind(desk):
    def refused():
        raise bg.NoAnswer("refused")

    with pytest.raises(bg.NoAnswer):
        unseen.press(APP, *AT, refused)
    assert desk.order == [PINNED, THEIRS, OTHER, APP] and desk.quiet() and noted() is None


@pytest.mark.parametrize("how, why", [
    (lambda d, m: d.owner.update({APP: THEIRS}), "a dialog under it"),
    (lambda d, m: m.setattr(unseen.w, "is_cloaked", lambda h: True), "another desktop"),
    (lambda d, m: d.style.update({APP: ORDINARY | unseen.LAYERED}), "draws it in a way"),
    (lambda d, m: m.setattr(unseen.w, "window_rect", lambda h: w.Rect(0, 0, 10, 10)), "not in the window"),
    (lambda d, m: setattr(d, "buttons", 10**9), "holds a mouse button"),
    (lambda d, m: setattr(d.clicks, "ok", False), "clicks out of it"),
])
def test_what_would_show_or_could_catch_a_click_is_not_lifted(desk, monkeypatch, how, why):
    how(desk, monkeypatch)
    before = dict(desk.style)
    with pytest.raises(bg.BackgroundUnsupported, match=why):
        unseen.press(APP, *AT, lambda: pytest.fail("pressed"))
    assert (desk.style, desk.alpha, desk.order) == (before, {}, [PINNED, THEIRS, OTHER, APP])


def test_an_open_menu_goes_along_unseen_and_is_on_top_again_afterwards(desk):
    """Else no press reached an app like Paint while its size menu or the bar of its text tool is open."""
    desk.shows(MENU)
    desk.elsewhere.add(MENU)
    then = []

    def down():
        then.append((desk.at(*AT), desk.alpha[APP], desk.alpha[MENU], desk.order[:2]))
        assert {x["hwnd"]: x["was"] for x in noted()["windows"]} == {APP: "covered", MENU: "with"}

    unseen.press(APP, *AT, down)
    assert then == [(APP, 1, 1, [MENU, APP])]
    assert desk.order == [MENU, PINNED, THEIRS, OTHER, APP] and desk.quiet() and noted() is None
    assert (desk.style[MENU], desk.alpha[MENU]) == (ORDINARY | TOPMOST, 255)


@pytest.mark.parametrize("before, happens", [
    ([PINNED, THEIRS, OTHER, APP], lambda d: setattr(d, "ignored", 9)),  # on the way back
    ([PINNED, THEIRS, OTHER, APP], lambda d: None),
])
def test_windows_may_say_that_it_moved_a_window_and_not_do_it(desk, before, happens):
    """Then the agent's window would stay on top of theirs."""
    desk.ignored = 3
    pressed = []
    unseen.press(APP, *AT, lambda: (pressed.append(desk.at(*AT)), happens(desk)))
    assert pressed == [APP] and desk.order == before and desk.quiet()


def test_a_window_that_never_gets_on_top_is_not_pressed(desk, monkeypatch):
    monkeypatch.setattr(unseen, "PLACED_S", 0.02)
    monkeypatch.setattr(desk, "SetWindowPos", lambda *a: 1)
    with pytest.raises(bg.BackgroundUnsupported, match="doesn't let it on top"):
        unseen.press(APP, *AT, lambda: pytest.fail("pressed"))
    assert desk.quiet() and desk.order == [PINNED, THEIRS, OTHER, APP]


def test_one_that_is_always_on_top_stays_so(desk):
    desk.style[APP] |= TOPMOST
    desk.order = [PINNED, APP, THEIRS, OTHER]
    unseen.press(APP, *AT, lambda: None)
    assert desk.order == [PINNED, APP, THEIRS, OTHER] and desk.style[APP] == ORDINARY | TOPMOST
    desk.order = [APP, PINNED, THEIRS, OTHER]  # only a menu of its own covers it
    desk.shows(MENU)
    with pytest.raises(bg.BackgroundUnsupported, match="open there"):
        unseen.press(APP, *AT, lambda: None)
    assert desk.order == [MENU, APP, PINNED, THEIRS, OTHER] and desk.style[APP] == ORDINARY | TOPMOST


def test_a_press_is_not_for_what_lies_under_an_open_menu(desk):
    desk.shows(MENU)
    with pytest.raises(bg.BackgroundUnsupported, match="menu or dialog of the app is open there"):
        unseen.press(APP, *AT, lambda: pytest.fail("pressed"))
    assert desk.quiet() and desk.alpha[MENU] == 255


def test_what_they_drag_is_waited_for(desk):
    desk.buttons = 4
    unseen.press(APP, *AT, lambda: None)
    assert desk.buttons == 0 and desk.quiet()


@pytest.mark.parametrize("before, happens, after", [
    # Only a window that is always on top covered it: it stays the first of the others.
    ([PINNED, APP, THEIRS, OTHER], lambda d: None, [PINNED, APP, THEIRS, OTHER]),
    # Meanwhile they went to another window, which stays over it.
    ([PINNED, APP, THEIRS, OTHER], lambda d: (d.order.remove(OTHER), d.order.insert(2, OTHER),
                                              setattr(d, "front", OTHER)), [PINNED, OTHER, APP, THEIRS]),
    # They closed the one it lay under.
    ([PINNED, THEIRS, OTHER, APP], lambda d: d.order.remove(OTHER), [PINNED, THEIRS, APP]),
])
def test_it_goes_back_under_what_they_work_in(desk, before, happens, after):
    desk.order, desk.front = list(before), THEIRS
    unseen.press(APP, *AT, lambda: happens(desk))
    assert desk.order == after and desk.quiet()


# -- minimized windows -----------------------------------------------------------------------------

@pytest.fixture
def small(desk, monkeypatch):
    look = unseen.Windows._look  # called by hand
    monkeypatch.setattr(unseen.Windows, "_look", lambda self: None)
    unseen.WINDOWS._watched = {APP}
    desk.look = lambda: look(unseen.WINDOWS)
    desk.iconic.add(APP)
    return desk


def test_a_minimized_window_opens_for_agents_only_and_is_minimized_again(small):
    assert unseen.WINDOWS.open(APP)
    assert APP not in small.iconic and small.order[-1] == APP and small.placed == [unseen.SW_SHOWNOACTIVATE]
    assert (small.alpha[APP], small.props[APP]) == (1, w.OPEN)
    assert small.style[APP] == ORDINARY | unseen.LAYERED | unseen.THROUGH
    assert noted()["windows"] == [{"hwnd": APP, "pid": 700, "was": "minimized"}]
    assert unseen.WINDOWS.open(APP) and len(small.placed) == 1  # it is open
    unseen.WINDOWS.close(APP)
    assert small.placed[1:] == [unseen.SW_SHOWMINNOACTIVE]
    assert APP in small.iconic and small.quiet() and noted() is None
    unseen.WINDOWS.close(APP)
    assert len(small.placed) == 2


def test_one_that_is_in_view_stays_as_it_is(desk):
    assert not unseen.WINDOWS.open(APP)
    unseen.WINDOWS.close(APP)
    assert desk.quiet() and desk.placed == [] and noted() is None


def test_a_press_in_one_leaves_it_out_of_sight(small):
    unseen.WINDOWS.open(APP)
    unseen.press(APP, *AT, lambda: None)
    assert (small.alpha[APP], small.props[APP], small.order[-1]) == (1, w.OPEN, APP)
    assert small.style[APP] == ORDINARY | unseen.LAYERED | unseen.THROUGH
    assert noted()["windows"][0]["was"] == "minimized"


def test_an_app_that_misses_the_first_call_is_asked_again(small):
    small.opens = 3
    assert unseen.WINDOWS.open(APP) and small.placed == [unseen.SW_SHOWNOACTIVATE] * 3


def test_a_pen_waits_until_a_window_that_has_just_opened_is_ready(small, monkeypatch):
    monkeypatch.setattr(unseen, "READY_S", 0.3)
    unseen.WINDOWS.open(APP)
    pressed = []
    begun = unseen.time.monotonic()
    unseen.press(APP, *AT, lambda: pressed.append(unseen.time.monotonic() - begun))
    unseen.press(APP, *AT, lambda: pressed.append(unseen.time.monotonic() - begun))
    assert 0.25 < pressed[0] < 0.6 and pressed[1] - pressed[0] < 0.2


def test_one_that_does_not_open_stays_minimized(small):
    small.opens = 10**9
    assert not unseen.WINDOWS.open(APP)
    assert small.placed[-1] == unseen.SW_SHOWMINNOACTIVE  # its app may get to the calls only now
    assert APP in small.iconic and small.quiet() and noted() is None


def test_one_whose_app_draws_it_transparent_is_left_alone(small):
    small.style[APP] |= unseen.LAYERED
    assert not unseen.WINDOWS.open(APP) and small.placed == [] and small.alpha == {}


@pytest.mark.parametrize("front, idle, shows", [(APP, 0.1, True), (APP, 30.0, False), (THEIRS, 0.1, False)])
def test_it_shows_when_the_person_opens_it(small, monkeypatch, front, idle, shows):
    """An app may also come in front by itself, while they do nothing. ForegroundGuard looks after that."""
    unseen.WINDOWS.open(APP)
    small.front, turns = front, []
    monkeypatch.setattr(unseen.inp, "person_idle_s", lambda: idle)

    def tick(*_):
        turns.append(1)
        if len(turns) > 4:
            unseen.WINDOWS._open.clear()

    monkeypatch.setattr(small, "MsgWaitForMultipleObjects", tick)
    small.look()
    assert small.hook is None
    assert small.quiet() == shows and len(small.placed) == 1


@pytest.mark.parametrize("ends", ["close", "show"])
def test_a_menu_that_opens_meanwhile_is_not_seen_either(desk, ends):
    desk.iconic.add(APP)
    assert unseen.WINDOWS.open(APP)
    watch = unseen.WINDOWS._watch
    desk.shows(MENU)
    desk.shows(OTHER + 1, owner=OTHER)  # one of another window
    end = unseen.time.monotonic() + 2
    while MENU not in unseen.WINDOWS._with and unseen.time.monotonic() < end:
        unseen.time.sleep(0.005)
    assert (desk.alpha[MENU], desk.props[MENU]) == (1, w.OPEN) and desk.style[MENU] & unseen.THROUGH
    assert noted()["windows"][1] == {"hwnd": MENU, "pid": 700, "was": "with"}
    desk.elsewhere.add(MENU)
    unseen.press(APP, *AT, lambda: None)
    assert (desk.alpha[MENU], desk.props[MENU]) == (1, w.OPEN) and desk.style[MENU] & unseen.THROUGH
    getattr(unseen.WINDOWS, ends)(APP)
    watch.join(2)
    assert not watch.is_alive() and desk.hook is None
    assert desk.quiet() and desk.style[MENU] == ORDINARY | TOPMOST and desk.alpha[MENU] == 255 and noted() is None
    assert desk.alpha.get(OTHER + 1) is None and not unseen.WINDOWS._with


@pytest.mark.parametrize("theirs, hidden", [(THEIRS, True), (APP, False)])
def test_a_menu_without_an_owner_is_taken_for_the_agents_only_while_they_work_in_another_app(small, monkeypatch,
                                                                                             theirs, hidden):
    unseen.WINDOWS.open(APP)
    small.shows(MENU, owner=0)
    monkeypatch.setattr(unseen.w, "is_menu_of", lambda h, top: (h, top) == (MENU, APP))
    monkeypatch.setattr(unseen.w, "app_pid", lambda h: 700 if h == APP else 1)
    small.front = theirs
    unseen.WINDOWS._goes_along(MENU)
    assert (MENU in small.props) == hidden


def test_the_watchdog_puts_back_what_a_gateway_left(small, monkeypatch):
    unseen.WINDOWS.open(APP)
    small.style[OTHER] |= unseen.LAYERED | TOPMOST | bg.WS_EX_NOACTIVATE  # it ended in the middle of a press
    small.alpha[OTHER], small.props[OTHER] = 1, w.LIFTED
    small.shows(MENU, owner=OTHER)
    unseen._fade(MENU, w.LIFTED)
    unseen.WINDOWS.lifts(OTHER, [MENU])
    path = unseen.WINDOWS.path
    monkeypatch.setattr(unseen.w, "is_running", lambda pid: pid == os.getpid())
    assert unseen.put_back(path) == 0 and small.alpha[APP] == 1  # it still runs
    monkeypatch.setattr(unseen.w, "is_running", lambda pid: False)
    assert unseen.put_back(path) == 2 and not path.exists()
    assert APP in small.iconic and small.quiet() and small.alpha[OTHER] == 255 and small.style[OTHER] == ORDINARY
    assert small.order.index(OTHER) > small.order.index(THEIRS) and small.alpha[MENU] == 255
    assert unseen.put_back(path) == 0


def test_a_handle_that_belongs_to_another_program_by_now_is_left_alone(small):
    unseen.WINDOWS.open(APP)
    small.pid = 701
    assert unseen.put_back(unseen.WINDOWS.path) == 0 and small.alpha[APP] == 1


def test_a_torn_note_is_no_note(tmp_path):
    path = tmp_path / unseen.UNSEEN_FILE
    path.write_text('{"gateway": 5, "wind', encoding="utf-8")
    assert unseen.put_back(path) == 0


# -- what lies over the agent's window --------------------------------------------------------------

def test_badge_and_outline_are_not_shown_for_a_window_that_is_out_of_sight(monkeypatch):
    monkeypatch.setattr(overlay, "user32", SimpleNamespace(IsWindowVisible=lambda h: 1, IsIconic=lambda h: 0))
    monkeypatch.setattr(overlay.w, "is_cloaked", lambda h: False)
    for state, shown in ((0, True), (w.LIFTED, True), (w.OPEN, False)):
        monkeypatch.setattr(overlay.w, "unseen", lambda h, state=state: state)
        assert overlay.on_screen(APP) == shown
    monkeypatch.setattr(overlay.w, "unseen", lambda h: w.LIFTED)
    overlay.put_over(OTHER, APP)  # no call of Windows' that would move it


# -- their clicks ----------------------------------------------------------------------------------

DOWN, UP, WHEEL, SIDE = 0x201, 0x202, 0x20A, 0x20B


def test_clicks_wait_in_their_order_and_pass_afterwards(monkeypatch):
    sent, clicks = [], person.HeldClicks()

    def hand_on(events, now):
        sent.append(events)
        if len(sent) == 1:  # they let the button go while it is sent on
            assert clicks.hold(UP, 5, 6, 0, 0)

    monkeypatch.setattr(person, "hand_on", hand_on)
    assert clicks.hold(DOWN, 5, 6, 0, 0) and clicks.hold(WHEEL, 5, 6, 120 << 16, 0)
    assert not clicks.hold(DOWN, 1, 1, 0, person.inp.OURS) and not clicks.hold(DOWN, 1, 1, 0, person.HANDED_ON)
    assert not clicks.hold(person.WM_MOUSEMOVE, 1, 1, 0, 0)
    clicks.hand_on()
    assert sent == [[(DOWN, 5, 6, 0), (WHEEL, 5, 6, 120 << 16)], [(UP, 5, 6, 0)]]
    assert not clicks.hold(DOWN, 5, 6, 0, 0)
    clicks.hand_on()
    assert len(sent) == 2


def test_a_click_that_waits_is_no_step_into_the_agents_window(monkeypatch):
    """Windows shows it to acts.py all the same, and again when it is handed on."""
    raw = acts.RAWINPUT()
    raw.body.mouse.buttons = 1
    monkeypatch.setattr(acts, "user32", SimpleNamespace(GetCursorPos=lambda at: 1))
    monkeypatch.setattr(acts.w, "window_at", lambda x, y: APP)
    for state in (0, w.LIFTED, w.OPEN):
        monkeypatch.setattr(acts.w, "unseen", lambda h, state=state: state)
        assert acts.window_of(raw) == (0 if state else APP)


@pytest.mark.parametrize("left_handed", [False, True])
def test_what_is_handed_on_is_what_they_did_and_the_pointer_stays_where_it_is_now(monkeypatch, left_handed):
    sent = []
    monkeypatch.setattr(person, "user32", SimpleNamespace(
        GetSystemMetrics=lambda which: which == person.SM_SWAPBUTTON and left_handed,
        SendInput=lambda n, arr, size: sent.extend((e.mi.dx, e.mi.dy, e.mi.mouseData, e.mi.dwFlags & 0x1FFE,
                                                    e.mi.dwExtraInfo) for e in arr)))
    monkeypatch.setattr(person.inp, "_virtual_screen", lambda: (0, 0, 65536, 65536))
    person.hand_on([(DOWN, 5, 6, 0), (WHEEL, 5, 6, 0xFF88 << 16), (SIDE, -3, 70000, 2 << 16)], (9, 9))
    ours = person.HANDED_ON
    assert sent == [(5, 6, 0, 0x8 if left_handed else 0x2, ours), (5, 6, 0xFFFFFF88, 0x800, ours),
                    (0, 65535, 2, 0x80, ours), (9, 9, 0, 0, ours)]
    assert not person.is_ours(ours)
