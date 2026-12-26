"""Classic Win32 apps for tests. All but "letter", "jumper" and "canvas" stay right of every monitor and are never
activated, so a run neither shows nor takes the focus from whoever is at the PC. Those three are on screen and do take
it: for a desktop nobody is using (test_desktop_focus.py).

win32app.py dialogs
    main window          "Bold", "Delete" (under the Open dialog), a combo box whose list is open over "Send"
      "Open" dialog      a shell folder view, a file name box, "Open"
      "Confirm" dialog   "Delete 3 files?", "OK", and "Close", which closes it

win32app.py slow SECONDS
    main window          "Slow" is busy for SECONDS once pressed, "Ask" opens a modal "Question" dialog with
                         "Done", "Quit" closes the window; an edit control that takes SECONDS to take text sent to
                         it; a web page, by its window class, that changes 0.8 s after a click on its left half
                         and never after one on its right half

win32app.py asks [CLASS]
    main window          "Bold", and the question "Delete 3 files?" with "Yes", which has the focus, and "No": in a
                         standard dialog, or in a window of its own CLASS as most toolkits make them

win32app.py press [PASSWORD]
    main window          "Delete these files" in its middle and a link "Remove them for good", and a "Confirm"
                         dialog with the label "Details:", a read-only field "Delete 3 files?", a list that has the
                         focus, "OK", which is not marked as the default button, "Cancel", a disabled "Delete", a
                         text with a link, a read-only field that is hidden, and one that holds a PASSWORD

win32app.py fields
    main window          a message field that sends ("sent ...") and empties itself on Enter, a number field with a
                         group box around it, and a combo box to type in

win32app.py letter
    main window          one text field, for the person to write in. It says "click" for each one there

win32app.py jumper
    main window          "Jump" comes in front, "Hang" does and is busy for a second then, "Later" comes 0.7 s
                         after it was pressed, "New" opens another window in front, "Ask" opens a "Question" dialog
                         with a password in it and "Done", which closes it; a File menu with "Nothing" and "Delete
                         everything"; a text field

win32app.py canvas
    main window          a canvas that only a pen marks, in a window of the class that WinUI 3 apps such as Paint
                         have. It says "pen down X Y", "pen move X Y", "pen up X Y" or "pen canceled X Y", and "mouse"
                         for a mouse button

It prints its window handles as one JSON line, then a line for each thing that happens to it ("pressed Slow",
"text abc", and in the jumper "key 0x41" for each key that reaches it), until stdin closes. A line "busy SECONDS"
on stdin keeps its thread busy, "front" brings it in front, and "focus link" gives the link the focus.
"""

import ctypes
import ctypes.wintypes as wt
import json
import sys
import threading
import time

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.CreateWindowExW.restype = wt.HWND
user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, *[ctypes.c_int] * 4, wt.HWND,
                                   wt.HMENU, wt.HINSTANCE, wt.LPVOID]
user32.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
user32.CallWindowProcW.restype = ctypes.c_ssize_t
user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.DestroyWindow.argtypes = [wt.HWND]
user32.ScreenToClient.argtypes = [wt.HWND, wt.LPVOID]
user32.SetWindowLongPtrW.restype = ctypes.c_void_p
user32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, WNDPROC]
user32.EnableWindow.argtypes = [wt.HWND, wt.BOOL]
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.InvalidateRect.argtypes = [wt.HWND, wt.LPVOID, wt.BOOL]
user32.SetTimer.argtypes = [wt.HWND, ctypes.c_size_t, wt.UINT, wt.LPVOID]
user32.KillTimer.argtypes = [wt.HWND, ctypes.c_size_t]
user32.GetForegroundWindow.restype = wt.HWND
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, wt.LPVOID]
user32.SetFocus.argtypes = [wt.HWND]
user32.IsDialogMessageW.argtypes = [wt.HWND, ctypes.POINTER(wt.MSG)]
user32.CreateMenu.restype = user32.CreatePopupMenu.restype = wt.HMENU
user32.AppendMenuW.argtypes = [wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR]
user32.SetMenu.argtypes = [wt.HWND, wt.HMENU]
user32.GetDC.argtypes = [wt.HWND]
user32.GetDC.restype = wt.HDC
user32.FillRect.argtypes = [wt.HDC, ctypes.POINTER(wt.RECT), wt.HANDLE]
gdi32.GetStockObject.restype = wt.HANDLE

WS_CHILD, WS_VISIBLE, WS_POPUP, WS_CAPTION = 0x40000000, 0x10000000, 0x80000000, 0x00C00000
WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, GWLP_WNDPROC = 0x08000000, 0x80, -4
CBS_DROPDOWN, CBS_DROPDOWNLIST, CB_ADDSTRING, CB_SHOWDROPDOWN, LB_ADDSTRING = 2, 3, 0x143, 0x14F, 0x180
WM_COMMAND, WM_ERASEBKGND, WM_LBUTTONDOWN, WM_TIMER, WM_APP, WM_QUIT = 0x111, 0x14, 0x201, 0x113, 0x8000, 0x12
WM_CHAR, WM_SETTEXT, EM_REPLACESEL, WM_SETFOCUS, WM_GETTEXT = 0x102, 0xC, 0xC2, 7, 0xD
SW_SHOWNOACTIVATE, PM_REMOVE = 4, 1


class WNDCLASS(ctypes.Structure):
    _fields_ = [("style", wt.UINT), ("proc", WNDPROC), ("cls_extra", ctypes.c_int), ("wnd_extra", ctypes.c_int),
                ("instance", wt.HINSTANCE), ("icon", wt.HANDLE), ("cursor", wt.HANDLE), ("brush", wt.HANDLE),
                ("menu", wt.LPCWSTR), ("name", wt.LPCWSTR)]


class COMBOBOXINFO(ctypes.Structure):
    _fields_ = [("size", wt.DWORD), ("item", wt.RECT), ("button", wt.RECT), ("state", wt.DWORD),
                ("combo", wt.HWND), ("edit", wt.HWND), ("list", wt.HWND)]


kept = []  # window procedures, which must outlive their windows
buttons: dict[int, tuple] = {}  # button id -> (name, what it does with its window)
left = user32.GetSystemMetrics(76) + user32.GetSystemMetrics(78) + 200  # right of the virtual screen


def say(line: str) -> None:
    print(line, flush=True)


def register(name: str, proc) -> None:
    kept.append(WNDPROC(proc))
    user32.RegisterClassW(ctypes.byref(WNDCLASS(proc=kept[-1], name=name, brush=6)))


def subclass(hwnd: int, handle) -> None:
    """handle(hwnd, msg, wp, lp) answers a message or returns None to leave it to the control."""
    def proc(h, msg, wp, lp):
        got = handle(h, msg, wp, lp)
        return user32.CallWindowProcW(old, h, msg, wp, lp) if got is None else got

    kept.append(WNDPROC(proc))
    old = user32.SetWindowLongPtrW(hwnd, GWLP_WNDPROC, kept[-1])


def on_button(hwnd, msg, wp, lp):
    if msg != WM_COMMAND or (wp >> 16) or (wp & 0xFFFF) not in buttons:
        return None
    name, act = buttons[wp & 0xFFFF]
    say(f"pressed {name.replace('&', '')}")
    if act is not None:
        act(hwnd)
    return 0


def come_front(hwnd: int) -> None:
    """Come in front whoever is there, by joining their input, as apps do that will not take no for an answer."""
    me = ctypes.windll.kernel32.GetCurrentThreadId()
    them = user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None)
    joined = user32.AttachThreadInput(me, them, True)
    user32.SetForegroundWindow(hwnd)
    if joined:
        user32.AttachThreadInput(me, them, False)


fields: dict[int, int] = {}  # window -> the text field its keys are for
links: list[int] = []


def main_proc(hwnd, msg, wp, lp):
    if msg == WM_APP:
        time.sleep(wp / 1000)
        return 0
    if msg == WM_APP + 1 or msg == WM_TIMER:
        user32.KillTimer(hwnd, 1)
        come_front(hwnd)
        return 0
    if msg == WM_APP + 2:
        user32.SetFocus(links[0])
        return 0
    if msg == WM_APP + 3:  # as the taskbar does it: from the app in front, right after the person clicked there
        user32.SetForegroundWindow(lp)
        return 0
    if msg == 0x4E and ctypes.c_int.from_address(lp + 16).value in (-2, -4):  # WM_NOTIFY: NM_CLICK, NM_RETURN
        say("pressed the link")
    if msg == WM_SETFOCUS and hwnd in fields:
        user32.SetFocus(fields[hwnd])
        return 0
    got = on_button(hwnd, msg, wp, lp)
    return user32.DefWindowProcW(hwnd, msg, wp, lp) if got is None else got


def top(title, x, y, width, height, owner=None, cls="#32770"):
    """The main window, or with an owner a dialog."""
    cls, style = (cls, WS_POPUP | WS_CAPTION) if owner else ("OvershoulderWin32Test", WS_CAPTION)
    h = user32.CreateWindowExW(WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW, cls, title, style, x, y, width, height,
                               owner, None, None, None)
    if cls == "#32770":  # the dialog class's own procedure answers no WM_COMMAND
        subclass(h, on_button)
    return h


def child(parent, cls, text, x, y, width, height, ident=0, style=0, act=None):
    if cls == "Button":
        buttons[ident] = (text, act)
    return user32.CreateWindowExW(0, cls, text, WS_CHILD | WS_VISIBLE | style, x, y, width, height, parent,
                                  ident, None, None)


def add(hwnd, msg, item: str) -> None:
    text = ctypes.create_unicode_buffer(item)
    user32.SendMessageW(hwnd, msg, 0, ctypes.cast(text, ctypes.c_void_p).value)


def show(*hwnds) -> None:
    for h in hwnds:
        user32.ShowWindow(h, SW_SHOWNOACTIVATE)


def dialogs() -> dict:
    register("SHELLDLL_DefView", user32.DefWindowProcW)
    main = top("Overshoulder dialog test", left, 60, 520, 420)
    child(main, "Button", "Bold", 10, 10, 70, 24, 101)
    child(main, "Button", "Delete", 150, 100, 70, 24, 102)
    child(main, "Button", "Send", 100, 36, 120, 24, 103)
    combo = child(main, "ComboBox", "", 100, 10, 120, 200, 0, CBS_DROPDOWNLIST)
    for item in ("one", "two"):
        add(combo, CB_ADDSTRING, item)

    open_ = top("Open", left + 100, 170, 320, 170, main)
    child(open_, "SHELLDLL_DefView", "", 5, 5, 290, 40)
    name_box = child(open_, "Edit", "", 5, 60, 180, 22, 201)
    child(open_, "Button", "Open", 200, 60, 70, 24, 202)

    confirm = top("Confirm", left + 60, 340, 300, 120, main)
    child(confirm, "Static", "Delete 3 files?", 10, 10, 200, 20)
    child(confirm, "Button", "OK", 10, 40, 70, 24, 302)
    child(confirm, "Button", "Close", 90, 40, 70, 24, 303, act=user32.DestroyWindow)

    show(main, open_, confirm)
    info = COMBOBOXINFO(size=ctypes.sizeof(COMBOBOXINFO))
    user32.GetComboBoxInfo(combo, ctypes.byref(info))
    user32.SendMessageW(combo, CB_SHOWDROPDOWN, 1, 0)
    return {"main": main, "open": open_, "confirm": confirm, "list": info.list, "name_box": name_box}


def asks(cls: str = "#32770") -> dict:
    main = top("Overshoulder question test", left, 60, 520, 420)
    child(main, "Button", "Bold", 10, 10, 70, 24, 101)
    if cls != "#32770":
        register(cls, main_proc)
    question = top("Confirm", left + 60, 340, 300, 120, main, cls)
    child(question, "Static", "Delete 3 files?", 10, 10, 200, 20)
    yes = child(question, "Button", "&Yes", 10, 40, 70, 24, 302, 0x10001)  # a tab stop, and the default button
    child(question, "Button", "&No", 90, 40, 70, 24, 303, 0x10000)
    show(main, question)
    user32.SetFocus(yes)
    user32.EnableWindow(main, False)
    question_open.append(question)
    return {"main": main, "question": question, "yes": yes}


def press(password: str = "") -> dict:
    main = top("Overshoulder press test", left, 60, 520, 420)
    child(main, "Button", "Delete these files", 130, 150, 260, 60, 101)
    ctypes.WinDLL("comctl32").InitCommonControlsEx(ctypes.byref((wt.DWORD * 2)(8, 0x8000)))  # ICC_LINK_CLASS
    links.append(child(main, "SysLink", "<a>Remove them for good</a>", 10, 10, 200, 20))
    question = top("Confirm", left + 60, 340, 300, 160, main)
    child(question, "Static", "Details:", 10, 10, 60, 20)
    child(question, "Edit", "Delete 3 files?", 80, 10, 180, 20, 301, 0x800)  # ES_READONLY
    files = child(question, "ListBox", "", 10, 40, 100, 60, 305, 0x10000)
    for item in ("a.txt", "c.txt"):
        add(files, LB_ADDSTRING, item)
    child(question, "Button", "OK", 120, 40, 70, 24, 1, 0x10000)
    child(question, "Button", "&Cancel", 200, 40, 70, 24, 2, 0x10000)
    child(question, "Button", "Delete", 120, 70, 70, 24, 306, 0x8010000)  # WS_DISABLED
    note = child(question, "SysLink", "Nobody can <a>bring them back</a>", 10, 105, 200, 20)
    user32.ShowWindow(child(question, "Edit", "hidden", 10, 105, 20, 20, 308, 0x800), 0)
    if password:
        child(question, "Edit", password, 220, 105, 40, 20, 309, 0x820)  # ES_READONLY, ES_PASSWORD
    show(main, question)
    user32.SetFocus(files)
    question_open.append(question)
    return {"main": main, "question": question, "link": links[0], "files": files, "note": note}


def fields_only() -> dict:
    main = top("Overshoulder fields test", left, 60, 420, 260)

    def chat(h, msg, wp, lp):
        if msg != WM_CHAR or wp != 0x0D:
            return None
        text = ctypes.create_unicode_buffer(200)
        user32.SendMessageW(h, WM_GETTEXT, 200, ctypes.cast(text, ctypes.c_void_p).value)
        say(f"sent {text.value}")
        user32.SendMessageW(h, WM_SETTEXT, 0, ctypes.cast(ctypes.create_unicode_buffer(""), ctypes.c_void_p).value)
        return 0

    message = child(main, "Edit", "", 10, 10, 200, 60, 301, 0x4)  # several lines, so Enter reaches it
    subclass(message, chat)
    child(main, "Button", "Amount", 5, 74, 250, 46, 304, 0x7)  # BS_GROUPBOX: before what it frames, so it is over that
    number = child(main, "Edit", "100", 10, 90, 200, 22, 302)
    child(main, "ComboBox", "", 10, 130, 200, 120, 303, CBS_DROPDOWN)
    show(main)
    return {"main": main, "edit": message, "number": number}


def slow(seconds: str) -> dict:
    seconds = float(seconds)
    main = top("Overshoulder slow test", left, 60, 420, 260)

    def ask(owner):
        """A dialog as MessageBox and DialogBox show one: they return when it is answered."""
        done = []
        dialog = top("Question", left + 40, 340, 220, 110, main)
        child(dialog, "Button", "Done", 10, 20, 70, 24, 201, act=lambda h: done.append(user32.DestroyWindow(h)))
        user32.EnableWindow(owner, False)
        show(dialog)
        pump(lambda: not done)
        user32.EnableWindow(owner, True)

    def text_sent(h, msg, wp, lp):
        if msg in (EM_REPLACESEL, WM_SETTEXT):
            say(f"text {ctypes.wstring_at(lp)}")
            time.sleep(seconds)
        elif msg == WM_CHAR:
            say(f"char {chr(wp)}")
        return None

    dark = [False]

    def page(h, msg, wp, lp):
        if msg == WM_LBUTTONDOWN:
            say("pressed page")
            if (lp & 0xFFFF) < 90:
                user32.SetTimer(h, 1, 800, None)
        elif msg == WM_TIMER:
            user32.KillTimer(h, 1)
            dark[0] = not dark[0]
            user32.InvalidateRect(h, None, True)
        elif msg == WM_ERASEBKGND:
            user32.FillRect(wp, ctypes.byref(wt.RECT(0, 0, 180, 80)), gdi32.GetStockObject(4 if dark[0] else 0))
            return 1
        return user32.DefWindowProcW(h, msg, wp, lp)

    register("Chrome_RenderWidgetHostHWND", page)
    busy = child(main, "Button", "Slow", 10, 10, 70, 24, 101, act=lambda h: time.sleep(seconds))
    child(main, "Button", "Ask", 90, 10, 70, 24, 102, act=ask)
    child(main, "Button", "Quit", 170, 10, 70, 24, 103, act=user32.DestroyWindow)
    edit = child(main, "Edit", "", 10, 50, 200, 22, 301)
    subclass(edit, text_sent)
    web = child(main, "Chrome_RenderWidgetHostHWND", "", 10, 90, 180, 80)
    show(main)
    return {"main": main, "slow": busy, "edit": edit, "page": web}


def on_desk(title, x) -> int:
    """An ordinary window with a text field, behind the one in front."""
    h = user32.CreateWindowExW(0, "OvershoulderWin32Test", title, 0x00CF0000, x, 60, 420, 320, None, None, None, None)
    fields[h] = child(h, "Edit", "", 5, 50, 390, 180, 301, 0x4 | 0x40)  # several lines, and it scrolls
    return h


def letter() -> dict:
    main = on_desk("Overshoulder letter test", 40)
    show(main)
    return {"main": main, "edit": fields[main]}


def jumper() -> dict:
    main = on_desk("Overshoulder jumper test", 520)

    def hang(h):
        come_front(h)
        time.sleep(1.0)

    def new(_h):
        other = on_desk("Overshoulder jumper test 2", 560)
        show(other)
        come_front(other)

    def ask(h):
        dialog = user32.CreateWindowExW(0, "#32770", "Question", WS_POPUP | WS_CAPTION, 600, 180, 220, 110, h, None,
                                        None, None)
        subclass(dialog, on_button)
        child(dialog, "Button", "Done", 10, 20, 70, 24, 201, act=user32.DestroyWindow)
        child(dialog, "Edit", "secret", 90, 20, 100, 24, 309, 0x20)  # ES_PASSWORD
        show(dialog)

    for i, (name, act) in enumerate((("Jump", come_front), ("Hang", hang), ("New", new), ("Ask", ask),
                                     ("Later", lambda h: user32.SetTimer(h, 1, 700, None)))):
        child(main, "Button", name, 5 + 75 * i, 10, 70, 24, 101 + i, act=act)
    menu, file = user32.CreateMenu(), user32.CreatePopupMenu()
    for i, name in enumerate(("Nothing", "&Delete everything")):
        user32.AppendMenuW(file, 0, 900 + i, name)
        buttons[900 + i] = (name, None)
    user32.AppendMenuW(menu, 0x10, file, "File")
    user32.SetMenu(main, menu)
    show(main)
    return {"main": main, "edit": fields[main]}


def canvas() -> dict:
    names = {0x0246: "down", 0x0245: "move", 0x0247: "up"}  # WM_POINTERDOWN, WM_POINTERUPDATE, WM_POINTERUP

    def proc(hwnd, msg, wp, lp):
        if msg == 0x0201:  # WM_LBUTTONDOWN
            say("mouse")
        if msg not in names:
            return user32.DefWindowProcW(hwnd, msg, wp, lp)
        at = wt.POINT(ctypes.c_short(lp & 0xFFFF).value, ctypes.c_short(lp >> 16 & 0xFFFF).value)
        say(f"pen {'canceled' if wp >> 16 & 0x8000 else names[msg]} {at.x} {at.y}")
        if msg == 0x0247:  # a black square where it ends, as a control, which is in every picture of the window
            user32.ScreenToClient(hwnd, ctypes.byref(at))
            child(hwnd, "Static", "", at.x - 15, at.y - 15, 30, 30, style=4)  # SS_BLACKRECT
        return 0

    cls = "Microsoft.UI.Content.DesktopChildSiteBridge"
    register(cls, proc)
    main = user32.CreateWindowExW(0, "OvershoulderWin32Test", "Overshoulder canvas test", 0x00CF0000, 520, 400, 420,
                                  300, None, None, None, None)
    drawn = child(main, cls, "", 0, 0, 400, 260)
    show(main)
    return {"main": main, "canvas": drawn}


question_open: list[int] = []  # the dialog whose keys work: Enter, Tab, and the letters marked on its buttons


def pump(going) -> bool:
    """Handle messages while going(). False once the app is to end."""
    msg = wt.MSG()
    while going():
        if user32.GetMessageW(ctypes.byref(msg), None, 0, 0) <= 0:
            user32.PostQuitMessage(0)  # for the loop outside this one
            return False
        if msg.message in (0x201, 0x203) and sys.argv[1] == "letter":  # WM_LBUTTONDOWN, WM_LBUTTONDBLCLK
            say("ctrl click" if msg.wParam & 0x8 else "click")  # MK_CONTROL
        if msg.message in (0x100, 0x104) and sys.argv[1] == "jumper":  # WM_KEYDOWN, WM_SYSKEYDOWN
            say(f"key {msg.wParam:#x}")
        if question_open and user32.IsDialogMessageW(question_open[-1], ctypes.byref(msg)):
            continue
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))
    return True


def orders(main: int, thread: int) -> None:
    for line in sys.stdin:
        if line.startswith("busy "):
            user32.PostMessageW(main, WM_APP, int(float(line.split()[1]) * 1000), 0)
        elif line.startswith("front"):
            user32.PostMessageW(main, WM_APP + 1, 0, 0)
        elif line.startswith("focus link"):
            user32.PostMessageW(main, WM_APP + 2, 0, 0)
        elif line.startswith("open "):
            user32.PostMessageW(main, WM_APP + 3, 0, int(line.split()[1]))
    user32.PostThreadMessageW(thread, WM_QUIT, 0, 0)


if __name__ == "__main__":
    register("OvershoulderWin32Test", main_proc)
    windows = {"dialogs": dialogs, "asks": asks, "press": press, "fields": fields_only, "slow": slow,
               "letter": letter, "jumper": jumper, "canvas": canvas}[sys.argv[1]](*sys.argv[2:])
    threading.Thread(target=orders, args=(windows["main"], ctypes.windll.kernel32.GetCurrentThreadId()),
                     daemon=True).start()
    say(json.dumps(windows))
    pump(lambda: True)
