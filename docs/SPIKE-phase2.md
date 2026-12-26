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
| VS Code | type text | UIA `SetFocus` on the editor element, then `WM_CHAR` to the render widget | only while VS Code had never been active; since 0.2 always, see Corrections |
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
   are made the active window of their own app first (since 0.2, see Corrections).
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

**An app behind the person's window can have a focus of its own (0.2, 2026-12-25).** The correction about VS Code above
drew the wrong conclusion. Browsers and WPF drop posted letters because no window of theirs is active, and
that is a matter of the app's own input queue, not of the foreground. After `AttachThreadInput` to the app's
thread, `SetActiveWindow` on its window makes it active there, while the person's window stays in front and
keeps their keys. The state outlasts the detaching. It ends when another window of that queue is made active,
for which the driver uses a hidden one that it destroys right after. A line break has to go as the Enter key, and letters
are lost while the thread's key state says that Ctrl is down, so the driver takes the person's keys out of it.

What brought apps in front was mostly UI Automation itself: its client gives a control the focus before Invoke, SetValue or
Select. The Windows 8 client (`CUIAutomation8`, `IUIAutomation2`) can be told not to (`AutoSetFocus`). For the focus
alone, `Select` with `SELFLAG_TAKEFOCUS` of the LegacyIAccessible pattern moves it without that, in WPF only once the
window is active.

Measured on GitHub's Windows runner through the tool itself, with `method="background"`: 17 steps each in Edge, Chrome and
a WebView2 window, seven each in VS Code and a WPF window. They were text in fields, several lines, shortcuts, a list that
closes when its page isn't active, clicks by ref and at a point, and four with the window fully covered. A simulated person
typed 152 letters in each step, or held Ctrl or Shift. Every letter of both arrived, and a loop that asked for the
foreground window all the time saw only the person's. With nobody at the PC, Windows does let the app come in
front as it is made active; the guard puts the person's window back, and the driver makes the app active again right before
the keys go out. Windows Settings (XAML) took no posted letters even in front; Invoke, Select and SetValue work there and
no longer bring it in front. `tests/test_desktop_focus.py` repeats this for a page in Edge and a WPF window on every change.

**A window need not be in view for the pen, nor at all (0.2.3, 2026-12-26).** A pen lands on whatever is on top at a point,
so in 0.2.2 a covered canvas was refused. The window can be on top without showing. Measured on GitHub's Windows runner
(build 26100) with Paint 11.2609 wholly under a window in which a simulated person typed or clicked:

- Layered with an alpha of 1 the window takes the pen, and changes the screen by 1 of 255 at most. With 0 it doesn't.
- Windows looks up what is under a pen a frame or more after the windows changed. Pressed 0.02 s after it was lifted, one
  stroke of three arrived; from 0.05 s or two frames on all did, 60 of 60. The driver waits for 0.1 s and three frames.
  Right after the press the window can go back behind; the rest of the stroke still arrives.
- The person's click in that moment goes to the lifted window. Making it let clicks through from a mouse hook came too
  late each time, as Windows has picked the window before a hook sees the click. So the hook takes the click out, and it
  is sent again when their own window is back on top: 24 strokes during 242 clicks, all of both arrived, none in Paint.
- `SetWindowPos` sometimes returned that it had put the window on top when it had not, three times in a row in a classic
  app, until it was asked with `SWP_NOOWNERZORDER`. The driver looks at the window afterwards, also on the way back.

A minimized window has no size and shows its controls to nobody. Restored with an alpha of 1, and transparent to the
mouse, Paint gave the same pictures and controls as in view, and pen, buttons and text worked. It came
in front on the way in some rounds, when a click or a pen in it had been the last input of all; after an input of our own
it never did. Its menus are windows of their own, which come out opaque, so they are made transparent as they show. In four
runs of a game with lines, ovals and text, two covered and two minimized, the screen changed by 1 of 255 at most, and in each
all 3,192 letters that the person typed meanwhile arrived.

Other apps, minimized: a page in Edge, Notepad, Windows Settings and a Windows Forms window opened out of sight and
showed their controls. (That was the driver alone. Agents may use Settings only if the person allows it.) The list of a
`<select>` in Edge stayed out of sight too. A WPF window doesn't: WPF takes the layered style off again.

Edge stops drawing a page when opaque windows cover all of it, and then UI Automation keeps the old text of its fields.
Restored at the bottom, under everything, it got the letters and they could not be read back, in 18 rounds of 18. On top,
in the same two styles, all 18 rounds went well. So that is where a minimized window opens.

The same happens to an Edge that is only covered, and one thing more: the window that the page is drawn in
(`Chrome_RenderWidgetHostHWND`) moves into a hidden window of the browser that is disabled, so keys for it seemed to go to
a window that takes none. With 0.2.2 text failed in 4 rounds of 9, on some machines in all three, and each text brought
Edge in front for about 10 ms. Lying on top unseen for as long as the agent works there, it took the text in 18 rounds of
18 and never came in front. Whether the windows over it leave a part free is looked at every 50 ms, which takes 0.6 ms
with 24 windows shown; then it goes back to its place under them.

That Edge stayed unseen through a change to another virtual desktop and back, and through Win+D pressed twice, 2 of 2
each. When the agent was done while the other desktop was in view, it was in its old place afterwards. When the window
over it was minimized it showed within 0.05 s, and when something brought it in front, within 0.1 s. A window that is
itself layered or has a shape of its own doesn't count as covering it, as things may show through.

What else was measured for this:

- When the person minimizes or closes the window that they work in, Windows brings the next one in front that is not
  minimized, 4 of 4 times the agent's unseen one. With `WS_EX_NOACTIVATE` it did so 0 of 4 times.
- `SetWindowLongPtr` and `SetWindowPos` wait for the thread of the window, 1.8 s for one that was busy for 2 s.
  `SetLayeredWindowAttributes` and `SetProp` return at once. With an alpha of 0 clicks go through the window, 2 of 2, and
  with 1 they don't. So when an app hangs in the middle of a press, its window lets the clicks through at once, and goes
  back to its place when the app answers.

**Not covered here, for later steps:** launching apps (UWP apps always come to the front at launch);
games and DirectX canvases (expected to need real input); Firefox; multi-monitor setups.
