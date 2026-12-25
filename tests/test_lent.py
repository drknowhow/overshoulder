"""The person's window and pointer come back when the gateway ends while an agent has them."""

import json
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from test_gateway import PERSON_WINDOW, _borrow_gateway, real  # noqa: E402

from overshoulder.driver import background as bg  # noqa: E402
from overshoulder.driver import input as inp  # noqa: E402
from overshoulder.driver import windows as w  # noqa: E402
from overshoulder.gateway import errors as E  # noqa: E402
from overshoulder.gateway import lent  # noqa: E402
from overshoulder.gateway.core import Target  # noqa: E402

THEIRS, AGENTS, DIALOG, OTHER = 0x10, 0x20, 0x21, 0x30  # DIALOG: of the agent's app
PIDS = {THEIRS: 1, AGENTS: 2, DIALOG: 2, OTHER: 3}


# -- the gateway's note ---------------------------------------------------------------------------

@pytest.mark.parametrize("action, drag", [("click", None), ("drag", [5, 6])])
def test_it_is_there_as_long_as_an_agent_has_them(tmp_path, action, drag):
    g, token, lease, _ = _borrow_gateway(tmp_path, [6.0])
    seen = []

    def perform(t, p):
        with p["borrow"]() as b:
            seen.append(json.loads(g.lent.path.read_text(encoding="utf-8")))
            b.check()
        assert not g.lent.path.exists()

    at = Target("point", x=5, y=6)
    assert g.run(token, lease, action, perform, target=at, **({"to_target": at} if action == "drag" else {}))["ok"]
    note, = seen
    assert (note["pointer"], note["window"], note["agents"], note["drag"]) == ([7, 8], PERSON_WINDOW, 0x10, drag)


def test_it_goes_with_a_step_that_is_refused(tmp_path):
    g, token, lease, _ = _borrow_gateway(tmp_path, [6.0])
    g.checks.bring_forward = lambda hwnd: (_ for _ in ()).throw(E.TargetStale("it is gone"))
    with pytest.raises(E.TargetStale):
        g.run(token, lease, "click", lambda t, p: real(p), target=Target("point", x=5, y=5))
    assert not g.lent.path.exists()


def test_it_stays_while_a_menu_is_left_open_and_goes_when_the_window_goes_back(tmp_path):
    g, token, lease, seen = _borrow_gateway(tmp_path, [6.0])
    g.checks.left_open = lambda *_: True
    assert g.run(token, lease, "click", lambda t, p: real(p), target=Target("point", x=5, y=5))["ok"]
    assert g.lent.path.exists() and not seen["restored"]
    g._give_back(lease)
    assert seen["restored"] and not g.lent.path.exists()


# -- the watchdog's part --------------------------------------------------------------------------

@pytest.fixture
def desk(tmp_path, monkeypatch):
    """A gateway that has ended while its agent dragged something, and what was done about that."""
    done = {"runs": False, "front": AGENTS, "down": True, "did": []}
    monkeypatch.setattr(w, "is_running", lambda pid: done["runs"])
    monkeypatch.setattr(w, "foreground", lambda: done["front"])
    monkeypatch.setattr(w, "is_window", lambda hwnd: hwnd in PIDS)
    monkeypatch.setattr(w, "app_pid", lambda hwnd: PIDS.get(hwnd, 0))
    monkeypatch.setattr(inp, "left_is_down", lambda: done["down"])
    monkeypatch.setattr(inp, "move_cursor", lambda x, y: done["did"].append(("pointer", x, y)))
    monkeypatch.setattr(bg, "set_foreground", lambda hwnd: done["did"].append(("front", hwnd)) or True)
    done["note"] = lent.Lent(tmp_path / lent.LENT_FILE)
    done["note"].note(((7, 8), THEIRS), AGENTS, (5, 6))
    done["look"] = lambda: lent.give_back(done["note"].path, lambda x, y: done["did"].append(("let go", x, y)))
    return done


@pytest.mark.parametrize("front", [AGENTS, DIALOG, 0])
def test_everything_goes_back_once(desk, front):
    desk["front"] = front
    assert desk["look"]() and not desk["look"]()
    assert desk["did"] == [("let go", 5, 6), ("pointer", 7, 8), ("front", THEIRS)]


def test_while_the_gateway_runs_nothing_happens(desk):
    desk["runs"] = True
    assert not desk["look"]() and not desk["did"] and desk["note"].path.exists()


def test_who_has_gone_on_is_left_where_they_are(desk):
    desk.update(front=OTHER, down=False)
    assert not desk["look"]() and not desk["did"] and not desk["note"].path.exists()


def test_a_note_from_long_ago_counts_for_nothing(desk, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + lent.OLD_S + 1)
    assert not desk["look"]() and not desk["did"] and not desk["note"].path.exists()


@pytest.mark.parametrize("text", ["", '{"gateway": 1', "[]", "{}"])
def test_half_a_note_is_none(desk, text):
    desk["note"].path.write_text(text, encoding="utf-8")
    assert not desk["look"]() and not desk["did"]
