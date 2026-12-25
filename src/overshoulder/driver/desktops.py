"""Windows' own virtual desktops. A person can give agents one, named "Agents", and move windows there in Task View.
Which window is on which is asked of Windows each time: they move them whenever they like."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import winreg
from _ctypes import COMError  # comtypes itself only when it is needed: before pywinauto it would set COM to STA
from functools import cache

from overshoulder.driver import windows as w

NAME = "Agents"
_NAMES = r"Software\Microsoft\Windows\CurrentVersion\Explorer\VirtualDesktops\Desktops"
RPC_E_CHANGED_MODE = -2147417850


@cache
def _interface():
    from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

    class IVirtualDesktopManager(IUnknown):
        _iid_ = GUID("{A5CD92FF-29BE-454C-8D04-D82879FB3F1B}")
        _methods_ = [
            COMMETHOD([], HRESULT, "IsWindowOnCurrentVirtualDesktop", (["in"], wt.HWND),
                      (["out"], ctypes.POINTER(wt.BOOL))),
            COMMETHOD([], HRESULT, "GetWindowDesktopId", (["in"], wt.HWND), (["out"], ctypes.POINTER(GUID))),
        ]
    return IVirtualDesktopManager


def _ask(question, unsaid):
    """The answer of Windows' desktop manager to a question, a function that gets the manager, or unsaid."""
    import comtypes
    try:
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        entered = True
    except OSError as e:
        if e.winerror != RPC_E_CHANGED_MODE:  # this thread has its mode already, and COM with it
            raise
        entered = False
    try:
        return _answer(question, unsaid)
    finally:
        if entered:
            comtypes.CoUninitialize()


def _answer(question, unsaid):
    """Apart from _ask, so that nothing holds the manager any more when COM ends there."""
    import comtypes
    try:
        return question(comtypes.CoCreateInstance(comtypes.GUID("{AA509086-5CA9-4C25-8F95-589D3C07B48A}"),
                                                  interface=_interface()))
    except (OSError, COMError):
        return unsaid


def _name(desktop) -> str:
    """The name that the person gave a desktop, or "" if it has none."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf"{_NAMES}\{desktop}") as key:
            return str(winreg.QueryValueEx(key, "Name")[0])
    except OSError:
        return ""


def elsewhere(hwnd: int) -> bool:
    """Whether a window is on a desktop that is not in view. If Windows doesn't say, a window that it hides counts as
    one."""
    if w.cloak(hwnd) != w.BY_SHELL:  # which it does with all of those
        return False
    return _ask(lambda manager: not manager.IsWindowOnCurrentVirtualDesktop(hwnd), unsaid=True)


def is_for_agents(hwnd: int) -> bool:
    """Whether a window is on the desktop named "Agents" while another one is in view."""
    if not elsewhere(hwnd):
        return False
    return _ask(lambda manager: _name(manager.GetWindowDesktopId(hwnd)).strip().casefold() == NAME.casefold(),
                unsaid=False)
