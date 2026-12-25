"""UI Automation access through pywinauto: scoped observation, element refs, patterns.

Elements are handed to callers as short refs ("e12"). A ref resolves back to the same UIA element
for the life of the cache; acting on it re-reads its rect and identity first so the gateway can
refuse a target that moved or vanished.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import functools
import itertools
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from typing import NamedTuple

from overshoulder.driver import background as bg
from overshoulder.driver import windows as w
from overshoulder.driver.background import NoAnswer
from overshoulder.driver.windows import Rect

try:  # pywinauto is Windows-only; import lazily-safe for type checkers on other platforms
    from _ctypes import COMError  # not from comtypes: imported before pywinauto, it would set COM to STA

    from pywinauto.uia_defines import IUIA, NoPatternInterfaceError, get_elem_interface
    from pywinauto.uia_element_info import UIAElementInfo
except ImportError:  # pragma: no cover
    COMError, NoPatternInterfaceError, UIAElementInfo = OSError, OSError, None


def _stay_behind() -> None:
    """Before it presses, sets or chooses a control, UI Automation gives it the focus, and brings its app in front of
    the person's window for that (measured on Chrome, Edge, VS Code and WPF). It leaves that out if it is told to, which
    only its client from Windows 8 on can be."""
    import comtypes

    ours, module = IUIA(), IUIA().ui_automation_client
    ours.iuia = comtypes.CoCreateInstance(module.CUIAutomation8._reg_clsid_, interface=module.IUIAutomation2,
                                          clsctx=comtypes.CLSCTX_INPROC_SERVER)
    ours.iuia.AutoSetFocus = False
    ours.root, ours.get_focused_element = ours.iuia.GetRootElement(), ours.iuia.GetFocusedElement


if UIAElementInfo is not None:
    _stay_behind()


def _rect(info) -> Rect:
    r = info.rectangle
    return Rect(r.left, r.top, r.right, r.bottom)


def _is_password(info) -> bool:
    try:
        return bool(info.element.CurrentIsPassword)
    except Exception:
        return False


@dataclass
class Element:
    ref: str
    info: object  # UIAElementInfo
    root_hwnd: int
    depth: int


class ElementCache:
    """Ref -> live UIA element, one per lease. ids: where the refs get their numbers."""

    def __init__(self, limit: int = 5000, ids: Iterator[int] | None = None):
        self._lock = threading.Lock()
        self._by_ref: dict[str, Element] = {}
        self._by_runtime: dict[tuple, str] = {}
        self._ids = ids or itertools.count(1)
        self.limit = limit

    def put(self, info, root_hwnd: int, depth: int, rid: tuple | None = None) -> Element:
        """rid: its runtime id, if known. Otherwise its app is asked."""
        with self._lock:
            if rid is None:
                try:
                    rid = tuple(info.runtime_id or ())
                except Exception:
                    rid = ()
            if rid and rid in self._by_runtime:
                ref = self._by_runtime[rid]
                el = self._by_ref[ref] = self._by_ref.pop(ref)  # the last to go
                el.info = info
                # The items of an open menu are also listed in the window it belongs to; a click goes to the menu.
                if not w.is_owned_by(el.root_hwnd, root_hwnd):
                    el.root_hwnd = root_hwnd
                return el
            if len(self._by_ref) >= self.limit:  # the oldest go, never one that has just been given out
                for old in list(self._by_ref)[:max(1, self.limit // 10)]:
                    del self._by_ref[old]
                self._by_runtime = {k: ref for k, ref in self._by_runtime.items() if ref in self._by_ref}
            ref = f"e{next(self._ids)}"
            el = Element(ref, info, root_hwnd, depth)
            self._by_ref[ref] = el
            if rid:
                self._by_runtime[rid] = ref
            return el

    def get(self, ref: str) -> Element | None:
        with self._lock:
            return self._by_ref.get(ref)


def describe_all(elements: list[Element]) -> list[dict]:
    """Describe elements, dropping any that vanish mid-read (apps rebuild their UI while loading)."""
    out = []
    for el in elements:
        try:
            out.append(describe(el))
        except Exception:
            continue
    return out


def describe(el: Element) -> dict:
    info = el.info
    r = _rect(info)
    d = {"ref": el.ref, "name": info.name or "", "type": info.control_type or "",
         "rect": [r.left, r.top, r.right, r.bottom], "depth": el.depth}
    if info.automation_id:
        d["auto_id"] = info.automation_id
    if not info.enabled:
        d["enabled"] = False
    if _is_password(info):
        d["password"] = True
    return d


def roots_for_window(hwnd: int) -> list[int]:
    """The dialogs and popups a window owns, topmost first, then the window itself. Each is walked by itself,
    so every element is known by the window it is in."""
    return [*(h for h, _ in w.owned_windows(hwnd)), hwnd]


def _windows_apart(window: int) -> list[int]:
    """The windows whose controls UI Automation leaves out of the tree of this one. While a window is on another desktop
    those are its dialogs and every window inside it, which most classic controls are. Each tells of itself if asked."""
    if not w.is_cloaked(window):
        return []
    dialogs = [h for h, _ in w.owned_windows(window)]
    return dialogs + [h for top in (window, *dialogs) for inside in w.windows_inside(top).values() for h in inside]


def _find_all(window: int, condition, read=None, itself: bool = False) -> list:
    """Everything in a window that meets a condition, found by UI Automation in one call. read: what to read of it in
    that call. itself: the window counts too."""
    from pywinauto.uia_defines import IUIA
    scopes, out = IUIA().tree_scope, []
    apart, seen = _windows_apart(window), set()
    for part in (window, *apart):
        scope = scopes["subtree" if itself or part != window else "descendants"]
        try:
            top = UIAElementInfo(part).element
            found = top.FindAll(scope, condition) if read is None else top.FindAllBuildCache(scope, condition, read)
        except Exception:
            if part != window and not w.is_window(part):  # it has just closed
                continue
            raise
        for e in (found.GetElement(i) for i in range(found.Length if found else 0)):
            if apart and (key := _runtime_id(e, read)):  # an item of a .NET menu or list has none
                if key in seen:
                    continue
                seen.add(key)
            out.append(e)
    return out


def _runtime_id(element, read) -> tuple[int, ...]:
    ids = element.GetRuntimeId() if read is None else element.GetCachedPropertyValue(_uia_ids().UIA_RuntimeIdPropertyId)
    return tuple(ids or ())


def _children(info, inside: dict[int, list[int]]) -> list:
    """What UI Automation lists right below an element. inside: the windows in each window, if it leaves them out."""
    kids = info.children()
    if not inside or not (own := info.element.CurrentNativeWindowHandle):
        return kids
    listed, apart = {k.element.CurrentNativeWindowHandle for k in kids}, []
    for h in inside.get(own, ()):
        if h not in listed:
            with suppress(Exception):  # it has just closed
                apart.append(UIAElementInfo(h))
    return apart + kids


def walk(cache: ElementCache, root_hwnd: int, max_nodes: int = 400, max_depth: int = 25,
         only_named: bool = False) -> list[Element]:
    """Breadth-first walk under a top-level window, skipping offscreen elements. UI Automation lists a
    window's dialogs under it too; those are left out here (roots_for_window gives them as windows of their
    own). A list opened by a combo box has no owner, so it stays with the window whose combo box it is."""
    root = UIAElementInfo(root_hwnd)
    out: list[Element] = [cache.put(root, root_hwnd, 0)]
    frontier, inside = [(root, 0)], w.windows_inside(root_hwnd) if w.is_cloaked(root_hwnd) else {}
    while frontier and len(out) < max_nodes:
        nxt = []
        for info, depth in frontier:
            if depth >= max_depth:
                continue
            try:
                kids = _children(info, inside)
            except Exception:
                continue
            for k in kids:
                try:
                    if k.element.CurrentIsOffscreen:
                        continue
                    native = k.element.CurrentNativeWindowHandle
                    if native and w.is_owned_by(native, root_hwnd):
                        continue
                except Exception:
                    continue
                el = cache.put(k, root_hwnd, depth + 1)
                if not only_named or k.name:
                    out.append(el)
                nxt.append((k, depth + 1))
                if len(out) >= max_nodes:
                    break
            if len(out) >= max_nodes:
                break
        frontier = nxt
    return out


def window_of(el: Element, at: tuple[int, int] | None = None) -> int:
    """The top-level window that shows an element (at a point, or its centre), 0 if nothing says, -1 if none does.
    The list that a combo box opens is a window of its own, though it is walked with the window the box is in. So is
    the open menu of a WinForms app, whose items name the menu bar as theirs but lie outside it."""
    try:
        return _shown_by(el.info.element, at or _rect(el.info).center())
    except Exception:
        return 0


def _shown_by(element, at: tuple[int, int]) -> int:
    home = _handle_at(_iuia(), element)
    if home and not w.window_rect(home).contains(*at):
        return w.menu_at(home, *at) or -1
    return w.user32.GetAncestor(home, w.GA_ROOT) or home


def by_automation_id(cache: ElementCache, root_hwnd: int, auto_id: str) -> list[Element]:
    """Elements under a top-level window with this automation id, found by UI Automation's own FindAll
    instead of a walk, which reads each element over COM. Offscreen ones and those in a dialog of the window
    are skipped, as walk skips them. Their depth is not counted (1)."""
    from pywinauto.uia_defines import IUIA
    iuia = IUIA()
    cond = iuia.iuia.CreatePropertyCondition(iuia.UIA_dll.UIA_AutomationIdPropertyId, auto_id)
    out = []
    for e in _find_all(root_hwnd, cond):
        try:
            if e.CurrentIsOffscreen:
                continue
            top = _top_window_of(iuia.iuia, e)
            if not top or w.is_owned_by(top, root_hwnd):
                continue
        except Exception:
            continue
        out.append(cache.put(UIAElementInfo(e), root_hwnd, 1))
    return out


def items_shown_in(menu: int, window: int) -> list:
    """The items of an open menu (their UI Automation infos) that are listed under the menu bar of its window
    instead, as in WinForms, which calls those outside the bar offscreen."""
    from pywinauto.uia_defines import IUIA
    iuia = IUIA()
    cond = iuia.iuia.CreatePropertyCondition(iuia.UIA_dll.UIA_ControlTypePropertyId,
                                             iuia.UIA_dll.UIA_MenuItemControlTypeId)
    infos = [UIAElementInfo(e) for e in _find_all(window, cond)]
    shown = w.window_rect(menu)
    return [i for i in infos if not _rect(i).empty and shown.contains(*_rect(i).center())]


def _all_of(root_hwnd: int, kinds: tuple[str, ...], props: tuple[str, ...]) -> list:
    """Every element of a window, or those of these control types, found and read in one call, however many there
    are. Its dialogs are listed under it too."""
    ask, ids = _iuia(), _uia_ids()
    of = [ask.CreatePropertyCondition(ids.UIA_ControlTypePropertyId, getattr(ids, f"UIA_{kind}ControlTypeId"))
          for kind in kinds] or [ask.CreateTrueCondition()]
    return _all_that(root_hwnd, functools.reduce(ask.CreateOrCondition, of), props)


def _all_that(root_hwnd: int, condition, props: tuple[str, ...], more: tuple[int, ...] = ()) -> list:
    """more: further properties, by their numbers."""
    ask, ids = _iuia(), _uia_ids()
    read = ask.CreateCacheRequest()
    for prop in ({getattr(ids, f"UIA_{prop}PropertyId") for prop in (*props, "RuntimeId")} | {*more}):
        read.AddProperty(prop)
    return _find_all(root_hwnd, condition, read)


def _kind(element) -> str:
    """The control type of an element from _all_of, in small letters."""
    from pywinauto.uia_defines import IUIA
    return IUIA().known_control_type_ids.get(element.CachedControlType, "").lower()


def texts_in(element, limit: int = 20) -> list[str]:
    """What the texts inside a button say. Its own name may be empty, or only that of the object it stands for."""
    ask, ids = _iuia(), _uia_ids()
    try:
        read = ask.CreateCacheRequest()
        read.AddProperty(ids.UIA_NamePropertyId)
        # The items of an open menu are inside the one that opened it, with texts of their own.
        menu = element.CurrentControlType == ids.UIA_MenuItemControlTypeId
        found = element.FindAllBuildCache(
            ids.TreeScope_Children if menu else ids.TreeScope_Descendants,
            ask.CreatePropertyCondition(ids.UIA_ControlTypePropertyId, ids.UIA_TextControlTypeId), read)
        names = [found.GetElement(i).CachedName or "" for i in range(min(found.Length, limit) if found else 0)]
    except Exception:  # it has just vanished
        return []
    return [name for name in names if name]


class Shown(NamedTuple):
    """A control that keys can press, as UI Automation shows it."""
    names: tuple[str, ...]  # its own, and what the texts in it say
    kind: str  # its control type, in small letters
    key: str = ""  # the character marked on it, "" if none is told
    alt: bool = False  # it is told as one to press with Alt
    default: bool | None = None  # whether Enter presses it while another control has the focus; None if nothing says
    focus: bool = True  # whether it may be the one that has the focus
    wpf: bool = False  # that toolkit tells every letter, and takes it without Alt in any window


_MARKED = re.compile(r"(alt\W+)?(.)", re.IGNORECASE | re.DOTALL)  # "D", "Alt+D", "Alt, D"


def shown_buttons(root_hwnd: int, focus: int = 0, timeout_s: float = 3.0) -> list[Shown]:
    """The enabled buttons, links, check boxes and menu items of a window, also those scrolled out of sight or in a
    minimized one: they can have the focus too. Left out are classic buttons, which are windows and say more
    themselves, and menu items that only open a menu. focus: the window in it that has the focus. Raises if it takes
    too long."""
    def look() -> list[Shown]:
        kinds = ("Button", "SplitButton", "Hyperlink", "MenuItem", "CheckBox", "RadioButton")
        found = _all_of(root_hwnd, kinds, ("Name", "ControlType", "IsEnabled", "AccessKey", "AcceleratorKey",
                                           "FrameworkId", "NativeWindowHandle", "IsExpandCollapsePatternAvailable"))
        ask, ids = _iuia(), _uia_ids()
        dialogs = bool(w.owned_windows(root_hwnd))  # their buttons are listed here too, but have their own focus
        inside = focus not in (0, root_hwnd)
        out = []
        for e in found:
            kind, own, framework = _kind(e), e.CachedNativeWindowHandle or 0, e.CachedFrameworkId or ""
            opens = kind == "menuitem" and e.GetCachedPropertyValue(ids.UIA_IsExpandCollapsePatternAvailablePropertyId)
            if not e.CachedIsEnabled or opens or own and bg.is_button_class(own) \
                    or dialogs and w.is_owned_by(_top_window_of(ask, e), root_hwnd):
                continue
            told = (_MARKED.fullmatch(key or "") for key in (e.CachedAccessKey, e.CachedAcceleratorKey))
            mark = next(filter(None, told), None)
            key = mark[2] if mark else ""
            wpf = framework == "WPF"
            # Of a button that is the default one and has a letter, WPF tells only the letter.
            default = {"\r": True, "": False}.get(key) if wpf else None
            # In a page the whole tree is that of its window.
            has = not inside or framework == "Chrome" or w.in_one_line(own or _handle_at(ask, e), focus)
            names = (e.CachedName or "", *(texts_in(e) if wpf or not e.CachedName else ()))
            out.append(Shown(tuple(dict.fromkeys(names)), kind, key.strip("\r\x1b"), bool(mark and mark[1]), default,
                             has, wpf))
        return out

    return _in_time(look, timeout_s, f"the buttons of window {root_hwnd:#x}")


class Place(NamedTuple):
    """Something that can be seen in a window now."""
    rect: Rect  # on the screen
    names: tuple[str, ...]  # its own, and of what can be pressed also what the texts in it say; without empty ones
    press: bool  # whether it can be pressed
    told: bool  # whether UI Automation says what it is. If not, the app may draw anything there


_PRESSED = frozenset({"button", "splitbutton", "hyperlink", "menuitem", "checkbox", "radiobutton"})
_UNTOLD = frozenset({"", "window", "pane", "custom", "image"})


def places(root_hwnd: int, timeout_s: float = 3.0) -> list[Place]:
    """What can be seen in a window now. A page's clickable boxes can be pressed too. Raises if it takes too long."""
    def look() -> list[Place]:
        ask, ids = _iuia(), _uia_ids()
        out = []
        for e in _all_that(root_hwnd, ask.CreatePropertyCondition(ids.UIA_IsOffscreenPropertyId, False),
                           ("Name", "ControlType", "FrameworkId", "BoundingRectangle", "IsInvokePatternAvailable")):
            r, kind, framework = e.CachedBoundingRectangle, _kind(e), e.CachedFrameworkId or ""
            rect = Rect(r.left, r.top, r.right, r.bottom)
            if rect.empty:
                continue
            press = kind in _PRESSED or bool(
                e.GetCachedPropertyValue(ids.UIA_IsInvokePatternAvailablePropertyId))
            texts = texts_in(e) if press and (not e.CachedName or framework == "WPF") else ()
            names = tuple(name for name in dict.fromkeys((e.CachedName or "", *texts)) if name.strip())
            untold = kind in _UNTOLD or kind == "group" and framework != "Chrome" or press and not names
            out.append(Place(rect, names, press, not untold))
        return out

    return _in_time(look, timeout_s, f"what window {root_hwnd:#x} shows")


class Reading(NamedTuple):
    """One control of a window as it was at one moment."""
    key: tuple[int, ...]  # the same as long as the app keeps the control
    kind: str  # its control type, as in describe()
    name: str
    rect: Rect
    state: dict  # what it holds and how it stands: "value", "on", "selected", "open", "enabled"
    auto_id: str
    password: bool
    element: object


_SWITCH = {0: "off", 1: "on", 2: "partly"}
_OPENED = {0: False, 1: True, 2: True}  # a control that never opens says 3


def read_all(root_hwnd: int, timeout_s: float = 3.0) -> list[Reading]:
    """Everything a window shows now, read in one call. Its dialogs are listed under it too. What a password field
    holds is left out. Raises if it takes too long."""
    def look() -> list[Reading]:
        from pywinauto.uia_defines import IUIA
        ask, ids, kinds = _iuia(), _uia_ids(), IUIA().known_control_type_ids
        states = {"value": ids.UIA_ValueValuePropertyId, "amount": ids.UIA_RangeValueValuePropertyId,
                  "on": ids.UIA_ToggleToggleStatePropertyId, "selected": ids.UIA_SelectionItemIsSelectedPropertyId,
                  "open": ids.UIA_ExpandCollapseExpandCollapseStatePropertyId}
        has = {"value": ids.UIA_IsValuePatternAvailablePropertyId,
               "amount": ids.UIA_IsRangeValuePatternAvailablePropertyId,
               "on": ids.UIA_IsTogglePatternAvailablePropertyId,
               "selected": ids.UIA_IsSelectionItemPatternAvailablePropertyId,
               "open": ids.UIA_IsExpandCollapsePatternAvailablePropertyId}
        out = []
        for e in _all_that(root_hwnd, ask.CreatePropertyCondition(ids.UIA_IsOffscreenPropertyId, False),
                           ("RuntimeId", "Name", "ControlType", "BoundingRectangle", "IsEnabled", "IsPassword",
                            "AutomationId"),
                           (*states.values(), *has.values())):
            r = e.CachedBoundingRectangle
            password = bool(e.CachedIsPassword)
            state = {} if e.CachedIsEnabled else {"enabled": False}
            for what, prop in states.items():
                if not e.GetCachedPropertyValue(has[what]) or password and what == "value":
                    continue
                now = e.GetCachedPropertyValue(prop)
                if what == "on":
                    state[what] = _SWITCH.get(now, "partly")
                elif what == "open":
                    if now in _OPENED:
                        state[what] = _OPENED[now]
                elif what == "amount":  # a slider; one that also has a text says that
                    state.setdefault("value", now)
                else:
                    state[what] = now
            out.append(Reading(tuple(e.GetCachedPropertyValue(ids.UIA_RuntimeIdPropertyId) or ()),
                               kinds.get(e.CachedControlType, ""), e.CachedName or "",
                               Rect(r.left, r.top, r.right, r.bottom), state, e.CachedAutomationId or "", password, e))
        return out

    return _in_time(look, timeout_s, f"what window {root_hwnd:#x} shows")


def ref_of(cache: ElementCache, reading: Reading, root_hwnd: int) -> str:
    """A ref for a control that read_all found, the one it has already if an agent has seen it."""
    return cache.put(UIAElementInfo(reading.element), root_hwnd, 0, reading.key).ref


def seen_at(el: Element) -> tuple[str, Rect | None]:
    """An element's name, and where it can be seen now, None if it can't. Raises when it is gone."""
    e = el.info.element
    r = e.CurrentBoundingRectangle
    rect = Rect(r.left, r.top, r.right, r.bottom)
    return e.CurrentName or "", None if rect.empty or e.CurrentIsOffscreen else rect


def _in_time(read: Callable[[], object], timeout_s: float, what: str):
    """The answer of read(), which runs on a thread of its own, so that an app that is slow to answer can't hold the
    caller up."""
    got = []

    def run() -> None:
        try:
            got.append(read())
        except Exception:  # said below, in the caller's thread
            pass

    thread = threading.Thread(target=run, name="uia-buttons", daemon=True)
    thread.start()
    thread.join(timeout_s)
    if not got:
        raise RuntimeError(f"{what} could not be read, or not within {timeout_s:g} s")
    return got[0]


def _handle_at(iuia, element) -> int:
    """The nearest window handle at or above a UI Automation element; 0 when there is none."""
    e = element
    for _ in range(64):
        if not e:
            return 0
        if native := e.CurrentNativeWindowHandle:
            return native
        e = iuia.RawViewWalker.GetParentElement(e)
    return 0


def _top_window_of(iuia, element) -> int:
    """The top-level window a UI Automation element is in; 0 when nothing says."""
    native = _handle_at(iuia, element)
    return w.user32.GetAncestor(native, w.GA_ROOT) or native


def find(elements: list[Element], name: str | None = None, name_re: str | None = None,
         control_type: str | None = None, auto_id: str | None = None) -> list[Element]:
    rx = re.compile(name_re, re.IGNORECASE) if name_re else None
    hits = []
    for el in elements:
        info = el.info
        if name is not None and (info.name or "") != name:
            continue
        if rx and not rx.search(info.name or ""):
            continue
        if control_type and (info.control_type or "").lower() != control_type.lower():
            continue
        if auto_id and info.automation_id != auto_id:
            continue
        hits.append(el)
    return hits


def element_state(el: Element) -> dict | None:
    """Fresh identity + rect, or None if the element no longer exists."""
    info = el.info
    try:
        r = _rect(info)
        return {"rect": r, "name": info.name or "", "type": info.control_type or "",
                "auto_id": info.automation_id or "", "pid": info.process_id,
                "password": _is_password(info), "enabled": bool(info.enabled)}
    except Exception:
        return None


# -- patterns ------------------------------------------------------------------------------------

def _wrapper(el: Element):
    from pywinauto.controls.uiawrapper import UIAWrapper
    return UIAWrapper(el.info)


# These go through the pattern interfaces, not the control-type wrapper's methods: a wrapper picked for
# the control type (a ListItem, say) may not have the method, while a missing pattern always raises
# NoPatternInterfaceError, which the ladder turns into a refusal.
# What a control answers when it did not do it, so that another method may be tried: not supported (UIA's and .NET's),
# wrong state, bad argument, access denied, not implemented, no such interface, no default action, call rejected, app
# busy with another call, call not possible from here.
REFUSALS = frozenset({0x80040204, 0x80131515, 0x80131509, 0x80070057, 0x80070005, 0x80004001,
                      0x80004002, 0x80020003, 0x80010001, 0x8001010A, 0x8001010D})
# A .NET app answers some of them also when the button's own code ran and failed (measured on WinForms), so a press
# may have done it: not supported, wrong state, bad argument, access denied, not implemented, bad cast.
RAN_AND_FAILED = frozenset({0x80131515, 0x80131509, 0x80070057, 0x80070005, 0x80004001, 0x80004002})
UIA_E_ELEMENTNOTENABLED, DISP_E_EXCEPTION = 0x80040200, 0x80020009
CALL_S = 3.0  # UI Automation may need 2 s by itself to reach an app (measured); a longer call is looked into
_unread: dict[int, threading.Thread] = {}  # by process: lives as long as nothing can be read from it


def unreadable(hwnd: int) -> bool:
    """Whether an app is still inside a call that was given up (_call). UI Automation reads nothing from it until
    then, for no program, and whoever tries waits for a minute."""
    thread = _unread.get(w.app_pid(hwnd))
    return thread is not None and thread.is_alive()


def _call(el: Element, call: Callable[[], object]) -> None:
    """Make a call that runs the app's own code. Some toolkits come back only when that code is done, which is not
    before a dialog that it opened is answered. So it isn't waited for once the app takes messages again, and no
    longer than ANSWER_S if it doesn't: NoAnswer, and the app is unreadable until it has come back."""
    try:
        home = _handle_at(_iuia(), el.info.element) or el.root_hwnd  # a busy app would not say it later
    except Exception:
        home = getattr(el, "root_hwnd", 0)
    done, failed = threading.Event(), []

    def run() -> None:
        try:
            call()
        except Exception as e:
            failed.append(e)
        done.set()
        while threading.current_thread() in _unread.values() and w.is_window(home):
            try:  # the call may have ended only for us
                _ = UIAElementInfo(home).element.CurrentName
                break
            except Exception:
                time.sleep(1)

    began, thread = time.monotonic(), threading.Thread(target=run, name="uia-call", daemon=True)
    thread.start()
    done.wait(CALL_S)
    while not done.is_set():
        answers = bg.answers(home, 0.25)
        if done.wait(0.25):
            break
        if answers or time.monotonic() - began >= bg.ANSWER_S:
            _unread[w.app_pid(home)] = thread
            raise NoAnswer("the app has taken it and is not done with it, as when a dialog it opened waits for an "
                           "answer; nothing can be read from it until then" if answers else
                           f"the app has not answered for {bg.ANSWER_S:g} s")
    if failed:
        raise failed[0]


def _once(el: Element, call: Callable[[], object], refusals: frozenset[int] = REFUSALS) -> None:
    """Make the one call of a pattern that changes something."""
    _answered(lambda: _call(el, call), refusals)


def _answered(call: Callable[[], object], refusals: frozenset[int]) -> None:
    """Make a call. An error the control did not answer with itself (it timed out, the connection broke, the control
    went away) leaves open whether it did it: NoAnswer."""
    try:
        call()
    except COMError as e:
        error = e.hresult & 0xFFFFFFFF
        if error in refusals:
            raise
        if error == UIA_E_ELEMENTNOTENABLED:
            raise bg.Unavailable(f"{bg.GREYED_OUT}, or it can only be read") from e
        if error == DISP_E_EXCEPTION:  # only an accessible object gives the error of that code with it
            code = e.details[4] if isinstance(e.details[4], int) else e.hresult
            raise NoAnswer(f"the control's own code failed (error {code & 0xFFFFFFFF:#x})") from e
        raise NoAnswer(f"the control gave no proper answer (error {error:#x})") from e


def greyed_out(el) -> bool:
    """Whether a control says that it takes no input now. For one that the app draws, no window can tell."""
    try:
        return not el.info.element.CurrentIsEnabled
    except Exception:  # it is gone, or does not say
        return False


def _read_after(read: Callable[[], object]):
    """What the control shows after the call, or None: failing to read it is no failure of the call."""
    try:
        return read()
    except COMError:
        return None


def _press(el: Element, call: Callable[[], object]) -> None:
    _once(el, call, REFUSALS - RAN_AND_FAILED)


OBJID_CLIENT, DODEFAULTACTION, SELFLAG_TAKEFOCUS = 0xFFFFFFFC, -5018, 1
# What WinForms draws itself; its other classes are built on those of Windows.
WINFORMS = ("WindowsForms10.Window.", "WindowsForms10.STATIC.")


def takes_a_click(el: Element) -> bool:
    """Whether a control should be clicked rather than invoked. WinForms runs the code of a menu's or tool bar's
    item inside Invoke, and while a dialog that it opens is there nothing can be read from the app (measured),
    not even the dialog. After a click it can. An item of a closed menu can only be invoked."""
    try:
        home = _handle_at(_iuia(), el.info.element)
        return w.class_name(home).startswith(WINFORMS) and bg.in_client(window_of(el), *_rect(el.info).center())
    except Exception:
        return False


def default_action(hwnd: int) -> None:
    """Press a .NET push button by the default action of its accessible object. The button message does nothing to one
    that never takes the focus, as on a keypad on screen. Invoke presses it, but then nothing can be read from the app
    while a dialog that the button opened waits for its answer (measured)."""
    import comtypes  # not before pywinauto, see COMError
    from comtypes.automation import IDispatch

    def press() -> None:
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        try:
            button = ctypes.POINTER(IDispatch)()
            try:
                ctypes.oledll.oleacc.AccessibleObjectFromWindow(wt.HWND(hwnd), wt.DWORD(OBJID_CLIENT),
                                                                ctypes.byref(IDispatch._iid_), ctypes.byref(button))
            except OSError as e:
                raise bg.BackgroundUnsupported(f"the button has no accessible object ({e})") from e
            button.Invoke(DODEFAULTACTION, 0)
            del button
        finally:
            comtypes.CoUninitialize()

    with bg.without_their_keys(hwnd):
        _answered(lambda: bg.in_app(hwnd, press, 0.25), REFUSALS - RAN_AND_FAILED)


def invoke(el: Element) -> None:
    _press(el, _wrapper(el).iface_invoke.Invoke)


def toggle(el: Element) -> str | None:
    iface = _wrapper(el).iface_toggle
    _press(el, iface.Toggle)
    return _read_after(lambda: str(iface.CurrentToggleState))


def select(el: Element) -> None:
    _press(el, _wrapper(el).iface_selection_item.Select)


def set_value(el: Element, value: str) -> None:
    iface = _wrapper(el).iface_value
    _once(el, lambda: iface.SetValue(value))


def set_range_value(el: Element, value: float) -> float | None:
    """Set a slider's or spinner's number through RangeValue and return what it reads back. A number
    outside its range raises ValueError naming the range."""
    rv = _wrapper(el).iface_range_value
    lo, hi = rv.CurrentMinimum, rv.CurrentMaximum
    if not lo <= value <= hi:
        raise ValueError(f"{value:g} is outside this control's range, {lo:g} to {hi:g}")
    _once(el, lambda: rv.SetValue(value))
    return _read_after(lambda: rv.CurrentValue)


def focus(el: Element) -> None:
    _call(el, el.info.element.SetFocus)  # the control that loses it may check its text and open a dialog


def control_window(el) -> int:
    """The window that a control is itself, to which its keys go. 0 if the app draws it in another one, if it is in a
    window of its own, such as an open list, and in a browser, where keys take another way."""
    own, top = getattr(getattr(el, "info", None), "handle", None) or 0, getattr(el, "root_hwnd", 0)
    return own if own not in (0, top) and bg.root_of(own) == top and not bg.is_chromium(own) else 0


def give_focus(el: Element) -> None:
    """Give an element the focus for keys that are sent to it, inside its app, which stays where it is. UI Automation's
    own call would bring the app in front, and the app would lose the focus again as soon as the person's window is back
    there."""
    own = control_window(el)
    try:
        if own and el.info.element.CurrentIsKeyboardFocusable and bg.give_focus(own, el.info.control_type or ""):
            return
    except bg.BackgroundUnsupported:
        pass  # nobody may join its thread
    if not _focus_quietly(el):
        focus(el)


def _focus_quietly(el: Element) -> bool:
    """Through the older accessibility interface, whose call moves the focus and nothing else. False if the element
    doesn't say that it has it then."""
    try:
        accessible = get_elem_interface(el.info.element, "LegacyIAccessible")
        _call(el, lambda: accessible.Select(SELFLAG_TAKEFOCUS))
    except (NoPatternInterfaceError, COMError):
        return False
    end = time.monotonic() + 0.3
    while not (has := has_focus(el)) and time.monotonic() < end:  # a browser passes it on to the page
        time.sleep(0.02)
    return has


def has_focus(el: Element) -> bool:
    """Whether an element says that it has the keyboard focus. In a window behind others many never do."""
    try:
        return bool(el.info.element.CurrentHasKeyboardFocus)
    except Exception:
        return False


def focus_elsewhere(el: Element) -> bool:
    """Whether the keyboard focus is certainly in another control, for a window in front. One that holds this one, or
    that it holds, says nothing: a box passes the focus on, and some apps name their window only."""
    if has_focus(el):
        return False
    try:
        iuia, this = _iuia(), el.info.element
        now = iuia.GetFocusedElement()
        up = iuia.RawViewWalker.GetParentElement

        def within(e, other) -> bool:
            for _ in range(60):
                if not e:
                    return False
                if iuia.CompareElements(e, other):
                    return True
                e = up(e)
            return True  # too deep to tell

        return bool(now) and not within(now, this) and not within(this, now)
    except Exception:
        return False


def activate(hwnd: int) -> None:
    """Bring a top-level window to the front via UIA (no synthetic Alt press)."""
    UIAElementInfo(hwnd).element.SetFocus()


def keys_of(info) -> tuple[str, str]:
    """(accelerator key, access key) as UI Automation reports them, e.g. ("Ctrl+S", "Alt, F")."""
    try:
        e = info.element
        return e.CurrentAcceleratorKey or "", e.CurrentAccessKey or ""
    except Exception:
        return "", ""


def read(el: Element) -> dict:
    """Name, plus value or document text when the element exposes them."""
    info = el.info
    out = {"name": info.name or ""}
    wr = _wrapper(el)
    try:
        out["value"] = wr.iface_value.CurrentValue
    except Exception:
        pass
    if "value" not in out:
        try:
            out["value"] = wr.iface_range_value.CurrentValue  # a slider or spinner: a number
        except Exception:
            pass
    if "value" not in out:
        try:
            out["text"] = wr.iface_text.DocumentRange.GetText(-1)
        except Exception:
            pass
    try:
        out["toggle"] = str(wr.iface_toggle.CurrentToggleState)
    except Exception:
        pass
    return out


def _iuia():
    from pywinauto.uia_defines import IUIA
    return IUIA().iuia


def _uia_ids():
    from pywinauto.uia_defines import IUIA
    return IUIA().UIA_dll


def _probe(elem) -> dict | None:
    if elem is None:
        return None
    try:
        info = UIAElementInfo(elem)
        return {"name": info.name or "", "type": info.control_type or "", "pid": info.process_id,
                "password": bool(elem.CurrentIsPassword)}
    except Exception:
        return None


def info_for_handle(hwnd: int) -> dict | None:
    """Name, control type, pid and IsPassword of the UIA element behind a window handle."""
    try:
        return _probe(UIAElementInfo(hwnd).element)
    except Exception:
        return None


def password_rects(root_hwnd: int) -> list[Rect] | None:
    """Screen rects of the password fields in a top-level window, found by UI Automation's own FindAll in
    one cross-process call. None when the window's tree can't be read."""
    try:
        from pywinauto.uia_defines import IUIA
        iuia = IUIA()
        cond = iuia.iuia.CreatePropertyCondition(iuia.UIA_dll.UIA_IsPasswordPropertyId, True)
        out = []
        for e in _find_all(root_hwnd, cond, itself=True):
            r = e.CurrentBoundingRectangle
            rect = Rect(r.left, r.top, r.right, r.bottom)
            if not rect.empty:
                out.append(rect)
        return out
    except Exception:
        return None


def any_password(root_hwnd: int, max_nodes: int = 3000) -> bool | None:
    """Whether any password field exists in a window's tree (None if the tree cannot be read)."""
    try:
        for root in roots_for_window(root_hwnd):
            for el in walk(ElementCache(), root, max_nodes=max_nodes):
                if _is_password(el.info):
                    return True
        return False
    except Exception:
        return None


# What a click on anything drawn inside it presses, such as the picture on a button.
PUSHED = frozenset({"button", "splitbutton", "hyperlink", "menuitem"})


def element_in_window_at(root_hwnd: int, x: int, y: int) -> dict | None:
    """The smallest element of a window's own tree containing (x, y), even if the window is covered, by a
    dialog of its own too: windows.app_window_at says which of an app's windows a click there is for. An
    open combo box's list is in the tree but is a window by itself, which such a click does not reach. "pressed" is
    what the smallest button, link or menu item there says: its name and the texts in it, [] if there is none."""
    try:
        under = []
        for n, e in enumerate(_all_of(root_hwnd, (), ("ControlType", "BoundingRectangle", "IsOffscreen"))):
            r = e.CachedBoundingRectangle
            rect = Rect(r.left, r.top, r.right, r.bottom)
            if not e.CachedIsOffscreen and rect.contains(x, y):
                under.append((rect.width * rect.height, n, e))
        best, pressed = None, []
        for _, _, e in sorted(under):
            if (best is None or _kind(e) in PUSHED) and _shown_by(e, (x, y)) in (root_hwnd, 0):
                best = best or _probe(e)
                if _kind(e) in PUSHED:
                    pressed = _says(e)
                    break
        return None if best is None else {**best, "pressed": pressed}
    except Exception:
        return None


def _says(element) -> list[str]:
    return [element.CurrentName or "", *texts_in(element)]


def focused_info() -> dict | None:
    """Name, control type, pid and IsPassword of the element with keyboard focus, and of a button or the like what the
    texts in it say; None if unknown."""
    try:
        e = _iuia().GetFocusedElement()
        found = _probe(e)
        if found and found["type"].lower() in PUSHED | {"checkbox", "radiobutton"}:  # a document may hold thousands
            found["texts"] = texts_in(e)
        return found
    except Exception:
        return None


def info_at_point(x: int, y: int) -> dict | None:
    """The UIA element under a screen point; None if unknown (e.g. canvas apps). "pressed" as for
    element_in_window_at: the element itself or one of the few around it."""
    try:
        from ctypes.wintypes import POINT
        iuia = _iuia()
        e = iuia.ElementFromPoint(POINT(x, y))
        if (found := _probe(e)) is None:
            return None
        around, found["pressed"] = found, []
        for _ in range(6):
            if around["type"].lower() in PUSHED:
                found["pressed"] = _says(e)
                break
            e = iuia.ControlViewWalker.GetParentElement(e)
            if (around := _probe(e)) is None:
                break
        return found
    except Exception:
        return None
