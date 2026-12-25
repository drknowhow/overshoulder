import subprocess
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from overshoulder.driver import windows  # noqa: E402
from overshoulder.driver.input import OURS  # noqa: E402
from overshoulder.driver.person import BUTTON_DOWN, WM_MOUSEMOVE  # noqa: E402
from overshoulder.watchdog import HUMAN_REASON, HeldButton, WatchdogState, parse_hotkey  # noqa: E402

DRIVING = {"paused": None, "active": {"client": "a"}}


def test_physical_input_while_driving_pauses():
    s = WatchdogState(idle_resume_s=5)
    s.on_physical_input(100.0)
    assert s.decide(101.0, DRIVING) == "pause"


def test_no_pause_when_nobody_is_driving():
    s = WatchdogState()
    s.on_physical_input(100.0)
    assert s.decide(101.0, {"paused": None, "active": None}) is None


def test_resumes_only_after_the_person_goes_idle():
    s = WatchdogState(idle_resume_s=5)
    s.on_physical_input(100.0)
    assert s.decide(101.0, DRIVING) == "pause"
    paused = {"paused": HUMAN_REASON, "active": {"client": "a"}}
    assert s.decide(103.0, paused) is None
    assert s.decide(106.0, paused) == "resume"


def test_never_resumes_a_panic():
    s = WatchdogState(idle_resume_s=5)
    s.on_physical_input(100.0)
    s.decide(101.0, DRIVING)
    panic = "panic hotkey; an operator must resume"
    assert s.decide(101.5, {"paused": panic, "pauses": {"panic": panic}, "active": None}) is None
    assert s.decide(200.0, {"paused": panic, "pauses": {"panic": panic}, "active": None}) is None


def test_daemon_unreachable_changes_nothing():
    s = WatchdogState()
    s.on_physical_input(100.0)
    assert s.decide(101.0, None) is None


def test_parse_hotkey_requires_a_modifier():
    mods, vk = parse_hotkey("ctrl+alt+p")
    assert vk == ord("P") and mods & 0x3 == 0x3
    with pytest.raises(ValueError):
        parse_hotkey("p")


@pytest.mark.parametrize("wrong", ["ctrl+a+p", "ctrl+win+p", "ctrl+p+win", "alt+win", "win+p", "ctrl+alt"])
def test_a_panic_key_that_windows_would_take_as_another_is_refused(wrong):
    """RegisterHotKey fires on exactly the keys it is given, so none may be left out in silence."""
    with pytest.raises(ValueError, match="any of ctrl, alt and shift.* and one other key"):
        parse_hotkey(wrong)


def test_the_agents_pointer_shows_its_last_action_point_for_a_while():
    from overshoulder.watchdog import POINTER_SHOW_S, agents_in, pointer_target
    a, b = ({"client": c, "place": n, "pointer": {"x": n, "y": 20, "at": 100.0}} for n, c in ((0, "a"), (2, "b")))
    agents = agents_in({"agents": [a, b], "active": a, "pointer": a["pointer"]})
    assert [pointer_target(agents.get(n), 101.0) for n in range(3)] == [(0, 20), None, (2, 20)]
    assert pointer_target(b, 100.0 + POINTER_SHOW_S + 1) is None  # gone a while after the last action
    assert not agents_in({"agents": [], "active": None}) and not agents_in(None)
    old = {"active": {"client": "a"}, "pointer": b["pointer"]}  # a gateway of 0.1
    assert pointer_target(agents_in(old)[0], 101.0) == (2, 20) and not agents_in({**old, "active": None})


@pytest.fixture
def held():
    """An agent's drag from (10, 20) that has got to (30, 20), whether its program runs, and what was let go."""
    runs, let_go = {7: True}, []
    button = HeldButton(lambda x, y: let_go.append((x, y)), runs.get)
    button.gateway = 7
    button.saw(BUTTON_DOWN[0], 10, 20, OURS)
    button.saw(WM_MOUSEMOVE, 30, 20, OURS)
    return button, runs, let_go


def test_a_button_that_a_drag_left_down_is_let_go_of_where_the_drag_began(held):
    button, runs, let_go = held
    button.look()
    assert let_go == []  # the drag may only be slow
    button.saw(WM_MOUSEMOVE, 90, 90, 0)  # the person moves on
    button.saw(BUTTON_DOWN[1] + 1, 90, 90, 0)  # and lets go of the other button
    button.gateway = 8  # another one runs by now
    runs[7] = False
    button.look()
    button.look()
    assert let_go == [(10, 20)]


@pytest.mark.parametrize("message, extra", [(BUTTON_DOWN[0] + 1, OURS), (BUTTON_DOWN[0] + 1, 0),
                                            (BUTTON_DOWN[0], 0)])
def test_a_button_that_is_up_or_that_the_person_holds_is_left_alone(held, message, extra):
    button, runs, let_go = held
    button.saw(message, 30, 20, extra)
    runs[7] = False
    button.look()
    assert let_go == []


def test_the_mark_fits_into_what_windows_hands_on_for_a_mouse_event():
    assert OURS < 2**32


def test_only_the_button_that_drags_is_let_go_of():
    let_go = []
    button = HeldButton(lambda x, y: let_go.append((x, y)), lambda pid: False)
    button.gateway = 7
    button.saw(BUTTON_DOWN[1], 10, 20, OURS)
    button.look()
    assert let_go == []


def test_letting_go_is_tried_again_when_it_fails(held, monkeypatch):
    button, runs, let_go = held

    def locked(x, y):
        raise OSError("the PC is locked")

    def gone(*args, **kw):
        raise BrokenPipeError

    works, button._let_go = button._let_go, locked
    runs[7] = False
    monkeypatch.setattr("builtins.print", gone)  # its output has nowhere to go, and the panic key needs this thread
    button.look()
    button._let_go = works
    button.look()
    monkeypatch.undo()
    assert let_go == [(10, 20)]


def test_a_program_that_has_ended_does_not_run():
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    assert windows.is_running(child.pid)
    child.communicate(b"\n")
    assert not windows.is_running(child.pid)  # although a handle of it is still open here
