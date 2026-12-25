"""The question box on the desk, live but right of every monitor: only a mouse answers it, and it never comes
in front. The clicks are messages the test posts, with what Windows says about where they come from made up;
test_desktop_focus.py clicks it with real ones."""

import ctypes
import ctypes.wintypes as wt
import io
import os
import sys
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from overshoulder import approvals, askbox  # noqa: E402
from overshoulder.driver import windows as w  # noqa: E402

user32 = ctypes.windll.user32
WM_KEYDOWN, WM_CHAR, WM_SYSKEYDOWN, WM_GETTEXT = 0x100, 0x102, 0x104, 0x0D
QUESTION = "agent asks to:\n\n    click on 'Delete'\n\nAllow this once?"


class Asked:
    """An open question; answer() waits for the box to close and returns what ask() would."""

    def __init__(self, seconds=20.0, awake=True, text=QUESTION, picture=None):
        self.stop, self.got = threading.Event(), []
        self.box = askbox._Box("Overshoulder test question", text, picture)
        self.thread = threading.Thread(target=lambda: self.got.append(self.box.run(self.stop, time.time() + seconds)))
        self.thread.start()
        self.until(lambda: self.box.hwnd and w.is_shown(self.box.hwnd))
        if awake:
            self.until(self.box._awake)

    def until(self, done, timeout=5.0):
        end = time.time() + timeout
        while not done() and time.time() < end:
            time.sleep(0.01)
        assert done()

    def post(self, msg, wp=0, lp=0):
        user32.PostMessageW(wt.HWND(self.box.hwnd), msg, wp, lp)

    def click(self, down, up=None):
        for msg, name in ((askbox.WM_LBUTTONDOWN, down), (askbox.WM_LBUTTONUP, up or down)):
            r = self.box.buttons[name]
            self.post(msg, 0, (r.top + 5) << 16 | (r.left + 5))
        self.settle()

    def settle(self):
        """Wait until the box has handled what was posted, as far as it is still there."""
        user32.SendMessageTimeoutW(wt.HWND(self.box.hwnd), 0, 0, 0, 0, 2000, None)
        time.sleep(0.05)

    def answer(self):
        self.thread.join(5)
        assert self.got and not w.is_window(self.box.hwnd)
        return self.got[0]

    def open(self):
        return not self.got and w.is_shown(self.box.hwnd)


@pytest.fixture
def ask(monkeypatch):
    # A box under another one sleeps, so tests that run at the same time in another process need another place.
    right_of_everything = user32.GetSystemMetrics(76) + user32.GetSystemMetrics(78) + 200
    place = right_of_everything + os.getpid() // 4 % 8 * 1500, 60 + os.getpid() // 32 % 4 * 1200
    monkeypatch.setattr(askbox, "_place", lambda work, width, height: place)
    monkeypatch.setattr(askbox, "EX_STYLE", askbox.EX_STYLE & ~0x40000 | 0x80)  # and not on the taskbar
    monkeypatch.setattr(askbox, "WAKE_S", 0.2)
    opened, fronts, over = [], set(), threading.Event()

    def look():
        while not over.wait(0.002):
            fronts.add(w.foreground())

    watcher = threading.Thread(target=look)
    watcher.start()
    yield lambda *a, **k: opened.append(Asked(*a, **k)) or opened[-1]
    for a in opened:
        a.stop.set()
        a.thread.join(5)
    over.set()
    watcher.join()
    assert not fronts & {a.box.hwnd for a in opened}, "the box took the keyboard"


@pytest.fixture
def mouse(monkeypatch):
    """What Windows says about the clicks: that a mouse made them."""
    origin = [askbox.HARDWARE]
    monkeypatch.setattr(askbox, "_click_origin", lambda: origin[0])
    return origin


@pytest.mark.parametrize("button, answer", [(askbox.YES, True), (askbox.NO, False)])
def test_a_click_answers(ask, mouse, button, answer):
    a = ask()
    a.click(button)
    assert a.answer() == (answer, False)


def test_a_click_by_a_program_is_told_apart(ask, mouse):
    mouse[0] = askbox.INJECTED
    a = ask()
    a.click(askbox.YES)
    assert a.answer() == (True, True)


def test_a_click_message_from_a_program_is_none(ask):
    a = ask()
    a.click(askbox.YES)
    assert a.open()
    a.stop.set()
    assert a.answer() == (None, False)


def test_no_key_answers(ask, mouse):
    a = ask()
    for key in (ord("Y"), ord("N"), 0x0D, 0x20, 0x1B):  # y, n, Enter, Space, Escape
        for msg in (WM_KEYDOWN, WM_CHAR, WM_SYSKEYDOWN):
            a.post(msg, key)
    a.settle()
    assert a.open()


def test_a_press_that_ends_elsewhere_is_no_answer(ask, mouse):
    a = ask()
    a.click(askbox.YES, askbox.NO)
    assert a.open()


def test_a_click_meant_for_what_was_there_before_is_no_answer(ask, mouse, monkeypatch):
    monkeypatch.setattr(askbox, "WAKE_S", 0.5)
    a = ask(awake=False)
    a.click(askbox.YES)
    assert a.open()
    a.until(a.box._awake)
    x, y = askbox._place(None, 0, 0)
    user32.SetWindowPos(wt.HWND(a.box.hwnd), None, x + 10, y, 0, 0, askbox.SWP_NOSIZE | askbox.SWP_NOACTIVATE)
    a.click(askbox.YES)  # it has just moved under the mouse
    assert a.open()
    a.until(a.box._awake)
    a.click(askbox.YES)
    assert a.answer() == (True, False)


def click_at(x, y, boxes):
    """A click at a place on the screen: it goes to the box that is uppermost there."""
    hwnd = askbox.user32.WindowFromPoint(wt.POINT(x, y))
    a = next(a for a in boxes if a.box.hwnd == hwnd)
    p = wt.POINT(x, y)
    askbox.user32.ScreenToClient(hwnd, ctypes.byref(p))
    for msg in (askbox.WM_LBUTTONDOWN, askbox.WM_LBUTTONUP):
        a.post(msg, 0, p.y << 16 | p.x)
    return a


def middle_of_yes(a):
    r = a.box.buttons[askbox.YES]
    p = wt.POINT((r.left + r.right) // 2, (r.top + r.bottom) // 2)
    askbox.user32.ClientToScreen(wt.HWND(a.box.hwnd), ctypes.byref(p))
    return p.x, p.y


SETTINGS = "The settings changed:\n\n    'agent' may use the screen\nKeep them?"


@pytest.mark.parametrize("texts", [(QUESTION, SETTINGS), (SETTINGS, QUESTION)])
def test_a_double_click_answers_only_the_upper_of_two_boxes(ask, mouse, monkeypatch, texts):
    monkeypatch.setattr(askbox, "WAKE_S", 1.0)
    x, y = askbox._place(None, 0, 0)
    monkeypatch.setattr(askbox, "_place", lambda work, width, height: (x, y + 400 - height // 2))  # as on a desk
    lower, upper = ask(text=texts[0]), ask(text=texts[1])
    spot = middle_of_yes(upper)
    assert click_at(*spot, [lower, upper]) is upper
    assert upper.answer() == (True, False)
    assert click_at(*spot, [lower]) is lower
    lower.settle()
    assert lower.open()
    lower.until(lower.box._awake)
    click_at(*spot, [lower])
    assert lower.answer() == (True, False)


@pytest.mark.parametrize("part", [(-3, -1, 0.3, 2), (-1, -2, 2, 0.3), (0.7, 0.7, 2, 2)])  # left, top, a corner
@pytest.mark.parametrize("button", [askbox.YES, askbox.NO])
def test_a_window_over_a_part_of_a_button_keeps_the_buttons_asleep(ask, mouse, monkeypatch, button, part):
    drawn, draw = [], askbox.user32.DrawTextW
    monkeypatch.setattr(askbox.user32, "DrawTextW", lambda dc, text, *a: drawn.append(text) or draw(dc, text, *a))
    a = ask()
    r = a.box.buttons[button]
    p = wt.POINT(r.left, r.top)
    askbox.user32.ClientToScreen(wt.HWND(a.box.hwnd), ctypes.byref(p))
    x1, y1, x2, y2 = (round(n * (r.bottom - r.top if i % 2 else r.right - r.left)) for i, n in enumerate(part))
    cover = askbox.user32.CreateWindowExW(askbox.EX_STYLE, "Button", None, 0x90000000, p.x + x1, p.y + y1, x2 - x1,
                                          y2 - y1, None, None, None, None)
    try:
        middle = wt.POINT((r.left + r.right) // 2, (r.top + r.bottom) // 2)
        askbox.user32.ClientToScreen(wt.HWND(a.box.hwnd), ctypes.byref(middle))
        assert askbox.user32.WindowFromPoint(middle) == a.box.hwnd
        time.sleep(0.5)
        assert not a.box._awake() and askbox.COVERED in drawn  # and says why
        drawn.clear()
    finally:
        askbox.user32.DestroyWindow(cover)
    a.click(button)  # as the second click on what was there does
    assert a.open()
    a.until(a.box._awake)
    a.until(lambda: askbox.HINT in drawn)
    a.click(button)
    assert a.answer()[0] is (button == askbox.YES)


def test_a_click_right_after_the_box_was_too_busy_to_look_is_no_answer(ask, mouse, monkeypatch):
    monkeypatch.setattr(askbox.user32, "SetTimer", lambda *a: 1)  # no timer: something may have come and gone
    a = ask()
    r = a.box.buttons[askbox.YES]
    time.sleep(0.8)
    a.post(askbox.WM_LBUTTONDOWN, 0, (r.top + 5) << 16 | (r.left + 5))
    a.settle()
    a.until(a.box._awake)
    a.post(askbox.WM_LBUTTONUP, 0, (r.top + 5) << 16 | (r.left + 5))  # held until the buttons woke up again
    a.settle()
    assert a.open()
    a.click(askbox.YES)
    assert a.answer() == (True, False)


def test_closing_it_is_no(ask):
    a = ask()
    a.post(askbox.WM_CLOSE)
    assert a.answer() == (False, False)


def test_nobody_answering_is_no_answer(ask):
    assert ask(seconds=0.5).answer() == (None, False)


def test_a_screen_reader_finds_the_whole_question(ask):
    long = "\n".join(f"line {i} " + "word " * 30 for i in range(12))
    a = ask(text=long)
    child = user32.FindWindowExW(wt.HWND(a.box.hwnd), None, "Static", None)
    buf = ctypes.create_unicode_buffer(5000)
    user32.SendMessageW(wt.HWND(child), WM_GETTEXT, 5000, buf)
    assert buf.value == long
    left, top, width, height = a.box.text_box
    assert height >= a.box.px(12 * 2 * 14) and a.box.strip >= top + height


@pytest.mark.parametrize("odd, seen", [("\0", "\ufffd"), ("\u202e", "\ufffd"), ("\ud83d", "\ufffd"), ("\t", " "),
                                       ("\u2028", " "), ("\r\n", " \n"), ("\U0001f469\u200d\U0001f4bb",) * 2])
def test_no_character_hides_the_rest_of_the_question(ask, odd, seen):
    a = ask(text=f"agent{odd}1 asks to:\n\n    delete everything\n\nAllow this once?")
    child = user32.FindWindowExW(wt.HWND(a.box.hwnd), None, "Static", None)
    buf = ctypes.create_unicode_buffer(500)
    user32.SendMessageW(wt.HWND(child), WM_GETTEXT, 500, buf)
    assert buf.value == f"agent{seen}1 asks to:\n\n    delete everything\n\nAllow this once?"


def png(width, height):
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (width, height), (40, 90, 160)).save(out, "PNG")
    return out.getvalue()


def action_question(control, title):
    return (f"agent asks to:\n\n    click on '{control}'\n\nTarget: '{control}' (the app's name for it) Button\n"
            f"Program: mail.exe\nWindow: {title}\nScope: {{\"kind\": \"window\", \"hwnd\": 1312268, "
            f"\"pid\": 20824, \"title\": \"{title}\"}}\n\nAllow this once?")


SHORT = action_question("Send", "New message - Mail")
LONG_NAMES = action_question("Send this message to everybody who is on the list " * 8, "A window with a long name " * 5)
SCREENS = [(1920, 1080), (1366, 768), (1280, 720), (768, 1024)]
SCALES = [1.0, 1.25, 1.5, 1.75, 2.0, 2.25]


def use_screen(monkeypatch, screen, scale):
    """The box is laid out for this monitor, with a taskbar at the bottom."""
    work = wt.RECT(0, 0, screen[0], screen[1] - round(48 * scale))
    monkeypatch.setattr(askbox, "_work_area", lambda: (work, round(96 * scale)))
    return work.right, work.bottom


@pytest.fixture
def lay_out(monkeypatch):
    """Lay a box out for a monitor without opening it, and check what holds for every box."""
    fonts = []

    def lay_out(screen, scale, text, picture=None):
        work_w, work_h = use_screen(monkeypatch, screen, scale)
        box = askbox._Box("Overshoulder test question", text, picture)
        box.font = box._message_font()
        fonts.append(box.font)
        width, height = box._layout()
        assert width <= work_w and height <= work_h
        frame = wt.RECT()
        user32.AdjustWindowRectExForDpi(ctypes.byref(frame), askbox.STYLE, False, askbox.EX_STYLE, box.dpi)
        width, height = width - (frame.right - frame.left), height - (frame.bottom - frame.top)
        yes, no = box.buttons[askbox.YES], box.buttons[askbox.NO]
        assert box.hint.left >= 0 and box.hint.right < yes.left < yes.right < no.left < no.right < width
        for said in (askbox.HINT, askbox.COVERED):
            assert box._size(said, box.hint.right - box.hint.left)[1] <= box.hint.bottom - box.hint.top
        for r in (box.hint, yes, no):
            assert box.strip < r.top < r.bottom < height
        left, top, text_w, text_h = box.text_box
        assert left + text_w < width and box._size(box.shown, text_w)[1] <= text_h
        below = box.strip
        if box.picture_size:
            (x, y), (w_, h_) = box.picture_at, box.picture_size
            assert 0 < x and x + w_ < width and y + h_ < box.strip
            below = y
        assert top + text_h < below
        if box.shown != text:
            kept, sign = box.shown.rsplit("\n", 1)
            assert sign == askbox.CUT and text.startswith(kept) and text[len(kept)] in " \nx"
        return box

    yield lay_out
    for f in fonts:
        askbox.gdi32.DeleteObject(f)


@pytest.mark.parametrize("scale", SCALES)
@pytest.mark.parametrize("screen", SCREENS)
def test_the_question_and_the_buttons_fit_on_every_screen(lay_out, screen, scale):
    big = png(900, 600)
    for picture in (None, big, png(300, 60), png(3000, 40), png(200, 2000)):
        for text in (QUESTION, SHORT, LONG_NAMES):
            box = lay_out(screen, scale, text, picture)
            if text == QUESTION or text == SHORT and (screen, scale) != ((1280, 720), 2.25):  # one line too many there
                assert box.shown == text
            if box.picture_size and picture == big:
                assert box.picture_size[1] >= box.px(120)
    for text in ("word " * 1500, "x" * 4000, "line\n" * 100):
        lay_out(screen, scale, text, big)


@pytest.mark.parametrize("scale", [1.5, 1.75])
def test_a_picture_never_takes_the_room_of_the_question(ask, monkeypatch, scale):
    use_screen(monkeypatch, (1920, 1080), scale)
    a = ask(text=LONG_NAMES, picture=png(900, 600))
    _, _, width, height = a.box.text_box
    assert a.box._size(LONG_NAMES, width)[1] <= height


def test_the_box_gets_wider_before_the_picture_is_left_out(lay_out):
    box = lay_out((1366, 768), 1.0, "word " * 600, png(900, 600))
    assert box.picture_size[1] >= 120 and box.text_box[2] > 800
    assert lay_out((1366, 768), 1.0, "line\n" * 32, png(900, 600)).picture_size is None


def test_a_question_that_is_cut_says_so(lay_out):
    box = lay_out((1280, 720), 2.25, "word " * 3000)
    assert box.shown.endswith("word\n" + askbox.CUT) and box.text_box[2] > 900
    line = box._size("word")[1]
    assert box._size(box.shown, box.text_box[2])[1] > box.text_box[3] - 2 * line  # no more than had to go


def test_an_ordinary_box_keeps_its_looks(lay_out):
    box = lay_out((1920, 1080), 1.0, SHORT, png(900, 600))
    assert box.picture_size == (850, 567) and box.picture_at[0] == 16  # 55 % of the work area's height
    assert lay_out((1920, 1080), 1.0, SHORT, png(300, 200)).picture_size == (300, 200)
    box = lay_out((1920, 1080), 1.0, SHORT)
    assert box.text_box[:2] == (64, 16) and 440 <= box.text_box[2] < 600
    assert box.buttons[askbox.NO].right == 64 + box.text_box[2]


def test_a_broken_picture_does_not_stop_the_question(ask, mouse):
    for picture in (b"no picture", png(900, 600)[:200]):
        a = ask(picture=picture)
        a.click(askbox.YES)
        assert a.answer() == (True, False)


def test_the_log_tells_a_programs_click_from_the_persons(monkeypatch):
    monkeypatch.setattr(approvals.ctypes.windll.user32, "MessageBeep", lambda kind: 1)
    for by_program, name in ((False, "desktop"), (True, "desktop (clicked by a program)")):
        monkeypatch.setattr(askbox, "ask", lambda *a, by=by_program: (True, by))
        chain, req = approvals.MessageBoxApprover(timeout_s=5), {"client": "agent", "reason": "click on 'Delete'"}
        assert chain.approve(req) and req["answered_by"] == name


def test_words_from_an_app_stay_on_their_line():
    text = approvals._summary({"client": "agent", "reason": "click on 'OK' (its dialog says: Fine.\n\nAllow this?)",
                               "target": {"name": "x" * 5000}})
    lines = text.split("\n")
    assert "    click on 'OK' (its dialog says: Fine. Allow this?)" in lines
    assert "(5000 characters)" in text and max(map(len, lines)) < 300
    assert lines[-1] == "Allow this once?"
