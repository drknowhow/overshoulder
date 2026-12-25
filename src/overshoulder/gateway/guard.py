"""The person's config, as they last accepted it, and a check on every change that gives agents more.

Three files decide what agents may do: settings.json (input mode, detection, vision), phone.json (where
approvals are answered) and clients.json (who holds a token, and with what grants and limits). Anything
running as the person can write them, so the gateway keeps the version the person accepted and compares
the files with it before each use.

- A change that only narrows what agents may do is accepted and logged.
- A change that widens it pauses every agent and asks the person in a box on their own screen. Yes keeps
  it; No puts the accepted version back. With no answer the files stay as they are, agents stay paused,
  and the question comes back until the person answers.
- The settings page goes through propose(), which asks before it writes.

The accepted versions are also saved to a file (`saved`), and a gateway that starts compares the files
with that copy, so stopping the gateway, changing the files and starting it again is asked about too. With
no readable saved copy (removed or damaged; an update leaves it as it is) the defaults count as accepted:
the person is asked about everything wider than them, and a No sets the files aside as `<name>.refused`.

A program that runs as the person can still rewrite the saved copy along with the files, or Overshoulder
itself; that needs Overshoulder installed where the person's own programs can't write (README, "What this
does not protect against").
"""

from __future__ import annotations

import base64
import binascii
import json
import threading
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from overshoulder.approvals import _short

CONFIG_PAUSE = "settings changed outside Overshoulder; waiting for the person to accept them on screen"
# Seconds between a question that got no answer and the next one.
ASK_AGAIN_S = 5.0
# The question shows every change, for a Yes accepts them all: what the file holds is cut to NAME_CHARS each, and
# of each file the changes past MAX_CHANGES are counted. Only the client list can have that many.
NAME_CHARS = 80
MAX_CHANGES = 12

_INPUT_RANK = {"never": 0, "borrow": 1, "full": 2}
_GRANT_RANK = {"deny": 0, "approve": 1, "allow": 2}


def _settings_defaults() -> dict:
    from overshoulder.settings import Settings
    return asdict(Settings())


def _phone_defaults() -> dict:
    from overshoulder.phone import PhoneSettings
    return asdict(PhoneSettings())


def _name(value: object) -> str:
    """A name or value from a file, quoted."""
    return _short(repr(value), NAME_CHARS)


def _names(values) -> str:
    return ", ".join(_short(v, NAME_CHARS) for v in sorted(values))


def _allowed_builtin(limits: dict) -> set[str]:
    """What a client may use of the programs denied to every client. Anything else in its list does nothing, and must
    not push these out of the question."""
    from overshoulder.gateway.limits import BUILTIN_DENY, process_key
    return {process_key(p) for p in limits.get("allow_builtin") or []} & BUILTIN_DENY


def widened_settings(old: dict, new: dict) -> list[str]:
    from overshoulder.settings import WAIT_KINDS
    base = _settings_defaults()
    o, n = {**base, **old}, {**base, **new}
    out = []
    if _INPUT_RANK.get(n["input_mode"], 0) > _INPUT_RANK.get(o["input_mode"], 0):
        out.append(f"input mode {_short(o['input_mode'], NAME_CHARS)} -> {n['input_mode']}")
    if o["yield_window"] and not n["yield_window"]:
        out.append("agents go on while you are in their window")
    if o["show_badge"] and not n["show_badge"]:
        out.append("no badge on the agents' windows, so no button to take one over")
    if n["marks"] and not o["marks"]:
        out.append("agents may ask to draw marks on your screen")
    if n["agents_desktop"] and not o["agents_desktop"]:
        out.append('agents find the windows on the desktop "Agents"')
    if n["max_agents"] > o["max_agents"]:
        out.append(f"agents at the same time {o['max_agents']} -> {n['max_agents']}")
    if n["waits_enabled"] and not o["waits_enabled"]:
        out.append("detection switched on")
    added = (set(n["wait_kinds"] or []) - set(o["wait_kinds"] or [])) & set(WAIT_KINDS)
    if added:
        out.append(f"detection kinds added: {_names(added)}")
    ow, nw = set(o["wait_processes"] or []), set(n["wait_processes"] or [])
    if ow and (not nw or nw - ow):
        out.append("detection may watch more programs")
    if n["vision_mode"] != "off" and n["vision_mode"] != o["vision_mode"]:
        was, now = (_short(x["vision_mode"], NAME_CHARS) for x in (o, n))
        out.append(f"vision model {was} -> {now} (screenshots go to it)")
    elif n["vision_mode"] != "off" and any(n[k] != o[k] for k in (
            "vision_local_url", "vision_local_model", "vision_cloud_url", "vision_cloud_model",
            "vision_cloud_key")):
        out.append("where screenshots are sent for vision changed")
    if n["ocr_enabled"] and not o["ocr_enabled"]:
        out.append("reading the screen with OCR switched on")
    if n["catalog_weekly_check"] and not o["catalog_weekly_check"]:
        out.append("weekly catalog check switched on")
    if n["listen_wsl"] and not o["listen_wsl"]:
        out.append("the gateway takes MCP calls from WSL (the agent box)")
    return out


def widened_phone(old: dict, new: dict) -> list[str]:
    base = _phone_defaults()
    o, n = {**base, **old}, {**base, **new}
    out = []
    for key, label in (("ntfy_enabled", "approvals on the phone (ntfy)"), ("webhook_enabled", "approvals by webhook")):
        if n[key] and not o[key]:
            out.append(f"{label} switched on")
    routed = [k for k in ("ntfy_server", "ntfy_topic", "ntfy_reply_topic", "ntfy_token")
              if n["ntfy_enabled"] and o[k] and n[k] != o[k]]
    routed += [k for k in ("webhook_url", "webhook_poll_url", "webhook_secret")
               if n["webhook_enabled"] and n[k] != o[k] and (o[k] or k != "webhook_secret")]
    if (n["ntfy_enabled"] or n["webhook_enabled"]) and o["answer_key"] and n["answer_key"] != o["answer_key"]:
        routed.append("answer_key")
    if routed:
        out.append(f"where approvals are asked and answered changed ({', '.join(routed)})")
    if n["ask_final"] and not o["ask_final"]:
        out.append("the phone may allow what can't be undone")
    for key, label in (("share_title", "window titles"), ("share_screenshot", "screenshots")):
        if n[key] and not o[key]:
            out.append(f"{label} are sent with phone questions")
    return out


def widened_clients(old: dict, new: dict) -> list[str]:
    """The weightiest changes first: the question shows only so many, and whoever wrote the file chose its order."""
    o = {c.get("name"): c for c in (old.get("clients") or [])}
    programs, out, powerless = [], [], []
    for c in new.get("clients") or []:
        before, name = o.get(c.get("name")), _name(c.get("name"))
        if before is None:
            scopes = {k: c.get(k, "approve") for k in ("window", "screen")}
            said = ", ".join(f"{k}={_short(v, NAME_CHARS)}" for k, v in scopes.items())
            some = any(_GRANT_RANK.get(v, 0) for v in scopes.values())
            (out if some else powerless).append(f"new client {name} ({said})")
            before, name = {**c, "limits": {}}, f"new client {name}"  # left to say: what no other new client may do
        if c.get("token_sha256") != before.get("token_sha256"):
            out.append(f"new token for {name}")
        for grant in ("window", "screen"):
            if _GRANT_RANK.get(c.get(grant, "approve"), 0) > _GRANT_RANK.get(before.get(grant, "approve"), 0):
                out.append(f"{name} {grant} scopes {_short(before.get(grant), NAME_CHARS)} -> {c.get(grant)}")
        lo, ln = before.get("limits") or {}, c.get("limits") or {}
        for flag in ("read_only", "no_typing"):
            if lo.get(flag) and not ln.get(flag):
                out.append(f"{name} is no longer {flag.replace('_', '-')}")
        lifted = set(lo.get("deny_processes") or []) - set(ln.get("deny_processes") or [])
        if lifted:
            out.append(f"{name} may now reach {_names(lifted)}")
        ro, rn = set(lo.get("wait_roots") or []), set(ln.get("wait_roots") or [])
        if ro and (not rn or rn - ro):
            out.append(f"{name} file waits may watch more folders")
        allowed = _allowed_builtin(ln) - _allowed_builtin(lo)
        if allowed:
            programs.append(f"{name} allowed {_names(allowed)} (denied to every client by default)")
    return programs + out + powerless


WIDENED: dict[str, Callable[[dict, dict], list[str]]] = {
    "settings": widened_settings, "phone": widened_phone, "clients": widened_clients}


def _parse(raw: bytes | None) -> dict:
    if not raw:
        return {}
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        return {}  # the loaders treat an unreadable file as the most restrictive one
    return data if isinstance(data, dict) else {}


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _write(path: Path, raw: bytes | None) -> None:
    if raw is None:  # set aside, not deleted: with no saved copy this may be the person's own file
        if path.exists():
            path.replace(path.with_name(path.name + ".refused"))
        return
    tmp = path.with_suffix(".restore")
    tmp.write_bytes(raw)
    tmp.replace(path)


def _load_saved(path: Path, names) -> dict[str, bytes | None] | None:
    """The accepted versions saved by an earlier gateway, or None when there is no readable copy."""
    try:
        files = json.loads(path.read_text(encoding="utf-8"))["files"]
        return {n: None if files[n] is None else base64.b64decode(files[n], validate=True) for n in names}
    except (OSError, ValueError, KeyError, TypeError, binascii.Error):
        return None


def _answerer(req: dict) -> dict:
    """Who answered, for the log, when the box wrote it into the request."""
    return {"answered_by": req["answered_by"]} if req.get("answered_by") else {}


class ConfigGuard:
    """files: name ("settings" | "phone" | "clients") -> path. ask(request) -> True, False, or None for
    no answer, asks the person at the desk only; it may write who answered into request["answered_by"].
    pause(reason) and resume(reason) set and lift the gateway's "config" pause; log(event, **fields) writes to
    its action log and never fails (ActionLog.note). ask_again_s: the wait between an unanswered question and
    the next. saved: where the accepted versions are kept between runs. Without it the files as they are now
    count as accepted (tests)."""

    def __init__(self, files: dict[str, Path], ask: Callable[[dict], bool | None], pause: Callable[[str], None],
                 resume: Callable[[str], bool], log: Callable[..., None] = lambda *a, **k: None,
                 saved: Path | None = None, ask_again_s: float = ASK_AGAIN_S):
        self.files = dict(files)
        self.ask_again_s = ask_again_s
        self._ask, self._pause, self._resume, self._log = ask, pause, resume, log
        self._lock = threading.Lock()
        self.saved = saved
        self._unsaved = False  # no saved copy was found: the defaults stand in for what was accepted
        self._save_due = False  # the accepted versions are not in the saved copy yet
        self._save_error = ""  # why the last save failed
        if saved is None:
            self._accepted = {name: _read(p) for name, p in self.files.items()}
        else:
            got = _load_saved(saved, self.files)
            self._unsaved = got is None
            self._accepted = got or {name: None for name in self.files}
        self._asking: threading.Thread | None = None

    def _save(self) -> None:
        """Save the accepted versions. A copy that can't be written now is written at a later check."""
        self._save_due = True
        try:
            self._write_saved()
        except OSError as e:
            if str(e) != self._save_error:  # once, not at every check
                self._log("config_save_error", error=str(e))
            self._save_error = str(e)
            return
        self._save_due, self._save_error = False, ""

    def _write_saved(self) -> None:
        if self.saved is None:
            return
        files = {n: None if raw is None else base64.b64encode(raw).decode("ascii")
                 for n, raw in self._accepted.items()}
        tmp = self.saved.with_name(self.saved.name + ".tmp")
        tmp.write_text(json.dumps({"v": 1, "files": files}, indent=1), encoding="utf-8")
        tmp.replace(self.saved)

    def asking(self) -> bool:
        return self._asking is not None and self._asking.is_alive()

    def accepted(self, name: str) -> dict:
        """The file as the person last accepted it, parsed. A change still waiting for their answer is not
        in it, so something that takes effect by itself (the agent box listener) waits for the Yes."""
        with self._lock:
            return _parse(self._accepted.get(name))

    def check(self) -> list[str]:
        """Compare the files with the accepted versions. Narrowing changes are accepted. A widening one
        pauses agents and starts a question; returns what widened (empty when nothing did)."""
        with self._lock:
            if self.asking():
                return ["a question about changed settings is still open"]
            changed = {}
            for name, path in self.files.items():
                now = _read(path)
                if now == self._accepted[name]:
                    continue
                why = WIDENED[name](_parse(self._accepted[name]), _parse(now))
                if why:
                    changed[name] = (now, why)
                else:
                    self._accepted[name], self._save_due = now, True
                    self._log("config_accepted", file=name, widened=False)
            if not changed:
                if self._save_due or self._unsaved or (self.saved is not None and not self.saved.exists()):
                    self._unsaved = False
                    self._save()
                return []
            first = ["no saved copy of the settings you last accepted was found (this is the very first start, or it"
                     " was removed or damaged; an update does not remove it), so they are compared with the defaults"
                     ] if self._unsaved else []
            self._pause(CONFIG_PAUSE)
            self._asking = threading.Thread(target=self._decide, args=(changed, first), daemon=True,
                                            name="overshoulder-config-question")
            self._asking.start()
            return first + [r for _, why in changed.values() for r in why]

    def _question(self, client: str, ask: str, changes: dict[str, list[str]], first: list[str] = ()) -> dict:
        """The request for the box: a line for each change, and a count of those past MAX_CHANGES of a file."""
        lines = list(first)
        for name, why in changes.items():
            lines += why[:MAX_CHANGES]
            if (more := len(why) - MAX_CHANGES) > 0:
                lines.append(f"and {more} more change{'s' if more > 1 else ''}: see {self.files[name].name}")
        return {"kind": "config", "client": client, "reason": "\n".join([f"{ask}:", *(f"- {x}" for x in lines)])}

    def _decide(self, changed: dict, first: list[str]) -> None:
        no = None  # who said No, while a file they refused could not be put back
        while changed:
            if no is not None:  # agents stay paused: they must not go on with it
                time.sleep(self.ask_again_s)
                with self._lock:  # often it was only being scanned, and nobody has to answer again
                    changed = self._put_back(changed, no)
                first = ["you said No, but the file couldn't be put back; another program may have it open"]
                if not changed:
                    break
            whys = {name: why for name, (_, why) in changed.items()}
            req = self._question("A program on this PC", "change Overshoulder's settings outside its settings page",
                                 whys, first)
            try:
                answer = self._ask(req)
            except Exception:  # a broken box decides nothing: stay paused and ask again
                answer = None
            if answer is None:
                self._log("config_unanswered", why=[*first, *(r for why in whys.values() for r in why)])
                if no is None:
                    time.sleep(self.ask_again_s)
                continue
            with self._lock:
                if answer:
                    for name, (seen, why) in changed.items():
                        self._accepted[name] = seen
                        self._log("config_accepted", file=name, widened=True, why=why, **_answerer(req))
                    changed = {}
                else:
                    no = _answerer(req)
                    changed = self._put_back(changed, no)
                self._unsaved = False
                self._save()
        self._resume(CONFIG_PAUSE)

    def _put_back(self, changed: dict, who: dict) -> dict:
        """Write the accepted versions over these files. Returns those for which that failed."""
        stuck = {}
        for name, (seen, why) in changed.items():
            try:
                if _read(self.files[name]) != self._accepted[name]:
                    _write(self.files[name], self._accepted[name])
            except OSError as e:
                stuck[name] = (seen, why)
                self._log("config_restore_error", file=name, error=str(e))
            else:
                self._log("config_restored", file=name, widened=True, why=why, **who)
        return stuck

    def wait(self, timeout: float | None = None) -> None:
        t = self._asking
        if t is not None:
            t.join(timeout)

    def propose(self, name: str, new: dict, write: Callable[[], None]) -> list[str] | None:
        """A change from the settings page: asks the person first when it widens anything, then writes
        it and accepts the result. Returns None when written, or what widened when the person said no."""
        with self._lock:
            why = WIDENED[name](_parse(self._accepted[name]), new)
        req = {}
        if why:
            req = self._question("The settings page", "change Overshoulder's settings", {name: why})
            try:
                yes = bool(self._ask(req))
            except Exception:
                yes = False
            if not yes:
                self._log("config_refused", file=name, why=why, **_answerer(req))
                return why
        with self._lock:
            write()
            self._accepted[name] = _read(self.files[name])
            self._save()
            self._log("config_accepted", file=name, widened=bool(why), why=why, **_answerer(req))
        return None
