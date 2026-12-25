"""A click by x/y lands on whatever is drawn there. In an app that paints its own buttons, UI Automation
names nothing at the point, so the text on screen there is read with OCR and a consequential label
(Delete, Send...) needs the person's approval, as it does for a named control."""

import ctypes
import ctypes.wintypes as wt
import json
import sys
import time
from pathlib import Path

import pytest
from PIL import Image

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from bghelpers import NetApp, live_service  # noqa: E402
from test_gateway import BoundScope, FakeScope, gw  # noqa: E402, F401

from overshoulder import locate  # noqa: E402
from overshoulder import settings as st  # noqa: E402
from overshoulder.driver import display, ocr  # noqa: E402
from overshoulder.driver.ocr import Phrase, Word  # noqa: E402
from overshoulder.driver.windows import Rect  # noqa: E402
from overshoulder.gateway import errors as E  # noqa: E402
from overshoulder.gateway.core import Target  # noqa: E402

DRAWN = Path(__file__).with_name("drawnapp.ps1")


def phrase(text, left, top, right, bottom):
    return Phrase((Word(text, Rect(left, top, right, bottom)),))


# Three painted buttons 110 x 40 with 16 px labels, as in drawnapp.ps1.
BUTTONS = [phrase("Save", 54, 42, 96, 58), phrase("Open", 181, 42, 229, 58), phrase("Delete", 308, 42, 364, 58)]


def test_the_label_in_the_middle_of_a_button_is_found_from_its_corner():
    assert locate.nearest_label(BUTTONS, 285, 33) == "Delete"  # top-left inside the Delete button
    assert locate.nearest_label(BUTTONS, 75, 50) == "Save"


def test_the_nearest_label_wins_over_a_consequential_neighbour():
    assert locate.nearest_label(BUTTONS, 135, 50) == "Save"  # in the gap, nearer Save than Delete


def test_a_point_far_from_any_text_has_no_label():
    assert locate.nearest_label(BUTTONS, 200, 150) == ""


def test_a_label_that_only_one_picture_of_the_window_has_is_read(monkeypatch):
    """An app may be caught halfway through painting in the one, or show nothing in the other."""
    says = {"red": "Delete", "blue": "", "green": "Open"}  # what is written in a picture of this colour
    reads = []

    def picture(color):
        img = Image.new("RGB", (100, 100), color)
        if color != "black":
            img.putpixel((99, 99), (0, 0, 0))
        return img

    def scan(img):
        color = {(255, 0, 0): "red", (0, 0, 255): "blue", (0, 128, 0): "green"}[img.getpixel((0, 0))]
        reads.append(color)
        return [[phrase(says[color], 20, 20, 60, 36)]] if says[color] else [[]]

    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr, "scan", scan)

    def label(window, printed, scope=BoundScope):
        monkeypatch.setattr(locate.capture, "window_image", lambda h, rect: picture(window))
        monkeypatch.setattr(locate.capture, "printed_image", lambda h, rect: picture(printed))
        return locate.label_at(scope(), 30, 25)

    assert label("red", "blue") == "Delete" and label("blue", "red") == "Delete"
    assert label("green", "red") == "Delete\nOpen" and label("blue", "blue") == ""
    reads.clear()
    assert label("red", "red") == "Delete" and reads == ["red"]  # the same picture is read once
    assert label("black", "red") == "Delete" and reads == ["red"] * 2  # and an empty one not at all
    monkeypatch.setattr(locate.capture, "grab", lambda rect: picture("red"))
    assert label("blue", "blue", FakeScope) == "Delete"  # a screen has only the one


def test_a_word_that_a_pass_splits_or_another_one_cuts_is_read(monkeypatch):
    def words(*parts):
        return [Phrase(tuple(Word(text, Rect(left, 20, right, 36)) for text, left, right in parts))]

    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr, "scan", lambda img: [words(("ete", 40, 60)), words(("Del", 20, 38), ("ete", 40, 60)), []])
    monkeypatch.setattr(locate.capture, "grab", lambda rect: Image.linear_gradient("L").convert("RGB"))
    assert locate.label_at(FakeScope(), 50, 25).split("\n") == ["ete", "Del ete", "Delete"]


def test_each_of_two_texts_at_a_point_is_judged(gw):  # noqa: F811
    g, token, lease_id, _ = gw
    g.checks.dialog_text = lambda h: "Delete 3 files?"
    point = Target("point", x=5, y=5, hwnd=0x10)
    for label in ("Open\nDelete", "Open\nOK"):
        g.checks.label_at = lambda s, x, y, label=label: label
        with pytest.raises(E.ApprovalDenied, match=repr(label.split("\n")[1])):
            g.run(token, lease_id, "click", lambda t, p: None, target=point)


def test_a_painted_delete_is_read_every_time(tmp_path):
    """Live, right of every monitor and never in front. The usual picture of such a window mostly lacks what the app
    painted last."""
    if not NetApp.COMPILER.exists() or not ocr.available():
        pytest.skip("no .NET Framework or no Windows OCR here")
    s = live_service(tmp_path)
    token = s.gw.registry.add("label-test", window="allow")
    with NetApp(tmp_path, "painted") as app:
        lease = s.acquire(token, f"window:{app.hwnd['main']}")["lease_id"]
        at = _in_its_pixels(app.hwnd["main"])
        assert all("Delete" in locate.label_at(s._scope(lease), *at(280, 36)).split("\n") for _ in range(6))
        with pytest.raises(E.ApprovalDenied, match="'Delete'"):
            s.act(token, lease, "click", x=at(325, 50)[0], y=at(325, 50)[1], method="background")
        s.release(token, lease)


def _in_its_pixels(hwnd):
    """at(x, y): a point of the window's own pixels, on screen."""
    o, k = wt.POINT(0, 0), display.window_scale(hwnd)
    ctypes.windll.user32.ClientToScreen(hwnd, ctypes.byref(o))
    return lambda x, y: (o.x + round(x * k), o.y + round(y * k))


def test_a_point_click_on_a_drawn_delete_needs_approval(gw):  # noqa: F811
    g, token, lease_id, _ = gw
    g.checks.label_at = lambda s, x, y: "Delete"
    calls = []
    with pytest.raises(E.ApprovalDenied, match="Delete"):
        g.run(token, lease_id, "click", lambda t, p: calls.append(1), target=Target("point", x=5, y=5))
    assert calls == []


def test_a_point_click_on_a_harmless_label_goes_ahead(gw):  # noqa: F811
    g, token, lease_id, _ = gw
    g.checks.label_at = lambda s, x, y: "Open"
    assert g.run(token, lease_id, "click", lambda t, p: "done", target=Target("point", x=5, y=5))["ok"]


def test_a_drop_onto_drawn_trash_needs_approval(gw):  # noqa: F811
    g, token, lease_id, _ = gw
    g.checks.label_at = lambda s, x, y: "Trash" if (x, y) == (50, 50) else ""
    with pytest.raises(E.ApprovalDenied, match="Trash"):
        g.run(token, lease_id, "drag", lambda t, p: None, target=Target("point", x=5, y=5),
              to_target=Target("point", x=50, y=50))


def test_a_point_whose_text_cannot_be_read_is_asked_about(gw):  # noqa: F811
    g, token, lease_id, _ = gw

    def broken(s, x, y):
        raise RuntimeError("capture failed")

    g.checks.label_at = broken
    with pytest.raises(E.ApprovalDenied, match="could not be read"):
        g.run(token, lease_id, "click", lambda t, p: None, target=Target("point", x=5, y=5))


def test_keys_and_element_targets_are_not_read(gw):  # noqa: F811
    g, token, lease_id, _ = gw
    asked = []
    g.checks.label_at = lambda s, x, y: asked.append((x, y)) or "Delete"
    g.run(token, lease_id, "type", lambda t, p: None, params={"text": "x"})
    g.run(token, lease_id, "click", lambda t, p: None,
          target=Target("element", rect=Rect(0, 0, 10, 10), name="Open", hwnd=0x10))
    assert asked == []


def test_with_ocr_turned_off_point_clicks_are_not_read(gw):  # noqa: F811
    g, token, lease_id, _ = gw
    g.settings_source = lambda: st.Settings(input_mode="full", ocr_enabled=False)
    g.checks.label_at = lambda s, x, y: "Delete"
    assert g.run(token, lease_id, "click", lambda t, p: "done", target=Target("point", x=5, y=5))["ok"]


@pytest.mark.desktop
def test_an_xy_click_on_a_painted_delete_asks_and_one_on_save_goes(tmp_path):
    from test_desktop_background import _wait_window
    from test_desktop_drag import _launch

    from overshoulder.gateway.core import gateway_for_tests
    from overshoulder.service import Service

    s = Service(gateway_for_tests(tmp_path), shots_dir=tmp_path / "shots")
    token = s.gw.registry.add("label-test", window="allow")
    out = tmp_path / "drawn.json"
    proc = _launch(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(DRAWN), str(out)])
    try:
        hwnd = _wait_window(r"^Overshoulder drawn test$")
        end = time.time() + 20
        while time.time() < end and not out.exists():
            time.sleep(0.1)
        time.sleep(0.5)
        lease = s.acquire(token, f"window:{hwnd}")["lease_id"]
        at = _in_its_pixels(hwnd)
        x, y = at(290, 36)  # near the Delete button's corner, off its label
        with pytest.raises(E.ApprovalDenied, match="Delete"):
            s.act(token, lease, "click", x=x, y=y, method="background")
        x, y = at(170, 60)  # the Open button
        assert s.act(token, lease, "click", x=x, y=y, method="background")["ok"]
        end = time.time() + 5
        while time.time() < end and "Open" not in json.loads(out.read_text(encoding="utf-8-sig"))["clicked"]:
            time.sleep(0.1)
        assert json.loads(out.read_text(encoding="utf-8-sig"))["clicked"] == ["Open"]
        s.release(token, lease)
    finally:
        proc.kill()
