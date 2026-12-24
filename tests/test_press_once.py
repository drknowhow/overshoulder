"""Nothing is sent twice, live: an app right of every monitor with a button that keeps it busy, one that opens a
dialog, one that closes the window, a slow text field and a slow web page. Each must see one press or one text,
and an agent that gets no answer must be told to look, not to try again."""

import ctypes
import ctypes.wintypes as wt
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from bghelpers import Win32App  # noqa: E402

from overshoulder.driver import background as bg  # noqa: E402
from overshoulder.gateway.core import gateway_for_tests  # noqa: E402
from overshoulder.gateway.errors import GatewayError  # noqa: E402
from overshoulder.service import Service  # noqa: E402

SLOW_S = 3.4  # 0.1.0 pressed again after 3 s


@pytest.fixture
def slow(tmp_path, monkeypatch):
    """(app, act, look): the slow app, act(action, ...) and look() on it as an agent."""
    monkeypatch.setattr(bg, "ANSWER_S", 1.0, raising=False)
    s = Service(gateway_for_tests(tmp_path), shots_dir=tmp_path / "shots")
    token = s.gw.registry.add("agent", window="allow")
    with Win32App("slow", SLOW_S) as app:
        lease = s.acquire(token, f"window:{app.hwnd['main']}")["lease_id"]

        def act(action, name=None, **kw):
            if name:
                kw["ref"] = s.find(token, lease, name=name)[0]["ref"]
            elif action == "type":
                kw["ref"] = s.find(token, lease, auto_id="301")[0]["ref"]
            return s.act(token, lease, action, **kw)

        yield app, act, lambda: s.observe(token, lease)


def _page_point(app, x: int) -> dict:
    r = wt.RECT()
    ctypes.windll.user32.GetWindowRect(wt.HWND(app.hwnd["page"]), ctypes.byref(r))
    return {"x": r.left + x, "y": r.top + 40}


def _text(app) -> str:
    buf = ctypes.create_unicode_buffer(100)
    ctypes.windll.user32.SendMessageW(wt.HWND(app.hwnd["edit"]), 0x0D, 100, buf)  # WM_GETTEXT
    return buf.value


@pytest.mark.parametrize("action", ["invoke", "click"])
def test_a_button_that_keeps_the_app_busy_is_pressed_once(slow, action):
    app, act, _ = slow
    with pytest.raises(GatewayError, match="sent once.*look") as e:
        act(action, "Slow")
    assert e.value.code == "no_answer"
    app.wait_idle()
    assert app.pressed == ["Slow"]


def test_a_button_that_opens_a_dialog_did_its_work(slow):
    """The press returns only when the dialog is answered, which is no reason to press again or to say no."""
    app, act, _ = slow
    assert act("invoke", "Ask")["result"]["attempts"] == [{"method": "button_message", "ok": True}]
    assert act("invoke", "Done")["verify"]["changed"]
    assert app.wait_pressed(2) == ["Ask", "Done"]


def test_a_button_that_closes_its_window_did_its_work(slow):
    app, act, _ = slow
    assert act("click", "Quit")["verify"]["window_closed"]
    assert app.wait_pressed() == ["Quit"]


def test_a_web_page_that_changes_late_gets_one_click(slow):
    app, act, _ = slow
    out = act("click", **_page_point(app, 40))
    assert app.wait_pressed() == ["page"]
    assert out["verify"]["changed"] and "note" not in out["result"]


def test_a_click_that_shows_nothing_is_left_to_the_agents_eyes(slow):
    app, act, _ = slow
    out = act("click", **_page_point(app, 140))
    assert app.wait_pressed() == ["page"]
    assert "sent once" in out["result"]["note"] and "look" in out["result"]["note"]


def test_text_a_field_takes_late_arrives_once(slow):
    app, act, _ = slow
    with pytest.raises(GatewayError) as e:
        act("type", text="abc")
    assert e.value.code == "no_answer"
    app.wait_idle()
    assert _text(app) == "abc" and app.said == ["text abc"]


def test_waiting_for_a_busy_app_leaves_the_desktop_to_others(slow, monkeypatch):
    from overshoulder import settings as st
    from overshoulder import waits
    app, _, _ = slow
    held = []

    class Desk:
        def __enter__(self):
            self.since = time.monotonic()

        def __exit__(self, *exc):
            held.append(time.monotonic() - self.since)

    window = type("W", (), {"hwnd": app.hwnd["main"], "title": "slow", "process": "python.exe"})
    monkeypatch.setattr(waits, "_match_windows", lambda *a: [window])  # tool windows are not listed
    app.busy(2)
    out = waits.wait([{"kind": "element_appears", "hwnd": app.hwnd["main"], "name": "Slow"}],
                     st.Settings(poll_interval_ms=100), 10, lock=Desk())
    assert out["fired"] and out["after_s"] > 1 and max(held) < 1


def test_a_busy_app_is_sent_nothing_and_says_so_at_once(slow):
    """What it is sent now, it would take when it wakes, on whatever is there by then."""
    app, act, look = slow
    app.busy(SLOW_S)
    t0 = time.monotonic()
    for doing in (lambda: act("click", **_page_point(app, 140)), look):
        with pytest.raises(GatewayError) as e:
            doing()
        assert e.value.code == "app_busy"
    assert time.monotonic() - t0 < SLOW_S - 0.5
    app.wait_idle()
    assert app.pressed == []
