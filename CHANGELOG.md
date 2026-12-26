# Changelog

To update, run `pip install -U overshoulder` with the `pip` you installed it with. Then restart the gateway and the
watchdog together, for example with `overshoulder autostart install`.

## 0.2.3 (2026-12-26)

- An agent's window can be covered or minimized while it works, also where it draws with its pen. A minimized window
  opens for the agent only, out of your sight, and is minimized again when the agent is done. Open it yourself and it
  shows at once. Your clicks and keys go to your own window all the while. WPF apps don't let their window be hidden
  like this: they can be covered, but not minimized.
- Text for a page in Edge or Chrome could fail when other windows covered the browser wholly, and the browser came in
  front for an instant each time. Now it takes the text and stays behind.

## 0.2.2 (2026-12-26)

- An agent draws and taps with a pen of its own in apps such as the new Paint, whose canvas takes no mouse messages.
  Before, that needed your mouse. Your pointer stays where it is and your window stays in front. The app's window must
  not be covered where the agent draws. While it does, Windows may hide your pointer until you move the mouse.
- An update could leave Overshoulder off: the new gateway found its port still taken by the one that was ending, and
  gave up. It now tries for 15 seconds.
- `overshoulder autostart install` waits until the new gateway answers, and says so. If it doesn't, or a login task
  can't be registered, the command ends with exit code 1.

## 0.2.1 (2026-12-25)

The project's pages only; the program is the same as 0.2.0. A new demo, an overview of 0.2 at the top of the README,
this changelog, and links on PyPI.

## 0.2.0 (2026-12-25)

**Beside you**

- Your mouse and keyboard are the last resort. A step that can be done without them is done without them, and an agent
  may ask for them only after that step changed nothing.
- Step into an agent's window at any time. A click, a key or the mouse wheel there stops the agent. It goes on when you
  leave the window or have been still for 30 seconds, and has to look at the window again first.
- If the gateway ends while an agent has your mouse or keyboard, the watchdog brings your window and your pointer back.
- Two No's in a row stop an agent until you let it go on. What can't be undone, such as Send, Delete or Pay, is asked on
  the PC only, unless you turn it on for the phone.

**Several agents**

- Up to four agents work side by side, each in a window of its own. A setting lowers the number.
- Agents can share a window. One acts, the others watch, and the turn can pass between them.
- Each agent has a colour and a badge on its window. *Take over* gives you the window, and *Hand back* returns it.
- Agents can work out of your sight, on a Windows desktop that you add and name "Agents". Browsers can't work there.

**On your screen**

- `mark` shows you a box, an arrow, a note, a number or a spotlight in the agent's window. You are asked before an
  agent's first one. Clicks go through marks, and screenshots don't show them.
- The result of `act` says what changed in the window. `watch` waits for the next change, and `steps` does up to ten
  checked actions in a row.

## 0.1.1 (2026-12-25)

Safety fixes for 0.1.0. A panic holds until you resume, nothing is sent to an app twice, and the keys you type stay out of
the agent's app and the agent's out of yours.

## 0.1.0 (2026-11-07)

The first release.
