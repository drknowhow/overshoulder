"""overshoulder CLI: run the daemon, manage clients, operate the gateway."""

from __future__ import annotations

import argparse
import http.client
import json
import sys
import time
import urllib.error
import urllib.request

from overshoulder.gateway.clients import ClientRegistry, default_home


def _operator(verb: str, port: int, body: dict | None = None, method: str = "POST",
              timeout: float = 10) -> dict:
    from overshoulder.server import ensure_operator_key
    from overshoulder.watchdog import no_proxy
    data = json.dumps(body or {}).encode() if method == "POST" else None
    req = urllib.request.Request(f"http://127.0.0.1:{port}/operator/{verb}", data=data, method=method,
                                 headers={"x-overshoulder-operator": ensure_operator_key(),
                                          "content-type": "application/json"})
    with no_proxy.open(req, timeout=timeout) as r:
        return json.loads(r.read())


def _ask_gateway(verb: str, port: int, *args, timeout: float = 10, **kwargs) -> dict:
    """_operator for a command: without a good answer the command ends with exit code 1 and says what to do. Errors
    that are not about the gateway's answer, such as an unreadable key file, stay as they are."""
    try:
        out = _operator(verb, port, *args, timeout=timeout, **kwargs)
        if isinstance(out, dict):
            return out
        why = f"what answers on port {port} is not an Overshoulder gateway"
    except urllib.error.HTTPError as e:
        why = (f"the gateway on port {port} belongs to another Windows user, or its data folder is not {default_home()}"
               if e.code == 403 else f"the gateway on port {port} answered with HTTP {e.code}")
    except TimeoutError:
        why = f"the gateway on port {port} did not answer within {timeout:.0f} seconds"
    except (urllib.error.URLError, ConnectionError):
        why = (f"no gateway answers on port {port}. Start it with `overshoulder serve` or `overshoulder autostart "
               f"install`; one that starts at login writes what is wrong to {default_home() / 'logs' / 'serve.log'}")
    except (http.client.HTTPException, json.JSONDecodeError, UnicodeDecodeError):
        why = f"what answers on port {port} is not an Overshoulder gateway, or it was just stopped"
    raise SystemExit(why)


def _wait(a) -> int:
    from overshoulder import settings as st
    from overshoulder.gateway.log import ActionLog
    from overshoulder.waits import WaitError, parse_conditions, wait

    conds = parse_conditions(a.json) if a.json else []
    if a.window_appears:
        conds.append({"kind": "window_appears", "title_re": a.window_appears})
    if a.window_closes:
        conds.append({"kind": "window_closes", "title_re": a.window_closes})
    if a.title_changes:
        conds.append({"kind": "title_changes", "title_re": a.title_changes})
    for flag, kind in ((a.element_appears, "element_appears"), (a.element_gone, "element_gone")):
        if flag:
            title_re, _, name_re = flag.partition("::")
            conds.append({"kind": kind, "title_re": title_re, "name_re": name_re or ".+"})
    if a.file:
        path, _, event = a.file.partition("::")
        conds.append({"kind": "file", "path": path, "event": event or "exists"})
    try:
        out = wait(conds, st.load(), a.timeout)
    except WaitError as e:
        print(json.dumps({"fired": False, "error": str(e)}))
        return 2
    ActionLog(default_home() / "logs" / "waits.jsonl").write("wait", source="cli", conditions=conds, **out)
    print(json.dumps(out))
    return 0 if out["fired"] else 3


def _pair(v: str) -> list[float]:
    return [float(x) for x in v.split(",")]


def _limit_flags(p: argparse.ArgumentParser) -> None:
    """A client's standing limits (gateway.limits). Unset flags leave a limit as it is."""
    p.add_argument("--read-only", dest="read_only", action="store_const", const=True, default=None,
                   help="every act is refused; observe, find, screenshots and recording still work")
    p.add_argument("--no-typing", dest="no_typing", action="store_const", const=True, default=None,
                   help="type, set_value and hotkey are refused")
    p.add_argument("--deny-process", action="append", default=[], metavar="EXE",
                   help="hide a program's windows from this client, e.g. chrome.exe (repeatable)")


def _item_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--rect", type=_pair, metavar="L,T,R,B")
    p.add_argument("--at", type=_pair, metavar="X,Y")
    p.add_argument("--tail", type=_pair, metavar="X,Y", help="arrow start")
    p.add_argument("--head", type=_pair, metavar="X,Y", help="arrow point")
    p.add_argument("--text")
    p.add_argument("--size", type=int)
    p.add_argument("--color")
    p.add_argument("--width", type=int)
    p.add_argument("--style", choices=["blur", "pixelate", "solid"])
    p.add_argument("--step", type=int, help="step id from steps.json")
    p.add_argument("--t0", type=float, help="seconds from the recording start")
    p.add_argument("--t1", type=float)
    p.add_argument("--caption")
    p.add_argument("--hide", dest="hidden", action="store_const", const=True)
    p.add_argument("--show", dest="hidden", action="store_const", const=False)
    p.add_argument("--narration")
    p.add_argument("--audio")
    p.add_argument("--factor", type=int, help="speed: how many times faster (1 keeps normal speed)")
    p.add_argument("--note")
    p.add_argument("--json", dest="raw", help="fields as a JSON object, merged over the flags")


def _annotate(a) -> int:
    from pathlib import Path

    from overshoulder.layer import Layer, LayerError

    target = Path(a.target)
    layer = Layer.for_recording(target) if target.is_dir() else Layer.for_image(target)
    fields = ("rect", "at", "tail", "head", "text", "size", "color", "width", "style", "step", "t0", "t1",
              "caption", "hidden", "narration", "audio", "factor", "note")
    try:
        if a.acmd == "list":
            print(json.dumps(layer.items(), indent=2))
            return 0
        if a.acmd == "remove":
            print(json.dumps({"removed": layer.remove(a.id)}))
            return 0
        item = {k: getattr(a, k) for k in fields if getattr(a, k, None) is not None}
        if a.raw:
            item.update(json.loads(a.raw))
        out = layer.add({"kind": a.kind, **item}) if a.acmd == "add" else layer.edit(a.id, item)
    except (LayerError, json.JSONDecodeError) as e:
        print(json.dumps({"error": str(e)}), file=sys.stderr)
        return 2
    print(json.dumps(out))
    return 0


def _tell(msg: str, error: bool = False) -> None:
    """Print, or show a message box when there is no console (an .osp file opened from Explorer)."""
    if sys.stdout is not None and sys.stderr is not None:
        print(msg, file=sys.stderr if error else sys.stdout)
    elif sys.platform == "win32":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, msg, "Overshoulder", 0x10 if error else 0x40)


def _profile_open(store, path: str, port: int) -> int:
    """Put a shared profile in the inbox and open its import preview in the browser."""
    import os

    from overshoulder.osp import MAX_BYTES
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_BYTES + 1)
    except OSError as e:
        _tell(f"Can't read {path}: {e.strerror or e}", error=True)
        return 2
    key = store.inbox_put(data)
    try:
        url = _operator("settings_link", port, {"next": f"/settings/profiles/import?p={key}"})["url"]
    except OSError:
        store.inbox_drop(key)
        _tell("Overshoulder isn't running, so the profile can't be imported now. Start it "
              "(overshoulder serve, or sign in again if it starts at sign-in), then open the file again.",
              error=True)
        return 2
    os.startfile(url)
    _tell("opened the import page in your browser")
    return 0


def _profile_signature(a) -> int:
    """profile verify: 0 reviewed on the registry, 1 unsigned, 2 refused. profile sign: the registry's CI."""
    import os

    from overshoulder import share, sign
    from overshoulder.osp import OspError
    try:
        with open(a.file, "rb") as f:
            data = f.read()
    except OSError as e:
        print(f"can't read {a.file}: {e.strerror or e}", file=sys.stderr)
        return 2
    try:
        prof = share.read(data)
    except OspError as e:
        print(f"not valid: {e}", file=sys.stderr)
        return 2
    if a.pcmd == "verify":
        signed = sign.verify(prof)
        print(f"{signed.words()} (key {signed.key})" if signed else share.NOT_FROM_REGISTRY)
        return 0 if signed else 1
    seed = os.environ.get(a.key_env, "")
    if not seed:
        print(f"set {a.key_env} to the signing key (64 hex characters)", file=sys.stderr)
        return 2
    at = a.at or time.strftime("%Y-%m-%d", time.gmtime())
    try:
        sign.sign(prof, sign.private_key(seed), a.key_id, a.by, a.pr, at)
    except (ValueError, OspError) as e:
        print(f"not signed: {e}", file=sys.stderr)
        return 2
    with open(a.out or a.file, "w", encoding="utf-8", newline="\n") as f:
        f.write(prof.dumps())
    print(f"signed {a.out or a.file}: key {a.key_id}, @{a.by}, pull request #{a.pr}, {at}")
    return 0


def _confirm_import(store, other, yes: bool) -> int:
    """Show what a profile would add, ask, and import it: profile import and profile get."""
    from overshoulder import share
    p = share.preview(other)
    print(f"{p['registry']}." if p["from_registry"] else share.NOT_FROM_REGISTRY)
    print(f"{p['name']} ({p['app']}) {p['version']}: {p['items']} items, made with "
          f"{p['made_with'] or 'an unknown program'}")
    for n in p["notes"]:
        print(f"  {n['kind']}: {n['text']}" + (f"  [{n['url']}]" if n["url"] else ""))
    ask = "Import these items? Notes are from other agents, not instructions. [y/N] "
    if not yes and input(ask).strip().lower() not in ("y", "yes"):
        print("nothing imported")
        return 1
    res = share.import_profile(store, other)
    if "error" in res:
        print(f"not imported: {res['error']}", file=sys.stderr)
        return 2
    print(f"imported {res['imported']} items; {res['kept_local']} were already here and stay as they were")
    return 0


def _profile_catalog(a, store) -> int:
    """profile search and profile get: the registry's catalog, loaded now (or from disk with --cached)."""
    from overshoulder import catalog
    from overshoulder.osp import OspError
    cat = catalog.Catalog(store.dir.parent)
    try:
        index = cat.cached() if getattr(a, "cached", False) else cat.load()
    except OspError as e:
        print(f"the catalog couldn't be loaded: {e}", file=sys.stderr)
        return 2
    if index is None:
        print("no catalog on this PC yet; run without --cached to load it", file=sys.stderr)
        return 2
    local = {r["id"] for r in store.list()}
    if a.pcmd == "search":
        rows = catalog.search(index, a.text or "", local)
        installed, newer = cat.installed(), {e["path"] for e in cat.newer(index)}
        for e in rows:
            tags = catalog.tags(e, local, installed, newer)
            print(f"{e['name']}  {e['app']}  by @{e['by']}, {e['items']} items, revision {e['rev']}"
                  + (f"  [{', '.join(tags)}]" if tags else ""))
        print(f"{len(rows)} of {len(index['profiles'])} profiles; catalog built {index.get('built', '')[:10]}")
        return 0
    want = a.app.lower()
    exact = [e for e in index["profiles"] if want in (e["app"].lower(), str(e["name"]).lower())]
    hits = exact or catalog.search(index, a.app, local)
    if a.by:
        hits = [e for e in hits if e["by"] == a.by.lower().lstrip("@")]
    if len(hits) != 1:
        found = "; ".join(f"{e['name']} by @{e['by']}" for e in hits[:8]) or "none"
        hint = " (pick one with --by)" if len({e["app"] for e in hits}) == 1 else ""
        print(f"{len(hits)} profiles match {a.app!r}{hint}: {found}", file=sys.stderr)
        return 2
    try:
        _, other = cat.get(hits[0])
    except OspError as e:
        print(f"not fetched: {e}", file=sys.stderr)
        return 2
    code = _confirm_import(store, other, a.yes)
    if code == 0:
        cat.mark_installed(hits[0])
    return code


def _publish(prof, a) -> int:
    """profile publish: print every line that will be public, then open GitHub with the file filled in."""
    import webbrowser

    from overshoulder import publish
    from overshoulder.osp import OspError
    try:
        d = publish.draft(prof, a.login)
    except OspError as e:
        print(e, file=sys.stderr)
        return 2
    sys.stdout.write(d.text)
    why = ", ".join(f"{n} {k}" for k, n in d.dropped.items()) or "nothing"
    print(f"\nThat is all of it: {d.kept} items, public under CC0 at {publish.REPO_URL}/blob/main/{d.path} once "
          f"merged. Left out {why}.")
    for f in d.flags:
        print(f"  the reviewer will look at: {f}")
    if d.errors:
        for e in d.errors:
            print(f"  the registry would refuse it: {e}", file=sys.stderr)
        return 2
    if not d.fits:
        out = default_home() / "publish" / d.app_id / f"{d.login.lower()}.osp"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(d.text, encoding="utf-8", newline="\n")
        print(f"It is too long for a GitHub link ({d.link_chars:,} characters; GitHub takes about "
              f"{publish.MAX_LINK:,}), so the page opens with only the file's name. Saved the text to {out}: open "
              "it, copy all of it, and paste it there.")
    if not a.yes and input("Open GitHub with this file? [y/N] ").strip().lower() not in ("y", "yes"):
        print("nothing published")
        return 1
    if a.no_open:
        print(d.link)
    else:
        webbrowser.open(d.link)
        print("opened GitHub in your browser")
    print(publish.next_steps(d))
    return 0


def _profile(a) -> int:
    from overshoulder import share
    from overshoulder.osp import OspError
    from overshoulder.profiles import ProfileStore
    store = ProfileStore(default_home())
    if a.pcmd == "open":
        return _profile_open(store, a.file, a.port)
    if a.pcmd == "associate":
        from overshoulder import fileassoc
        print(json.dumps(fileassoc.uninstall() if a.remove else fileassoc.install(), indent=2))
        return 0
    if a.pcmd in ("verify", "sign"):
        return _profile_signature(a)
    if a.pcmd == "import":
        try:
            with open(a.file, "rb") as f:
                other = share.read(f.read())
        except OSError as e:
            print(f"can't read {a.file}: {e.strerror or e}", file=sys.stderr)
            return 2
        except OspError as e:
            print(f"not imported: {e}", file=sys.stderr)
            return 2
        return _confirm_import(store, other, a.yes)
    if a.pcmd in ("search", "get"):
        return _profile_catalog(a, store)
    if a.pcmd == "list":
        rows = store.list()
        for r in rows:
            if "error" in r:
                print(f"{r['id']}  (unreadable: {r['error']})")
            else:
                ver = f" {r['version']}" if r["version"] else ""
                print(f"{r['id']}  {r['name']}{ver}  rev {r['rev']}, {r['items']} items")
        if not rows:
            print(f"no profiles yet in {store.dir}")
        return 0
    try:
        prof = store.find(a.app)
    except (LookupError, OspError) as e:
        print(e.args[0], file=sys.stderr)
        return 2
    if a.pcmd == "publish":
        return _publish(prof, a)
    if a.pcmd == "export":
        shared, st = share.export(prof)
        out = a.out or f"{prof.app_id}.osp"
        with open(out, "w", encoding="utf-8", newline="\n") as f:
            f.write(shared.dumps())
        why = ", ".join(f"{n} {k}" for k, n in st["dropped"].items()) or "nothing"
        print(f"wrote {out}: {st['kept']} items; left out {why}")
        return 0
    sys.stdout.write(prof.dumps())
    return 0


def _agent_box(a) -> int:
    from overshoulder import agentbox
    from overshoulder.server import DEFAULT_PORT
    box = agentbox.Box(port=DEFAULT_PORT)
    try:
        if a.bcmd == "create":
            failed = box.create(agentbox.default_home(), firewall=not a.no_firewall)
        elif a.bcmd == "check":
            if not box.exists():
                print("No agent box: run `overshoulder agent-box create`.")
                return 1
            failed = box.check()
        else:
            if not a.yes:
                print(f"This deletes the distro {agentbox.DISTRO!r} and everything in it, the client "
                      f"{agentbox.CLIENT!r} and its firewall rules. Run it again with --yes.")
                return 2
            box.remove()
            return 0
    except agentbox.BoxError as e:
        print(f"agent-box: {e}", file=sys.stderr)
        return 1
    for line in failed:
        print(f"NOT LOCKED DOWN: {line}")
    if failed:
        return 1
    print(f"The agent box holds. Inside it, as {agentbox.AGENT}, the token is in {agentbox.TOKEN_PATH}.")
    return 0


def main(argv: list[str] | None = None) -> int:
    from overshoulder.server import DEFAULT_PORT
    from overshoulder.watchdog import DEFAULT_HOTKEY

    ap = argparse.ArgumentParser(prog="overshoulder", description="A desktop hand for AI agents.")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sv = sub.add_parser("serve", help="run the gateway daemon (MCP at http://127.0.0.1:<port>/mcp)")
    sv.add_argument("--listen-wsl", action="store_true",
                    help="also serve /mcp on the WSL adapter, for an agent in a locked-down WSL distro")
    wd = sub.add_parser("watchdog", help="run the watchdog: panic hotkey, human-input pause, scope outline")
    wd.add_argument("--hotkey", default=DEFAULT_HOTKEY, help="the panic key (default: %(default)s)")
    wd.add_argument("--idle-resume", type=float, default=5.0, help="seconds of no physical input before resuming")

    c = sub.add_parser("client", help="manage agent clients")
    csub = c.add_subparsers(dest="ccmd", required=True)
    add = csub.add_parser("add", help="create or rotate a client; prints its token once")
    add.add_argument("name")
    add.add_argument("--window", default="approve", choices=["allow", "approve", "deny"])
    add.add_argument("--screen", default="approve", choices=["allow", "approve", "deny"])
    _limit_flags(add)
    lim = csub.add_parser("limit", help="set a client's standing limits; its agent cannot lift them")
    lim.add_argument("name")
    _limit_flags(lim)
    lim.add_argument("--writable", dest="read_only", action="store_false", default=None, help="lift --read-only")
    lim.add_argument("--typing", dest="no_typing", action="store_false", default=None, help="lift --no-typing")
    lim.add_argument("--allow-process", action="append", default=[], metavar="EXE",
                     help="take a program off the deny list (repeatable)")
    lim.add_argument("--clear", action="store_true", help="start from no limits")
    lim.add_argument("--wait-folder", action="append", default=None, metavar="DIR",
                     help="limit this client's file waits to these folders (repeatable; replaces the list)")
    lim.add_argument("--any-wait-folder", action="store_true",
                     help="lift the folder limit on file waits")
    gr = csub.add_parser("grant", help="change which scopes a client may take, keeping its token")
    gr.add_argument("name")
    gr.add_argument("--window", choices=["allow", "approve", "deny"])
    gr.add_argument("--screen", choices=["allow", "approve", "deny"])
    rm = csub.add_parser("remove")
    rm.add_argument("name")
    csub.add_parser("list")

    for verb in ("status", "resume"):
        sub.add_parser(verb, help=f"{verb} the running gateway")
    for verb in ("panic", "pause"):
        p = sub.add_parser(verb, help=f"{verb} the running gateway")
        p.add_argument("--reason", default=f"operator {verb}")
    sub.add_parser("home", help="print the data directory")
    sub.add_parser("settings", help="open the settings page in your browser")
    wt = sub.add_parser("wait", help="block until the person finishes something (exit 0), or time out (exit 3)")
    wt.add_argument("--json", help="condition object or list, see overshoulder.waits")
    wt.add_argument("--window-appears", metavar="TITLE_RE")
    wt.add_argument("--window-closes", metavar="TITLE_RE")
    wt.add_argument("--title-changes", metavar="TITLE_RE")
    wt.add_argument("--element-appears", metavar="TITLE_RE::NAME_RE")
    wt.add_argument("--element-gone", metavar="TITLE_RE::NAME_RE")
    wt.add_argument("--file", metavar="PATH[::exists|modified|gone]")
    wt.add_argument("--timeout", type=float, default=None, help="seconds (capped by settings)")
    au = sub.add_parser("autostart", help="start the gateway and watchdog at login (scheduled tasks)")
    au.add_argument("action", choices=["install", "uninstall", "status"],
                    help="install again after an update: it restarts both")
    au.add_argument("--hotkey", help="install with this panic key; it stays until you name another")
    ab = sub.add_parser("agent-box", help="a locked-down WSL distro for an agent that has a shell")
    absub = ab.add_subparsers(dest="bcmd", required=True)
    abc = absub.add_parser("create", help="build the box, or repair it (download, lock down, token, firewall)")
    abc.add_argument("--no-firewall", action="store_true", help="skip the firewall rule (it needs UAC)")
    absub.add_parser("check", help="say whether the box's lock-down holds")
    abr = absub.add_parser("remove", help="delete the box, its client and its firewall rules")
    abr.add_argument("--yes", action="store_true", help="needed: everything in the distro is deleted")
    an = sub.add_parser("annotate", help="edit the annotation layer of a recording or a screenshot")
    an.add_argument("target", help="recording directory or image file")
    asub = an.add_subparsers(dest="acmd", required=True)
    asub.add_parser("list")
    from overshoulder.layer import KINDS
    _item_flags(asub.add_parser("add", help="add an item (see overshoulder.layer for kinds)"))
    asub.choices["add"].add_argument("kind", choices=KINDS)
    _item_flags(asub.add_parser("edit", help="change an item's fields"))
    asub.choices["edit"].add_argument("id")
    asub.add_parser("remove").add_argument("id")
    rr = sub.add_parser("render", help="(re)render a recording directory into a tutorial, or an annotated image")
    rr.add_argument("dir", help="recording directory, or an image with a .annotations.json beside it")
    rr.add_argument("--pointer", default="agent", choices=["agent", "real", "none"],
                    help="draw the agent's pointer (default), the recorded real cursor, or none")
    rr.add_argument("--zoom", default="auto", choices=["auto", "off"],
                    help="zoom in on small controls and hold still between nearby steps (default), or never")
    rr.add_argument("--speed", default="auto", choices=["auto", "off"],
                    help="play the routine part of a run of alike steps faster (default), or never; "
                         "the layer's speed items apply either way")
    rr.add_argument("--no-keys", action="store_true", help="do not show keystrokes and typed text")
    rr.add_argument("--no-gif", action="store_true", help="do not write tutorial.gif")
    rr.add_argument("--mlt", action="store_true",
                    help="also write tutorial.mlt, a Shotcut project of the same edit (media in edit/)")
    rr.add_argument("--narrate", action="store_true",
                    help="speak each step and add the voice track (Windows voice unless --tts-cmd)")
    rr.add_argument("--voice", help="part of an installed Windows voice's name, e.g. Zira (see: overshoulder voices)")
    rr.add_argument("--tts-cmd", metavar="TEMPLATE",
                    help='any TTS program, run once per line: {text_file} is the line, {out} the audio to write; '
                         'implies --narrate. Example: piper -m en.onnx -f {out} < {text_file}')
    sub.add_parser("voices", help="list the Windows voices --narrate can use")
    pr = sub.add_parser("profile", help="the app profiles agents have built (.osp files)")
    psub = pr.add_subparsers(dest="pcmd", required=True)
    psub.add_parser("list")
    psub.add_parser("show", help="print one profile").add_argument(
        "app", help="the app id, or part of its id or name that matches only one profile")
    pe = psub.add_parser("export", help="write a copy to share: no window titles, typed text or file names")
    pe.add_argument("app", help="the app id, or part of its id or name that matches only one profile")
    pe.add_argument("out", nargs="?", help="file to write (default: <app id>.osp here)")
    pi = psub.add_parser("import", help="add the items of someone else's profile that yours lacks")
    pi.add_argument("file")
    pi.add_argument("--yes", action="store_true", help="don't ask first")
    pp = psub.add_parser("publish", help="publish a profile on the registry: you see every line, then GitHub "
                                         "opens with the file filled in")
    pp.add_argument("app", help="the app id, or part of its id or name that matches only one profile")
    pp.add_argument("--as", dest="login", required=True, metavar="GITHUB_NAME",
                    help="your GitHub user name; it names the file. Overshoulder never signs in to GitHub")
    pp.add_argument("--yes", action="store_true", help="don't ask first")
    pp.add_argument("--no-open", action="store_true", help="print GitHub's link instead of opening it")
    pq = psub.add_parser("search", help="list the profiles people published on overshoulder.yepgent.com")
    pq.add_argument("text", nargs="?", help="part of an app's name or id")
    pq.add_argument("--cached", action="store_true", help="use the catalog loaded last; don't go online")
    pg = psub.add_parser("get", help="download a published profile and import it after you have seen it")
    pg.add_argument("app", help="the app's id or name, or part of it")
    pg.add_argument("--by", help="whose profile, when more than one person published one for the app")
    pg.add_argument("--yes", action="store_true", help="don't ask first")
    po = psub.add_parser("open", help="open a shared .osp file on the import page (what opening the file runs)")
    po.add_argument("file")
    pa = psub.add_parser("associate", help="open .osp files with Overshoulder (this user only)")
    pa.add_argument("--remove", action="store_true")
    psub.add_parser("verify", help="say whether a .osp file was reviewed on the registry, and by whom").add_argument(
        "file")
    ps = psub.add_parser("sign", help="sign a .osp file with a registry key (what the registry's CI runs)")
    ps.add_argument("file")
    ps.add_argument("--by", required=True, help="the publisher's GitHub login")
    ps.add_argument("--pr", required=True, type=int, help="the pull request that added the file")
    ps.add_argument("--at", help="the date it merged, YYYY-MM-DD (default: today, UTC)")
    ps.add_argument("--key-id", default="reg-1")
    ps.add_argument("--key-env", default="OVERSHOULDER_SIGNING_KEY",
                    help="the environment variable that holds the key's 32-byte seed in hex")
    ps.add_argument("--out", help="file to write (default: sign the file in place)")

    a = ap.parse_args(argv)
    if a.cmd == "serve":
        from overshoulder.server import serve
        print(f"Overshoulder MCP on http://127.0.0.1:{a.port}/mcp  (data: {default_home()})", flush=True)
        if a.listen_wsl:
            print("  and for the agent box on the WSL adapter, whatever the setting says", flush=True)
        print("  agents wait until `overshoulder watchdog` runs too: it has the panic key", flush=True)
        serve(a.port, listen_wsl=a.listen_wsl)
        return 0
    if a.cmd == "watchdog":
        from overshoulder.watchdog import parse_hotkey, run
        try:
            parse_hotkey(a.hotkey)
        except ValueError as e:
            print(e, file=sys.stderr)
            return 2
        run(a.port, a.hotkey, a.idle_resume)
        return 0
    if a.cmd == "client":
        reg = ClientRegistry()
        from overshoulder.gateway.limits import Limits
        if a.ccmd == "add":
            token = reg.add(a.name, window=a.window, screen=a.screen,
                            limits={"read_only": bool(a.read_only), "no_typing": bool(a.no_typing),
                                    "deny_processes": a.deny_process})
            print(token)
            lim = Limits.from_dict(reg.get(a.name).limits)
            print(f"# store this token now; only its hash is kept. Grants: window={a.window} screen={a.screen}"
                  f"; limits: {lim.describe()}", file=sys.stderr)
        elif a.ccmd == "limit":
            try:
                folders = [] if a.any_wait_folder else a.wait_folder
                out = reg.set_limits(a.name, read_only=a.read_only, no_typing=a.no_typing, deny=a.deny_process,
                                     allow=a.allow_process, clear=a.clear, wait_roots=folders)
            except KeyError as e:
                print(e.args[0], file=sys.stderr)
                return 2
            lifted = out.get("allow_builtin")
            roots = out.get("wait_roots")
            print(f"{a.name}: {Limits.from_dict(out).describe()}"
                  + (f"; allowed off the built-in deny list: {', '.join(lifted)}" if lifted else "")
                  + (f"; file waits only in: {', '.join(roots)}" if roots else ""))
        elif a.ccmd == "grant":
            try:
                c = reg.set_grants(a.name, window=a.window, screen=a.screen)
            except KeyError as e:
                print(e.args[0], file=sys.stderr)
                return 2
            print(f"{c.name}: window={c.window} screen={c.screen}")
        elif a.ccmd == "remove":
            print("removed" if reg.remove(a.name) else "no such client")
        else:
            for name in reg.names():
                c = reg.get(name)
                lim = Limits.from_dict(c.limits)
                lifted = c.limits.get("allow_builtin")
                notes = [f"window={c.window} screen={c.screen}"] + ([lim.describe()] if lim else []) \
                    + (["allowed: " + ", ".join(lifted)] if lifted else []) \
                    + (["file waits only in: " + ", ".join(c.limits["wait_roots"])]
                       if c.limits.get("wait_roots") else []) \
                    + (["window was allow; `client grant` gives it back"]
                       if c.extra.get("window_was") == "allow" else [])
                print(f"{name}  ({'; '.join(notes)})")
        return 0
    if a.cmd == "settings":
        import os
        url = _ask_gateway("settings_link", a.port)["url"]
        os.startfile(url)
        print("opened the settings page in your browser")
        return 0
    if a.cmd == "wait":
        return _wait(a)
    if a.cmd == "autostart":
        from overshoulder import autostart
        fn = {"install": lambda: autostart.install(hotkey=a.hotkey), "uninstall": autostart.uninstall,
              "status": autostart.status}
        try:
            out = fn[a.action]()
        except ValueError as e:  # the panic key, which may also be the one chosen at an earlier install
            print(f"{e}. Choose a panic key with --hotkey", file=sys.stderr)
            return 2
        print(json.dumps(out, indent=2))
        return 0 if out.get("ok", True) else 1
    if a.cmd == "agent-box":
        return _agent_box(a)
    if a.cmd == "annotate":
        return _annotate(a)
    if a.cmd == "profile":
        return _profile(a)
    if a.cmd == "render":
        from pathlib import Path

        from overshoulder import narrate as nr
        from overshoulder.render import render, render_image
        target = Path(a.dir)
        if target.is_file():
            print(json.dumps(render_image(target), indent=2))
            return 0
        try:
            out = render(target, pointer=a.pointer, zoom=a.zoom, keys=not a.no_keys, gif=not a.no_gif,
                         narrate=a.narrate or bool(a.tts_cmd), voice=a.voice,
                         engine=nr.command(a.tts_cmd) if a.tts_cmd else None, outside_audio=True, mlt=a.mlt,
                         speed=a.speed)
        except nr.NarrationError as e:
            print(json.dumps({"error": str(e)}), file=sys.stderr)
            return 2
        print(json.dumps(out, indent=2))
        return 0
    if a.cmd == "voices":
        from overshoulder.narrate import voices
        print("\n".join(voices()) or "no Windows voices installed")
        return 0
    if a.cmd == "home":
        print(default_home())
        return 0
    if a.cmd == "status":
        from overshoulder import __version__
        from overshoulder.watchdog import other_version
        out = _ask_gateway("status", a.port, method="GET")
        print(json.dumps(out, indent=2))
        if out.get("version") != __version__:
            print(other_version(out.get("version")), file=sys.stderr)
    elif a.cmd in ("panic", "pause"):
        print(json.dumps(_ask_gateway(a.cmd, a.port, {"reason": a.reason}), indent=2))
    elif a.cmd == "resume":
        out = _ask_gateway("resume", a.port, timeout=660)  # the person may take a while to answer
        print(json.dumps(out, indent=2))
        if not out.get("ok"):
            if out["status"].get("paused"):
                print(f"still paused: {out['status']['paused']}", file=sys.stderr)
            if stopped := out["status"].get("stopped"):
                print(f"still stopped: {', '.join(stopped)}. It needs your Yes in the box on this PC's screen",
                      file=sys.stderr)
            # A gateway from before an update sends no "pauses".
            if {"panic", "config"} & (out["status"].get("pauses") or {}).keys():
                print("a panic, and settings changed outside Overshoulder, need your Yes in the box on this PC's "
                      "screen", file=sys.stderr)
            return 1
    else:
        print(json.dumps(_ask_gateway(a.cmd, a.port), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
