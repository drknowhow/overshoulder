"""Leases: each lets one agent work in one window, a few agents side by side.

A lease has a TTL renewed by heartbeats. An agent whose window is taken, or who comes when all places are, waits in a
FIFO queue. Agents may act only while the
watchdog says that its panic key works (need_watchdog). The watchdog can revoke all
leases (panic key, which also pauses everything) or pause with HUMAN_PAUSE while the person uses
the PC, which holds back only the person's real mouse and keyboard. A revoked lease never comes back;
the holder must acquire a new one. Pauses of different kinds stand side by side, and lifting one leaves
the others.
"""

from __future__ import annotations

import secrets
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from weakref import WeakSet

from overshoulder.gateway.errors import LeaseBusy, LeaseInvalid, LeaseRevoked, NotYourTurn, Paused, TakenOver

DEFAULT_TTL_S = 60.0
MAX_TTL_S = 600.0
# A queued client that stops retrying loses its place, so an abandoned request cannot block everyone.
QUEUE_STALE_S = 30.0
TAKEN = "the person took over this window"
PASSED = "another agent acts in this window now"
IDLE_S = 120.0  # an agent that has done nothing for this long gives its turn to one that waits for the window
KEPT = ("log_text", "session_limits")  # what of Lease.meta goes on in the next lease of an agent
HELD_S = 1800.0  # how long an agent keeps its place while the person has its window
NOTICE_S = 300.0  # and how long it has to find out that they have handed it back
# The watchdog's pause while the person uses the PC. It holds back only actions that need their real
# input, which may wait it out; background work goes on. Every other pause (panic, operator) stops all.
HUMAN_PAUSE = "human input"
PANIC_SUFFIX = "; an operator must resume"  # how a panic's reason ends
# What can hold agents, strongest first; the strongest is the one shown. "panic" ends with the person's Yes
# to that panic, "config" with their answer about changed settings, "watchdog" when its panic key works again,
# "operator" with `overshoulder resume`, "human" (HUMAN_PAUSE) when they stop using the PC.
PAUSE_KINDS = ("panic", "config", "watchdog", "operator", "human")
BEAT_S = 4.0  # agents stop when the watchdog has not said for this long that its panic key works
NO_WATCHDOG = "the watchdog isn't running, doesn't answer or is an older version, so there is no panic key"
KEY_TAKEN = "another program holds the panic key {}"
# What follows it. An agent gets no command: one with a shell could start the watchdog or change the person's
# panic key by itself.
FOR_AGENTS = "; only the person can fix this; tell them"
START_WATCHDOG = ". `overshoulder watchdog` starts it; `overshoulder autostart install` restarts both programs"
FREE_KEY = (". It may be an Overshoulder watchdog from before an update: end that one, or run `overshoulder autostart "
            "install` if it starts at login. Otherwise the watchdog takes the key once it is free, or another one "
            "given with --hotkey (`overshoulder watchdog`, `overshoulder autostart install`)")
REVOKED_MEMORY = 1000
NOES = 2  # an agent that hears No this often in a row is stopped
STOPPED = ("the person said No to {} twice in a row, so it is stopped until they let it go on. Only the person can do "
           "that; tell them")


@dataclass(eq=False)
class Session:
    client: str
    label: str
    credential: str = field(repr=False)
    key: str = field(default_factory=lambda: secrets.token_urlsafe(24), repr=False)
    returned: bool = False  # someone presented the key after joining the queue
    pending: WeakSet[Request] = field(default_factory=WeakSet, repr=False)
    expired_as: str | None = None  # lease id, or "queued" if the queue entry timed out


@dataclass(frozen=True, eq=False)
class Request:
    """What the caller held before waiting for the desktop. A queued session has no lease yet."""
    panic: int
    session: Session | None
    lease_id: str | None = None
    new: bool = False


@dataclass
class Lease:
    id: str
    client: str
    scope: object  # overshoulder.scope.Scope
    ttl_s: float
    expires_at: float
    acquired_at: float
    revoked: str | None = None
    actions: int = 0
    meta: dict = field(default_factory=dict)
    session: Session | None = None
    asking: int = 0  # how many questions to the person are open for it
    asking_since: float | None = None
    place: int = 0  # 0, 1, ...: which of the places it has, and with it its colour
    held: bool = False  # the person has taken its window over; it goes on when they hand it back
    watches: bool = False  # it only looks at the window, in which another agent may act meanwhile
    busy: bool = False  # it is doing a step
    acted_at: float = 0.0  # when it did its last one, or last waited for the person

    @property
    def owner(self) -> str | Session:
        return self.session or self.client

    @property
    def label(self) -> str:
        return self.session.label if self.session else self.client


class LeaseManager:
    def __init__(self, clock: Callable[[], float] = time.monotonic, places: Callable[[], int] = lambda: 1,
                 clash: Callable[[object, object], bool] = lambda a, b: True,
                 shares: Callable[[object, object], bool] = lambda a, b: False):
        """places: how many agents may work at once. clash: whether two scopes can't be held side by side. shares:
        whether one agent may look at the first while another acts in the second."""
        self._clock, self._places, self._clash, self._shares = clock, places, clash, shares
        self._lock = threading.RLock()
        self._leases: dict[str, Lease] = {}
        self._revoked: OrderedDict[str, str] = OrderedDict()
        self._queue: deque[str | Session] = deque()
        self._queue_seen: dict[str | Session, float] = {}
        # The scope that each one in the queue waits for, and whether only to watch it.
        self._wants: dict[str | Session, tuple[object, bool]] = {}
        self._numbers: dict[str, int] = {}
        self._pauses: dict[str, str] = {}  # kind -> reason
        self._panics = 0  # numbers the panics, so that a Yes lifts only the one it was asked about
        self._needs_watchdog = False
        self._noes: dict[str | Session, int] = {}  # how many No's in a row each agent has heard
        self._stopped: list[str | Session] = []  # those that heard NOES of them, until the person lets them go on
        self._well_at = self._taken_at = float("-inf")  # when a watchdog had its panic key, and when one had not
        self.hotkey = ""  # the panic key, as the watchdog named it
        # Called with (lease, reason) whenever a lease ends: released, expired or revoked. It runs under
        # the lease lock, so it must only hand the lease off.
        self.on_end: Callable[[Lease, str], None] | None = None

    # -- state ---------------------------------------------------------------------------------

    def _end(self, lease: Lease, reason: str) -> None:
        self._leases.pop(lease.id, None)
        self._revoked[lease.id] = reason
        while len(self._revoked) > REVOKED_MEMORY:
            self._revoked.popitem(last=False)
        if self.on_end is not None:
            try:
                self.on_end(lease, reason)
            except Exception:  # learning is never allowed to keep a lease alive
                pass

    def _expire(self) -> None:
        now = self._clock()
        for a in list(self._leases.values()):
            if a.asking_since is None and now >= a.expires_at:
                if a.session:
                    a.session.expired_as = a.id
                self._end(a, "expired")
        for c in [c for c in self._queue if now - self._queue_seen.get(c, now) > QUEUE_STALE_S]:
            if isinstance(c, Session):
                if c.pending:
                    continue
                c.expired_as = "queued"
            self.leave_queue(c)

    def get(self, lease_id: str | None) -> Lease | None:
        """The lease with this id, if it is in force."""
        with self._lock:
            self._expire()
            return self._leases.get(lease_id)

    def all(self) -> list[Lease]:
        """Every lease in force, the oldest first."""
        with self._lock:
            self._expire()
            return list(self._leases.values())

    def of(self, owner: str | Session) -> Lease | None:
        """The lease of this session, or of a client that works without one."""
        return next((a for a in self.all() if a.owner == owner), None)

    def status(self, more: Callable[[Lease], dict] = lambda a: {}) -> dict:
        """more: what else to say about each lease."""
        with self._lock:
            agents = []
            for a in self.all():
                now = a.asking_since if a.asking_since is not None else self._clock()
                one = {"client": a.label, "place": a.place, "held": a.held, "watches": a.watches,
                       "scope": a.scope.describe(),
                       "expires_in_s": round(a.expires_at - now, 1), "actions": a.actions}
                try:
                    b = a.scope.bounds()
                    one["bounds"] = [b.left, b.top, b.right, b.bottom]
                except Exception:
                    one["bounds"] = None  # scope went stale; the next action will say so
                agents.append({**one, **more(a)})
            return {"paused": self.paused_reason(), "pauses": self.pauses(), "agents": agents, "places": self._places(),
                    "active": agents[0] if agents else None,  # what a watchdog of 0.1 shows until it is restarted
                    "queue": [s.label if isinstance(s, Session) else s for s in self._queue],
                    "stopped": self.stopped()}

    # -- the person's answers ------------------------------------------------------------------

    def answered(self, agent: str | Session, yes: bool) -> bool:
        """Note the person's answer to a question of this agent. Returns whether that has stopped it."""
        with self._lock:
            if yes:
                self._noes.pop(agent, None)
                return False
            self._noes[agent] = self._noes.get(agent, 0) + 1
            if self._noes[agent] >= NOES and agent not in self._stopped:
                self._stopped.append(agent)
            return agent in self._stopped

    def stopped(self) -> list[str]:
        with self._lock:
            return [s.label if isinstance(s, Session) else s for s in self._stopped]

    def let_go_on(self, labels: list[str]) -> None:
        with self._lock:
            for s in [s for s in self._stopped if (s.label if isinstance(s, Session) else s) in labels]:
                self._stopped.remove(s)
                self._noes.pop(s, None)

    def check_stopped(self, request: Request | None, client: str) -> None:
        """Raise Paused if the one who makes this request is stopped. One without a session, or with a new one, may be
        any agent of its client."""
        with self._lock:
            known = request.session if request and not request.new else None
            for s in self._stopped:
                if s == (known or client) or known is None and isinstance(s, Session) and s.client == client:
                    raise Paused(STOPPED.format(s.label if isinstance(s, Session) else s))

    # -- holder operations ---------------------------------------------------------------------

    def request(self, client, key: str | None, *, start: bool = False, pin_queue: bool = True) -> Request:
        """Resolve the secret only against live owners. Nothing in status or the action log is a key."""
        with self._lock:
            self._expire()
            if key is None:
                if not start:
                    return Request(self._panics, None)
                number = self._numbers.get(client.name, 0) + 1
                self._numbers[client.name] = number
                agent = Session(client.name, f"{client.name} {number}", client.token_sha256)
                return Request(self._panics, agent, new=True)
            for s in [a.session for a in self._leases.values()] + list(self._queue):
                if isinstance(s, Session) and s.credential == client.token_sha256 and s.client == client.name \
                        and key.isascii() and secrets.compare_digest(s.key, key):
                    a = self.of(s)
                    req = Request(self._panics, s, a.id if a else None)
                    if req.lease_id is None:
                        s.returned = True
                        if pin_queue:
                            s.pending.add(req)
                    return req
            raise LeaseInvalid("unknown or expired session. Use the session returned by take_scope or start a new one")

    def finish(self, request: Request) -> None:
        """Stop protecting a queued call once it leaves the desktop lock, even on error."""
        with self._lock:
            if request.session:
                request.session.pending.discard(request)

    def validate(self, request: Request, *, waiting: bool = False) -> None:
        with self._lock:
            self._expire()
            if request.panic != self._panics:
                raise LeaseRevoked("panic paused agents and cancelled this request. Start again after resume")
            if request.new or request.session is None:
                return
            self._check_ended(request.lease_id)
            # Only natural expiry of this exact generation leaves an existing wait alive.
            if waiting and request.session.expired_as == (request.lease_id or "queued"):
                return
            if request.session in self._queue if request.lease_id is None else request.lease_id in self._leases:
                return
            raise LeaseInvalid("session or scope changed. Call take_scope again and look afresh")

    @contextmanager
    def question(self, agent: str | Session):
        """Stop the clock of this agent's lease while the person is asked something for it, which may have to wait for
        another agent's question. Panic can still revoke it."""
        with self._lock:
            held = self.of(agent)
            if held:
                held.asking += 1
                if held.asking_since is None:
                    held.asking_since = self._clock()
        try:
            yield
        finally:
            with self._lock:
                if held:
                    held.asking -= 1
                    if not held.asking:
                        held.acted_at = self._clock()
                        held.expires_at += held.acted_at - held.asking_since
                        held.asking_since = None

    def touch(self, lease_id: str, busy: bool | None = None) -> None:
        """This agent does something now, or waits for the person. busy: whether it is in a step from now on."""
        with self._lock:
            if a := self._leases.get(lease_id):
                a.acted_at, a.busy = self._clock(), a.busy if busy is None else busy

    def _bars(self, a: Lease, scope, watch: bool) -> bool:
        """Whether this lease keeps another agent from that scope. One that only watches a window bars none that acts
        there, nor the other way round. Nor does one that has been idle, if the two may share the window."""
        if not self._clash(a.scope, scope):
            return False
        if not self._shares(a.scope, scope):
            return True
        return not (watch or a.watches or self._is_idle(a))

    def who_waits(self, lease_id: str) -> list[str]:
        """Those that wait for the turn in the window of this lease."""
        with self._lock:
            a = self.get(lease_id)
            queued = [(who, *self._wants.get(who, (None, True))) for who in self._queue]
            return [who.label if isinstance(who, Session) else who for who, scope, watch in queued
                    if a and not watch and who != a.owner and self._clash(a.scope, scope)]

    def _is_idle(self, a: Lease) -> bool:
        return not a.busy and a.asking_since is None and self._clock() - a.acted_at >= IDLE_S

    def check_turn(self, client: str, request: Request | None, scope=None, watch: bool = False) -> None:
        """Queue before asking for approval, and check again when granting the lease. watch: only to look at it."""
        with self._lock:
            self._expire()
            self._check_paused(human_ok=True)
            if request is not None:
                self.validate(request)
                if not request.session or request.session.client != client:
                    raise LeaseInvalid("take_scope needs a session for this client")
            owner = request.session if request else client
            self.check_stopped(request, client)
            others = [a for a in self._leases.values() if a.owner != owner]
            working = [a for a in others if not a.held]  # one on hold keeps its place, but nobody from a window
            in_the_way = next((a for a in working if self._bars(a, scope, watch)), None)
            free = self._places() - len(others)
            if in_the_way or free <= 0:
                a = in_the_way or others[0]
                hint = (". Another session of this client holds it. If it is yours, use its session key"
                        if a.client == client else "")
                if in_the_way and self._shares(a.scope, scope):
                    hint += ". With watch=true you can look at it meanwhile"
                raise LeaseBusy(f"lease held by {a.label}{hint}" if in_the_way else
                                f"as many agents work already as the person allows at once ({len(others)}){hint}",
                                holder=a.label, position=self._position(owner, scope, watch))
            own = self.of(owner)
            if own is not None and (watch or not own.watches) and self._clash(own.scope, scope):
                return  # it keeps its window
            holders = {a.owner for a in others}
            for head in self._queue:
                if head == owner:
                    break
                # A retry without a key must not wait forever behind its own abandoned
                # attempts. Never skip another client or a session that used its key.
                if (isinstance(owner, Session) and isinstance(head, Session)
                        and head.client == client and not head.returned and head not in holders):
                    continue
                # One that has a place needn't wait for one that can't have any now. The turn would stay with nobody.
                if own is not None and head not in holders and self._places() <= len(self._leases):
                    continue
                wants, watches = self._wants.get(head, (None, False))
                # A place is kept for one who can take it and has none yet. One that has a place keeps it.
                free -= own is None and head not in holders and not any(self._bars(a, wants, watches) for a in working)
                if free <= 0 or self._clash(wants, scope) and not (
                        (watch or watches) and self._shares(wants, scope)):
                    raise LeaseBusy("another session is first in the queue",
                                    holder=head.label if isinstance(head, Session) else head,
                                    position=self._position(owner, scope, watch))

    def acquire(self, client: str, scope, ttl_s: float = DEFAULT_TTL_S, *,
                request: Request | None = None, renew: bool = False, watch: bool = False) -> Lease:
        ttl_s = max(1.0, min(float(ttl_s), MAX_TTL_S))
        with self._lock:
            self.check_turn(client, request, scope, watch)
            session = request.session if request else None
            self.leave_queue(session or client)
            now = self._clock()
            a = self.of(session or client)
            for b in [b for b in self._leases.values() if not watch and b is not a and not b.held and not b.watches
                      and self._clash(b.scope, scope)]:  # it has been idle, or check_turn() would have refused
                self._next(b, PASSED, watches=True, expires_at=now + b.ttl_s)
            if a and not a.held and a.watches == watch and (not request or renew):
                a.scope, a.ttl_s, a.expires_at = scope, ttl_s, now + ttl_s
                return a
            taken = {x.place for x in self._leases.values() if x is not a}
            place = a.place if a else next(n for n in range(len(taken) + 1) if n not in taken)
            if a:
                hands_over = watch and not a.watches and self._clash(a.scope, scope)
                self._end(a, PASSED if hands_over else "scope changed")
            new = Lease(secrets.token_urlsafe(12), client, scope, ttl_s, now + ttl_s, now, session=session, place=place,
                        watches=watch, acted_at=now)
            self._leases[new.id] = new
            return new

    def _next(self, a: Lease, reason: str, **changes) -> Lease:
        """End a lease, and with it all that it allowed or was asked, and give the agent another for the same window. It
        has seen nothing of that yet."""
        self._end(a, reason)
        now = self._clock()
        new = Lease(secrets.token_urlsafe(12), a.client, a.scope, a.ttl_s, **{
            "expires_at": a.expires_at, "acquired_at": now, "acted_at": now, "session": a.session, "place": a.place,
            "watches": a.watches, "meta": {**{k: a.meta[k] for k in KEPT if k in a.meta}, "unseen": True}, **changes})
        self._leases[new.id] = new
        return new

    def _position(self, client: str | Session, scope=None, watch: bool = False) -> int:
        if client not in self._queue:
            self._queue.append(client)
        self._wants[client] = scope, watch
        self._queue_seen[client] = self._clock()
        return list(self._queue).index(client) + 1

    def check(self, lease_id: str, client: str, human_ok: bool = False) -> Lease:
        """The lease must be in force, held by this client and not paused. human_ok lets
        HUMAN_PAUSE through, for work that does not touch the person's input."""
        with self._lock:
            self._expire()
            self._check_ended(lease_id)
            if lease_id in self._revoked:
                reason = self._revoked[lease_id]
                if reason == "expired":
                    raise LeaseInvalid("lease expired; acquire a new one")
                if reason == "released":
                    raise LeaseInvalid("lease was released")
                raise LeaseRevoked(f"lease revoked: {reason}")
            a = self._leases.get(lease_id)
            if a is None or a.client != client:
                raise LeaseInvalid("not a lease of this client")
            self._check_paused(human_ok)
            self.check_stopped(Request(0, a.session), client)
            if a.held:
                raise TakenOver
            return a

    def hold(self, lease_id: str) -> Lease | None:
        """The person takes the window: this lease ends, and with it all that it allowed or was asked. The agent
        keeps its place in a new one, which is good for nothing until go_on()."""
        with self._lock:
            a = self.get(lease_id)
            if a is None or a.held:
                return None
            return self._next(a, TAKEN, held=True, expires_at=self._clock() + HELD_S)

    def _check_ended(self, lease_id: str | None) -> None:
        """Raises if the person has ended this lease by taking its window over, or the turn has passed to another."""
        match self._revoked.get(lease_id):
            case str(reason) if reason == TAKEN:
                raise TakenOver
            case str(reason) if reason == PASSED:
                raise NotYourTurn

    def is_taken(self, lease_id: str) -> bool:
        return self._revoked.get(lease_id) == TAKEN

    def go_on(self, lease_id: str) -> None:
        """The person hands the window back. The agent has a while to notice. If another one works on the whole screen
        by now, this one has to ask for its window again."""
        with self._lock:
            a = self.get(lease_id)
            if a is None or not a.held:
                return
            if any(self._bars(b, a.scope, a.watches) for b in self._leases.values() if b is not a and not b.held):
                self._end(a, "another agent works there now; call take_scope again")
            else:
                a.held, a.acted_at = False, self._clock()
                a.expires_at = a.acted_at + max(a.ttl_s, NOTICE_S)

    def _check_paused(self, human_ok: bool) -> None:
        if (reason := self.paused_reason(human_ok)) is not None:
            raise Paused(f"driving is paused: {reason}")

    def heartbeat_unchecked(self, lease_id: str, client: str) -> None:
        """Keep a lease alive while it waits out a pause (check() would refuse during the pause)."""
        with self._lock:
            a = self._leases.get(lease_id)
            if a and a.client == client:
                a.expires_at = max(a.expires_at, self._clock() + 5.0)

    def pauses(self, for_person: bool = False) -> dict[str, str]:
        """Every pause in force, kind -> reason, strongest first. for_person: the reasons say what to do about a
        panic key that doesn't work, which is not for agents."""
        with self._lock:
            now = dict(self._pauses)
            if reason := self._no_panic_key(for_person):
                now["watchdog"] = reason
            return {k: now[k] for k in PAUSE_KINDS if k in now}

    def paused_reason(self, human_ok: bool = False, for_person: bool = False) -> str | None:
        """The strongest pause in force; human_ok leaves out the one for the person using the PC. for_person:
        as in pauses()."""
        return next((r for k, r in self.pauses(for_person).items() if not (human_ok and k == "human")), None)

    def human_paused(self) -> bool:
        """Whether the person is using the PC, whatever else holds agents."""
        return "human" in self.pauses()

    def heartbeat(self, lease_id: str, client: str) -> Lease:
        with self._lock:
            a = self.check(lease_id, client, human_ok=True)
            a.expires_at = self._clock() + a.ttl_s
            return a

    def release(self, lease_id: str, client: str) -> None:
        with self._lock:
            a = self._leases.get(lease_id)
            if a and a.client == client:
                self.leave_queue(a.owner)  # it may have been waiting for another window
                self._end(a, "released")

    def count_action(self, lease: Lease) -> None:
        with self._lock:
            lease.actions += 1

    def leave_queue(self, client: str | Session) -> None:
        with self._lock:
            if client in self._queue:
                self._queue.remove(client)
                self._queue_seen.pop(client, None)
                self._wants.pop(client, None)

    # -- watchdog / operator -------------------------------------------------------------------

    def need_watchdog(self) -> None:
        """From now on agents may act only while a watchdog says that its panic key works."""
        self._needs_watchdog = True

    def beat(self, hotkey: str, held: bool = True, age_s: float = 0.0) -> str | None:
        """A watchdog's sign of life: whether it holds the panic key, and how long ago the thread that waits for
        the key last ran. One working watchdog is enough: a second one can't have the key the first one holds.
        Returns why agents were stopped until now, if this lets them go on."""
        with self._lock:
            before, now = self._no_panic_key(for_person=True), self._clock()
            if held:
                self._well_at = max(self._well_at, now - max(age_s, 0.0))
            else:
                self._taken_at = now
            if held or self._no_panic_key() is not None:  # one that is taken doesn't replace one that works
                self.hotkey = hotkey
            return before if self._no_panic_key() is None else None

    def panic_key(self) -> tuple[str, str | None]:
        """The panic key as the watchdog named it last, and why it doesn't work now, or None. For the person."""
        with self._lock:
            return self.hotkey, self._no_panic_key(for_person=True)

    def _no_panic_key(self, for_person: bool = False) -> str | None:
        """Why the person has no panic key now, or None."""
        now = self._clock()
        if not self._needs_watchdog or now - self._well_at < BEAT_S:
            return None
        if now - self._taken_at < BEAT_S:
            return KEY_TAKEN.format(self.hotkey) + (FREE_KEY if for_person else FOR_AGENTS)
        return NO_WATCHDOG + (START_WATCHDOG if for_person else FOR_AGENTS)

    def panic(self, reason: str) -> list[Lease]:
        """End all leases and pause in one step, so that no other client gets one in between. Returns those that
        ended."""
        with self._lock:
            self._panics += 1
            self._queue.clear()
            self._queue_seen.clear()
            self._wants.clear()
            self._pauses["panic"] = f"{reason}{PANIC_SUFFIX}"
            return self.revoke(reason)

    def panicked(self) -> tuple[int, str] | None:
        """The number and the reason of the panic in force."""
        with self._lock:
            return (self._panics, self._pauses["panic"]) if "panic" in self._pauses else None

    def lift_panic(self, number: int) -> bool:
        """Lift the panic with this number. A later one stays, even with the same words."""
        with self._lock:
            return number == self._panics and self.unpause("panic")

    def revoke(self, reason: str) -> list[Lease]:
        """End all leases now. Returns them."""
        with self._lock:
            ended = list(self._leases.values())
            for a in ended:
                self._end(a, reason)
            return ended

    def pause(self, reason: str, kind: str | None = None) -> None:
        with self._lock:
            self._pauses[kind or ("human" if reason == HUMAN_PAUSE else "operator")] = reason

    def unpause(self, kind: str) -> bool:
        """Lift the pause of this kind. False when there was none."""
        with self._lock:
            return self._pauses.pop(kind, None) is not None

    def resume(self, only_if: str | None = None) -> bool:
        """Lift the operator's pause and the person's, or with only_if just the one with exactly that
        reason. False when there was none. A panic or a settings question stays, whatever text comes here:
        the reasons are there to read in status()."""
        with self._lock:
            return any([self.unpause(k) for k in ("operator", "human")
                        if only_if is None or self._pauses.get(k) == only_if])
