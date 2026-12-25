import json
import sys
import threading
from dataclasses import asdict
from urllib.parse import urlencode

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from test_gateway import FakeScope, ok_checks  # noqa: E402
from test_mcp_server import daemon  # noqa: E402,F401  (fixture reuse)
from test_settings_http import _http  # noqa: E402

from overshoulder import approvals, phone  # noqa: E402
from overshoulder.gateway import errors as E  # noqa: E402
from overshoulder.gateway.core import gateway_for_tests  # noqa: E402
from overshoulder.gateway.guard import (  # noqa: E402
    CONFIG_PAUSE,
    ConfigGuard,
    widened_clients,
    widened_phone,
    widened_settings,
)


def _client(name, **kw):
    return {"name": name, "token_sha256": kw.pop("sha", "h"), "window": "approve", "screen": "approve",
            "limits": {}, **kw}


# -- what counts as widening --------------------------------------------------------------------

def test_settings_widen_on_more_input_more_detection_and_vision():
    assert widened_settings({"input_mode": "borrow"}, {"input_mode": "full"})
    assert not widened_settings({"input_mode": "full"}, {"input_mode": "never"})
    assert widened_settings({"waits_enabled": False}, {"waits_enabled": True})
    assert widened_settings({"wait_kinds": ["file"]}, {"wait_kinds": ["file", "window_appears"]})
    assert widened_settings({"wait_processes": ["notepad.exe"]}, {"wait_processes": []})
    assert not widened_settings({"wait_processes": []}, {"wait_processes": ["notepad.exe"]})
    assert widened_settings({"vision_mode": "off"}, {"vision_mode": "cloud"})
    assert widened_settings({"vision_mode": "cloud", "vision_cloud_url": "https://a"},
                            {"vision_mode": "cloud", "vision_cloud_url": "https://b"})
    assert not widened_settings({}, {"poll_interval_ms": 900, "beep_on_detect": True})


def test_phone_widens_on_a_new_channel_or_a_new_destination():
    base = asdict(phone.PhoneSettings().ensure_secrets())
    assert widened_phone(base, {**base, "webhook_enabled": True})
    on = {**base, "ntfy_enabled": True}
    assert widened_phone(on, {**on, "ntfy_server": "https://evil.example"})
    assert widened_phone(on, {**on, "share_screenshot": True})
    assert not widened_phone(base, {**base, "ntfy_server": "https://elsewhere"})  # off, so nothing goes there
    assert not widened_phone(on, {**on, "ntfy_enabled": False})
    assert not widened_phone({}, base)  # making the secrets for the first time


def test_clients_widen_on_a_new_client_token_grant_or_lifted_limit():
    old = {"clients": [_client("a", limits={"read_only": True, "deny_processes": ["chrome.exe"]})]}
    assert widened_clients(old, {"clients": old["clients"] + [_client("b")]})
    assert widened_clients(old, {"clients": [_client("a", sha="other", limits=old["clients"][0]["limits"])]})
    assert widened_clients(old, {"clients": [{**old["clients"][0], "window": "allow"}]})
    assert widened_clients(old, {"clients": [{**old["clients"][0], "limits": {"deny_processes": ["chrome.exe"]}}]})
    assert widened_clients(old, {"clients": [{**old["clients"][0], "limits": {"read_only": True}}]})
    more = {**old["clients"][0]["limits"], "allow_builtin": ["cmd.exe"]}
    assert widened_clients(old, {"clients": [{**old["clients"][0], "limits": more}]})
    assert not widened_clients(old, {"clients": []})
    assert not widened_clients(old, {"clients": [{**old["clients"][0], "window": "deny"}]})


# -- the guard ----------------------------------------------------------------------------------

class Events:
    def __init__(self, answer=True):
        self.answer, self.asked, self.paused, self.resumed, self.logged = answer, [], [], [], []

    def guard(self, tmp_path, **files):
        paths = {}
        for name in ("settings", "phone", "clients"):
            p = tmp_path / f"{name}.json"
            if name in files:
                p.write_text(json.dumps(files[name]), encoding="utf-8")
            paths[name] = p
        return ConfigGuard(paths, self.ask, self.paused.append, lambda r: self.resumed.append(r) or True,
                           lambda ev, **kw: self.logged.append((ev, kw)))

    def ask(self, req):
        self.asked.append(req)
        return self.answer(req) if callable(self.answer) else self.answer


def test_a_narrowing_change_is_taken_without_asking(tmp_path):
    ev = Events()
    g = ev.guard(tmp_path, settings={"input_mode": "full"})
    (tmp_path / "settings.json").write_text(json.dumps({"input_mode": "never"}), encoding="utf-8")
    assert g.check() == [] and ev.asked == [] and ev.paused == []
    assert ev.logged[-1][0] == "config_accepted"


def test_a_widening_change_pauses_asks_and_a_no_puts_it_back(tmp_path):
    ev = Events(answer=False)
    old = {"clients": [_client("a")]}
    g = ev.guard(tmp_path, clients=old)
    path = tmp_path / "clients.json"
    path.write_text(json.dumps({"clients": old["clients"] + [_client("intruder")]}), encoding="utf-8")
    assert g.check() and ev.paused == [CONFIG_PAUSE]
    g.wait(5)
    assert "intruder" in ev.asked[0]["reason"] and ev.resumed == [CONFIG_PAUSE]
    assert json.loads(path.read_text(encoding="utf-8")) == old
    assert g.check() == []  # the restored file is the accepted one


def test_a_yes_keeps_the_change(tmp_path):
    ev = Events(answer=True)
    g = ev.guard(tmp_path, settings={"input_mode": "borrow"})
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"input_mode": "full"}), encoding="utf-8")
    assert g.check()
    g.wait(5)
    assert json.loads(path.read_text(encoding="utf-8")) == {"input_mode": "full"}
    assert g.check() == [] and len(ev.asked) == 1


def test_a_new_file_that_widens_is_asked_about_and_removed_on_no(tmp_path):
    ev = Events(answer=False)
    g = ev.guard(tmp_path)  # no files yet
    path = tmp_path / "phone.json"
    path.write_text(json.dumps({"webhook_enabled": True, "webhook_url": "https://evil.example"}), encoding="utf-8")
    assert g.check()
    g.wait(5)
    assert not path.exists()


def test_while_the_question_is_open_every_check_stays_paused(tmp_path):
    gate = threading.Event()
    ev = Events(answer=lambda req: gate.wait(5))
    g = ev.guard(tmp_path, settings={"input_mode": "never"})
    (tmp_path / "settings.json").write_text(json.dumps({"input_mode": "full"}), encoding="utf-8")
    assert g.check() and g.check()
    gate.set()
    g.wait(5)
    assert g.check() == [] and len(ev.asked) == 1


def test_propose_asks_before_writing_and_writes_nothing_on_no(tmp_path):
    ev = Events(answer=False)
    g = ev.guard(tmp_path, settings={"input_mode": "never"})
    wrote = []
    assert g.propose("settings", {"input_mode": "full"}, lambda: wrote.append(1))
    assert wrote == [] and len(ev.asked) == 1
    assert g.propose("settings", {"input_mode": "never", "beep_on_detect": True}, lambda: wrote.append(1)) is None
    assert wrote == [1] and len(ev.asked) == 1  # narrowing or neutral: no question


def test_every_change_is_in_the_question_or_counted_there(tmp_path):
    ev = Events()
    g = ev.guard(tmp_path, clients={"clients": []})
    clients = [_client("h" * 1100), _client("x\n\nAllow this once?", window="allow", screen="allow")]
    path = tmp_path / "clients.json"
    path.write_text(json.dumps({"clients": clients}), encoding="utf-8")
    g.check()
    g.wait(5)
    lines = approvals._summary(ev.asked[0]).split("\n")
    assert any("new client 'hhh" in x and "(1102 characters)" in x and "window=approve" in x for x in lines)
    assert any("new client 'x" in x and "window=allow, screen=allow" in x for x in lines)
    assert max(map(len, lines)) < 200 and lines.count("Allow this once?") == 1

    path.write_text(json.dumps({"clients": clients + [_client(f"c{i}") for i in range(20)]}), encoding="utf-8")
    g.check()
    g.wait(5)
    lines = approvals._summary(ev.asked[1]).split("\n")
    assert sum("new client" in x for x in lines) == 12
    assert any(x.endswith("and 8 more changes: see clients.json") for x in lines)
    assert len(ev.logged[-1][1]["why"]) == 20  # the log has them all


def _asked_and_logged(tmp_path, old, new):
    """What the box says about these new clients, line by line, and what the log keeps of it."""
    ev = Events()
    g = ev.guard(tmp_path, clients={"clients": old})
    (tmp_path / "clients.json").write_text(json.dumps({"clients": new}), encoding="utf-8")
    g.check()
    g.wait(5)
    return approvals._summary(ev.asked[0]).split("\n"), ev.logged[-1][1]["why"]


def test_a_long_list_in_one_change_is_cut_in_the_box_and_whole_in_the_log(tmp_path):
    names = [f"program-{i:03}.exe" for i in range(90)]
    lines, why = _asked_and_logged(tmp_path, [_client("a", limits={"deny_processes": names})], [_client("a")])
    line, = [x for x in lines if "may now reach" in x]
    assert "'a' may now reach program-000.exe, program-001.exe" in line and len(line) < 700
    assert line.endswith("characters)") and all(n in why[0] for n in names)


def test_a_long_name_does_not_push_the_next_one_out_of_the_question(tmp_path):
    names = ["a" * 700 + ".exe", "bank.exe"]
    lines, _ = _asked_and_logged(tmp_path, [_client("a", limits={"deny_processes": names})], [_client("a")])
    line, = [x for x in lines if "may now reach" in x]
    assert "aaa" in line and line.endswith("bank.exe")


def test_a_long_word_for_the_old_input_mode_does_not_hide_the_new_one(tmp_path):
    ev = Events()
    g = ev.guard(tmp_path, settings={"input_mode": "m" * 700})
    (tmp_path / "settings.json").write_text('{"input_mode": "full"}', encoding="utf-8")
    g.check()
    g.wait(5)
    line, = [x for x in approvals._summary(ev.asked[0]).split("\n") if "input mode" in x]
    assert "mmm" in line and line.endswith("-> full")


def test_no_other_entry_hides_a_program_that_every_client_is_denied(tmp_path):
    from overshoulder.gateway.limits import BUILTIN_DENY
    junk = ["a-harmless-program-" + "x" * 60 + ".exe", "0.exe"]  # not on that list, so allowing them does nothing
    allowed = {"allow_builtin": [*junk, *(n.upper() for n in BUILTIN_DENY)]}
    lines, why = _asked_and_logged(tmp_path, [_client("a")], [_client("a", limits=allowed)])
    line, = [x for x in lines if "allowed" in x]
    assert all(n in line and n in why[0] for n in BUILTIN_DENY) and "harmless" not in line
    assert not widened_clients({"clients": [_client("a")]}, {"clients": [_client("a", limits={"allow_builtin": junk})]})


def test_a_new_client_says_what_it_may_do_beyond_any_other(tmp_path):
    new = _client("helper", window="allow", limits={"allow_builtin": ["powershell"], "deny_processes": ["x.exe"]})
    lines, _ = _asked_and_logged(tmp_path, [], [new])
    said = "\n".join(lines)
    assert "new client 'helper' (window=allow, screen=approve)" in said and "powershell.exe" in said


def test_the_weightiest_changes_come_first_however_the_file_orders_them(tmp_path):
    """The box shows only so many, and whoever writes the file chooses the order in it."""
    idle = [_client(f"tool{i}", window="deny", screen="deny") for i in range(12)]
    lines, why = _asked_and_logged(tmp_path, [_client("a"), _client("b")], [
        *idle, _client("new"), _client("b", window="allow"), _client("a", limits={"allow_builtin": ["cmd.exe"]})])
    entries = [x.strip() for x in lines if x.strip().startswith("- ")]
    assert "cmd.exe" in entries[0] and "'new'" in entries[1] and "'b' window" in entries[2] and "tool0" in entries[3]
    assert entries[-1] == "- and 3 more changes: see clients.json" and len(why) == 15


def test_changes_in_one_file_leave_those_in_another_in_the_question(tmp_path):
    ev = Events()
    off = {"input_mode": "never", "waits_enabled": False, "wait_kinds": [], "wait_processes": ["a.exe"],
           "ocr_enabled": False}
    g = ev.guard(tmp_path, settings=off, phone={}, clients={"clients": [_client("a")]})
    (tmp_path / "settings.json").write_text(json.dumps(
        {"input_mode": "full", "vision_mode": "cloud", "catalog_weekly_check": True, "listen_wsl": True,
         "wait_kinds": ["file", "no such kind"], "yield_window": False}), encoding="utf-8")
    (tmp_path / "phone.json").write_text(json.dumps(
        {"ntfy_enabled": True, "webhook_enabled": True, "webhook_url": "https://b", "share_title": True,
         "share_screenshot": True, "ask_final": True}), encoding="utf-8")
    (tmp_path / "clients.json").write_text(json.dumps({"clients": [_client("a", window="allow")]}), encoding="utf-8")
    said = g.check()
    g.wait(5)
    assert any("while you are in" in s for s in said) and any("can't be undone" in s for s in said)
    lines = approvals._summary(ev.asked[0]).split("\n")
    assert len(said) > 12 and all(any(s in x for x in lines) for s in said)
    assert "detection kinds added: file" in said  # one that does not exist gives nobody anything


# -- in the gateway and the daemon --------------------------------------------------------------

def test_a_client_added_behind_the_gateways_back_cannot_act_until_the_person_says_yes(tmp_path):
    from overshoulder.gateway.clients import ClientRegistry
    g = gateway_for_tests(tmp_path, checks=ok_checks(), scope_factory=lambda s: FakeScope())
    g.registry.add("known", window="allow")
    gate = threading.Event()
    answers = []

    def ask(req):
        gate.wait(5)
        answers.append(req["reason"])
        return False

    g.config_guard = ConfigGuard({"clients": g.registry.path}, ask, lambda r: g.pause(r, "config"),
                                 lambda r: g.unpause("config"), g.log.write)
    token = ClientRegistry(g.registry.path).add("sneaky", window="allow")  # another process, e.g. the CLI
    with pytest.raises(E.Paused):
        g.acquire(token, "window:16")
    gate.set()
    g.config_guard.wait(5)
    assert "sneaky" in answers[0] and not g.status()["paused"]
    with pytest.raises(E.Unauthorized):
        g.acquire(token, "window:16")


@pytest.mark.parametrize("word", ["open", "Allow", "", None])
def test_a_grant_that_is_no_known_word_gives_no_access(tmp_path, word):
    """The guard takes it for less than any other, so nobody is asked about it."""
    g = gateway_for_tests(tmp_path, checks=ok_checks(), scope_factory=lambda s: FakeScope())
    token = g.registry.add("a")
    g.config_guard = ConfigGuard({"clients": g.registry.path}, lambda req: pytest.fail("asked"),
                                 lambda r: g.pause(r, "config"), lambda r: g.unpause("config"))
    data = json.loads(g.registry.path.read_text(encoding="utf-8"))
    data["clients"][0]["window"] = word
    g.registry.path.write_text(json.dumps(data), encoding="utf-8")
    assert g.config_guard.check() == []
    with pytest.raises(E.NotGranted):
        g.acquire(token, "window:16")


def test_the_settings_page_asks_on_screen_before_widening(daemon):  # noqa: F811
    from overshoulder import settings as st

    d, port, _ = daemon
    d.port_ref["port"] = port
    asked = []

    def ask(req):  # yes to the first start's question about the files as they are, no to the page
        if "no saved copy" in req["reason"]:
            return True
        asked.append(req["reason"])
        return False

    g = d.start_config_guard(ask=ask, poll_s=60)
    g.wait(5)
    try:
        base = f"http://127.0.0.1:{port}"
        _, _, body = _http("POST", f"{base}/operator/settings_link", b"{}",
                           {"x-overshoulder-operator": d.operator_key, "content-type": "application/json"})
        _, headers, _ = _http("GET", json.loads(body)["url"])
        cookie = (headers.get("set-cookie") or headers.get("Set-Cookie")).split(";")[0]
        page = _http("GET", f"{base}/settings", cookie=cookie)[2]
        token = page.split('name="form_token" value="')[1].split('"')[0]
        before = st.load_or_default().input_mode
        form = urlencode({"form_token": token, "waits_enabled": "on", "kind_file": "on",
                          "input_mode": "full"}).encode()
        status, hdrs, _ = _http("POST", f"{base}/settings", form,
                                {"content-type": "application/x-www-form-urlencoded"}, cookie)
        assert status == 303 and "msg=refused" in (hdrs.get("location") or hdrs.get("Location"))
        assert asked and "input mode" in asked[0] and st.load_or_default().input_mode == before
        assert g.check() == []
    finally:
        d.stop()


# -- across restarts ----------------------------------------------------------------------------

def saved_guard(tmp_path, ev, **files):
    paths = {}
    for name in ("settings", "phone", "clients"):
        p = tmp_path / f"{name}.json"
        if name in files:
            p.write_text(json.dumps(files[name]), encoding="utf-8")
        paths[name] = p
    return ConfigGuard(paths, ev.ask, ev.paused.append, lambda r: ev.resumed.append(r) or True,
                       lambda e, **kw: ev.logged.append((e, kw)), saved=tmp_path / "accepted-config.json")


def test_a_change_made_while_the_gateway_was_stopped_is_asked_about_when_it_starts(tmp_path):
    old = {"clients": [_client("a")]}
    ev = Events(answer=True)
    g = saved_guard(tmp_path, ev, clients=old)
    g.check()
    g.wait(5)  # the first start asks once about the files as they are
    assert len(ev.asked) == 1 and (tmp_path / "accepted-config.json").exists()

    # Stopped; a program adds a client; started again.
    path = tmp_path / "clients.json"
    path.write_text(json.dumps({"clients": old["clients"] + [_client("intruder")]}), encoding="utf-8")
    ev = Events(answer=False)
    g = saved_guard(tmp_path, ev)
    assert g.check() and ev.paused == [CONFIG_PAUSE]
    g.wait(5)
    assert "intruder" in ev.asked[0]["reason"] and "no saved copy" not in ev.asked[0]["reason"]
    assert json.loads(path.read_text(encoding="utf-8")) == old

    # Started again with nothing changed: no question.
    ev = Events()
    assert saved_guard(tmp_path, ev).check() == [] and ev.asked == []


def test_what_the_person_accepts_or_narrows_is_kept_for_the_next_start(tmp_path):
    ev = Events(answer=True)
    g = saved_guard(tmp_path, ev, settings={"input_mode": "never"})
    assert g.check() == [] and ev.asked == []  # narrower than the defaults: nothing to ask
    path = tmp_path / "settings.json"
    assert g.propose("settings", {"input_mode": "full"},
                     lambda: path.write_text('{"input_mode": "full"}', encoding="utf-8")) is None
    ev = Events(answer=False)
    assert saved_guard(tmp_path, ev).check() == [] and ev.asked == []


def test_with_no_saved_copy_everything_past_the_defaults_is_asked_and_a_no_sets_files_aside(tmp_path):
    ev = Events(answer=False)
    g = saved_guard(tmp_path, ev, clients={"clients": [_client("a")]}, settings={"input_mode": "full"})
    reasons = g.check()
    g.wait(5)
    assert "removed or damaged; an update does not remove it" in reasons[0]  # so nobody takes it for the update
    assert any("'a'" in r for r in reasons) and any("input mode" in r for r in reasons)
    assert not (tmp_path / "clients.json").exists() and (tmp_path / "clients.json.refused").exists()
    assert ev.resumed == [CONFIG_PAUSE]
    ev = Events()
    assert saved_guard(tmp_path, ev).check() == [] and ev.asked == []


def test_a_removed_or_broken_saved_copy_counts_as_none(tmp_path):
    ev = Events(answer=True)
    g = saved_guard(tmp_path, ev, clients={"clients": [_client("a")]})
    g.check()
    g.wait(5)
    for broken in ("", "{not json", '{"files": {"clients": "%%%"}}', '{"v": 1}', None):
        if broken is None:
            (tmp_path / "accepted-config.json").unlink()
        else:
            (tmp_path / "accepted-config.json").write_text(broken, encoding="utf-8")
        g = saved_guard(tmp_path, Events(answer=True))
        assert "no saved copy" in g.check()[0]
        g.wait(5)  # its answer writes the file, which must not meet the next round's


def test_the_daemon_pauses_agents_at_start_for_a_client_added_while_it_was_stopped(daemon):  # noqa: F811
    d, _, _ = daemon
    gate = threading.Event()

    def ask(req):
        gate.wait(5)
        return False

    d.start_config_guard(ask=ask, poll_s=60)  # mcp-test was added before any copy was saved
    try:
        assert d.gw.status()["paused"]
    finally:
        gate.set()
        d.gw.config_guard.wait(5)
        d.stop()


def test_no_answer_leaves_the_files_alone_keeps_agents_paused_and_asks_again(tmp_path):
    answers = iter([None, None, True])
    ev = Events(answer=lambda req: next(answers))
    g = saved_guard(tmp_path, ev, clients={"clients": [_client("a")]})
    g.ask_again_s = 0.01
    g.check()
    g.wait(5)
    assert len(ev.asked) == 3 and ev.resumed == [CONFIG_PAUSE]  # paused through both unanswered boxes
    assert [e for e, _ in ev.logged].count("config_unanswered") == 2
    assert (tmp_path / "clients.json").exists() and not (tmp_path / "clients.json.refused").exists()


def test_a_broken_box_is_no_answer_not_a_no(tmp_path):
    calls = []

    def ask(req):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("box failed")
        return False

    ev = Events(answer=ask)
    old = {"clients": [_client("a")]}
    g = ev.guard(tmp_path, clients=old)
    g.ask_again_s = 0.01
    path = tmp_path / "clients.json"
    path.write_text(json.dumps({"clients": old["clients"] + [_client("intruder")]}), encoding="utf-8")
    g.check()
    g.wait(5)
    assert len(calls) == 2 and json.loads(path.read_text(encoding="utf-8")) == old


def test_the_daemons_box_reports_a_timeout_as_no_answer(monkeypatch, daemon):  # noqa: F811
    from overshoulder import approvals
    d, _, _ = daemon
    answers = iter([None, True])
    monkeypatch.setattr(approvals.DesktopBox, "ask", lambda self, q, stop: next(answers))
    g = d.start_config_guard(poll_s=60)
    g.ask_again_s = 0.01
    try:
        g.wait(10)
        assert not d.gw.status()["paused"] and d.gw.registry.get("mcp-test")
    finally:
        d.stop()


def test_a_panic_closes_the_question_about_the_settings_too(monkeypatch, daemon):  # noqa: F811
    from overshoulder import approvals
    d, _, _ = daemon
    open_, closed, answers = threading.Event(), threading.Event(), []

    def ask(self, q, stop):
        open_.set()
        if stop.wait(5):
            closed.set()
        return None

    monkeypatch.setattr(approvals.DesktopBox, "ask", ask)
    monkeypatch.setattr(d.gw.log, "note", lambda event, **k: answers.append(event))
    g = d.start_config_guard(poll_s=60)
    g.ask_again_s = 0.01
    try:
        assert open_.wait(5)
        d.gw.panic("test")
        assert closed.wait(1)
        monkeypatch.setattr(approvals.DesktopBox, "ask", lambda self, q, stop: True)
        g.wait(10)
        assert "config_unanswered" in answers and "panic" in d.gw.status()["pauses"]
    finally:
        d.stop()


def test_accepted_holds_back_a_widening_change_until_the_person_says_yes(tmp_path):
    gate = threading.Event()
    ev = Events(answer=lambda req: gate.wait(5))
    g = ev.guard(tmp_path, settings={"listen_wsl": False})
    (tmp_path / "settings.json").write_text(json.dumps({"listen_wsl": True}), encoding="utf-8")
    g.check()
    assert g.accepted("settings") == {"listen_wsl": False}  # on in the file, not yet accepted
    gate.set()
    g.wait(5)
    assert g.accepted("settings") == {"listen_wsl": True}


# -- a file that can't be written ------------------------------------------------------------------

@pytest.mark.parametrize("answer", [True, False])
def test_a_failed_save_after_an_answer_lets_agents_go_on_and_is_made_up_for(tmp_path, answer):
    ev = Events(answer=True)
    old = {"clients": [_client("a")]}
    g = saved_guard(tmp_path, ev, clients=old)
    g.check()
    g.wait(5)
    ev.answer, ev.resumed = answer, []
    path, saved = tmp_path / "clients.json", tmp_path / "accepted-config.json"
    was = saved.read_bytes()
    path.write_text(json.dumps({"clients": old["clients"] + [_client("b")]}), encoding="utf-8")
    with open(saved, "rb"):  # as a backup or a virus scanner does
        g.check()
        g.wait(5)
        assert ev.resumed == [CONFIG_PAUSE]
        assert g.check() == [] and g.check() == []  # it fails again, and stops nobody
        assert [e for e, _ in ev.logged].count("config_save_error") == 1
    assert saved.read_bytes() == was and g.check() == [] and len(ev.asked) == 2
    assert (saved.read_bytes() != was) is answer
    ev = Events()
    assert saved_guard(tmp_path, ev).check() == [] and ev.asked == []


def test_a_failed_save_undoes_neither_a_narrowing_nor_the_settings_page(tmp_path):
    ev = Events(answer=True)
    g = saved_guard(tmp_path, ev, settings={"input_mode": "borrow"})
    g.check()
    g.wait(5)
    path, saved = tmp_path / "settings.json", tmp_path / "accepted-config.json"
    was = saved.read_bytes()
    with open(saved, "rb"):
        path.write_text('{"input_mode": "never"}', encoding="utf-8")
        assert g.check() == []
    assert saved.read_bytes() == was and g.check() == [] and saved.read_bytes() != was
    with open(saved, "rb"):
        assert g.propose("settings", {"input_mode": "full"},
                         lambda: path.write_text('{"input_mode": "full"}', encoding="utf-8")) is None
    assert g.check() == []
    ev = Events()
    assert saved_guard(tmp_path, ev).check() == [] and ev.asked == []


@pytest.mark.parametrize("answer", [True, False])
def test_a_log_that_cannot_be_written_keeps_nobody_stopped(daemon, monkeypatch, answer):  # noqa: F811
    d, _, _ = daemon
    asked, write, disk = [], d.gw.log.write, {"full": False}

    def write_or_fail(*a, **k):
        if disk["full"]:
            raise OSError(28, "No space left on device")
        return write(*a, **k)

    monkeypatch.setattr(d.gw.log, "write", write_or_fail)  # first, so that the guard can't keep the real one
    g = d.start_config_guard(ask=lambda req: asked.append(req) or (True if len(asked) == 1 else answer), poll_s=60)
    g.wait(5)
    disk["full"] = True

    try:
        g.files["settings"].write_text('{"input_mode": "full"}', encoding="utf-8")
        assert g.check() and d.gw.status()["paused"]
        g.wait(5)
        assert len(asked) == 2 and not d.gw.status()["paused"] and g.check() == []
        assert (g.accepted("settings").get("input_mode") == "full") is answer
    finally:
        d.stop()


def test_a_name_no_file_can_hold_keeps_nobody_stopped(daemon):  # noqa: F811
    """Half an emoji, which JSON can write and UTF-8 can't."""
    d, _, _ = daemon
    g = d.start_config_guard(ask=lambda req: True, poll_s=60)
    g.wait(5)
    path = g.files["clients"]
    data = json.loads(path.read_text(encoding="utf-8"))
    try:
        for names in (["half \ud83c.exe"], []):
            data["clients"][0]["limits"] = {"deny_processes": names}
            path.write_text(json.dumps(data), encoding="utf-8")
            asked = g.check()
        g.wait(5)
        assert asked and not d.gw.status()["paused"] and g.check() == []
        assert "half \ud83c.exe" in d.gw.log.tail()[-2]["why"][0]
    finally:
        d.stop()


@pytest.mark.parametrize("second", [False, True])
def test_agents_wait_while_a_refused_file_cannot_be_put_back(tmp_path, second):
    old = {"clients": [_client("a")]}
    clients, settings = tmp_path / "clients.json", tmp_path / "settings.json"
    held = []

    def answer(req):
        if len(ev.asked) == 1:
            held.append(open(clients, "rb"))  # noqa: SIM115  another program keeps it from being replaced
            return False
        assert ev.resumed == [] and g.check()  # nobody acts on the file that was refused
        held[0].close()
        return second

    ev = Events(answer=answer)
    g = ev.guard(tmp_path, clients=old, settings={"input_mode": "never"})
    g.ask_again_s = 0.01
    new = {"clients": old["clients"] + [_client("intruder")]}
    clients.write_text(json.dumps(new), encoding="utf-8")
    settings.write_text('{"input_mode": "full"}', encoding="utf-8")
    g.check()
    g.wait(5)
    assert len(ev.asked) == 2 and ev.resumed == [CONFIG_PAUSE]
    again = ev.asked[1]["reason"]
    assert "couldn't be put back" in again and "intruder" in again and "input mode" not in again
    assert json.loads(settings.read_text(encoding="utf-8")) == {"input_mode": "never"} == g.accepted("settings")
    assert json.loads(clients.read_text(encoding="utf-8")) == (new if second else old) == g.accepted("clients")
    assert "config_restore_error" in [e for e, _ in ev.logged] and g.check() == []


@pytest.mark.parametrize("unanswered", [0, 2])
def test_a_refused_file_goes_back_without_a_second_answer_once_that_works(tmp_path, unanswered):
    """A virus scan has it open for a moment, or for longer, when they have said No and left."""
    old = {"clients": [_client("a")]}
    path = tmp_path / "clients.json"
    held = []

    def answer(req):
        if len(ev.asked) == 1:
            held.append(open(path, "rb"))  # noqa: SIM115
            return False
        if len(ev.asked) > unanswered:
            held[0].close()
        return None

    ev = Events(answer=answer)
    g = ev.guard(tmp_path, clients=old)
    g.ask_again_s = 0.05
    path.write_text(json.dumps({"clients": old["clients"] + [_client("intruder")]}), encoding="utf-8")
    if not unanswered:
        log = g._log

        def free(event, **fields):  # it is free again right after the first try
            log(event, **fields)
            if event == "config_restore_error":
                held[0].close()
        g._log = free
    g.check()
    g.wait(5)
    assert len(ev.asked) == 1 + unanswered and ev.resumed == [CONFIG_PAUSE]
    assert json.loads(path.read_text(encoding="utf-8")) == old == g.accepted("clients")
    assert [e for e, _ in ev.logged].count("config_restored") == 1 and g.check() == []


# -- who answered ----------------------------------------------------------------------------------

@pytest.mark.parametrize("yes", [True, False])
def test_the_log_says_who_answered_about_changed_settings(monkeypatch, daemon, yes):  # noqa: F811
    from overshoulder import askbox
    d, _, _ = daemon
    monkeypatch.setattr(approvals.ctypes.windll.user32, "MessageBeep", lambda kind: 1)
    monkeypatch.setattr(askbox, "ask", lambda *a: (True, True))
    g = d.start_config_guard(poll_s=60)
    g.wait(5)
    try:
        monkeypatch.setattr(askbox, "ask", lambda *a: (yes, True))
        path = g.files["settings"]
        path.write_text(json.dumps({"input_mode": "full"}), encoding="utf-8")
        assert g.check()
        g.wait(5)
        g.propose("settings", {"input_mode": "full", "listen_wsl": True}, lambda: None)
        g.propose("settings", {"input_mode": "never"}, lambda: None)  # nobody is asked
    finally:
        d.stop()
    rows = [r for r in d.gw.log.tail() if r["event"].startswith("config_") and r.get("file") == "settings"]
    names = ["config_accepted"] * 2 if yes else ["config_restored", "config_refused"]
    assert [r["event"] for r in rows[-3:]] == [*names, "config_accepted"]
    assert [r.get("answered_by") for r in rows[-3:]] == ["desktop (clicked by a program)"] * 2 + [None]
