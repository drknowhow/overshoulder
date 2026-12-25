"""The person in an agent's window: the agent stops while they are there, and looks at the window before it goes on.

They step into it with a click, a key or the wheel, not by moving the mouse, by looking at it or by answering a
question. They have left when they do something in another window, go to one, or have been still for LEFT_S. Whatever
they did there, the agent has not seen, so what it knows of the window no longer counts.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable

LEFT_S = 30.0  # someone still for this long is somewhere else, though the window is in front
SWITCH_S = 1.0  # a window they click on is in front this long after it at the latest


class Presence:
    """Where the person is in the scope of one lease, and the last thing they did in each of its windows, by number:
    two things may happen in one tick of the clock. In a window scope all windows count as one. A screen scope is asked
    about the windows that a step is for."""

    def __init__(self, scope, persons_window: Callable[[], int], idle_s: Callable[[], float],
                 clock: Callable[[], float] = time.monotonic):
        self._scope, self._persons_window, self._idle_s, self._clock = scope, persons_window, idle_s, clock
        self._one = getattr(scope, "binding", None) is not None
        self._lock = threading.Lock()
        self._used: dict[int, int] = {}  # what the agent has not seen yet
        self._in, self._since = 0, 0.0  # the window of it that they are in, and when they last did something there
        self._over = 0  # the window that was in front when they turned the wheel there, which brings nothing in front
        self.count = 0  # what they have done in the scope

    def did(self, hwnd: int, scrolled: bool = False) -> None:
        """They have clicked in this window, pressed a key in it or, if scrolled, turned the wheel over it."""
        mine, over = self._scope.owns_window(hwnd), self._persons_window() if scrolled else 0
        with self._lock:
            self._in, self._over = hwnd if mine else 0, over
            if mine:
                self.count += 1
                self._used[hwnd], self._since = self.count, self._clock()

    def looked(self, count: int, windows: Iterable[int] = ()) -> None:
        """The agent has looked at the scope, or at these windows of a screen scope only. count: what self.count was
        before that."""
        with self._lock:
            for hwnd in [h for h, n in self._used.items() if n <= count and (self._one or not windows or h in windows)]:
                del self._used[hwnd]

    def take_over(self, before: Presence, there: bool) -> None:
        """What they did in this scope while the lease before had it, if nobody has looked at that yet, and if there
        (that lease has just ended) also that they are still in it."""
        with before._lock:
            used = [h for h in before._used if self._scope.owns_window(h)]
            for hwnd in used:
                del before._used[hwnd]
            inside, since, over = before._in, before._since, before._over
        inside = inside if there and inside and self._scope.owns_window(inside) else 0
        with self._lock:
            for hwnd in used:
                self.count += 1
                self._used.setdefault(hwnd, self.count)
            if inside and since > self._since:
                self._in, self._since, self._over = inside, since, over

    def here(self, windows: Iterable[int] = ()) -> bool:
        """Whether they are in the scope's window, or in one of these of a screen scope."""
        if not self._in:
            return False
        front, idle_s = self._persons_window(), self._idle_s()
        there = self._scope.owns_window(front) if self._one and front else front == self._in
        there = there or bool(front) and front == self._over
        with self._lock:
            if self._in and (idle_s >= LEFT_S or not there and self._clock() - self._since > SWITCH_S):
                self._in = 0
            return bool(self._in) and (self._one or self._in in windows)

    def unseen(self, windows: Iterable[int] = ()) -> bool:
        """Whether they did something in it since the agent last looked."""
        with self._lock:
            return any(self._one or hwnd in windows for hwnd in self._used)
