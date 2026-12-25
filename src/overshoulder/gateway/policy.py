"""Hard denies and approval rules. Generic: nothing here knows about a particular application.

Hard denies fail closed: when a check cannot be performed (access denied, API error), the answer is
"deny", never "probably fine".
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import re
from collections.abc import Callable
from enum import Enum
from typing import Protocol

from overshoulder.gateway.errors import ApprovalDenied, Denied

kernel32 = ctypes.windll.kernel32
user32 = ctypes.windll.user32
advapi32 = ctypes.windll.advapi32

DESKTOP_READOBJECTS = 0x0001
UOI_NAME = 2
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION = 20
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

user32.OpenInputDesktop.restype = wt.HANDLE
user32.OpenInputDesktop.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
user32.CloseDesktop.argtypes = [wt.HANDLE]
user32.GetUserObjectInformationW.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD,
                                             ctypes.POINTER(wt.DWORD)]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.GetCurrentProcess.restype = wt.HANDLE
kernel32.CloseHandle.argtypes = [wt.HANDLE]
advapi32.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
advapi32.GetTokenInformation.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD,
                                         ctypes.POINTER(wt.DWORD)]


def input_desktop_name() -> str | None:
    """Name of the desktop receiving input ("Default" normally; "Winlogon" for UAC / lock)."""
    h = user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
    if not h:
        return None  # cannot open it: the secure desktop is up
    try:
        buf = ctypes.create_unicode_buffer(256)
        needed = wt.DWORD()
        if not user32.GetUserObjectInformationW(h, UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
            return None
        return buf.value
    finally:
        user32.CloseDesktop(h)


def require_default_desktop(name_fn: Callable[[], str | None] = input_desktop_name) -> None:
    name = name_fn()
    if name != "Default":
        raise Denied(f"input desktop is {name or 'secure/unavailable'}; agents never act on it")


def _token_elevated(process_handle) -> bool | None:
    tok = wt.HANDLE()
    if not advapi32.OpenProcessToken(process_handle, TOKEN_QUERY, ctypes.byref(tok)):
        return None
    try:
        val, size = wt.DWORD(), wt.DWORD()
        if not advapi32.GetTokenInformation(tok, TOKEN_ELEVATION, ctypes.byref(val), ctypes.sizeof(val),
                                            ctypes.byref(size)):
            return None
        return bool(val.value)
    finally:
        kernel32.CloseHandle(tok)


def process_elevated(pid: int) -> bool | None:
    """True/False, or None when the process cannot be inspected."""
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        return _token_elevated(h)
    finally:
        kernel32.CloseHandle(h)


def self_elevated() -> bool:
    return bool(_token_elevated(kernel32.GetCurrentProcess()))


def require_not_elevated(pid: int, check: Callable[[int], bool | None] = process_elevated) -> None:
    state = check(pid)
    if state is None:
        raise Denied(f"cannot inspect process {pid}; treating it as elevated")
    if state:
        raise Denied(f"process {pid} runs elevated; agents never drive elevated windows")


# Actions that write text or read a field's value are refused on password fields.
TEXT_ACTIONS = frozenset({"type", "set_value", "read_value"})


def require_not_password(action: str, is_password: bool | None) -> None:
    """is_password None means it could not be determined, which counts as a password field."""
    if action in TEXT_ACTIONS and is_password is not False:
        raise Denied("target is a password field (or could not be checked); agents never type into "
                     "or read it")


_CONSEQUENTIAL = re.compile(
    r"\b(send|delete|remove|erase|discard|purchase|buy|pay|checkout|order|place order|install|uninstall|"
    r"format|submit|publish|post|transfer|wipe|reset|sign out|log out|empty trash|overwrite|replace all|save|"
    r"without saving|replace)\b",
    re.IGNORECASE)
# Those of them that nobody can take back. A question about one is for the PC, where the person sees what it is about.
_FINAL = re.compile(
    r"\b(send|delete|remove|erase|discard|purchase|buy|pay|checkout|order|format|submit|publish|post|transfer|wipe|"
    r"reset|empty trash|overwrite|replace all|without saving|replace)\b",
    re.IGNORECASE)
MAY_SUBMIT = "may submit a form"  # what Enter in a text field does is a guess, and often a line break
# What a dialog says it will do, in the forms no button is named with. A participle counts after "be" and the like
# only: "will be deleted" is a question, "3 files were deleted" and "Your message has been sent" are news. So is "Your
# report is published", where "the files are deleted" may well be about what comes next.
_ANNOUNCED = re.compile(
    r"\b(?:deletes|deleting|deletion|removes|removing|removal|erases|erasing|overwrites|overwriting|replaces|"
    r"replacing|uninstalls|uninstalling|formatting|wiping|lose|permanently|irreversible|unsaved|"
    r"(?:to|empty|empties) the (?:recycle bin|trash|bin)|(?:not|\w+n['\u2019]t) be saved|"
    r"(?:cannot|can['\u2019]t) be (?:undone|recovered)|"
    r"(?:be|being|gets?|are|is)\s+(?:[\w'\u2019-]+,?\s+){0,2}(?:deleted|removed|erased|discarded|overwritten|"
    r"uninstalled|wiped|formatted|charged|lost)|"
    r"(?:be|gets?)\s+(?:[\w'\u2019-]+,?\s+){0,2}(?:replaced|sent|submitted|published|posted|reset|transferred|"
    r"destroyed|cleared|cancell?ed|billed|installed|purchased|bought|paid))\b",
    re.IGNORECASE)
# A path or a web address. Past a space a path goes on only in a word that holds the same separator, so that the
# sentence after it is read; and in the two common names with more spaces, "OneDrive - Name" and "Program Files (x86)".
_PATH = re.compile(r"(?:\b[a-z]:\\|\\\\)\S*(?: +(?:- +|Files +(?=\(x86\)))?[^\s\\]*\\\S*)*|"
                   r"\b[a-z]:/\S*(?: +[^\s/]*/\S*)*|\b\w+://\S*", re.IGNORECASE)
# Buttons that say yes to whatever their dialog asks; what they confirm is in the dialog's text.
_AFFIRMATIVE = re.compile(
    r"^\W*(?:(?:ok|okay|yes|confirm|continue|proceed)\b.*|(?:leave|quit|exit|reload|restart)(?: (?:now|page|site))?|"
    r"allow|accept|agree|i agree|apply|finish|run|go|do it)\W*$|\b(?:anyway|recycle bin|trash|to (?:the )?bin)\W*$",
    re.IGNORECASE | re.DOTALL)
_VK_CTRL, _VK_SHIFT, _VK_ALT, _VK_WIN, _VK_RWIN = 0x11, 0x10, 0x12, 0x5B, 0x5C
_VK_TAB, _VK_ESC, _VK_DEL, _VK_ENTER, _VK_F4 = 0x09, 0x1B, 0x2E, 0x0D, 0x73
_VK_D, _VK_M, _VK_Q, _VK_S, _VK_W, _VK_SPACE = 0x44, 0x4D, 0x51, 0x53, 0x57, 0x20
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")  # all but tab and the line breaks

# Combos that act on the shell rather than the focused window, so they would leave the scope.
_SCOPE_ESCAPES = [
    frozenset({_VK_ALT, _VK_TAB}), frozenset({_VK_ALT, _VK_ESC}), frozenset({_VK_CTRL, _VK_ESC}),
    frozenset({_VK_CTRL, _VK_SHIFT, _VK_ESC}), frozenset({_VK_CTRL, _VK_ALT, _VK_DEL}),
]
_CONSEQUENTIAL_KEYS = [
    # save (over a file), close a tab or window, quit the app
    frozenset({_VK_CTRL, _VK_S}), frozenset({_VK_CTRL, _VK_W}), frozenset({_VK_CTRL, _VK_SHIFT, _VK_W}),
    frozenset({_VK_CTRL, _VK_Q}),
]
_VK_INSERT, _VK_C, _VK_V, _VK_X = 0x2D, 0x43, 0x56, 0x58
# Clipboard combos: in a password field they paste text in or copy it out.
_CLIPBOARD_KEYS = [frozenset({_VK_CTRL, _VK_V}), frozenset({_VK_SHIFT, _VK_INSERT}), frozenset({_VK_CTRL, _VK_C}),
                   frozenset({_VK_CTRL, _VK_X}), frozenset({_VK_CTRL, _VK_INSERT}), frozenset({_VK_SHIFT, _VK_DEL})]
_PASTE_KEYS = [frozenset({_VK_CTRL, _VK_V}), frozenset({_VK_SHIFT, _VK_INSERT})]
_CLICK_ACTIONS = frozenset({"click", "invoke", "double_click", "right_click", "toggle", "select"})
# Actions that land on whatever is at a point.
POINTED_ACTIONS = frozenset({"click", "double_click", "right_click", "drag"})
PRESSES = _CLICK_ACTIONS | POINTED_ACTIONS
# Drop targets that throw away what is dropped on them, on top of the consequential names above. A bare
# "bin" is left out: build folders are called that.
_DISCARD_DROP = re.compile(r"\b(recycle bin|trash|wastebasket|deleted items)\b", re.IGNORECASE)
TEXT_FIELDS = frozenset({"edit", "combobox", "spinner"})
# Controls that Space presses while they have the focus, and Enter too. In a dialog Enter presses only the first
# ones; with the focus on another control it presses the default button.
_PUSHED = frozenset({"button", "splitbutton", "hyperlink", "menuitem"})
PRESSABLE = _PUSHED | {"checkbox", "radiobutton", "tabitem", "listitem", "treeitem"}
# Controls whose own name says what a press on them does, and so do the texts in them.
LABELLED = _PUSHED | {"checkbox", "radiobutton"}
# Controls that take a click on them themselves, unless a button lies on them. Any other element is only a place.
TAKES_CLICKS = LABELLED | TEXT_FIELDS
_MODIFIERS = frozenset({_VK_CTRL, _VK_SHIFT, _VK_ALT, _VK_WIN, _VK_RWIN})


def _combo_list(combo: str) -> list[int]:
    from overshoulder.driver.input import vk_for
    return [vk_for(p) for p in combo.split("+") if p.strip()]


def combo_keys(combo: str) -> frozenset[int]:
    return frozenset(_combo_list(combo))


def holds_alt(combo: str) -> bool:
    return _VK_ALT in combo_keys(combo)


def require_hotkey_allowed(combo: str) -> None:
    keys = combo_keys(combo)
    if keys & {_VK_WIN, _VK_RWIN}:
        raise Denied(f"hotkey {combo!r} uses the Windows key, which acts outside any scope")
    if any(esc <= keys for esc in _SCOPE_ESCAPES):  # alt+shift+tab and ctrl+alt+tab switch windows too
        raise Denied(f"hotkey {combo!r} switches or leaves the active window")
    # Each would be pressed in turn, the same key named twice too, and only one of them is judged.
    if sum(vk not in _MODIFIERS for vk in _combo_list(combo)) > 1:
        raise Denied(f"hotkey {combo!r} holds more than one key besides Ctrl, Shift and Alt; send one after the other")


def _printable_vk(vk: int) -> bool:
    return vk == 0x20 or 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A or 0x60 <= vk <= 0x6F \
        or 0xBA <= vk <= 0xC0 or 0xDB <= vk <= 0xDF or vk == 0xE2


def moves_text(keys: frozenset[int]) -> bool:
    """Whether a combo puts text into the focused field or copies it out: a clipboard combo, or a key that
    types a character (alone, with Shift, with AltGr as Ctrl+Alt, or a number-pad digit with Alt)."""
    if keys in _CLIPBOARD_KEYS:
        return True
    mods = keys & {_VK_CTRL, _VK_SHIFT, _VK_ALT}
    rest = keys - mods - {_VK_WIN, _VK_RWIN}
    if len(rest) != 1 or not _printable_vk(next(iter(rest))):
        return False
    vk = next(iter(rest))
    if _VK_CTRL in mods and _VK_ALT not in mods:
        return False  # Ctrl+letter is a shortcut
    if _VK_ALT in mods and _VK_CTRL not in mods:
        return 0x60 <= vk <= 0x69  # Alt+letter opens a menu; Alt+number-pad digit enters a character
    return True


def require_hotkey_not_into_password(combo: str, is_password: bool | None) -> None:
    """is_password None (could not be checked) counts as a password field, as for typing."""
    if is_password is not False and moves_text(combo_keys(combo)):
        raise Denied(f"hotkey {combo!r} would put text into or copy it out of a password field (or one that "
                     "could not be checked); agents never do that")


def require_plain_text(action: str, params: dict) -> None:
    """A tab inside typed text moves focus mid-string, possibly into a password field the type check never
    saw, so it has to be its own hotkey. The other control characters are keys too: Ctrl+V, Esc, Backspace."""
    text = str(params.get("text", "")) if action == "type" else ""
    if "\t" in text:
        raise Denied("text to type may not hold a tab; type each field on its own, with hotkey('tab') between")
    if _CONTROL.search(text):
        raise Denied("text to type may not hold control characters; press such a key with hotkey")


_VK_APPS, _VK_F10 = 0x5D, 0x79


def opens_context_menu(combo: str) -> bool:
    """Shift+F10 or the menu key: the keyboard's right click."""
    keys = combo_keys(combo)
    return keys in (frozenset({_VK_SHIFT, _VK_F10}), frozenset({_VK_APPS}), frozenset({_VK_SHIFT, _VK_APPS}))


def deletes_in_mail_or_folders(combo: str) -> bool:
    """Ctrl+D, which deletes in Explorer and in Outlook, and mostly sets a bookmark elsewhere."""
    return combo_keys(combo) == {_VK_CTRL, _VK_D}


def is_affirmative(name: str) -> bool:
    return bool(name) and bool(_AFFIRMATIVE.search(name.replace("&", "")))


def decides(name: str) -> bool:
    """Whether a button of this name does something that can't be taken back, or says yes to what is asked."""
    return is_affirmative(name) or bool(_FINAL.search(name.replace("&", "")))


def dialog_reason(action: str, button: str, dialog_text: str | None) -> str | None:
    """Why pressing a dialog's OK or Yes needs approval: the dialog's own text names something
    consequential ("Delete 3 files?", "Replace the existing file?"). dialog_text None means the window
    is a dialog whose text could not be read, which is asked about too."""
    if action not in _CLICK_ACTIONS | {"drag"} or not is_affirmative(button):  # a drag may end where it starts
        return None
    return _dialog_says(f"{action} on {button!r}", dialog_text)


def _dialog_says(doing: str, dialog_text: str | None) -> str | None:
    if dialog_text is None:
        return f"{doing} in a dialog whose text could not be read"
    said = _PATH.sub(" ", dialog_text)  # a folder may be called anything
    if _CONSEQUENTIAL.search(said) or _ANNOUNCED.search(said):
        shown = " ".join(dialog_text.split())
        return f"{doing} in a dialog that says {shown[:200]!r}"
    return None


def _is_enter(keys: frozenset[int]) -> bool:
    """Whether a combo gives the control with the focus Enter's character, which Windows makes of Ctrl+M too."""
    return _VK_ENTER in keys or keys - {_VK_SHIFT} == {_VK_CTRL, _VK_M}


def _characters(action: str, params: dict) -> set[str]:
    """What the keys of an action send to the control that has the focus, in capitals: "\\r" for Enter, "?" for a
    key whose character depends on the keyboard. Nothing for a shortcut such as Ctrl+B."""
    if action == "type":
        return set(str(params.get("text", "")).replace("\n", "\r").upper())
    keys = combo_keys(str(params.get("combo", "")))
    ctrl, alt = _VK_CTRL in keys, _VK_ALT in keys
    out = {"\r"} if _is_enter(keys) else set()
    for vk in keys - _MODIFIERS:
        if vk == _VK_SPACE:
            out |= set() if alt else {" "}  # Alt+Space opens the window's menu
        elif _printable_vk(vk) and (alt or not ctrl):
            digit = vk - 0x30 if 0x60 <= vk <= 0x69 else vk  # one of the number pad
            out.add(chr(digit) if digit <= 0x5A else "?")
    return out


Buttons = list[tuple[str, str | None]]  # each one's name, and the characters that press it, None if not known


class Takes(Enum):
    """What the control that gets characters does with them."""
    NOTHING = 0  # it writes none, like a button, so that they can press others
    UNSEEN = 1  # the window doesn't say which of its controls has the focus
    MAYBE = 2  # one of the app's own kind, which may be an editor
    LETTERS = 3  # it writes them, but Enter is for the window
    ALL = 4  # it writes Enter too


def keys_reason(action: str, params: dict, names: list[str], kind: str, menu: Callable[[], Buttons | None],
                window: Callable[[set[str]], tuple[str | None, Buttons]],
                takes: Callable[[], Takes] = lambda: Takes.NOTHING) -> str | None:
    """Why keys need approval: for what they press, judged as a click on it is. Enter and Space press the control that
    has the focus (its names and control type), Enter the default button, and a letter the button it is marked on,
    though in a text field only with Alt. window(characters) gives the text of the dialog that gets them, as for
    dialog_reason, and the buttons they can press there; the text is None if that can't be read. While a menu is open
    its items get the keys instead: menu() gives them, None if they can't be read.

    Typed text goes on after a key in it that has pressed something, to whatever that opens. So where the control with
    the focus doesn't write it, or isn't known, it is refused rather than asked about."""
    chars, kind = _characters(action, params), kind.lower()
    if not chars:
        return None
    typing = action == "type"
    doing = "typing" if typing else f"hotkey {params.get('combo')}"
    items, own, writes = menu(), set(), Takes.NOTHING
    if items is None:
        return f"{doing} while a menu is open whose items could not be read"
    if not items:
        if kind in LABELLED or not typing and kind in PRESSABLE | {"text"}:  # a text that has the focus is a link
            own = chars & set("\r " if kind in _PUSHED | {"text"} else " ")
        if typing:
            chars = chars - {" "}  # it is sent as a character, not as the Space key, and is marked on no button
        else:
            chars = chars - own
        if chars and (typing or not holds_alt(str(params.get("combo", "")))):
            writes = takes()
            if kind in TEXT_FIELDS | {"document"} and writes is not Takes.ALL:
                writes = Takes.LETTERS
        chars = chars & {Takes.LETTERS: {"\r"}, Takes.ALL: set()}.get(writes, chars)
    if not chars and not own:
        return None
    text, buttons = ("", items) if items else window(chars)
    if chars and text is None:
        if typing and writes is Takes.UNSEEN:
            raise Denied(f"{_UNSEEN}, and its buttons could not be read, so give the ref of the field the text is for")
        return f"{doing} in a window or dialog that could not be read"

    def worry(button: str) -> str | None:
        what = f"{doing}, which can press {button!r}"
        if _CONSEQUENTIAL.search(button):
            return what
        return _dialog_says(f"{what},", text) if is_affirmative(button) else None

    # Each button that is or may be pressed, which of the characters do it, and whether that is certain.
    hits = [(name, own, True) for name in names]
    hits += [(button, chars if keys is None else chars & set(keys), keys is not None) for button, keys in buttons]
    asked = next(((button, why) for button, by, _ in hits if by and (why := worry(button))), None)
    if typing and writes is Takes.UNSEEN and asked:
        raise Denied(f"{_UNSEEN}, and typing that could press {asked[0]!r}, so give the ref of the field the text is "
                     "for")
    if typing and writes is Takes.NOTHING:
        more_follows = _characters(action, {"text": str(params.get("text", "")).replace("\r\n", "\n")[:-1]})
        first = next((button for button, by, sure in hits if by & more_follows and (sure or worry(button))), None)
        if first is not None:
            raise Denied(f"typing that here can press {first!r}, and the rest of the text would go to whatever that "
                         "opens. Send such keys one at a time, press it by its ref, or give the ref of the field the "
                         "text is for")
    return asked[1] if asked else None


_UNSEEN = "this window doesn't say which of its controls has the focus while it is in the background"


def approval_reason(action: str, target_name: str = "", params: dict | None = None,
                    focused_type: str = "") -> str | None:
    """Why this action needs a one-shot approval, or None. Generic signals only.

    target_name is one of the names of what a press hits (Gateway._press_reason). For a drag that is what lies where
    it ends.
    """
    params = params or {}
    if action in _CLICK_ACTIONS and target_name and _CONSEQUENTIAL.search(target_name):
        return f"{action} on {target_name!r}"
    if action == "drag" and target_name and (_CONSEQUENTIAL.search(target_name)
                                             or _DISCARD_DROP.search(target_name)):
        return f"drop onto {target_name!r}"
    if action == "hotkey":
        combo = str(params.get("combo", ""))
        keys = combo_keys(combo)
        # Delete and F4 do that whatever else is held down with them.
        if _VK_DEL in keys:
            return f"hotkey {combo}, which may delete something"
        if keys == {_VK_CTRL, _VK_ENTER}:
            return f"hotkey {combo}, which may send something"
        if keys in _CONSEQUENTIAL_KEYS or _VK_F4 in keys and keys & {_VK_ALT, _VK_CTRL}:
            return f"hotkey {combo}"
        if _is_enter(keys) and focused_type.lower() in TEXT_FIELDS:
            return f"Enter in a text field {MAY_SUBMIT}"
        if keys in _PASTE_KEYS and focused_type.lower() in TEXT_FIELDS:
            return "a paste into a text field may hold a line break and submit a form"
    if action == "type" and re.search(r"[\r\n]", str(params.get("text", ""))) and focused_type.lower() in TEXT_FIELDS:
        return f"Enter in a text field {MAY_SUBMIT}"
    return None


def cannot_be_undone(request: dict) -> bool:
    """Whether a question is about an action that says it sends, deletes, pays or the like."""
    reason = str(request.get("reason", "")).replace(MAY_SUBMIT, "").replace("and submit a form", "")
    return request.get("kind") == "action" and bool(_FINAL.search(reason) or _ANNOUNCED.search(reason))


class Approver(Protocol):
    def approve(self, request: dict) -> bool: ...


class DenyAll:
    """Default approver: nothing consequential happens until a real approver is configured."""

    def approve(self, request: dict) -> bool:
        return False


class CallbackApprover:
    def __init__(self, fn: Callable[[dict], bool]):
        self.fn = fn

    def approve(self, request: dict) -> bool:
        return bool(self.fn(request))


def require_approval(approver: Approver, request: dict) -> None:
    if not approver.approve(request):
        by = request.get("answered_by")
        only_here = " (asked at the PC only, since it can't be undone)" if request.get("only_here") else ""
        why = "" if "answered_by" not in request else f"denied on {by}: " if by else f"no answer in time{only_here}: "
        raise ApprovalDenied(f"not approved: {why}{request.get('reason')}", by)
