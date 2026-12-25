import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from overshoulder.driver.person import BUTTON_DOWN, BUTTON_UP, WM_MOUSEMOVE  # noqa: E402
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
    from overshoulder.watchdog import POINTER_SHOW_S, pointer_target
    status = {"active": {"client": "a"}, "pointer": {"x": 10, "y": 20, "at": 100.0, "client": "a"}}
    assert pointer_target(status, 101.0) == (10, 20)
    assert pointer_target(status, 100.0 + POINTER_SHOW_S + 1) is None  # gone a while after the last action
    assert pointer_target({**status, "active": None}, 101.0) is None  # gone when the scope is released
    assert pointer_target(None, 101.0) is None  # daemon down


@pytest.fixture
def held():
    """An agent's drag from (10, 20) that has got to (30, 20), with the clock and what was let go."""
    now, let_go = [100.0], []
    button = HeldButton(lambda x, y: let_go.append((x, y)), lambda: now[0])
    button.saw(BUTTON_DOWN[0], 10, 20, True)
    button.saw(WM_MOUSEMOVE, 30, 20, True)
    return button, now, let_go


def test_a_button_that_a_drag_left_down_is_let_go_of_where_the_drag_began(held):
    button, now, let_go = held
    now[0] += 1.9
    button.look()
    assert let_go == []  # the drag may only be slow
    button.saw(WM_MOUSEMOVE, 90, 90, False)  # the person moves on
    now[0] += 0.2
    button.look()
    button.look()
    assert let_go == [(10, 20)]


@pytest.mark.parametrize("ours", [True, False])
def test_a_button_that_somebody_has_let_go_of_is_left_alone(held, ours):
    button, now, let_go = held
    button.saw(BUTTON_UP[0], 30, 20, ours)
    button.saw(BUTTON_DOWN[0], 50, 50, False)  # the person's own drag
    now[0] += 60
    button.look()
    assert let_go == []


def test_letting_go_is_tried_again_when_it_fails(held, capsys):
    button, now, let_go = held

    def locked(x, y):
        raise OSError("the PC is locked")

    works, button._let_go = button._let_go, locked
    now[0] += 3
    button.look()
    button._let_go = works
    button.look()
    assert let_go == [(10, 20)] and "the PC is locked" in capsys.readouterr().out
