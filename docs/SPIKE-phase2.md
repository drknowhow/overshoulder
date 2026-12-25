# Phase 2 spike: acting on a background window without the person's mouse or keyboard

Run 2026-10-21 on Windows 11, one 1920x1080 monitor at 125%. Scripts: `spike/phase2_background.py`
(matrix), `spike/phase2_probe.py`, `spike/phase2_calc.py`, `spike/phase2_calc_fg.py`,
`spike/phase2_chromium_click.py`. Raw results: `docs/evidence/phase2-spike/`.

## How it was measured

A sentinel window owned by the spike held the foreground; each target app was launched behind it,
and the sentinel was given the foreground again before every measurement. A test counts as
**background** only if all of these held:

- the action had its effect, checked by UI Automation read-back, the file on disk, or (for
  Character Map's grid) a PrintWindow pixel diff, all of which work on covered windows;
- a low-level hook counted **zero injected input events** during the action;
- the **foreground window did not change**;
- the **real cursor did not move**.

No physical input was recorded during the runs, so a person at the desk did not affect the results.

## Results

| App (kind) | Action | Method | Background? |
|---|---|---|---|
| Notepad (Win32 + XAML) | type text | `WM_CHAR` posted to the editor (`RichEditD2DPT`) | yes |
| Notepad | type text | `EM_REPLACESEL` sent to the editor | yes |
| Notepad | place caret | posted `WM_LBUTTONDOWN/UP` to the editor, then `WM_CHAR` | yes |
| Notepad | Ctrl+S | posted Ctrl/S key messages | no (types an "s"; apps read Ctrl from thread key state) |
| Notepad | Ctrl+S | posted `S` with Ctrl set in the target thread's key state (`AttachThreadInput` + `SetKeyboardState`) | **yes**, file saved |
| Notepad | File > Save | UIA menu expand + invoke | no (the XAML flyout never opened in the background) |
| Notepad | read text | UIA TextPattern | yes (a full 52-node tree is available in the background) |
| Calculator (UWP/XAML) | press buttons | UIA Invoke | effect yes, but **it takes the foreground** |
| Calculator | type digits/operators | `WM_CHAR` posted to `Windows.UI.Core.CoreWindow` | yes |
| Calculator | press a button | posted click to CoreWindow | no |
| Calculator | launch | `SW_SHOWNOACTIVATE` | no; UWP apps take the foreground when they start |
| Character Map (Win32) | set text | UIA ValuePattern, `WM_SETTEXT` | yes |
| Character Map | type text | `WM_CHAR` posted to the edit | yes |
| Character Map | press Select | UIA Invoke, `BM_CLICK` | yes |
| Character Map | click a grid cell | posted click to `CharGridWClass` | yes |
| VS Code (Electron/Chromium) | type text | `WM_CHAR` posted to the render widget | no on its own |
| VS Code | type text | UIA `SetFocus` on the editor element, then `WM_CHAR` to the render widget | only while VS Code had never been active; see Corrections |
| VS Code | set editor text | UIA ValuePattern | no |
| VS Code | click activity-bar tab | posted click to the window | yes on the **second** click; the first after inactivity was swallowed |
| VS Code | select activity-bar tab | UIA SelectionItem | yes |

Window capture by PrintWindow works for covered windows (phase 1 finding, re-confirmed).

## What this means

Most actions an agent needs can run without the person's mouse or keyboard, but which method works
depends on the kind of app, and one method (UIA Invoke on XAML apps) works but takes the foreground.
So the driver needs a ladder per action, checked live rather than chosen from a list of apps:

1. **Read / observe:** UI Automation (TextPattern for documents). Already background-safe.
2. **Set a field's whole value:** UIA ValuePattern, then `WM_SETTEXT` for Win32 edits.
3. **Type at the caret:** `WM_CHAR` posted to the target thread's focus window; `EM_REPLACESEL`
   for edit controls. Verify by read-back; real input only if both fail. Chromium/Electron windows
   that are not in front skip straight to real input (see Corrections).
4. **Press a control:** UIA Invoke / Toggle / SelectionItem, or `BM_CLICK` for Win32 buttons.
5. **Click a point:** posted mouse messages to the deepest child window under the point (Win32 and
   Chromium; verify; since 0.1.1 never a second time, see Corrections). Not for UWP
   CoreWindows, so those fall through to the next rung.
6. **Hotkeys:** post the key with the modifiers set in the target thread's key state. Ordinary
   posted modifier messages do not work.
7. **Real input** (SendInput) is last, and only when the person's input mode allows it.

**Focus guard:** after every background attempt, if the target took the foreground (Calculator's
Invoke does), put the previous foreground window straight back, without synthetic input, and report
it in the action's result. If the person typed or moved the mouse meanwhile, leave the foreground
where it is. (Since 0.1.1 it goes back while they type too, see Corrections.)

## Corrections from building the ladder (2026-10-21)

**VS Code typing.** The spike's VS Code had just been launched and had never been the active
window. The step 2 tests launch it, let it lose the foreground to the sentinel, and then type. In
that state posted characters did not arrive at all, and re-focusing with posted or sent messages
(`WM_SETFOCUS`, `WM_ACTIVATE`) did not change that (`spike/phase2_vscode_refocus.py`). Bringing the
window to the front while typing made the text show up in the editor's UIA value, but it was still
never committed to the document: the title got no unsaved marker and autosave wrote nothing. UIA
`SetFocus` on the editor can also bring VS Code to the front. Since read-back alone cannot confirm
typing into Chromium, the driver does not post typing to a Chromium window that is not in front:
`method="background"` refuses with `needs_real_input`, and `"auto"` types with real input. Posted
clicks and UIA patterns still work on VS Code in the background.

**Notepad's focus window.** When Windows 11 Notepad is in the background, `GetGUIThreadInfo`
reports its top-level window as the focus window, and characters posted there go nowhere. The
driver posts to the window's only visible edit control (`RichEditD2DPT`) instead. When typing
cannot be read back, the result says so rather than reporting a confirmed success.

**Notepad can reorder posted characters.** In a fresh Windows 11 Notepad window opened right after
another one closed, `print('hi') {x} + ~` posted as `WM_CHAR` read back as `print('hi') x{} + ~`
(about one run in two in that sequence). The ladder now gives edit controls the whole text in one
`EM_REPLACESEL`, which cannot reorder, and posts characters only for text with line breaks (so Enter
keeps its meaning) or for windows that are not edit controls. Text that reads back changed but wrong
is reported as `typing_mismatch` instead of as a success.

**UI Automation on Win32 controls can take the foreground.** In the end-to-end run
(`docs/evidence/phase2-e2e-never`), ValuePattern and Invoke on Character Map each brought it forward
for about 0.1 s before the guard put the person's window back. Native Win32 controls now get
`WM_SETTEXT` and `BM_CLICK` first, which never moved the foreground in any run.

**Focus steals vary between runs.** In one run of the Character Map test a UIA call brought
Character Map to the front; in the other runs it did not. The foreground-lock timeout (after the
person has been idle that long, any app may take the foreground) does not explain it: on this PC
it is 2,147,483,647 ms, so it never expires. The cause was not isolated. The driver does not refuse
a UIA call because it once took the foreground; the guard restores the person's window and the
result reports `focus.stolen`.

**One press, never two (0.1.1, 2026-12-24).** A classic button that takes over three seconds, or that opens
a dialog, does not answer `BM_CLICK` in time. The ladder took that for "not a Win32 button" and pressed it
again with UI Automation. The click is now sent without waiting for its end (`SendNotifyMessage`), and an
empty message sent after it shows when the app has taken it: a quick button, one that opens a dialog and one
that closes its window all answered within 0.06 s. The second click for Chromium is gone too. In the action
logs four clicks were sent twice for it, and nothing shows that any of them needed it; the driver now
watches the page for 1.5 s instead of 0.25 s. An app that does not answer for 10 s is not sent anything more.

**The person's window comes back while they type (0.1.1, 2026-12-24).** The guard left the app in front when
the person had touched anything, so their next keys went into it. It also looked only once, right after the
action, and an app that came later stayed. Its way of giving the foreground back was to join the input of the
window in front, which waits for that app: 2.5 s with a busy one, and the keys pressed meanwhile were lost.
Measured on GitHub's Windows runner (build 26100) with 100 keys 10 ms apart, from a process that had sent no
input of its own: a plain `SetForegroundWindow` is refused, and so is `SwitchToThisWindow`; pressing a key that
no keyboard has, registered as our own hotkey, gives the right to it in 2 to 5 ms, busy app or not. The guard
now does that at once and again in a keyboard hook, before the next key is delivered, for the action and two
seconds after it. `tests/test_desktop_focus.py` types through all of this on every change.

Two things went wrong on the way there. Windows shows the guard's own key to every hook first, ours too, so a
hook that waits for the guard has to go on answering (`person.wait_answering`); when it did not, both waited
0.1 s and the person's key went to the app. And an app that shows a new window in front shares the input of the
person's app for the 12 to 17 ms that takes. A window put in front meanwhile can end up with none there, and all
further keys went nowhere, so it is now tried again. After that, 120 jumps while 15,600 keys were typed 15 ms
apart cost 3 keys, each pressed within a thousandth of a second of a jump. Such a key is on its way already,
and no hook can hold it. The other keys waited 68 ms at most.

**Not covered here, for later steps:** launching apps (UWP apps always come to the front at launch);
games and DirectX canvases (expected to need real input); browser pages in Chrome itself
(Chromium behaved the same in VS Code, but untested in Chrome); multi-monitor setups.
