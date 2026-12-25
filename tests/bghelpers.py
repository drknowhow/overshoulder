"""Helpers for live background tests: a sentinel window that holds the foreground, an injected-input
counter, and launching apps without activating them."""

import ctypes
import ctypes.wintypes as wt
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
user32.GetForegroundWindow.restype = wt.HWND


def live_service(tmp_path, **kw):
    """A Service whose agents work on real windows, with every check but one: on CI's machine all programs run
    elevated, and an agent may not touch those."""
    from overshoulder.gateway.core import gateway_for_tests
    from overshoulder.service import Service
    s = Service(gateway_for_tests(tmp_path, **kw), shots_dir=tmp_path / "shots")
    s.gw.checks.not_elevated = lambda pid: None
    return s


class InjectedCounter:
    """Counts injected vs physical mouse/keyboard events with low-level hooks on their own thread. The key that
    no keyboard has, with which a window is brought back in front, reaches no app and counts as neither."""

    def __init__(self):
        self.injected = 0
        self.physical = 0
        ready = threading.Event()
        threading.Thread(target=self._run, args=(ready,), daemon=True).start()
        ready.wait(5)

    def _run(self, ready):
        from overshoulder.driver.background import VK_UNASSIGNED
        from overshoulder.driver.person import HOOKPROC, KBDLLHOOKSTRUCT, MSLLHOOKSTRUCT

        def make(struct, flag):
            @HOOKPROC
            def proc(n, wp, lp):
                if n == 0:
                    event = ctypes.cast(lp, ctypes.POINTER(struct)).contents
                    if getattr(event, "vkCode", 0) == VK_UNASSIGNED:
                        pass
                    elif event.flags & flag:
                        self.injected += 1
                    else:
                        self.physical += 1
                return user32.CallNextHookEx(None, n, wp, lp)
            return proc

        self._kb = make(KBDLLHOOKSTRUCT, 0x10)
        self._ms = make(MSLLHOOKSTRUCT, 0x01)
        hmod = kernel32.GetModuleHandleW(None)
        user32.SetWindowsHookExW(13, self._kb, hmod, 0)
        user32.SetWindowsHookExW(14, self._ms, hmod, 0)
        ready.set()
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))


def start_sentinel() -> int:
    import tkinter as tk
    box, ready = {}, threading.Event()

    def run():
        root = tk.Tk()
        root.title("Overshoulder test sentinel")
        root.geometry("380x80+40+40")
        tk.Label(root, text="Overshoulder background test: this window keeps the focus.").pack(expand=True)
        root.update()
        box["hwnd"] = user32.GetParent(root.winfo_id()) or root.winfo_id()
        ready.set()
        root.mainloop()

    threading.Thread(target=run, daemon=True).start()
    ready.wait(5)
    return box["hwnd"]


def take_foreground(hwnd: int) -> bool:
    from overshoulder.driver.background import set_foreground
    ok = set_foreground(hwnd)
    time.sleep(0.3)
    return ok


def launch_noactivate(args):
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 4  # SW_SHOWNOACTIVATE
    return subprocess.Popen(args, startupinfo=si)


def cursor():
    p = wt.POINT()
    user32.GetCursorPos(ctypes.byref(p))
    return (p.x, p.y)


def wait_no_window(title_part: str, timeout: float = 15.0) -> None:
    """Wait until no window title contains `title_part` (e.g. a previous test's Notepad closing), so a
    new file does not open as a tab inside it."""
    from overshoulder.driver import windows as w
    end = time.time() + timeout
    while time.time() < end:
        if not any(title_part in x.title for x in w.top_windows()):
            return
        time.sleep(0.25)


def close_discarding(hwnd: int, attempts: int = 6) -> None:
    """Close a window we opened; answer "Don't save" to a save prompt; repeat for remaining tabs."""
    from pywinauto import Desktop

    from overshoulder.driver import windows as w
    for _ in range(attempts):
        if not w.is_window(hwnd):
            return
        win = Desktop(backend="uia").window(handle=hwnd)
        try:  # a modal Save As dialog blocks closing: cancel it first
            for dlg in win.descendants(control_type="Window"):
                if dlg.window_text().lower().startswith("save as"):
                    for b in dlg.descendants(control_type="Button"):
                        if b.window_text() == "Cancel":
                            b.invoke()
                            time.sleep(0.8)
                            break
        except Exception:
            pass
        try:
            win.close()
        except Exception:
            user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
        time.sleep(1.0)
        if not w.is_window(hwnd):
            return
        try:
            for b in win.descendants(control_type="Button"):
                if b.window_text().replace("\u2019", "'") in ("Don't save", "Don't Save", "OK"):
                    b.invoke()
                    break
        except Exception:
            pass
        time.sleep(0.8)


PERSON_SCRIPT = r"""
import ctypes, sys, time
from ctypes import wintypes as wt
class KI(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]
class MI(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]
class U(ctypes.Union):
    _fields_ = [("ki", KI), ("mi", MI)]
class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", U)]
end = time.time() + float(sys.argv[1])
while time.time() < end:
    for flags in (0, 2):
        i = INPUT(type=1, ki=KI(0x87, 0, flags, 0, 0))
        ctypes.windll.user32.SendInput(1, ctypes.byref(i), ctypes.sizeof(INPUT))
    time.sleep(0.2)
"""


def simulate_person(seconds: float):
    """Another process presses F24 (a key no app uses) every 0.2 s. Windows' last-input clock counts it as
    the person's input, because it is not ours; low-level hooks see it as injected."""
    import sys
    return subprocess.Popen([sys.executable, "-c", PERSON_SCRIPT, str(seconds)])


class Win32App:
    """One of the test apps in win32app.py, its window handles and what it said happened to it."""

    def __init__(self, *args):
        self.on_desk = args[0] in ("letter", "jumper")
        self._start([sys.executable, str(Path(__file__).with_name("win32app.py")), *map(str, args)])

    def _start(self, command: list[str]) -> None:
        self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                     creationflags=subprocess.CREATE_NO_WINDOW)
        self.hwnd = json.loads(self.proc.stdout.readline())
        self.said: list[str] = []
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.proc.stdout:
            self.said.append(line.strip())

    @property
    def pressed(self) -> list[str]:
        return [x.removeprefix("pressed ") for x in list(self.said) if x.startswith("pressed ")]

    def wait_pressed(self, n: int = 1, timeout: float = 5.0) -> list[str]:
        end = time.monotonic() + timeout
        while len(self.pressed) < n and time.monotonic() < end:
            time.sleep(0.02)
        time.sleep(0.1)  # a second press would follow at once
        return self.pressed

    def order(self, line: str) -> None:
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def busy(self, seconds: float) -> None:
        """Keep the app's window thread busy, as a long calculation would."""
        self.order(f"busy {seconds}")
        time.sleep(0.2)

    def text(self) -> str:
        """What its text field holds."""
        buf = ctypes.create_unicode_buffer(5000)
        user32.SendMessageW(wt.HWND(self.hwnd["edit"]), 0x0D, 5000, buf)  # WM_GETTEXT
        return buf.value

    def wait_idle(self) -> None:
        """Wait until its window thread has handled everything it was sent."""
        user32.SendMessageW(wt.HWND(self.hwnd["main"]), 0, 0, 0)
        time.sleep(0.3)  # posted messages come after sent ones

    def __enter__(self) -> "Win32App":
        return self

    def __exit__(self, exc_type, *exc) -> None:
        front = user32.GetForegroundWindow() or 0
        self.proc.stdin.close()
        try:
            self.proc.wait(6)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        assert exc_type or self.on_desk or front not in self.hwnd.values(), "the test app took the foreground"


class NetApp(Win32App):
    """The WinForms app in netapp.cs, compiled into `folder` with the compiler that is part of Windows."""

    SOURCE, USES = "netapp.cs", ()
    FRAMEWORK = Path(r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319")
    COMPILER = FRAMEWORK / "csc.exe"

    def __init__(self, folder: Path, *args):
        self.on_desk = "on desk" in args
        exe = folder / Path(self.SOURCE).with_suffix(".exe")
        if not exe.exists():
            subprocess.run([self.COMPILER, "/nologo", f"/out:{exe}",
                            *(f"/r:{self.FRAMEWORK / dll}" for dll in self.USES),
                            Path(__file__).with_name(self.SOURCE)],
                           check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        self._start([str(exe), *args])

    def press_done(self) -> None:
        user32.PostMessageW(wt.HWND(self.hwnd["done"]), 0xF5, 0, 0)  # BM_CLICK


class WpfApp(NetApp):
    """The WPF app in wpfapp.cs."""

    SOURCE = "wpfapp.cs"
    USES = (r"WPF\PresentationFramework.dll", r"WPF\PresentationCore.dll", r"WPF\WindowsBase.dll", "System.Xaml.dll")

    def focus(self, name: str) -> None:
        """Have it give a control the focus itself, which leaves its window behind the person's."""
        order, before = f"focus {name}", self.said.count(f"focus {name}")
        self.order(order)
        end = time.monotonic() + 5
        while self.said.count(order) == before:
            assert time.monotonic() < end, f"no answer to {order!r}"
            time.sleep(0.01)


class Hands:
    """The person at the keyboard and mouse: a process of its own (hands.py), so nothing it does looks like ours."""

    def __init__(self):
        self.proc = subprocess.Popen([sys.executable, str(Path(__file__).with_name("hands.py"))],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                     creationflags=subprocess.CREATE_NO_WINDOW)

    def start(self, **order) -> None:
        self.proc.stdin.write(json.dumps(order) + "\n")
        self.proc.stdin.flush()

    def done(self) -> None:
        assert self.proc.stdout.readline().strip() == "done"

    def do(self, **order) -> None:
        self.start(**order)
        self.done()

    def __enter__(self) -> "Hands":
        return self

    def __exit__(self, *exc) -> None:
        self.proc.stdin.close()
        self.proc.wait(20)
