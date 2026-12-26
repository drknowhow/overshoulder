import contextlib
import ctypes
import json
import sys
import threading
import time
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from overshoulder import actions  # noqa: E402
from overshoulder import scope as sc  # noqa: E402
from overshoulder.driver import person, uia  # noqa: E402
from overshoulder.driver.windows import Rect  # noqa: E402
from overshoulder.gateway import core, policy  # noqa: E402
from overshoulder.gateway import errors as E  # noqa: E402
from overshoulder.gateway.core import Checks, Target, gateway_for_tests  # noqa: E402
from overshoulder.gateway.lease import QUEUE_STALE_S, LeaseManager  # noqa: E402
from overshoulder.gateway.policy import Takes  # noqa: E402


class FakeScope:
    kind = "window"

    def __init__(self, alive=True, owned=(0x10,)):
        self._bounds, self.alive, self.owned = Rect(0, 0, 100, 100), alive, set(owned)

    def describe(self):
        return {"kind": self.kind}

    def bounds(self):
        return self._bounds

    def check_alive(self):
        if not self.alive:
            raise sc.ScopeStale("gone")

    def owns_window(self, hwnd):
        return hwnd in self.owned


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


DOC_FOCUS = {"name": "", "type": "Document", "pid": 1, "password": False, "hwnd": 0x10}
PERSON_WINDOW = 0x99  # the person's own app, in front unless a test says otherwise


class FakeWatch:
    seen = moved = False
    ok = True
    pressed = None  # what the person's last mouse press was on
    switched_at = 0.0

    def __init__(self, on_press=None):
        self.on_press = on_press

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def ok_checks(**over):
    base = dict(desktop=lambda: None, not_elevated=lambda pid: None, foreground_in_scope=lambda s: 0x10,
                window_at_point=lambda s, x, y: 0x10, element_at_point=lambda x, y: None,
                focused_element=lambda: dict(DOC_FOCUS), pid_of=lambda h: 1,
                scope_focus=lambda s: dict(DOC_FOCUS), element_in_scope_at=lambda s, x, y: None,
                label_at=lambda s, x, y: "",
                root_of=lambda h: h, is_password_window=lambda h: False, person_idle_s=lambda: 999.0,
                foreground=lambda: PERSON_WINDOW, bring_forward=lambda h: True,
                desk_state=lambda: ((7, 8), PERSON_WINDOW),
                restore_desk=lambda s: {"cursor": True, "foreground": True}, hold_front=lambda *a: None,
                person_watch=FakeWatch, follow_focus=lambda: None, watch_acts=lambda did: None,
                left_open=lambda s, front: False,
                window_processes=lambda h: ["app.exe"], pid_process=lambda pid: "app.exe",
                dialog_text=lambda h: "", buttons=lambda h: [], menu_items=lambda h: [], file_dialog=lambda h: False,
                takes=lambda h, at=None: Takes.NOTHING, draws_controls=lambda h: False,
                shown_buttons=lambda h, focus=0: [])
    return Checks(**{**base, **over})


@pytest.fixture
def gw(tmp_path):
    scope = FakeScope()
    g = gateway_for_tests(tmp_path, checks=ok_checks(picture=lambda s, r: b"png"), scope_factory=lambda spec: scope)
    token = g.registry.add("agent-a", window="allow")
    lease = g.acquire(token, "window:16")
    return g, token, lease["lease_id"], scope


def rows(g):
    return [json.loads(x) for x in g.log.path.read_text(encoding="utf-8").splitlines()]


# -- lease ---------------------------------------------------------------------------------------

def test_second_client_queues_behind_the_holder():
    lm = LeaseManager(clock=Clock())
    lm.acquire("a", FakeScope())
    with pytest.raises(E.LeaseBusy) as ex:
        lm.acquire("b", FakeScope())
    assert ex.value.holder == "a" and ex.value.position == 1


def test_queue_head_gets_the_lease_before_later_clients():
    lm = LeaseManager(clock=Clock())
    held = lm.acquire("a", FakeScope())
    for c in ("b", "c"):
        with pytest.raises(E.LeaseBusy):
            lm.acquire(c, FakeScope())
    lm.release(held.id, "a")
    with pytest.raises(E.LeaseBusy):
        lm.acquire("c", FakeScope())
    assert lm.acquire("b", FakeScope()).client == "b"


def test_abandoned_queue_entry_stops_blocking_others():
    clock = Clock()
    lm = LeaseManager(clock=clock)
    held = lm.acquire("a", FakeScope())
    with pytest.raises(E.LeaseBusy):
        lm.acquire("b", FakeScope())
    lm.release(held.id, "a")
    clock.t += QUEUE_STALE_S + 1
    assert lm.acquire("c", FakeScope()).client == "c"


def test_lease_expires_without_heartbeat():
    clock = Clock()
    lm = LeaseManager(clock=clock)
    lease = lm.acquire("a", FakeScope(), ttl_s=10)
    clock.t += 5
    lm.heartbeat(lease.id, "a")
    clock.t += 9
    lm.check(lease.id, "a")
    clock.t += 2
    with pytest.raises(E.LeaseInvalid):
        lm.check(lease.id, "a")


def test_revoked_lease_stays_revoked():
    lm = LeaseManager(clock=Clock())
    lease = lm.acquire("a", FakeScope())
    lm.revoke("panic key")
    with pytest.raises(E.LeaseRevoked):
        lm.check(lease.id, "a")


def test_pause_blocks_actions_and_new_leases():
    lm = LeaseManager(clock=Clock())
    lease = lm.acquire("a", FakeScope())
    lm.pause("operator pause")
    with pytest.raises(E.Paused):
        lm.check(lease.id, "a", human_ok=True)
    with pytest.raises(E.Paused):
        lm.acquire("b", FakeScope())
    lm.resume()
    lm.check(lease.id, "a")


def test_a_human_pause_holds_back_only_the_persons_input():
    lm = LeaseManager(clock=Clock())
    lease = lm.acquire("a", FakeScope())
    lm.pause("human input")
    with pytest.raises(E.Paused):
        lm.check(lease.id, "a")
    assert lm.check(lease.id, "a", human_ok=True) is lease
    lm.release(lease.id, "a")
    assert lm.acquire("b", FakeScope())  # taking a scope does not touch the person's input


def test_background_and_read_actions_go_on_while_the_person_uses_the_pc(gw):
    g, token, lease_id, _ = gw
    g.pause("human input")
    assert g.run(token, lease_id, "observe", lambda t, p: {}, read_only=True)["ok"]
    out = g.run(token, lease_id, "type", lambda t, p: (p["abort"](), p["background_target"](0x10, typing=True)),
                params={"text": "hi"})
    assert out["ok"]


def test_background_work_stops_when_the_person_works_in_the_agents_window(gw):
    """Also where Windows doesn't let us watch for their clicks and keys. With that, see test_presence.py."""
    g, token, lease_id, _ = gw
    g.pause("human input")
    g.checks.foreground = lambda: 0x10  # the person clicked into the scope's window
    with pytest.raises(E.PersonActive):
        g.run(token, lease_id, "type", lambda t, p: p["abort"](), params={"text": "hi"})


def test_real_input_waits_out_a_brief_human_pause(gw):
    import threading
    g, token, lease_id, _ = gw
    g.pause("human input")
    threading.Timer(0.5, lambda: g.resume(only_if="human input")).start()
    out = g.run(token, lease_id, "click", lambda t, p: real(p), target=Target("point", x=5, y=5))
    assert out["ok"]


def test_action_does_not_wait_out_a_panic(gw):
    g, token, lease_id, _ = gw
    g.human_wait_s = 5
    g.panic()
    import time as _t
    t0 = _t.monotonic()
    with pytest.raises(E.LeaseRevoked):
        g.run(token, lease_id, "observe", lambda t, p: {}, read_only=True)
    assert _t.monotonic() - t0 < 1


def test_an_app_keeps_its_own_focus_until_the_lease_ends(gw):
    """A list that opens while an agent types closes without it."""
    g, token, lease_id, _ = gw
    left = threading.Event()
    g.checks.leave_focus = lambda hwnd, wanted: hwnd == 0x10 and not wanted() and left.set()
    g.checks.own_focus = lambda hwnd, wanted: wanted()
    kept = {}

    def take(t, p):
        kept["take"] = p["take_focus"]
        return {"background": p["take_focus"](0x10)}

    g.run(token, lease_id, "type", take, params={"text": "a"})
    g.run(token, lease_id, "observe", lambda t, p: {}, read_only=True)
    assert not left.wait(0.1)
    g.release(token, lease_id)
    assert left.wait(5)
    g.checks.own_focus = lambda hwnd, wanted: pytest.fail("the lease has ended")
    with pytest.raises(E.LeaseInvalid):
        kept["take"](0x10)


def test_a_window_they_minimized_is_open_for_agents_until_the_last_one_is_done(gw):
    """It opens before the app is asked whether it answers: Windows puts some to sleep while they are minimized."""
    g, token, lease_id, scope = gw
    scope.binding = SimpleNamespace(hwnd=0x10, pid=1)
    did, closed = [], threading.Event()
    g.checks.open_unseen = lambda hwnd: did.append(("open", hwnd)) or True
    g.checks.answers = lambda hwnd: did.append(("asked", hwnd)) or True
    g.checks.close_unseen = lambda hwnd: (did.append(("closed", hwnd)), closed.set())
    g.run(token, lease_id, "observe", lambda t, p: {}, read_only=True)
    assert did[:2] == [("open", 0x10), ("asked", 0x10)]
    b = g.registry.add("agent-b", window="allow")
    other = g.acquire(b, "window:16", watch=True)["lease_id"]
    g.release(token, lease_id)
    assert not closed.wait(0.3)
    g.release(b, other)
    assert closed.wait(5) and did[-1] == ("closed", 0x10)


def test_a_window_that_was_open_anyway_is_not_minimized(gw):
    g, token, lease_id, scope = gw
    scope.binding = SimpleNamespace(hwnd=0x10, pid=1)
    g.checks.open_unseen = lambda hwnd: False
    closed = threading.Event()
    g.checks.close_unseen = lambda hwnd: closed.set()
    g.run(token, lease_id, "observe", lambda t, p: {}, read_only=True)
    g.release(token, lease_id)
    assert not closed.wait(0.2)


@pytest.mark.parametrize("unseen, brought", [(0, []), (1, [0x10])])
def test_a_window_in_front_that_nobody_sees_is_shown_before_their_mouse_is_used_there(gw, unseen, brought):
    """Their mouse would go through it."""
    g, _, _, scope = gw
    scope.binding = SimpleNamespace(hwnd=0x10, pid=1)
    did = []
    g._scope_in_front = lambda scope: True
    g.checks.unseen, g.checks.bring_forward = lambda hwnd: unseen, did.append
    assert g._bring_scope_forward(scope, None) == bool(brought) and did == brought


def test_the_focus_of_an_app_is_left_between_the_steps_of_others(gw):
    """Leaving it has a guard of the person's window, which would end the one of a step under way."""
    g, token, lease_id, _ = gw
    left = threading.Event()
    g.checks.own_focus, g.checks.leave_focus = lambda hwnd, wanted: True, lambda hwnd, wanted: left.set()
    g.run(token, lease_id, "type", lambda t, p: {"background": p["take_focus"](0x10)}, params={"text": "a"})
    with g.turn:
        g.release(token, lease_id)
        assert not left.wait(0.2)
    assert left.wait(5)


def test_a_focus_that_an_app_gets_as_the_lease_ends_is_taken_back_and_the_next_agent_keeps_its_own(gw):
    g, token, lease_id, _ = gw
    order, inside, go_on = [], threading.Event(), threading.Event()
    late = []  # what a busy app does only when nobody waits for it any more

    def slow(hwnd, wanted):
        late.append(wanted)
        if not order:
            inside.set()
            assert go_on.wait(5)
        order.append("taken")
        return True

    def leave(hwnd, wanted):
        late.append(wanted)
        order.append("left")

    g.checks.own_focus, g.checks.leave_focus = slow, leave

    def step(lease):
        g.run(token, lease, "type", lambda t, p: {"background": p["take_focus"](0x10)}, params={"text": "a"})

    first = threading.Thread(target=lambda: step(lease_id), daemon=True)
    first.start()
    assert inside.wait(5)
    g.release(token, lease_id)
    second = g.acquire(token, "window:16")["lease_id"]
    go_on.set()
    first.join(5)
    end = time.monotonic() + 5
    while "left" not in order and time.monotonic() < end:
        time.sleep(0.01)
    assert not any(wanted() for wanted in late)
    step(second)
    assert order == ["taken", "left", "taken"] and all(wanted() for wanted in late)


def test_the_persons_input_is_for_a_step_that_was_tried_without_it_and_looked_at(gw):
    """In December agents chose it for 166 of 213 steps."""
    g, token, lease_id, _ = gw

    def step(action="click", at=(5, 5), raises=None, background=True, **params):
        """Whether an agent would get the person's input for this step now. Then the step is done."""
        got = []

        def perform(t, p):
            got.append(p["tried"])
            if raises:
                raise raises
            return {"background": background}

        with pytest.raises(type(raises)) if raises else contextlib.nullcontext():
            g.run(token, lease_id, action, perform, target=Target("point", x=at[0], y=at[1]) if at else None,
                  params=params)
        return got[0]

    def look(action="observe"):
        g.run(token, lease_id, action, lambda t, p: {}, read_only=True)

    assert not step() and not step()  # done directly, twice, but nobody has looked
    look("profile")  # says nothing about the window
    assert not step()
    look()
    assert step(at=(8, 9)) and not step(at=(40, 5)) and not step("double_click")
    look()
    assert step("double_click") and step(at=(40, 5))
    assert not step(at=(40, 5))  # once more takes another look, also after a step with their input
    look()
    assert step(at=(40, 5), background=False)
    look()
    assert not step(at=(40, 5))  # done with their input, it is tried without it again first

    assert not step(at=(70, 70), raises=E.NeedsRealInput("nothing was sent"))
    look()
    assert not step(at=(70, 70), raises=E.NoAnswer("sent, and nothing shows"))
    look()
    assert step(at=(70, 70), background=False)

    assert not step("hotkey", at=None, combo="ctrl+b")
    look("screenshot")
    assert step("hotkey", at=None, combo="ctrl+b") and not step("hotkey", at=None, combo="ctrl+i")

    assert not step("type", text="one")
    look("read_value")
    assert step("type", text="two") and not step("type", at=(40, 40), text="two")
    assert not step("type", at=None, text="two")  # the field with the focus may be any
    look()
    assert step("type", at=None, text="three") and not step("type", at=(90, 90), text="three")
    look()
    g.checks.scope_focus = lambda s: {**DOC_FOCUS, "name": "another field"}
    assert not step("type", at=None, text="four")

    assert not any("tried" in row["params"] for row in rows(g) if row["event"] == "action")


def test_human_pause_that_outlasts_the_wait_is_reported(gw):
    g, token, lease_id, _ = gw
    g.human_wait_s = 0.3
    g.pause("human input")
    with pytest.raises(E.Paused):
        g.run(token, lease_id, "click", lambda t, p: real(p), target=Target("point", x=5, y=5))


def test_automatic_resume_cannot_undo_a_panic(tmp_path):
    g = gateway_for_tests(tmp_path, checks=ok_checks(), scope_factory=lambda s: FakeScope())
    g.pause("human input")
    assert g.resume(only_if="human input")
    g.panic()
    assert not g.resume(only_if="human input")
    assert g.status()["paused"]


def test_status_reports_scope_bounds_for_the_outline():
    lm = LeaseManager(clock=Clock())
    lm.acquire("a", FakeScope())
    assert lm.status()["active"]["bounds"] == [0, 0, 100, 100]


def test_other_client_cannot_use_a_stolen_lease_id():
    lm = LeaseManager(clock=Clock())
    lease = lm.acquire("a", FakeScope())
    with pytest.raises(E.LeaseInvalid):
        lm.check(lease.id, "b")


# -- clients -------------------------------------------------------------------------------------

def test_registry_stores_only_token_hashes(tmp_path):
    from overshoulder.gateway.clients import ClientRegistry
    reg = ClientRegistry(tmp_path / "c.json")
    token = reg.add("agent-a", window="allow")
    assert token not in (tmp_path / "c.json").read_text()
    assert ClientRegistry(tmp_path / "c.json").authenticate(token).name == "agent-a"
    with pytest.raises(E.Unauthorized):
        reg.authenticate("os_wrong")


def test_screen_scope_needs_approval_by_default(tmp_path):
    screen = FakeScope()
    screen.kind = "screen"
    g = gateway_for_tests(tmp_path, checks=ok_checks(), scope_factory=lambda s: screen)
    token = g.registry.add("agent-a", window="allow")
    with pytest.raises(E.ApprovalDenied):
        g.acquire(token, "screen:all")
    g.approver = policy.CallbackApprover(lambda req: req["kind"] == "lease")
    assert g.acquire(token, "screen:all")["lease_id"]


def test_the_focus_is_followed_once_an_agent_has_a_window(tmp_path):
    began = []
    g = gateway_for_tests(tmp_path, checks=ok_checks(follow_focus=lambda: began.append(1)),
                          scope_factory=lambda s: FakeScope())
    token = g.registry.add("agent-a", window="allow")
    assert not began
    g.acquire(token, "window:16")
    assert began


def test_denied_grant_refuses_the_scope_kind(tmp_path):
    g = gateway_for_tests(tmp_path, checks=ok_checks(), scope_factory=lambda s: FakeScope())
    token = g.registry.add("agent-a", window="deny")
    with pytest.raises(E.NotGranted):
        g.acquire(token, "window:16")


# -- action pipeline -----------------------------------------------------------------------------

def test_action_runs_once_and_is_logged(gw):
    g, token, lease_id, _ = gw
    calls = []
    out = g.run(token, lease_id, "click", lambda t, p: calls.append(1) or "clicked",
                target=Target("point", x=10, y=10))
    assert out["ok"] and calls == [1]
    last = rows(g)[-1]
    assert last["event"] == "action" and last["ok"] and last["action"] == "click"


def test_an_action_on_a_name_with_half_an_emoji_is_reported_as_done(gw):
    """Apps cut names in the middle of one, and after an error the agent would send the click again."""
    g, token, lease_id, _ = gw
    t = Target("element", rect=Rect(0, 0, 9, 9), name="Party \ud83c", control_type="ListItem")
    assert g.run(token, lease_id, "click", lambda t, p: "clicked", target=t)["ok"]
    assert rows(g)[-1]["target"]["name"] == "Party \ud83c" == g.log.tail(1)[0]["target"]["name"]


def test_a_panic_and_a_pause_stand_though_nothing_can_be_written(gw, tmp_path, monkeypatch):
    g, token, lease_id, _ = gw

    def full(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(g.log, "write", full)
    monkeypatch.setattr(g, "_panic_file", tmp_path)  # a folder, which can't be written either
    g.pause("changed settings", "config")
    assert g.status()["paused"] and g.unpause("config") and not g.status()["paused"]
    g.panic("panic key")
    assert "panic key" in g.status()["paused"]
    g.approver = policy.CallbackApprover(lambda req: False)
    assert not g.resume()
    g.approver = policy.CallbackApprover(lambda req: True)
    assert g.resume() and not g.status()["paused"]


def test_point_outside_scope_is_refused_and_not_performed(gw):
    g, token, lease_id, _ = gw
    calls = []
    with pytest.raises(sc.OutOfScope):
        g.run(token, lease_id, "click", lambda t, p: calls.append(1), target=Target("point", x=150, y=10))
    assert calls == []
    assert rows(g)[-1]["error"]["code"] == "out_of_scope"


def test_target_that_moved_since_observe_is_stale(gw):
    g, token, lease_id, _ = gw
    moved = Target("element", rect=Rect(20, 20, 40, 40), name="OK")
    t = Target("element", rect=Rect(10, 10, 30, 30), name="OK", revalidate=lambda: moved)
    with pytest.raises(E.TargetStale):
        g.run(token, lease_id, "click", lambda t, p: None, target=t)


def test_target_that_vanished_is_stale(gw):
    g, token, lease_id, _ = gw
    t = Target("element", rect=Rect(10, 10, 30, 30), revalidate=lambda: None)
    with pytest.raises(E.TargetStale):
        g.run(token, lease_id, "click", lambda t, p: None, target=t)


def test_hidden_input_element_can_be_typed_into_but_not_clicked(gw):
    g, token, lease_id, _ = gw
    hidden = Target("element", rect=Rect(0, 0, 0, 0), hwnd=0x10, control_type="Edit")
    assert g.run(token, lease_id, "type", lambda t, p: None, target=hidden, params={"text": "x"})["ok"]
    with pytest.raises(sc.OutOfScope):
        g.run(token, lease_id, "click", lambda t, p: None, target=hidden)
    outside = Target("element", rect=Rect(0, 0, 0, 0), hwnd=0x99, control_type="Edit")
    with pytest.raises(sc.OutOfScope):
        g.run(token, lease_id, "type", lambda t, p: None, target=outside, params={"text": "x"})


def test_element_in_a_window_outside_scope_is_refused(gw):
    g, token, lease_id, _ = gw
    t = Target("element", rect=Rect(10, 10, 30, 30), hwnd=0x99)
    with pytest.raises(sc.OutOfScope):
        g.run(token, lease_id, "click", lambda t, p: None, target=t)


def test_typing_into_password_field_is_a_hard_deny(gw):
    g, token, lease_id, _ = gw
    t = Target("element", rect=Rect(10, 10, 30, 30), is_password=True)
    with pytest.raises(E.Denied):
        g.run(token, lease_id, "type", lambda t, p: None, target=t, params={"text": "x"})


def test_consequential_click_needs_approval(gw):
    g, token, lease_id, _ = gw
    send = Target("element", rect=Rect(10, 10, 30, 30), name="Send")
    with pytest.raises(E.ApprovalDenied):
        g.run(token, lease_id, "click", lambda t, p: None, target=send)
    seen = []
    g.approver = policy.CallbackApprover(lambda req: seen.append(req) or True)
    assert g.run(token, lease_id, "click", lambda t, p: "sent", target=send)["ok"]
    assert seen[0]["reason"] == "click on 'Send'"


def test_read_only_observe_skips_approval_and_focus(gw):
    g, token, lease_id, _ = gw
    g.checks.foreground_in_scope = lambda s: (_ for _ in ()).throw(AssertionError("focus checked"))
    t = Target("element", rect=Rect(10, 10, 30, 30), name="Delete")
    assert g.run(token, lease_id, "observe", lambda t, p: {}, target=t, read_only=True)["ok"]




def test_secure_desktop_blocks_every_action(gw):
    g, token, lease_id, _ = gw

    def secure():
        raise E.Denied("secure desktop")

    g.checks.desktop = secure
    with pytest.raises(E.Denied):
        g.run(token, lease_id, "observe", lambda t, p: {}, read_only=True)


def test_elevated_target_process_is_denied(gw):
    g, token, lease_id, _ = gw

    def elevated(pid):
        raise E.Denied("elevated")

    g.checks.not_elevated = elevated
    with pytest.raises(E.Denied):
        g.run(token, lease_id, "click", lambda t, p: None, target=Target("point", x=5, y=5, pid=42))


def test_failed_verify_is_reported_and_logged(gw):
    g, token, lease_id, _ = gw
    with pytest.raises(E.VerifyFailed):
        g.run(token, lease_id, "click", lambda t, p: None, target=Target("point", x=5, y=5),
              verify=lambda t, p, r: {"ok": False})
    assert rows(g)[-1]["error"]["code"] == "verify_failed"


def test_panic_revokes_and_next_action_is_refused(gw):
    g, token, lease_id, _ = gw
    g.panic()
    with pytest.raises(E.LeaseRevoked):
        g.run(token, lease_id, "observe", lambda t, p: {}, read_only=True)
    assert any(r["event"] == "lease_revoked" for r in rows(g))


def test_dead_scope_is_refused(gw):
    g, token, lease_id, scope = gw
    scope.alive = False
    with pytest.raises(sc.ScopeStale):
        g.run(token, lease_id, "observe", lambda t, p: {}, read_only=True)


def test_secret_params_never_reach_the_log(gw):
    g, token, lease_id, _ = gw
    g.run(token, lease_id, "observe", lambda t, p: {}, params={"secret": "hunter2", "q": 1}, read_only=True)
    assert "hunter2" not in g.log.path.read_text(encoding="utf-8")


# -- policy (real Win32 checks against this process) --------------------------------------------

def test_approval_reason_matches_generic_words_only():
    assert policy.approval_reason("click", "Delete file")
    assert policy.approval_reason("click", "Buy now")
    assert policy.approval_reason("click", "Deleted items") is None
    assert policy.approval_reason("click", "Open") is None
    assert policy.approval_reason("hotkey", params={"combo": "Alt+F4"})
    assert policy.approval_reason("hotkey", params={"combo": "ctrl+b"}) is None


def test_this_process_can_inspect_its_own_elevation():
    import os
    assert policy.process_elevated(os.getpid()) in (True, False)


def test_unknown_process_is_treated_as_elevated():
    with pytest.raises(E.Denied):
        policy.require_not_elevated(4, check=lambda pid: None)


@pytest.mark.desktop
def test_interactive_session_input_desktop_is_default():
    assert policy.input_desktop_name() == "Default"
    policy.require_default_desktop()


# -- review findings (2026-10-20) ---------------------------------------------------------------

def test_panic_mid_type_stops_the_remaining_characters(gw):
    g, token, lease_id, _ = gw
    typed = []

    def perform(t, p):
        for i, ch in enumerate("abcdef"):
            p["abort"]()
            typed.append(ch)
            if i == 1:
                g.panic()

    with pytest.raises(E.LeaseRevoked):
        g.run(token, lease_id, "type", perform, params={"text": "abcdef"})
    assert typed == ["a", "b"]


def test_panic_pauses_so_the_client_cannot_reacquire(gw):
    g, token, _, _ = gw
    g.panic()
    with pytest.raises(E.Paused):
        g.acquire(token, "window:16")
    g.approver = policy.CallbackApprover(lambda req: True)  # the person says yes on screen
    assert g.resume()
    assert g.acquire(token, "window:16")["lease_id"]





@pytest.mark.parametrize("combo", ["alt+shift+f4", "ctrl+del", "alt+del", "ctrl+shift+f4", "del", "Shift+Del",
                                   "shift+ctrl+delete", "F4+Alt", "ctrl+s", "ctrl+w",
                                   "ctrl+shift+w", "ctrl+q", "ctrl+f4"])
def test_hotkey_spellings_of_consequential_keys_need_approval(gw, combo):
    g, token, lease_id, _ = gw
    with pytest.raises(E.ApprovalDenied):
        g.run(token, lease_id, "hotkey", lambda t, p: None, params={"combo": combo})


def test_ctrl_d_asks_only_where_it_deletes(gw, monkeypatch):
    g, token, lease_id, _ = gw
    cls = ["Notepad"]
    monkeypatch.setattr(core.w, "class_name", lambda h: cls[0])
    d = {"combo": "Ctrl+D"}
    assert g.run(token, lease_id, "hotkey", lambda t, p: "ok", params=d)["ok"]
    for cls[0], program in (("CabinetWClass", "explorer.exe"), ("rctrl_renwnd32", "OUTLOOK.EXE"), ("Mail", "olk.exe")):
        g.checks.window_processes = lambda h, p=program: [p]
        with pytest.raises(E.ApprovalDenied, match="Ctrl.D"):
            g.run(token, lease_id, "hotkey", lambda t, p: None, params=d)
        assert g.run(token, lease_id, "hotkey", lambda t, p: "ok", params={"combo": "ctrl+b"})["ok"]


@pytest.mark.parametrize("combo", ["win+r", "win+d", "alt+tab", "ctrl+shift+esc", "alt+esc", "ctrl+esc"])
def test_scope_escaping_hotkeys_are_hard_denied(gw, combo):
    g, token, lease_id, _ = gw
    g.approver = policy.CallbackApprover(lambda req: True)
    with pytest.raises(E.Denied):
        g.run(token, lease_id, "hotkey", lambda t, p: None, params={"combo": combo})





def test_typed_text_is_redacted_in_the_log_unless_the_lease_opts_in(tmp_path):
    scope = FakeScope()
    g = gateway_for_tests(tmp_path, checks=ok_checks(), scope_factory=lambda s: scope)
    token = g.registry.add("agent-a", window="allow")
    lease_id = g.acquire(token, "window:16")["lease_id"]
    g.run(token, lease_id, "type", lambda t, p: None, params={"text": "hunter2"})
    assert "hunter2" not in g.log.path.read_text(encoding="utf-8")
    g.release(token, lease_id)
    lease_id = g.acquire(token, "window:16", log_text=True)["lease_id"]
    g.run(token, lease_id, "type", lambda t, p: None, params={"text": "visible caption"})
    assert "visible caption" in g.log.path.read_text(encoding="utf-8")


def test_token_removed_by_another_process_stops_working(tmp_path):
    import time as _t

    from overshoulder.gateway.clients import ClientRegistry
    path = tmp_path / "c.json"
    running = ClientRegistry(path)
    token = running.add("agent-a", window="allow")
    _t.sleep(0.05)
    other = ClientRegistry(path)
    other.remove("agent-a")
    with pytest.raises(E.Unauthorized):
        running.authenticate(token)


def test_revoked_lease_memory_is_bounded():
    from overshoulder.gateway import lease as L
    lm = LeaseManager(clock=Clock())
    for _ in range(L.REVOKED_MEMORY + 50):
        lm.release(lm.acquire("a", FakeScope()).id, "a")
    assert len(lm._revoked) == L.REVOKED_MEMORY


def test_gateway_refuses_to_run_elevated(tmp_path, monkeypatch):
    monkeypatch.setattr(policy, "self_elevated", lambda: True)
    with pytest.raises(E.Denied):
        gateway_for_tests(tmp_path, allow_elevated=False)




# -- real input vs background (phase 2) ---------------------------------------------------------

def real(p):
    with p["borrow"]() as b:
        return b.check()


def test_real_input_typing_checks_foreground_after_focusing_the_target(gw):
    g, token, lease_id, _ = gw
    order = []
    g.checks.foreground_in_scope = lambda s: order.append("fg") or 0x10

    def perform(t, p):
        with p["borrow"]() as b:
            order.append("focus")
            b.check()
            order.append("type")

    g.run(token, lease_id, "type", perform, target=Target("element", rect=Rect(10, 10, 30, 30)),
          params={"text": "x"})
    assert order == ["focus", "fg", "type"]


def test_real_input_keys_refused_when_foreground_left_the_scope(gw):
    g, token, lease_id, _ = gw

    def not_in_scope(scope):
        raise sc.OutOfScope("foreground elsewhere")

    g.checks.foreground_in_scope = not_in_scope
    calls = []
    with pytest.raises(sc.OutOfScope):
        g.run(token, lease_id, "type", lambda t, p: (real(p), calls.append(1)), params={"text": "hi"})
    assert calls == []


def test_background_typing_works_while_another_app_has_the_foreground(gw):
    g, token, lease_id, _ = gw
    g.checks.foreground_in_scope = lambda s: (_ for _ in ()).throw(sc.OutOfScope("person is elsewhere"))
    out = g.run(token, lease_id, "type", lambda t, p: p["background_target"](0x10, typing=True),
                params={"text": "hi"})
    assert out["ok"]


def test_real_click_on_a_covering_window_is_refused(gw):
    g, token, lease_id, _ = gw

    def covered(scope, x, y):
        raise sc.OutOfScope("another window is on top")

    g.checks.window_at_point = covered
    calls = []
    with pytest.raises(sc.OutOfScope):
        g.run(token, lease_id, "click", lambda t, p: (real(p), calls.append(1)), target=Target("point", x=5, y=5))
    assert calls == []


def test_background_click_on_a_covered_scope_window_is_allowed(gw):
    g, token, lease_id, _ = gw
    g.checks.window_at_point = lambda s, x, y: (_ for _ in ()).throw(sc.OutOfScope("covered"))
    out = g.run(token, lease_id, "click", lambda t, p: p["background_target"](0x10),
                target=Target("point", x=5, y=5))
    assert out["ok"]


def test_real_click_on_elevated_window_under_point_is_denied(gw):
    g, token, lease_id, _ = gw

    def elevated(pid):
        if pid == 1:
            raise E.Denied("elevated")

    g.checks.not_elevated = elevated
    with pytest.raises(E.Denied):
        g.run(token, lease_id, "click", lambda t, p: real(p), target=Target("point", x=5, y=5))


def test_background_target_outside_the_scope_is_refused(gw):
    g, token, lease_id, _ = gw
    with pytest.raises(sc.OutOfScope):
        g.run(token, lease_id, "click", lambda t, p: p["background_target"](0x999),
              target=Target("point", x=5, y=5))


def test_an_open_menu_without_an_owner_is_reached_only_for_an_item_of_the_scope(gw):
    """A .NET menu names no owner while its app is not the active one."""
    g, token, lease_id, _ = gw
    g.checks.is_menu_of = lambda h, window: (h, window) in {(0x999, 0x10), (0x999, 0x998)}

    def reach(hwnd, **kw):
        return g.run(token, lease_id, "click", lambda t, p: p["background_target"](hwnd, **kw),
                     target=Target("point", x=5, y=5))

    assert reach(0x999, menu_of=0x10)["ok"]
    for hwnd, window in ((0x999, 0), (0x999, 0x998), (0x997, 0x10)):
        with pytest.raises(sc.OutOfScope):
            reach(hwnd, menu_of=window)


def test_background_typing_into_a_password_window_is_denied(gw):
    g, token, lease_id, _ = gw
    g.checks.is_password_window = lambda h: True
    with pytest.raises(E.Denied):
        g.run(token, lease_id, "type", lambda t, p: p["background_target"](0x10, typing=True),
              params={"text": "x"})


def test_point_click_on_a_scope_element_named_send_needs_approval(gw):
    g, token, lease_id, _ = gw
    g.checks.element_in_scope_at = lambda s, x, y: {"name": "Send", "type": "Button", "pid": 1,
                                                     "password": False}
    with pytest.raises(E.ApprovalDenied):
        g.run(token, lease_id, "click", lambda t, p: None, target=Target("point", x=5, y=5))


def test_type_without_target_into_the_scopes_password_box_is_denied(gw):
    g, token, lease_id, _ = gw
    g.checks.scope_focus = lambda s: {**DOC_FOCUS, "type": "Edit", "password": True}
    with pytest.raises(E.Denied):
        g.run(token, lease_id, "type", lambda t, p: None, params={"text": "x"})


def test_type_without_target_fails_closed_when_the_scope_focus_is_unknown(gw):
    g, token, lease_id, _ = gw
    g.checks.scope_focus = lambda s: None
    with pytest.raises(E.Denied):
        g.run(token, lease_id, "type", lambda t, p: None, params={"text": "x"})
    g.checks.scope_focus = lambda s: {**DOC_FOCUS, "password": None}  # a password field exists somewhere
    with pytest.raises(E.Denied):
        g.run(token, lease_id, "type", lambda t, p: None, params={"text": "x"})


def test_newline_into_single_line_field_needs_approval(gw):
    g, token, lease_id, _ = gw
    g.checks.scope_focus = lambda s: {**DOC_FOCUS, "type": "Edit"}
    with pytest.raises(E.ApprovalDenied):
        g.run(token, lease_id, "type", lambda t, p: None, params={"text": "hello\n"})
    g.checks.scope_focus = lambda s: dict(DOC_FOCUS)
    assert g.run(token, lease_id, "type", lambda t, p: None, params={"text": "line1\nline2"})["ok"]


def test_enter_hotkey_in_single_line_field_needs_approval(gw):
    g, token, lease_id, _ = gw
    g.checks.scope_focus = lambda s: {**DOC_FOCUS, "type": "Edit"}
    with pytest.raises(E.ApprovalDenied):
        g.run(token, lease_id, "hotkey", lambda t, p: None, params={"combo": "enter"})
    g.checks.scope_focus = lambda s: dict(DOC_FOCUS)
    assert g.run(token, lease_id, "hotkey", lambda t, p: None, params={"combo": "enter"})["ok"]


def test_agent_cannot_drive_overshoulders_own_windows_either_way(gw):
    import os
    g, token, lease_id, _ = gw
    g.checks.pid_of = lambda h: os.getpid()
    g.approver = policy.CallbackApprover(lambda req: True)
    with pytest.raises(E.Denied):
        g.run(token, lease_id, "click", lambda t, p: real(p), target=Target("point", x=5, y=5))
    with pytest.raises(E.Denied):
        g.run(token, lease_id, "hotkey", lambda t, p: real(p), params={"combo": "enter"})
    with pytest.raises(E.Denied):
        g.run(token, lease_id, "click", lambda t, p: p["background_target"](0x10),
              target=Target("point", x=5, y=5))


# -- input mode: how much agents may use the person's mouse and keyboard -------------------------------

def _mode_gateway(tmp_path, idle_s=999.0):
    from overshoulder import settings as st
    path = tmp_path / "settings.json"
    g = gateway_for_tests(tmp_path, checks=ok_checks(person_idle_s=lambda: idle_s),
                          scope_factory=lambda s: FakeScope(), settings_source=lambda: st.load_or_default(path))
    token = g.registry.add("agent-a", window="allow")
    return g, token, g.acquire(token, "window:16")["lease_id"], path


def _save_from_page(path, **form):
    """Save settings the way the settings page does: through its form parser."""
    from overshoulder import settings as st
    from overshoulder.settings_page import settings_from_form
    st.save(settings_from_form({"waits_enabled": "on", **form}), path)


def test_changing_the_input_mode_on_the_settings_page_changes_what_the_gateway_allows(tmp_path):
    g, token, lease_id, path = _mode_gateway(tmp_path)
    clicked = []

    def real_click(t, p):
        real(p)
        clicked.append(1)

    _save_from_page(path, input_mode="full")
    g.run(token, lease_id, "click", real_click, target=Target("point", x=5, y=5))
    _save_from_page(path, input_mode="never")
    with pytest.raises(E.NeedsRealInput):
        g.run(token, lease_id, "click", real_click, target=Target("point", x=5, y=5))
    assert clicked == [1]
    assert rows(g)[-1]["ok"] is False and rows(g)[-1]["error"]["code"] == "needs_real_input"
    assert g.status()["input_mode"] == "never"
    # Background work goes on in every mode.
    out = g.run(token, lease_id, "type", lambda t, p: p["background_target"](0x10, typing=True),
                params={"text": "hi"})
    assert out["ok"]


def test_borrow_mode_uses_real_input_only_after_the_person_has_been_idle(tmp_path):
    g, token, lease_id, path = _mode_gateway(tmp_path, idle_s=2.0)
    g.human_wait_s = 0.3
    _save_from_page(path, input_mode="borrow", borrow_idle_s="5")
    for idle in (2.0, 14.0):  # less than 15 seconds is never enough
        g.checks.person_idle_s = lambda idle=idle: idle
        with pytest.raises(E.PersonActive):
            g.run(token, lease_id, "hotkey", lambda t, p: real(p), params={"combo": "ctrl+b"})
    g.checks.person_idle_s = lambda: 15.0
    assert g.run(token, lease_id, "hotkey", lambda t, p: real(p), params={"combo": "ctrl+b"})["ok"]


def test_the_default_input_mode_borrows_and_a_broken_settings_file_never_widens_it(tmp_path):
    from overshoulder import settings as st
    g, token, lease_id, path = _mode_gateway(tmp_path, idle_s=999.0)
    assert g.status()["input_mode"] == "borrow"  # no settings file yet
    st.save(st.Settings(input_mode="never"), path)
    assert g.status()["input_mode"] == "never"
    path.write_text("{not json", encoding="utf-8")
    assert g.status()["input_mode"] == "never"  # the last settings read, not the default
    with pytest.raises(E.NeedsRealInput):
        g.run(token, lease_id, "hotkey", lambda t, p: real(p), params={"combo": "ctrl+b"})


# -- borrowing politely ----------------------------------------------------------------------------------

class BoundScope(FakeScope):
    class binding:  # noqa: N801
        hwnd, pid = 0x10, 1


def _borrow_gateway(tmp_path, idles):
    """A borrow-mode gateway whose person goes idle along `idles` (one value per check, last one repeats)."""
    from overshoulder import settings as st
    seen = {"forward": [], "restored": [], "held": [], "saved": 0}
    left = list(idles)

    def desk_state():
        seen["saved"] += 1
        return ((7, 8), PERSON_WINDOW)

    checks = ok_checks(person_idle_s=lambda: left.pop(0) if len(left) > 1 else left[0],
                       bring_forward=lambda h: seen["forward"].append(h) or True, desk_state=desk_state,
                       restore_desk=lambda s: seen["restored"].append(s) or {"cursor": True, "foreground": True},
                       hold_front=lambda scope, *windows: seen["held"].append(windows))
    scope = BoundScope()
    g = gateway_for_tests(tmp_path, checks=checks, scope_factory=lambda s: scope,
                          settings_source=lambda: st.Settings(input_mode="borrow", borrow_idle_s=5))
    token = g.registry.add("agent-a", window="allow")
    return g, token, g.acquire(token, "window:16")["lease_id"], seen


def test_borrow_waits_for_idle_then_puts_the_cursor_and_foreground_back(tmp_path):
    g, token, lease_id, seen = _borrow_gateway(tmp_path, [1.0, 2.5, 4.0, 6.0])
    g.checks.foreground = lambda: seen["forward"][-1] if seen["forward"] else PERSON_WINDOW
    out = g.run(token, lease_id, "click", lambda t, p: real(p), target=Target("point", x=5, y=5))
    assert out["ok"]
    assert seen["forward"] == [0x10]  # the scope's window came forward for the click
    assert seen["restored"] == [((7, 8), PERSON_WINDOW)]  # and the person's cursor and window went back
    assert seen["held"] == [(0x10, PERSON_WINDOW)]  # and it stays there if the scope's window comes again


@pytest.mark.parametrize("action", ["click", "drag"])
def test_a_press_that_waited_for_the_person_is_judged_again(tmp_path, action):
    """While they typed, the app has put another button where "Bold" was."""
    g, token, lease_id, seen = _borrow_gateway(tmp_path, [1.0, 1.0, 6.0])
    here = [_on_screen("Pane", "Tools")]
    under = {"name": "Bold", "pressed": ["Bold"]}
    g.checks.element_in_scope_at = lambda s, x, y: dict(under)
    target = _on_screen("Pane", "Tools", revalidate=lambda: here[0])
    ends = {"target": target, **({"to_target": target} if action == "drag" else {})}
    asked = _approving(g)

    def change(**now):
        def perform(t, p):
            under.update(now)
            real(p)
            return "clicked"
        return perform

    with pytest.raises(E.TargetChanged, match="changed since it was checked"):
        g.run(token, lease_id, action, change(pressed=["Bold", "Delete all"]), **ends)
    assert asked == [] and seen["forward"] == []
    g, token, lease_id, _ = _borrow_gateway(tmp_path / "2", [1.0, 1.0, 6.0])
    under.update(pressed=["Bold"])
    g.checks.element_in_scope_at = lambda s, x, y: dict(under)
    assert g.run(token, lease_id, action, change(pressed=["Italic"]), **ends)["ok"]  # still nothing to ask about


def test_the_drop_point_of_a_drag_that_waited_is_judged_again_too(tmp_path):
    g, token, lease_id, seen = _borrow_gateway(tmp_path, [1.0, 1.0, 6.0])
    there = ["Bold"]
    g.checks.element_in_scope_at = lambda s, x, y: {"name": "", "pressed": there if x > 50 else ["Bold"]}

    def perform(t, p):
        there[:] = ["Delete all"]
        real(p)

    with pytest.raises(E.TargetChanged, match="changed since it was checked"):
        g.run(token, lease_id, "drag", perform, target=Target("point", x=5, y=5),
              to_target=Target("point", x=80, y=5))
    assert seen["forward"] == []


def test_a_press_that_did_not_wait_or_was_approved_is_not_asked_about_twice(tmp_path):
    g, token, lease_id, _ = _borrow_gateway(tmp_path, [6.0])
    looked = []
    g.checks.element_in_scope_at = lambda s, x, y: looked.append(1) or {"name": "", "pressed": ["Bold"]}
    assert g.run(token, lease_id, "click", lambda t, p: real(p), target=_on_screen("Pane"))["ok"]
    assert looked == [1]
    g, token, lease_id, _ = _borrow_gateway(tmp_path / "2", [1.0, 1.0, 6.0])
    g.checks.element_in_scope_at = lambda s, x, y: {"name": "", "pressed": ["Delete"]}
    asked = _approving(g)
    assert g.run(token, lease_id, "click", lambda t, p: real(p), target=_on_screen("Pane"))["ok"] and len(asked) == 1


def test_a_person_who_comes_back_while_the_press_is_judged_again_is_waited_for(tmp_path):
    g, token, lease_id, _ = _borrow_gateway(tmp_path, [1.0, 6.0, 0.5, 6.0])
    looked = []
    g.checks.element_in_scope_at = lambda s, x, y: looked.append(1) or None
    assert g.run(token, lease_id, "click", lambda t, p: real(p), target=_on_screen("Pane"))["ok"]
    assert len(looked) == 3  # before it, and after each wait


def test_a_person_who_comes_back_again_and_again_is_not_waited_for_without_end(tmp_path):
    g, token, lease_id, _ = _borrow_gateway(tmp_path, [1.0, 1.0, 6.0] * 5)  # each time it has to be judged again
    g.human_wait_s = 0.9
    with pytest.raises(E.PersonActive):
        g.run(token, lease_id, "click", lambda t, p: real(p), target=_on_screen("Pane"))


def test_borrow_reports_what_it_did(tmp_path):
    g, token, lease_id, _ = _borrow_gateway(tmp_path, [6.0])

    def perform(t, p):
        with p["borrow"]() as b:
            b.check()
        return b.report

    report = g.run(token, lease_id, "click", perform, target=Target("point", x=5, y=5))["result"]
    assert report["mode"] == "borrow" and report["brought_forward"] and not report["person_active"]
    assert report["restored"] == {"cursor": True, "foreground": True}


@pytest.mark.parametrize("went, back", [
    ({}, [((7, 8), PERSON_WINDOW)]),  # they typed
    ({"moved": True}, [(None, PERSON_WINDOW)]),  # the cursor stays where they moved it
    ({"pressed": (0x99, 9, "Other", 1.0)}, []), ({"switched_at": 1.0}, []),  # they went to a window themselves
])
def test_borrow_stops_and_gives_the_window_back_when_the_person_takes_over(tmp_path, went, back):
    g, token, lease_id, seen = _borrow_gateway(tmp_path, [6.0])
    typed = []

    def perform(t, p):
        with p["borrow"]() as b:
            b.check()
            for i, ch in enumerate("abcdef"):
                b.abort()
                typed.append(ch)
                if i == 1:
                    b.watch.seen = True  # the person touches the keyboard
                    vars(b.watch).update(went)

    with pytest.raises(E.PersonActive):
        g.run(token, lease_id, "type", perform, params={"text": "abcdef"})
    assert typed == ["a", "b"] and seen["restored"] == back


def _press(watch, seen, arrived):
    """A key of theirs; notes what had been given back by the time Windows delivered it."""
    watch.seen = True
    watch.on_press()
    arrived.append(list(seen["restored"]))


def test_a_key_that_ends_a_borrow_arrives_in_their_own_window(tmp_path):
    g, token, lease_id, seen = _borrow_gateway(tmp_path, [6.0])
    arrived, keys = [], []

    def perform(t, p):
        with p["borrow"]() as b:
            b.check()
            keys.append(threading.Thread(target=_press, args=(b.watch, seen, arrived)))
            keys[0].start()
            while True:
                b.abort()
                time.sleep(0.005)

    with pytest.raises(E.PersonActive):
        g.run(token, lease_id, "type", perform, params={"text": "abcdef"})
    keys[0].join(2)
    assert arrived == [[((7, 8), PERSON_WINDOW)]]


def test_a_key_is_not_held_for_long(tmp_path):
    g, token, lease_id, seen = _borrow_gateway(tmp_path, [6.0])
    took = []

    def perform(t, p):
        with p["borrow"]() as b:
            b.check()  # its input may have begun, and here it does not notice them
            for _ in range(2):
                t0 = time.monotonic()
                _press(b.watch, seen, [])
                took.append(time.monotonic() - t0)

    g.run(token, lease_id, "type", perform, params={"text": "abcdef"})
    assert took[0] < 0.3 and took[1] < 0.1  # Windows waits 0.3 s for a hook


def _came_back(g, monkeypatch, **on_watch):
    """A person whose first key comes at a chosen moment of a borrow. Returns what starts that key, and what had
    been given back when it was delivered, with how long it was held."""
    watches, arrived, keys = [], [], []

    def watch(*a):
        watches.append(FakeWatch(*a))
        vars(watches[-1]).update(on_watch)
        return watches[-1]

    def press(w, seen):
        t0 = time.monotonic()
        w.seen = True
        w.on_press()
        arrived.append((list(seen["restored"]), time.monotonic() - t0))

    def key(seen):
        keys.append(threading.Thread(target=press, args=(watches[-1], seen)))
        keys[-1].start()

    monkeypatch.setattr(g.checks, "person_watch", watch)
    return key, arrived, lambda: [k.join(5) for k in keys]


@pytest.mark.parametrize("moved", [False, True])
def test_a_key_pressed_while_a_field_gets_the_focus_arrives_in_their_own_window(tmp_path, monkeypatch, moved):
    g, token, lease_id, seen = _borrow_gateway(tmp_path, [6.0])
    key, arrived, joined = _came_back(g, monkeypatch, moved=moved)
    typed = []

    def focus(el):  # an app can take longer for that than a key may wait
        key(seen)
        time.sleep(0.5)

    monkeypatch.setattr(actions.uia, "focus", focus)
    monkeypatch.setattr(actions.inp, "type_text", lambda *a, **k: typed.append(a))

    def perform(t, p):
        actions.Ladder(g.leases.all()[0].scope, p, "input").type_text(object(), "abc")

    with pytest.raises(E.PersonActive):
        g.run(token, lease_id, "type", perform, params={"text": "abc"})
    joined()
    back = (None if moved else (7, 8), PERSON_WINDOW)
    assert arrived[0][0] == [back] and arrived[0][1] < 0.4  # and not only once the app was done with it
    assert not typed and seen["restored"] == [back]


@pytest.mark.parametrize("then", ["comes in front", "stays behind", "they click", "they switch"])
def test_a_key_pressed_while_the_agent_brings_its_window_forward(tmp_path, monkeypatch, then):
    g, token, lease_id, seen = _borrow_gateway(tmp_path, [6.0])
    key, arrived, joined = _came_back(g, monkeypatch)
    front, did = [PERSON_WINDOW], []
    g.checks.foreground = lambda: front[0]
    watches, opened = [], g.checks.person_watch
    g.checks.person_watch = lambda *a: watches.append(opened(*a)) or watches[-1]

    def bring(hwnd):
        key(seen)
        time.sleep(0.1)
        joined()
        front[0] = PERSON_WINDOW if then == "stays behind" else 0x10
        if then == "they click":
            watches[0].pressed = (0x10, 1, "app.exe", 1.0)
        elif then == "they switch":
            watches[0].switched_at = 1.0
        return True

    def perform(t, p):
        with p["borrow"]():
            did.append(1)

    g.checks.bring_forward = bring
    with pytest.raises(E.PersonActive):
        g.run(token, lease_id, "click", perform, target=Target("point", x=5, y=5))
    first, again = ((7, 8), PERSON_WINDOW), (None, PERSON_WINDOW)  # the cursor is back already
    assert arrived[0][0] == [first] and not did
    assert seen["restored"] == ([first, again] if then == "comes in front" else [first])


def test_a_key_pressed_during_the_last_checks_stops_the_agent_before_it_sends_anything(tmp_path, monkeypatch):
    g, token, lease_id, seen = _borrow_gateway(tmp_path, [6.0])
    key, arrived, joined = _came_back(g, monkeypatch)
    sent = []

    def window_at_point(scope, x, y):
        if g.checks.foreground() == 0x10:
            key(seen)
            time.sleep(0.3)
        return 0x10

    def perform(t, p):
        with p["borrow"]() as b:
            g.checks.foreground = lambda: 0x10
            try:
                b.check()
            finally:
                g.checks.foreground = lambda: PERSON_WINDOW
            sent.append(1)

    g.checks.window_at_point = window_at_point
    with pytest.raises(E.PersonActive):
        g.run(token, lease_id, "click", perform, target=Target("point", x=5, y=5))
    joined()
    assert not sent and arrived[0][0] == [((7, 8), PERSON_WINDOW)] and len(seen["restored"]) == 1


def test_a_key_waits_when_the_input_may_have_begun(tmp_path, monkeypatch):
    """Giving the window back in the middle of a drag would drop what is dragged into it."""
    g, token, lease_id, seen = _borrow_gateway(tmp_path, [6.0])
    key, arrived, joined = _came_back(g, monkeypatch, moved=True)
    order = []
    restore = g.checks.restore_desk
    g.checks.restore_desk = lambda s: order.append("back") or restore(s)

    def perform(t, p):
        with p["borrow"]() as b:
            b.check()
            key(seen)
            time.sleep(0.1)
            order.append("let go")
            b.abort()

    with pytest.raises(E.PersonActive):
        g.run(token, lease_id, "drag", perform, target=Target("point", x=5, y=5))
    joined()
    assert order == ["let go", "back"] and arrived[0][0] == [(None, PERSON_WINDOW)]


def test_borrow_gives_up_while_the_person_keeps_working(tmp_path):
    g, token, lease_id, seen = _borrow_gateway(tmp_path, [0.5])
    g.human_wait_s = 0.3
    with pytest.raises(E.PersonActive):
        g.run(token, lease_id, "click", lambda t, p: real(p), target=Target("point", x=5, y=5))
    assert seen["forward"] == [] and seen["restored"] == []


def test_activate_needs_full_control(tmp_path):
    g, token, lease_id, _ = _borrow_gateway(tmp_path, [6.0])
    with pytest.raises(E.NeedsRealInput):
        g.run(token, lease_id, "activate", lambda t, p: real(p))
    from overshoulder import settings as st
    g.settings_source = lambda: st.Settings(input_mode="full")
    assert g.run(token, lease_id, "activate", lambda t, p: real(p))["ok"]


def test_full_mode_brings_the_window_forward_and_leaves_it_there(tmp_path):
    from overshoulder import settings as st
    g, token, lease_id, seen = _borrow_gateway(tmp_path, [0.1])  # idle time does not matter in full mode
    g.settings_source = lambda: st.Settings(input_mode="full")
    assert g.run(token, lease_id, "hotkey", lambda t, p: real(p), params={"combo": "ctrl+b"})["ok"]
    assert seen["forward"] == [0x10] and seen["restored"] == []


def test_a_menu_opened_by_a_borrowed_click_stays_until_the_next_step(tmp_path):
    g, token, lease_id, seen = _borrow_gateway(tmp_path, [999.0])
    g.checks.left_open = lambda s, front: True  # the click opened a menu
    first = g.run(token, lease_id, "click", lambda t, p: real(p), target=Target("point", x=5, y=5))
    assert seen["restored"] == []  # giving the foreground back would close the menu
    g.checks.left_open = lambda s, front: False  # the next click picks an item and the menu closes

    def perform(t, p):
        with p["borrow"]() as b:
            b.check()
        return b.report

    report = g.run(token, lease_id, "click", perform, target=Target("point", x=6, y=6))["result"]
    assert first["ok"] and seen["saved"] == 1  # the second step reuses what the first saved
    assert seen["restored"] == [((7, 8), PERSON_WINDOW)] and report["waited_s"] == 0.0


def test_release_gives_back_a_kept_window(tmp_path):
    g, token, lease_id, seen = _borrow_gateway(tmp_path, [999.0])
    g.checks.left_open = lambda s, front: True
    g.run(token, lease_id, "click", lambda t, p: real(p), target=Target("point", x=5, y=5))
    g.release(token, lease_id)
    assert seen["restored"] == [((7, 8), PERSON_WINDOW)]


def _keep_a_window(tmp_path):
    g, token, lease_id, seen = _borrow_gateway(tmp_path, [999.0])
    g.checks.left_open = lambda s, front: True
    watches = []
    g.checks.person_watch = lambda *a: watches.append(FakeWatch(*a)) or watches[-1]
    g.run(token, lease_id, "click", lambda t, p: real(p), target=Target("point", x=5, y=5))
    end = time.time() + 5
    while len(watches) < 2 and time.time() < end:  # one for the click, then one for the kept window
        time.sleep(0.01)
    assert seen["restored"] == []
    g.checks.person_idle_s = lambda: 0.0  # the person is back
    seen["go on"] = lambda: g.run(token, lease_id, "click", lambda t, p: real(p), target=Target("point", x=6, y=6))
    return g, seen, watches[-1], end


def test_a_kept_window_goes_back_before_a_key_of_the_person_arrives(tmp_path):
    _, seen, watch, _ = _keep_a_window(tmp_path)
    watch.on_press()  # runs before Windows delivers the key
    assert seen["restored"] == [((7, 8), PERSON_WINDOW)]
    watch.on_press()
    assert len(seen["restored"]) == 1


def test_a_key_waits_while_a_kept_window_is_on_its_way_back(tmp_path):
    g, seen, watch, _ = _keep_a_window(tmp_path)
    restore, going, arrived = g.checks.restore_desk, threading.Event(), []

    def slowly(state):
        going.set()
        time.sleep(0.1)
        return restore(state)

    g.checks.restore_desk = slowly
    watch.moved = watch.seen = True  # they move the mouse, and then press a key
    assert going.wait(5)
    _press(watch, seen, arrived)
    assert arrived == [[(None, PERSON_WINDOW)]]


def test_a_key_pressed_just_as_the_agent_goes_on_with_its_menu_arrives_in_their_own_window(tmp_path):
    g, seen, kept, _ = _keep_a_window(tmp_path)
    g.human_wait_s, idle, arrived = 0.3, [999.0], []
    g.checks.person_idle_s = lambda: idle[0]

    def watch(*a):  # the step has found them idle, and its own watch isn't there yet
        idle[0] = 0.0
        _press(kept, seen, arrived)
        return FakeWatch(*a)

    g.checks.person_watch = watch
    with pytest.raises(E.PersonActive):  # the step waits for them now
        seen["go on"]()
    assert arrived == [[((7, 8), PERSON_WINDOW)]] and len(seen["forward"]) == 1


def test_a_step_waits_for_a_kept_window_that_is_on_its_way_back(tmp_path):
    """Or it would take the agent's own window, which is still in front, for the one the person had."""
    g, seen, kept, _ = _keep_a_window(tmp_path)
    g.checks.person_idle_s = lambda: 999.0
    restore, state, going, order = g.checks.restore_desk, g.checks.desk_state, threading.Event(), []

    def slowly(was):
        going.set()
        time.sleep(0.1)
        order.append("back")
        return restore(was)

    g.checks.restore_desk = slowly
    g.checks.desk_state = lambda: order.append("saved") or state()
    kept.ok = False  # it goes back for a reason of its own
    assert going.wait(5) and seen["go on"]()["ok"]
    assert order[:2] == ["back", "saved"]


class Unhooked(person.PersonWatch):
    """The real watch, shown only the events a test makes up."""

    def __enter__(self):
        self.ok = True
        return self

    def __exit__(self, *a):
        return False

    def sees(self, message):  # from a remote-control app: injected, and its moves are not theirs for certain
        m = person.MSLLHOOKSTRUCT(person.wt.POINT(-5000, -5000), 0, person.LLMHF_INJECTED, 0, 0)
        self._mouse(message, ctypes.addressof(m))


def test_a_press_on_a_kept_window_lands_where_they_aimed(tmp_path):
    """Their own window, raised now, would get it."""
    g, token, lease_id, seen = _borrow_gateway(tmp_path, [999.0])
    g.checks.left_open = lambda s, front: True
    watches = []
    g.checks.person_watch = lambda *a: watches.append(Unhooked(*a)) or watches[-1]
    g.run(token, lease_id, "click", lambda t, p: real(p), target=Target("point", x=5, y=5))
    watches[-1].sees(person.WM_MOUSEMOVE)
    watches[-1].sees(person.BUTTON_DOWN[0])
    time.sleep(0.1)
    assert seen["restored"] == [] and not g._kept
    k = person.KBDLLHOOKSTRUCT(0x41, 0, 0, 0, 0)
    watches[-1]._key(person.KEY_DOWN[0], ctypes.addressof(k))
    assert seen["restored"] == []  # they went there, and type there
    g.release(token, lease_id)
    assert seen["restored"] == []


def test_a_press_does_not_wait_for_a_kept_window_that_is_on_its_way_back(tmp_path):
    g, seen, watch, _ = _keep_a_window(tmp_path)
    restore, going, done = g.checks.restore_desk, threading.Event(), threading.Event()

    def slowly(state):
        going.set()
        time.sleep(0.5)
        restore(state)
        done.set()
        return {}

    g.checks.restore_desk = slowly
    watch.moved = watch.seen = True
    assert going.wait(5)
    watch.pressed = (0x10, 1, "app.exe", 1.0)
    t0 = time.monotonic()
    watch.on_press()
    assert time.monotonic() - t0 < 0.15 and not done.is_set()
    assert done.wait(5) and seen["restored"] == [(None, PERSON_WINDOW)]


@pytest.mark.parametrize("event", ["mouse moved", "panic", "too long", "no hook"])
def test_a_kept_window_goes_back_when_nothing_needs_it_in_front(tmp_path, event, monkeypatch):
    g, seen, watch, end = _keep_a_window(tmp_path)
    if event == "mouse moved":
        watch.moved = watch.seen = True
    elif event == "panic":
        g.panic("test")
    elif event == "no hook":
        watch.ok = False
    else:
        monkeypatch.setattr("overshoulder.gateway.core.KEEP_MAX_S", 0.0)
    while not seen["restored"] and time.time() < end:
        time.sleep(0.01)
    assert seen["restored"] == [(None if event == "mouse moved" else (7, 8), PERSON_WINDOW)]


def test_status_shows_where_the_agent_last_acted_while_it_holds_the_scope(gw):
    g, token, lease_id, _ = gw
    assert g.status()["pointer"] is None
    g.run(token, lease_id, "click", lambda t, p: None, target=Target("point", x=5, y=6))
    p = g.status()["pointer"]
    assert (p["x"], p["y"], p["action"], p["client"]) == (5, 6, "click", "agent-a")
    g.run(token, lease_id, "hotkey", lambda t, p: None, params={"combo": "ctrl+b"})
    assert (g.status()["pointer"]["x"], g.status()["pointer"]["y"]) == (5, 6)  # keys do not move it
    g.release(token, lease_id)
    assert g.status()["pointer"] is None


# -- password fields reached through keys --------------------------------------------------------

PW_FOCUS = {**DOC_FOCUS, "type": "Edit", "password": True}


@pytest.mark.parametrize("combo", ["ctrl+v", "shift+insert", "ctrl+c", "ctrl+x", "a", "shift+a", "space",
                                   "ctrl+alt+q", "alt+num6"])
def test_a_hotkey_that_moves_text_is_refused_on_a_focused_password_field(gw, combo):
    g, token, lease_id, _ = gw
    g.checks.scope_focus = lambda s: dict(PW_FOCUS)
    ran = []
    with pytest.raises(E.Denied):
        g.run(token, lease_id, "hotkey", lambda t, p: ran.append(1), params={"combo": combo})
    assert ran == []


@pytest.mark.parametrize("combo", ["tab", "shift+tab", "escape", "ctrl+a", "f5", "alt+f"])
def test_keys_that_move_no_text_still_work_in_a_password_field(gw, combo):
    g, token, lease_id, _ = gw
    g.checks.scope_focus = lambda s: dict(PW_FOCUS)
    assert g.run(token, lease_id, "hotkey", lambda t, p: None, params={"combo": combo})["ok"]


def test_a_paste_is_refused_when_the_focused_field_cannot_be_checked(gw):
    g, token, lease_id, _ = gw
    for unknown in (None, {**DOC_FOCUS, "password": None}):
        g.checks.scope_focus = lambda s, u=unknown: u
        with pytest.raises(E.Denied):
            g.run(token, lease_id, "hotkey", lambda t, p: None, params={"combo": "ctrl+v"})


def test_a_hotkey_with_a_ref_is_judged_by_the_focused_field_not_the_ref(gw):
    g, token, lease_id, _ = gw
    g.checks.scope_focus = lambda s: dict(PW_FOCUS)
    with pytest.raises(E.Denied):
        g.run(token, lease_id, "hotkey", lambda t, p: None, target=Target("element", rect=Rect(10, 10, 30, 30)),
              params={"combo": "ctrl+v"})
    g.checks.scope_focus = lambda s: dict(DOC_FOCUS)
    with pytest.raises(E.Denied):
        g.run(token, lease_id, "hotkey", lambda t, p: None,
              target=Target("element", rect=Rect(10, 10, 30, 30), is_password=True), params={"combo": "ctrl+v"})


def test_a_paste_into_a_single_line_field_needs_approval(gw):
    g, token, lease_id, _ = gw
    g.checks.scope_focus = lambda s: {**DOC_FOCUS, "type": "Edit"}
    with pytest.raises(E.ApprovalDenied):
        g.run(token, lease_id, "hotkey", lambda t, p: None, params={"combo": "ctrl+v"})
    g.checks.scope_focus = lambda s: dict(DOC_FOCUS)
    assert g.run(token, lease_id, "hotkey", lambda t, p: None, params={"combo": "ctrl+v"})["ok"]


@pytest.mark.parametrize("target", [None, Target("element", rect=Rect(10, 10, 30, 30))])
def test_text_with_a_tab_is_refused_before_anything_is_typed(gw, target):
    g, token, lease_id, _ = gw
    ran = []
    with pytest.raises(E.Denied):
        g.run(token, lease_id, "type", lambda t, p: ran.append(1), target=target, params={"text": "alice\tsecret"})
    assert ran == []


def test_real_typing_at_a_target_checks_where_focus_landed(gw):
    g, token, lease_id, _ = gw
    g.checks.focused_element = lambda: dict(PW_FOCUS)  # focusing the target put focus in a password box
    typed = []

    def perform(t, p):
        with p["borrow"]() as b:
            b.check()
            typed.append("x")

    with pytest.raises(E.Denied):
        g.run(token, lease_id, "type", perform, target=Target("element", rect=Rect(10, 10, 30, 30)),
              params={"text": "x"})
    assert typed == []


# -- Overshoulder's own windows through UI Automation, and the gate ------------------------------

ELEMENT = Target("element", rect=Rect(10, 10, 30, 30), name="OK", control_type="Button")


@pytest.mark.parametrize("action", ["invoke", "select", "toggle", "focus", "set_value", "click"])
def test_a_control_in_overshoulders_own_process_is_refused_for_every_action(gw, action):
    g, token, lease_id, _ = gw
    g.protect_pid(77)
    ran = []
    with pytest.raises(E.Denied):
        g.run(token, lease_id, action, lambda t, p: ran.append(1), target=Target(**{**ELEMENT.__dict__, "pid": 77}),
              params={"value": "x"})
    assert ran == []


def test_a_control_in_a_window_of_overshoulder_is_refused(tmp_path):
    scope = FakeScope(owned=(0x10, 0x77))
    g = gateway_for_tests(tmp_path, checks=ok_checks(pid_of=lambda h: 77 if h == 0x77 else 1),
                          scope_factory=lambda spec: scope)
    token = g.registry.add("agent-a", window="allow")
    lease_id = g.acquire(token, "window:16")["lease_id"]
    g.protect_pid(77)
    ran = []
    with pytest.raises(E.Denied):
        g.run(token, lease_id, "invoke", lambda t, p: ran.append(1),
              target=Target(**{**ELEMENT.__dict__, "hwnd": 0x77}))
    assert ran == []


def test_a_window_scope_on_overshoulder_itself_is_refused(tmp_path):
    import types
    scope = FakeScope()
    scope.binding = types.SimpleNamespace(hwnd=0x10, pid=77)
    g = gateway_for_tests(tmp_path, checks=ok_checks(), scope_factory=lambda spec: scope, protected_pids={77})
    token = g.registry.add("agent-a", window="allow")
    with pytest.raises(E.Denied):
        g.acquire(token, "window:16")


def _gate_after(change):
    """A perform that lets the world change, then asks the gate, then would mutate."""
    done = []

    def perform(t, p):
        change()
        p["gate"]()
        done.append("mutated")

    return perform, done


def test_the_gate_stops_an_action_after_a_panic(gw):
    g, token, lease_id, _ = gw
    perform, done = _gate_after(lambda: g.panic("test"))
    with pytest.raises(E.GatewayError):
        g.run(token, lease_id, "invoke", perform, target=ELEMENT)
    assert done == []


def test_the_gate_stops_an_action_when_the_token_is_removed(gw):
    g, token, lease_id, _ = gw
    perform, done = _gate_after(lambda: g.registry.remove("agent-a"))
    with pytest.raises(E.Unauthorized):
        g.run(token, lease_id, "invoke", perform, target=ELEMENT)
    assert done == []


def test_the_gate_applies_a_limit_the_person_adds_mid_action(gw):
    g, token, lease_id, _ = gw
    perform, done = _gate_after(lambda: g.registry.set_limits("agent-a", read_only=True))
    with pytest.raises(E.Narrowed):
        g.run(token, lease_id, "invoke", perform, target=ELEMENT)
    assert done == []


def test_the_gate_stops_an_action_when_the_scope_window_closes(gw):
    g, token, lease_id, scope = gw

    def close():
        scope.alive = False

    perform, done = _gate_after(close)
    with pytest.raises(sc.ScopeStale):
        g.run(token, lease_id, "invoke", perform, target=ELEMENT)
    assert done == []


def test_the_gate_lets_an_unchanged_action_through(gw):
    g, token, lease_id, _ = gw
    perform, done = _gate_after(lambda: None)
    assert g.run(token, lease_id, "invoke", perform, target=ELEMENT)["ok"] and done == ["mutated"]


# -- an approval holds only for what the person saw -------------------------------------------------

def _live_element(name="Delete"):
    """An element whose current state a test can change, as the app would."""
    state = {"t": Target("element", rect=Rect(10, 10, 30, 30), name=name, control_type="Button", pid=1, hwnd=0x10)}
    t = Target(**{**state["t"].__dict__, "revalidate": lambda: state["t"]})
    return t, state


def _approving(g, during=lambda: None):
    asked = []

    def answer(req):
        asked.append(req)
        during()
        return True

    g.approver = policy.CallbackApprover(answer)
    return asked


def test_a_target_renamed_while_the_person_decides_is_not_acted_on(gw):
    g, token, lease_id, _ = gw
    t, state = _live_element()
    _approving(g, lambda: state.update(t=Target(**{**state["t"].__dict__, "name": "Delete all"})))
    ran = []
    with pytest.raises(E.TargetChanged):
        g.run(token, lease_id, "invoke", lambda t, p: ran.append(1), target=t)
    assert ran == []


def test_a_target_moved_while_the_person_decides_is_not_acted_on(gw):
    g, token, lease_id, _ = gw
    t, state = _live_element()
    _approving(g, lambda: state.update(t=Target(**{**state["t"].__dict__, "rect": Rect(40, 40, 60, 60)})))
    ran = []
    with pytest.raises((E.TargetChanged, E.TargetStale)):
        g.run(token, lease_id, "invoke", lambda t, p: ran.append(1), target=t)
    assert ran == []


def test_a_button_that_changes_under_an_approved_ref_stops_the_click(gw):
    g, token, lease_id, _ = gw
    under = {"name": "", "pressed": ["Delete"]}
    g.checks.element_in_scope_at = lambda s, x, y: dict(under)
    _approving(g, lambda: under.update(pressed=["Delete everything"]))
    ran = []
    with pytest.raises(E.TargetChanged, match="pressed"):
        g.run(token, lease_id, "click", lambda t, p: ran.append(1), target=_on_screen("Pane", "Tools"))
    assert ran == []


def test_new_text_at_an_approved_point_stops_the_click(gw):
    g, token, lease_id, _ = gw
    label = ["Delete\nDel ete"]
    g.checks.label_at = lambda s, x, y: label[0]
    ran = []
    _approving(g, lambda: label.__setitem__(0, "Delete"))  # only the best reading has to stay the same
    g.run(token, lease_id, "click", lambda t, p: ran.append(1), target=Target("point", x=5, y=5))
    assert ran == [1]
    _approving(g, lambda: label.__setitem__(0, "Delete everything"))
    ran.clear()
    with pytest.raises(E.TargetChanged):
        g.run(token, lease_id, "click", lambda t, p: ran.append(1), target=Target("point", x=5, y=5))
    assert ran == []


def test_focus_moving_while_the_person_decides_stops_the_keys(gw):
    g, token, lease_id, _ = gw
    focus = [{**DOC_FOCUS, "type": "Edit", "name": "Search"}]
    g.checks.scope_focus = lambda s: dict(focus[0])
    _approving(g, lambda: focus.__setitem__(0, {**DOC_FOCUS, "type": "Edit", "name": "Amount", "hwnd": 0x11}))
    ran = []
    with pytest.raises(E.TargetChanged):
        g.run(token, lease_id, "hotkey", lambda t, p: ran.append(1), params={"combo": "enter"})
    assert ran == []


def test_a_panic_while_the_person_decides_stops_the_action(gw):
    g, token, lease_id, _ = gw
    t, _ = _live_element()
    _approving(g, lambda: g.panic("test"))
    ran = []
    with pytest.raises(E.GatewayError):
        g.run(token, lease_id, "invoke", lambda t, p: ran.append(1), target=t)
    assert ran == []


def test_the_gate_holds_an_approved_action_to_what_was_approved(gw):
    g, token, lease_id, _ = gw
    t, state = _live_element()
    _approving(g)
    ran = []

    def perform(_, p):
        state.update(t=Target(**{**state["t"].__dict__, "name": "Pay now"}))
        p["gate"]()
        ran.append(1)

    with pytest.raises(E.TargetChanged):
        g.run(token, lease_id, "invoke", perform, target=t)
    assert ran == []


@pytest.mark.parametrize("focused, change, goes_on", [
    (True, {"rect": Rect(5, 5, 15, 15)}, True), (False, {"rect": Rect(5, 5, 15, 15)}, False),
    (True, {"name": "Pay now"}, False), (True, {"rect": Rect(400, 400, 420, 420)}, False)])
def test_an_approved_control_may_move_only_when_it_gets_the_focus(gw, focused, change, goes_on):
    """The app scrolls to it then. It stays the one that was approved, in the same window."""
    g, token, lease_id, _ = gw
    t, state = _live_element()
    _approving(g)
    ran = []

    def perform(_, p):
        state.update(t=Target(**{**state["t"].__dict__, **change}))
        p["focused"] = focused
        p["gate"]()
        ran.append(1)

    with contextlib.nullcontext() if goes_on else pytest.raises((E.TargetChanged, E.TargetStale, sc.OutOfScope)):
        g.run(token, lease_id, "invoke", perform, target=t)
    assert ran == [1] * goes_on


def test_an_approval_expires(gw, monkeypatch):
    g, token, lease_id, _ = gw
    t, _ = _live_element()
    _approving(g)
    monkeypatch.setattr(core, "APPROVAL_TTL_S", -1.0)
    with pytest.raises(E.TargetChanged, match="old"):
        g.run(token, lease_id, "invoke", lambda _, p: p["gate"](), target=t)


def test_an_unchanged_approved_action_runs_once(gw):
    g, token, lease_id, _ = gw
    t, _ = _live_element()
    asked = _approving(g)
    ran = []

    def perform(_, p):
        p["gate"]()
        ran.append(1)

    assert g.run(token, lease_id, "invoke", perform, target=t)["ok"] and ran == [1] and len(asked) == 1


def test_every_action_approval_shows_a_picture_of_the_target(gw):
    g, token, lease_id, _ = gw
    shot = []
    g.checks.picture = lambda s, r: shot.append(r) or b"png"
    t, _ = _live_element()
    asked = _approving(g)
    g.run(token, lease_id, "invoke", lambda _, p: None, target=t)
    g.checks.label_at = lambda s, x, y: "Send"
    g.run(token, lease_id, "click", lambda _, p: None, target=Target("point", x=50, y=50))
    assert [a["picture"] for a in asked] == [b"png", b"png"]
    assert shot[0] == Rect(10, 10, 30, 30) and shot[1].contains(50, 50)


def test_the_desk_box_quotes_the_apps_name_and_names_the_window(monkeypatch):
    from overshoulder import approvals
    monkeypatch.setattr(approvals.w, "title", lambda h: "Checkout - Shop")
    text = approvals._summary({"client": "agent-a", "reason": "invoke on 'Close'", "hwnd": 0x10,
                               "target": {"name": "Close", "kind": "element", "control_type": "Button"}})
    assert "'Close' (the app's name for it) Button" in text and "Window: Checkout - Shop" in text


def test_the_box_names_the_program_and_the_window_before_an_apps_own_words(monkeypatch):
    from overshoulder import approvals
    monkeypatch.setattr(approvals.w, "title", lambda h: "t" * 500)
    text = approvals._summary({"kind": "action", "client": "agent-a", "reason": "r" * 900, "hwnd": 0x10,
                               "process": "shop.exe", "target": {"name": "n" * 900, "control_type": "Button"},
                               "scope": {"title": "s" * 900}})
    lines = [x for x in text.split("\n") if x]
    assert [x.split(":")[0].strip() for x in lines[2:6]] == ["Program", "Window", "Target", "Scope"]
    assert lines[1] == f"    {'r' * 400}... (900 characters)"
    assert lines[3] == f"Window: {'t' * 120}... (500 characters)"
    assert lines[4].startswith(f"Target: '{'n' * 120}... (900 characters)'")
    assert lines[5].count("s") < 200 + 5


# -- wider consequential checks -----------------------------------------------------------------

@pytest.mark.parametrize("name", ["Save", "Replace", "Save as..."])
def test_save_and_replace_buttons_need_approval(gw, name):
    g, token, lease_id, _ = gw
    with pytest.raises(E.ApprovalDenied):
        g.run(token, lease_id, "click", lambda t, p: None, target=Target("element", rect=Rect(10, 10, 30, 30),
                                                                        name=name))


def _on_screen(kind, name="", target="element", **kw):
    return Target(target, rect=Rect(10, 10, 30, 30), name=name, control_type=kind, hwnd=0x10, **kw)


@pytest.mark.parametrize("action", ["click", "double_click", "right_click", "drag"])
def test_a_click_is_judged_by_the_button_it_hits_whatever_the_ref_is_called(gw, action):
    g, token, lease_id, _ = gw
    for target in (_on_screen("", "files", "text"), _on_screen("", "the gear", "vision"), _on_screen("Image"),
                   _on_screen("Window", "Project files"), _on_screen("Pane"), _on_screen("Group", "Tools"),
                   _on_screen("Text", "files"), _on_screen("ListItem", "files"), _on_screen("TabItem", "files"),
                   Target("point", x=20, y=20)):
        ends = {"target": target} if action != "drag" else {"target": Target("point", x=5, y=5), "to_target": target}
        g.checks.element_in_scope_at = lambda s, x, y: {
            "name": "", "pressed": ["", "Delete these files"] if x == 20 else []}
        with pytest.raises(E.ApprovalDenied, match="'Delete these files'"):
            g.run(token, lease_id, action, lambda t, p: None, **ends)
        g.checks.element_in_scope_at = lambda s, x, y: {"name": "Notes", "pressed": ["Bold"]}
        assert g.run(token, lease_id, action, lambda t, p: "ok", **ends)["ok"]


TAKES_A_CLICK = [_on_screen(k, "Bold") for k in (
    "Button", "SplitButton", "Hyperlink", "MenuItem", "CheckBox", "RadioButton", "Edit", "ComboBox", "Spinner")]


@pytest.mark.parametrize("target", TAKES_A_CLICK)
def test_a_control_that_takes_the_click_itself_is_judged_by_its_own_name(gw, target):
    """Not by the text in it, which may say anything."""
    g, token, lease_id, _ = gw
    g.checks.element_in_scope_at = lambda s, x, y: {"name": "Delete", "pressed": []}
    g.checks.label_at = lambda s, x, y: "Delete"
    assert g.run(token, lease_id, "click", lambda t, p: "ok", target=target)["ok"]


@pytest.mark.parametrize("action", ["click", "double_click", "right_click", "drag"])
@pytest.mark.parametrize("target", TAKES_A_CLICK)
def test_a_button_that_lies_on_a_control_gets_the_click(gw, target, action):
    g, token, lease_id, _ = gw
    g.checks.element_in_scope_at = lambda s, x, y: {"name": "", "pressed": ["Delete"]}
    ends = {"target": target, "to_target": target} if action == "drag" else {"target": target}
    with pytest.raises(E.ApprovalDenied, match="'Delete'"):
        g.run(token, lease_id, action, lambda t, p: None, **ends)


def test_an_item_of_an_open_list_gets_the_click_whatever_lies_under_it(gw):
    g, token, lease_id, _ = gw
    looked = []
    g.checks.element_in_scope_at = lambda s, x, y: looked.append(1) or {"name": "Delete", "pressed": ["Delete"]}
    g.checks.label_at = lambda s, x, y: looked.append(1) or "Delete"
    item = _on_screen("ListItem", "two", own_window=lambda: True)
    assert g.run(token, lease_id, "click", lambda t, p: "ok", target=item)["ok"] and looked == []


@pytest.mark.parametrize("action", ["click", "invoke", "toggle", "select"])
@pytest.mark.parametrize("name", ["", "Cmd"])
def test_a_button_is_judged_by_the_texts_in_it_too(gw, action, name):
    """One with a picture and a text has no name, one made from a template that of its class."""
    g, token, lease_id, _ = gw
    says = lambda: ["Delete"]  # noqa: E731
    for kind in ("Button", "SplitButton", "Hyperlink", "MenuItem", "CheckBox", "RadioButton"):
        with pytest.raises(E.ApprovalDenied, match="'Delete'"):
            g.run(token, lease_id, action, lambda t, p: None, target=_on_screen(kind, name, texts=says))
    row = _on_screen("ListItem", "Re: your question", texts=lambda: ["Please delete it"])
    assert g.run(token, lease_id, action, lambda t, p: "ok", target=row)["ok"]  # what it says is not what a click does


@pytest.mark.parametrize("target, read", [
    (_on_screen("", "files", "text"), True), (_on_screen("ListItem"), True), (_on_screen("Text"), True),
    *((_on_screen(kind, "Bar"), True) for kind in ("Window", "Pane", "Group", "Custom", "Image")),
    *((_on_screen(kind, "files"), False) for kind in ("Text", "Document", "List", "ListItem", "TreeItem", "TabItem")),
    (_on_screen("Edit"), False)])
def test_the_text_on_screen_is_read_where_nothing_else_names_what_a_click_hits(gw, target, read):
    g, token, lease_id, _ = gw
    g.checks.label_at = lambda s, x, y: "Delete"
    if read:
        with pytest.raises(E.ApprovalDenied, match="'Delete'"):
            g.run(token, lease_id, "click", lambda t, p: None, target=target)
    else:
        assert g.run(token, lease_id, "click", lambda t, p: "ok", target=target)["ok"]


@pytest.mark.parametrize("action", ["click", "invoke", "toggle", "select"])
def test_a_button_without_a_name_is_judged_by_the_label_drawn_on_it(gw, action):
    g, token, lease_id, _ = gw
    g.checks.label_at = lambda s, x, y: {(20, 20): "Delete"}.get((x, y), "")
    with pytest.raises(E.ApprovalDenied, match="'Delete'"):
        g.run(token, lease_id, action, lambda t, p: None, target=_on_screen("Button"))
    for harmless in (_on_screen("Button", "Bold"), Target("element", control_type="Button", hwnd=0x10)):  # not shown
        if action != "click" or harmless.rect:
            assert g.run(token, lease_id, action, lambda t, p: "ok", target=harmless)["ok"]

    def fails(s, x, y):
        raise RuntimeError("capture failed")

    g.checks.label_at = fails
    with pytest.raises(E.ApprovalDenied, match="could not be read"):
        g.run(token, lease_id, action, lambda t, p: None, target=_on_screen("Button"))


def test_a_drag_that_ends_on_yes_is_judged_by_the_dialog(gw):
    g, token, lease_id, _ = gw
    text = ["Delete 3 files?"]
    g.checks.dialog_text = lambda h: text[0]
    yes = _on_screen("Button", "Yes")
    with pytest.raises(E.ApprovalDenied, match="'Yes' in a dialog that says 'Delete 3 files"):
        g.run(token, lease_id, "drag", lambda t, p: None, target=yes, to_target=yes)
    text[0] = "Your settings were updated."
    assert g.run(token, lease_id, "drag", lambda t, p: "ok", target=yes, to_target=yes)["ok"]


def test_the_element_under_a_screen_point_names_the_button_around_it(monkeypatch):
    def element(kind, name, parent=None):
        return SimpleNamespace(control_type=kind, name=name, CurrentName=name, parent=parent, process_id=1,
                               CurrentIsPassword=False)

    monkeypatch.setattr(core.uia, "UIAElementInfo", lambda e: e)
    at = [None]
    monkeypatch.setattr(core.uia, "_iuia", lambda: SimpleNamespace(
        ElementFromPoint=lambda p: at[0], ControlViewWalker=SimpleNamespace(GetParentElement=lambda e: e.parent)))
    monkeypatch.setattr(core.uia, "texts_in", lambda e: ["Remove"] if e.control_type == "Button" else ["wrong"])
    button = element("Button", "Delete", element("Window", "App"))
    at[0] = element("Image", "", element("Pane", "", button))
    assert core.uia.info_at_point(5, 5) == {"name": "", "type": "Image", "pid": 1, "password": False,
                                            "pressed": ["Delete", "Remove"]}
    at[0] = button
    assert core.uia.info_at_point(5, 5)["pressed"] == ["Delete", "Remove"]
    at[0] = element("Text", "Notes", element("Window", "App"))
    assert core.uia.info_at_point(5, 5)["pressed"] == []


@pytest.mark.parametrize("text", [
    "All selected files will be permanently deleted.", "Move this file to the Recycle Bin?", "This cannot be undone.",
    "This can't be undone.", "This can\u2019t be undone.", "It can't be recovered.", "Removing 3 users",
    "You will lose it.",
    "The disk is being formatted.", "The mail gets sent.", "Its contents are then all overwritten.",
    "Overwriting report.txt", "Your card will be charged.", "Confirm deletion", "It empties the trash",
    "Quit without saving?", "Your changes will not be saved. Continue?", "Your changes won\u2019t be saved.",
    "All data on drive E: will be destroyed.", "The history will be cleared.", "You will be billed $20.",
    "This action is irreversible.", "Move it to the Bin?", "You have unsaved changes.", "The visit will be canceled.",
    "The Acme toolbar will be installed.", "3 items will be purchased.", "The invoice will be paid from your account.",
    "C:\\Users\\me\\report.txt will be deleted",
    # What looks like more of a path after one
    "C:\\Reports\\Old files will be permanently deleted on 12/31/2026. Continue?",
    "C:/Reports/Old files will be deleted on 12/31/2026. Continue?",
    "D:\\Photos already exists. Overwrite its files and/or folders?", "E:\\ will be formatted as FAT32/exFAT.",
    "Copy \\\\nas\\a here and delete \\\\nas\\b?", "C:\\Reports will be deleted by CORP\\ann",
    "C:\\Reports - delete them from \\\\nas\\b too?"])
def test_a_dialog_that_says_what_will_happen_is_asked_about(text):
    assert policy.dialog_reason("click", "OK", text)
    assert policy.approval_reason("click", "Sent items") is None  # only a dialog is judged that way


@pytest.mark.parametrize("text", [
    "Your message has been sent.", "3 files were deleted.", "Report published", "The form was submitted",
    "It is done. Files moved, others deleted by you", "Closed by the user", "You have lost the connection",
    "Trash is empty", "Files are being sent to the printer", "Show the trash in the sidebar",
    "Your report is published", "Installing the update failed", "Acme is installed", "The invoice is paid",
    "Folder: C:\\Users\\me\\Order 2024\\Post", "Folder: D:/Save games/Post",
    "Folder: \\\\server\\Order\\Post", "See https://example.com/order/post",
    "C:\\Users\\me\\OneDrive - Contoso\\Purchase Orders\\march.xlsx was written",
    "Cannot open C:\\Program Files (x86)\\Acme\\save\\slot1.dat"])
def test_a_dialog_that_says_what_has_happened_is_not(text):
    assert policy.dialog_reason("click", "OK", text) is None


@pytest.mark.parametrize("name", [
    "Yes", "Yes, I'm sure", "&Yes", "OK, got it", "Continue anyway", "Proceed to the next step", "Confirm removal",
    "Yes\nThey go at once", "Move to Recycle Bin", "Move to Trash", "Move to the bin", "Close anyway", "Leave",
    "Leave page", "Reload", "Quit", "Exit", "Restart now"])
def test_a_button_that_does_what_its_dialog_asks_is_judged_by_the_question(name):
    question = "Remove report.docx?"
    assert question in policy.dialog_reason("click", name, question)
    assert policy.dialog_reason("click", name, "Your settings were updated.") is None
    assert question in _keys("enter", "Button", name, text=question, buttons=[])


@pytest.mark.parametrize("name", [
    "No", "Cancel", "Close", "Details", "Back", "Go back", "Help", "Browse...", "Next", "Stay on page", "Keep editing",
    "bin", "Recycle Bin settings", "Leave it", "Running apps", "Yesterday", "Exit interview.docx"])
def test_any_other_button_of_a_dialog_is_not(name):
    assert policy.dialog_reason("click", name, "Remove report.docx?") is None


def test_a_button_that_drops_unsaved_work_asks_wherever_it_is():
    for name in ("Exit without saving", "Close without saving"):
        assert policy.approval_reason("click", name)


def test_an_open_menu_is_no_dialog_that_cannot_be_read(monkeypatch):
    """Browsers show theirs in a window that another one owns, as toolkits do their dialogs."""
    kinds = ["pane", "menu", "menuitem", "separator"]
    monkeypatch.setattr(core, "_is_dialog", lambda h: True)
    monkeypatch.setattr(core.w, "_enum_children", lambda h: [])
    monkeypatch.setattr(core, "_inside", lambda h: [(kind, SimpleNamespace(name="")) for kind in kinds])
    assert core._dialog_text(0x10) == ""
    for of_a_dialog in ("titlebar", "button"):  # one that the app paints may have a menu too
        kinds.append(of_a_dialog)
        assert core._dialog_text(0x10) is None
        kinds.remove(of_a_dialog)


def test_an_ok_button_is_judged_by_its_dialogs_text(gw):
    g, token, lease_id, scope = gw
    scope.owned = {*scope.owned, 0x20, 0x21}  # the scope's own dialogs
    asked = []
    texts = {0x20: "Delete 3 files? This cannot be undone.", 0x21: "Your settings were updated."}
    g.checks.dialog_text = lambda h: texts.get(h, "")
    g.approver = policy.CallbackApprover(lambda req: asked.append(req["reason"]) or False)
    ok = Target("element", rect=Rect(10, 10, 30, 30), name="&OK", hwnd=0x20)
    with pytest.raises(E.ApprovalDenied):
        g.run(token, lease_id, "click", lambda t, p: None, target=ok)
    assert "Delete 3 files?" in asked[0]
    harmless = Target("element", rect=Rect(10, 10, 30, 30), name="OK", hwnd=0x21)
    assert g.run(token, lease_id, "click", lambda t, p: "ok", target=harmless)["ok"]
    cancel = Target("element", rect=Rect(10, 10, 30, 30), name="Cancel", hwnd=0x20)
    assert g.run(token, lease_id, "click", lambda t, p: "ok", target=cancel)["ok"]


def _keys(keys, focus, name="", menu=(), text="Delete 3 files?",
          buttons=(("Yes", "Y\r"), ("No", "N"), ("Details", "D")), takes=Takes.NOTHING):
    """Why pressing keys ("alt+y") or typing text ("'yes'") in a dialog needs approval."""
    action, params = ("type", {"text": keys.strip("'"), "combo": None}) if "'" in keys else ("hotkey", {"combo": keys})
    names = [] if takes is Takes.UNSEEN else [name]
    return policy.keys_reason(action, params, names, focus, lambda: menu, lambda chars: (text, list(buttons)),
                              lambda: takes)


@pytest.mark.parametrize("keys, focus, name", [
    ("enter", "Button", "Yes"), ("space", "Button", "Yes"), ("'\r'", "Button", "Yes"),
    ("enter", "Edit", ""), ("enter", "CheckBox", "Don't ask again"), ("'x\n'", "Edit", ""),  # the default button
    ("alt+y", "Edit", ""), ("y", "Button", "No"), ("shift+y", "List", ""), ("'y'", "List", "")])
def test_keys_that_press_yes_are_judged_by_the_dialogs_text(keys, focus, name):
    assert "'Yes', in a dialog that says 'Delete 3 files?'" in _keys(keys, focus, name)
    assert _keys(keys, focus, name, text="Your settings were updated.") is None


@pytest.mark.parametrize("keys, focus, name", [
    ("enter", "Button", "No"), ("space", "Button", "No"), ("alt+n", "Edit", ""), ("n", "Button", "Yes"),
    ("y", "Edit", ""), ("'yes, delete it'", "Edit", ""), ("'y'", "Document", ""),  # only text
    ("ctrl+y", "Button", "Yes"), ("alt+space", "Button", "Yes"), ("tab", "Button", "Yes"), ("esc", "Button", "Yes"),
    ("down", "Button", "Yes"), ("f5", "Button", "Yes")])
def test_keys_that_press_nothing_that_matters_ask_nothing(keys, focus, name):
    assert _keys(keys, focus, name) is None


@pytest.mark.parametrize("keys, first", [("'yes'", "Yes"), ("'x n'", "Bold"), ("'an!'", "No"), ("'dx'", "Details")])
def test_several_letters_that_press_things_are_sent_one_at_a_time(keys, first):
    """After the first one the rest would go to whatever that opens, which nobody has judged."""
    with pytest.raises(E.Denied, match=f"press '{first}'.*one at a time.*ref"):
        _keys(keys, "Button", "Bold", text="Your settings were updated.")
    assert _keys(keys, "Edit") is None and _keys("'xx'", "Button", "Bold") is None
    assert _keys("'yes'", "List", takes=Takes.LETTERS) is None  # a list box or an editor keeps its letters
    assert "'Yes'" in _keys("'x\n'", "Edit") and _keys("'\r\n'", "Button", "No", text="It was done.") is None


@pytest.mark.parametrize("kind", ["ListItem", "CheckBox", "TabItem", "TreeItem"])
def test_text_that_ends_in_a_line_break_is_judged_wherever_it_goes(kind):
    """Nothing follows it, so whatever it presses is only asked about, here the default button."""
    for text in ("'x\n'", "'x\r\n'", "'\n'"):
        assert _keys(text, kind, "two", text="It was done.") is None and "'Yes'" in _keys(text, kind, "two")
    with pytest.raises(E.Denied, match="press 'Yes'"):
        _keys("'\nx'", kind, "two", text="It was done.")


def test_an_editor_of_the_apps_own_kind_gets_whole_sentences():
    """Nothing says whether it writes the letters, so they are judged one by one, and never refused."""
    harmless = {"text": "", "buttons": [("Help", "H"), ("Bold", "B")]}
    assert _keys("'Hello big world'", "Pane", takes=Takes.MAYBE, **harmless) is None
    assert "'Yes'" in _keys("'why not'", "Pane", takes=Takes.MAYBE)
    assert _keys("'line\n'", "Pane", takes=Takes.ALL) is None and _keys("enter", "Pane", takes=Takes.ALL) is None


def test_ctrl_m_is_enter_to_whatever_gets_it(gw):
    """Windows makes Enter's character of it."""
    for combo in ("ctrl+m", "ctrl+shift+m"):
        assert "'Yes'" in _keys(combo, "Edit") and "Enter in a text" in policy.approval_reason(
            "hotkey", params={"combo": combo}, focused_type="Edit")
    for combo in ("ctrl+j", "ctrl+alt+m", "m"):
        assert _keys(combo, "Edit") is None
        assert policy.approval_reason("hotkey", params={"combo": combo}, focused_type="Edit") is None


def test_a_link_with_the_focus_is_pressed_like_a_button():
    """The one in a classic window calls itself a text."""
    for kind in ("Hyperlink", "Text"):
        for combo in ("enter", "space"):
            assert "'Delete account'" in _keys(combo, kind, "Delete account", text="", buttons=[])
    assert _keys("a", "Text", "Delete account", text="", buttons=[]) is None


def test_letters_for_an_open_menu_are_sent_one_at_a_time():
    menu = [("Open...", "O\r "), ("More", "M\r ")]
    for focus in ("Edit", "Button"):
        with pytest.raises(E.Denied, match="press 'More'.*one at a time"):
            _keys("'mo'", focus, menu=menu, takes=Takes.LETTERS)
        assert _keys("'m'", focus, menu=menu) is None and _keys("'xx'", focus, menu=menu) is None


def test_a_control_that_takes_letters_still_leaves_enter_and_alt_to_the_dialog():
    for keys in ("enter", "alt+y"):
        assert "'Yes'" in _keys(keys, "Pane", takes=Takes.LETTERS)
    assert _keys("y", "Pane", takes=Takes.LETTERS) is None


def test_the_control_with_the_focus_is_asked_whether_letters_are_its_own(gw):
    g, token, lease_id, _ = gw
    asked = []
    g.checks.buttons = lambda h: [("Next", "N\r")]
    g.checks.takes = lambda h, at=None: asked.append((h, at)) or Takes.LETTERS
    g.checks.scope_focus = lambda s: {**DOC_FOCUS, "type": "Pane", "hwnd": 0x11}
    assert g.run(token, lease_id, "type", lambda t, p: "ok", params={"text": "nn"})["ok"]
    assert g.run(token, lease_id, "type", lambda t, p: "ok", params={"text": "nn"},
                 target=_on_screen("Pane", "Editor"))["ok"]
    own = _on_screen("List", "Files", control=0x12)  # a window itself, to which they are sent
    assert g.run(token, lease_id, "type", lambda t, p: "ok", params={"text": "nn"}, target=own)["ok"]
    assert asked == [(0x11, None), (0x10, (20, 20)), (0x12, None)]
    g.checks.takes = lambda h, at=None: Takes.NOTHING
    assert g.run(token, lease_id, "type", lambda t, p: "ok", params={"text": "nn"})["ok"]  # it may be an editor
    g.checks.scope_focus = lambda s: {**DOC_FOCUS, "type": "List", "hwnd": 0x11}
    with pytest.raises(E.Denied, match="one at a time"):
        g.run(token, lease_id, "type", lambda t, p: None, params={"text": "nn"})


@pytest.mark.parametrize("asked_before", [False, True])
def test_letters_are_judged_again_once_it_is_known_which_window_gets_them(gw, asked_before):
    """The control may hand the focus on to one inside it, which leaves them to the buttons of the window."""
    g, token, lease_id, _ = gw
    g.approver = policy.CallbackApprover(lambda req: True)
    g.checks.buttons = lambda h: [("Delete", "D")]
    g.checks.takes = lambda h, at=None: Takes.NOTHING if h == 0x13 or asked_before else Takes.LETTERS
    own = _on_screen("List", "Files", control=0x12)

    def send(target, params):
        params["judge"](0x13)
        return "sent"

    if asked_before:
        assert g.run(token, lease_id, "type", send, params={"text": "d"}, target=own)["result"] == "sent"
    else:
        with pytest.raises(E.TargetChanged):
            g.run(token, lease_id, "type", send, params={"text": "d"}, target=own)


# -- windows in which the app draws its controls ---------------------------------------------------

def _button(name, *more, kind="button", **kw):
    return uia.Shown((name, *more), kind, **kw)


def _wpf(name, key="", kind="button", **kw):
    """One of that toolkit, which tells its letter, or that it is the default button."""
    return _button(name, kind=kind, key=key.strip("\r"), default={"\r": True, "": False}.get(key), wpf=True, **kw)


def _drawn(g, *buttons, seen=None):
    """The scope's window is one in which the app draws its own controls. seen: it is in front, where the control with
    the focus is known."""
    g.checks.scope_focus = lambda s: {**DOC_FOCUS, "type": "Window", "name": "Notes"}
    g.checks.draws_controls = lambda h: True
    g.checks.shown_buttons = lambda h, focus=0: list(buttons or [_button("Bold"), _button("Delete files")])
    g.checks.foreground = lambda: PERSON_WINDOW if seen is None else 0x10
    g.checks.focused_element = lambda: seen and {**DOC_FOCUS, "type": seen[0], "name": seen[1]}


def _hotkey(gw, combo):
    g, token, lease_id, _ = gw
    return g.run(token, lease_id, "hotkey", lambda t, p: "ok", params={"combo": combo})["ok"]


def _type(gw, text, **kw):
    g, token, lease_id, _ = gw
    return g.run(token, lease_id, "type", lambda t, p: "ok", params={"text": text}, **kw)["ok"]


@pytest.mark.parametrize("kind", ["button", "splitbutton", "hyperlink", "menuitem"])
def test_enter_and_space_ask_when_the_focus_is_unknown_and_a_button_matters(gw, kind):
    g, *_ = gw
    _drawn(g, _button("Bold"), _button("", "Delete files", kind=kind))
    for combo in ("enter", "space"):
        with pytest.raises(E.ApprovalDenied, match="'Delete files'"):
            _hotkey(gw, combo)
    assert all(_hotkey(gw, combo) for combo in ("a", "tab", "ctrl+b", "alt+d"))
    _drawn(g, _button("Bold"), _button("Delete files", kind=kind, focus=False), _button("Close"))
    assert _hotkey(gw, "space")  # it is in another window than the one with the focus


def test_space_checks_a_box_and_enter_does_not(gw):
    _drawn(gw[0], _button("Erase the disk", kind="checkbox"), _button("Format it", kind="radiobutton"))
    with pytest.raises(E.ApprovalDenied, match="'Erase the disk'"):
        _hotkey(gw, "space")
    assert _hotkey(gw, "enter")


def test_text_with_a_line_break_needs_a_ref_when_the_focus_is_unknown(gw):
    """A space in it is no key and presses nothing. The ref of the window itself says no more than none."""
    g, *_ = gw
    _drawn(g)
    for ref in ({}, {"target": _on_screen("Window", "Notes")}):
        with pytest.raises(E.Denied, match="'Delete files'.*ref of the field"):
            _type(gw, "a\n", **ref)
        assert _type(gw, "two words", **ref)
    assert _type(gw, "two words", target=_on_screen("Edit", "Notes"))
    _drawn(g, _button("Bold"))
    assert _type(gw, "a\n")


def test_buttons_that_cannot_be_read_are_asked_about_when_the_focus_is_unknown(gw):
    g, *_ = gw
    _drawn(g)
    g.checks.shown_buttons = lambda h, focus: (_ for _ in ()).throw(TimeoutError("too slow"))
    with pytest.raises(E.ApprovalDenied, match="could not be read"):
        _hotkey(gw, "enter")
    with pytest.raises(E.Denied, match="could not be read.*ref of the field"):
        _type(gw, "a\n")
    assert _hotkey(gw, "j") and _type(gw, "two words")  # in no such window does a letter alone press a button


@pytest.mark.parametrize("cls, kind, code, drawn", [
    ("App", "Window", 0, True), ("App", "Pane", 0, True), ("App", "", 0, True), ("App", "Document", 0, False),
    ("App", "List", 0, False), ("App", "Pane", core.bg.DLGC_HASSETSEL, False),  # an editor says that it is one
    ("Chrome_RenderWidgetHostHWND", "Document", 0, True)])
def test_a_window_whose_controls_are_drawn_is_known_by_its_kind(monkeypatch, cls, kind, code, drawn):
    monkeypatch.setattr(core.w, "class_name", lambda h: cls)
    monkeypatch.setattr(core.bg, "dialog_code", lambda h: code, raising=False)
    monkeypatch.setattr(core.bg, "root_of", lambda h: 0x99)
    monkeypatch.setattr(core.uia, "info_for_handle", lambda h: {"type": kind})
    assert core._draws_controls(0x10) is drawn


WRITES = core.bg.DLGC_WANTALLKEYS | core.bg.DLGC_HASSETSEL


@pytest.mark.parametrize("cls, code, style, place, takes", [
    ("ListBox", core.bg.DLGC_WANTCHARS, 0, "in a window", Takes.LETTERS),
    ("Button", 0x2000, 0, "in a window", Takes.NOTHING),
    ("Edit", WRITES, 0, "in a window", Takes.LETTERS),  # one with several lines, where Enter is the dialog's
    ("Edit", WRITES, core.bg.ES_WANTRETURN, "in a window", Takes.ALL), ("Canvas", WRITES, 0, "in a window", Takes.ALL),
    ("App", WRITES, 0, "a window", Takes.NOTHING), ("App", WRITES, 0, "a dialog", Takes.NOTHING)])
def test_what_a_control_does_with_letters_is_asked_of_its_window(monkeypatch, cls, code, style, place, takes):
    """A window that draws its controls itself wants every key for them, whichever has the focus."""
    monkeypatch.setattr(core.bg, "root_of", lambda h: h if place == "a window" else 0x99)
    monkeypatch.setattr(core, "_is_dialog", lambda h: place == "a dialog")
    monkeypatch.setattr(core.bg, "dialog_code", lambda h: code if h == 0x11 else 0)
    monkeypatch.setattr(core.w, "class_name", lambda h: cls)
    monkeypatch.setattr(core.w.user32, "GetWindowLongW", lambda h, i: style)
    monkeypatch.setattr(core, "_with_focus", lambda h: 0x11)
    assert core._takes(0x10) is takes
    monkeypatch.setattr(core, "_with_focus", lambda h: 0x12)
    monkeypatch.setattr(core.bg, "deepest_child_at", lambda h, x, y: 0x11)
    assert core._takes(0x10, (5, 6)) is takes  # the control there gets the focus first


def test_the_keys_of_a_whole_screen_are_for_the_window_in_front(monkeypatch):
    monkeypatch.setattr(core.w, "foreground", lambda: 0x10)
    monkeypatch.setattr(core.bg, "input_window", lambda h: h + 1)
    for info in ({"name": "Bold", "type": "Button"}, None):
        monkeypatch.setattr(core.uia, "focused_info", lambda info=info: info)
        assert core._scope_focus(FakeScope()) == (info and {**info, "hwnd": 0x11})


def test_a_known_focus_is_judged_alone(gw):
    """In front the control is known, and an open menu gets the keys itself."""
    g, *_ = gw
    _drawn(g, seen=("Edit", "Notes"))
    assert _hotkey(gw, "space")
    for kind in ("ListItem", "Pane"):  # Enter does what such a control does with it
        _drawn(g, seen=(kind, "Notes"))
        assert _hotkey(gw, "enter")
    for kind in ("CheckBox", "RadioButton"):  # they leave it to the page or dialog around them
        _drawn(g, seen=(kind, "Notes"))
        with pytest.raises(E.ApprovalDenied, match="'Delete files'"):
            _hotkey(gw, "enter")
    _drawn(g)
    g.checks.menu_items = lambda h: [("Open", "O\r ")]
    assert _hotkey(gw, "enter")


def test_a_control_in_front_that_nothing_is_known_about_may_be_any(gw):
    g, *_ = gw
    _drawn(g, seen=("Edit", "Notes"))
    g.checks.focused_element = lambda: None
    with pytest.raises(E.ApprovalDenied, match="'Delete files'"):
        _hotkey(gw, "enter")


def test_the_texts_in_the_button_with_the_focus_are_judged(gw):
    g, *_ = gw
    _drawn(g, _button("Bold"), seen=("Button", ""))
    g.checks.focused_element = lambda: {**DOC_FOCUS, "type": "Button", "name": "", "texts": ["Delete"]}
    with pytest.raises(E.ApprovalDenied, match="'Delete'"):
        _hotkey(gw, "enter")
    with pytest.raises(E.ApprovalDenied, match="'Delete'"):
        _type(gw, "\n", target=_on_screen("Button", "Cmd", texts=lambda: ["Delete"]))


def test_alt_and_a_letter_press_the_button_it_is_marked_on_in_any_app(gw):
    g, *_ = gw
    _drawn(g, _button("Bold", key="b"), _button("Delete files", key="d", alt=True), seen=("Edit", "Notes"))
    with pytest.raises(E.ApprovalDenied, match="'Delete files'"):
        _hotkey(gw, "alt+d")
    assert _hotkey(gw, "alt+b") and _hotkey(gw, "d")


@pytest.mark.parametrize("front", [False, True])
def test_a_letter_marked_on_a_wpf_button_presses_it_in_any_window(gw, monkeypatch, front):
    """Without Alt too, and typed text as well, unless a field writes it."""
    g, *_ = gw
    monkeypatch.setattr(core.w, "class_name", lambda h: "HwndWrapper[App;;1]")
    _drawn(g, _wpf("Bold", "B"), _wpf("Delete files", "D"), seen=("ListItem", "one") if front else None)
    for combo in ("alt+d", "d", "enter"):  # it may be the default button besides
        with pytest.raises(E.ApprovalDenied, match="'Delete files'"):
            _hotkey(gw, combo)
    for text in ("odd", "Dear all"):
        with pytest.raises(E.Denied, match="'Delete files'.*ref"):
            _type(gw, text)
    assert _type(gw, "Dear all", target=_on_screen("Edit", "Notes"))
    assert all(_hotkey(gw, combo) for combo in ("alt+b", "b", "x")) and _type(gw, "x")


def test_the_default_button_of_a_wpf_window_is_known(gw, monkeypatch):
    g, *_ = gw
    monkeypatch.setattr(core.w, "class_name", lambda h: "HwndWrapper[App;;1]")
    for buttons, asks in (((_wpf("Search", "\r"), _wpf("Delete files")), False),
                          ((_wpf("Search"), _wpf("Delete files", "\r")), True)):
        _drawn(g, *buttons, seen=("ListItem", "one"))
        if asks:
            with pytest.raises(E.ApprovalDenied, match="'Delete files'"):
                _hotkey(gw, "enter")
            for ref in (_on_screen("Button", "Bold"), _on_screen("ListItem", "one")):  # neither keeps the line break
                with pytest.raises(E.ApprovalDenied, match="'Delete files'"):
                    _type(gw, "\n", target=ref)
        else:
            assert _hotkey(gw, "enter") and _type(gw, "\n", target=_on_screen("Button", "Bold"))


@pytest.mark.parametrize("b, dialog, alt, unseen, kind, keys", [
    (_button("Yes"), True, False, False, "", None),  # its toolkit doesn't tell which letter it takes
    (_button("Yes", key="Y"), True, False, False, "edit", "Y\r"), (_button("Yes"), False, True, False, "", ""),
    (_button("Yes", key="y", alt=True), False, True, False, "edit", "Y"),
    (_button("Yes", key="y", alt=True), False, False, False, "edit", ""),
    (_button("Yes", key="y"), False, False, False, "edit", ""),  # a web page's, which takes it with Alt
    (_wpf("Yes", "Y"), False, False, False, "edit", "Y\r"), (_wpf("Yes"), True, False, False, "edit", ""),
    (_wpf("File", "F", kind="menuitem", alt=True), False, False, False, "", ""),
    (_wpf("File", "F", kind="menuitem", alt=True), False, True, False, "", "F"),
    (_button("Off", kind="checkbox"), True, False, False, "", ""),
    (_button("Off", kind="checkbox"), False, False, True, "", " "),
    (_button("More", kind="hyperlink"), False, False, False, "checkbox", ""),
    (_button("Yes"), False, False, False, "checkbox", "\r"), (_button("Yes"), False, False, False, "listitem", "")])
def test_the_keys_that_press_a_drawn_button(b, dialog, alt, unseen, kind, keys):
    assert core._keys_on(b, dialog, alt, unseen, kind) == keys


@pytest.mark.parametrize("keys, focus", [("space", ""), ("enter", "Pane"), ("y", "Window"), ("'a'", "")])
def test_what_is_not_known_about_a_dialogs_keys_is_asked_about(keys, focus):
    """Nothing says which button has the focus, or which letter presses it."""
    assert "'Yes'" in _keys(keys, focus, buttons=[("No", None), ("Yes", None)])
    assert "could not be read" in _keys(keys, focus, text=None, buttons=[])


def test_a_word_is_typed_where_no_button_that_matters_can_take_a_letter_of_it():
    assert _keys("'John'", "", text="", buttons=[("Bold", None), ("Search", None)]) is None


def test_a_button_named_for_what_it_does_asks_in_any_window():
    assert "'Send now'" in _keys("alt+s", "Edit", text="", buttons=[("Send now", "S")])
    assert "'Delete file'" in _keys("space", "Button", "Delete file", text="", buttons=[])
    assert "'Erase disk'" in _keys("space", "CheckBox", "Erase disk", text="", buttons=[])
    assert _keys("enter", "CheckBox", "Erase disk", text="", buttons=[]) is None
    assert _keys("alt+o", "Edit", text="", buttons=[("Send now", "S"), ("OK", "O")]) is None


def test_an_open_menu_gets_the_keys_whatever_has_the_focus():
    menu = [("Open...", "O\r "), ("Save", "S\r "), ("Exit", "X\r ")]
    for keys in ("s", "'s'", "enter"):  # which item Enter chooses is not known
        assert "'Save'" in _keys(keys, "Document", menu=menu)
    for keys in ("o", "down", "esc", "ctrl+s"):
        assert _keys(keys, "Document", menu=menu) is None
    assert "could not be read" in _keys("o", "Document", menu=None) and _keys("esc", "Document", menu=None) is None


def test_the_items_of_an_open_menu_are_known_whatever_its_window_calls_itself(monkeypatch):
    """Chrome's is a pane that holds a menu, and gives an item's letter as its accelerator. A .NET one may be empty:
    its items are listed under the menu bar."""
    def item(name, accelerator="", access=""):
        return "menuitem", SimpleNamespace(name=name, element=SimpleNamespace(
            CurrentAcceleratorKey=accelerator, CurrentAccessKey=access, CurrentHasKeyboardFocus=False))

    inside, under_the_bar = [], []
    kind = {"type": "Pane"}
    monkeypatch.setattr(core.bg, "open_menus", lambda h: [])
    monkeypatch.setattr(core.w, "menus_of", lambda h: [0x50])
    monkeypatch.setattr(core, "_inside", lambda h, *kinds: inside)
    monkeypatch.setattr(core.uia, "info_for_handle", lambda h: kind)
    monkeypatch.setattr(core.uia, "items_shown_in", lambda menu, window: under_the_bar)
    assert core._menu_items(0x10) == []  # an empty popup that is no menu
    inside += [("pane", None), item("Delete data", "d"), item("Zoom"), item("Save", "Ctrl+S", "Alt, S")]
    assert core._menu_items(0x10) == [("Delete data", "D\r "), ("Zoom", None), ("Save", "S\r ")]
    lit = item("Open file")
    lit[1].element.CurrentHasKeyboardFocus = True
    inside[1:] = [lit, item("Delete everything")]
    assert core._menu_items(0x10) == [("Open file", None),  # Enter chooses the one that is lit, a letter any
                                      ("Delete everything", "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")]
    inside.clear()
    kind["type"] = "Menu"
    assert core._menu_items(0x10) is None
    under_the_bar.append(item("Delete", access="d")[1])
    assert core._menu_items(0x10) == [("Delete", "D\r ")]


def test_keys_for_a_menu_or_dialog_that_fails_to_be_read_are_asked_about(gw):
    g, token, lease_id, _ = gw

    def fails(hwnd):
        raise OSError("gone")

    for name in ("menu_items", "dialog_text"):
        works = getattr(g.checks, name)
        setattr(g.checks, name, fails)
        g.checks.scope_focus = lambda s: {**DOC_FOCUS, "type": "Button", "name": "No"}
        with pytest.raises(E.ApprovalDenied, match="could not be read"):
            g.run(token, lease_id, "hotkey", lambda t, p: None, params={"combo": "y"})
        assert g.run(token, lease_id, "hotkey", lambda t, p: "ok", params={"combo": "esc"})["ok"]
        setattr(g.checks, name, works)


def test_the_keys_of_a_dialog_are_asked_about_before_they_are_sent(gw):
    g, token, lease_id, _ = gw
    asked, sent = [], []
    g.approver = policy.CallbackApprover(lambda req: asked.append(req["reason"]) or False)
    g.checks.dialog_text, g.checks.buttons = lambda h: "Delete 3 files?", lambda h: [("Yes", "Y\r"), ("No", "N")]
    g.checks.scope_focus = lambda s: {**DOC_FOCUS, "type": "Edit"}
    for action, params in (("hotkey", {"combo": "enter"}), ("type", {"text": "a\n"}), ("hotkey", {"combo": "alt+y"})):
        with pytest.raises(E.ApprovalDenied):
            g.run(token, lease_id, action, lambda t, p: sent.append(1), params=params)
    assert len(asked) == 3 and all("'Yes', in a dialog that says 'Delete 3 files?'" in a for a in asked)
    assert g.run(token, lease_id, "type", lambda t, p: "ok", params={"text": "yes"})["ok"] and sent == []


def test_a_window_that_cannot_be_read_is_asked_about_before_a_key(gw):
    g, token, lease_id, _ = gw
    g.checks.buttons = lambda h: (_ for _ in ()).throw(OSError("gone"))
    with pytest.raises(E.ApprovalDenied, match="could not be read"):
        g.run(token, lease_id, "hotkey", lambda t, p: None, params={"combo": "enter"})


def test_real_keys_are_judged_by_the_control_that_has_the_focus_then(gw):
    """An app that draws its own controls shows which one has the focus only once it is in front."""
    g, token, lease_id, _ = gw
    g.approver = policy.CallbackApprover(lambda req: True)
    g.checks.focused_element = lambda: {**DOC_FOCUS, "type": "Button", "name": "Send"}
    with pytest.raises(E.ApprovalRequired, match="'Send'.*invoke or click"):
        g.run(token, lease_id, "hotkey", lambda t, p: real(p), params={"combo": "enter"})
    assert g.run(token, lease_id, "hotkey", lambda t, p: real(p), params={"combo": "tab"})["ok"]
    g.checks.buttons = lambda h: [("Send", "\r")]  # known before, so the person is asked and says Yes
    assert g.run(token, lease_id, "hotkey", lambda t, p: real(p), params={"combo": "enter"})["ok"]
    g.checks.focused_element = lambda: {**DOC_FOCUS, "type": "Button", "name": "Delete"}
    with pytest.raises(E.ApprovalRequired, match="'Delete'"):  # but not to this
        g.run(token, lease_id, "hotkey", lambda t, p: real(p), params={"combo": "enter"})


@pytest.mark.parametrize("text", ["\x16", "a\x1b", "\x08", "\x7f"])
def test_text_with_control_characters_is_refused(gw, text):
    """They are keys: Ctrl+V, Esc, Backspace, Ctrl+Backspace."""
    g, token, lease_id, _ = gw
    with pytest.raises(E.Denied, match="control characters"):
        g.run(token, lease_id, "type", lambda t, p: None, params={"text": text})


@pytest.mark.parametrize("combo", ["a+enter", "alt+f+s", "ctrl+b+enter", "space+space", "enter+enter",
                                   "ctrl+b+b"])
def test_a_hotkey_holds_one_key(gw, combo):
    g, token, lease_id, _ = gw
    with pytest.raises(E.Denied, match="more than one key"):
        g.run(token, lease_id, "hotkey", lambda t, p: None, params={"combo": combo})


def test_a_dialog_whose_text_cannot_be_read_is_asked_about(gw):
    g, token, lease_id, scope = gw
    scope.owned = {*scope.owned, 0x20}
    g.checks.dialog_text = lambda h: (_ for _ in ()).throw(OSError("gone"))
    with pytest.raises(E.ApprovalDenied) as e:
        g.run(token, lease_id, "click", lambda t, p: None,
              target=Target("element", rect=Rect(10, 10, 30, 30), name="Yes", hwnd=0x20))
    assert "could not be read" in str(e.value)


def test_an_ocr_ok_at_a_point_is_judged_by_the_dialog_under_it(gw):
    g, token, lease_id, _ = gw
    g.checks.label_at = lambda s, x, y: "OK"
    g.checks.window_under = lambda x, y: 0x20
    g.checks.dialog_text = lambda h: "Do you want to replace it?" if h == 0x20 else ""
    with pytest.raises(E.ApprovalDenied):
        g.run(token, lease_id, "click", lambda t, p: None, target=Target("point", x=15, y=15))


@pytest.mark.desktop  # a message box comes in front; test_dialogs.py reads dialogs that don't
def test_dialog_text_reads_a_real_message_box():
    import ctypes
    import threading as th
    import time

    from overshoulder.driver import windows as w
    from overshoulder.gateway.core import _dialog_text
    title = f"overshoulder-test-{time.time_ns()}"
    t = th.Thread(target=lambda: ctypes.windll.user32.MessageBoxW(0, "Delete everything?", title, 0x40000),
                  daemon=True)
    t.start()
    hwnd = 0
    for _ in range(50):
        hwnd = ctypes.windll.user32.FindWindowW("#32770", title)
        if hwnd:
            break
        time.sleep(0.1)
    try:
        assert hwnd and "Delete everything?" in _dialog_text(hwnd) and title in _dialog_text(hwnd)
        assert _dialog_text(0) == ""
    finally:
        ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
        t.join(5)
    assert not w.is_window(hwnd)


# -- file dialogs in a window scope -------------------------------------------------------------

def _dialog_gw(gw):
    g, token, lease_id, scope = gw
    scope.owned = {*scope.owned, 0x30}
    g.checks.file_dialog = lambda h: h == 0x30
    return g, token, lease_id


def test_a_file_dialog_in_a_window_scope_is_asked_about_once_per_lease(gw):
    g, token, lease_id = _dialog_gw(gw)
    asked = []
    g.approver = policy.CallbackApprover(lambda req: asked.append(req["reason"]) or True)
    name_box = Target("element", rect=Rect(10, 10, 30, 30), name="File name", hwnd=0x30)
    assert g.run(token, lease_id, "click", lambda t, p: "ok", target=name_box)["ok"]
    assert g.run(token, lease_id, "click", lambda t, p: "ok", target=name_box)["ok"]
    assert len(asked) == 1 and "file dialog" in asked[0]
    in_app = Target("element", rect=Rect(10, 10, 30, 30), name="Bold", hwnd=0x10)
    assert g.run(token, lease_id, "click", lambda t, p: "ok", target=in_app)["ok"] and len(asked) == 1


def test_a_refused_file_dialog_stays_refused(gw):
    g, token, lease_id = _dialog_gw(gw)
    t = Target("element", rect=Rect(10, 10, 30, 30), name="File name", hwnd=0x30)
    for _ in range(2):
        with pytest.raises(E.ApprovalDenied):
            g.run(token, lease_id, "click", lambda t, p: None, target=t)


def test_typing_into_a_focused_file_dialog_is_asked_about(gw):
    g, token, lease_id = _dialog_gw(gw)
    g.checks.scope_focus = lambda s: {**DOC_FOCUS, "hwnd": 0x30}
    with pytest.raises(E.ApprovalDenied) as e:
        g.run(token, lease_id, "type", lambda t, p: None, params={"text": r"C:\Windows"})
    assert "file dialog" in str(e.value)


@pytest.mark.parametrize("how", ["right_click", "shift+f10"])
def test_context_menus_in_a_file_dialog_are_refused(gw, how):
    g, token, lease_id = _dialog_gw(gw)
    g.approver = policy.CallbackApprover(lambda req: True)
    g.checks.scope_focus = lambda s: {**DOC_FOCUS, "hwnd": 0x30}
    t = Target("element", rect=Rect(10, 10, 30, 30), name="report.pdf", hwnd=0x30)
    with pytest.raises(E.Denied):
        if how == "right_click":
            g.run(token, lease_id, "right_click", lambda t, p: None, target=t)
        else:
            g.run(token, lease_id, "hotkey", lambda t, p: None, params={"combo": how})


def test_is_file_dialog_on_real_windows():
    import ctypes

    from overshoulder.gateway.core import _is_file_dialog
    assert _is_file_dialog(0) is False
    assert _is_file_dialog(ctypes.windll.user32.GetDesktopWindow()) is False


def test_real_input_is_refused_when_the_person_watch_could_not_start(tmp_path):
    g, token, lease_id, seen = _borrow_gateway(tmp_path, [6.0])

    class DeadWatch(FakeWatch):
        ok = False

    g.checks.person_watch = DeadWatch
    with pytest.raises(E.NeedsRealInput) as e:
        g.run(token, lease_id, "click", lambda t, p: real(p), target=Target("point", x=5, y=5))
    assert "watch" in str(e.value) and seen["forward"] == []


# -- a panic stays until the person lifts it -----------------------------------------------------

def test_resume_without_the_persons_yes_does_not_lift_a_panic(gw):
    g, token, _, _ = gw
    g.panic()
    assert not g.resume()  # DenyAll: nobody said yes
    assert g.status()["paused"]
    with pytest.raises(E.Paused):
        g.acquire(token, "window:16")
    asked = []
    g.approver = policy.CallbackApprover(lambda req: asked.append(req) or True)
    assert g.resume() and not g.status()["paused"]
    assert asked[0]["kind"] == "resume" and "panic" in asked[0]["reason"]


def test_a_plain_pause_resumes_without_asking(gw):
    g, _, _, _ = gw
    g.pause("operator pause")
    assert g.resume() and not g.status()["paused"]


def test_a_newer_panic_is_not_lifted_by_a_yes_to_an_older_one(gw):
    g, _, _, _ = gw
    g.panic("first")

    def yes_but_panic_again(req):
        g.panic("second")
        return True

    g.approver = policy.CallbackApprover(yes_but_panic_again)
    assert not g.resume()
    assert "second" in g.status()["paused"]


# -- the person's answers ------------------------------------------------------------------------------

class Desk:
    """A person at the box who gives these answers; None closes it without one."""

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    def approve(self, request):
        self.asked.append(request)
        answer = self.answers.pop(0)
        request["answered_by"] = None if answer is None else "desktop"
        return bool(answer)


def _asked_gateway(tmp_path, *answers):
    desk = Desk(*answers)
    g = gateway_for_tests(tmp_path, checks=ok_checks(), scope_factory=lambda spec: FakeScope(), approver=desk)
    token = g.registry.add("agent-a", window="allow")
    client = g.registry.authenticate(token)

    def session():
        request = g.leases.request(client, None, start=True)
        return request.session, g.acquire(token, "window:16", request=request)["lease_id"]

    def press(lease, name="Send"):
        return g.run(token, lease, "click", lambda t, p: "done", target=_on_screen("Button", name))

    return g, desk, session, press


def test_two_noes_in_a_row_stop_an_agent_until_the_person_lets_it_go_on(tmp_path):
    g, desk, session, press = _asked_gateway(tmp_path, False, False, False, True, True)
    who, lease = session()
    with pytest.raises(E.ApprovalDenied) as first:
        press(lease)
    assert "stopped" not in str(first.value) and g.status()["stopped"] == []
    with pytest.raises(E.ApprovalDenied, match="twice in a row, so it is stopped"):
        press(lease)
    assert g.status()["stopped"] == ["agent-a 1"]
    with pytest.raises(E.Paused, match="No to agent-a 1 twice"):
        press(lease, "Bold")  # nothing that would be asked about
    g.leases.revoke("test")
    with pytest.raises(E.Paused):  # nor as someone new
        session()
    assert not g.resume() and g.status()["stopped"] == ["agent-a 1"], "they said No once more"
    assert g.resume() and g.status()["stopped"] == []
    assert [r["kind"] for r in desk.asked] == ["action", "action", "resume", "resume"]
    _, lease = session()
    assert press(lease)["ok"]


def test_a_yes_between_two_noes_and_a_question_nobody_answered_stop_nobody(tmp_path):
    g, _, session, press = _asked_gateway(tmp_path, False, True, False, None, None)
    _, lease = session()
    for expected in (False, True, False, False, False):
        if expected:
            press(lease)
        else:
            with pytest.raises(E.ApprovalDenied):
                press(lease)
    assert g.status()["stopped"] == []
    assert press(lease, "Bold")["ok"]


def test_another_client_goes_on_while_one_is_stopped(tmp_path):
    g, _, session, press = _asked_gateway(tmp_path, False, False)
    _, lease = session()
    for _ in range(2):
        with pytest.raises(E.ApprovalDenied):
            press(lease)
    g.leases.revoke("test")
    other = g.registry.add("agent-b", window="allow")
    lease = g.acquire(other, "window:16", request=g.leases.request(g.registry.authenticate(other), None, start=True))
    assert g.run(other, lease["lease_id"], "click", lambda t, p: 1, target=_on_screen("Button", "Bold"))["ok"]


def test_a_panic_ends_a_question_and_the_agent_hears_of_the_panic(tmp_path):
    from overshoulder.approvals import ApproverChain

    class Box:
        name = "desktop"

        def ask(self, q, stop):
            stop.wait(3)

    g, _, session, press = _asked_gateway(tmp_path)
    g.approver = ApproverChain(lambda: [Box()], 3)
    _, lease = session()
    threading.Timer(0.3, g.panic).start()
    began = time.monotonic()
    with pytest.raises(E.LeaseRevoked, match="panic"):
        press(lease)
    assert time.monotonic() - began < 2 and g.status()["stopped"] == []
