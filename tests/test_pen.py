"""The agent's own pen: which windows it is for, what it sends, and what it leaves behind. No input here: Windows'
part is a stand-in. The real one draws in test_desktop_focus.py."""

import sys

import pytest

if sys.platform != "win32":
    pytest.skip("Windows-only driver", allow_module_level=True)

from test_actions import POINT, FakeScope, env  # noqa: E402, F401

from overshoulder import actions as A  # noqa: E402
from overshoulder.driver import background as bg  # noqa: E402
from overshoulder.driver import pen, unseen  # noqa: E402
from overshoulder.gateway.core import Target  # noqa: E402

DROP = Target("point", x=300, y=400)
WINUI = "Microsoft.UI.Content.DesktopChildSiteBridge"
TOP, ORDINARY = 0x10, 0x200100  # Paint's window style


class FakeWindows:
    """The calls that pen.py makes, and unseen.stays_behind. sent: (x, y, flags) of what the pen did; style: the
    window's."""

    def __init__(self, style=ORDINARY, origin=0, refuse_from=None, owner=0, never=0):
        self.style, self.origin, self.refuse_from, self.owner = style, origin, refuse_from, owner
        self.never = never  # a part of the style that this window does not take
        self.sent, self.styles, self.devices, self.mark = [], [], 0, 0

    def GetSystemMetrics(self, _):
        return self.origin

    def CreateSyntheticPointerDevice(self, kind, count, feedback):
        self.devices += 1
        return 0x77

    def DestroySyntheticPointerDevice(self, _):
        self.devices -= 1
        self.ended_behind = bool(self.style & bg.WS_EX_NOACTIVATE)

    def InjectSyntheticPointerInput(self, _, info, count):
        if self.refuse_from is not None and len(self.sent) >= self.refuse_from:
            return 0
        p = info._obj.penInfo.pointerInfo
        self.sent.append((p.ptPixelLocation.x, p.ptPixelLocation.y, p.pointerFlags))
        self.styles.append(self.style)
        return 1

    def GetWindow(self, hwnd, _):
        return self.owner

    def GetWindowLongPtrW(self, hwnd, _):
        return self.style

    def SetWindowLongPtrW(self, hwnd, _, style):
        self.style = style & ~self.never

    def SetPropW(self, hwnd, name, value):
        self.mark = value

    def RemovePropW(self, hwnd, name):
        self.mark = 0


@pytest.fixture
def windows(monkeypatch):
    def use(at=lambda x, y: TOP, **kw):
        fake = FakeWindows(**kw)
        monkeypatch.setattr(pen, "user32", fake)
        monkeypatch.setattr(unseen, "user32", fake)
        monkeypatch.setattr(unseen.w, "mark_of", lambda hwnd: (fake.mark >> 8, fake.mark & 0xFF))
        monkeypatch.setattr(pen.w, "window_at", at)
        monkeypatch.setattr(pen, "SETTLE_S", 0.0)
        monkeypatch.setattr(pen, "answers", lambda top, timeout_s: True)
        return fake
    return use


def test_a_stroke_goes_down_along_the_line_and_up_while_the_window_stays_behind(windows):
    fake = windows()
    pen.drag(TOP, 10, 20, 110, 220)
    assert fake.sent[0] == (10, 20, pen.DOWN) and fake.sent[-1] == (110, 220, pen.UP)
    assert {flags for _, _, flags in fake.sent[1:-1]} == {pen.UPDATE} and fake.sent[-2][:2] == (110, 220)
    assert all(style & bg.WS_EX_NOACTIVATE for style in fake.styles)
    assert (fake.style, fake.devices) == (ORDINARY, 0)


@pytest.mark.parametrize("kw, asks", [({}, True), ({"owner": 0x99}, False), ({"style": bg.WS_EX_TOOLWINDOW}, False)])
def test_a_window_keeps_its_taskbar_button_and_one_without_gets_none(windows, kw, asks):
    fake = windows(**kw)
    before = fake.style
    pen.tap(TOP, 5, 6)
    assert {bool(style & unseen.WS_EX_APPWINDOW) for style in fake.styles} == {asks} and fake.style == before


def test_a_double_click_is_two_taps(windows):
    fake = windows()
    pen.tap(TOP, 5, 6, count=2)
    assert fake.sent == [(5, 6, pen.DOWN), (5, 6, pen.UP)] * 2


def test_only_the_press_needs_the_window_on_top(windows, monkeypatch):
    """The rest of a stroke goes to the app, whatever lies over it by then."""
    fake, lifted = windows(at=lambda x, y: 0x99), []
    monkeypatch.setattr(unseen, "press", lambda top, x, y, down: (lifted.append((top, x, y)), down()))
    pen.drag(TOP, 10, 20, 110, 220)
    assert lifted == [(TOP, 10, 20)] and fake.sent[0] == (10, 20, pen.DOWN) and fake.sent[-1] == (110, 220, pen.UP)
    pen.tap(TOP, 5, 6, count=2)
    assert lifted[1:] == [(TOP, 5, 6)] * 2


def test_a_window_that_comes_over_it_between_two_taps_gets_none(windows, monkeypatch):
    def refuse(*a):
        raise bg.BackgroundUnsupported("another window covers this one there")

    fake = windows(at=lambda x, y: TOP if len(fake.sent) < 2 else 0x99)
    monkeypatch.setattr(unseen, "press", refuse)
    with pytest.raises(bg.NoAnswer, match="another window covers"):
        pen.tap(TOP, 5, 6, count=2)
    assert len(fake.sent) == 2 and (fake.style, fake.devices) == (ORDINARY, 0)


def test_a_window_that_never_comes_in_front_keeps_that(windows):
    fake = windows(style=bg.WS_EX_NOACTIVATE)
    pen.tap(TOP, 5, 6)
    assert fake.style == bg.WS_EX_NOACTIVATE


def test_a_stroke_that_is_stopped_has_no_end_and_the_pen_is_gone_before_the_window_may_come(windows):
    fake = windows()

    def stop():
        if len(fake.sent) > 4:
            raise RuntimeError("stopped")

    with pytest.raises(RuntimeError, match="stopped"):
        pen.drag(TOP, 10, 20, 110, 220, abort=stop)
    assert [flags for _, _, flags in fake.sent] == [pen.DOWN] + [pen.UPDATE] * 4 and fake.ended_behind
    assert (fake.style, fake.devices) == (ORDINARY, 0)


@pytest.mark.parametrize("how, why", [
    ({"owner": 0x98, "at": lambda x, y: 0x99}, "another window covers"),
    ({"origin": -1920}, "a monitor lies left"),
    ({"refuse_from": 0}, "refused the pen"),
    ({"never": bg.WS_EX_NOACTIVATE}, "can't be kept from coming in front"),
])
def test_where_the_pen_cannot_draw_nothing_is_sent(windows, how, why):
    fake = windows(**how)
    with pytest.raises(bg.BackgroundUnsupported, match=why):
        pen.drag(TOP, 10, 20, 110, 220)
    assert (fake.sent, fake.style, fake.devices) == ([], ORDINARY, 0)


def test_a_pen_refused_on_the_way_is_no_reason_to_draw_the_line_again(windows):
    fake = windows(refuse_from=3)
    with pytest.raises(bg.NoAnswer, match="on the way"):
        pen.drag(TOP, 10, 20, 110, 220)
    assert (len(fake.sent), fake.style, fake.devices) == (3, ORDINARY, 0)


# -- the ladder ------------------------------------------------------------------------------------

@pytest.fixture
def winui(env, monkeypatch):  # noqa: F811
    """A window whose content is WinUI 3, and what is done in it."""
    calls, p = env
    did = []
    monkeypatch.setattr(A.bg, "deepest_child_at", lambda top, x, y: 0x30)
    monkeypatch.setattr(A.w, "class_name", lambda h: WINUI if h == 0x30 else "MSPaintApp")
    monkeypatch.setattr(A.pen, "tap", lambda *a: did.append(("tap", *a)))
    monkeypatch.setattr(A.pen, "drag", lambda *a, abort: did.append(("drag", *a)))
    monkeypatch.setattr(A.bg, "post_click", lambda *a: did.append(("posted", *a)))
    monkeypatch.setattr(A.bg, "post_drag", lambda *a, **k: did.append(("posted", *a)))
    monkeypatch.setattr(A.inp, "drag", calls.hook("real_drag"))
    return did, calls, p


def test_clicks_and_drags_in_a_winui_window_are_the_pens(winui):
    did, calls, p = winui
    ladder = A.Ladder(FakeScope(), p, "background")
    assert ladder.press(None, POINT, count=2).method == "pen_tap"
    out = A.Ladder(FakeScope(), p, "background").drag(POINT, DROP).to_dict()
    assert out["method"] == "pen_drag" and out["background"] and "ignore a pen" in out["note"]
    assert did == [("tap", TOP, 50, 60, 2), ("drag", TOP, 50, 60, 300, 400)]
    assert calls.count("background_target") == 3 and "real_input" not in calls


def test_a_right_click_there_is_posted(winui):
    did, _, p = winui
    assert A.Ladder(FakeScope(), p, "background").press(None, POINT, button="right").method == "posted_click"
    assert did == [("posted", TOP, 50, 60, "right", 1)]


def test_a_covered_canvas_takes_their_mouse_only_when_that_is_allowed(winui, monkeypatch):
    did, calls, p = winui

    def covered(*a, **k):
        raise bg.BackgroundUnsupported("another window covers this one there")

    monkeypatch.setattr(A.pen, "drag", covered)
    with pytest.raises(A.NeedsRealInput, match="covers this one"):
        A.Ladder(FakeScope(), p, "background").drag(POINT, DROP)
    assert "real_drag" not in calls
    assert A.Ladder(FakeScope(), p, "auto").drag(POINT, DROP).method == "real_drag"
    assert did == []


def test_other_windows_get_messages_as_before():
    assert not any(cls in pen.WINUI for cls in ("Afx:1", "Edit", bg.WEB_PAGE, "TkChild", "SysListView32"))
