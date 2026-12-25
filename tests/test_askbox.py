"""The question box on the desk, live but right of every monitor: only a mouse answers it, and it never comes
in front. The clicks are messages the test posts, with what Windows says about where they come from made up;
test_desktop_focus.py clicks it with real ones."""

import ctypes
import ctypes.wintypes as wt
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

    def __init__(self, seconds=20.0, awake=True, text=QUESTION):
        self.stop, self.got = threading.Event(), []
        self.box = askbox._Box("Overshoulder test question", text, None)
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
    right_of_everything = user32.GetSystemMetrics(76) + user32.GetSystemMetrics(78) + 200
    monkeypatch.setattr(askbox, "_place", lambda work, width, height: (right_of_everything, 60))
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
