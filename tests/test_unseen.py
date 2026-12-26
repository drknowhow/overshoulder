"""Windows that an agent works in while the person doesn't see them: what is changed in one and put back, and where
their clicks go meanwhile. Windows' part is a stand-in here. The real one is in test_desktop_focus.py."""

import os
import sys
import threading
from types import SimpleNamespace

import pytest

if sys.platform != "win32":
    pytest.skip("Windows-only driver", allow_module_level=True)

from overshoulder.driver import acts, overlay, person, unseen  # noqa: E402
from overshoulder.driver import background as bg  # noqa: E402
from overshoulder.driver import windows as w  # noqa: E402

APP, OTHER, THEIRS, PINNED, MENU, SHELL = 0x10, 0x20, 0x30, 0x40, 0x50, 0x60
ORDINARY, TOPMOST = 0x200100, 0x8
AT = (50, 60)
SCREEN = w.Rect(0, 0, 200, 100)


class Alpha(dict):
    """That of a window is 255 until somebody sets it."""

    def __missing__(self, _):
        return 255


class Desk:
    """A desk with some windows, topmost first, and all that unseen.py asks and does. seen: what was on top at AT, the
    alpha and the style of the app's window whenever the desk was drawn."""

    def __init__(self):
        self.order = [PINNED, THEIRS, OTHER, APP]
        self.style = {PINNED: ORDINARY | TOPMOST, THEIRS: ORDINARY, OTHER: ORDINARY, APP: ORDINARY}
        self.alpha, self.props, self.iconic, self.placed = Alpha(), {}, set(), []
        self.front, self.pid, self.buttons, self.opens = THEIRS, 700, 0, 1  # opens: when asked that many times
        self.owner, self.elsewhere = {}, set()  # those that are not at AT
        self.hook, self.shown = None, []
        self.place_of, self.kind = {}, {APP: "Paint", MENU: unseen.MENU}  # if not on the whole screen, and the class
        self.cloaked, self.shaped = set(), set()  # on another desktop, and with a shape of its own
        self.ignored = 0  # so many calls that move a window do nothing, although they return that they did
        self.seen = []
        self.busy = False  # the app: then what waits for it may not be called
        self.gateways = {os.getpid()}  # those that run

    def shows(self, h, style=ORDINARY | TOPMOST, owner=APP):
        """The app opens a menu."""
        self.order.insert(0, h)
        self.style[h], self.owner[h] = style, owner
        self.shown.append(h)

    def shown_windows(self, also_cloaked=False):
        return [(h, w.Rect(0, 0, 0, 0) if h in self.iconic else self.place_of.get(h, SCREEN)) for h in self.order
                if also_cloaked or h not in self.cloaked]

    # user32
    def GetWindowRgnBox(self, h, _):
        return 3 * (h in self.shaped)

    def GetSystemMetrics(self, which):
        return {78: SCREEN.right, 79: SCREEN.bottom}.get(which, 0)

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
        assert not self.busy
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
        assert not self.busy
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
                    and h not in self.elsewhere and self.alpha[h])

    def mark(self, h):
        return self.props.get(h, 0) >> 8, self.props.get(h, 0) & 0xFF

    def state(self, h):
        return self.mark(h)[1] & 0xF

    def until(self, what):
        end = unseen.time.monotonic() + 2
        while not what() and unseen.time.monotonic() < end:
            unseen.time.sleep(0.005)
        assert what()

    def drawn(self, count):
        self.seen.append((self.at(*AT), self.alpha[APP], self.style[APP] & unseen.LAYERED))

    def quiet(self):
        """Nothing of it is left."""
        return (self.style[APP], self.alpha[APP], self.props) == (ORDINARY, 255, {})


@pytest.fixture
def desk(monkeypatch):
    d = Desk()
    held = SimpleNamespace(ok=True, log=[], in_time=True)

    class Held:
        ok = True

        def __init__(self, let_through):
            held.let_through = let_through

        def more_time(self):
            return held.in_time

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
    monkeypatch.setattr(unseen, "_is_busy", lambda h, timeout_s=0: d.busy)
    monkeypatch.setattr(unseen, "WINDOWS", unseen.Windows())
    monkeypatch.setattr(unseen, "CHANGES", unseen.Changes())
    monkeypatch.setattr(bg, "cursor_pos", lambda: AT)
    for name in ("HITTABLE_S", "DRAWS_S", "READY_S", "AGAIN_S"):
        monkeypatch.setattr(unseen, name, 0.0)
    monkeypatch.setattr(unseen, "OPENS_S", 0.05)
    monkeypatch.setattr(unseen, "HELD_BUTTON_S", 0.05)
    for name, does in {"window_at": d.at, "foreground": lambda: d.front, "is_window": lambda h: h in d.order,
                       "is_cloaked": lambda h: h in d.cloaked, "pid_of": lambda h: d.pid,
                       "owned_windows": lambda h: [(x, None) for x in d.order if d.owner.get(x) == h],
                       "is_owned_by": lambda h, owner: d.owner.get(h) == owner, "is_menu_of": lambda h, top: False,
                       "window_rect": lambda h: w.Rect(0, 0, 100, 100), "mark_of": d.mark, "unseen": d.state,
                       "marked": lambda: list(d.props), "takes_our_input": lambda h: True,
                       "root_owner": lambda h: h, "is_running": lambda pid: pid in d.gateways,
                       "class_name": lambda h: d.kind.get(h, ""), "visible_windows": d.shown_windows,
                       "frame_bounds": lambda h: dict(d.shown_windows())[h]}.items():
        monkeypatch.setattr(unseen.w, name, does)
    monkeypatch.setattr(bg, "is_shell", lambda h: h == SHELL)
    monkeypatch.setattr(bg, "persons_window", lambda: d.front)  # no guard is at work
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


def test_a_covered_window_is_on_top_for_the_press_without_showing_and_then_back_in_its_place(desk):
    pressed = []

    def down():
        pressed.append((desk.at(*AT), desk.alpha[APP], desk.mark(APP)))

    unseen.press(APP, *AT, down)
    assert pressed == [(APP, 1, (os.getpid(), w.LIFTED))]
    assert desk.order == [PINNED, THEIRS, OTHER, APP] and desk.quiet()
    # It was never drawn on top otherwise than transparent, and is opaque only when it is back.
    assert desk.seen == [(APP, 1, unseen.LAYERED), (PINNED, 1, unseen.LAYERED)]


def test_their_clicks_wait_until_they_can_go_to_their_own_window(desk):
    unseen.press(APP, *AT, lambda: desk.clicks.log.append("press"))
    assert desk.clicks.log == ["held", "press", ("handed on", PINNED), "done"]


def test_a_window_that_cannot_be_reached_is_put_back_and_nothing_is_pressed(desk, monkeypatch):
    monkeypatch.setattr(unseen.w, "window_at", lambda x, y: THEIRS)
    with pytest.raises(bg.BackgroundUnsupported, match="can't be reached"):
        unseen.press(APP, *AT, lambda: pytest.fail("pressed"))
    assert desk.order == [PINNED, THEIRS, OTHER, APP] and desk.quiet()
    assert desk.clicks.log[-2:] == [("handed on", PINNED), "done"]


def test_a_press_that_fails_leaves_nothing_behind(desk):
    def refused():
        raise bg.NoAnswer("refused")

    with pytest.raises(bg.NoAnswer):
        unseen.press(APP, *AT, refused)
    assert desk.order == [PINNED, THEIRS, OTHER, APP] and desk.quiet()


@pytest.mark.parametrize("how, why", [
    (lambda d, m: d.owner.update({APP: THEIRS}), "a dialog under it"),
    (lambda d, m: m.setattr(unseen.w, "is_cloaked", lambda h: True), "another desktop"),
    (lambda d, m: d.style.update({APP: ORDINARY | unseen.LAYERED}), "draws it in a way"),
    (lambda d, m: m.setattr(unseen.w, "window_rect", lambda h: w.Rect(0, 0, 10, 10)), "not in the window"),
    (lambda d, m: setattr(d, "buttons", 10**9), "holds a mouse button"),
    (lambda d, m: setattr(d.clicks, "ok", False), "clicks out of it"),
    (lambda d, m: m.setattr(unseen.w, "takes_our_input", lambda h: h != THEIRS), "runs as administrator"),
    (lambda d, m: setattr(d, "busy", True), "doesn't answer now"),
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
        assert (desk.mark(APP)[1], desk.mark(MENU)[1]) == (w.LIFTED, w.LIFTED | unseen.ON_TOP)

    unseen.press(APP, *AT, down)
    assert then == [(APP, 1, 1, [MENU, APP])]
    assert desk.order == [MENU, PINNED, THEIRS, OTHER, APP] and desk.quiet()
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


def test_a_dialog_that_stays_on_top_is_put_back_over_its_own_window(desk):
    """Taken alone from there, it would lie over all that they work in."""
    desk.order.insert(3, MENU)
    desk.style[MENU], desk.owner[MENU] = ORDINARY, APP
    desk.elsewhere.add(MENU)
    unseen.press(APP, *AT, lambda: setattr(desk, "ignored", 1))
    assert desk.order == [PINNED, THEIRS, OTHER, MENU, APP] and desk.quiet() and desk.style[MENU] == ORDINARY


def test_one_that_they_go_to_during_the_press_is_not_put_behind(desk):
    """They would type into a window that they don't see."""
    unseen.press(APP, *AT, lambda: setattr(desk, "front", APP))
    assert desk.order == [PINNED, APP, THEIRS, OTHER] and desk.quiet()


def test_an_app_that_the_press_keeps_busy_holds_up_neither_us_nor_their_clicks(desk):
    unseen.press(APP, *AT, lambda: setattr(desk, "busy", True))
    assert desk.clicks.log[-2:] == [("handed on", PINNED), "done"]  # it is still on top, and they go through it
    assert desk.order[0] == APP and desk.alpha[APP] == 0 and unseen.CHANGES.wait(APP)
    with pytest.raises(bg.BackgroundUnsupported, match="doesn't answer now"):
        unseen.press(APP, *AT, lambda: pytest.fail("pressed"))
    desk.busy = False
    desk.until(lambda: not unseen.CHANGES.wait(APP))
    assert desk.order == [PINNED, THEIRS, OTHER, APP] and desk.quiet()


def test_nothing_is_pressed_once_their_clicks_go_through_the_window(desk):
    """So would the pen, into theirs."""
    desk.clicks.in_time = False
    with pytest.raises(bg.BackgroundUnsupported, match="takes too long"):
        unseen.press(APP, *AT, lambda: pytest.fail("pressed"))
    assert desk.order == [PINNED, THEIRS, OTHER, APP] and desk.quiet()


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
    assert APP not in small.iconic and small.order[0] == APP and small.placed == [unseen.SW_SHOWNOACTIVATE]
    assert (small.alpha[APP], small.state(APP), small.mark(APP)[0]) == (1, w.OPEN, os.getpid())
    # The last two: it doesn't come in front when they close the window that they work in.
    assert small.style[APP] == (ORDINARY | TOPMOST | unseen.LAYERED | unseen.THROUGH | bg.WS_EX_NOACTIVATE
                                | unseen.WS_EX_APPWINDOW)
    assert unseen.WINDOWS.open(APP) and len(small.placed) == 1  # it is open
    unseen.WINDOWS.close(APP)
    assert small.placed[1:] == [unseen.SW_SHOWMINNOACTIVE]
    assert APP in small.iconic and small.quiet()
    unseen.WINDOWS.close(APP)
    assert len(small.placed) == 2


def test_one_that_is_in_view_stays_as_it_is(desk):
    assert not unseen.WINDOWS.open(APP)
    unseen.WINDOWS.close(APP)
    assert desk.quiet() and desk.placed == []


def test_a_press_in_one_leaves_it_out_of_sight(small):
    unseen.WINDOWS.open(APP)
    unseen.press(APP, *AT, lambda: None)
    assert (small.alpha[APP], small.state(APP), small.order[0]) == (1, w.OPEN, APP)
    assert small.style[APP] & unseen.THROUGH
    unseen.WINDOWS.close(APP)
    assert small.quiet()  # and it is not taken for one that was always on top


@pytest.mark.parametrize("before", [ORDINARY, ORDINARY | TOPMOST])
@pytest.mark.parametrize("ends", ["close", "show", "put_back"])
def test_one_that_was_always_on_top_is_so_afterwards_and_no_other(small, before, ends):
    small.style[APP] = before
    unseen.WINDOWS.open(APP)
    unseen.press(APP, *AT, lambda: None)
    if ends == "put_back":
        ended(small)
        unseen.put_back()
    else:
        getattr(unseen.WINDOWS, ends)(APP)
    assert small.style[APP] == before and not small.props


def test_one_that_its_app_does_not_minimize_again_covers_nothing(small, monkeypatch):
    unseen.WINDOWS.open(APP)
    monkeypatch.setattr(small, "ShowWindow", lambda h, how: 0)
    unseen.WINDOWS.close(APP)
    assert small.order == [PINNED, THEIRS, OTHER, APP] and small.quiet()


def test_an_open_window_whose_app_is_busy_is_minimized_when_it_answers(small):
    unseen.WINDOWS.open(APP)
    small.busy = True
    unseen.WINDOWS.close(APP)
    assert small.state(APP) == w.OPEN and APP not in small.iconic
    small.busy = False
    small.until(lambda: not unseen.CHANGES.wait(APP))
    assert APP in small.iconic and small.quiet()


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
    assert APP in small.iconic and small.quiet()
    asked = len(small.placed)
    assert not unseen.WINDOWS.open(APP) and len(small.placed) == asked  # not at every step: it takes seconds
    unseen.WINDOWS._refused.clear()
    small.opens = 1
    assert unseen.WINDOWS.open(APP)


def test_one_whose_app_draws_it_transparent_is_left_alone(small):
    small.style[APP] |= unseen.LAYERED
    assert not unseen.WINDOWS.open(APP) and small.placed == [] and small.alpha == {}


@pytest.mark.parametrize("front, theirs, shows", [(APP, APP, True), (APP, THEIRS, False), (THEIRS, THEIRS, False)])
def test_it_shows_when_the_person_opens_it(small, monkeypatch, front, theirs, shows):
    """They may not have touched anything for a while: a link that they clicked can take its time to open there. An app
    may also come in front by itself. ForegroundGuard, for which theirs is still the other one then, sends it back."""
    unseen.WINDOWS.open(APP)
    small.front, turns = front, []
    monkeypatch.setattr(unseen.inp, "person_idle_s", lambda: 30.0)
    monkeypatch.setattr(bg, "persons_window", lambda: theirs)

    def tick(*_):
        turns.append(1)
        if len(turns) > 4:
            unseen.WINDOWS._open.clear()

    monkeypatch.setattr(small, "MsgWaitForMultipleObjects", tick)
    small.look()
    assert small.hook is None
    assert small.quiet() == shows and len(small.placed) == 1


@pytest.mark.parametrize("front, idle, minimized", [
    (THEIRS, 0.0, True), (APP, 9.0, True), (APP, 0.0, False)])  # the last: the person went to it
def test_one_that_an_agent_needed_their_mouse_in_is_minimized_when_it_is_done(small, monkeypatch, front, idle,
                                                                              minimized):
    unseen.WINDOWS.open(APP)
    unseen.WINDOWS.show(APP, lent=True)
    assert small.quiet() and APP not in small.iconic
    small.front, turns = front, []
    monkeypatch.setattr(unseen.inp, "person_idle_s", lambda: idle)

    def tick(*_):
        unseen.time.sleep(0.02)  # the clock of some Pythons stands still for 16 ms
        turns.append(1)
        if len(turns) > 4:
            small.front = THEIRS
            unseen.WINDOWS.close(APP)

    monkeypatch.setattr(small, "MsgWaitForMultipleObjects", tick)
    small.look()
    assert (APP in small.iconic) == minimized and small.quiet() and not unseen.WINDOWS._lent


@pytest.mark.parametrize("ends", ["close", "show"])
def test_a_menu_that_opens_meanwhile_is_not_seen_either(desk, ends):
    desk.iconic.add(APP)
    assert unseen.WINDOWS.open(APP)
    watch = unseen.WINDOWS._watch
    desk.shows(MENU)
    desk.shows(OTHER + 1, owner=OTHER)  # one of another window
    desk.until(lambda: desk.alpha[MENU] == 1)
    assert desk.state(MENU) == w.ALONG and desk.style[MENU] & unseen.THROUGH
    desk.elsewhere.add(MENU)
    unseen.press(APP, *AT, lambda: None)
    assert (desk.alpha[MENU], desk.state(MENU)) == (1, w.ALONG) and desk.style[MENU] & unseen.THROUGH
    getattr(unseen.WINDOWS, ends)(APP)
    watch.join(2)
    assert not watch.is_alive() and desk.hook is None
    assert desk.quiet() and desk.style[MENU] == ORDINARY | TOPMOST and desk.alpha[MENU] == 255
    assert desk.alpha[OTHER + 1] == 255 and not unseen.WINDOWS._with


@pytest.mark.parametrize("ends", ["close", "show"])
def test_a_dialog_that_was_on_top_only_with_its_window_does_not_stay_there(small, ends):
    """Such as a browser's bubble that asks for a permission: a popup without a title, like a menu."""
    unseen.WINDOWS.open(APP)
    small.kind[MENU] = "Chrome_WidgetWin_1"
    small.shows(MENU)  # always on top, as its owner is now
    unseen.WINDOWS._goes_along(MENU)
    assert (small.alpha[MENU], small.state(MENU)) == (1, w.ALONG)
    getattr(unseen.WINDOWS, ends)(APP)
    assert small.quiet() and (small.style[MENU], small.alpha[MENU]) == (ORDINARY, 255)
    assert small.order.index(MENU) == small.order.index(APP) - 1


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


# -- browsers that are covered ----------------------------------------------------------------------

LEFT, RIGHT, UNDER = w.Rect(0, 0, 100, 100), w.Rect(100, 0, 200, 100), 0x70


@pytest.fixture
def browser(small):
    """The person's window covers the right half of it, and another one the left half."""
    small.iconic.clear()
    small.kind[APP] = unseen.HIDES_WHEN_COVERED
    small.order += [UNDER, SHELL]
    small.style |= {UNDER: ORDINARY, SHELL: ORDINARY}
    small.place_of |= {PINNED: w.Rect(0, 0, 200, 10), THEIRS: RIGHT, OTHER: LEFT}
    return small


IN_PLACE = [PINNED, THEIRS, OTHER, APP, UNDER, SHELL]


def test_a_browser_that_is_covered_lies_on_top_unseen_and_goes_back_to_its_place(browser):
    assert unseen.WINDOWS.open(APP) and unseen.WINDOWS.open(APP)
    assert (browser.order[0], browser.alpha[APP], browser.state(APP)) == (APP, 1, w.BEHIND)
    assert browser.style[APP] & unseen.THROUGH and browser.style[APP] & bg.WS_EX_NOACTIVATE
    unseen.press(APP, *AT, lambda: None)
    assert (browser.order[0], browser.alpha[APP], browser.state(APP)) == (APP, 1, w.BEHIND)
    unseen.WINDOWS.close(APP)
    assert browser.order == IN_PLACE and browser.quiet() and browser.placed == []


@pytest.mark.parametrize("before", [
    lambda d: d.kind.update({APP: "Paint"}),  # it goes on drawing
    lambda d: d.place_of.update({OTHER: w.Rect(0, 0, 100, 99)}),
    lambda d: d.style.update({OTHER: ORDINARY | unseen.LAYERED}),  # it may be transparent
    lambda d: d.shaped.add(OTHER),
    lambda d: d.cloaked.add(OTHER),
    lambda d: d.order.insert(0, d.order.pop(3)),
    lambda d: setattr(d, "front", APP),
    lambda d: d.owner.update({APP: OTHER}),
])
def test_a_window_that_shows_or_goes_on_drawing_is_left_in_its_place(browser, before):
    before(browser)
    order = list(browser.order)
    assert not unseen.WINDOWS.open(APP) and browser.order == order and browser.quiet()


def test_a_dialog_of_a_covered_browser_is_not_seen_on_top_of_all_either(browser):
    browser.order.insert(3, MENU)
    browser.style[MENU], browser.owner[MENU] = ORDINARY, APP
    browser.place_of[MENU] = w.Rect(90, 20, 210, 50)
    assert unseen.WINDOWS.open(APP)
    assert browser.order[:2] == [MENU, APP] and (browser.alpha[MENU], browser.state(MENU)) == (1, w.ALONG)
    unseen.WINDOWS.close(APP)
    assert browser.order == [PINNED, THEIRS, OTHER, MENU, APP, UNDER, SHELL]
    assert browser.quiet() and (browser.style[MENU], browser.alpha[MENU]) == (ORDINARY, 255)


@pytest.mark.parametrize("does, order", [
    (lambda d: d.place_of.update({OTHER: w.Rect(0, 0, 90, 100)}), IN_PLACE),  # they move that one
    (lambda d: d.order.remove(THEIRS), [PINNED, OTHER, APP, UNDER, SHELL]),  # they close it
    (lambda d: (d.iconic.update({THEIRS, OTHER}), setattr(d, "front", SHELL)),
     [APP, PINNED, THEIRS, OTHER, UNDER, SHELL]),  # they minimize both. The first is PINNED, which is always on top
])
def test_a_covered_browser_shows_in_its_place_as_soon_as_a_part_of_it_would(browser, monkeypatch, does, order):
    unseen.WINDOWS.open(APP)
    turns = []

    def tick(*_):
        turns.append(browser.state(APP))
        if len(turns) == 3:
            does(browser)

    monkeypatch.setattr(browser, "MsgWaitForMultipleObjects", tick)
    browser.look()
    assert turns == [w.BEHIND] * 3 and browser.quiet() and not unseen.WINDOWS._open
    assert [h for h in browser.order if h != PINNED] == [h for h in order if h != PINNED]


def test_a_window_that_they_bring_up_from_under_a_covered_browser_lies_over_it_then(browser):
    unseen.WINDOWS.open(APP)
    browser.order.remove(UNDER)
    browser.order.insert(2, UNDER)
    browser.front = UNDER
    unseen.WINDOWS._look_at_covered(UNDER)
    assert browser.state(APP) == w.BEHIND
    browser.order.remove(OTHER)  # and that one covers it as well
    unseen.WINDOWS._look_at_covered(UNDER)
    assert browser.state(APP) == w.BEHIND
    unseen.WINDOWS.close(APP)
    assert browser.order == [PINNED, UNDER, THEIRS, APP, SHELL] and browser.quiet()


def test_the_windows_of_another_desktop_say_nothing_about_what_covers_a_browser(browser, monkeypatch):
    unseen.WINDOWS.open(APP)
    here, there = {PINNED, THEIRS, OTHER, APP, UNDER}, 0x80
    browser.cloaked, browser.style[there], browser.front = set(here), ORDINARY, there  # they go to the other desktop
    browser.order.insert(1, there)
    unseen.WINDOWS._look_at_covered(there)
    assert browser.state(APP) == w.BEHIND
    browser.cloaked, browser.front = {there, THEIRS, OTHER}, THEIRS  # back, and not all of it has come yet
    unseen.WINDOWS._look_at_covered(THEIRS)
    assert browser.state(APP) == w.BEHIND
    browser.cloaked, browser.front = set(here), there
    unseen.WINDOWS.close(APP)  # the agent is done while they are there
    assert [h for h in browser.order if h != there] == IN_PLACE and browser.quiet()


def test_what_uncovers_a_browser_after_the_change_of_desktops_counts_again(browser, monkeypatch):
    monkeypatch.setattr(unseen, "SETTLES_S", 0.0)
    unseen.WINDOWS.open(APP)
    browser.cloaked.add(APP)
    unseen.WINDOWS._look_at_covered(THEIRS)
    browser.cloaked.clear()
    browser.place_of[OTHER] = w.Rect(0, 0, 90, 100)
    unseen.WINDOWS._look_at_covered(THEIRS)
    assert browser.quiet() and browser.order == IN_PLACE


@pytest.mark.parametrize("opens, closes", [((APP, OTHER), (APP, OTHER)), ((APP, OTHER), (OTHER, APP)),
                                           ((OTHER, APP), (APP, OTHER)), ((OTHER, APP), (OTHER, APP))])
def test_two_covered_browsers_keep_their_order(browser, opens, closes):
    browser.kind[OTHER] = unseen.HIDES_WHEN_COVERED
    browser.place_of[THEIRS] = SCREEN
    unseen.WINDOWS._watched.add(OTHER)
    for h in opens:
        assert unseen.WINDOWS.open(h)
    for h in closes:
        unseen.WINDOWS._look_at_covered(THEIRS)
        assert browser.state(h) == w.BEHIND
        unseen.WINDOWS.close(h)
    assert browser.order == IN_PLACE and browser.quiet()


@pytest.mark.parametrize("happens", [lambda d: d.place_of.update({OTHER: w.Rect(0, 0, 90, 100)}),
                                     lambda d: (setattr(d, "front", APP), d.order.remove(APP), d.order.insert(1, APP))])
def test_a_browser_that_shows_before_it_is_on_top_is_left_alone(browser, monkeypatch, happens):
    """Its app may take a second to answer."""
    monkeypatch.setattr(unseen, "_is_busy", lambda h, timeout_s=0: timeout_s == 1.0 and bool(happens(browser)))
    unseen.WINDOWS.open(APP)
    assert not unseen.WINDOWS._open and browser.quiet() and browser.alpha == {}
    assert browser.order in (IN_PLACE, [PINNED, APP, THEIRS, OTHER, UNDER, SHELL])


def test_a_covered_browser_is_not_minimized_after_an_agent_needed_their_mouse_there(browser):
    unseen.WINDOWS.open(APP)
    unseen.WINDOWS.show(APP, lent=True)
    assert browser.quiet() and not unseen.WINDOWS._lent
    unseen.WINDOWS.close(APP)
    assert not browser.iconic and browser.placed == []


def test_a_covered_browser_that_they_minimize_meanwhile_stays_minimized(browser):
    unseen.WINDOWS.open(APP)
    browser.iconic.add(APP)
    unseen.WINDOWS._look_at_covered(THEIRS)
    assert unseen.WINDOWS.open(APP) and browser.state(APP) == w.OPEN and APP not in browser.iconic
    unseen.WINDOWS.close(APP)
    assert APP in browser.iconic and browser.quiet()


@pytest.mark.parametrize("on_top", [False, True])
def test_the_watchdog_puts_a_covered_browser_under_all_that_may_have_covered_it(browser, on_top):
    if on_top:
        for h in (THEIRS, OTHER, APP):
            browser.style[h] |= TOPMOST
    unseen.WINDOWS.open(APP)
    ended(browser)
    assert unseen.put_back() == 1 and not browser.iconic and not browser.props and browser.alpha[APP] == 255
    assert browser.order.index(APP) > browser.order.index(OTHER) > browser.order.index(THEIRS)
    assert browser.style[APP] == ORDINARY | TOPMOST * on_top


GONE = 0x999


def ended(desk):
    """The gateway that changed windows has ended, and nothing of it is left but what is noted on them."""
    desk.props = {h: GONE << 8 | value & 0xFF for h, value in desk.props.items()}
    unseen.WINDOWS = unseen.Windows()


def test_the_watchdog_puts_back_what_a_gateway_left(small):
    unseen.WINDOWS.open(APP)
    small.style[MENU], small.owner[MENU] = ORDINARY | TOPMOST, OTHER
    small.order.insert(0, MENU)
    unseen._hold_back(OTHER)  # it ended in the middle of a press
    for h in (MENU, OTHER):
        unseen._fade(h, w.LIFTED)
        unseen._pin(h, True)
    assert unseen.put_back() == 0 and small.alpha[APP] == 1  # it still runs
    ended(small)
    small.busy = True
    assert unseen.put_back() == 0 and small.alpha[APP] == 1  # next time
    small.busy = False
    assert unseen.put_back() == 2
    assert APP in small.iconic and small.quiet()
    assert (small.style[OTHER], small.alpha[OTHER]) == (ORDINARY, 255)
    assert small.order.index(OTHER) > small.order.index(THEIRS)
    assert (small.style[MENU], small.alpha[MENU]) == (ORDINARY | TOPMOST, 255)
    small.iconic.clear()  # they open it
    assert unseen.put_back() == 0 and not small.iconic


def test_a_window_that_was_always_on_top_is_so_when_the_watchdog_has_put_it_back(desk):
    desk.style[APP] |= TOPMOST
    unseen._fade(APP, w.LIFTED)
    ended(desk)
    assert unseen.put_back() == 1 and desk.style[APP] == ORDINARY | TOPMOST and not desk.props


def test_one_that_was_kept_from_coming_in_front_may_do_so_again(desk):
    """After the press the rest of a stroke goes on in a window that shows."""
    with unseen.stays_behind(APP):
        ended(desk)
        assert unseen.put_back() == 0 and desk.quiet()
    with unseen.stays_behind(APP):
        assert desk.style[APP] & bg.WS_EX_NOACTIVATE
        unseen.press(APP, *AT, lambda: None)
        assert desk.style[APP] & bg.WS_EX_NOACTIVATE and not desk.style[APP] & unseen.LAYERED
        desk.busy = True
    assert desk.style[APP] & bg.WS_EX_NOACTIVATE
    desk.busy = False
    desk.until(lambda: not unseen.CHANGES.wait(APP))
    assert desk.quiet()


def test_changes_that_wait_are_made_in_their_order_and_one_that_fails_stops_none(desk):
    made = []
    desk.busy = True
    for change in (lambda: made.append(1), lambda: made.fails(), lambda: made.append(3)):
        assert not unseen.CHANGES.make(APP, change)
    desk.busy = False
    desk.until(lambda: not unseen.CHANGES.wait(APP))
    assert made == [1, 3] and unseen.CHANGES.make(APP, lambda: made.append(4)) and made[-1] == 4


# -- which control a click goes to ------------------------------------------------------------------

@pytest.mark.parametrize("unseen_state", [0, w.OPEN])
@pytest.mark.parametrize("children, hit", [
    # Each child: (window, is a group box, is transparent, its own child).
    ([(1, True, False, 0), (2, False, False, 0)], 2),  # a group box lies over what it frames
    ([(1, True, False, 0)], 0),
    ([(1, False, True, 5)], 1),  # the frame around a web page
    ([(1, False, True, 0)], 0),
    ([(1, False, True, 5), (2, False, False, 0)], 2),
])
def test_a_window_out_of_sight_has_the_same_control_at_a_point_as_one_in_view(monkeypatch, unseen_state, children, hit):
    """Windows itself names no child of a window that the mouse goes through."""
    boxes = {h for h, box, _, _ in children if box}
    clear = {h for h, _, c, _ in children if c}
    inside = {APP: [h for h, *_ in children], **{h: [c] * bool(c) for h, _, _, c in children}}

    def of(parent):
        return inside.get(parent, [])

    def from_point(parent, _, flags):
        if parent == APP and unseen_state:
            return 0
        return next((h for h in of(parent) if not (flags & bg.CWP_SKIPTRANSPARENT and h in clear)), parent)

    def get_window(h, which):
        if which == bg.GW_CHILD:
            return next(iter(of(h)), 0)
        row = next(row for row in inside.values() if h in row)
        return next(iter(row[row.index(h) + 1:]), 0)

    monkeypatch.setattr(bg, "user32", SimpleNamespace(
        ScreenToClient=lambda *a: 1, ChildWindowFromPointEx=from_point, IsWindowVisible=lambda h: 1,
        IsWindowEnabled=lambda h: 1, GetWindowLongW=lambda h, _: bg.WS_EX_TRANSPARENT if h in clear else 0))
    monkeypatch.setattr(bg.w, "user32", SimpleNamespace(GetWindow=get_window))
    monkeypatch.setattr(bg.w, "window_rect", lambda h: w.Rect(0, 0, 100, 100))
    monkeypatch.setattr(bg.w, "unseen", lambda h: unseen_state if h == APP else 0)
    monkeypatch.setattr(bg, "is_group_box", lambda h: h in boxes)
    assert bg._child_at(APP, *AT) == hit


# -- what lies over the agent's window --------------------------------------------------------------

def test_badge_and_outline_are_not_shown_for_a_window_that_is_out_of_sight(monkeypatch):
    monkeypatch.setattr(overlay, "user32", SimpleNamespace(IsWindowVisible=lambda h: 1, IsIconic=lambda h: 0))
    monkeypatch.setattr(overlay.w, "is_cloaked", lambda h: False)
    for state, shown in ((0, True), (w.LIFTED, True), (w.OPEN, False), (w.ALONG, False)):
        monkeypatch.setattr(overlay.w, "unseen", lambda h, state=state: state)
        assert overlay.on_screen(APP) == shown
    monkeypatch.setattr(overlay.w, "unseen", lambda h: w.LIFTED)
    overlay.put_over(OTHER, APP)  # no call of Windows' that would move it


# -- their clicks ----------------------------------------------------------------------------------

DOWN, UP, WHEEL, SIDE = 0x201, 0x202, 0x20A, 0x20B


def test_clicks_wait_in_their_order_and_pass_afterwards(monkeypatch):
    sent, clicks = [], person.HeldClicks()

    def hand_on(events, now, by_program):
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


CTRL, KEY_DOWN, KEY_UP = 0xA2, 0x100, 0x101


def test_a_key_after_a_click_waits_with_it(monkeypatch):
    """A click with Ctrl would else come when they have let go of Ctrl, and undo what they have selected."""
    sent, clicks = [], person.HeldClicks()

    def hand_on(events, now, by_program):
        sent.append(events)
        if len(sent) == 1:
            assert clicks.hold(KEY_DOWN, 0x2E, 0, 1, 0)  # Delete, while the click is on its way

    monkeypatch.setattr(person, "hand_on", hand_on)
    assert not clicks.hold(KEY_DOWN, CTRL, 29, 0, 0)  # nothing waits yet
    assert clicks.hold(DOWN, 5, 6, 0, 0) and clicks.hold(UP, 5, 6, 0, 0) and clicks.hold(KEY_UP, CTRL, 29, 0x80, 0)
    assert not clicks.hold(KEY_DOWN, 0x41, 0, 0, person.inp.OURS)
    clicks.hand_on()
    assert sent == [[(DOWN, 5, 6, 0), (UP, 5, 6, 0), (KEY_UP, CTRL, 29, 0x80)], [(KEY_DOWN, 0x2E, 0, 1)]]
    assert not clicks.hold(KEY_DOWN, 0x41, 0, 0, 0)


@pytest.mark.parametrize("fails", [False, True])
def test_no_click_waits_longer_than_its_time_whatever_we_are_stuck_in(monkeypatch, fails):
    did, over = [], threading.Event()
    monkeypatch.setattr(person, "HELD_S", 0.1)
    monkeypatch.setattr(person, "hand_on", lambda events, now, by_program: (did.append(events), over.set()))
    monkeypatch.setattr(person.HeldClicks, "_run", lambda self: self._ready.set())  # no hook in this test

    def in_time():
        did.append("let through")
        if fails:
            raise OSError

    with person.HeldClicks(in_time) as clicks:
        assert clicks.more_time() and clicks.hold(DOWN, 5, 6, 0, 0)
        assert over.wait(2) and did == ["let through", [(DOWN, 5, 6, 0)]]
        assert not clicks.more_time()


def test_a_yes_that_had_to_wait_is_the_persons_own(monkeypatch):
    monkeypatch.setattr(person, "user32", SimpleNamespace(GetSystemMetrics=lambda _: 0, SendInput=lambda *a: 1))
    monkeypatch.setattr(person.inp, "_virtual_screen", lambda: (0, 0, 100, 100))
    for by_program in (False, True):
        person.hand_on([(DOWN, 5, 6, 0)], (5, 6), by_program)
        assert person.is_theirs_again(person.HANDED_ON) != by_program and not person.is_theirs_again(0)
    person.hand_on([(DOWN, 5, 6, 0)], (5, 6))
    now = person.clock()
    monkeypatch.setattr(person, "clock", lambda: now + 1.5)
    assert not person.is_theirs_again(person.HANDED_ON)  # any program could write that


def test_a_click_that_waits_is_no_step_into_the_agents_window(monkeypatch):
    """Windows shows it to acts.py all the same, and again when it is handed on."""
    raw = acts.RAWINPUT()
    raw.body.mouse.buttons = 1
    monkeypatch.setattr(acts, "user32", SimpleNamespace(GetCursorPos=lambda at: 1))
    monkeypatch.setattr(acts.w, "window_at", lambda x, y: APP)
    for state in (0, w.LIFTED, w.OPEN):
        monkeypatch.setattr(acts.w, "unseen", lambda h, state=state: state)
        assert acts.window_of(raw) == (0 if state else APP)


def test_keys_are_handed_on_as_they_were(monkeypatch):
    sent = []
    monkeypatch.setattr(person, "user32", SimpleNamespace(
        GetSystemMetrics=lambda _: 0,
        SendInput=lambda n, arr, size: sent.extend((e.type, e.ki.wVk, e.ki.wScan, e.ki.dwFlags, e.ki.dwExtraInfo)
                                                   for e in arr)))
    monkeypatch.setattr(person.inp, "_virtual_screen", lambda: (0, 0, 100, 100))
    person.hand_on([(KEY_DOWN, 0x2E, 83, 1), (0x105, CTRL, 29, 0x80), (KEY_DOWN, person.VK_PACKET, 0x20AC, 0)], (9, 9))
    ours = person.HANDED_ON
    assert sent == [(1, 0x2E, 83, 0x1, ours), (1, CTRL, 29, 0x2, ours), (1, 0, 0x20AC, 0x4, ours)]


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
