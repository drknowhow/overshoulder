"""A classic Win32 app with dialogs, for tests: right of every monitor and never activated, so a run neither
shows nor takes the focus from whoever is at the PC.

    main window          "Bold", "Delete" (under the Open dialog), a combo box whose list is open over "Send"
      "Open" dialog      a shell folder view, a file name box, "Open"
      "Confirm" dialog   "Delete 3 files?", "OK", and "Close", which closes it

It prints its window handles as one JSON line, then "pressed <button>" for each press, until stdin closes.
"""

import ctypes
import ctypes.wintypes as wt
import json
import sys
import threading

user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.CreateWindowExW.restype = wt.HWND
user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, *[ctypes.c_int] * 4, wt.HWND,
                                   wt.HMENU, wt.HINSTANCE, wt.LPVOID]
user32.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

WS_CHILD, WS_VISIBLE, WS_POPUP, WS_CAPTION = 0x40000000, 0x10000000, 0x80000000, 0x00C00000
WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW = 0x08000000, 0x80
CBS_DROPDOWNLIST, CB_ADDSTRING, CB_SHOWDROPDOWN = 3, 0x143, 0x14F
SW_SHOWNOACTIVATE, WM_COMMAND, WM_QUIT = 4, 0x111, 0x12
BUTTONS = {101: "Bold", 102: "Delete", 103: "Send", 202: "Open", 302: "OK", 303: "Close"}


class WNDCLASS(ctypes.Structure):
    _fields_ = [("style", wt.UINT), ("proc", WNDPROC), ("cls_extra", ctypes.c_int), ("wnd_extra", ctypes.c_int),
                ("instance", wt.HINSTANCE), ("icon", wt.HANDLE), ("cursor", wt.HANDLE), ("brush", wt.HANDLE),
                ("menu", wt.LPCWSTR), ("name", wt.LPCWSTR)]


class COMBOBOXINFO(ctypes.Structure):
    _fields_ = [("size", wt.DWORD), ("item", wt.RECT), ("button", wt.RECT), ("state", wt.DWORD),
                ("combo", wt.HWND), ("edit", wt.HWND), ("list", wt.HWND)]


def _say(line: str) -> None:
    print(line, flush=True)


@WNDPROC
def _proc(hwnd, msg, wp, lp):
    if msg == WM_COMMAND and (wp >> 16) == 0 and (wp & 0xFFFF) in BUTTONS:
        _say(f"pressed {BUTTONS[wp & 0xFFFF]}")
        if BUTTONS[wp & 0xFFFF] == "Close":
            user32.DestroyWindow(hwnd)
        return 0
    return user32.DefWindowProcW(hwnd, msg, wp, lp)


@WNDPROC
def _dialog_proc(hwnd, msg, wp, lp):  # stands in for the dialog box class's own, which answers no WM_COMMAND
    if msg == WM_COMMAND:
        return _proc(hwnd, msg, wp, lp)
    return _dialog_default(hwnd, msg, wp, lp)


def _dialog_default(hwnd, msg, wp, lp):
    return user32.CallWindowProcW(_old_dialog_proc, hwnd, msg, wp, lp)


def _top(cls, title, style, x, y, width, height, owner=None):
    return user32.CreateWindowExW(WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW, cls, title, style, x, y, width, height,
                                  owner, None, None, None)


def _child(parent, cls, text, x, y, width, height, ident=0, style=0):
    return user32.CreateWindowExW(0, cls, text, WS_CHILD | WS_VISIBLE | style, x, y, width, height, parent,
                                  ident, None, None)


for _name in ("OvershoulderDialogTest", "SHELLDLL_DefView"):
    _wc = WNDCLASS(proc=_proc, name=_name, brush=6)
    user32.RegisterClassW(ctypes.byref(_wc))
user32.CallWindowProcW.restype = ctypes.c_ssize_t
user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.DestroyWindow.argtypes = [wt.HWND]
user32.SetWindowLongPtrW.restype = ctypes.c_void_p
user32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, WNDPROC]

left = user32.GetSystemMetrics(76) + user32.GetSystemMetrics(78) + 200  # right of the virtual screen
main = _top("OvershoulderDialogTest", "Overshoulder dialog test", WS_CAPTION, left, 60, 520, 420)
_child(main, "Button", "Bold", 10, 10, 70, 24, 101)
_child(main, "Button", "Delete", 150, 100, 70, 24, 102)
_child(main, "Button", "Send", 100, 36, 120, 24, 103)
combo = _child(main, "ComboBox", "", 100, 10, 120, 200, 0, CBS_DROPDOWNLIST)
for item in ("one", "two"):
    text = ctypes.create_unicode_buffer(item)
    user32.SendMessageW(combo, CB_ADDSTRING, 0, ctypes.cast(text, ctypes.c_void_p).value)

open_ = _top("#32770", "Open", WS_POPUP | WS_CAPTION, left + 100, 170, 320, 170, main)
_child(open_, "SHELLDLL_DefView", "", 5, 5, 290, 40)
name_box = _child(open_, "Edit", "", 5, 60, 180, 22, 201)
_child(open_, "Button", "Open", 200, 60, 70, 24, 202)

confirm = _top("#32770", "Confirm", WS_POPUP | WS_CAPTION, left + 60, 340, 300, 120, main)
_child(confirm, "Static", "Delete 3 files?", 10, 10, 200, 20)
_child(confirm, "Button", "OK", 10, 40, 70, 24, 302)
_child(confirm, "Button", "Close", 90, 40, 70, 24, 303)

for h in (open_, confirm):
    _old_dialog_proc = user32.SetWindowLongPtrW(h, -4, _dialog_proc)  # GWLP_WNDPROC
for h in (main, open_, confirm):
    user32.ShowWindow(h, SW_SHOWNOACTIVATE)
info = COMBOBOXINFO(size=ctypes.sizeof(COMBOBOXINFO))
user32.GetComboBoxInfo(combo, ctypes.byref(info))
user32.SendMessageW(combo, CB_SHOWDROPDOWN, 1, 0)
_say(json.dumps({"main": main, "open": open_, "confirm": confirm, "list": info.list, "name_box": name_box}))

thread = ctypes.windll.kernel32.GetCurrentThreadId()
threading.Thread(target=lambda: (sys.stdin.read(), user32.PostThreadMessageW(thread, WM_QUIT, 0, 0)),
                 daemon=True).start()
msg = wt.MSG()
while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
    user32.TranslateMessage(ctypes.byref(msg))
    user32.DispatchMessageW(ctypes.byref(msg))
