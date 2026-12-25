"""The gateway's end of the process that draws marks (painter.py), with one in its place that only answers."""

import sys
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only driver")

from overshoulder import painter as pt  # noqa: E402

ANSWERS = """
import json, os, sys, time
def say(x):
    print(json.dumps(x), flush=True)
say({"pid": os.getpid()})
for line in sys.stdin:
    message = json.loads(line)
    shown = [x["hwnd"] for x in message["windows"]]
    if 13 in shown:
        say({"fault": "it can't draw 13"})
        os._exit(1)
    if 66 in shown:
        time.sleep(60)
    say({"n": message["n"], "seen": shown})
"""


@pytest.fixture
def painter():
    pids = []
    p = pt.Painter(pids.append, [sys.executable, "-c", ANSWERS])
    p.pids = pids
    yield p
    p.show([])
    if p._process:
        p._process.kill()


def window(hwnd):
    return [{"hwnd": hwnd, "size": [10, 10], "scale": 1.0, "parts": []}]


def until(what, timeout=8.0):
    end = time.time() + timeout
    while not what() and time.time() < end:
        time.sleep(0.02)
    assert what()


def test_it_starts_with_the_first_mark_and_tells_what_is_shown(painter):
    assert painter.wait(painter.show([]), 1) or painter._process is None
    assert painter.is_clear() and painter._process is None
    assert painter.wait(painter.show(window(7)), 8) and painter.can_see(7) and not painter.is_clear()
    assert len(painter.pids) == 1  # so that no agent touches its windows
    assert painter.wait(painter.show([]), 8) and painter.is_clear() and not painter.can_see(7)


def test_what_the_gateway_does_not_say_again_goes(painter, monkeypatch):
    monkeypatch.setattr(pt, "STALE_S", 0.6)
    painter.wait(painter.show(window(7)), 8)
    until(lambda: not painter.can_see(7))  # a gateway that hangs shows nothing
    painter.show(window(7))
    until(lambda: painter.can_see(7))


def test_one_that_ends_is_started_again(painter):
    painter.wait(painter.show(window(7)), 8)
    painter._process.kill()
    until(lambda: not painter.can_see(7))
    until(lambda: painter.show(window(7)) and painter.can_see(7))
    assert len(painter.pids) == 2


def test_a_fault_is_told_and_forgotten_once_it_draws_again(painter):
    painter.show(window(13))
    until(lambda: painter.fault == "it can't draw 13")
    until(lambda: painter.show(window(7)) and painter.can_see(7))
    assert painter.fault == ""


def test_one_that_hangs_is_ended(painter, monkeypatch):
    monkeypatch.setattr(pt, "HUNG_S", 0.5)
    painter.wait(painter.show(window(7)), 8)
    first = painter._process
    began = time.monotonic()
    painter.show(window(66))
    until(lambda: painter._asked)  # it has been told
    painter.show([])
    assert time.monotonic() - began < 0.4  # nobody waits for it: a panic must not
    until(lambda: painter.show([]) and first.poll() is not None)
    until(painter.is_clear)


def test_it_ends_when_there_is_nothing_to_show(painter, monkeypatch):
    monkeypatch.setattr(pt, "IDLE_S", 0.5)
    painter.wait(painter.show(window(7)), 8)
    process = painter._process
    painter.show([])
    until(lambda: process.poll() is not None and painter._thread is None)
    assert painter.is_clear() and painter.wait(painter.show(window(7)), 8) and painter.can_see(7)
