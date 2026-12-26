"""The watchdog: the person's side of the desk. A separate process the MCP server cannot stop.

- Panic hotkey (Ctrl+Alt+P by default): revokes every lease and pauses until an operator resumes. It
  is sent again until the gateway takes it.
- A sign of life to the gateway four times a second, which says whether that key works. Without it the gateway
  stops the agents.
- A mouse button that an agent holds down for a drag is let go of if the gateway dies meanwhile.
- Physical mouse or keyboard input while an agent holds a scope pauses the agent's use of the
  person's real input (background work in the agent's own window goes on); it resumes by itself after
  a few idle seconds. Low-level hooks tell physical from injected input (LLKHF_INJECTED/LLMHF_INJECTED),
  so the agent's own SendInput never trips it.
- An outline around each agent's window, in the agent's colour (amber while it waits for the person, red
  while it is stopped), and the agent's own pointer where it last acted, so the person can see what the
  agent does in the background without it ever touching their cursor. Both lie right over that window,
  let clicks through and are excluded from screen capture, so they never appear in recordings.

It talks to the daemon over the operator endpoints. Its sign of life carries its pid, so that agents can
never click or type into its windows.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wt
import http.client
import json
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from overshoulder import __version__, brand  # noqa: E402
from overshoulder.driver import overlay  # noqa: E402
from overshoulder.gateway.lease import HUMAN_PAUSE as HUMAN_REASON  # noqa: E402

# -- decisions (pure, unit-tested) ---------------------------------------------------------------

@dataclass
class WatchdogState:
    idle_resume_s: float = 5.0
    last_physical: float = 0.0

    def on_physical_input(self, now: float) -> None:
        self.last_physical = now

    def decide(self, now: float, status: dict | None) -> str | None:
        """Return "pause", "resume" or None for the current daemon status. Both are about the watchdog's own
        pause, which may stand beside a panic or an operator's; those are not touched."""
        if not status:
            return None
        paused = status.get("paused")
        recent = now - self.last_physical < self.idle_resume_s
        if paused == HUMAN_REASON or "human" in (status.get("pauses") or ()):
            return None if recent else "resume"
        return "pause" if agents_in(status) and not paused and recent else None


class Panic:
    """The panic key's press on its way to the gateway: sent again until the gateway has taken it, so one
    that is starting, or too busy to answer, still gets it."""

    def __init__(self, send, hotkey: str, retry_s: float = 0.5):
        self._send, self._reason, self._retry_s = send, f"panic hotkey {hotkey}", retry_s
        self._pressed = threading.Event()
        threading.Thread(target=self._run, name="overshoulder-panic", daemon=True).start()

    def press(self) -> None:
        self._pressed.set()

    def _run(self) -> None:
        while True:
            self._pressed.wait()
            self._pressed.clear()  # a press from here on is sent on its own
            while not self._taken():
                time.sleep(self._retry_s)

    def _taken(self) -> bool:
        try:
            return bool((self._send(self._reason) or {}).get("ok"))
        except Exception:  # whatever came back: without this thread the key would do nothing from then on
            return False


POINTER_SHOW_S = 8.0  # the agent's pointer fades out this long after its last action


def agents_in(status: dict | None) -> dict[int, dict]:
    """The agents that work now, by the place each has. A gateway of 0.1 has at most one."""
    status = status or {}
    if "agents" in status:
        return {a["place"]: a for a in status["agents"]}
    return {0: {**status["active"], "pointer": status.get("pointer")}} if status.get("active") else {}


def pointer_target(agent: dict | None, now: float) -> tuple[int, int] | None:
    """Where to draw an agent's pointer: the point of its last action, for a while."""
    p = (agent or {}).get("pointer")
    if not p or now - p.get("at", 0) > POINTER_SHOW_S:
        return None
    return int(p["x"]), int(p["y"])


def outline_colour(agent: dict, status: dict) -> str:
    """The agent's own colour while it works. Amber while it waits for the person, red while it is stopped."""
    state = agent.get("state")
    if state is None:  # from a gateway of 0.1
        paused = status.get("paused")
        state = "works" if not paused else "waits" if paused == HUMAN_REASON else "stopped"
    if state in ("waits", "stopped"):
        return brand.PAUSED_AMBER if state == "waits" else brand.STOP_RED
    return brand.agent_colour(agent.get("place", 0))


def is_shown(agent: dict) -> bool:
    """Whether to draw an agent now: not on a window that is the person's, nor on one that can't be seen, and of the
    agents that share one only the one that acts."""
    hwnd = (agent.get("scope") or {}).get("hwnd")
    return agent.get("outlined", True) and (not hwnd or overlay.on_screen(hwnd))


# -- daemon client -------------------------------------------------------------------------------

# Calls to the gateway on this PC go straight to it: a proxy may not reach it, and would be handed the operator key.
no_proxy = urllib.request.build_opener(urllib.request.ProxyHandler({}))


OLD_GATEWAY_BEAT_S = 10.0  # between the signs of life to a gateway too old to take one: it logs each it refuses


def other_version(version: str | None) -> str:
    """What the person is told when the gateway that runs is not of this version. 0.1.0 names none."""
    return (f"the gateway that runs is {f'version {version}' if version else 'an older version'}, and this is "
            f"{__version__}. `overshoulder autostart install` restarts both programs; if you started them yourself, "
            "stop and start `overshoulder serve` and `overshoulder watchdog`")


class Operator:
    def __init__(self, port: int, key: str):
        self.base = f"http://127.0.0.1:{port}/operator"
        self.key = key
        self._beat_at = 0.0  # when a gateway too old to take a sign of life is sent the next one; 0: none runs

    def _req(self, path: str, body: dict | None = None, method: str = "POST") -> dict | None:
        data = json.dumps(body or {}).encode() if method == "POST" else None
        req = urllib.request.Request(f"{self.base}/{path}", data=data, method=method,
                                     headers={"x-overshoulder-operator": self.key,
                                              "content-type": "application/json"})
        try:
            with no_proxy.open(req, timeout=3) as r:
                out = json.loads(r.read())
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
            return None  # daemon down or restarting; the next poll retries
        return out if isinstance(out, dict) else None  # another program answers on the gateway's port

    def beat(self, state: dict) -> dict | None:
        """Send the sign of life; returns the gateway's status. One from before the sign of life knows only status,
        without a version in it. A newer one that starts in its place shows by its version and gets the next beat."""
        now = time.monotonic()
        if now >= self._beat_at:
            if status := (self._req("beat", {**state, "pid": os.getpid()}) or {}).get("status"):
                self._beat_at = 0.0
                return status
        status = self._req("status", method="GET")
        if status and "version" in status:
            self._beat_at = 0.0
        elif status and now >= self._beat_at:
            if not self._beat_at:
                print(f"watchdog: {other_version(None)}", flush=True)
            self._beat_at = now + OLD_GATEWAY_BEAT_S
        return status

    def panic(self, reason: str) -> dict | None:
        return self._req("panic", {"reason": reason})

    def pause(self) -> dict | None:
        return self._req("pause", {"reason": HUMAN_REASON})

    def resume_human(self) -> dict | None:
        return self._req("resume", {"only_if": HUMAN_REASON})


# -- low-level hooks and hotkey (runs on its own thread with a message loop) ----------------------

from overshoulder.driver import windows as w  # noqa: E402
from overshoulder.driver.input import click_inputs, is_ours, send  # noqa: E402
from overshoulder.driver.person import (  # noqa: E402,F401  (re-exported for tests)
    HOOKPROC,
    KBDLLHOOKSTRUCT,
    MSLLHOOKSTRUCT,
    WH_KEYBOARD_LL,
    WH_MOUSE_LL,
    physical_key,
    physical_mouse,
)

WM_HOTKEY, WM_TIMER, WM_QUIT = 0x0312, 0x0113, 0x0012
WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0201, 0x0202
DEFAULT_HOTKEY = "ctrl+alt+p"
TICK_MS = 250
MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_NOREPEAT = 0x1, 0x2, 0x4, 0x4000

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32


def parse_hotkey(spec: str) -> tuple[int, int]:
    """The modifiers and the key for RegisterHotKey, or ValueError for a combination it can't take whole."""
    from overshoulder.driver.input import vk_for
    cannot = ValueError(f"panic hotkey {spec!r} can't be used: it needs a modifier (any of ctrl, alt and shift) "
                        "and one other key, and not the Windows key")
    mods, vk = 0, None
    for part in spec.lower().split("+"):
        part = part.strip()
        if part in ("ctrl", "control"):
            mods |= MOD_CONTROL
        elif part == "alt":
            mods |= MOD_ALT
        elif part == "shift":
            mods |= MOD_SHIFT
        elif part == "win" or vk is not None:
            raise cannot
        else:
            vk = vk_for(part)
    if vk is None or not mods:
        raise cannot
    return mods | MOD_NOREPEAT, vk


def _put_back(x: int, y: int) -> None:
    """Let go of the button where the drag began, so that nothing is dropped where it had got to."""
    move, _down, up = click_inputs(x, y)
    send([move, up])


class HeldButton:
    """The person's mouse button while an agent holds it down for a drag. If the gateway dies on the way, nobody is
    left to let go of it, and whatever they do next drags something. So that is done from here."""

    def __init__(self, let_go=_put_back, running=w.is_running):
        self._let_go, self._running = let_go, running
        self.gateway = 0  # its process, from its last answer to a sign of life; only it drags
        self._held: tuple[int, int, int] | None = None  # the gateway that pressed it, and where

    def saw(self, message: int, x: int, y: int, extra_info: int) -> None:
        """A mouse event, of the agent's or anyone else's. Only the left button drags."""
        if message in (WM_LBUTTONDOWN, WM_LBUTTONUP):  # up again, or pressed, perhaps by the person themselves
            ours = message == WM_LBUTTONDOWN and is_ours(extra_info) and self.gateway
            self._held = (self.gateway, x, y) if ours else None

    def look(self) -> None:
        if self._held is None or self._running(self._held[0]):
            return
        try:
            self._let_go(*self._held[1:])
        except Exception as e:  # as while the PC is locked. The panic key is on this thread, so nothing may end it
            _say(f"could not let go of the mouse button yet: {e}")
            return
        self._held = None
        _say("let go of the mouse button that an agent's drag had left down")


def _say(text: str) -> None:
    with contextlib.suppress(Exception):  # nobody may be there to read it
        print(f"watchdog: {text}", flush=True)


class PanicKey:
    """The panic key, and the hooks that see the person's input, on a thread of their own. While another program
    holds the key it is tried again every TICK_MS. The callbacks must return quickly."""

    def __init__(self, hotkey: str, on_panic, on_physical):
        self.hotkey, self.on_panic, self.on_physical = hotkey, on_panic, on_physical
        self.button = HeldButton()
        self._mods, self._vk = parse_hotkey(hotkey)
        self.held = False
        self._ran = time.monotonic()  # when the thread last came round
        self._tid = 0
        self._thread = threading.Thread(target=self._run, name="overshoulder-panic-key", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        if self._tid:
            user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
        self._thread.join(2)

    def state(self) -> dict:
        """What the gateway is told: the key, whether it is ours, and how long ago the thread last ran."""
        return {"hotkey": self.hotkey, "held": self.held, "age_s": round(time.monotonic() - self._ran, 2)}

    def _take(self) -> None:
        held = bool(user32.RegisterHotKey(None, 1, self._mods, self._vk))
        if held != self.held or not self._tid:
            _say(f"panic hotkey {self.hotkey} " + ("is ready" if held else
                 "is held by another program, so agents are stopped; trying again"))
        self.held = held

    def _run(self) -> None:
        def hook(is_physical, look=None):
            @HOOKPROC
            def proc(n, w, l_):
                if n == 0:
                    if look:
                        look(w, l_)
                    if is_physical(l_):
                        self.on_physical()
                return user32.CallNextHookEx(None, n, w, l_)
            return proc

        def button(message, lparam) -> None:
            m = ctypes.cast(lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
            self.button.saw(message, m.pt.x, m.pt.y, m.dwExtraInfo)

        keys, mouse = hook(physical_key), hook(physical_mouse, button)
        hmod = kernel32.GetModuleHandleW(None)
        hooks = [user32.SetWindowsHookExW(WH_KEYBOARD_LL, keys, hmod, 0),
                 user32.SetWindowsHookExW(WH_MOUSE_LL, mouse, hmod, 0)]
        if not all(hooks):
            _say("could not install input hooks")
        self._take()
        self._tid = kernel32.GetCurrentThreadId()
        user32.SetTimer(None, 0, TICK_MS, None)
        msg = wt.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                self._ran = time.monotonic()
                if msg.message == WM_HOTKEY:
                    self.on_panic()
                elif msg.message == WM_TIMER:
                    self.button.look()
                    if not self.held:
                        self._take()
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self.held = False
            user32.UnregisterHotKey(None, 1)
            for h in hooks:
                user32.UnhookWindowsHookEx(h)


# -- outline overlay (tkinter, main thread) -------------------------------------------------------

GWL_EXSTYLE = -20
WS_EX_LAYERED, WS_EX_TRANSPARENT = 0x80000, 0x20
WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = 0x80, 0x8000000
KEY = "#ff00fe"  # transparent colour key
BORDER = 4
POINTER_SIZE = 40
POINTER_SHAPE = [(0, 0), (0, 17), (4.5, 13), (7.5, 20), (10, 19), (7, 12), (13, 12)]


def _hwnd(tk_window) -> int:
    return user32.GetParent(tk_window.winfo_id()) or tk_window.winfo_id()


def _click_through(tk_window) -> None:
    hwnd = _hwnd(tk_window)
    style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW
                          | WS_EX_NOACTIVATE)
    overlay.claim(hwnd)


class OnScreen:
    """What the person sees of one agent, in its colour: an outline around its window, and its pointer where it last
    acted. Both let clicks through and are left out of screenshots. They lie right over that window, so what covers it
    covers them."""

    def __init__(self, root, place: int = 0):
        import tkinter as tk
        self.root = root
        self.frame, self.canvas = self._window(tk)
        self.canvas.pack(fill="both", expand=True)
        self.geom: str | None = None
        # A small window whose top-left pixel is the arrow's tip.
        self.pointer, canvas = self._window(tk, width=POINTER_SIZE, height=POINTER_SIZE)
        canvas.pack()
        canvas.create_polygon([c * 1.6 + 2 for xy in POINTER_SHAPE for c in xy], fill=brand.agent_colour(place),
                              outline="white", width=2)
        self.pointer.geometry(f"{POINTER_SIZE}x{POINTER_SIZE}+0+0")
        self.at = self.start = self.to = None  # where the pointer is, and what it glides from and to
        self.step, self.gliding = 0, False
        for window in (self.frame, self.pointer):
            window.withdraw()
            window.update_idletasks()
            _click_through(window)

    def _window(self, tk, **size):
        window = tk.Toplevel(self.root)
        window.overrideredirect(True)
        window.configure(bg=KEY)
        window.attributes("-transparentcolor", KEY)
        return window, tk.Canvas(window, bg=KEY, highlightthickness=0, **size)

    def draw(self, agent: dict | None, status: dict) -> None:
        agent = agent if agent and is_shown(agent) else {}
        self._draw_outline(agent.get("bounds"), outline_colour(agent, status))
        self._draw_pointer(pointer_target(agent, time.time()))
        target = (agent.get("scope") or {}).get("hwnd") or 0
        for window, shown in ((self.frame, self.geom), (self.pointer, self.at)):
            if shown is not None:
                overlay.put_over(_hwnd(window), target)

    def _draw_outline(self, bounds, colour: str) -> None:
        if not bounds:
            if self.geom:
                self.frame.withdraw()
                self.geom = None
            return
        left, top, right, bottom = bounds
        x, y = left - BORDER - 1, top - BORDER - 1
        w, h = right - left + 2 * BORDER + 2, bottom - top + 2 * BORDER + 2
        geom = f"{w}x{h}+{x}+{y}"
        if geom != self.geom:
            self.frame.geometry(geom)
            self.frame.deiconify()
            _click_through(self.frame)
            self.geom = geom
        self.canvas.delete("all")
        # Drawn just outside the scope, so even a capture that ignored the affinity flag would miss it.
        self.canvas.create_rectangle(BORDER // 2, BORDER // 2, w - BORDER // 2, h - BORDER // 2,
                                     outline=colour, width=BORDER)

    def _draw_pointer(self, target: tuple[int, int] | None) -> None:
        if target is None:
            if self.at is not None:
                self.pointer.withdraw()
                self.at = self.to = None
        elif self.at is None:  # appears where the agent acts
            self.at = self.to = target
            self.pointer.geometry(f"+{target[0] - 2}+{target[1] - 2}")
            self.pointer.deiconify()
            _click_through(self.pointer)
        elif target != self.to:
            self.start, self.to, self.step = self.at, target, 0
            if not self.gliding:
                self.gliding = True
                self._glide()

    def _glide(self) -> None:
        """Move the pointer toward its target in a few frames, so the person can follow it."""
        if self.to is None:  # it was taken away meanwhile
            self.gliding = False
            return
        self.step += 1
        k = min(self.step / 6, 1.0)
        (sx, sy), (ex, ey) = self.start, self.to
        self.at = (round(sx + (ex - sx) * k), round(sy + (ey - sy) * k))
        self.pointer.geometry(f"+{self.at[0] - 2}+{self.at[1] - 2}")
        if k < 1.0:
            self.root.after(30, self._glide)
        else:
            self.gliding = False


def run(port: int | None = None, hotkey: str = DEFAULT_HOTKEY, idle_resume_s: float = 5.0) -> None:
    import tkinter as tk

    from overshoulder.driver import unseen
    from overshoulder.gateway.lent import LENT_FILE, give_back
    from overshoulder.server import DEFAULT_PORT, ensure_operator_key, operator_key_path

    op = Operator(port or DEFAULT_PORT, ensure_operator_key())
    state = WatchdogState(idle_resume_s=idle_resume_s)
    lock = threading.Lock()

    def on_physical():
        with lock:
            state.on_physical_input(time.monotonic())

    key = PanicKey(hotkey, Panic(op.panic, hotkey).press, on_physical)
    key.start()

    root = tk.Tk()
    root.withdraw()
    shown: dict[int, OnScreen] = {}  # by the agent's place
    lent = operator_key_path().parent / LENT_FILE

    def tidy_up():
        """What a gateway that has ended left behind."""
        if not w.is_running(key.button.gateway):
            for view in shown.values():
                view.draw(None, {})
        if give_back(lent, _put_back):
            _say("gave the person's window and pointer back, which an agent had when the gateway ended")

    def put_windows_back():
        """The windows that agents worked in unseen when a gateway ended. On a thread of its own, because an app may
        keep it waiting, and agents stop without the signs of life."""
        while True:
            try:
                if n := unseen.put_back():
                    _say(f"put {n} window(s) back as the person had them, in which agents worked unseen when the "
                         "gateway ended")
            except Exception as e:
                _say(f"could not put a window back yet: {e}")
            time.sleep(1.0)

    def poll():
        root.after(TICK_MS, poll)  # first, so that a fault below doesn't end the signs of life
        tidy_up()  # before the next call, which takes seconds to find that no gateway answers
        status = op.beat(key.state())
        key.button.gateway = (status or {}).get("pid") or key.button.gateway
        with lock:
            decision = state.decide(time.monotonic(), status)
        if decision == "pause":
            op.pause()
        elif decision == "resume":
            op.resume_human()
        agents = agents_in(status)
        for place in agents.keys() - shown.keys():
            shown[place] = OnScreen(root, place)
        for place, view in shown.items():
            view.draw(agents.get(place), status or {})

    print(f"watchdog: auto-pause on physical input; daemon port {port or DEFAULT_PORT}", flush=True)
    threading.Thread(target=put_windows_back, name="put-windows-back", daemon=True).start()
    root.after(TICK_MS, poll)
    root.mainloop()
