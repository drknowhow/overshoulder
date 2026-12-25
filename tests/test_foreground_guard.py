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
from overshoulder.driver.person import PersonWatch, Press  # noqa: E402

LETTER, MAIL = 0x10, 0x11  # the person's window, and another program's
APP, DIALOG, NEW = 0x20, 0x21, 0x22  # the agent's window, a dialog of it, a new window of the same program
TASKBAR, FOLDER = 0x30, 0x31  # both are explorer.exe
PIDS = {LETTER: 1, MAIL: 2, APP: 3, DIALOG: 3, NEW: 3, TASKBAR: 4, FOLDER: 4}
PROGRAMS = {1: "word.exe", 2: "outlook.exe", 3: "excel.exe", 4: "explorer.exe"}


class Desk:
    """What is in front, and what the person does."""

    def __init__(self):
        self.front, self.idle, self.gave, self.gone, self.busy, self.watch = LETTER, 0.0, [], set(), set(), None

    def give(self, hwnd):
        self.gave.append(hwnd)
        self.front = hwnd
        return True

    def presses(self, hwnd):
        self.watch.pressed = Press(hwnd, PIDS[hwnd], PROGRAMS[PIDS[hwnd]], time.monotonic())

    def after(self, hwnd, seconds=0.1):
        """The window in front a moment after this one came there."""
        self.front = hwnd
        time.sleep(seconds)
        return self.front


@pytest.fixture
def desk(monkeypatch):
    d = Desk()

    class Watch:
        ok, pressed, switched_at = True, None, 0.0

        def __init__(self, on_press, mouse):
            assert not mouse, "a mouse hook in the busy gateway would make the person's pointer stutter"
            self.on_press, d.watch = on_press, self

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def look_for_press(self):
            pass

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
        assert desk.after(came) == LETTER
        assert guard.result == bg.GuardResult(stolen=True, restored=True)


def test_while_nobody_uses_the_pc_the_action_is_finished_first(desk):
    desk.idle = 60.0
    with _guard() as guard:
        assert desk.after(APP) == APP  # taken from the front now, it could drop the click
    assert desk.front == LETTER and guard.result.restored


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
    assert desk.after(APP) == LETTER and guard.result.restored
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
            desk.watch.switched_at = time.monotonic()
        else:
            desk.presses({"a press on it": APP, "the taskbar": TASKBAR, "a folder": FOLDER,
                          "another program": MAIL}[how])
        assert desk.after(APP) == APP and not guard.result.stolen
        assert desk.after(LETTER) == LETTER  # they are back at their letter, and have pressed nothing since
        assert desk.after(APP) == LETTER


def test_a_window_they_reach_through_the_taskbar_or_alt_tab_stays(desk):
    with _guard():
        assert desk.after(TASKBAR) == TASKBAR
        time.sleep(bg.GUARD_S)  # they take their time to choose
        assert desk.after(APP) == APP


def test_a_press_in_their_own_window_is_no_reason_to_leave_it(desk):
    with _guard():
        desk.presses(LETTER)
        assert desk.after(APP) == LETTER
        assert desk.after(NEW) == NEW  # but a link there may have opened a new window


def test_a_new_window_is_left_alone_when_they_work_in_the_same_program(desk, monkeypatch):
    monkeypatch.setitem(PIDS, LETTER, PIDS[APP])
    with _guard():
        assert desk.after(APP) == LETTER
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
        assert desk.after(APP) == MAIL


def test_an_app_that_keeps_coming_is_left_there_and_reported(desk):
    with _guard() as guard:
        for _ in range(bg.GUARD_TRIES):
            assert desk.after(APP, 0.02) == LETTER
        assert desk.after(APP, 0.02) == APP
    assert guard.result == bg.GuardResult(stolen=True, restored=False) and len(desk.gave) == bg.GUARD_TRIES


def test_their_app_may_take_its_time_to_come_back(desk, monkeypatch):
    monkeypatch.setattr(bg, "set_foreground", lambda h: False)  # it is busy: not in front yet
    with _guard() as guard:
        assert desk.after(APP, 0.02) == APP and not guard.result.restored
        desk.after(LETTER, 0.02)
        assert guard.result == bg.GuardResult(stolen=True, restored=True)


def test_no_window_in_front_after_a_try_is_put_right(desk):
    """That is left when the app was still on its way to the front; their keys would go nowhere."""
    give = desk.give
    desk.give = lambda h: give(0) and False
    with _guard() as guard:
        desk.after(APP, 0.02)
        desk.give = give
        assert desk.after(0) == LETTER
        assert guard.result == bg.GuardResult(stolen=True, restored=True)


@pytest.mark.parametrize("why", ["their app is slow", "they went elsewhere", "nothing came in front before"])
def test_no_window_in_front_can_be_right(desk, why):
    with _guard():
        if why != "nothing came in front before":
            desk.after(APP)
        desk.gave.clear()
        if why == "their app is slow":
            desk.busy.add(LETTER)
        elif why == "they went elsewhere":
            desk.watch.switched_at = time.monotonic()
        assert desk.after(0) == 0 and not desk.gave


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


def test_without_its_hook_the_guard_leaves_what_may_be_theirs(desk, monkeypatch):
    ticks = [5]
    monkeypatch.setattr(inp, "last_input_tick", lambda: ticks[0])
    with _guard():
        desk.watch.ok = False
        assert desk.after(APP) == LETTER  # nobody touched anything
        ticks[0] = 6
        assert desk.after(APP) == APP


def test_a_fault_in_the_guard_is_not_the_actions(desk, monkeypatch):
    monkeypatch.setattr(bg.w, "app_pid", lambda h: 1 / 0)
    with _guard():
        desk.after(APP)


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
    monkeypatch.setattr(person, "press_at", lambda x, y: Press(1, whose[0], "", time.monotonic()))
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


def test_the_keyboard_hook_opens_and_closes():
    n = threading.active_count()
    with PersonWatch(mouse=False) as watch:
        assert watch.ok and threading.active_count() == n + 1
    assert threading.active_count() == n
