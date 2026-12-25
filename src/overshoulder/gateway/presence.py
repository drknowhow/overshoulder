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
        self._used: dict[int, int] = {}
        self._in, self._since = 0, 0.0  # the window of it that they are in, and when they last did something there
        self.count = self._looked = 0  # what they have done in the scope, and how much of it the agent has seen

    def did(self, hwnd: int) -> None:
        """They have clicked in this window, turned the wheel over it or pressed a key in it."""
        mine = self._scope.owns_window(hwnd)
        with self._lock:
            self._in = hwnd if mine else 0
            if mine:
                self.count += 1
                self._used[hwnd], self._since = self.count, self._clock()

    def looked(self, count: int) -> None:
        """The agent has looked at the scope. count: what self.count was before that."""
        with self._lock:
            self._looked = max(self._looked, count)

    def here(self, windows: Iterable[int] = ()) -> bool:
        """Whether they are in the scope's window, or in one of these of a screen scope."""
        if not self._in:
            return False
        front, idle_s = self._persons_window(), self._idle_s()
        there = self._scope.owns_window(front) if self._one and front else front == self._in
        with self._lock:
            if self._in and (idle_s >= LEFT_S or not there and self._clock() - self._since > SWITCH_S):
                self._in = 0
            return bool(self._in) and (self._one or self._in in windows)

    def unseen(self, windows: Iterable[int] = ()) -> bool:
        """Whether they did something in it since the agent last looked."""
        with self._lock:
            return any(n > self._looked for hwnd, n in self._used.items() if self._one or hwnd in windows)
