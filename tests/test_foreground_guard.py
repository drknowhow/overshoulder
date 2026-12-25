"""Who brought a window in front, the app an agent works on or the person? On a made-up desk, so nothing here
touches the real one; test_desktop_focus.py does it with real windows and keys."""

import ctypes
import sys
import threading
import time
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from overshoulder.driver import background as bg  # noqa: E402
from overshoulder.driver import input as inp  # noqa: E402
from overshoulder.driver import person  # noqa: E402
from overshoulder.driver.person import PersonWatch, Press, clock  # noqa: E402
from overshoulder.gateway import core  # noqa: E402

LETTER, MAIL = 0x10, 0x11  # the person's window, and another program's
APP, DIALOG, NEW = 0x20, 0x21, 0x22  # the agent's window, a dialog of it, a new window of the same program
TASKBAR, FOLDER = 0x30, 0x31  # both are explorer.exe, and the taskbar stands for the desktop too
SEARCH = 0x40
PIDS = {LETTER: 1, MAIL: 2, APP: 3, DIALOG: 3, NEW: 3, TASKBAR: 4, FOLDER: 4, SEARCH: 5}
PROGRAMS = {1: "word.exe", 2: "outlook.exe", 3: "excel.exe", 4: "explorer.exe", 5: "SearchHost.exe"}
A, DOWN_ARROW, F5 = 0x41, 0x28, 0x74
ENTER, TAB, SPACE, CTRL, ALT, WIN = 0x0D, 0x09, 0x20, person.VK_CONTROL, 0x12, person.VK_LWIN


class Desk:
    """What is in front, and what the person does."""

    def __init__(self):
        self.front, self.idle, self.gave, self.gone, self.busy, self.watch = LETTER, 0.0, [], set(), set(), None
        self.last = 0  # when Windows saw any input last, on its tick clock
        self.held, self.looks = set(), 0

    def give(self, hwnd):
        self.gave.append(hwnd)
        self.front = hwnd
        return True

    def presses(self, hwnd):
        self.watch.pressed = Press(hwnd, PIDS[hwnd], PROGRAMS[PIDS[hwnd]], clock())

    def key(self, vk, message=None):
        """An event of a key of theirs, up or down, as Windows shows it to the hook."""
        self.touches()
        message = message or DOWN
        flags = person.LLKHF_ALTDOWN if ALT in self.held else 0
        k = person.KBDLLHOOKSTRUCT(vk, 0, flags, self.last, 0)
        self.watch._key(message, ctypes.addressof(k))

    def types(self, *vks, held=()):
        """They press and release these keys one after the other, and hold others down meanwhile."""
        for vk in held:
            self.key(vk)
            self.held.add(vk)
        for vk in vks:
            self.key(vk)
            self.key(vk, UP)
        for vk in held:
            self.held.discard(vk)
            self.key(vk, UP)

    def touches(self):
        """Input of theirs, of any kind."""
        self.last = int(time.monotonic() * 1000) % 2**32

    def passes(self, seconds):
        """What they did so far is that much longer ago."""
        guard = bg.ForegroundGuard._last
        with guard._lock:
            for x in (self.watch, guard):
                for name in ("switched_at", "typed_at", "opened_at", "entered_at", "_typed", "_gave_at"):
                    if getattr(x, name, 0):
                        setattr(x, name, getattr(x, name) - seconds)
            if self.watch.pressed is not None:
                self.watch.pressed = self.watch.pressed._replace(at=self.watch.pressed.at - seconds)

    def after(self, hwnd, back=None, seconds=0.1):
        """The window in front a moment after this one came there. back: the one that has to be there then. A busy PC
        may take longer for that than the moment in which nothing may happen."""
        self.front, looks, guard = hwnd, self.looks, bg.ForegroundGuard._last
        if back is not None:
            until(lambda: self.front == back)
        else:
            time.sleep(seconds)
            until(lambda: self.looks > looks + 3 or not guard._thread.is_alive())  # it has seen this window
        with guard._lock:  # it notes the result a little later than it acts
            return self.front


def until(done, timeout_s=2.0):
    end = time.monotonic() + timeout_s
    while not done() and time.monotonic() < end:
        time.sleep(0.002)


@pytest.fixture
def desk(monkeypatch):
    d = Desk()

    class Watch(PersonWatch):  # the real one without its hooks
        def __init__(self, on_press, mouse):
            assert not mouse, "a mouse hook in the busy gateway would make the person's pointer stutter"
            super().__init__(on_press, mouse)
            self.on_press, d.watch = on_press, self

        def __enter__(self):
            self.ok = True
            return self

        def __exit__(self, *a):
            return False

        def look_for_press(self):
            d.looks += 1

    fine = time.monotonic  # before Python 3.13 it stands still for 16 ms at a time
    monkeypatch.setattr(time, "monotonic", lambda: fine() // 0.0156 * 0.0156)
    monkeypatch.setattr(person, "user32", SimpleNamespace(
        GetAsyncKeyState=lambda vk: -0x8000 if vk in d.held else 0, PeekMessageW=person.user32.PeekMessageW))
    monkeypatch.setattr(inp, "last_input_tick", lambda: d.last)
    monkeypatch.setattr(inp, "_tick_now", lambda: int(time.monotonic() * 1000) % 2**32)
    monkeypatch.setattr(inp, "_ticks", {"injected": None, "person": None})
    monkeypatch.setattr(bg, "user32", SimpleNamespace(GetForegroundWindow=lambda: d.front, IsIconic=lambda h: False))
    monkeypatch.setattr(bg, "root_of", lambda h: h)
    monkeypatch.setattr(bg, "set_foreground", lambda h: d.give(h))
    monkeypatch.setattr(bg, "answers", lambda h, timeout_s: h not in d.busy)
    monkeypatch.setattr(bg, "PersonWatch", Watch)
    monkeypatch.setattr(inp, "person_idle_s", lambda: d.idle)
    monkeypatch.setattr(bg.w, "pid_of", lambda h: PIDS.get(h, 0))
    monkeypatch.setattr(bg.w, "app_pid", lambda h: PIDS.get(h, 0))
    monkeypatch.setattr(bg.w, "program_of", lambda p: PROGRAMS.get(p, ""))
    monkeypatch.setattr(bg.w, "class_name", lambda h: "CabinetWClass" if h == FOLDER else "")
    monkeypatch.setattr(bg.w, "is_shown", lambda h: h not in d.gone)
    monkeypatch.setattr(bg.w, "is_cloaked", lambda h: False)
    monkeypatch.setattr(bg, "GUARD_S", 0.5)
    yield d
    bg.ForegroundGuard.end()


def _guard():
    """An action on APP, in a scope that owns it and its dialog."""
    return bg.ForegroundGuard(APP, SimpleNamespace(binding=object(), owns_window=lambda h: h in (APP, DIALOG)))


@pytest.mark.parametrize("came", [APP, DIALOG, NEW])
def test_a_window_that_jumps_in_front_while_they_work_goes_back_at_once(desk, came):
    with _guard() as guard:
        assert desk.after(came, LETTER) == LETTER
        assert guard.result == bg.GuardResult(stolen=True, restored=True)


@pytest.mark.parametrize("idle", [0.0, 60.0])
def test_the_hidden_window_that_ends_the_focus_of_an_app_is_not_theirs(desk, monkeypatch, idle):
    """Seen in front for a moment, it was taken for the one they had gone to. Then the app came, and stayed."""
    hidden, desk.idle = 0x50, idle
    monkeypatch.setattr(bg, "_nowhere", [hidden])
    with bg.ForegroundGuard(APP, None) as guard:
        desk.after(hidden, None if idle else LETTER)
        desk.after(APP, None if idle else LETTER)
    assert desk.front == LETTER and guard.theirs == LETTER and guard.result.restored


def test_while_nobody_uses_the_pc_the_action_is_finished_first(desk):
    desk.idle = 60.0
    with _guard() as guard:
        assert desk.after(APP) == APP  # taken from the front now, it could drop the click
    assert desk.front == LETTER and guard.result.restored


def test_an_app_on_another_desktop_goes_back_at_once_and_is_remembered(desk, monkeypatch):
    """Their screen would switch there 20 ms after it came in front."""
    monkeypatch.setattr(bg, "_jumped", set())
    desk.idle = 60.0
    with _guard():
        desk.after(APP)
    assert not bg.jumped(APP)  # it is on their own desktop
    monkeypatch.setattr(bg.w, "is_cloaked", lambda h: h == APP)
    with _guard() as guard:
        assert not bg.jumped(APP) and desk.after(APP, LETTER) == LETTER
    assert guard.result.restored and bg.jumped(APP) and not bg.jumped(LETTER)


@pytest.mark.parametrize("idle, stays", [(60.0, False), (0.0, True)])
def test_an_app_on_another_desktop_comes_from_the_taskbar_only_right_after_a_press(desk, monkeypatch, idle, stays):
    """With the taskbar or Start in front they may take their time to choose a window, but to go to another desktop
    they do something just then."""
    monkeypatch.setattr(bg, "_jumped", set())
    monkeypatch.setattr(bg.w, "is_cloaked", lambda h: h == APP)
    desk.front, desk.idle = TASKBAR, idle
    with _guard():
        assert desk.after(APP, None if stays else TASKBAR) == (APP if stays else TASKBAR)
    assert bg.jumped(APP) is not stays


@pytest.mark.parametrize("cloaked, stays", [({APP}, False), ({LETTER}, True)])
def test_without_their_window_the_empty_desktop_keeps_their_screen_there(desk, monkeypatch, cloaked, stays):
    """Theirs has closed; or they switched to the other desktop themselves, where the app is in view."""
    monkeypatch.setattr(bg, "_jumped", set())
    monkeypatch.setattr(bg.w, "is_cloaked", lambda h: h == APP)
    monkeypatch.setattr(bg, "user32", SimpleNamespace(
        GetForegroundWindow=lambda: desk.front, IsIconic=lambda h: False, GetShellWindow=lambda: FOLDER))
    with _guard():
        monkeypatch.setattr(bg.w, "is_cloaked", lambda h: h in cloaked)
        if not stays:
            desk.gone.add(LETTER)
        assert desk.after(APP, None if stays else FOLDER) == (APP if stays else FOLDER)
    assert bg.jumped(APP) is not stays


def test_a_key_arrives_in_their_own_window_even_then(desk):
    desk.idle = 60.0
    with _guard():
        desk.front = APP
        desk.watch.on_press()  # Windows delivers the key when this has returned
        assert desk.front == LETTER


def test_a_window_that_comes_late_goes_back_too(desk):
    with _guard() as guard:
        pass
    assert not guard.result.stolen
    assert desk.after(APP, LETTER) == LETTER and guard.result.restored
    time.sleep(0.6)
    assert desk.after(APP) == APP  # by now the action is not the reason


def test_the_next_action_takes_over_from_the_last_guard(desk):
    with _guard() as first:
        pass
    desk.front = APP
    with _guard() as second:
        assert first.result.restored and second.theirs == LETTER
        first._thread.join(1)
        assert not first._thread.is_alive()


@pytest.mark.parametrize("how", ["a key", "a press on it", "the taskbar", "a folder", "another program"])
def test_a_window_they_went_to_themselves_stays(desk, how):
    with _guard() as guard:
        if how == "a key":
            desk.watch.switched_at = clock()
        else:
            desk.presses({"a press on it": APP, "the taskbar": TASKBAR, "a folder": FOLDER,
                          "another program": MAIL}[how])
        assert desk.after(APP) == APP and not guard.result.stolen
        assert desk.after(LETTER) == LETTER  # they are back at their letter, and have pressed nothing since
        assert desk.after(APP, LETTER) == LETTER


def test_a_window_they_reach_through_the_taskbar_or_alt_tab_stays(desk):
    with _guard():
        assert desk.after(TASKBAR) == TASKBAR
        time.sleep(bg.GUARD_S)  # they take their time to choose
        assert desk.after(APP) == APP


def test_a_press_in_their_own_window_is_no_reason_to_leave_it(desk):
    with _guard():
        desk.presses(LETTER)
        assert desk.after(APP, LETTER) == LETTER
        assert desk.after(NEW) == NEW  # but a link there may have opened a new window


def test_a_new_window_is_left_alone_when_they_work_in_the_same_program(desk, monkeypatch):
    monkeypatch.setitem(PIDS, LETTER, PIDS[APP])
    with _guard():
        assert desk.after(APP, LETTER) == LETTER
        assert desk.after(NEW) == NEW  # it may be theirs


def test_a_window_they_closed_is_not_brought_back(desk):
    with _guard() as guard:
        desk.gone.add(LETTER)
        assert desk.after(APP) == APP and not guard.result.stolen


def test_a_dialog_of_the_app_they_look_at_stays(desk):
    desk.front = APP
    with _guard() as guard:
        assert desk.after(DIALOG) == DIALOG and not guard.result.stolen


def test_it_follows_them_to_another_window(desk):
    with _guard():
        assert desk.after(MAIL) == MAIL
        assert desk.after(APP, MAIL) == MAIL


def test_an_app_that_keeps_coming_is_left_there_and_reported(desk):
    with _guard() as guard:
        for _ in range(bg.GUARD_TRIES):
            assert desk.after(APP, LETTER) == LETTER
        assert desk.after(APP) == APP
    assert guard.result == bg.GuardResult(stolen=True, restored=False) and len(desk.gave) == bg.GUARD_TRIES


def test_their_app_may_take_its_time_to_come_back(desk, monkeypatch):
    monkeypatch.setattr(bg, "set_foreground", lambda h: False)  # it is busy: not in front yet
    monkeypatch.setattr(bg, "GUARD_TRIES", 10_000)  # a try takes no time here
    with _guard() as guard:
        assert desk.after(APP) == APP and not guard.result.restored
        assert desk.after(LETTER) == LETTER
        assert guard.result == bg.GuardResult(stolen=True, restored=True)


def test_no_window_in_front_after_a_try_is_put_right(desk):
    """That is left when the app was still on its way to the front; their keys would go nowhere."""
    give = desk.give
    desk.give = lambda h: give(0) and False
    with _guard() as guard:
        assert desk.after(APP, 0) == 0
        desk.give = give
        assert desk.after(0, LETTER) == LETTER
        assert guard.result == bg.GuardResult(stolen=True, restored=True)


@pytest.mark.parametrize("why", ["their app is slow", "they went elsewhere", "nothing came in front before",
                                 "they pressed a link", "a shortcut", "Enter"])
def test_no_window_in_front_can_be_right(desk, why):
    with _guard():
        if why != "nothing came in front before":
            desk.after(APP, LETTER)
        desk.gave.clear()
        if why == "their app is slow":
            desk.busy.add(LETTER)
        elif why == "they went elsewhere":
            desk.watch.switched_at = clock()
        elif why == "they pressed a link":  # the window it opens is on its way
            desk.presses(LETTER)
        elif why in ("a shortcut", "Enter"):
            desk.types(0x54 if why == "a shortcut" else ENTER, held=[CTRL, ALT] if why == "a shortcut" else [])
        assert desk.after(0) == 0 and not desk.gave
        if why in ("they pressed a link", "a shortcut", "Enter"):
            assert desk.after(MAIL) == MAIL and not desk.gave


def test_a_press_before_the_app_came_does_not_leave_them_without_a_window(desk):
    with _guard():
        desk.presses(LETTER)
        assert desk.after(APP, LETTER) == LETTER
        assert desk.after(0, LETTER) == LETTER


def test_the_app_does_not_come_in_front_of_what_they_opened(desk):
    with _guard():
        desk.after(APP, LETTER)
        desk.types(ENTER)
        desk.after(0)
        assert desk.after(APP, LETTER) == LETTER


@pytest.mark.parametrize("before", ["", "a link"])
def test_what_they_type_with_no_window_in_front_arrives_in_theirs(slow, before):
    with _guard() as guard:
        if before:
            slow.presses(LETTER)
            slow.passes(1.0)
        slow.front = 0
        slow.types(A)
        assert slow.front == LETTER and not guard.result.stolen  # no app came


@pytest.mark.parametrize("before", ["they type", "the app came"])
def test_nothing_in_front_is_not_fought_for_long(slow, before):
    """Windows asks for a password or shows the lock screen: that is on a desktop of its own, where no window of
    theirs can come."""
    with _guard():
        if before == "the app came":
            assert slow.after(APP, LETTER) == LETTER
        slow.give, slow.front = lambda hwnd: slow.gave.append(hwnd) or False, 0
        slow.types(A)
        until(lambda: len(slow.gave) > 3 * bg.GUARD_TRIES, 0.5)
        assert 0 < len(slow.gave) <= bg.GUARD_TRIES + 2
        slow.give = Desk.give.__get__(slow)
        assert slow.after(APP, LETTER) == LETTER  # and it still looks after their window


def test_a_key_that_waits_lets_ours_through(desk):
    """To put their window back the guard presses a key, which Windows shows our hooks first. The thread of one may
    be holding a key of theirs until the window is back: if it only waited, both would."""
    user32 = ctypes.WinDLL("user32")
    user32.CreateWindowExW.restype = person.wt.HWND
    window, there, going, seen = [], threading.Event(), threading.Event(), []

    def hook():  # Windows calls a hook as it sends a message to a window of that thread
        window.append(user32.CreateWindowExW(0, "Static", None, 0, 0, 0, 0, 0, person.wt.HWND(-3), None, None, None))
        there.set()
        going.wait(2)
        desk.watch.on_press()
        seen.append(desk.front)

    give, thread = desk.give, threading.Thread(target=hook)
    thread.start()
    there.wait(2)

    def put_back(hwnd):
        going.set()
        time.sleep(0.02)  # their key is there by now
        seen.append(bg._ask(window[0], bg.WM_NULL, timeout_s=0.05) == 0)
        return give(hwnd)

    desk.give = put_back
    with _guard():
        desk.front = APP
        thread.join(2)
    assert seen == [True, LETTER]


def test_the_end_of_a_guard_waits_for_no_hook(desk, monkeypatch):
    """One may be what ends it, while the guard's own hook waits for that one."""
    closed = threading.Event()
    monkeypatch.setattr(type(desk.watch) if desk.watch else bg.PersonWatch, "__exit__", lambda *a: closed.wait(2))
    with _guard() as guard:
        pass
    t0 = time.monotonic()
    bg.ForegroundGuard.end()
    assert time.monotonic() - t0 < 0.5
    desk.front = APP
    guard.look()
    assert desk.front == APP  # it is over all the same
    closed.set()


@pytest.mark.parametrize("busy", [False, True])
def test_a_window_is_brought_forward_until_it_is_there(monkeypatch, busy):
    front, calls = [APP], []

    def bring(hwnd):  # the first time the app is still on its way to the front
        calls.append(hwnd)
        front[0] = hwnd if len(calls) > 1 else 0

    monkeypatch.setattr(bg, "user32", SimpleNamespace(GetForegroundWindow=lambda: front[0], SetForegroundWindow=bring))
    monkeypatch.setattr(bg, "_take_turn", lambda: True)
    monkeypatch.setattr(bg, "answers", lambda h, timeout_s: not busy)
    assert bg.set_foreground(LETTER) is not busy
    assert len(calls) == (1 if busy else 2)  # a busy app shows its window as soon as it can


BOX, FIELD, IN_DIALOG, OTHER_FIELD = 0x23, 0x24, 0x25, 0x26  # FIELD lies in BOX, as in a combo box
PAGE, PALETTE = 0x27, 0x28  # a web page in APP, which is a program of its own; a window of APP that never is active


@pytest.fixture
def lost(monkeypatch):
    """An app that had the focus on FIELD and has none any more, and what changes that: focus is what has it now."""
    now = SimpleNamespace(focus=0, hidden=set(), closed=set(),
                          tops={BOX: APP, FIELD: APP, PAGE: APP, IN_DIALOG: DIALOG})
    monkeypatch.setattr(bg, "_had_focus", [])
    monkeypatch.setattr(bg, "thread_focus", lambda top: now.focus)
    monkeypatch.setattr(bg, "thread_of", lambda h: 9 if h == PAGE else PIDS.get(now.tops.get(h, h), 0))
    monkeypatch.setattr(bg, "root_of", lambda h: now.tops.get(h, h))
    monkeypatch.setattr(bg, "user32", SimpleNamespace(
        IsWindowVisible=lambda h: h not in now.hidden, IsChild=lambda parent, h: (parent, h) == (BOX, FIELD),
        GetWindowLongW=lambda h, _what: bg.WS_EX_NOACTIVATE if h == PALETTE else 0,
        GetAsyncKeyState=lambda key: 0, GetSystemMetrics=lambda what: 0))
    monkeypatch.setattr(bg.w, "is_owned_by", lambda h, owner: owner == APP and h in (DIALOG, PALETTE))
    monkeypatch.setattr(bg.w, "closed_to_input", lambda h: h in now.closed)
    monkeypatch.setattr(bg.w, "class_name", lambda h: "")
    monkeypatch.setattr(bg, "_visible_edit_children", lambda top: [])
    bg.note_focus(FIELD)
    return now


def test_windows_that_get_the_focus_are_noted_from_then_on(monkeypatch):
    """And not an item of a list or menu, or a window that says something else about itself."""
    got, h = [], ctypes.windll.user32.GetDesktopWindow()
    monkeypatch.setattr(bg, "note_focus", got.append)
    bg.follow_focus()
    watch = bg._follower
    bg.follow_focus()
    assert bg._follower is watch  # it goes on
    for part, child in ((bg.OBJID_CLIENT, 1), (0, 0), (bg.OBJID_CLIENT, 0)):
        ctypes.windll.user32.NotifyWinEvent(bg.EVENT_OBJECT_FOCUS, h, part, child)
    until(lambda: h in got)
    assert got.count(h) == 1


def test_a_watch_that_could_not_begin_is_tried_again(monkeypatch):
    monkeypatch.setattr(bg, "_follower", None)
    with monkeypatch.context() as m:
        m.setattr(bg, "user32", SimpleNamespace(SetWinEventHook=lambda *a: 0))
        bg.follow_focus()
        bg._follower.join(2)
    assert not bg._follower.is_alive()
    bg.follow_focus()
    assert bg._follower.is_alive()
    ctypes.windll.user32.PostThreadMessageW(bg._follower.native_id, person.WM_QUIT, 0, 0)
    bg._follower.join(2)


def test_an_error_with_one_window_does_not_end_that(monkeypatch):
    got, h = [], ctypes.windll.user32.GetDesktopWindow()
    monkeypatch.setattr(bg, "note_focus", lambda hwnd: got.append(hwnd) or 1 / 0)
    bg.follow_focus()
    for n in (1, 2):
        ctypes.windll.user32.NotifyWinEvent(bg.EVENT_OBJECT_FOCUS, h, bg.OBJID_CLIENT, 0)
        until(lambda n=n: got.count(h) == n)
        assert got.count(h) == n


def test_the_next_keys_go_where_the_focus_was(lost):
    assert bg.focus_of(APP) == bg.input_window(APP) == bg.letters_to(BOX) == FIELD
    assert core._with_focus(APP) == core._with_focus(BOX) == FIELD  # and it is asked what the letters do there
    assert bg.focus_of(MAIL) == 0 and bg.input_window(MAIL) == MAIL
    lost.focus = NEW
    assert bg.focus_of(APP) == NEW and bg.letters_to(BOX) == BOX  # the app says so itself


@pytest.mark.parametrize("gone", ["destroyed", "hidden"])
def test_the_next_keys_go_to_the_dialog_that_had_the_focus(lost, gone):
    bg.note_focus(IN_DIALOG)
    assert bg.input_window(APP) == bg.input_window(DIALOG) == IN_DIALOG
    if gone == "hidden":
        lost.hidden.add(IN_DIALOG)
    else:
        lost.tops[IN_DIALOG] = 0
    assert bg.focus_of(APP) == FIELD  # where it was before


def test_each_window_of_an_app_has_its_own_focus(lost):
    lost.tops[NEW] = lost.tops[OTHER_FIELD] = NEW
    bg.note_focus(OTHER_FIELD)
    assert bg.focus_of(NEW) == OTHER_FIELD and bg.focus_of(APP) == FIELD


def test_a_control_of_another_program_in_the_window_counts_too(lost):
    bg.note_focus(PAGE)
    assert bg.input_window(APP) == PAGE
    bg.note_focus(FIELD)
    assert bg.input_window(APP) == FIELD


def test_only_the_last_windows_are_remembered(lost, monkeypatch):
    monkeypatch.setattr(bg, "HAD_FOCUS", 8)
    for h in range(0x100, 0x120):
        lost.tops[h] = APP
        bg.note_focus(h)
        bg.note_focus(h)
    assert bg._had_focus == list(range(0x118, 0x120))


@pytest.mark.parametrize("clicked, first, keys_go_to", [
    (APP, [IN_DIALOG], FIELD),  # back from the dialog, to where the focus was in that window
    (APP, [PAGE, IN_DIALOG], PAGE), (BOX, [], FIELD), (DIALOG, [], DIALOG), (PALETTE, [], FIELD)])
def test_a_click_in_another_window_of_the_app_takes_the_keys_along(lost, monkeypatch, clicked, first, keys_go_to):
    """Some toolkits keep it to themselves which of their controls has the focus, so nothing else tells. A palette that
    is never active takes none."""
    monkeypatch.setattr(bg, "deepest_child_at", lambda top, x, y: clicked)
    monkeypatch.setattr(bg, "_client_lparam", lambda h, x, y: 0)
    bg.user32.PostMessageW = lambda *a: True
    for h in first:
        bg.note_focus(h)
    bg.post_click(lost.tops.get(clicked, clicked), 5, 5)
    assert bg.input_window(APP) == keys_go_to
    bg.note_focus(IN_DIALOG)  # what the click does comes after it
    assert bg.input_window(APP) == IN_DIALOG


@pytest.mark.parametrize("known", [[], [APP], [FIELD]])
def test_a_click_takes_the_keys_to_a_window_that_draws_its_controls(lost, monkeypatch, known):
    """From a dialog of it. Nothing in that window is known, or the window itself, or a control that is hidden now."""
    monkeypatch.setattr(bg, "deepest_child_at", lambda top, x, y: APP)
    monkeypatch.setattr(bg, "_client_lparam", lambda h, x, y: 0)
    bg.user32.PostMessageW = lambda *a: True
    lost.hidden = {FIELD}
    bg._had_focus[:] = [*known, IN_DIALOG]
    bg.post_click(APP, 5, 5)
    assert bg.focus_of(APP) == APP


@pytest.mark.parametrize("why", ["hidden", "closed", "moved"])
def test_the_next_keys_do_not_go_where_nobody_could_type_now(lost, why):
    if why == "moved":
        lost.tops[FIELD] = NEW  # another window of the app
    else:
        getattr(lost, why).add(FIELD)
    assert bg.focus_of(APP) == 0 and bg.input_window(APP) == APP


def test_a_window_that_only_says_it_has_the_focus_is_not_taken_for_the_one_that_has_it(lost):
    lost.focus = FIELD
    bg.note_focus(IN_DIALOG)
    lost.focus = 0
    assert bg.focus_of(APP) == FIELD


def test_without_its_hook_the_guard_leaves_what_may_be_theirs(desk, monkeypatch):
    ticks = [5]
    monkeypatch.setattr(inp, "last_input_tick", lambda: ticks[0])
    with _guard():
        desk.watch.ok = False
        assert desk.after(APP, LETTER) == LETTER  # nobody touched anything
        ticks[0] = 6
        assert desk.after(APP) == APP


def test_a_fault_in_the_guard_is_not_the_actions(desk, monkeypatch):
    monkeypatch.setattr(bg.w, "app_pid", lambda h: 1 / 0)
    with _guard():
        desk.after(APP)


# -- what the person did last -------------------------------------------------------------------------------

@pytest.fixture
def slow(desk, monkeypatch):
    """With the program's own times: here desk.passes() says how long ago something was."""
    monkeypatch.setattr(bg, "GUARD_S", 2.0)
    return desk


def test_a_window_the_app_opens_as_it_closes_the_one_acted_on_goes_back(desk, monkeypatch):
    """Signing in closes a window and opens another. A window that is gone has no process any more."""
    with _guard():
        monkeypatch.setitem(PIDS, APP, 0)
        desk.gone.add(APP)
        assert desk.after(NEW, LETTER) == LETTER


@pytest.mark.parametrize("before, came", [("a click", NEW), ("Win+V", APP), ("the taskbar", APP)])
def test_someone_who_types_on_has_not_left_their_window(slow, before, came):
    with _guard():
        if before == "Win+V":
            slow.types(0x56, held=[WIN])
        else:
            slow.presses(LETTER if before == "a click" else TASKBAR)
        slow.passes(1.0)
        slow.types(A, A)
        assert slow.after(came, LETTER) == LETTER


@pytest.mark.parametrize("to", [APP, MAIL])
@pytest.mark.parametrize("how", ["Alt+Tab", "a long Alt+Tab", "the taskbar", "Win+1"])
def test_someone_who_switches_and_types_at_once_gets_there(slow, how, to):
    with _guard() as guard:
        slow.types(A, A)
        slow.passes(1.0)
        if how == "the taskbar":
            slow.touches()
            slow.presses(TASKBAR)
            assert slow.after(TASKBAR) == TASKBAR
        elif how == "Win+1":
            slow.types(0x31, held=[WIN])
        else:
            slow.key(ALT)
            slow.held.add(ALT)
            slow.types(TAB)
            assert slow.after(TASKBAR) == TASKBAR  # what shows the windows to choose from is of explorer.exe
            slow.passes(5.0 if how == "a long Alt+Tab" else 0.0)
            slow.held.clear()
            slow.key(ALT, UP)
        slow.types(A, A)  # the window they chose is on its way
        assert slow.after(to) == to
        slow.types(A)
        assert slow.front == to and not guard.result.stolen


@pytest.mark.parametrize("where", [SEARCH, TASKBAR])
def test_an_app_that_jumps_in_front_of_a_search_word_goes_back(slow, where):
    """Or in front of the new name of a file on the desktop."""
    slow.front = where
    with _guard() as guard:
        slow.types(A, A)
        slow.passes(5.0)
        assert slow.after(APP, where) == where and guard.result.stolen
        slow.types(DOWN_ARROW, ENTER)
        assert slow.after(APP) == APP


@pytest.mark.parametrize("to", [APP, NEW, MAIL])
def test_what_they_open_from_start_stays(slow, to):
    with _guard() as guard:
        slow.types(A)
        slow.passes(1.0)
        slow.types(WIN)
        assert slow.after(SEARCH) == SEARCH
        slow.passes(1.0)
        slow.types(A, A, A)
        slow.passes(1.0)
        slow.types(ENTER)
        slow.passes(5.0)  # it takes its time to start
        assert slow.after(to) == to and not guard.result.stolen


def test_a_touch_in_start_opens_things_too(slow):
    slow.front = SEARCH
    with _guard():
        slow.types(A, A)
        time.sleep(0.08)
        slow.touches()  # no hook sees it
        assert slow.after(APP) == APP


def test_enter_opens_a_file_in_a_folder_window(slow):
    slow.front = FOLDER
    with _guard() as guard:
        slow.types(A, ENTER)
        slow.passes(1.0)
        assert slow.after(NEW) == NEW and not guard.result.stolen


@pytest.mark.parametrize("how", ["a double-click", "Enter"])
def test_a_document_of_the_agents_program_may_take_its_time_to_open(slow, how):
    """The window acted on is no document they opened, and what they typed since is for the folder window."""
    for came, typed, goes_back in ((NEW, False, False), (APP, False, True), (NEW, True, True)):
        slow.front = FOLDER
        with _guard() as guard:
            if how == "Enter":
                slow.types(ENTER)
            else:
                slow.presses(FOLDER)
            slow.passes(4.0)
            if typed:
                slow.types(A)
            assert slow.after(came, FOLDER if goes_back else None) == (FOLDER if goes_back else came)
            assert guard.result.stolen == goes_back


@pytest.mark.parametrize("why", ["a letter", "long ago", "typed since", "ctrl"])
def test_enter_is_no_reason_everywhere(slow, why):
    theirs = slow.front = LETTER if why == "a letter" else FOLDER
    with _guard():
        slow.types(ENTER, held=[CTRL] if why == "ctrl" else [])
        slow.passes(15.0 if why == "long ago" else 0.1)
        if why == "typed since":
            slow.types(A)
        assert slow.after(NEW, theirs) == theirs


def test_enter_in_a_launcher_counts_for_a_moment(slow):
    with _guard():
        assert slow.after(MAIL) == MAIL  # they opened it with a key of its own
        slow.types(A, ENTER)
        assert slow.after(APP) == APP
        assert slow.after(MAIL) == MAIL
        slow.types(ENTER)
        slow.passes(0.6)
        assert slow.after(APP, MAIL) == MAIL


def test_enter_does_not_excuse_an_app_that_was_there_before_it(slow):
    slow.front, slow.idle = FOLDER, 60.0
    with _guard():
        assert slow.after(APP) == APP  # left there while they are away
        slow.key(ENTER)
        assert slow.front == FOLDER


# -- another program, which the action or the person may have opened ----------------------------------------

@pytest.mark.parametrize("came", [MAIL, FOLDER])
def test_another_program_goes_back_while_they_type(desk, came):
    with _guard() as guard:
        desk.types(A)
        assert desk.after(came, LETTER) == LETTER
        assert guard.result == bg.GuardResult(stolen=True, restored=True)
        # To put it back we pressed a key, and Windows counts that as the last input.
        inp._ticks["injected"] = desk.last = inp._tick_now() + 60
        assert desk.after(came, LETTER) == LETTER


def test_another_program_that_keeps_coming_is_left_there(desk):
    with _guard() as guard:
        desk.types(A)
        for _ in range(bg.GUARD_TRIES):
            assert desk.after(MAIL, LETTER) == LETTER
        assert desk.after(MAIL) == MAIL
    assert guard.result == bg.GuardResult(stolen=True, restored=False)


@pytest.mark.parametrize("why", ["Ctrl+Alt+T", "Enter", "F5", "a double-click", "a touch", "no hook", "the taskbar",
                                 "their own program", "a shell window", "they work in the app"])
def test_another_program_stays_if_they_may_have_opened_it(slow, monkeypatch, why):
    came = MAIL
    with _guard() as guard:
        slow.types(A)
        slow.passes(1.0)
        if why == "Ctrl+Alt+T":
            slow.types(0x54, held=[CTRL, ALT])
            slow.types(A)  # and they type on at once
        elif why in ("Enter", "F5"):
            slow.types({"Enter": ENTER, "F5": F5}[why])
        elif why == "a double-click":
            slow.presses(LETTER)
        elif why == "a touch":
            time.sleep(0.08)
            slow.touches()
        elif why == "no hook":
            slow.watch.ok = False
        elif why == "the taskbar":
            came = TASKBAR
        elif why == "their own program":
            monkeypatch.setitem(PIDS, MAIL, PIDS[LETTER])
        elif why == "a shell window":
            came = SEARCH
        else:
            slow.watch.switched_at = clock()
            assert slow.after(APP) == APP
            slow.types(A)
        assert slow.after(came) == came and not guard.result.stolen


@pytest.mark.parametrize("idle", [0.0, 5.0])
def test_a_document_that_takes_its_time_to_open_stays(slow, idle):
    """They have opened it with a double-click, and type only when it is there."""
    slow.front = FOLDER
    with _guard() as guard:
        slow.presses(FOLDER)
        slow.passes(5.0)
        slow.idle = idle  # the action is still going on, and they wait
        assert slow.after(MAIL) == MAIL
        slow.idle = 0.0
        slow.types(A, A)
        assert slow.after(MAIL) == MAIL and not guard.result.stolen


def test_a_program_that_shows_another_ones_window_first_stays(slow):
    """What they typed was in the window they left."""
    with _guard() as guard:
        slow.types(A)
        slow.passes(1.0)
        slow.types(TAB, held=[ALT])
        assert slow.after(MAIL) == MAIL
        assert slow.after(FOLDER) == FOLDER and not guard.result.stolen


def test_a_program_that_came_while_they_paused_goes_back_before_the_next_letter(slow):
    with _guard():
        slow.types(A)
        slow.passes(5.0)
        slow.idle = 5.0
        assert slow.after(MAIL) == MAIL
        slow.key(A)
        assert slow.front == LETTER


@pytest.mark.parametrize("counted", [True, False])
def test_the_key_that_finds_another_program_in_front_goes_to_their_window(slow, monkeypatch, counted):
    """Whether or not Windows counts a key as the last input before the hook has seen it."""
    touches, before = slow.touches, []
    with _guard():
        slow.types(A)
        slow.passes(1.0)
        before.append(slow.last)
        time.sleep(0.08)
        slow.idle = 5.0
        slow.front = MAIL
        touches()
        k = person.KBDLLHOOKSTRUCT(A, 0, 0, slow.last, 0)
        if not counted:
            slow.last = before[0]
        slow.watch._key(DOWN, ctypes.addressof(k))
        assert slow.front == LETTER


def test_a_key_held_for_long_and_let_go_is_still_typing(slow):
    with _guard():
        slow.key(A)
        time.sleep(0.08)
        slow.key(A, UP)  # the last input is newer than the press by now
        assert slow.after(MAIL, LETTER) == LETTER


# -- from one action to the next ----------------------------------------------------------------------------

def _on_its_way(desk):
    """The guard of the last action has put their window back, but its app is busy, and nothing is in front."""
    desk.give = lambda hwnd: setattr(desk, "front", 0) or False
    guard = _guard().__enter__()
    assert desk.after(APP, 0) == 0
    desk.busy.add(LETTER)
    del desk.give
    return guard


def test_the_next_guard_knows_a_window_that_is_on_its_way_back(desk):
    _on_its_way(desk)
    with _guard() as second:
        assert second.theirs == LETTER
        assert desk.after(APP, LETTER) == LETTER and second.result.stolen


def test_a_borrow_gives_back_a_window_that_is_on_its_way_back(desk, monkeypatch):
    monkeypatch.setattr(bg, "cursor_pos", lambda: (7, 8))
    monkeypatch.setattr(core.w, "foreground", lambda: desk.front)
    _on_its_way(desk)
    assert core._desk_state() == ((7, 8), LETTER)
    desk.front = MAIL
    assert core._desk_state() == ((7, 8), MAIL)  # no guard looks any more


@pytest.mark.parametrize("then", ["the app comes", "they type", "nothing comes", "the next borrow"])
def test_a_window_given_back_while_its_app_is_busy_is_still_theirs(desk, monkeypatch, then):
    """After a borrow. Windows says that no window is in front until their app has noticed."""
    monkeypatch.setattr(bg, "cursor_pos", lambda: (7, 8))
    monkeypatch.setattr(core.w, "is_window", lambda h: True)
    monkeypatch.setattr(core.w, "foreground", lambda: desk.front)
    desk.front, give = APP, desk.give
    desk.give = lambda hwnd: setattr(desk, "front", 0) or False
    desk.busy.add(LETTER)
    assert not core._restore_desk((None, LETTER))["foreground"]
    core._hold_front(None, APP, LETTER)
    desk.give = give
    if then == "the next borrow":
        assert core._desk_state() == ((7, 8), LETTER)
    elif then == "the app comes":
        assert desk.after(APP, LETTER) == LETTER
    elif then == "they type":
        desk.busy.clear()
        desk.types(A)
        assert desk.front == LETTER
    else:
        assert desk.after(0) == 0
        desk.busy.clear()
        assert desk.after(0, LETTER) == LETTER


@pytest.mark.parametrize("how", ["the taskbar", "a press on it", "Alt+Tab", "a long Alt+Tab", "a launcher",
                                 "a folder"])
def test_a_window_they_are_on_the_way_to_when_the_next_action_begins_stays(slow, how):
    """An agent may act every second, and a window takes a moment to come."""
    slow.front = FOLDER if how == "a folder" else LETTER
    with _guard():
        if how == "a launcher":
            assert slow.after(MAIL) == MAIL  # they opened it with a key of its own
    if "Tab" in how:
        slow.key(ALT)
        slow.held.add(ALT)
        slow.types(TAB)
    elif how in ("a launcher", "a folder"):
        slow.types(A, ENTER)
    else:
        slow.presses(APP if how == "a press on it" else TASKBAR)
    if how == "Alt+Tab":
        slow.held.clear()
        slow.key(ALT, UP)
    with _guard() as second:
        if how == "a long Alt+Tab":
            slow.passes(5.0)
            slow.held.clear()
            slow.key(ALT, UP)
        assert slow.after(APP) == APP and not second.result.stolen


def test_the_next_guard_knows_that_they_are_typing(slow):
    with _guard():
        slow.types(A)
    with _guard():
        assert slow.after(MAIL, LETTER) == LETTER


def test_the_next_guard_knows_that_they_typed_on(slow, monkeypatch):
    """The app comes in front while that guard is still being set up."""
    with _guard():
        slow.presses(TASKBAR)
        slow.passes(1.0)
        slow.types(A)
        slow.after(LETTER)
    enter = type(slow.watch).__enter__
    monkeypatch.setattr(type(slow.watch), "__enter__", lambda watch: setattr(slow, "front", APP) or enter(watch))
    with _guard():
        until(lambda: slow.front == LETTER)
        assert slow.front == LETTER


def test_a_guard_long_after_the_last_one_starts_afresh(desk):
    with _guard():
        pass
    desk.presses(APP)  # on something there that opened no window
    time.sleep(0.6)
    with _guard():
        assert desk.after(APP, LETTER) == LETTER


@pytest.mark.parametrize("why", ["they went there", "it kept coming", "it is over", "closed"])
def test_the_next_guard_starts_from_what_is_in_front_otherwise(desk, why):
    with _guard():
        if why == "they went there":
            desk.watch.switched_at = clock()
        elif why == "it kept coming":
            for _ in range(bg.GUARD_TRIES):
                desk.after(APP, LETTER)
        if why in ("they went there", "it kept coming"):
            assert desk.after(APP) == APP
    if why == "it is over":
        time.sleep(0.7)
        desk.front = APP
    elif why == "closed":
        desk.gone.add(LETTER)
        desk.front = 0
    assert bg.ForegroundGuard.end() == (APP if why in ("they went there", "it kept coming") else 0)


def test_giving_their_window_back_is_no_jump(desk, monkeypatch):
    """A guard that began while a window of the agent's app was in front knows only that one."""
    monkeypatch.setattr(core.w, "is_window", lambda h: True)
    desk.front = NEW
    with _guard():
        desk.types(A)
        back = core._restore_desk((None, LETTER))
        time.sleep(0.1)
        assert desk.front == LETTER and back["foreground"]


# -- whose key it is ----------------------------------------------------------------------------------------

def _key(vk, extra=0, flags=person.LLKHF_INJECTED):
    return ctypes.addressof(_keep(person.KBDLLHOOKSTRUCT(vk, 0, flags, 0, extra)))


def _move(extra=0, flags=person.LLMHF_INJECTED):
    return ctypes.addressof(_keep(person.MSLLHOOKSTRUCT(person.wt.POINT(-5000, -5000), 0, flags, 0, extra)))


_kept = []


def _keep(x):
    _kept.append(x)
    return x


DOWN, UP = 0x100, 0x101


def test_only_our_own_keys_are_not_the_persons():
    watch = PersonWatch(on_press=lambda: pressed.append(watch.seen))
    pressed = []
    watch._key(DOWN, _key(0x41, inp.OURS))
    assert not watch.seen and not pressed
    watch._key(DOWN, _key(0x41))  # injected, but not by us: a remote-control app, say
    assert watch.seen and pressed == [True]


def test_a_move_we_made_is_not_the_persons_and_a_press_is():
    watch = PersonWatch()
    watch._mouse(person.WM_MOUSEMOVE, _move())  # SetCursorPos leaves no mark
    watch._mouse(person.BUTTON_DOWN[0], _move(inp.OURS))
    assert not watch.seen and watch.pressed is None
    watch._mouse(person.BUTTON_DOWN[0], _move())
    assert watch.seen and watch.pressed.at


def test_everything_we_send_carries_our_mark(monkeypatch):
    sent = []
    monkeypatch.setattr(ctypes.windll.user32, "SendInput", lambda n, arr, size: sent.extend(arr) or n)
    inp.send([inp._key(0x41), inp.INPUT(type=inp.INPUT_MOUSE, mi=inp.MOUSEINPUT(0, 0, 0, 1, 0, 0))])
    assert [e.ki.dwExtraInfo if e.type == inp.INPUT_KEYBOARD else e.mi.dwExtraInfo for e in sent] == [inp.OURS] * 2


@pytest.mark.parametrize("vk, alt, ctrl, switches", [
    (person.VK_LWIN, False, False, True), (person.VK_TAB, True, False, True), (person.VK_ESCAPE, True, False, True),
    (person.VK_ESCAPE, False, True, True), (person.VK_TAB, False, False, False),
    (person.VK_ESCAPE, False, False, False), (0x43, False, True, False)])
def test_the_keys_that_change_windows(vk, alt, ctrl, switches):
    assert person.switches_window(vk, alt, ctrl) is switches


def test_a_press_is_found_without_a_mouse_hook(monkeypatch):
    state = {}
    monkeypatch.setattr(person, "user32", SimpleNamespace(GetAsyncKeyState=lambda vk: state.pop(vk, held.get(vk, 0)),
                                                          GetCursorPos=lambda p: None))
    monkeypatch.setattr(person, "press_at", lambda x, y: Press(1, whose[0], "", clock()))
    held, whose = {}, [7]
    watch = PersonWatch(mouse=False)
    watch.look_for_press()
    assert watch.pressed is None
    state[1] = 1  # down and up again since the last look
    watch.look_for_press()
    first = watch.pressed
    assert first is not None
    watch.look_for_press()
    assert watch.pressed is first
    held[2] = -0x8000  # held down, and another program has asked for "since the last look"
    watch.look_for_press()
    second = watch.pressed
    assert second is not first
    watch.look_for_press()
    assert watch.pressed is second  # still the same press
    held.clear()
    watch.look_for_press()
    whose[0], state[1] = person.os.getpid(), 1  # a click on Overshoulder's own question
    watch.look_for_press()
    assert watch.pressed is second


def test_a_press_between_two_watches_is_not_lost(monkeypatch):
    press = Press(APP, 3, "", clock())
    monkeypatch.setattr(PersonWatch, "look_for_press", lambda self: setattr(self, "pressed", press))
    with PersonWatch(mouse=False) as watch:
        assert watch.pressed is None  # it may be an old one, when nobody looked before
        watch.go_on_from(PersonWatch(mouse=False))
        assert watch.pressed is press


def test_a_button_they_hold_from_one_watch_to_the_next_is_no_new_press(monkeypatch):
    old, seen = Press(APP, 3, "", 1.0), Press(LETTER, 1, "", 2.0)
    monkeypatch.setattr(PersonWatch, "look_for_press", lambda self: setattr(self, "pressed", seen))
    last = PersonWatch(mouse=False)
    last._down, last.pressed = True, old
    with PersonWatch(mouse=False) as watch:
        watch.go_on_from(last)
        assert watch.pressed is old


def test_the_keyboard_hook_opens_and_closes():
    with PersonWatch(mouse=False) as watch:
        assert watch.ok and watch._thread.is_alive()
    assert not watch._thread.is_alive()


def test_a_watch_that_is_over_before_its_thread_runs_leaves_no_hook(monkeypatch):
    """As when the PC has just woken up. Each hook that stays makes every key wait for a busy gateway."""
    real, go = person.user32, threading.Event()

    class Stalled:
        def __getattr__(self, name):
            return getattr(real, name)

        def PeekMessageW(self, *a):
            go.wait(2)
            return real.PeekMessageW(*a)

    monkeypatch.setattr(person, "user32", Stalled())
    watch = PersonWatch(mouse=False)
    watch._ready = SimpleNamespace(wait=lambda s: False, set=lambda: None)
    threading.Timer(0.1, go.set).start()
    with watch:
        pass
    left = watch._thread.is_alive()
    real.PostThreadMessageW(watch._tid, person.WM_QUIT, 0, 0)
    assert not left


@pytest.mark.parametrize("vk, held, kind", [
    (A, "", "text"), (0x30, "", "text"), (0x39, "", "text"), (0x60, "", "text"), (0x6F, "", "text"),  # 0, 9, number pad
    (0xBA, "", "text"), (0xDE, "", "text"), (0xE2, "", "text"), (SPACE, "", "text"), (0x08, "", "text"),
    (0xE7, "", "text"),  # VK_PACKET: a character from a program or the touch keyboard
    (0x51, "ctrl alt right_alt", "text"),  # AltGr+Q is the @ of a German keyboard
    (0x54, "ctrl alt", "opens"), (0x54, "ctrl alt right_alt win", "opens"), (0x56, "win", "opens"),
    (0x53, "ctrl", "opens"), (SPACE, "alt", "opens"), (TAB, "alt", "opens"), (0x08, "ctrl", "opens"),
    (ENTER, "", "opens"), (ENTER, "ctrl", "opens"), (F5, "", "opens"), (0x2C, "", "opens"),
    (person.VK_ESCAPE, "", "opens"), (0xB4, "", "opens"),  # the key that starts mail
    (TAB, "", ""), (DOWN_ARROW, "", ""), (0x2E, "", ""), (0x14, "", ""),
    (0x10, "ctrl", ""), (0xA0, "win", ""), (0xA5, "ctrl", ""), (person.VK_RWIN, "", ""), (ALT, "", "")])
def test_what_a_key_does(vk, held, kind):
    assert person.kind_of_key(vk, *(x in held.split() for x in ("ctrl", "alt", "win", "right_alt"))) == kind


def test_what_they_type_counts_before_it_arrives_and_what_opens_a_window_only_after(desk):
    """The guard looks before the key is delivered: a text key proves that they type, but a window that is there by
    then did not come because of this Enter."""
    seen = []
    watch = desk.watch = PersonWatch(on_press=lambda: seen.append((bool(watch.typed_at), bool(watch.opened_at))))
    desk.types(ENTER)
    assert seen == [(False, False)] and watch.opened_at == watch.entered_at > 0
    desk.types(A)
    assert seen[1] == (True, True)
    at, was = watch.typed_at, watch.entered_at
    desk.types(ENTER, held=[CTRL])
    assert watch.typed_at == at and watch.entered_at == was < watch.opened_at
    desk.key(A)
    desk.last += 80
    down = watch.key_tick
    up = person.KBDLLHOOKSTRUCT(A, 0, 0, desk.last, 0)
    desk.watch._key(UP, ctypes.addressof(up))
    assert watch.key_tick == desk.last > down


def test_letting_go_of_alt_is_when_they_switch(desk):
    watch = desk.watch = PersonWatch()
    desk.key(ALT)
    desk.held.add(ALT)
    desk.types(TAB)
    first = watch.switched_at
    time.sleep(0.02)
    desk.key(person.VK_LMENU, UP)
    assert watch.switched_at > first > 0
    was = watch.switched_at
    desk.types(A, held=[ALT])  # and this time it is no switch
    assert watch.switched_at == was
