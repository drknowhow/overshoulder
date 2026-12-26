"""The gateway: every agent request passes through here, and nowhere else.

Each action runs observe -> bind -> act once -> verify:
  1. authenticate the client and check its lease (active, unexpired, not revoked, not paused);
  2. check the scope is still alive and the input desktop is the normal one;
  3. re-resolve the target and refuse if it moved or vanished (bind);
  4. apply hard denies (elevated process, password field) and the approval rule;
  5. for keyboard actions, require the foreground window to be in scope;
  6. perform the action exactly once, then run its verifier;
  7. append the outcome to the action log, success or refusal.
"""

from __future__ import annotations

import json
import os
import re
import string
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from overshoulder import learn
from overshoulder import scope as sc
from overshoulder.driver import background as bg
from overshoulder.driver import desktops, uia
from overshoulder.driver import input as inp
from overshoulder.driver import windows as w
from overshoulder.driver.acts import acts
from overshoulder.driver.person import PersonWatch, wait_answering
from overshoulder.driver.unseen import WINDOWS
from overshoulder.driver.windows import Rect
from overshoulder.gateway import policy
from overshoulder.gateway.clients import ClientRegistry, default_home
from overshoulder.gateway.errors import (
    AppBusy,
    ApprovalDenied,
    ApprovalRequired,
    Denied,
    GatewayError,
    LeaseRevoked,
    LookFirst,
    MarkRefused,
    NeedsRealInput,
    NoAnswer,
    NotYourTurn,
    OtherDesktop,
    Paused,
    PersonActive,
    TakenOver,
    TargetChanged,
    TargetStale,
    TypingMismatch,
    Unauthorized,
    VerifyFailed,
)
from overshoulder.gateway.lease import DEFAULT_TTL_S, HUMAN_PAUSE, PANIC_SUFFIX, STOPPED, LeaseManager, Request
from overshoulder.gateway.lent import LENT_FILE, Lent
from overshoulder.gateway.limits import PROCESS_NAMES, LeaseLimits, Limits, NarrowedScope
from overshoulder.gateway.log import ActionLog
from overshoulder.gateway.marks import Mark, Marks, deciding
from overshoulder.gateway.onscreen import (
    STOPPED_S,
    TAKEN_FILE,
    Taken,
    View,
    both_windows,
    by_window,
    doing,
    in_the_way,
    same_scope,
    state_of,
    views,
)
from overshoulder.gateway.presence import LEFT_S, Presence
from overshoulder.painter import Painter
from overshoulder.profiles import ProfileStore

PANIC_FILE = "panic.json"  # beside the client file; Gateway.write_panic and _kept_panic know what is in it
KEYBOARD_ACTIONS = frozenset({"type", "hotkey"})
# How long an approval stays good once given; a step that runs later asks again.
APPROVAL_TTL_S = 30.0
WAITED_S = 0.2  # a press that waited longer than this for the person is judged again
MAIL_PROGRAMS = frozenset({"outlook.exe", "olk.exe"})
SURFACES = frozenset({"window", "pane", "group", "custom", "image"})  # the app may have drawn anything on them
# Half the size of the box an approval picture outlines around a bare point.
POINT_BOX = 40
MOUSE_ACTIONS = frozenset({"click", "double_click", "right_click", "drag"})
STILL_S = 10.0  # added to the wait for the person in an agent's window: one who sits still there has left after LEFT_S
# What shows an agent how its last step went.
LOOKS = frozenset({"observe", "find", "read_value", "screenshot", "watch"})
ENDINGS = frozenset({"unmark", "record_stop"})  # what an agent may end wherever its window is by now
SAME_PLACE = 12  # pixels: a step this near to another one is meant for the same thing
STEPS_KEPT = 100


@dataclass(frozen=True)
class Target:
    """What an action is aimed at: a UI element (rect + identity) or a bare point."""
    kind: str  # "element" | "point" | "text" (an OCR t-ref) | "vision" (a v-ref)
    rect: Rect | None = None
    x: int | None = None
    y: int | None = None
    name: str = ""
    control_type: str = ""
    automation_id: str = ""
    is_password: bool = False
    pid: int | None = None
    hwnd: int | None = None  # top-level window holding the element
    control: int = field(default=0, compare=False)  # the window that the element is itself, if it is one
    ref: str = ""  # opaque id the driver can resolve again
    unconfirmed: bool = False  # a vision box nothing on screen agrees with: an action on it asks
    revalidate: Callable[[], Target] | None = field(default=None, compare=False, repr=False)
    # Whether an element is shown in a window of its own, such as an open list, where a click on it reaches nothing
    # that lies under it in hwnd.
    own_window: Callable[[], bool] | None = field(default=None, compare=False, repr=False)
    # What the texts inside an element say: a button may have no name, or only that of the object it stands for.
    texts: Callable[[], list[str]] | None = field(default=None, compare=False, repr=False)

    def point(self) -> tuple[int, int]:
        if self.kind == "point":
            return int(self.x), int(self.y)
        return self.rect.center()

    def describe(self) -> dict:
        d = {"kind": self.kind, "name": self.name, "control_type": self.control_type,
             "automation_id": self.automation_id, "ref": self.ref}
        if self.rect:
            d["rect"] = [self.rect.left, self.rect.top, self.rect.right, self.rect.bottom]
        if self.kind == "point":
            d["x"], d["y"] = self.x, self.y
        return d


@dataclass
class _Step:
    """A step that an agent has done without the person's mouse and keyboard, and whether it has looked at the window
    since: only then may it ask for theirs to do it once more."""
    action: str
    places: list[tuple[int, int]]
    on: tuple  # what it is for where no place says that: the control with the focus, or one that isn't shown
    combo: str
    looked: bool = False

    @classmethod
    def of(cls, action: str, targets, params: dict, focus: dict | None = None) -> _Step:
        targets = [t for t in targets if t is not None]
        shown = [t for t in targets if t.kind == "point" or t.rect is not None and not t.rect.empty]
        on = [(t.hwnd, t.control_type, t.name, t.automation_id) for t in targets if t not in shown]
        if not targets and focus:
            on.append((focus.get("hwnd"), focus.get("type"), focus.get("name")))
        return cls(action, [t.point() for t in shown], tuple(on),
                   str(params.get("combo") or "") if action == "hotkey" else "")

    def again(self, other: _Step) -> bool:
        """Whether the other one is this step once more. What is typed may differ, for part of it may have arrived."""
        near = len(self.places) == len(other.places) and all(
            abs(a - b) <= SAME_PLACE for p, q in zip(self.places, other.places, strict=True)
            for a, b in zip(p, q, strict=True))
        return near and (self.action, self.on, self.combo) == (other.action, other.on, other.combo)


def _hit_test(scope, x: int, y: int) -> int:
    """The top-level window under (x, y) must be in scope; returns it."""
    h = w.window_at(x, y)
    if not h or not scope.owns_window(h):
        raise sc.OutOfScope(f"the window under ({x}, {y}) is {h:#x}, which is not in scope")
    return h


def _scope_focus(scope) -> dict | None:
    """What has keyboard focus inside the scope's own window, background or not.

    "password" is True/False when known. When the focused window is not a Win32 edit (Chromium, XAML),
    the focused field cannot be read from outside; then it is False only if the scope has no password
    field at all, else None (unknown, which the password rule treats as a password field).
    """
    binding = getattr(scope, "binding", None)
    if binding is None:  # screen scope: the system focus is the scope's focus
        info = uia.focused_info()
        return info and {**info, "hwnd": bg.input_window(w.foreground())}
    hwnd = bg.input_window(binding.hwnd)
    info = dict(uia.info_for_handle(hwnd) or {"name": "", "type": "", "pid": w.pid_of(hwnd)})
    info["hwnd"] = hwnd
    if bg.is_edit_class(hwnd):
        info["password"] = bool(info.get("password")) or bg.is_password_edit(hwnd)
    else:
        info["password"] = uia.any_password(binding.hwnd)
    return info


def _with_focus(hwnd: int) -> int:
    """The control that has the focus in a top-level window, or the window itself if it draws its controls. For a
    control, the window that gets its letters."""
    return (bg.focus_of(hwnd) or hwnd) if bg.root_of(hwnd) == hwnd else bg.letters_to(hwnd)


def _takes(hwnd: int, at: tuple[int, int] | None = None) -> policy.Takes:
    """What the control that has the focus in a window, or the one at a point of it, does with the letters it gets. A
    window that draws its controls itself wants every key, which says nothing about the one that has the focus."""
    hwnd = _with_focus(hwnd) if at is None else bg.deepest_child_at(hwnd, *at)
    if bg.root_of(hwnd) == hwnd or _is_dialog(hwnd):
        return policy.Takes.NOTHING
    code, style = bg.dialog_code(hwnd), w.user32.GetWindowLongW(hwnd, bg.GWL_STYLE)
    if code & bg.DLGC_WANTALLKEYS and not (bg.is_edit_class(hwnd) and not style & bg.ES_WANTRETURN):
        return policy.Takes.ALL
    wants = bg.DLGC_WANTCHARS | bg.DLGC_WANTALLKEYS | bg.DLGC_HASSETSEL
    return policy.Takes.LETTERS if code & wants else policy.Takes.NOTHING


def _draws_controls(hwnd: int) -> bool:
    """Whether the window that gets the keys is one in which the app draws its controls. In the background they don't
    say which one has the focus. An editor of its own kind says that it is one."""
    hwnd = _with_focus(hwnd)
    if w.class_name(hwnd) == "Chrome_RenderWidgetHostHWND":
        return True
    kind = (uia.info_for_handle(hwnd) or {}).get("type", "").lower()
    return kind in ("", "window", "pane") and not bg.dialog_code(hwnd) & bg.DLGC_HASSETSEL


def _element_in_scope_at(scope, x: int, y: int) -> dict | None:
    binding = getattr(scope, "binding", None)
    if binding is None:
        return uia.info_at_point(x, y)
    return uia.element_in_window_at(binding.hwnd, x, y)


STANDARD_DIALOG = "#32770"


def _is_dialog(hwnd: int) -> bool:
    """A standard dialog, or a window that another one owns, which is how most toolkits make theirs."""
    return bool(hwnd) and (w.class_name(hwnd) == STANDARD_DIALOG or bool(w.shown_owner(hwnd)))


def _inside(hwnd: int, *kinds: str) -> list[tuple[str, Any]]:
    """The control type and the element of everything UI Automation shows in a dialog or menu, or of these kinds."""
    found = [((e.info.control_type or "").lower(), e.info) for e in uia.walk(uia.ElementCache(), hwnd, 1000)[1:]]
    return [f for f in found if f[0] in kinds] if kinds else found


def _dialog_text(hwnd: int) -> str | None:
    """The text a dialog shows, "" when hwnd is not one, or None when it can't be read. The static controls of a
    standard dialog hold it; a task dialog and those of other toolkits draw it, which UI Automation reads."""
    if not _is_dialog(hwnd):
        return ""
    said, kinds = [w.title(h) for h in w._enum_children(hwnd) if w.class_name(h) == "Static"], set()
    if not any(s.strip() for s in said):
        try:
            inside = [(kind, info.name or "") for kind, info in _inside(hwnd)]
        except Exception:
            return None
        kinds = {kind for kind, _ in inside}
        said = [name for kind, name in inside if kind == "text"] or [
            name for kind, name in inside if kind not in ("button", "titlebar", "menubar", "menuitem")]
    said += [re.sub(r"<[^>]*>", "", bg.text_in(h)) for h in w._enum_children(hwnd) if _is_shown_text(h)]
    if not any(s.strip() for s in said):
        return "" if "menuitem" in kinds and not kinds & {"titlebar", "button"} else None  # a browser's open menu
    return " ".join(s for s in (w.title(hwnd), *said) if s.strip())


def _is_shown_text(hwnd: int) -> bool:
    """A control other than a static one in which a dialog says something: a field that can't be written in, or a text
    with links."""
    cls, style = w.class_name(hwnd).lower(), w.user32.GetWindowLongW(hwnd, bg.GWL_STYLE)
    field = bg.is_edit_class(hwnd) or cls.startswith(("windowsforms10.edit.", "windowsforms10.richedit"))
    return bool(w.user32.IsWindowVisible(hwnd)) and (
        cls == "syslink" or field and style & (bg.ES_READONLY | bg.ES_PASSWORD) == bg.ES_READONLY)


IDOK = 1
BS_OWNERDRAW = 0xB
BS_DEFAULTS = (0x1, 0xD, 0xF)  # the default button: a plain one, a split one, a command link


def _buttons(hwnd: int) -> policy.Buttons:
    """The classic buttons that keys can press in a window. One marks its letter with an & in its name, and by its
    style that it is the default one; a button that is drawn by the app, as in .NET, doesn't say so, and may be, and so
    may the one with the number of an OK, which Enter presses in a dialog where none is marked."""
    dialog, out = _is_dialog(hwnd), []
    for h in w._enum_children(hwnd):
        style = w.user32.GetWindowLongW(h, bg.GWL_STYLE) & bg.BS_TYPE
        if not bg.is_button_class(h) or style == bg.BS_GROUPBOX \
                or not (w.user32.IsWindowVisible(h) and w.user32.IsWindowEnabled(h)):
            continue
        title = w.title(h).replace("&&", "\0")
        enter = style in BS_DEFAULTS or style == BS_OWNERDRAW or dialog and w.user32.GetDlgCtrlID(h) == IDOK
        out.append((title.replace("&", "").replace("\0", "&"),
                    _keys_of(title.partition("&")[2][:1], "\r" if enter else "")))
    return out


def _keys_on(b: uia.Shown, dialog: bool, alt: bool, unseen: bool, kind: str) -> str | None:
    """The characters that press a button that UI Automation shows. alt: they are sent with Alt. unseen: nothing says
    which control has the focus; else kind is its type. Which button is the default one only WPF tells, and in other
    toolkits' main windows Enter goes to one from a check box or radio button only."""
    button, pushed = b.kind in ("button", "splitbutton"), b.kind in uia.PUSHED
    if dialog and pushed and not (b.key or b.wpf):
        return None  # nothing says which letter it takes
    default = b.default if b.default is not None else button and (
        b.wpf or dialog or unseen or kind in ("checkbox", "radiobutton"))
    may_have_it = unseen and b.focus
    others = ("\r" if default or may_have_it and pushed else "") + (" " if may_have_it else "")
    return _keys_of(b.key if dialog or alt or b.wpf and not b.alt else "", others)


def _menu_items(hwnd: int) -> policy.Buttons | None:
    """The items of the menus that are open over a window, which then get its keys; None if those of one can't be
    read. Enter chooses the one that is lit, and may choose any if none is known to be."""
    out = []
    for menu in dict.fromkeys(bg.open_menus(hwnd) + w.menus_of(hwnd)):
        inside = _inside(menu)
        items = [info for kind, info in inside if kind == "menuitem"]
        if not inside and (uia.info_for_handle(menu) or {}).get("type") == "Menu":
            items = uia.items_shown_in(menu, hwnd)
            if not items:
                return None
        lit = [bool(info.element.CurrentHasKeyboardFocus) for info in items]
        out += [_named(info, "\r " if on or not any(lit) else "") for info, on in zip(items, lit, strict=True)]
    return out


def _named(info, others: str = "\r ") -> tuple[str, str | None]:
    """What UI Automation calls a button or menu item, and the characters that press it. Chromium gives an item's
    letter as its accelerator. Without a letter any key may press it, or any letter if Enter and Space (others) go to
    another item."""
    accelerator, access = uia.keys_of(info)
    letter = access[-1:] or (accelerator if len(accelerator) == 1 else "")
    if letter:
        return info.name or "", _keys_of(letter, others)
    return info.name or "", None if others else string.ascii_uppercase + string.digits


def _keys_of(letter: str, others: str) -> str | None:
    """The characters that press a button; None if the letter it is marked with is on no key we know."""
    return letter.upper() + others if not letter or letter.isascii() and letter.isalnum() else None


# The windows inside a file dialog that show folders: the list of files, the frame around it (there before
# the list is), and the folder tree of a Browse dialog.
_FOLDER_VIEWS = frozenset({"SHELLDLL_DefView", "DUIViewWndClassName", "SHBrowseForFolder ShellNameSpace Control"})


def _is_file_dialog(hwnd: int) -> bool:
    """An Open, Save or Browse dialog: a standard dialog holding a shell folder view, which can browse any
    folder and offers shell verbs (open, delete, rename, send to) on what it shows."""
    if not hwnd or w.class_name(hwnd) != "#32770":
        return False
    return any(w.class_name(h) in _FOLDER_VIEWS for h in w._enum_children(hwnd))


def _label_at(scope, x: int, y: int) -> str:
    from overshoulder import locate  # imported late: locate imports this package's limits module
    return locate.label_at(scope, x, y)


def _picture(scope, rect: Rect) -> bytes:
    from overshoulder import locate
    return locate.picture(scope, rect)


def _foreground_checked(scope, not_elevated: Callable[[int], None]) -> int:
    fg = sc.require_foreground_in_scope(scope)
    not_elevated(w.pid_of(fg))
    return fg


def _desk_state():
    # The last action's app may have come in front; this is about the person's window, also while it is on its way back.
    theirs = bg.ForegroundGuard.end()
    return bg.cursor_pos(), theirs or w.foreground()


def _restore_desk(state) -> dict:
    """Put the person's cursor and foreground window back; says which of the two are back. A cursor of None
    is one they have moved themselves."""
    bg.ForegroundGuard.end()  # it may know only the agent's window, and would take theirs for one that jumps in front
    cursor, fg = state
    back = {"cursor": False, "foreground": False}
    if cursor is not None:
        inp.move_cursor(*cursor)
        back["cursor"] = bg.cursor_pos() == cursor
    if fg and w.is_window(fg):
        back["foreground"] = bg.set_foreground(fg)
    return back


def _bring_forward(hwnd: int) -> bool:
    bg.ForegroundGuard.end()
    top = w.root_owner(hwnd) or hwnd
    WINDOWS.show(top, lent=True)
    if w.unseen(top):  # its app is busy. The person's mouse would go through it, to what lies under it
        return False
    return bg.set_foreground(hwnd) or bg.comes_front(hwnd, 0.5)


def _hold_front(scope, hwnd: int, theirs: int) -> None:
    """For a moment after a borrow, keep the app it was for from coming in front of the person's window. That one may
    still be on its way: a busy app takes a while to notice."""
    with bg.ForegroundGuard(hwnd, scope, theirs):
        pass


def _left_open(scope, front: int) -> bool:
    """After a borrowed action: did it open a menu, or another window of the scope's app, that the
    agent's next step needs in front? Giving the foreground back would close a menu."""
    fg = w.foreground()
    top = (bg.root_of(fg) or fg) if fg else 0
    try:
        if top and top != front and scope.owns_window(top):
            return True
    except Exception:
        pass
    return bool(front) and bg.in_menu_mode(front)


@dataclass
class Checks:
    """Environment checks, injectable for tests."""
    desktop: Callable[[], None] = policy.require_default_desktop
    not_elevated: Callable[[int], None] = policy.require_not_elevated
    # Returns the in-scope foreground hwnd; raises OutOfScope / Denied otherwise.
    foreground_in_scope: Callable[[Any], int] | None = None
    # Returns the top-level hwnd under a point if it is in scope; raises OutOfScope otherwise.
    window_at_point: Callable[[Any, int, int], int] = _hit_test
    # UIA probes; None means "could not tell".
    focused_element: Callable[[], dict | None] = uia.focused_info
    element_at_point: Callable[[int, int], dict | None] = uia.info_at_point
    pid_of: Callable[[int], int] = w.pid_of
    # Background-aware probes: the scope's own focus and the scope's own element under a point.
    scope_focus: Callable[[Any], dict | None] = _scope_focus
    element_in_scope_at: Callable[[Any, int, int], dict | None] = _element_in_scope_at
    # The text on screen a click at a point lands on or beside ("" for none), read with OCR, for apps
    # whose drawn buttons UI Automation can't name.
    label_at: Callable[[Any, int, int], str] = _label_at
    # The text of the dialog a top-level window is ("" if it is not one, None if it can't be read), so its OK or
    # Yes is judged by it; and what keys can press in it: its buttons, or the items of a menu that is open.
    dialog_text: Callable[[int], str | None] = _dialog_text
    buttons: Callable[[int], policy.Buttons] = _buttons
    menu_items: Callable[[int], policy.Buttons | None] = _menu_items
    # What the control with the focus in a window, or the one at a point of it, does with letters; whether the app draws
    # its controls itself in the window that gets the keys; and the buttons that UI Automation shows in one, given the
    # window with the focus in it.
    takes: Callable[..., policy.Takes] = _takes
    draws_controls: Callable[[int], bool] = _draws_controls
    shown_buttons: Callable[[int, int], list[uia.Shown]] = uia.shown_buttons
    # The buttons in a window that no mark comes near.
    deciding: Callable[[int, Rect, bool, bool], list] = deciding
    # Whether a top-level window is a file dialog (Open, Save, Browse).
    file_dialog: Callable[[int], bool] = _is_file_dialog
    # A PNG of the scope around a rect with the rect drawn, for an approval about a vision box.
    picture: Callable[[Any, Rect], bytes] = _picture
    root_of: Callable[[int], int] = lambda h: bg.root_of(h)
    is_password_window: Callable[[int], bool] = lambda h: bg.is_password_edit(h)
    # Whether the app behind a window takes messages now, rather than being busy or hung.
    answers: Callable[[int], bool] = lambda h: bg.answers(h)
    unreadable: Callable[[int], bool] = uia.unreadable
    # Seconds since the person last touched the mouse or keyboard (our own SendInput not counted).
    person_idle_s: Callable[[], float] = inp.person_idle_s
    # Borrowing the person's input: the foreground window, bringing a window forward, the person's
    # cursor and foreground (saved, then put back), and a watch for their own input meanwhile.
    foreground: Callable[[], int] = w.foreground
    # The window the person works in, which is not always the one in front, and a watch for what they do in any
    # (Presence).
    persons_window: Callable[[], int] | None = None
    watch_acts: Callable[[Callable[[int, bool], None]], Callable[[], None] | None] = acts.watch
    bring_forward: Callable[[int], bool] = _bring_forward
    desk_state: Callable[[], Any] = _desk_state
    restore_desk: Callable[[Any], dict] = _restore_desk
    hold_front: Callable[[Any, int, int], None] = _hold_front
    person_watch: Callable[..., Any] = PersonWatch
    # Keeps a window active behind the person's own, so that it takes the keys sent to it, and ends that. Both ask
    # whether an agent needs it at the moment they act.
    own_focus: Callable[[int, Callable[[], bool]], bool] = lambda h, wanted: bg.own_focus(h, wanted)
    leave_focus: Callable[[int, Callable[[], bool]], None] = bg.leave_focus
    # Notes from now on which window gets the focus in any app, so that keys go there while the person's is in front.
    follow_focus: Callable[[], None] = bg.follow_focus
    left_open: Callable[[Any, int], bool] = _left_open
    # Opens a window that is minimized for agents only, without showing it, and minimizes it again.
    open_unseen: Callable[[int], bool] = WINDOWS.open
    close_unseen: Callable[[int], None] = WINDOWS.close
    unseen: Callable[[int], int] = w.unseen
    # Narrowing: the program names a window belongs to, a pid's program, and the window under a point.
    window_processes: Callable[[int], list[str]] = PROCESS_NAMES.of_window
    pid_process: Callable[[int], str] = PROCESS_NAMES.of_pid
    window_under: Callable[[int, int], int] = w.window_at
    # Which window of an app, its own or a dialog of it, a click at a point is for, whatever covers the app; and
    # whether a window is an open menu of another one's app.
    app_window_at: Callable[[int, int, int], int] = w.app_window_at
    is_menu_of: Callable[[int, int], bool] = w.is_menu_of
    # Whether a window is on a desktop that is not in view, whether it is a browser's or built like one, and whether its
    # app has come in front by itself from there.
    elsewhere: Callable[[int], bool] = desktops.elsewhere
    shows_pages: Callable[[int], bool] = bg.shows_pages
    jumped: Callable[[int], bool] = bg.jumped

    def __post_init__(self):
        if self.foreground_in_scope is None:
            self.foreground_in_scope = lambda scope: _foreground_checked(scope, self.not_elevated)
        if self.persons_window is None:
            self.persons_window = bg.persons_window if self.foreground is w.foreground else self.foreground


TEXT_PARAMS = ("text", "value")
# How long a borrowed window may stay in front for the agent's next step (a menu or dialog it opened)
# before the person's window is put back anyway. It goes back at once when they use the PC.
KEEP_MAX_S = 30.0
KEEP_FOR_OTHERS_S = 10.0
OPENS_S = 0.15  # an app takes a moment to open the menu or dialog that a click asked for


class Borrow:
    """One use of the person's real mouse and keyboard, opened by params["borrow"]() (Gateway._borrow).

    By the time it exists the input mode has been checked, the gateway has waited for the person as
    that mode asks, and the scope's window is in front. Inside it, call check() right before SendInput
    with nothing slow in between, and abort() between keys: abort() stops on any pause, or on the person
    touching the mouse or keyboard. Leaving it in "borrow" mode puts the person's cursor and foreground
    window back. If they used the PC meanwhile, the cursor stays where they moved it, and so does the window
    if they went to one themselves. `report` says what happened.
    """

    def __init__(self, gw: Gateway, scope, action: str, target: Target | None, lease_id: str, client: str,
                 mode: str, saved, waited_s: float, to_target: Target | None = None,
                 keys: tuple[dict, str] | None = None):
        self.gw, self.scope, self.action, self.target = gw, scope, action, target
        self.to_target, self.keys = to_target, keys
        self.lease_id, self.client, self.saved = lease_id, client, saved
        self.front = getattr(getattr(scope, "binding", None), "hwnd", 0)  # the scope window in front while borrowing
        self.report: dict = {"mode": mode, "waited_s": round(waited_s, 2)}
        self._over = threading.Event()
        self._turn = threading.Lock()  # held to say that the input begins, and to give the window back
        self._begun = False  # the agent's input may have begun: from here on only its own thread knows when it is done
        self._gave: dict | None = None  # what came of giving the window back before that
        self.watch = gw.checks.person_watch(self._hold)
        self.watch.__enter__()

    def __enter__(self) -> Borrow:
        return self

    def _hold(self) -> None:
        """A key they press. The agent stops for it, and it waits here until their own window is back to get it. While
        the agent has sent nothing, that happens right here: what it does before that can take longer than a key may
        wait. After a press they are where they want to be."""
        if self.saved is None or self.watch.pressed is not None or self._over.is_set():
            return
        mine = wait_answering(lambda: self._turn.acquire(blocking=False))
        try:
            if mine and not self._begun and not self._over.is_set():
                self._gave = self.give_back(self.watch.moved)
                self._over.set()
        finally:
            if mine:
                self._turn.release()
        if not mine or not wait_answering(self._over.is_set):
            self._over.set()  # that takes too long, so this one goes on, and so do the next

    def __exit__(self, *exc) -> bool:
        try:
            with self._turn:
                try:
                    self._end()
                finally:
                    self._over.set()
        finally:
            self.watch.__exit__(None, None, None)
        return False

    def _end(self) -> None:
        try:
            self._leave()
        finally:
            if "kept_in_front" not in self.report:
                self.gw.lent.clear()

    def _leave(self) -> None:
        opened = self.saved is not None and self._opened_something()
        acted = self.report["person_active"] = self.person_acted()
        if self.saved is None:
            return
        if acted:  # what they type is for their own window, unless they pressed on one or switched
            went = self.watch.pressed is not None or bool(self.watch.switched_at)
            if not went and self._gave is None:
                self._gave = self.give_back(self.watch.moved)
            elif not went and (not self._gave.get("foreground") or self.gw._scope_in_front(self.scope)):
                # A key had it back, but the agent was just bringing its own window forward.
                self._gave = self.give_back(moved=True)
            self.report["restored"] = self._gave or False
        elif opened:
            # A menu or dialog the agent opened: it goes when the agent's next step is done.
            self.gw._keep(self)
            self.report["kept_in_front"] = True
        else:
            self.report["restored"] = self.give_back()

    def _opened_something(self) -> bool:
        end = time.monotonic() + OPENS_S
        while not self.person_acted():
            if self.gw.checks.left_open(self.scope, self.front):
                return True
            if time.monotonic() >= end:
                break
            time.sleep(0.01)
        return False

    def give_back(self, moved: bool = False) -> dict:
        """Put the person's window back in front, and their cursor in its place unless they moved it."""
        cursor, window = self.saved
        try:
            back = self.gw.checks.restore_desk((None if moved else cursor, window))
            self.gw.checks.hold_front(self.scope, self.front, window)
            return back
        except Exception as e:  # report it; the action itself already happened
            return {"error": str(e)}

    def person_acted(self) -> bool:
        return bool(self.watch.seen) or self.gw.leases.human_paused()

    def abort(self) -> None:
        self.gw.leases.check(self.lease_id, self.client, human_ok=True)  # panic, revoke, operator pause
        if self.person_acted():
            raise PersonActive("the person started using the mouse or keyboard, so the agent stopped and left "
                               "the rest to them")
        self.gw._require_beside(self.scope)

    def check(self) -> int | None:
        """The real-input checks, right before SendInput. Returns the in-scope foreground for keys."""
        self.abort()
        fg = self.gw._allow_real_input(self.scope, self.action, self.target, self.to_target, self.keys)
        with self._turn:  # a key of theirs is seen before it takes its turn in _hold, so one of the two stops
            self.abort()
            self._begun = True
        return fg


class Turn:
    """One step at a time, whichever agent it is for: UI Automation and SendInput are not safe to drive from many
    threads at once. A step that waits for the person gives the turn to the others meanwhile. The checks that came
    before the wait are then made again."""

    def __init__(self):
        self._lock, self._mine = threading.Lock(), threading.local()

    def __enter__(self) -> None:
        self._lock.acquire()
        self._mine.held = True

    def __exit__(self, *exc) -> None:
        self._mine.held = False
        self._lock.release()

    @contextmanager
    def given(self):
        if not getattr(self._mine, "held", False):
            yield
            return
        self.__exit__()
        try:
            yield
        finally:
            self.__enter__()


class Gateway:
    def __init__(self, registry: ClientRegistry | None = None, leases: LeaseManager | None = None,
                 log: ActionLog | None = None, approver: policy.Approver | None = None,
                 checks: Checks | None = None, scope_factory: Callable[[str], Any] = sc.parse_scope,
                 allow_elevated: bool = False, protected_pids: set[int] | None = None,
                 human_wait_s: float = 30.0, settings_source: Callable[[], Any] | None = None,
                 profiles: ProfileStore | None = None, config_guard: Any = None):
        # An elevated gateway could drive elevated windows past UIPI, defeating the elevated-window deny.
        if not allow_elevated and policy.self_elevated():
            raise Denied("refusing to run elevated; start Overshoulder from a normal (non-admin) process")
        self.registry = registry or ClientRegistry()
        self.leases = leases or LeaseManager(places=lambda: getattr(self.settings_source(), "max_agents", 1),
                                             clash=in_the_way, shares=both_windows)
        self.log = log or ActionLog(default_home() / "logs" / f"actions-{time.strftime('%Y%m%d')}.jsonl")
        self.approver = approver or policy.DenyAll()
        self.checks = checks or Checks()
        self.scope_factory = scope_factory
        # Overshoulder's own windows (approval prompts, watchdog) are never drivable, in any scope,
        # so an agent cannot approve its own request.
        self.protected_pids = {os.getpid()} | set(protected_pids or ())
        # A person touching the mouse/keyboard pauses driving briefly; actions wait that out
        # instead of failing, up to this long. A panic is never waited out.
        self.human_wait_s = human_wait_s
        # The person's settings (input mode), read at each use so a save on the settings page applies at once.
        self.settings_source = settings_source or _current_settings
        self.turn = Turn()
        self._stepping: dict[str, int] = {}  # lease id -> the thread that does a step of it
        self._next_step: set[str] = set()  # the leases of which another step waits for that one
        self.taken = Taken(self.registry.path.parent / TAKEN_FILE, self.scope_factory, self.log.note)
        self._just_stopped: tuple[float, list] = (0.0, [])  # when a panic was, and the scopes and places it ended
        self._questions: set[object] = set()  # open ones, and those that wait for one before them
        self.marks = Marks(Painter(self.protect_pid), self._may_show, self._deciding)
        # Borrow mode: a menu or dialog an agent opened stays in front for its next step, and what it borrowed
        # from the person goes back later. lease id -> (the borrow, monotonic time it was kept).
        self._kept: dict[str, tuple[Borrow, float]] = {}
        self.lent = Lent(self.registry.path.parent / LENT_FILE)
        self._returning = threading.Lock()  # held while one of them is given back
        self._going_back: set[object] = set()  # one for each that is being given back or waits for that
        # The windows that are active behind the person's own, and the lease each is for.
        self._own_focus: dict[int, str] = {}
        self._opened: set[int] = set()  # those that the person had minimized and that are open for agents only
        # Where the person was in the last leases that ended, and when that was: the next one for such a window goes on
        # from there.
        self._presences: deque[tuple[float, Presence]] = deque(maxlen=8)
        self._focus_lock = threading.Lock()
        # App profiles (learn.py): a lease's action rows are kept with it and learned from when it ends.
        self.profiles = profiles or ProfileStore(default_home())
        self._learners: list[threading.Thread] = []
        self.leases.on_end = self._lease_ended
        # Keeps the config the person accepted and asks about changes that widen it (gateway.guard).
        self.config_guard = config_guard
        self.boxes: list[Any] = []  # what asks the person besides the approver; a panic closes these questions too
        # A panic is kept here until the person lifts it, so that restarting the gateway does not.
        self._panic_file = self.registry.path.parent / PANIC_FILE
        self._panic_lock = threading.Lock()
        if (reason := self._kept_panic()) is not None:
            self.leases.panic(reason)
            self.log.note("paused", reason=reason, kept=True)

    # -- lease lifecycle -----------------------------------------------------------------------

    def acquire(self, token: str, scope_spec: str, ttl_s: float = DEFAULT_TTL_S,
                log_text: bool = False, limits: dict | Limits | None = None,
                *, request: Request | None = None, watch: bool = False) -> dict:
        """log_text=True records typed text in the action log (for tutorial captions); off by default.
        limits: the caller's own narrowing (gateway.limits). Re-scoping on the lease it already holds keeps
        the limits it had and adds these; the person's standing limits for the client always apply.
        watch: only look at a window, in which another agent may act meanwhile. The one that acts there hands it over
        by asking for this."""
        client = None
        agent = request.session if request else None
        try:
            self.check_config()
            client = self.registry.authenticate(token)
            if agent and agent.credential != client.token_sha256:
                raise Unauthorized("the client token changed")
            label = agent.label if agent else client.name
            session = limits if isinstance(limits, Limits) else Limits.from_dict(limits)
            held = self.leases.of(agent or client.name)
            if held is not None:
                session = held.meta.get("session_limits", Limits()).merge(session)
            inner = self.scope_factory(scope_spec)
            binding = getattr(inner, "binding", None)
            if binding is not None and binding.pid in self.protected_pids:
                raise Denied("that window belongs to Overshoulder itself; agents never drive it")
            self._require_in_view(inner)

            def allowed() -> tuple[str, LeaseLimits]:
                now = self.registry.authenticate(token)
                if agent and agent.credential != now.token_sha256:
                    raise Unauthorized("the client token changed")
                lim = self.lease_limits(now.name, session)
                if self.taken.refuses(inner):
                    raise TakenOver
                if binding is not None:
                    for proc in [*self.checks.window_processes(binding.hwnd), self.checks.pid_process(binding.pid)]:
                        lim.check_process(proc, "that window")
                return self.registry.grant_for(now, inner.kind), lim

            scope = NarrowedScope(inner, lambda n=client.name, s=session: self.lease_limits(n, s),
                                  window_processes=self.checks.window_processes, taken=self.taken)
            def still() -> None:
                if self.taken.refuses(inner):  # another agent had it meanwhile, and they took it from that one
                    raise TakenOver
                self._touch_waiting()
                self.leases.check_turn(client.name, request, scope, watch)

            grant, lim = allowed()
            if watch and binding is None:
                raise GatewayError("only a window can be watched while another agent works in it")
            still()
            approved_by = None
            same = held is not None and same_scope(held.scope, scope) and held.meta.get("session_limits") == session
            hands_over = same and watch and not held.watches and not held.held  # it gets less than it had
            if grant == "approve" and not hands_over:
                eff = lim.chosen
                req = {"kind": "lease", "client": label, "scope": scope.describe(),
                       "reason": f"{label} wants {'only to look at ' if watch else ''}{scope.kind} scope "
                                 f"{scope.describe()}"
                                 + (f" (limits: {eff.describe()})" if eff else ""),
                       **self._asked_about(scope, None)}
                self.ask(req, agent if agent and not request.new else client.name, still)
                approved_by = req.get("answered_by")
            self.checks.follow_focus()
            _, lim = allowed()  # the person may have changed that while they were asked
            presence = Presence(scope, self.checks.persons_window, self.checks.person_idle_s)
            end = self._watch_for(presence)  # before the last lease ends, so that nothing falls in between
            self._touch_waiting()
            try:
                lease = self.leases.acquire(client.name, scope, ttl_s, request=request, renew=same, watch=watch)
            except BaseException:
                end and end()
                raise
            if held and lease.id != held.id:
                self._give_back(held.id)
            if "presence" in lease.meta:  # it goes on
                end and end()
            else:
                self._follow(lease, presence, end)
            lease.meta["log_text"] = bool(log_text)
            lease.meta["session_limits"] = session
            others = [a for a in self.leases.all() if a is not lease and not a.held and in_the_way(a.scope, scope)]
            if lease is not held and (others or self.taken.had(scope) or held is not None
                                      and (held.watches or held.meta.get("unseen"))
                                      and in_the_way(held.scope, scope)):
                lease.meta["unseen"] = True  # what they or another agent did there, this one may not have seen
            if self.taken.refuses(inner):  # they took it just now, and take_over() may not have found this lease
                if request and request.new:  # it gets no key to come back with
                    self.leases.release(lease.id, client.name)
                else:
                    self._hold([lease])
                raise TakenOver
        except GatewayError as e:
            self.log.write("lease_refused", client=agent.label if agent else getattr(client, "name", None),
                           scope=scope_spec,
                           error=e.to_dict())
            raise
        self.log.write("lease_acquired", client=lease.label, lease=lease.id, scope=scope.describe(),
                       ttl_s=lease.ttl_s, log_text=bool(log_text), limits=lim.to_dict(),
                       **({"watch": True} if watch else {}), **({"approved_by": approved_by} if approved_by else {}))
        return {"lease_id": lease.id, "scope": scope.describe(), "ttl_s": lease.ttl_s, "limits": lim.to_dict(),
                **({"watch": True} if watch else {})}

    def hidden_for(self, client_name: str, request: Request | None = None) -> Limits:
        """Every limit on what this client may see now: the person's, plus its lease's own if it holds one.
        For the calls that need no lease (windows, wait_for)."""
        lease = self.leases.of(request.session if request and request.session else client_name)
        session = lease.meta.get("session_limits", Limits()) if lease else Limits()
        return self.lease_limits(client_name, session).effective

    def lease_limits(self, client_name: str, session: Limits) -> LeaseLimits:
        """The person's standing limits for the client, read now, with the session's own."""
        c = self.registry.get(client_name)
        return LeaseLimits(self.registry.limits_for(c) if c else Limits(), session, self.registry.builtin_for(c))

    def heartbeat(self, token: str, lease_id: str) -> dict:
        client = self.registry.authenticate(token)
        lease = self.leases.heartbeat(lease_id, client.name)
        return {"lease_id": lease.id, "ttl_s": lease.ttl_s}

    def release(self, token: str, lease_id: str) -> None:
        client = self.registry.authenticate(token)
        held = self.leases.get(lease_id)
        self.leases.release(lease_id, client.name)
        self._give_back(lease_id)
        self.log.write("lease_released", client=held.label if held else client.name, lease=lease_id)

    def _watch_for(self, presence: Presence) -> Callable[[], None] | None:
        """Tell it what the person does from now on. Answering a question in Overshoulder's own box is no part of it.
        Returns how to end that, or None if Windows doesn't let us watch."""
        return self.checks.watch_acts(
            lambda hwnd, scrolled: None if self.checks.pid_of(hwnd) in self.protected_pids
            else presence.did(hwnd, scrolled))

    def _follow(self, lease, presence: Presence, end: Callable[[], None] | None) -> None:
        """A new lease goes on from where the person was in the last ones. end: what ends the watch."""
        for ended, before in list(self._presences):
            presence.take_over(before, time.monotonic() - ended < LEFT_S)
        lease.meta["presence"], lease.meta["end_watch"] = presence if end else None, end
        if end and self.leases.get(lease.id) is not lease:
            end()

    # -- the badge -----------------------------------------------------------------------------

    def shown(self) -> list[View]:
        """What the badges on the person's screen say now."""
        taken = self.taken.all()
        self._let_held_go_on()
        paused, stopped = self._touch_waiting()
        if not getattr(self.settings_source(), "show_badge", True):
            return views((), taken, [], None, (), "")
        at, ended = self._just_stopped
        pauses = self.leases.pauses()
        just = ended if "panic" in pauses and time.monotonic() - at < STOPPED_S else ()
        return views(self.leases.all(), taken, stopped, paused, just, self.leases.hotkey,
                     marks=lambda lease_id: len(self.marks.of(lease_id)))

    def _touch_waiting(self) -> tuple[str | None, list[str]]:
        """To wait for the person is not to be idle. Returns why agents are paused, and which are stopped."""
        paused, stopped = self.leases.paused_reason(human_ok=True), self.leases.stopped()
        for a in self.leases.all():
            if state_of(a, stopped, paused)[0] in ("waits", "stopped"):
                self.leases.touch(a.id)
        return paused, stopped

    def badge_pressed(self, view: View, by_program: bool = False) -> None:
        """The person has pressed a button on a badge."""
        if view.clear and view.button == view.clear:
            event, done = "marks_cleared", self.clear_marks(view.key)
        elif view.kind == "yours":
            event, done = "handed_back", self.hand_back(view.key)
        else:
            event, done = "taken_over", self.take_over(view.key)
        if done:
            self.log.note(event, client=view.name, window=view.key, **({"by_program": True} if by_program else {}))

    def clear_marks(self, key: str) -> bool:
        """The person wants no more marks in this window. An agent has to ask them again for new ones."""
        agents = self.leases.all()
        scope = next((a.scope for a in agents if Taken.key(a.scope) == key), None)
        gone = 0
        for a in agents if scope is not None else ():
            if in_the_way(a.scope, scope):
                a.meta.pop("may_mark", None)
                a.meta["cleared"] = a.meta.get("cleared", 0) + 1
                gone += self.marks.remove(a.id)
        return gone > 0

    def _may_show(self, mark: Mark) -> bool | None:
        """Whether the person may see a mark now, or None if it is to go."""
        a = self.leases.get(mark.lease)
        if a is None or a.held or not a.meta.get("may_mark") or not self._marks_on() or self.taken.holds(mark.hwnd):
            return None
        return self.leases.paused_reason(human_ok=True) is None and a.label not in self.leases.stopped() \
            and not self._is_asking()

    def _marks_on(self) -> bool:
        return getattr(self.settings_source(), "marks", True)

    def _deciding(self, hwnd: int, near: Rect, drawn: bool) -> list:
        """The buttons that no mark comes near (marks.deciding)."""
        return self.checks.deciding(hwnd, near, drawn, getattr(self.settings_source(), "ocr_enabled", True))

    def _ask_to_mark(self, lease, client: str, scope) -> str | None:
        """An agent needs the person's Yes for marks, once in each lease. Returns who said it, if they were asked."""
        if not self._marks_on():
            raise Denied("marks are turned off on the settings page")
        if lease.meta.get("may_mark"):
            return None
        def still() -> None:
            self.leases.check(lease.id, client, human_ok=True)

        req = {"kind": "marks", "client": lease.label, "scope": scope.describe(), **self._asked_about(scope, None),
               "reason": "draw on your screen, to show you things in its window: boxes, arrows and short notes. Your "
                         "clicks go through them, and you can clear them on its badge"}
        cleared = lease.meta.get("cleared", 0)
        self.ask(req, lease.session or lease.client, still)
        still()
        if lease.meta.get("cleared", 0) != cleared:
            raise MarkRefused("the person has just cleared the marks in this window, after they were asked about yours")
        lease.meta["may_mark"] = True
        return req.get("answered_by")

    def take_over(self, key: str) -> bool:
        """The person has this window for themselves from now on. What its agents are just doing stops."""
        first = next((a for a in self.leases.all() if not a.held and Taken.key(a.scope) == key), None)
        if first is None:
            return False
        self.taken.add(first.scope.inner)
        # Looked up after that: an agent that comes later finds the window taken.
        self._hold([a for a in self.leases.all() if not a.held and in_the_way(a.scope, first.scope)], self.taken.keep)
        return True

    def _hold(self, leases: list, stopped: Callable[[], None] = lambda: None) -> None:
        """These agents stop and keep their places until the person hands the window back. stopped() is called once they
        have stopped."""
        held = []
        for a in leases:
            if self._kept.pop(a.id, None):  # what it had open in front stays there: the person is there now
                self.lent.clear()
            held.append(self.leases.hold(a.id))  # this stops it; all that takes a while comes after
        stopped()
        for new in held:
            if new is not None:  # or it has just ended by itself
                presence = Presence(new.scope, self.checks.persons_window, self.checks.person_idle_s)
                self._follow(new, presence, self._watch_for(presence))

    def hand_back(self, key: str) -> bool:
        """Agents may have this window again. The one that had it has to look at it first, as has one with the whole
        screen."""
        if (scope := self.taken.all().get(key)) is None:
            return False
        for a in self.leases.all():
            if in_the_way(a.scope, scope):
                a.meta["unseen"] = True
        done = self.taken.remove(key)
        self._let_held_go_on()
        return done

    def _let_held_go_on(self) -> None:
        for a in self.leases.all():
            if a.held and not self.taken.refuses(a.scope):
                self.leases.go_on(a.id)

    def window_of(self, scope, target: Target) -> int:
        """The top-level window that this (bound) target is in."""
        return next(iter(self._windows_of(scope, [target])), 0)

    def _windows_of(self, scope, targets: list[Target], focus: dict | None = None) -> tuple[int, ...]:
        """The top-level windows that an action is for."""
        found = [t.hwnd or self._point_window(scope, t) for t in targets] + [(focus or {}).get("hwnd")]
        return tuple({self.checks.root_of(h) or h for h in found if h})

    def _after_the_person(self, lease, client: str, windows: tuple[int, ...]) -> None:
        """An agent's window is the person's as long as they are in it. Wait until they have left. If they used it since
        the agent last looked, it has to look again."""
        if lease.meta.get("unseen"):
            raise LookFirst("the person or another agent had this window until now, so nothing was sent. Look first "
                            "(observe, find, read or screenshot), then decide what is still to do")
        presence = lease.meta.get("presence")
        if presence is None or not self._yields():
            return
        begun = time.monotonic()
        while presence.here(windows):
            self.leases.check(lease.id, client, human_ok=True)  # a panic or operator pause stops it at once
            if time.monotonic() - begun >= self.human_wait_s + STILL_S:
                raise PersonActive("the person is working in this window, so nothing was sent to it. Do something "
                                   "else first, or ask them; you go on when they have left it")
            self.leases.heartbeat_unchecked(lease.id, client)
            with self.turn.given():
                time.sleep(0.1)
        self._must_look(presence, windows, "nothing was sent")

    @staticmethod
    def _must_look(presence: Presence, windows: tuple[int, ...], so: str) -> None:
        if presence.unseen(windows):
            raise LookFirst(f"the person has used this window since you last looked at it, so {so}. Look first "
                            "(observe, find, read or screenshot), then decide what is still to do")

    def _yields(self) -> bool:
        return getattr(self.settings_source(), "yield_window", True)

    def _take_focus(self, lease_id: str, client: str, hwnd: int) -> bool:
        """Make a window the active one of its app for this lease. A lease that has ended gets none, and the next one
        waits here until the last one has left it."""
        with self._focus_lock:
            self.leases.check(lease_id, client, human_ok=True)
            self._own_focus[hwnd] = lease_id
            return self.checks.own_focus(hwnd, lambda: hwnd in self._own_focus)

    def _leave_focus(self, lease_id: str) -> None:
        with self.turn, self._focus_lock:  # the turn, because it has a guard, which ends that of a step under way
            for hwnd in [h for h, by in self._own_focus.items() if by == lease_id]:
                del self._own_focus[hwnd]
                self.checks.leave_focus(hwnd, lambda hwnd=hwnd: hwnd in self._own_focus)

    def _minimize_again(self) -> None:
        """The windows that were open for agents only, once none of them works there any more."""
        with self.turn:
            for hwnd in self._opened - {a.scope.binding.hwnd for a in self.leases.all()
                                        if not a.held and getattr(a.scope, "binding", None) is not None}:
                self._opened.discard(hwnd)
                self.checks.close_unseen(hwnd)

    def _tidy_after(self, lease_id: str) -> None:
        self._leave_focus(lease_id)
        self._minimize_again()

    def _lease_ended(self, lease, reason: str) -> None:
        self.marks.remove(lease.id)
        threading.Thread(target=self._tidy_after, args=(lease.id,), name="overshoulder-focus", daemon=True).start()
        if end := lease.meta.pop("end_watch", None):
            end()
            self._presences.append((time.monotonic(), lease.meta["presence"]))
        # End callbacks run under the lease lock. Joining the encoder here would block panic.
        if finish := lease.meta.pop("finish_recording", None):
            threading.Thread(target=finish, name="finish-recording", daemon=True).start()
        rows = lease.meta.pop("rows", None)
        if rows:
            t = threading.Thread(target=self._learn, args=(lease.id, rows), name="overshoulder-learn", daemon=True)
            self._learners = [x for x in self._learners if x.is_alive()] + [t]
            t.start()

    def _learn(self, lease_id: str, rows: list[dict]) -> None:
        try:
            if not getattr(self.settings_source(), "learn_profiles", True):
                return
            out = learn.learn_lease(self.profiles, lease_id, rows)
            if out:
                self.log.write("profile_learned", lease=lease_id, apps=out)
        except Exception as e:  # a bug here must not reach the agent or the next lease
            self.log.write("profile_error", lease=lease_id, error=f"{type(e).__name__}: {e}")

    def wait_learning(self, timeout: float = 10.0) -> None:
        """Wait for profiles still being learned from ended leases (tests, shutdown)."""
        for t in list(self._learners):
            t.join(timeout)

    def keep_hint(self, lease_id: str, row: dict) -> None:
        """How one of a profile's hints fared in this lease (learn.py, hint rows): folded into the app's
        profile with the lease's action rows when it ends."""
        lease = self.leases.get(lease_id)
        if lease is None:
            return
        rows = lease.meta.setdefault("rows", [])
        if len(rows) < learn.MAX_ROWS:
            rows.append({**row, "event": "hint"})

    def _keep_row(self, lease, row: dict) -> None:
        if lease is not None and row.get("action") in learn.ACTING:
            rows = lease.meta.setdefault("rows", [])
            if len(rows) < learn.MAX_ROWS:
                rows.append(row)

    def status(self) -> dict:
        paused, stopped = self.leases.paused_reason(human_ok=True), self.leases.stopped()
        outlined = {first.id for first, _ in by_window(self.leases.all())}

        def more(lease) -> dict:
            session = lease.meta.get("session_limits", Limits())
            return {"limits": self.lease_limits(lease.client, session).to_dict(), "pointer": lease.meta.get("pointer"),
                    "state": state_of(lease, stopped, paused)[0], "outlined": lease.id in outlined}

        out = {**self.leases.status(more), "input_mode": self.settings_source().input_mode}
        from overshoulder import settings as st  # imported late: settings imports this package's clients module
        if problem := st.problem():
            out["settings_problem"] = problem
        out["pointer"] = out["active"] and out["active"]["pointer"]
        return out

    def ask(self, req: dict, agent, check: Callable[[], object]) -> None:
        """Ask the person about something this agent wants, a session or a client without one. Raises unless they say
        Yes, or as check() does if it may not ask any more. A panic closes the question."""
        def still() -> bool:
            try:
                check()
            except (TakenOver, NotYourTurn):
                return False
            except GatewayError:  # that is for when they have answered
                pass
            return True

        if (panics := getattr(self.approver, "panics", None)) is not None:
            req["panics"] = panics  # taken before check(), so that no panic slips in between the two
            req["still"] = still  # a question about a window that is no longer the agent's closes by itself
        check()
        try:
            with self._asking(), self.leases.question(agent), self.turn.given():
                policy.require_approval(self.approver, req)
        except ApprovalDenied as e:
            if req.get("cancelled"):
                check()
                raise LeaseRevoked("a panic closed the question, so nothing was done") from None
            if e.answered_by and self.leases.answered(agent, False):
                self.log.note("agent_stopped", client=req.get("client"), reason="two No's in a row")
                raise ApprovalDenied(f"{e}. {STOPPED.format(req.get('client'))}", e.answered_by) from None
            raise
        self.leases.answered(agent, True)

    @contextmanager
    def _asking(self):
        """While the person has a question to answer, no agent borrows their mouse or keyboard, and no mark shows."""
        question = object()
        self._questions.add(question)
        try:
            with self.marks.hushed():
                yield
        finally:
            self._questions.discard(question)

    def _is_asking(self) -> bool:
        return bool(self._questions) or any(getattr(box, "asking", False) for box in self.boxes)

    # -- watchdog hooks ------------------------------------------------------------------------

    def panic(self, reason: str = "panic key") -> None:
        """Revoke all leases AND pause, so no client can simply re-acquire until resume()."""
        with self._panic_lock:
            ended = self.leases.panic(reason)
            self._just_stopped = time.monotonic(), [(a.scope, a.place) for a in ended if not a.held]
            self._keep_panic(reason)
        for box in (self.approver, *self.boxes):
            if cancel := getattr(box, "cancel", None):
                cancel()
        for lease in ended or [None]:
            self.log.note("lease_revoked", reason=reason, lease=getattr(lease, "id", None),
                          client=getattr(lease, "label", None))

    def _kept_panic(self) -> str | None:
        """The panic that stood when the gateway last stopped."""
        try:
            return str(json.loads(self._panic_file.read_text(encoding="utf-8"))["reason"])
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError):
            return "panic before the gateway last stopped"

    @staticmethod
    def write_panic(path: Path, reason: str) -> None:
        """Record a panic for the gateway that starts next, as _kept_panic reads it."""
        path.write_text(json.dumps({"reason": reason, "at": time.time()}), encoding="utf-8")

    def _keep_panic(self, reason: str | None) -> None:
        """Keep the panic on disk; None removes it."""
        try:
            if reason is None:
                self._panic_file.unlink(missing_ok=True)
            else:
                self.write_panic(self._panic_file, reason)
        except OSError as e:  # it holds all the same, until the gateway stops
            self.log.note("panic_file_error", error=str(e))

    def beat(self, hotkey: str, held: bool = True, age_s: float = 0.0, pid: int = 0) -> None:
        """A watchdog's sign of life (LeaseManager.beat), with its pid, whose windows agents never drive."""
        if pid:
            self.protect_pid(pid)
        if (was := self.leases.beat(hotkey, held, age_s)) is not None:
            self.log.note("resumed", kind="watchdog", was=was)

    def pause(self, reason: str, kind: str | None = None) -> None:
        self.leases.pause(reason, kind)
        self.log.note("paused", reason=reason)

    def unpause(self, kind: str) -> bool:
        """Lift one kind of pause (lease.PAUSE_KINDS). For the part of the gateway that set it, never for a
        request that comes in from outside."""
        lifted = self.leases.unpause(kind)
        if lifted:
            self.log.note("resumed", kind=kind)
        return lifted

    def resume(self, only_if: str | None = None) -> bool:
        """Lift the operator's pause and the person's, or with only_if just the one with exactly that reason
        (the watchdog, once the person is idle). Without only_if a panic is lifted too, but only when the
        person says yes to it on their own screen: the operator key that resume arrives with is a file an
        agent in the same account could read. Returns whether that let agents go on (with only_if: whether
        there was such a pause)."""
        if only_if is not None:
            lifted = self.leases.resume(only_if)
            if lifted:
                self.log.note("resumed", only_if=only_if)
            return lifted
        panic, answered = self.leases.panicked(), {}
        if panic is not None:
            number, paused = panic
            req = {"kind": "resume", "client": "A resume command",
                   "reason": f"lift the panic ({paused.removesuffix(PANIC_SUFFIX)}) so agents can drive again"}
            try:
                with self._asking():
                    yes = self.approver.approve(req)
            except Exception:
                yes = False
            with self._panic_lock:
                # Only the panic the person saw is lifted; one that came while they decided stays.
                lifted = yes and self.leases.lift_panic(number)
                if lifted:
                    self._keep_panic(None)
            if not lifted:
                self.log.note("resume_refused", reason=paused, answered_by=req.get("answered_by"))
                return False
            answered = {"answered_by": req.get("answered_by")}
        if stopped := self.leases.stopped():
            who = " and ".join(stopped)
            req = {"kind": "resume", "client": "A resume command",
                   "reason": f"let {who} go on. You said No to {'each of them' if len(stopped) > 1 else 'it'} twice"}
            try:
                with self._asking():
                    yes = self.approver.approve(req)
            except Exception:
                yes = False
            if yes:
                self.leases.let_go_on(stopped)
            self.log.note("agents_go_on" if yes else "resume_refused", clients=stopped,
                          answered_by=req.get("answered_by"))
        self.leases.resume()
        held = self.leases.paused_reason(human_ok=True, for_person=True)
        self.log.note("resumed", still_paused=held, **answered)
        return held is None and not self.leases.stopped()

    # -- actions -------------------------------------------------------------------------------

    def run(self, token: str, lease_id: str, action: str, perform: Callable[[Target | None, dict], Any],
            target: Target | None = None, params: dict | None = None,
            verify: Callable[[Target | None, dict, Any], dict] | None = None,
            read_only: bool = False, to_target: Target | None = None) -> dict:
        """Run one action through every check. `perform` runs at most once.

        perform receives params plus params["abort"], which raises if the lease was revoked or paused
        mid-action (long background actions call it between steps), and params["borrow"], which every
        use of the person's mouse or keyboard must go through (see Borrow). to_target is a drag's drop
        point: it is bound and checked like the target, and perform finds it in params["to_target"].
        """
        with self.one_step(lease_id):
            try:
                return self._run(token, lease_id, action, perform, target, params, verify, read_only, to_target)
            except TakenOver:
                raise
            except (GatewayError, sc.OutOfScope) as e:
                # A window that they take during a step is out of scope from then on: what the step did can't be seen.
                if self.leases.is_taken(lease_id) or isinstance(e, sc.OutOfScope) and any(
                        t.hwnd and self.taken.holds(t.hwnd) for t in (target, to_target) if t is not None):
                    raise TakenOver(sent=isinstance(e, (NoAnswer, TypingMismatch, VerifyFailed))) from None
                raise
            finally:
                if (lease := self.leases.get(lease_id)) and "doing" in lease.meta:
                    lease.meta["doing"] = lease.meta["doing"][0], time.monotonic()

    @contextmanager
    def one_step(self, lease_id: str):
        """An agent's steps go one after the other, also while one of them waits for the person and other agents have
        the turn. Another step of its own could change what the person is being asked about. Within this, a thread may
        run several steps that no other comes between."""
        me = threading.get_ident()
        inner = self._stepping.get(lease_id) == me
        while self._stepping.setdefault(lease_id, me) != me:
            self._next_step.add(lease_id)
            with self.turn.given():
                time.sleep(0.05)
        if not inner:
            self._next_step.discard(lease_id)
        try:
            if not inner:
                self.leases.touch(lease_id, busy=True)
            yield
        finally:
            if not inner:
                self.leases.touch(lease_id, busy=False)
                del self._stepping[lease_id]

    def _run(self, token: str, lease_id: str, action: str, perform: Callable[[Target | None, dict], Any],
             target: Target | None, params: dict | None, verify: Callable[[Target | None, dict, Any], dict] | None,
             read_only: bool, to_target: Target | None) -> dict:
        params = dict(params or {})
        t0 = time.time()
        approved_by = None
        client_name = None
        lease = None
        scope_desc = None
        result = None  # what perform returned; logged with a failed verify to show which methods ran
        approved = None  # {"facts", "at"}: what the person approved, which every gate checks again
        view = None  # which of the app's windows the target is in, for its profile
        windows: tuple[int, ...] = ()  # the top-level windows that the action is for
        logged_params = {k: v for k, v in params.items() if k != "secret"}
        try:
            self.check_config()
            client = self.registry.authenticate(token)
            client_name = client.name
            lease = self.leases.check(lease_id, client.name, human_ok=True)
            client_name = lease.label
            if lease.watches and not read_only:
                raise NotYourTurn
            what = to_target or target
            words = doing(action, what.name if what else "", str(params.get("combo", "")))
            lease.meta["doing"] = words, float("inf")  # until it is done
            if not lease.meta.get("log_text"):
                logged_params = _redact_text(logged_params)
            scope = lease.scope
            scope_desc = scope.describe()
            scope.check_alive()
            if action not in ENDINGS:
                self._require_in_view(scope)
            if (binding := getattr(scope, "binding", None)) is not None:
                if action not in ENDINGS and self.checks.open_unseen(binding.hwnd):
                    self._opened.add(binding.hwnd)
                self.require_answer(binding.hwnd)
            self.checks.desktop()
            lim = self.lease_limits(client.name, lease.meta.get("session_limits", Limits()))
            if not read_only:
                lim.check_action(action)

            if target is not None:
                self._check_target_processes(lim, scope, target)
                target = self._bind(scope, target, action)
                view = _view_of(scope, target)
                if target.pid:
                    self.checks.not_elevated(target.pid)
                policy.require_not_password(action, target.is_password)
            if to_target is not None:
                self._check_target_processes(lim, scope, to_target)
                to_target = self._bind(scope, to_target, action)
                if to_target.pid:
                    self.checks.not_elevated(to_target.pid)
            pid = getattr(getattr(scope, "binding", None), "pid", None)
            if pid:
                self.checks.not_elevated(pid)
            if known := [t for t in (target, to_target) if t is not None and t.kind == "element"]:
                self._require_in_view(scope, self._windows_of(scope, known))

            focus_info = None
            if not read_only:
                if action == "hotkey":
                    policy.require_hotkey_allowed(str(params.get("combo", "")))
                policy.require_plain_text(action, params)
                # A hotkey goes to whatever has focus even when a ref was given, so its focus is always read.
                if action in KEYBOARD_ACTIONS and (target is None or action == "hotkey"):
                    # The scope's own focus, which is where background keys go.
                    focus_info = self._focus_in(scope)
                    if focus_info and focus_info.get("pid"):
                        lim.check_process(self.checks.pid_process(focus_info["pid"]), "the focused control")
                    focused_pw = None if focus_info is None else focus_info["password"]
                    if action == "type":
                        policy.require_not_password("type", focused_pw)
                    else:
                        if target is not None and target.is_password:
                            focused_pw = True
                        policy.require_hotkey_not_into_password(str(params.get("combo", "")), focused_pw)
                focused_type = target.control_type if target is not None and action != "hotkey" \
                    else (focus_info or {}).get("type", "")
                named = to_target if to_target is not None else target  # a drag is judged by where it drops
                if action in KEYBOARD_ACTIONS:  # a button they press says more than that Enter may submit a form
                    reason = self._keys_reason(scope, action, params, target, focus_info) \
                        or policy.approval_reason(action, params=params, focused_type=focused_type)
                else:
                    reason = self._press_reason(scope, action, named) if named is not None else None
                windows = self._windows_of(scope, [t for t in (target, to_target) if t is not None], focus_info)
                self._after_the_person(lease, client.name, windows)
                new_dialogs = self._file_dialogs(scope, lease, action, params,
                                                 [t for t in (target, to_target) if t is not None], focus_info)
                if new_dialogs:
                    asked = (f"a file dialog ({', '.join(repr(w.title(h)) for h in new_dialogs)}) has opened in "
                             "the scope; through it the agent can browse and pick any file")
                    reason = asked if reason is None else f"{asked}; and {reason}"
                guessed = [t for t in (target, to_target) if t is not None and t.kind == "vision"]
                if reason is None:
                    unsure = next((t for t in guessed if t.unconfirmed), None)
                    if unsure is not None:
                        reason = (f"{action} on {unsure.name!r}, where a vision model saw it and nothing on "
                                  "screen confirms it")
                if reason:
                    req = {"kind": "action", "client": lease.label, "action": action, "reason": reason,
                           "target": named.describe() if named else None, "scope": scope_desc,
                           **self._asked_about(scope, named),
                           **self._picture_of(scope, guessed or [t for t in (named,) if t is not None])}
                    facts = self._facts(scope, target, to_target, action, read_label=True)
                    self.ask(req, lease.session or lease.client,
                             lambda: self.leases.check(lease_id, client.name, human_ok=True))
                    approved_by = req.get("answered_by")
                    # The person decided on what they were shown; while they decided, a panic, a revoke or
                    # a change in the app may have made that a different action.
                    self.leases.check(lease_id, client.name, human_ok=True)
                    target = target if target is None else self._bind(scope, target, action)
                    to_target = to_target if to_target is None else self._bind(scope, to_target, action)
                    _same_as_approved(facts, self._facts(scope, target, to_target, action, read_label=True))
                    approved = {"facts": _without_labels(facts), "at": time.monotonic()}
                    if new_dialogs:
                        lease.meta.setdefault("file_dialogs", set()).update(new_dialogs)

            if action == "mark":
                approved_by = self._ask_to_mark(lease, client.name, scope)
                target = self._bind(scope, target, action)

            shown = to_target if to_target is not None else target  # where the pointer ends up
            if action != "mark" and shown is not None and (
                    shown.kind == "point" or shown.rect and not shown.rect.empty):
                x, y = shown.point()
                # Where it last acted (screen pixels), which the watchdog shows.
                lease.meta["pointer"] = {"x": x, "y": y, "action": action, "client": lease.label, "at": time.time()}
            params["abort"] = lambda: self._check_background(lease_id, client.name, scope, windows, read_only)
            params["gate"] = lambda: self._gate(token, lease_id, client.name, scope, action, read_only,
                                                 [t for t in (target, to_target) if t is not None], approved,
                                                 (target, to_target), focused=bool(params.get("focused")),
                                                 windows=windows)
            # perform MUST wrap any use of the person's mouse/keyboard (SendInput) in borrow():
            #   with params["borrow"]() as b: fg = b.check(); <SendInput, calling b.abort() between keys>
            # and call background_target(hwnd) before posting to or messaging any window.
            params["borrow"] = lambda: self._borrow(
                scope, action, target, lease_id, client.name, to_target,
                (params, reason or "") if action in KEYBOARD_ACTIONS else None,
                (lambda: self._judge_again(scope, action, target, to_target, reason or ""))
                if action in MOUSE_ACTIONS and target is not None else None, params["abort"], params["gate"])
            if target is not None and target.kind == "element":  # it may have moved, as when the app scrolls to it
                params["judge"] = lambda to=0: self._judge_again(scope, action, replace(target, rect=None), None,
                                                                 reason or "", params, to)
            params["to_target"] = to_target
            params["rest"] = lambda seconds: self._rest(token, lease_id, scope, seconds)
            params["next"] = lambda: lease_id in self._next_step
            params["background_target"] = lambda hwnd, typing=False, menu_of=0: self._allow_background_target(
                scope, hwnd, typing, menu_of)
            params["scope_focus"] = focus_info
            params["focus_now"] = lambda: self._focus_in(scope)
            params["take_focus"] = lambda hwnd: self._take_focus(lease_id, client.name, hwnd)
            step = _Step.of(action, (target, to_target), params, focus_info)
            done = lease.meta.setdefault("steps", [])
            params["tried"] = any(x.looked and x.again(step) for x in done)
            presence = lease.meta.get("presence")
            before = presence.count if presence else 0
            t_act = time.time()
            try:
                result = perform(target, params)
            except (NoAnswer, TypingMismatch):  # it was sent
                done[:] = [x for x in done if not x.again(step)] + [step]
                raise
            if action in LOOKS:
                if target is None or pid:  # one window of a whole screen is not all of it
                    lease.meta.pop("unseen", None)
                if presence:
                    presence.looked(before, self._windows_of(scope, [target]) if target is not None else ())
                for x in done:
                    x.looked = True
            elif not read_only:  # done with their input, it takes another direct try before it may have that again
                direct = isinstance(result, dict) and result.get("background")
                done[:] = [x for x in done if not x.again(step)][1 - STEPS_KEPT:] + ([step] if direct else [])
            self.leases.count_action(lease)
            try:
                verdict = verify(target, params, result) if verify else {"ok": True, "method": "none"}
            except Exception as e:  # an error here must not read as if the action had failed
                raise NoAnswer(f"{action} was sent once, but its effect could not be checked ({type(e).__name__}: "
                               f"{e}); look before you send it again") from e
            if self.leases.is_taken(lease_id):  # what it has seen may be the person's by now
                result = None if read_only else result
                raise TakenOver(sent=not read_only)
            if not verdict.get("ok"):
                raise VerifyFailed(f"{action} was sent once, but did not have the expected effect: "
                                   f"{verdict.get('expect_failed') or 'verify returned not ok'}")
        except Exception as e:
            # Every refusal and driver failure is logged before it propagates.
            if lease is None:
                logged_params = _redact_text(logged_params)
                held = self.leases.get(lease_id)
                if held and held.client == client_name:
                    client_name = held.label
            error = e.to_dict() if isinstance(e, GatewayError) else \
                {"code": getattr(e, "code", type(e).__name__), "message": str(e)}
            row = self.log.write("action", client=client_name, lease=lease_id, action=action,
                                 params=logged_params, target=target.describe() if target else None, ok=False,
                                 error=error, scope=scope_desc, ms=round((time.time() - t0) * 1000),
                                 **({"view": view} if view else {}),
                                 **({"to": to_target.describe()} if to_target is not None else {}),
                                 **({"result": result} if isinstance(result, dict) else {}))
            self._keep_row(lease, row)
            raise
        out = {"ok": True, "result": result, "verify": verdict}
        if not read_only and (waiting := self.leases.who_waits(lease_id)):
            out["waiting_for_your_turn"] = waiting
        try:
            row = self.log.write("action", client=client_name, lease=lease_id, action=action,
                                 params=logged_params, target=target.describe() if target else None, ok=True,
                                 verify=_loggable(verdict, lease.meta.get("log_text")), scope=scope_desc,
                                 t_act=round(t_act, 3),
                                 ms=round((time.time() - t0) * 1000),
                                 **({"view": view} if view else {}),
                                 **({"attempts": [{"method": a.get("method"), "ok": a.get("ok")}
                                                  for a in result["attempts"]]}
                                    if isinstance(result, dict) and result.get("attempts") else {}),
                                 **({"to": to_target.describe()} if to_target is not None else {}),
                                 **({"approved_by": approved_by} if approved_by else {}))
            out["ts"] = row["ts"]
            self._keep_row(lease, row)
        except OSError as e:
            # The action already happened; report the log failure instead of inviting a retry.
            out["log_error"] = str(e)
        return out

    def log_refusal(self, token: str, lease_id: str, action: str, ref: str, error: GatewayError) -> None:
        """The log row of an action that never got to run(): its ref is unknown or gone, or the app is busy."""
        try:
            client = self.registry.authenticate(token).name
            held = self.leases.get(lease_id)
            if held and held.client == client:
                client = held.label
        except GatewayError:
            client = None
        self.log.write("action", client=client, lease=lease_id, action=action, params={"ref": ref}, target=None,
                       ok=False, error=error.to_dict())

    def require_answer(self, hwnd: int) -> None:
        """Refuse work on an app that is busy. Reading from it would wait as long as it is, with the desktop held,
        and what it was sent it would take when it wakes, on whatever is there by then."""
        if self.checks.unreadable(hwnd):
            raise AppBusy("it is not done with what it was sent before, perhaps because a dialog that opened then "
                          "waits for an answer, and it shows nothing until then",
                          "Ask the person to answer the dialog. Another time, click such a control by x/y instead of "
                          "its ref: then the app can still be read")
        if not self.checks.answers(hwnd):
            raise AppBusy(f"it has not answered for {bg.ANSWER_S:g} s")

    @staticmethod
    def _lands_on_what_is_there(action: str, target: Target) -> bool:
        """Whether the mouse reaches whatever lies at the target's point rather than the target itself: a word on a
        button, a picture in it, or a pane or list item with a button over it."""
        if action not in policy.POINTED_ACTIONS:
            return False
        return target.kind != "element" or (target.control_type.lower() not in policy.TAKES_CLICKS
                                            and not (target.own_window is not None and target.own_window()))

    def _is_judged_by_label(self, action: str, target: Target) -> bool:
        """Whether the text on screen at the target is read, because UI Automation may not name what an action presses
        there: at a point, on something the app may have drawn a button on, or on a control without a name."""
        if action not in policy.PRESSES or not getattr(self.settings_source(), "ocr_enabled", True):
            return False
        if target.kind != "element":
            return self._lands_on_what_is_there(action, target)
        kind = target.control_type.lower()
        if target.name:
            return kind in SURFACES and self._lands_on_what_is_there(action, target)
        return (target.rect is not None and not target.rect.empty and kind not in policy.TEXT_FIELDS
                and not (target.own_window is not None and target.own_window()))

    def _under(self, scope, action: str, target: Target) -> dict:
        """What UI Automation shows where a click or drag would land: the button there, which gets it whatever the
        target is, and unless the target takes it itself, any other element."""
        if action not in policy.POINTED_ACTIONS or target.own_window is not None and target.own_window():
            return {}
        found = self.element_at(self.seen(scope, target), *target.point())
        pressed = {"pressed": found.get("pressed", [])}
        return {**pressed, "name": found.get("name", "")} if self._lands_on_what_is_there(action, target) else pressed

    def _press_reason(self, scope, action: str, target: Target) -> str | None:
        """Why a press needs approval: for any name of what it hits. That is the target's own, what the texts in it
        say, what UI Automation shows at the point where the mouse lands, and the text on screen there."""
        if action not in policy.PRESSES:
            return None
        names = [target.name]
        if target.texts is not None and target.control_type.lower() in policy.LABELLED:
            names += target.texts()
        under = self._under(scope, action, target)
        names += [*under.get("pressed", []), under.get("name", "")]
        for name in names:
            if reason := policy.approval_reason(action, name):
                return reason
        if self._is_judged_by_label(action, target):
            try:
                label = self.checks.label_at(self.seen(scope, target), *target.point())
            except Exception:  # fail closed: a click that can't be checked is asked about
                return f"{action} at {target.point()}, where the text could not be read"
            for name in label.split("\n"):
                if reason := policy.approval_reason(action, name):
                    return reason
                names.append(name)
        yes = next((name for name in names if policy.is_affirmative(name)), None)
        if yes is None:
            return None
        # An OK or Yes does whatever its dialog asked; judge it by that text.
        hwnd = target.hwnd or (self._point_window(scope, target) if target.kind != "element" else 0)
        if hwnd:
            hwnd = self.checks.root_of(hwnd) or hwnd
        try:
            text = self.checks.dialog_text(hwnd) if hwnd else ""
        except Exception:  # fail closed: a dialog that can't be read is asked about
            text = None
        return policy.dialog_reason(action, yes, text)

    def _judge_again(self, scope, action: str, target: Target, to_target: Target | None, asked: str,
                     params: dict | None = None, to: int = 0) -> None:
        """An action that waited for the person, or for the app to move the focus: the app may have put another control
        there meanwhile. asked: what the person was asked about it. to: the window that gets the letters of params."""
        now = self._bind(scope, target, action)
        if to_target is not None:
            now = self._bind(scope, to_target, action)
        why = self._keys_reason(scope, action, params, now, None, to) if to else self._press_reason(scope, action, now)
        if why and why not in asked:
            raise TargetChanged("the control there changed since it was checked, so observe again")

    def _keys_reason(self, scope, action: str, params: dict, target: Target | None, focus: dict | None,
                     to: int = 0) -> str | None:
        """Why keys need approval for a button they press, in the window that gets them. to: the window that gets the
        letters for the target, once that is known."""
        at, unseen, combo = None, False, str(params.get("combo", "")) if action == "hotkey" else ""
        by_ref = action == "type" and target is not None and target.control_type.lower() != "window"
        if by_ref:  # it gets the focus first; a window leaves it where it is
            names, kind, hwnd = [target.name], target.control_type, target.hwnd
            if target.texts is not None and kind.lower() in policy.LABELLED:
                names += target.texts()
            if target.rect is not None and not target.rect.empty:
                at = target.point()
        else:
            focus = focus or {}
            hwnd = focus.get("hwnd") or target is not None and target.hwnd or self.checks.foreground()
            # In front UI Automation knows the control in any kind of app.
            seen = self.checks.focused_element() if self._scope_in_front(scope) else None
            unseen = seen is None and bool(hwnd) and self.checks.draws_controls(hwnd)
            focus = seen or focus
            names, kind = [focus.get("name") or "", *focus.get("texts", [])], focus.get("type") or ""
        if unseen:
            names, kind = [], ""
        top = (self.checks.root_of(hwnd) or hwnd) if hwnd else 0
        if action == "hotkey" and policy.deletes_in_mail_or_folders(combo):
            programs = {p.lower() for p in self.checks.window_processes(top)}
            if w.class_name(top) in bg.FOLDER_WINDOWS or programs & MAIL_PROGRAMS:
                return f"hotkey {combo}, which deletes what is selected there"

        # Both fail closed, as for a press in a dialog that can't be read.
        def menu() -> policy.Buttons | None:
            try:
                return self.checks.menu_items(top)
            except Exception:
                return None

        def window(chars: set[str]) -> tuple[str | None, policy.Buttons]:
            """What the dialog says, and the buttons these keys may press: the classic ones, and those the app draws
            where one of them may be meant."""
            try:
                text, buttons = self.checks.dialog_text(top), self.checks.buttons(top)
                dialog, alt = text != "", policy.holds_alt(combo)
                pushes = chars & {"\r", " "} and (unseen or kind.lower() in ("checkbox", "radiobutton"))
                if pushes or alt or dialog and not buttons or bg.is_wpf(_with_focus(hwnd)):
                    buttons = buttons + [(name, _keys_on(b, dialog, alt, unseen, kind.lower()))
                                         for b in self.checks.shown_buttons(top, hwnd) for name in b.names]
                return text, buttons
            except Exception:
                return None, []

        def takes() -> policy.Takes:
            if unseen:
                return policy.Takes.UNSEEN
            if to or by_ref and target.control:  # wherever it lies in the window
                got = self.checks.takes(to or target.control)
            else:
                got = self.checks.takes(hwnd, at) if hwnd and (at or not by_ref) else policy.Takes.NOTHING
            own_kind = got is policy.Takes.NOTHING and kind.lower() in ("", "pane", "custom", "group")
            return policy.Takes.MAYBE if own_kind else got

        return policy.keys_reason(action, params, names, kind, menu, window, takes)

    def _file_dialogs(self, scope, lease, action: str, params: dict, targets: list[Target],
                      focus_info: dict | None) -> list[int]:
        """File dialogs in a window scope, or taken as one, that this action reaches and the person has not
        yet allowed for this lease. Context menus in them are refused outright: they offer shell verbs on any
        file."""
        if getattr(scope, "kind", "") != "window":  # a screen scope was approved as a whole
            return []
        hwnds = []
        for t in targets:
            h = t.hwnd or (self._point_window(scope, t) if t.kind != "element" else 0)
            hwnds.append(h)
        if action in KEYBOARD_ACTIONS and focus_info:
            hwnds.append(focus_info.get("hwnd") or 0)
        found = []
        for h in hwnds:
            h = (self.checks.root_of(h) or h) if h else 0
            if not h or h in found:
                continue
            try:
                is_dialog = self.checks.file_dialog(h)
            except Exception:
                is_dialog = False  # a window that vanished; the bind and gate checks catch it
            if not is_dialog:
                continue
            if action == "right_click" or (action == "hotkey"
                                           and policy.opens_context_menu(str(params.get("combo", "")))):
                raise Denied("context menus in a file dialog are refused: they offer shell verbs (open, delete, "
                             "rename, send to) on any file")
            found.append(h)
        seen = lease.meta.get("file_dialogs", set())
        return [h for h in found if h not in seen]

    def _point_window(self, scope, target: Target) -> int:
        """The window an action at a point goes to. In a window scope that is the scope's own window, or its
        dialog there, whatever covers it on screen: background actions are sent to it, and real input brings
        it forward and then checks the point (_allow_real_input). In a screen scope it is the window on top."""
        binding = getattr(scope, "binding", None)
        if binding is not None:
            return self.checks.app_window_at(binding.hwnd, *target.point())
        return self.checks.window_under(*target.point()) or 0

    def _not_theirs(self, hwnd: int | None) -> None:
        """Refuse what is in a window that the person has taken over, before anything is said about it."""
        if hwnd and self.taken and self.taken.holds(self.checks.root_of(hwnd) or hwnd):
            raise TakenOver

    def element_at(self, scope, x: int, y: int) -> dict:
        """What UI Automation shows at a point of a scope, {} if nothing. On a whole screen that may be a window of the
        person's, also one that has just come there."""
        whole = getattr(scope, "binding", None) is None
        if whole:
            self._not_theirs(self.checks.window_under(x, y))
        found = self.checks.element_in_scope_at(scope, x, y) or {}
        if whole:
            self._not_theirs(self.checks.window_under(x, y))
        return found

    def _focus_in(self, scope) -> dict | None:
        """What has the focus in a scope. On a whole screen that may be in a window of the person's."""
        if getattr(scope, "binding", None) is None:
            self._not_theirs(self.checks.foreground())
        info = self.checks.scope_focus(scope)
        self._not_theirs((info or {}).get("hwnd"))
        return info

    @staticmethod
    def seen(scope, target: Target):
        """The scope as the window this (bound) target is in shows it. A window's picture never shows the
        dialog over it, so what is read for a target in a dialog is read from the dialog, and what is read
        for one behind it from the window behind."""
        for_window = getattr(scope, "for_window", None)
        return for_window(target.hwnd) if for_window is not None else scope

    def _check_target_processes(self, lim: LeaseLimits, scope, target: Target) -> None:
        """deny_processes, before binding, so the refusal names the limit rather than the scope."""
        if not lim.effective.deny_processes:
            return
        procs = []
        if target.pid:
            procs.append(self.checks.pid_process(target.pid))
        hwnd = target.hwnd
        if hwnd is None and target.kind == "point":
            hwnd = self._point_window(scope, target)
        if hwnd:
            procs += self.checks.window_processes(self.checks.root_of(hwnd) or hwnd)
        for proc in procs:
            lim.check_process(proc, "the target")

    def _asked_about(self, scope, target: Target | None) -> dict:
        """Which program an approval is about, and its window. The window handle stays on this PC: a
        phone approval sends the program's name, and the title or a screenshot only if the person
        turned that on."""
        binding = getattr(scope, "binding", None)
        hwnd = (target.hwnd if target is not None else 0) or 0
        if not hwnd and target is not None and target.kind == "point":
            hwnd = self._point_window(scope, target)
        hwnd = (self.checks.root_of(hwnd) or hwnd) if hwnd else (binding.hwnd if binding is not None else 0)
        try:
            procs = [p for p in (self.checks.window_processes(hwnd) if hwnd else []) if p]
            if not procs and target is not None and target.pid:
                procs = [self.checks.pid_process(target.pid)]
            if not procs and binding is not None:
                procs = [self.checks.pid_process(binding.pid)]
        except Exception:  # the window may have closed; the question still goes out without it
            procs = []
        hosted = [p for p in procs if p and p != "applicationframehost.exe"]
        return {"process": (hosted or procs or [""])[0], "hwnd": hwnd}

    def _picture_of(self, scope, shown: list[Target]) -> dict:
        """{"picture": PNG} of the first target an approval is about, outlined, which the box on the desk
        shows (the phone gets it only if the person shares screenshots), so the person judges the control
        by how it looks and not only by the name the app gives it. {} if it can't be taken."""
        for t in shown:
            if t.rect is not None and not t.rect.empty:
                rect = t.rect
            elif t.kind == "point":
                x, y = t.point()
                rect = Rect(x - POINT_BOX, y - POINT_BOX, x + POINT_BOX, y + POINT_BOX)
            else:
                continue
            try:
                return {"picture": self.checks.picture(self.seen(scope, t), rect)}
            except Exception:  # the question still goes out, in words
                return {}
        return {}

    def _check_background(self, lease_id: str, client: str, scope, windows: tuple[int, ...] = (),
                          read_only: bool = False) -> None:
        """Stop check between steps of background work. A panic, revoke or operator pause stops it. The
        person using the PC does not, unless they are or were in the agent's own window."""
        lease = self.leases.check(lease_id, client, human_ok=True)
        if read_only:
            return
        self._require_in_view(scope, windows)
        if not self._yields():
            return
        presence = lease.meta.get("presence")
        if presence.here(windows) if presence else (  # without a watch any input of theirs counts
                self.leases.human_paused() and self._scope_in_front(scope)):
            raise PersonActive("the person is working in this window, so the agent stopped. Look first (observe, find, "
                               "read or screenshot) before you go on")
        if presence:
            self._must_look(presence, windows, "the agent stopped")

    def _require_in_view(self, scope, windows: tuple[int, ...] = ()) -> None:
        """A window on another desktop is worked in only where the person's screen stays as it is. windows: those that
        an action is for."""
        if (binding := getattr(scope, "binding", None)) is None:
            if any(map(self.checks.elsewhere, windows)):
                raise OtherDesktop("your scope is the screen, which doesn't show it now")
            return
        if not self.checks.elsewhere(binding.hwnd):
            return
        if self.checks.shows_pages(binding.hwnd):
            raise OtherDesktop("a browser's picture stands still there, and it switches their screen when it is used")
        if self.checks.jumped(binding.hwnd):
            raise OtherDesktop("this app comes in front by itself, which switches their screen")

    def _rest(self, token: str, lease_id: str, scope, seconds: float) -> None:
        """Between two looks of a step that waits for something: the others have the turn, and then it is checked again
        whether the agent may still look."""
        with self.turn.given():
            time.sleep(seconds)
        self.check_config()
        client = self.registry.authenticate(token)
        lease = self.leases.check(lease_id, client.name, human_ok=True)
        self.leases.heartbeat_unchecked(lease_id, client.name)
        scope.check_alive()
        self.checks.desktop()
        self._require_in_view(scope)
        if binding := getattr(scope, "binding", None):
            self.lease_limits(client.name, lease.meta.get("session_limits", Limits())).check_process(
                binding.process, "the scope's window")

    def _facts(self, scope, target: Target | None, to_target: Target | None, action: str,
               read_label: bool = False) -> dict:
        """What an approval is about, read from the screen now: each target bound afresh (its window,
        process, place, name, type and password state), what a press is judged by besides (_press_reason; the
        text on screen when read_label), and the focused control where keys go. Two reads are compared, not shown."""
        out: dict = {}
        for key, t in (("target", target), ("to", to_target)):
            if t is None:
                continue
            fresh = self._bind(scope, t, action)
            f = {**fresh.describe(), "pid": fresh.pid, "hwnd": fresh.hwnd, "password": fresh.is_password}
            under = self._under(scope, action, fresh)
            f["under"], f["pressed"] = under.get("name", ""), under.get("pressed", [])
            if read_label and self._is_judged_by_label(action, fresh):
                try:
                    # The best reading. The others can differ from picture to picture.
                    f["label"] = self.checks.label_at(self.seen(scope, fresh), *fresh.point()).split("\n")[0]
                except Exception:  # unreadable both times compares equal; once is a change
                    f["label"] = None
            out[key] = f
        if action in KEYBOARD_ACTIONS and (target is None or action == "hotkey"):
            focus = self.checks.scope_focus(scope) or {}
            out["focus"] = {k: focus.get(k) for k in ("hwnd", "pid", "name", "type", "password")}
        return out

    def check_config(self) -> None:
        """Settings, phone or client files changed since the person accepted them: a narrowing change is
        taken, a widening one pauses every agent until the person answers on screen."""
        g = self.config_guard
        if g is not None and g.check():
            raise Paused("driving is paused: Overshoulder's settings changed and the person is being asked "
                         "whether to keep the change")

    def _gate(self, token: str, lease_id: str, client_name: str, scope, action: str, read_only: bool,
              targets: list[Target], approved: dict | None = None,
              bound: tuple[Target | None, Target | None] = (None, None), focused: bool = False,
              windows: tuple[int, ...] = ()) -> None:
        """Every check that can change while an action runs, made again right before a driver call that
        changes something (perform calls params["gate"]): a panic, revoke or pause; the client's token;
        the person's limits as they are now; the scope and the desktop; Overshoulder's own windows. A call
        already handed to Windows cannot be taken back; this narrows the window, it does not close it.
        focused: the target has got the focus since it was approved, and the app may have scrolled to it."""
        self._check_background(lease_id, client_name, scope, windows, read_only)
        self.check_config()
        if self.registry.authenticate(token).name != client_name:
            raise Unauthorized("the client's token changed while the action ran")
        lim = self.lease_limits(client_name, self.leases.check(lease_id, client_name, human_ok=True)
                                .meta.get("session_limits", Limits()))
        if not read_only:
            lim.check_action(action)
        for t in targets:
            self._check_target_processes(lim, scope, t)
            self._require_unprotected_target(t)
        scope.check_alive()
        self.checks.desktop()
        if approved is not None:
            if time.monotonic() - approved["at"] > APPROVAL_TTL_S:
                raise TargetChanged(f"the approval is more than {APPROVAL_TTL_S:.0f} s old; act again to ask anew")
            if focused:
                bound = tuple(t and replace(t, rect=None) for t in bound)
            _same_as_approved(approved["facts"], self._facts(scope, *bound, action), moved=focused)
        self._check_background(lease_id, client_name, scope, windows, read_only)  # all that can take a while

    def _scope_in_front(self, scope) -> bool:
        fg = self.checks.foreground()
        try:
            return bool(fg) and scope.owns_window(self.checks.root_of(fg) or fg)
        except Exception:
            return False

    def _borrow(self, scope, action: str, target: Target | None, lease_id: str, client: str,
                to_target: Target | None = None, keys: tuple[dict, str] | None = None,
                judge: Callable[[], None] | None = None, stop: Callable[[], None] = lambda: None,
                gate: Callable[[], None] = lambda: None) -> Borrow:
        """Open a Borrow of the person's mouse and keyboard for one action. keys: for one that presses keys, its
        params and what the person was asked about it. judge: for one of the mouse, checks after a wait for the
        person that it still hits what it was judged by. stop: raises if they were in the agent's window meanwhile.
        gate: every check that can change while it waits, made before a window comes in front."""
        s = self._borrow_settings(action)
        self._require_beside(scope)

        def borrow(saved, waited: float) -> Borrow:
            return Borrow(self, scope, action, target, lease_id, client, s.input_mode, saved, waited, to_target, keys)

        b, kept = None, self._kept.get(lease_id)
        if kept is not None and s.input_mode == "borrow" and self._untouched_since(kept[1]) and not self._is_asking():
            # The agent's window is still in front from its last step and the person has not touched
            # anything since: carry on, and later give back the window they had before. The new watch
            # opens before the kept one ends, so that no key of theirs slips in between.
            b = borrow(kept[0].saved, 0.0)
            if self._kept.pop(lease_id, None) is not kept:  # they came back just now, and have their window
                b.saved = None
                b.__exit__(None, None, None)
                b = None
        if b is None:
            self._give_back(lease_id, moved=True)
            begun = time.monotonic()
            waited = again = self._wait_for_person(lease_id, client, begun)
            while judge is not None and again > WAITED_S:
                judge()
                again = self._wait_for_person(lease_id, client, begun)  # that took a moment, and they may be back
                waited += again
            s = self._borrow_settings(action)
            b = borrow(self.checks.desk_state() if s.input_mode == "borrow" else None, waited)
        try:
            if not getattr(b.watch, "ok", False):
                # Without its hooks nothing would notice the person taking the mouse back mid-action.
                raise NeedsRealInput(
                    "the watch for the person's own mouse and keyboard could not start, so their input is not "
                    "borrowed. Use a ref with invoke, select or set_value, or method='background'")
            gate()
            self._require_beside(scope)  # they may have moved it while this waited for them
            if b.saved is not None:
                self.lent.note(b.saved, b.front, target.point() if action == "drag" and target else None)
            b.report["brought_forward"] = self._bring_scope_forward(scope, target)
            b.abort()  # that can take a while, and they may be back
            stop()
            fg = self.checks.foreground()
            b.front = (self.checks.root_of(fg) or fg) if fg else 0
        except BaseException:
            b.__exit__(None, None, None)
            raise
        return b

    def _require_beside(self, scope) -> None:
        """The person's mouse and keyboard are for a window on the desktop that they are on."""
        if (binding := getattr(scope, "binding", None)) is not None and self.checks.elsewhere(binding.hwnd):
            raise NeedsRealInput("this window is on another desktop, and with the person's mouse or keyboard their "
                                 "screen would switch there. Use a ref with invoke, select or set_value instead, or "
                                 "ask them to move the window to the desktop they are on")

    def _borrow_settings(self, action: str):
        """The person's settings as they are now. Raises if these don't let an agent have their input for this."""
        s = self.settings_source()
        if s.input_mode == "never":
            raise NeedsRealInput(
                "this needs the person's mouse or keyboard, and their input mode is 'never' (agents work in the "
                "background only). Use a ref with invoke, select or set_value instead, or ask the person to do "
                "this step and wait_for() it")
        if action == "activate" and s.input_mode != "full":
            raise NeedsRealInput(
                "activate keeps a window in front, which needs input mode 'full'. In 'borrow' mode an action "
                "that needs real input brings the window forward by itself and gives the foreground back")
        return s

    def _untouched_since(self, t: float) -> bool:
        # Strict: with a coarse clock no time may have passed, and idle 0 then means "just touched".
        return self.checks.person_idle_s() > time.monotonic() - t

    def _keep(self, b: Borrow) -> None:
        """Leave what the agent opened in front for its next step. The person's window goes back when they do
        anything, when the lease ends, or after KEEP_MAX_S."""
        kept = self._kept[b.lease_id] = (b, time.monotonic())
        # A key they press is delivered when this has returned, so it reaches their own window. The watch opens
        # here, before that of the borrow ends, so that none slips in between.
        watch = self.checks.person_watch(lambda: self._they_are_back(b.lease_id, kept, watch))
        watch.__enter__()
        threading.Thread(target=self._watch_kept, args=(b.lease_id, kept, watch), name="kept-window",
                         daemon=True).start()

    def _they_are_back(self, lease_id: str, kept: tuple[Borrow, float], watch) -> None:
        """Give the kept window back, but not when they pressed a mouse button: raising another window now would put
        that one under a press that was aimed at what they see."""
        if watch.pressed is None:
            self._give_back(lease_id, watch.moved)
        elif self._kept.get(lease_id) is kept:
            self._kept.pop(lease_id, None)
            self.lent.clear()

    def _watch_kept(self, lease_id: str, kept: tuple[Borrow, float], watch) -> None:
        try:
            while self._kept.get(lease_id) is kept:
                if (watch.seen or not watch.ok or self.leases.get(lease_id) is None
                        or time.monotonic() - kept[1] > KEEP_MAX_S):
                    self._they_are_back(lease_id, kept, watch)
                time.sleep(0.02)
        finally:
            watch.__exit__(None, None, None)

    def _give_back(self, lease_id: str, moved: bool = False) -> None:
        """Put back what a kept borrow of this lease took from the person. Whoever comes while that goes on waits
        until it is done: it may be a key they press. An agent's borrow waits longer (_others_in_front)."""
        this = object()
        self._going_back.add(this)
        mine = wait_answering(lambda: self._returning.acquire(blocking=False))
        try:
            kept = self._kept.pop(lease_id, None)
            if kept is not None:
                kept[0].give_back(moved)
                self.lent.clear()
        finally:
            if mine:
                self._returning.release()
            self._going_back.discard(this)

    def _wait_for_person(self, lease_id: str, client: str, begun: float) -> float:
        """Wait until the person's input may be used: no human-input pause, no question they may be about to answer, no
        other agent with a menu open in front and, in "borrow" mode, idle for s.borrow_idle_s. Gives up human_wait_s
        after begun. Returns the seconds waited. Meanwhile other agents have their turn."""
        t0 = time.monotonic()
        while True:
            self.leases.check(lease_id, client, human_ok=True)  # a panic or operator pause stops it at once
            s, human = self.settings_source(), self.leases.human_paused()
            idle = self.checks.person_idle_s()
            taken = "a question to the person is open" if self._is_asking() else self._others_in_front(lease_id)
            if not human and not taken and (s.input_mode != "borrow" or idle >= s.borrow_idle_s):
                return time.monotonic() - t0
            if time.monotonic() - begun >= self.human_wait_s:
                if taken and not human:
                    raise PersonActive(f"{taken}, so the person's mouse and keyboard are not free; retry later")
                if s.input_mode == "borrow":
                    raise PersonActive(
                        f"the person is using the PC (last input {idle:.1f}s ago). Input mode 'borrow' waits for "
                        f"{s.borrow_idle_s}s without input and gave up after {self.human_wait_s:g}s; retry later")
                raise Paused(f"driving is paused: {HUMAN_PAUSE}")
            with self.turn.given():
                time.sleep(0.25)
            self.leases.heartbeat_unchecked(lease_id, client)

    def _others_in_front(self, lease_id: str) -> str:
        """Why the front is taken, if another agent keeps something open there for its next step. Its window goes back
        after KEEP_FOR_OTHERS_S when an agent waits for that."""
        for other, (_, at) in list(self._kept.items()):
            if other != lease_id:
                if time.monotonic() - at < KEEP_FOR_OTHERS_S:
                    return "another agent has a menu or dialog open in front"
                self._give_back(other)
        return "the person's own window is just going back in front" if self._going_back else ""

    def _bring_scope_forward(self, scope, target: Target | None) -> bool:
        """Put the scope's window (or the target's dialog) in front for real input. A screen scope acts
        where the person approved, in place."""
        binding = getattr(scope, "binding", None)
        if binding is None or self._scope_in_front(scope) and not self.checks.unseen(binding.hwnd):
            return False
        self.checks.bring_forward(target.hwnd if target is not None and target.hwnd else binding.hwnd)
        return True

    def _allow_real_input(self, scope, action: str, target: Target | None,
                          to_target: Target | None = None, keys: tuple[dict, str] | None = None) -> int | None:
        """Checks before the person's real mouse/keyboard is used. Returns the in-scope foreground for keys.
        A drag's drop point is checked like its start: the window really under it must be in scope, and the
        one the target was judged in, not a dialog or another app that covers it. Now that the control with the
        focus is known for certain, keys must not press one the person has to be asked about and was not."""
        fg = None
        if action in KEYBOARD_ACTIONS:
            fg = self.checks.foreground_in_scope(scope)
            self._require_unprotected(fg)
            # Checked with or without a target: by now the target has been focused, and focus may have
            # landed somewhere else.
            focused = self.checks.focused_element()
            if action == "type":
                policy.require_not_password("type", None if focused is None else focused["password"])
            if keys is not None and focused is not None:
                params, asked = keys
                why = self._keys_reason(scope, action, params, None, {**focused, "hwnd": fg})
                if why and why not in asked:
                    raise ApprovalRequired(f"{why}: the person has to be asked about that, so press it by its ref, "
                                           "with invoke or click")
        for t in (target, to_target):
            if action in MOUSE_ACTIONS and t is not None:
                hit = self.checks.window_at_point(scope, *t.point())
                if t.hwnd and hit != (self.checks.root_of(t.hwnd) or t.hwnd):
                    raise TargetStale(f"another window ({hit:#x}) covers the target, so a real click would land "
                                      "on that one; observe again, and deal with it first")
                self._require_unprotected(hit)
                self.checks.not_elevated(self.checks.pid_of(hit))
        return fg

    def _allow_background_target(self, scope, hwnd: int, typing: bool = False, menu_of: int = 0) -> None:
        """Checks before posting to / messaging a window: it must be the scope's, and not a password box. menu_of:
        or an open menu that shows an item of this window of the scope."""
        top = self.checks.root_of(hwnd) or hwnd
        if not scope.owns_window(top) and not (menu_of and scope.owns_window(menu_of)
                                               and self.checks.is_menu_of(top, menu_of)):
            raise sc.OutOfScope(f"window {hwnd:#x} is not in scope")
        self._require_unprotected(top)
        self.checks.not_elevated(self.checks.pid_of(hwnd))
        if typing and self.checks.is_password_window(hwnd):
            raise Denied("that window is a password field; agents never type into it")

    def _require_unprotected(self, hwnd: int) -> None:
        if hwnd and self.checks.pid_of(hwnd) in self.protected_pids:
            raise Denied("that window belongs to Overshoulder itself; agents never drive it")

    def _require_unprotected_target(self, target: Target) -> None:
        """The target's own process and its window's, so UI Automation patterns are covered as well as
        input and window messages."""
        if target.pid and target.pid in self.protected_pids:
            raise Denied("that control belongs to Overshoulder itself; agents never drive it")
        if target.hwnd:
            self._require_unprotected(self.checks.root_of(target.hwnd) or target.hwnd)

    def protect_pid(self, pid: int) -> None:
        self.protected_pids.add(pid)

    def _bind(self, scope, target: Target, action: str = "") -> Target:
        if target.revalidate is not None:
            fresh = target.revalidate()
            if fresh is None:
                raise TargetStale(f"target {target.describe()} is gone")
            if target.rect and fresh.rect and fresh.rect != target.rect:
                raise TargetStale(f"target moved from {target.rect} to {fresh.rect}; observe again")
            target = replace(fresh, revalidate=target.revalidate)
        binding = getattr(scope, "binding", None)
        if target.kind == "point" and binding is not None:
            # From here on the point means this window: it is the one judged, shown and clicked, and a dialog
            # that opens over the point after an approval counts as a change.
            target = replace(target, hwnd=self._point_window(scope, target))
        elif target.kind != "element" and binding is None:
            self._not_theirs(self._point_window(scope, target))
        if target.hwnd and not scope.owns_window(target.hwnd):
            raise sc.OutOfScope(f"target window {target.hwnd:#x} is not in scope")
        self._require_unprotected_target(target)
        if target.kind == "element" and (target.rect is None or target.rect.empty) and action in MOUSE_ACTIONS:
            raise sc.OutOfScope("the element has no visible area to click; use invoke, select or type instead")
        if target.kind == "element" and (target.rect is None or target.rect.empty):
            # Hidden but real inputs (e.g. Chromium's editor textarea) have no area; nothing is clicked,
            # and the element's window was just checked to be in scope.
            if not target.hwnd:
                raise sc.OutOfScope("element has no area and no window to check against the scope")
            return target
        x, y = target.point()
        if target.hwnd and binding is not None and target.hwnd != binding.hwnd \
                and w.frame_bounds(target.hwnd).contains(x, y):
            return target  # a dialog may sit outside the frame of the window that owns it
        sc.require_point(scope, x, y)  # also a list that hangs out of the dialog it was opened in
        return target


def _without_labels(facts: dict) -> dict:
    """facts without the OCR text at points: read once after approval, not at every gate."""
    return {k: {kk: vv for kk, vv in v.items() if kk != "label"} for k, v in facts.items()}


def _same_as_approved(approved: dict, now: dict, moved: bool = False) -> None:
    """Refuse when what the action would do now differs from what the person approved. Labels are
    compared only when both reads have them. moved: a control may be in another place."""
    if set(approved) != set(now):
        raise TargetChanged("what the action is aimed at changed since it was approved; observe again")
    for key, was in approved.items():
        is_ = now[key]
        for field_name in set(was) | set(is_):
            if field_name == "label" and (field_name not in was or field_name not in is_) \
                    or field_name == "rect" and moved:
                continue
            if was.get(field_name) != is_.get(field_name):
                what = {"target": "the target", "to": "the drop point", "focus": "the focused control"}[key]
                raise TargetChanged(f"{what} changed ({field_name}) while the approval was pending, so the "
                                    "approved action was not done; observe again and act again to ask anew")


def _view_of(scope, target: Target) -> str:
    """Which of the app's windows holds the target, as its profile names them (learn.view_id)."""
    binding = getattr(scope, "binding", None)
    main = binding is None or not target.hwnd or target.hwnd == binding.hwnd
    return learn.view_id(main, "" if main else w.class_name(target.hwnd))


def _redact_text(params: dict) -> dict:
    """Replace typed text, and expectations that would echo it, with their length."""
    out = dict(params)
    for k in TEXT_PARAMS:
        if isinstance(out.get(k), str):
            out[k] = {"redacted": True, "len": len(out[k])}
    if isinstance(out.get("expect"), dict):
        out["expect"] = {k: ({"redacted": True, "len": len(v)} if isinstance(v, str) else v)
                         for k, v in out["expect"].items()}
    return out


def _loggable(verdict: dict, log_text: bool) -> dict:
    if log_text or "readback" not in verdict:
        return verdict
    return {**verdict, "readback": "redacted"}


def _current_settings():
    from overshoulder import settings as st  # imported late: settings imports this package's clients module
    return st.load_or_default()


def gateway_for_tests(tmp: Path, **kw) -> Gateway:
    """A gateway with an isolated registry and log. CI runners are elevated, so tests opt out of that
    refusal unless they pass allow_elevated=False. The input mode is "full" so tests depend neither on
    this PC's settings nor on someone touching the mouse; input-mode tests pass settings_source."""
    from overshoulder import settings as st
    reg = ClientRegistry(tmp / "clients.json")
    kw.setdefault("allow_elevated", True)
    kw.setdefault("settings_source", lambda: st.Settings(input_mode="full"))
    kw.setdefault("profiles", ProfileStore(tmp))
    return Gateway(registry=reg, log=ActionLog(tmp / "actions.jsonl"), **kw)
