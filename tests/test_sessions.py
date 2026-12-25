"""Session ownership independently of MCP connection lifetime."""

import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from overshoulder.gateway import errors as E  # noqa: E402
from overshoulder.gateway.core import gateway_for_tests  # noqa: E402
from overshoulder.gateway.lease import QUEUE_STALE_S, LeaseManager  # noqa: E402
from overshoulder.gateway.policy import CallbackApprover  # noqa: E402
from overshoulder.service import Service  # noqa: E402
from tests.test_gateway import Clock, FakeScope, ok_checks  # noqa: E402


@pytest.fixture
def desk(tmp_path):
    clock = Clock()
    gw = gateway_for_tests(tmp_path, leases=LeaseManager(clock), checks=ok_checks(),
                           scope_factory=lambda spec: FakeScope(owned=[int(spec.split(":")[1])]))
    token = gw.registry.add("editor", window="allow")
    return Service(gw, tmp_path / "shots"), token, gw.registry.authenticate(token), clock


def test_re_scope_retires_pending_calls_refs_and_consent_but_keeps_limits(desk):
    svc, token, client, _ = desk
    leases = svc.gw.leases
    start = leases.request(client, None, start=True)
    svc.acquire(token, "window:16", limits={"no_typing": True}, request=start)
    old = leases.request(client, start.session.key)
    leases.active().meta["file_dialogs"] = {17}
    ref = svc.cache.put(SimpleNamespace(runtime_id=(1,)), 16, 0).ref
    assert svc.acquire(token, "window:16", request=old)["lease_id"] == old.lease_id
    svc.acquire(token, "window:32", request=old)
    assert svc.cache.get(ref) is None
    assert "file_dialogs" not in leases.active().meta
    assert leases.active().scope.limits.effective.no_typing
    assert leases.request(client, start.session.key).lease_id != old.lease_id
    with pytest.raises(E.LeaseInvalid):
        leases.validate(old)


def test_only_live_session_keys_work_and_queue_order_survives_retries(desk):
    svc, token, client, clock = desk
    leases = svc.gw.leases
    a, b, c = [leases.request(client, None, start=True) for _ in range(3)]
    svc.acquire(token, "window:16", ttl_s=60, request=a)
    for req, place in [(b, 1), (c, 2)]:
        with pytest.raises(E.LeaseBusy) as err:
            svc.acquire(token, "window:32", request=req)
        assert err.value.position == place
    clock.t += 5
    with pytest.raises(E.LeaseBusy) as err:
        svc.acquire(token, "window:32", request=leases.request(client, c.session.key))
    assert err.value.position == 2
    clock.t += QUEUE_STALE_S - 4
    with pytest.raises(E.LeaseInvalid):
        leases.request(client, b.session.key)
    assert leases.status()["queue"] == [c.session.label]
    clock.t += 30
    with pytest.raises(E.LeaseInvalid):
        leases.request(client, a.session.key)
    with pytest.raises(E.LeaseInvalid):
        LeaseManager().request(client, a.session.key)


def test_panic_during_approval_cancels_even_after_resume(desk):
    svc, token, client, _ = desk
    gw = svc.gw
    gw.registry.set_grants(client.name, window="approve")
    start = gw.leases.request(client, None, start=True)
    seen = []

    def answer(req):
        seen.append(req["client"])
        gw.panic()
        gw.leases.lift_panic(gw.leases.panicked()[0])
        return True

    gw.approver = CallbackApprover(answer)
    with pytest.raises(E.LeaseRevoked):
        svc.acquire(token, "window:16", request=start)
    assert seen == ["editor 1"]
    assert gw.leases.active() is None


def test_rotating_a_client_token_does_not_transfer_its_session(desk):
    svc, token, client, _ = desk
    start = svc.gw.leases.request(client, None, start=True)
    svc.acquire(token, "window:16", request=start)
    new = svc.gw.registry.add(client.name, window="allow")
    with pytest.raises(E.LeaseInvalid):
        svc.gw.leases.request(svc.gw.registry.authenticate(new), start.session.key)


def test_recordings_are_distinct_and_only_finished_ones_are_shared(desk, monkeypatch):
    from overshoulder.recorder import Recording

    svc, token, client, _ = desk
    session = svc.gw.leases.request(client, None, start=True)
    lease = svc.acquire(token, "window:16", request=session)["lease_id"]
    stopped = threading.Event()

    def fake_start(rec):
        rec.size = (100, 100)
        rec.meta.update(start=time.time(), size=rec.size)

    original_stop = Recording.stop

    def stop(rec):
        meta = original_stop(rec)
        stopped.set()
        return meta

    monkeypatch.setattr(Recording, "start", fake_start)
    monkeypatch.setattr(Recording, "stop", stop)
    monkeypatch.setattr(time, "strftime", lambda *args: "same-second")
    first = svc.record_start(token, lease, name="demo")["recording"]
    assert svc.own_recording(token, first, session.session.key) == Path(first)
    with pytest.raises(E.GatewayError, match="recording session"):
        svc.annotate(token, first)
    svc.record_stop(token, lease)
    assert svc.own_recording(token, first) == Path(first)
    stopped.clear()
    second = svc.record_start(token, lease, name="demo")["recording"]
    assert first != second
    assert not (Path(second) / "meta.json").exists()
    svc.gw.panic()
    assert stopped.wait(3)
    assert not svc._recordings
    assert svc.own_recording(token, second) == Path(second)
