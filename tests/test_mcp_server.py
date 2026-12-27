"""The daemon over real MCP streamable HTTP on loopback."""

import asyncio
import json
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    monkeypatch.setenv("OVERSHOULDER_HOME", str(tmp_path / "home"))
    import uvicorn

    from overshoulder.gateway.core import gateway_for_tests
    from overshoulder.server import Daemon
    from overshoulder.service import Service

    d = Daemon(Service(gateway_for_tests(tmp_path), shots_dir=tmp_path / "shots"))
    port = _free_port()
    app = d.build().streamable_http_app(host="127.0.0.1")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                           timeout_graceful_shutdown=1))  # a client may still be connected
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    token = d.gw.registry.add("mcp-test", window="allow")
    yield d, port, token
    server.should_exit = True
    t.join(timeout=10)


async def _call(port, token, tool, args=None):
    from mcp import ClientSession
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with create_mcp_http_client(headers=headers) as http:
        async with streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=http) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                if tool is None:
                    return await session.list_tools()
                return await session.call_tool(tool, args or {})


def call(port, token, tool, args=None):
    res = asyncio.run(_call(port, token, tool, args))
    if tool is None:
        return res
    texts = [c.text for c in res.content if getattr(c, "type", "") == "text"]
    try:
        return json.loads(texts[0]) if texts else res
    except json.JSONDecodeError:
        return {"raw": texts, "is_error": res.is_error}


def test_the_start_text_arrives_whole_and_the_details_are_in_the_tools(daemon):
    """Claude Code cuts a server's instructions at 4,096 characters: rules after that never reached an agent."""
    from overshoulder.server import INSTRUCTIONS
    from overshoulder.service import ACTIONS

    assert len(INSTRUCTIONS) <= 2600
    d, port, token = daemon
    tools = {t.name: t.description for t in call(port, token, None).tools}
    for name in ("windows", "take_scope", "observe", "find", "act", "steps", "watch", "mark", "wait_for",
                 "record_start", "record_stop", "redact", "release_scope"):
        assert name in tools and re.search(rf"\b{name}\b", INSTRUCTIONS), name
    for action in ACTIONS:
        assert action in tools["act"], action
    for word in ("never", "borrow", "full", "needs_real_input", "person_active", "paused", "dialog_closed"):
        assert word in tools["act"], word


def test_second_session_of_one_client_cannot_redirect_the_first(daemon):
    from tests.test_gateway import FakeScope, ok_checks

    d, port, token = daemon
    d.gw.checks = ok_checks()
    d.gw.scope_factory = lambda spec: FakeScope(owned=[int(spec.split(":")[1])])
    first = call(port, token, "take_scope", {"scope": "window:16", "read_only": True})
    assert first["ok"]
    second = call(port, token, "take_scope", {"scope": "window:32"})
    assert not second["ok"] and second["error"]["code"] == "lease_busy"
    assert second["session"] != first["session"]
    assert first["label"] == second["error"]["holder"] == "mcp-test 1"
    assert second["label"] == d.gw.leases.status()["queue"][0] == "mcp-test 2"
    assert d.gw.leases.all()[0].scope.owns_window(16)
    assert call(port, token, "release_scope", {"session": first["session"]})["released"]
    assert call(port, token, "take_scope", {"scope": "window:32", "session": second["session"]})["ok"]


def test_session_schema_and_errors_keep_the_key_private(daemon):
    from tests.test_gateway import FakeScope, ok_checks

    d, port, token = daemon
    d.gw.checks = ok_checks()
    d.gw.scope_factory = lambda spec: FakeScope()
    tools = call(port, token, None).tools
    required = {t.name for t in tools if "session" in t.input_schema.get("required", [])}
    assert required == {"observe", "find", "read", "act", "screenshot", "profile", "record_start", "record_stop",
                        "redact", "release_scope", "mark", "steps", "watch"}
    key = call(port, token, "take_scope", {"scope": "window:16"})["session"]
    assert "take_scope" in str(call(port, token, "release_scope"))
    assert key not in str(call(port, token, "act", {"session": key}))
    other = d.gw.registry.add("other", window="allow")
    for who, wrong in [(other, key), (token, ""), (token, "unknown")]:
        out = call(port, who, "release_scope", {"session": wrong})
        assert out["error"]["code"] == "lease_invalid" and "take_scope" in out["error"]["message"]
    assert d.gw.leases.all()
    assert key not in d.gw.log.path.read_text(encoding="utf-8")
    assert key not in json.dumps(d.gw.status())
    assert call(port, token, "status")["active"] == {"client": "mcp-test 1"}


def test_only_the_holder_can_wait_inside_a_busy_window(daemon, monkeypatch):
    from overshoulder import scope, settings, waits
    from overshoulder.driver import background, uia
    from overshoulder.driver.windows import Rect, WindowInfo
    from tests.test_gateway import FakeScope, ok_checks

    d, port, token = daemon
    d.gw.checks = ok_checks()
    d.gw.scope_factory = lambda spec: FakeScope()
    wins = [WindowInfo(16, "Notes", "Edit", 1, "notes.exe", Rect(0, 0, 100, 100))]
    monkeypatch.setattr(scope, "find_windows", lambda **kw: wins)
    monkeypatch.setattr(waits, "_windows", lambda agents_desktop: wins)
    monkeypatch.setattr(settings, "load_or_default", lambda: settings.Settings(waits_enabled=True))
    monkeypatch.setattr(background, "answers", lambda *args: True)
    monkeypatch.setattr(uia, "unreadable", lambda hwnd: False)
    looked = []
    monkeypatch.setattr(waits, "_elements", lambda hwnd, cond: looked.append(hwnd) or [])
    key = call(port, token, "take_scope", {"scope": "window:16"})["session"]
    assert call(port, token, "windows")["windows"][0]["in_use"] == "mcp-test 1"
    args = {"conditions": [{"kind": "element_gone", "hwnd": 16, "name": "Save"}], "timeout_s": 0}
    assert not call(port, token, "wait_for", args)["fired"] and not looked
    assert call(port, token, "wait_for", {**args, "session": key})["fired"] and looked == [16]

    for _ in range(2):
        d.gw.leases.answered("mcp-test", False)
    assert "until they let it go on" in str(call(port, token, "wait_for", args)["error"])
    d.gw.leases.let_go_on(["mcp-test"])

    waiter = waits.Waiter([{"kind": "window_appears", "process": "notes.exe"}], settings.load_or_default(),
                          busy=d.svc.busy_windows(None))
    call(port, token, "release_scope", {"session": key})
    waiter.refresh(settings.load_or_default(), busy=d.svc.busy_windows(None))
    assert waiter.check() is None


@pytest.mark.parametrize("queued", [False, True])
def test_wait_outlives_natural_expiry_but_cannot_look_inside_a_busy_window(daemon, monkeypatch, queued):
    from overshoulder import waits
    from tests.test_gateway import Clock, FakeScope, ok_checks

    d, port, token = daemon
    clock = Clock()
    d.gw.leases._clock = clock
    d.gw.checks = ok_checks()
    d.gw.scope_factory = lambda spec: FakeScope(owned=[16])
    key = call(port, token, "take_scope", {"scope": "window:16"})["session"]
    if queued:
        key = call(port, token, "take_scope", {"scope": "window:16"})["session"]

    def poll(*args, authorize, **kwargs):
        authorize()
        clock.t += 40 if queued else 130
        if not queued:
            client = d.gw.registry.authenticate(token)
            d.svc.acquire(token, "window:16", request=d.gw.leases.request(client, None, start=True))
        assert authorize()[-1](16)
        return {"fired": False}

    monkeypatch.setattr(waits, "wait", poll)
    assert call(port, token, "wait_for", {"session": key, "conditions": [{"kind": "window_appears"}]})["ok"]
    assert call(port, token, "release_scope", {"session": key})["error"]["code"] == "lease_invalid"


def test_lists_the_agent_tools(daemon):
    _, port, token = daemon
    names = {t.name for t in call(port, token, None).tools}
    assert {"windows", "take_scope", "observe", "find", "act", "release_scope", "status", "record_start",
            "record_stop", "redact", "annotate", "render", "wait_for", "profile", "mark", "steps",
            "watch"} <= names


@pytest.mark.skipif(not __import__("shutil").which("ffmpeg"), reason="needs ffmpeg on PATH")
def test_annotate_and_render_run_while_another_caller_holds_the_desktop(daemon):
    from tests.rechelpers import make_recording

    d, port, token = daemon
    rec = make_recording(d.svc.recordings_dir)
    meta = json.loads((rec / "meta.json").read_text(encoding="utf-8"))
    (rec / "meta.json").write_text(json.dumps({**meta, "client": "mcp-test"}), encoding="utf-8")
    results = {}

    def agent():
        results["add"] = call(port, token, "annotate", {"recording": "rec", "op": "add",
                                                        "item": {"kind": "redact", "rect": [20, 20, 120, 60]}})
        results["render"] = call(port, token, "render", {"recording": "rec", "gif": False, "zoom": "off"})

    with d._desk:  # someone else is driving the desktop for the whole time
        t = threading.Thread(target=agent)
        t.start()
        t.join(timeout=60)
        assert not t.is_alive(), "annotate/render waited for the desktop lock"
    assert results["add"]["ok"] and results["add"]["item"]["id"] == "a1"
    assert results["render"]["ok"] and results["render"]["steps"] == 2

    other = d.gw.registry.add("someone-else", window="allow")
    out = call(port, other, "render", {"recording": "rec"})
    assert out["ok"] is False and "another client" in out["error"]["message"]
    out = call(port, token, "annotate", {"recording": "rec", "op": "add", "item": {"kind": "laser"}})
    assert out["ok"] is False and out["error"]["code"] == "bad_request"


def test_tool_call_without_token_is_refused(daemon):
    _, port, _ = daemon
    out = call(port, None, "status")
    assert out["ok"] is False and out["error"]["code"] == "unauthorized"
    out = call(port, "os_not_a_real_token", "windows")
    assert out["ok"] is False and out["error"]["code"] == "unauthorized"


def test_screen_scope_is_refused_without_a_person_approving(daemon):
    _, port, token = daemon
    out = call(port, token, "take_scope", {"scope": "screen:all"})
    assert out["ok"] is False and out["error"]["code"] == "approval_denied"


def test_operator_endpoints_need_the_operator_key(daemon):
    d, port, _ = daemon
    req = urllib.request.Request(f"http://127.0.0.1:{port}/operator/resume", data=b"{}", method="POST")
    with pytest.raises(urllib.error.HTTPError) as ex:
        urllib.request.urlopen(req, timeout=5)
    assert ex.value.code == 403
    ok = urllib.request.Request(f"http://127.0.0.1:{port}/operator/panic", data=b'{"reason": "test"}',
                                method="POST", headers={"x-overshoulder-operator": d.operator_key,
                                                        "content-type": "application/json"})
    body = json.loads(urllib.request.urlopen(ok, timeout=5).read())
    assert body["status"]["paused"]


HALF = "Party \ud83c"  # apps cut names in the middle of an emoji


@pytest.mark.parametrize("tool, args", [("act", {"action": "click", "ref": "e1"}), ("annotate", {"recording": "r"})])
def test_the_agent_gets_its_answer_with_half_an_emoji_in_it(daemon, monkeypatch, tool, args):
    """Without one it would take a click that is done for one that failed, and send it again."""
    d, port, token = daemon
    if tool == "act":
        from tests.test_gateway import FakeScope, ok_checks

        d.gw.checks = ok_checks()
        d.gw.scope_factory = lambda spec: FakeScope()
        args = {**args, "session": call(port, token, "take_scope", {"scope": "window:16"})["session"]}
    monkeypatch.setattr(d.svc, tool, lambda *a, **k: {"ok": True, HALF: [{"name": HALF, "n": 1, "x": None}]})
    assert call(port, token, tool, args) == {"ok": True, "Party \ufffd": [{"name": "Party \ufffd", "n": 1, "x": None}]}


@pytest.mark.parametrize("verb", ["status", "panic", "beat"])
def test_the_watchdog_gets_its_answer_with_half_an_emoji_in_the_windows_title(daemon, monkeypatch, verb):
    from overshoulder.watchdog import Operator
    d, port, _ = daemon
    status = d.gw.status
    monkeypatch.setattr(d.gw, "status", lambda: {**status(), "active": {"scope": {"title": HALF}}})
    op = Operator(port, d.operator_key)
    if verb == "status":
        got = op._req("status", method="GET")
    elif verb == "panic":
        got = op.panic("panic key")["status"]
    else:
        got = op._req("beat", {"hotkey": "ctrl+alt+p", "held": True, "age_s": 0.0, "pid": 1})["status"]
    assert got["active"]["scope"]["title"] == "Party \ufffd"


def test_answered_status_polls_stay_out_of_the_access_log(tmp_path, monkeypatch):
    """The watchdog sends its sign of life every 250 ms; logging each one grew serve.log by ~22 MB a day."""
    import logging

    import uvicorn

    from overshoulder.gateway.core import gateway_for_tests
    from overshoulder.server import Daemon, _QuietStatusPolls, quiet_status_polls
    from overshoulder.service import Service

    monkeypatch.setenv("OVERSHOULDER_HOME", str(tmp_path / "home"))
    d = Daemon(Service(gateway_for_tests(tmp_path), shots_dir=tmp_path / "shots"))
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(d.build().streamable_http_app(host="127.0.0.1"), host="127.0.0.1",
                                           port=port, log_level="info"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    access = logging.getLogger("uvicorn.access")
    lines = []
    handler = logging.Handler()
    handler.emit = lambda r: lines.append(r.getMessage())
    access.addHandler(handler)
    key = {"x-overshoulder-operator": d.operator_key}

    def get(path, headers=None, data=None):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers or {}, data=data,
                                     method="POST" if data is not None else "GET")
        try:
            urllib.request.urlopen(req, timeout=5).read()
        except urllib.error.HTTPError:
            pass

    try:
        get("/operator/status", key)
        assert any("/operator/status" in x and x.endswith("200") for x in lines), lines  # the capture works
        quiet_status_polls()
        lines.clear()
        beat = json.dumps({"hotkey": "ctrl+alt+p", "held": True, "age_s": 0, "pid": 1}).encode()
        get("/operator/status", key)
        get("/operator/beat", key, beat)
        get("/operator/status")  # refused: still logged
        get("/operator/beat", None, beat)
        get("/operator/resume", {**key, "content-type": "application/json"}, b"{}")
        assert not any(x.endswith("200") and "/operator/resume" not in x for x in lines), lines
        for path in ("/operator/status", "/operator/beat"):
            assert any(path in x and x.endswith("403") for x in lines), lines
        assert any("/operator/resume" in x for x in lines), lines
    finally:
        access.removeHandler(handler)
        for f in [f for f in access.filters if isinstance(f, _QuietStatusPolls)]:
            access.removeFilter(f)
        server.should_exit = True
        t.join(timeout=10)


def test_a_gateway_takes_its_port_before_anything_else_starts(tmp_path, monkeypatch):
    """One that finds it taken must not have asked the person about changed settings by then."""
    from overshoulder import cli, server

    class Started(Exception):
        pass

    def start(port):
        for address in ("127.0.0.1", "127.0.0.2"):
            for option in (socket.SO_EXCLUSIVEADDRUSE, socket.SO_REUSEADDR):
                with socket.socket() as other, pytest.raises(OSError):
                    other.setsockopt(socket.SOL_SOCKET, option, 1)
                    other.bind((address, port))
        raise Started

    monkeypatch.setattr(server, "Daemon", start)
    monkeypatch.setattr(server, "PORT_WAIT_S", 0)
    with pytest.raises(Started):
        server.serve(_free_port())
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        port = other.getsockname()[1]
        with pytest.raises(SystemExit) as ended:
            cli.main(["--port", str(port), "serve"])
    assert f"port {port}" in ended.value.code and "still runs" in ended.value.code


def test_a_gateway_waits_for_a_port_that_is_about_to_be_free(monkeypatch, capsys):
    """At an update the one before it may still be ending. 0.2.1 gave up at once, and no gateway ran."""
    from overshoulder import server

    class Started(Exception):
        pass

    def start(port):
        raise Started

    monkeypatch.setattr(server, "Daemon", start)
    other = socket.socket()
    other.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    other.bind(("127.0.0.1", 0))
    other.listen()
    port = other.getsockname()[1]
    freed = threading.Timer(1, other.close)
    freed.start()
    began = time.monotonic()
    try:
        with pytest.raises(Started):
            server.serve(port)
    finally:
        freed.join()
    assert 0.9 < time.monotonic() - began < 10
    assert capsys.readouterr().out.count(f"port {port} is taken") == 1


def test_foreign_host_header_is_rejected(daemon):
    _, port, token = daemon
    req = urllib.request.Request(f"http://127.0.0.1:{port}/mcp", data=b"{}", method="POST",
                                 headers={"Host": "evil.example", "content-type": "application/json",
                                          "accept": "application/json, text/event-stream",
                                          "Authorization": f"Bearer {token}"})
    with pytest.raises(urllib.error.HTTPError) as ex:
        urllib.request.urlopen(req, timeout=5)
    assert ex.value.code in (403, 421)


@pytest.mark.desktop
def test_agent_drives_calculator_over_mcp(daemon):
    _, port, token = daemon
    subprocess.Popen(["calc.exe"])
    hwnd = None
    for _ in range(80):
        wins = call(port, token, "windows", {"title_re": "^Calculator$"})["windows"]
        if wins:
            hwnd = wins[0]["hwnd"]
            break
        time.sleep(0.25)
    assert hwnd
    try:
        session = call(port, token, "take_scope", {"scope": f"window:{hwnd}"})["session"]
        for aid in ("clearButton", "num6Button", "multiplyButton", "num7Button", "equalButton"):
            ref = call(port, token, "find", {"auto_id": aid, "session": session})["elements"][0]["ref"]
            assert call(port, token, "act", {"action": "invoke", "ref": ref, "session": session})["ok"]
        res = call(port, token, "find", {"auto_id": "CalculatorResults", "session": session})["elements"][0]
        assert res["name"].strip().endswith("42")
        assert call(port, token, "release_scope", {"session": session})["released"]
    finally:
        from pywinauto import Desktop
        try:
            Desktop(backend="uia").window(handle=hwnd).close()
        except Exception:
            pass


def test_input_mode_refusals_reach_the_agent_as_structured_errors(daemon):
    from overshoulder.gateway.errors import NeedsRealInput, PersonActive

    d, _, _ = daemon
    for err in (NeedsRealInput("input mode is never"), PersonActive("the person is typing")):
        def boom(err=err):
            raise err
        assert d.call(boom) == {"ok": False, "error": {"code": err.code, "message": str(err)}}
