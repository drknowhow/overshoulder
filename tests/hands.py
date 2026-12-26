"""The person's hands for tests on a real desktop: a process of its own that types and clicks. One JSON order a
line on stdin, "done" on stdout after each:

    {"type": "some text\\n", "gap": 0.015}     each key down and up, gap seconds from one to the next
    {"keys": ["alt", "tab"], "hold": 0.5}      down in order, held, up again
    {"click": [x, y]}      {"drag": [x0, y0, x1, y1]}      {"move": [x, y]}
    {"click": [x, y], "with": "ctrl"}          the key goes up as soon as the button does
"""

import ctypes
import json
import sys
import time

from overshoulder.driver import input as inp

ctypes.windll.shcore.SetProcessDpiAwareness(2)


def press(*events) -> None:
    """Straight to Windows, without the mark Overshoulder's own input carries."""
    ctypes.windll.user32.SendInput(len(events), (inp.INPUT * len(events))(*events), ctypes.sizeof(inp.INPUT))


def key(ch: str) -> int:
    return {"\n": 0x0D, " ": 0x20}.get(ch) or inp.vk_for(ch)


for line in sys.stdin:
    order = json.loads(line)
    if "type" in order:
        due = time.perf_counter()
        for ch in order["type"]:
            press(inp._key(key(ch)), inp._key(key(ch), flags=inp.KEYEVENTF_KEYUP))
            due += order["gap"]
            time.sleep(max(0.0, due - time.perf_counter()))
    elif "keys" in order:
        events = inp.hotkey_inputs("+".join(order["keys"]))
        half = len(events) // 2
        press(*events[:half])
        time.sleep(order["hold"])
        press(*events[half:])
    elif "move" in order:
        press(inp.click_inputs(*order["move"])[0])
    else:
        x0, y0, *to = order.get("click") or order["drag"]
        down, held = inp.click_inputs(x0, y0), inp.hotkey_inputs(order["with"]) if "with" in order else []
        press(*held[:1], *down[:2])
        for x, y in inp.drag_path(x0, y0, *to) if to else ():
            time.sleep(0.02)
            press(inp.click_inputs(x, y)[0])
        time.sleep(0.05)
        press(inp.click_inputs(*(to or (x0, y0)))[2], *held[1:])
    print("done", flush=True)
