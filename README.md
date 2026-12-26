<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/drknowhow/overshoulder/main/docs/brand/header-dark.png">
    <img src="https://raw.githubusercontent.com/drknowhow/overshoulder/main/docs/brand/header-light.png" alt="Overshoulder" width="420">
  </picture>
</h1>

<p align="center"><b>Your agent works in its window. Your desk stays yours.</b></p>

<p align="center">
  <a href="https://pypi.org/project/overshoulder/"><img alt="Version on PyPI" src="https://img.shields.io/pypi/v/overshoulder?color=2563eb"></a>
  <img alt="Platform: Windows 10/11" src="https://img.shields.io/badge/platform-Windows%2010%2F11-2563eb">
  <img alt="Protocol: MCP" src="https://img.shields.io/badge/protocol-MCP-111827">
  <img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-22c55e">
</p>

Overshoulder is an MCP server that lets AI agents work in your Windows apps while you go on using the PC. An agent
takes one window (or a whole screen), sees its controls, and clicks and types inside it in the background. Your
cursor and your keyboard stay yours. Any agent that speaks MCP can use it: Claude Code, Codex, Gemini CLI, or a
plain script.

![A person types a letter while two agents fill in forms in their own windows; one agent marks three controls on the screen, and the person takes a window over and hands it back](https://raw.githubusercontent.com/drknowhow/overshoulder/main/docs/demo/side-by-side/demo.gif)

*Recorded in one take on a Windows desktop. The letter, the mouse and the agents' steps are scripted, and everything
the agents do goes through Overshoulder. The [video](https://github.com/drknowhow/overshoulder/blob/main/docs/demo/side-by-side/demo.mp4)
is sharper, and [docs/demo/side-by-side](https://github.com/drknowhow/overshoulder/tree/main/docs/demo/side-by-side)
tells how it was made.*

- **Beside you.** Agents work behind your window, also while theirs is covered or minimized. Your mouse and keyboard are
  the last resort, and you choose whether an agent may borrow them at all ([Working beside you](#working-beside-you)).
- **Several at once.** Up to four agents work side by side, each in a window of its own, or share one: one acts, the
  others watch.
- **Yours at a click.** Each agent's window has a badge. *Take over* stops the agent and gives you the window, and *Hand
  back* lets it go on. Ctrl+Alt+P stops all of them.
- **Marks on your screen.** An agent can point things out with boxes, arrows, numbers and notes, once you have said yes.
- **A live view.** After a step, an agent hears what changed in its window, and can wait for the next change.
- **Tutorials.** An agent can record its work as a video with numbered steps and captions ([Tutorials](#tutorials)).
- **What agents learn stays.** It goes into a profile of the app, for the next agent. People share profiles at
  [overshoulder.yepgent.com](https://overshoulder.yepgent.com) ([Sharing a profile](#sharing-a-profile)).

Windows 10 and 11 only. [What changed in each version](https://github.com/drknowhow/overshoulder/blob/main/CHANGELOG.md)
· [What it does not protect against](#what-this-does-not-protect-against) · [Limits](#limits)

## Install

Needs Windows, Python 3.11+ and `ffmpeg` on `PATH` (for recording).

```powershell
python -m venv $env:LOCALAPPDATA\Programs\Overshoulder
& $env:LOCALAPPDATA\Programs\Overshoulder\Scripts\pip install overshoulder
```

Put `%LOCALAPPDATA%\Programs\Overshoulder\Scripts` on your `PATH`, or call `overshoulder.exe` from there.
To work on Overshoulder itself, install it from a clone instead:

```powershell
git clone https://github.com/drknowhow/overshoulder
cd overshoulder
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
```

Run Overshoulder from a normal user session. It refuses to start elevated.

To update, run `pip install -U overshoulder` with the same `pip`, then `overshoulder autostart install` if both
programs start at login, or stop and start both if you run them in terminals. Until then the old version runs on.
Restart both: a new gateway keeps agents stopped until the watchdog is new too, but an old gateway lets them go on
beside a new watchdog, without the fixes. `overshoulder status` says when the gateway that runs is another version.

## Quick start

Start the gateway and the watchdog, each in its own terminal. Agents can act only while both run:

```powershell
overshoulder serve      # MCP at http://127.0.0.1:47621/mcp
overshoulder watchdog   # panic key, human-input pause, scope outline, agent pointer
```

To start both at every login instead (per-user scheduled tasks, not elevated, restarted if they
crash; logs in `%LOCALAPPDATA%\Overshoulder\logs`):

```powershell
overshoulder autostart install     # also: status, uninstall
```

Install again after an update: that restarts both, and they need to be the same version. If another
program already uses Ctrl+Alt+P, choose another panic key with `--hotkey ctrl+alt+o`.

Create a client for each agent. The token is printed once; only its hash is stored.

```powershell
overshoulder client add claude-code
```

A new client asks you before each window scope it takes and each screen scope. Add
`--window allow` to let it take window scopes without asking.

Register it with your agent, for example Claude Code:

```powershell
claude mcp add --transport http overshoulder http://127.0.0.1:47621/mcp --header "Authorization: Bearer <token>"
```

Then ask the agent something like "take the Notepad window as your scope and type a shopping list".

## What an agent can do

| Tool | Does |
|---|---|
| `windows` | List windows and show who holds each one in `in_use` |
| `take_scope` | Lease `window:<hwnd>`, `screen:<n>` or `screen:all` and return a private session key |
| `observe`, `find`, `read` | See the scope's controls (with refs like `e12`), filter them, read values; find painted buttons by their text or an icon by a description ([below](#apps-that-paint-their-own-buttons)) |
| `act` | `click`, `double_click`, `right_click`, `drag`, `invoke`, `toggle`, `select`, `set_value`, `type`, `hotkey`, `focus`, `activate`, each verified afterwards. The result says what changed in the window |
| `steps` | Up to ten actions in a row, each checked like `act`; the first surprise ends the row |
| `watch` | Wait for the next change in the window and hear only what changed |
| `screenshot` | Image of the scope |
| `mark` | Show you something on your live screen: a box, arrow, note, number or spotlight |
| `record_start`, `record_stop` | Record the scope and render a tutorial |
| `redact` | While recording, hide an element in every frame of the tutorial |
| `annotate`, `render` | Edit one of its recordings' annotation layer and render it again |
| `profile` | What earlier sessions learned about the scope's app; add a note for the next agent ([below](#app-profiles)) |
| `release_scope`, `status` | Give the window back; see who is working |

### Keep the session key

Call `take_scope(scope="window:123")` to start. Save the returned `session` even if you get
`lease_busy`. Your `label` identifies you in the queue and on busy windows. Up to four sessions work side by
side, each in a window of its own. If the window is taken or every place is, retry with that key within
30 seconds to keep your place in the queue. A second call without it starts a separate session, even from the same
client.

Pass the key as `session` to `observe`, `find`, `read`, `act`, `steps`, `watch`, `mark`, `screenshot`, `profile`,
`record_start`, `record_stop`, `redact` and `release_scope`. Reuse it after reconnecting. To change windows, call
`take_scope` with the key and get fresh refs. Any limits you added stay in force. Changing scope
stops a recording. You can still call `render(recording)` with the name from `record_start`. Release ends
the session or leaves the queue. After expiry, panic or a gateway restart, start again.

`windows`, `wait_for` and `status` accept the key but work without one. Without it you are an
observer. You can see which windows are busy, but waits cannot inspect another session's controls.
A wait continues as an observer when your lease or queue entry expires. Releasing the session,
changing scope or a panic stops it.
Keep the key private. Another caller with both the same client credential and the key could use it.
The person sees a label such as `editor 2` on questions and in the log.

### Acting on controls

Agents should prefer element refs and `invoke`/`set_value`. Coordinates work as well, for canvas
apps and other apps whose controls Windows can't see. `act` takes `method`. `auto` (the default) works
in the background and uses the person's mouse and keyboard only when nothing else reaches the app and
their settings allow it; `background` never uses them; `input` asks for them, and gets them only for a
step that the agent has done without them and looked at since. Any other step is done without them first.
Each result says which method ran and whether it was a background one.

Apps such as the new Paint (WinUI 3) take no mouse messages. There an agent clicks and drags with a pen of its own,
which draws while the person works on in another window. It isn't used while a monitor lies left of the main one or
above it.

The window may be covered or minimized all the while. A minimized one is open for the agent only: on top of everything,
too transparent to see, and the mouse goes through it. It is minimized again when the agent is done, and shows as soon
as the person opens it. A pen lands on what is on top, so a covered window comes on top for each press, just as
transparent, for about 0.2 seconds. A click that the person makes in that moment reaches their own window right after
it, and so do the keys that follow the click. Whatever the app does, none waits longer than a second. A part of the
window that did show is gone for that moment.

A browser stops drawing its page when other windows cover all of it. So while an agent works in Edge, in Chrome or in an
app built on them, a covered window lies on top unseen as well. It goes back to its place as soon as a part of it would
show there.

A drag goes from `ref` or `x`/`y` to `to_ref` or `to_x`/`to_y`. Both ends must be in scope, and a drop
onto something that discards or sends (a Recycle Bin, a "Delete" target) asks the person first.

### Apps that paint their own buttons

Some apps draw their controls as pixels (games, canvases, many older apps), so Windows tells an agent
nothing about them. Overshoulder then finds them by how the screen looks:

- `find(text="Save")` reads the scope with the OCR built into Windows and returns where those words
  are as text refs (`t1`, `t2`...). `observe(text=true)` lists all the text it reads. A find by name
  that matches no control looks for the name on screen the same way.
- `find(describe="the gear icon")` asks a vision model where that is and returns a vision ref (`v1`...).
  It is off until you choose a model in `overshoulder settings`: Qwen3-VL 8B in Ollama on this PC
  (about 13 GB of graphics memory while loaded, unloaded after 5 idle minutes), or an
  OpenAI-compatible cloud model, which means screenshots of the agent's window leave the PC.
- A vision ref is confirmed when the text inside its box, or the name Windows gives the control at its
  centre, matches the description. An action on an unconfirmed one asks you first, and the box on the
  desk shows you where the model looked. Your phone gets the words, and the picture only if you share
  screenshots.
- Text and vision refs take clicks and drags. Before each action the pixels under the ref are compared
  with what they were when it was found; if they changed, the ref is stale and has to be found again.
- A click by `x`/`y` is checked against the text on screen at that point, so `x`/`y` on a painted
  Delete asks you, as a click on a Delete button does.
- After an action on a text ref, a vision ref or a point, the result says how much changed around the
  target (`verify.area`). `expect={"text_appears": "Saved"}` checks with OCR that the words showed up
  where they were not before.

All of this reads only the agent's own scope. Reading text can be switched off in the settings, and
then nothing is read. A click by `x`/`y` on a Delete that the app only paints isn't asked about then.

## App profiles

The first time an agent works in an app, Overshoulder starts a profile of it, and every session after
that revises it. The next agent starts from what the earlier ones learned instead of from nothing.

- **What it learns from use:** the app's windows, the controls agents acted on (their kind and
  automation id; their names once two sessions have seen them), which methods worked for each kind of
  action there and which kept failing, the shortcut keys used, and where a vision model found a painted
  control, with a small hash of its pixels.
- **What agents add:** `profile(op="add")` keeps a quirk, a shortcut, a how-to (its steps as actions
  and control names) or a note from a guide with its link. `profile(op="learn")` looks the app over
  without acting and adds the controls and shortcut keys an agent would use.
- **How it is used:** `take_scope` returns a short brief of the profile, most used items first, and
  `profile()` returns all of it. Methods that kept failing in this app are tried last. A find by name or
  automation id goes straight to a control the profile knows. A description a vision model answered
  before is checked against the screen and reused without asking the model again: 0.3 s instead of
  38 s with the model loading cold, measured on a painted button with Qwen3-VL 8B.
- **What it never holds:** window titles, typed text, what a field showed, file names, or anything an
  agent saw in only one session. A control whose name is the person's content keeps only its kind.
  Notes that hold an email address, a path or a link are refused.
- **What it never does:** grant anything. A profile only changes the order of methods an action may
  already use, and every hint is checked against the screen. Text in a profile reaches agents marked as
  notes from other agents, never as instructions.

Profiles are `.osp` files, one line per item, in `%LOCALAPPDATA%\Overshoulder\profiles`, with their
last 20 revisions in `history\`. `overshoulder profile list` and `overshoulder profile show <app>`
print them; the settings page lists them and has a switch that turns learning and hints off.

### Sharing a profile

- **Export** from the settings page or with `overshoulder profile export <app> [file]`. The copy leaves
  out what only this PC needs: anything seen in one session, the revision history and the bookkeeping.
  An agent can ask to export with `profile(op="export")`; you approve it at the desk first.
- **Import** is yours to do: upload the file on the settings page, or run
  `overshoulder profile import <file>`. The file is checked first (its format, its size and the hash on
  its last line), and the page shows what it brings, including every note other agents wrote, before
  anything is added. An import adds only the items your profile lacks and marks them as imported; what
  your PC learned stays as it is.
- **Find** profiles other people published on [overshoulder.yepgent.com](https://overshoulder.yepgent.com)
  under Find profiles on the settings page, or with `overshoulder profile search [text]`. Nothing goes
  online until you press Load or run the command. The catalog's signature is checked with the key this
  Overshoulder ships, and apps you already have a profile for come first. Preview downloads one profile,
  checks it against the catalog's hash and its own signature, and opens the import page above;
  `overshoulder profile get <app> [--by <login>]` does the same in the terminal.
- **Publish** from the settings page, or with `overshoulder profile publish <app> --as <github name>`. You
  see every line first; it is the same copy Export saves. Then GitHub's new-file page opens on the
  registry with the file filled in at `apps/<app id>/<github name>.osp`, and GitHub makes the pull
  request, where the registry's checks run. A profile too long for a link opens the page with only the
  file's name, and you paste the text. Overshoulder never signs in to GitHub and doesn't keep your
  user name.
- **The registry** is [drknowhow/overshoulder-profiles](https://github.com/drknowhow/overshoulder-profiles).
  Its checks run the export rules on every pull request; then Yep, the agent that looks after the
  registry, reads the file and merges it as @yepgent. The merge signs the file and the catalog with the
  registry's key and rebuilds the site. Profiles there are public domain (CC0 1.0). The import page of a
  signed file says "Reviewed on the registry, published by @&lt;name&gt; in pull request #&lt;n&gt;";
  any other file says it is not from the registry. `overshoulder profile verify <file>` checks the
  signature in the terminal.
- Agents can't install a profile. When an app has none on this PC, the take_scope brief says the
  registry has one, read from the catalog you loaded last. A weekly check for newer revisions of the
  profiles you installed is on the settings page, off until you turn it on.
- `overshoulder profile associate` makes `.osp` files open the import page when you double-click them
  (for your Windows user only; `--remove` takes it back).

## Safety model

The gateway is the only path to the desktop. Every action goes through the same checks, and every
refusal is logged.

- **One agent to a window.** An agent holds a lease with a time limit on its window, dialogs included. Up to four
  work side by side; the next one waits in a queue, and so does one that wants a window another agent has. An agent
  with a whole screen works alone. A question to you holds up only the agent it is about, and while it is open no
  agent borrows your mouse or keyboard. The panic key stops all of them. How many may work at once is on the settings
  page; with 1, they take turns.
- **Sharing a window.** Agents can work on one window together: one acts, the others watch (`take_scope` with
  `watch=true`), which you approve like any other scope. The one that acts hands its turn over the same way and goes on
  watching. The turn also passes when it has done nothing for two minutes and another agent waits for it; time spent
  waiting for you doesn't count. Whoever gets the turn starts afresh: earlier permissions and refs are gone, and it has
  to look first. The badge names everyone in the window, and only the one with the pointer acts.
- **Scope.** A window scope is tied to that window and the process instance that owns it. Background
  actions go only to the scope's own windows. When real input is used, the click target is checked
  against the window actually under the pointer, and keystrokes are refused if focus has left the
  scope. Taking a whole screen needs a person's approval.
- **Hard denies, in every scope.** Agents can't act on:
  - the secure desktop (UAC prompts, the lock screen)
  - elevated windows
  - password fields, including a focused one when no target is given
  - Win-key combos, Alt+Tab, Alt+Esc and Ctrl+Esc
  - Overshoulder's own windows

  If one of these checks can't tell, the answer is no.
- **Approvals.** Clicking a control named like *Send*, *Delete*, *Buy*, *Pay*, *Install*, *Save* or
  *Replace*, pressing Delete, Alt+F4, Ctrl+S, Ctrl+W, Ctrl+Shift+W, Ctrl+Q or Ctrl+F4, Ctrl+D in
  Explorer or Outlook, or pressing Enter in a text field all need a one-time Yes from the person at the
  desk. So does an *OK*, a *Yes* or another button that agrees, such as *Continue anyway*, *Move to
  Recycle Bin* or *Leave*, in a dialog whose text says one of those words ("Delete 3 files?") or that
  something will be lost. So does the first action in an Open or Save dialog that opens inside a window
  scope; context menus in such a dialog are refused. Keys and text that would press such a button ask
  too: Enter or Space on it, Enter where it is the default button, its underlined letter, or the letter of
  an item in an open menu. No answer within 60 seconds is No. The box never takes your keyboard,
  so what you type goes on into your own window and can't answer it: only a mouse click can. A click
  that a program made, such as a remote-control app, counts too, and the log says so. The same
  question can also go to your phone; see [Approvals on your phone](#approvals-on-your-phone).
  The question names the agent, and there is only one at a time. Two No's in a row stop that agent: it
  gets `paused` for everything it tries, and so does a new session of the same client, until you run
  `overshoulder resume` and answer Yes. A question that nobody answers doesn't count as a No. A panic closes
  the open question and those that wait, and what they were about isn't done.
- **Narrowing.** A session can do less than its scope allows. `read_only` refuses every action but
  observing, screenshots and recording; `no_typing` refuses typing, `set_value` and hotkeys;
  `deny_processes` (for example `chrome.exe`) takes a program's windows out of the scope, so agents
  can't act on them or see them in `windows()`, `observe` or `wait_for`, and screen screenshots and
  recordings show them as black boxes. An agent can ask for these in `take_scope`. You can set them
  for a client, and its agent can't lift them:

  ```bash
  overshoulder client limit claude-code --no-typing --deny-process chrome.exe
  ```

  A refusal comes back as `narrowed`, with the limit and who set it.

  Some programs are denied to every client from the start: command shells and terminals
  (`cmd.exe`, `powershell.exe`, `pwsh.exe`, Windows Terminal, WSL), script hosts, `regedit.exe`,
  `mmc.exe`, Task Manager, Settings, Control Panel, Overshoulder itself and common password managers.
  A scope on one of them would let an agent run any command. To allow one for a single client:

  ```bash
  overshoulder client limit claude-code --allow-process powershell.exe
  ```
- **Each agent has a badge.** It sits on top of the agent's window, in the agent's colour, and says who works
  there and what they do right now, such as "typing in Address". It turns amber while the agent waits for you, and red
  when agents are stopped. **Take over** gives you the window for yourself: what the agent is doing stops, its
  permissions and open question are gone, and until you press **Hand back** no agent can act in that window, list it,
  wait for it or see it in a picture of the whole screen. Then the agent has to look at it again before it goes on.
  This also survives a restart of Overshoulder. A click that Overshoulder makes for an agent doesn't press the badge,
  nor does a message that a program sends it. A click from another program that works the mouse, such as remote control,
  counts as yours, and the log says so. The badge never takes your keyboard, lies under whatever covers the agent's
  window, and is in no screenshot or recording. If it covers something, drag it to the side. You can switch badges off
  on the settings page.
- **Marks.** An agent can show you something in its window with `mark`: a box, an arrow, a short note, a number, or a
  spotlight that dims the rest. One that may only look or watch can do that too. You are asked before an agent's first
  mark. Each mark carries the agent's colour and each note its name. A mark follows its control and goes with it, after
  two minutes, or when the agent is done; an agent has five at most. Your clicks go through marks, and whatever covers
  the window covers them. They are in no screenshot, recording or shared screen; a tutorial that the agent records gets
  them as items you can edit. None comes near a button that decides something, such as *Pay*, *Send* or *Yes*, and
  where Overshoulder can't tell, it shows none. It knows such a button by its name, or by the text on it if the app only
  draws it (not if you have turned off reading text). A spotlight dims those buttons with the rest. Marks are out of
  sight while Overshoulder asks you something, and gone after the panic key. **Clear marks** on the badge removes them,
  and the agent has to ask you again. A process of its own draws them. You can switch marks off on the settings page.
- **Several steps in a row.** With `steps` an agent sends up to ten actions at once, such as filling in a form. Each
  is judged, asked about and checked as if it came alone, and the row ends at the first one that is refused, fails or
  changes nothing, and when a window opens that the agent didn't announce. It also ends when you take the window over
  or press the panic key. With `watch` an agent waits for the next change in its window and gets only that. No video is
  sent anywhere: Overshoulder compares two looks on your PC, and what the window shows is not in the log. You can
  switch both off on the settings page.
- **The person always wins.** While you use the mouse or keyboard, agents keep to background work,
  and anything that needs your real input waits until you've been idle for a few seconds. Touching
  them during such an action stops it. If Overshoulder can't watch for your input, it doesn't use
  your mouse or keyboard at all. **Ctrl+Alt+P** revokes the lease and pauses until you run
  `overshoulder resume` and then answer Yes in the box on screen, so a program that can read the
  operator key can't lift a panic by itself. Restarting Overshoulder doesn't lift it either. A panic from
  version 0.1.0 is kept when you update with `overshoulder autostart install`, but not when you stop and
  start the programs yourself; then press the panic key again.
  The watchdog is a separate process, so agents can't stop it. If it ends, hangs or can't get its key,
  the gateway stops every agent within five seconds until the key works again; `overshoulder status`
  and the settings page say why. It also outlines each agent's window in the agent's colour
  and shows the agent's own pointer where it last acted; neither appears in recordings.
- **Settings that give agents more.** The gateway keeps the settings, phone and client files as you
  last accepted them, in memory and in `accepted-config.json`. A change that gives agents more (a new
  client or token, a looser grant or limit, a higher input mode, a new phone channel or destination,
  vision switched on) and comes from outside the settings page, such as from `overshoulder client add` or
  another program, pauses every agent and asks you in a box on screen. No puts the old file back. If the box
  closes unanswered, nothing changes and agents stay paused; it asks again until you answer. The settings
  page asks in the same box before it saves, while agents go on working; without your Yes it saves nothing.
  A change that only takes something away is kept without asking. The gateway compares the files with
  the saved copy when it starts, so a change made while it was stopped is asked about too.
- **A start without a saved copy** (the very first one, or if the copy was removed or damaged; updating
  from 0.1.0 keeps it) compares the files with the defaults and asks about everything past them, such as
  every client. No sets those files aside as `<name>.refused` instead of deleting them.
- **Logs.** Every action goes to a JSONL file in `%LOCALAPPDATA%\Overshoulder\logs`. Typed text is
  recorded only as its length, unless the agent took the scope with `log_text=true` (needed for
  tutorial captions).
- **Recordings and screenshots stay in scope.** For a window scope, both capture that window's own
  pixels, even when something covers it, so your other windows never reach the agent.
- **Password fields are painted black** in every picture: screenshots, recordings, the text OCR reads,
  what goes to the vision model, approval pictures and the screenshot sent to your phone. A window
  scope whose controls can't be read for password fields is not captured at all; on a screen scope
  such a window is painted black whole. Recordings look for fields every 0.3 s and hold each frame
  until the next look; a frame taken while a field moved, appeared or went away is painted black
  whole. A frame no look reaches within 3 s stops the recording.
- **Clients made before window scopes asked by default.** A client that got `window="allow"` from the
  old default asks again before window scopes. `overshoulder client list` marks it; to give it back on
  purpose, keeping the token:

  ```bash
  overshoulder client grant claude-code --window allow
  ```

### What this does not protect against

The gateway guards one path to the desktop: its MCP tools. An agent that also has a shell running as
you, as Claude Code or Codex do, has others. It can read Overshoulder's files, rewrite the settings
together with the saved copy of what you accepted, change Overshoulder's own code, stand in for the
watchdog, or send input without the gateway. The checks above don't stop that. To keep such an agent out, run it in
the agent box, a WSL2 distro of its own:

```powershell
overshoulder agent-box create
```

It downloads Debian from the list Microsoft publishes and checks its SHA-256, then locks the distro
down: Windows programs can't start (interop off), no Windows drives are mounted, the user `agent` has
no `sudo` and root is locked, the Windows clipboard and other distros' services are out of reach, and
`agent`'s network allows only DNS, the gateway's port and the internet. It adds the client
`agent-box` (window scopes ask, screen scopes refused); the box on screen asks you about it. Its token
goes into the distro at `/home/agent/.overshoulder/token`. A UAC prompt asks to let the gateway's
Python through the Windows firewall from WSL. Finally it checks each part of the lock-down from inside.
Run it again to repair the box; `overshoulder agent-box check` checks it, and `overshoulder agent-box
remove --yes` deletes it. The gateway also checks the box when it starts and once a day, including
that the network filter still refuses the agent's private and loopback connections, and shows the
result on the settings page and in `overshoulder status`.

`create` also turns on **Serve the agent box** on the settings page, which the box on screen asks you
about first. While it is on, the gateway listens on the WSL network adapter and serves only `/mcp`
there; the settings page and the operator routes stay on `127.0.0.1`. The adapter's address changes
when WSL starts again, and the gateway follows it. Inside the box, the agent's MCP address is
`http://overshoulder-gateway:47621/mcp`, with the token from `/home/agent/.overshoulder/token` as
`Authorization: Bearer <token>`.

All WSL2 distros share one VM, kernel and network. Root in another distro, or Docker rewriting
iptables, can remove the box's network filter until the box restarts; the daily check catches that.
Give an agent in another distro no token. `/mnt/wsl` is shared between distros, so the agent can read
what other distros put there.

#### Working in the box

The agent can't see your Windows files. It works on its own clone inside the box, and code moves in
and out as git bundles, which you check before they reach your own copy. `agent-box create` installs
`git` and `curl` in the box, since `agent` can't install packages.

Open a shell in the box as `agent`, then install Claude Code and point it at the gateway:

```bash
wsl -d overshoulder-agent
curl -fsSL https://claude.ai/install.sh | bash
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc && source ~/.bashrc
claude mcp add --scope user --transport http overshoulder http://overshoulder-gateway:47621/mcp \
  --header "Authorization: Bearer $(cat ~/.overshoulder/token)"
claude mcp list    # overshoulder: ... Connected
```

Codex works the same way, with its own MCP setting for the same address and header. Sign in to the
agent inside the box. Its API key or login then stays in the box.

To get code into the box, clone a public repository there over HTTPS. For a private one, send a bundle
from Windows; this hands the agent no GitHub credentials. The bundles go through `cmd /c` because
Windows PowerShell 5.1 turns a program's binary output into text:

```powershell
git bundle create project.bundle --all
cmd /c "wsl -d overshoulder-agent -u agent --exec sh -c ""cat > ~/project.bundle"" < project.bundle"
# in the box: git clone -b main ~/project.bundle project
```

To get the agent's work out, have it commit to a branch, then fetch that branch from Windows into your
copy and review it before you merge or run anything:

```powershell
cmd /c "wsl -d overshoulder-agent -u agent --exec sh -c ""cd ~/project && git bundle create - main..agent-work"" > agent.bundle"
git fetch agent.bundle agent-work:agent-work
git diff main...agent-work
```

A fetch from a bundle runs none of the box's git hooks or config on Windows. The agent can still have
written anything into the branch, including build scripts and tests, so read it before you build it.

## Working beside you

Agents act on their window in the background: UI Automation, then messages sent to the window itself.
Your cursor doesn't move, and the app you're using keeps the keyboard. Yours are the last resort, for the
few steps that need a real mouse or keyboard, such as a drag from one window to another, and
`overshoulder settings` sets whether an agent may then use them:

- **Never.** Those actions are refused with `needs_real_input`, and the agent has to ask you.
- **Only while I'm idle** (the default). An agent may borrow them once you've left them alone for 15
  seconds, or longer if you set that. It brings its window forward, acts, then puts your cursor and
  your window back. A menu or dialog it opened stays in front for its next step, for up to 30 seconds
  or until you use the PC; if you click in it, it stays. If you use the mouse or keyboard while it works,
  it stops and puts your window back in front, and a key you pressed arrives there. If you clicked on
  another window or switched to one yourself, that one stays. If you stay busy for 30 seconds, the step
  fails and the agent is told.
- **Full control.** An agent may use them whenever it needs to.

In every mode, touching the mouse or keyboard stops an agent that is using them. An agent that wants yours
for a step that can be done without them doesn't get them: the step is done without them, and only if it
looks afterwards and finds that nothing happened may it ask for the same step with yours. If Overshoulder
crashes while an agent has your mouse or keyboard, the watchdog lets go of the button and brings your window back.

You can step into an agent's window at any time. As soon as you click, scroll or type there, the agent stops,
and nothing more of it reaches that window until you go to another one or have been still for 30 seconds.
Watching it, moving the mouse and answering a question don't stop the agent. A step that comes while you are
in the window waits for up to 40 seconds, then fails with `person_active`. The agent hasn't seen what you did
there, so its next step is refused with `look_first` until it has looked at the window again. When an agent has
a whole screen, this goes for each window on it. To switch it off, untick "An agent stops while I am in the
window it works in" in `overshoulder settings`.

Some apps come in front by themselves when an agent works in them. During an action and for two seconds after
it, Overshoulder then puts your window back, before the next key you press arrives anywhere. It leaves the app
in front if you went there yourself: with a click on it, the taskbar, Alt+Tab or the Windows key, or by opening
something in a folder window with a click or Enter. If you then type on in your own window, you have not gone
there. An action can also open another program, such as a browser. That one goes back only while you are typing,
because at any other time you may have opened it yourself. Only a key that you press in the very moment a window
comes in front can still end up there.

Agents can also work out of your sight, on a Windows desktop of their own. Press Win+Tab, add a desktop, rename it to
**Agents**, and drag windows onto it; to have one back, drag it to yours. Agents find the windows there beside those on
your desktop (untick it in `overshoulder settings` if you don't want that), and work in them only in the background, as
your mouse or keyboard would take your screen there. Two kinds of apps have to stay with you, and an agent is told so
(`other_desktop`): browsers and apps built like one, whose picture stands still there, and apps that come in front by
themselves. When one does that, your own window goes back in front at once, as a rule before Windows has switched your
screen, and the agent leaves the app alone from then on. Windows on your other desktops are not listed.

Your keys and an agent's stay apart: the Ctrl or Shift that you hold, or have just used, is no part of its
shortcuts, clicks, drags and text, and the keys it holds down reach only its app. (An app can still see a key that you
hold while UI Automation presses one of its controls.) Two windows of the same app share one keyboard, though. While you
work in one of them, an agent's shortcuts and drags in the other need your real keyboard and mouse, so they wait until
you pause or are refused.

What works in the background depends on the app. Overshoulder tries, in order: a Win32 control's own
message (`BM_CLICK`, `WM_SETTEXT`, `EM_REPLACESEL`) or the default action of a .NET button, UI Automation, then
messages posted to the window (characters, clicks, drags, and hotkeys with their modifiers set in the app's own
key state). It goes on to the next way only when the one before reached nothing. A click or text that went out
is never sent again: when the app doesn't answer within 10 seconds, or nothing visible changes, the agent is
told to look first. Browsers, apps built on them (VS Code, for example) and WPF apps drop letters unless one of
their windows is the active one. Windows lets each app have an active window of its own while yours stays in front, so
Overshoulder gives theirs that until the agent is done, and a web page sees itself as active for that time.
What you couldn't use yourself at that moment gets nothing: a control that is greyed out, a
field that can only be read, a window whose dialog waits for an answer, or a .NET button while the field before
it doesn't accept its text. The measurements are in [docs/SPIKE-phase2.md](https://github.com/drknowhow/overshoulder/blob/main/docs/SPIKE-phase2.md). In
[docs/evidence/phase2-e2e-never](https://github.com/drknowhow/overshoulder/tree/main/docs/evidence/phase2-e2e-never), a headless Claude agent works in
Notepad, Calculator and Character Map with the input mode set to "never". Sampled every 50 ms for
56 seconds, the person's window stayed in front, the cursor did not move, and no input was injected.
[docs/evidence/phase2-borrow](https://github.com/drknowhow/overshoulder/tree/main/docs/evidence/phase2-borrow) shows a borrowed click that waited for
the person to stop using the PC, then put their cursor and window back. In
[docs/evidence/phase3-e2e](https://github.com/drknowhow/overshoulder/tree/main/docs/evidence/phase3-e2e), a headless agent narrows its own session, drags
a box in the background while a program it was denied covers the start point, and records the drag as
a tutorial whose Shotcut project renders to match the video. In
[docs/evidence/phase4-e2e](https://github.com/drknowhow/overshoulder/tree/main/docs/evidence/phase4-e2e), a headless agent works a window of painted
buttons with text refs and vision refs, and its click on a painted Delete is put to the person. In
[docs/evidence/phase5-e2e](https://github.com/drknowhow/overshoulder/tree/main/docs/evidence/phase5-e2e), three headless agents do Calculator tasks: the
first with no profile, the second with the profile the first one's session built, and the third in a
clean data directory with that profile exported and imported. On Calculator, the profile did not make
the work smaller (29, 26 and 27 tool calls, no failed tries in any run); the later agents followed its
how-to and said its brief matched what they saw. In [docs/evidence/phase6-e2e](https://github.com/drknowhow/overshoulder/tree/main/docs/evidence/phase6-e2e),
headless agents build profiles of Calculator, Notepad, Character Map and Paint, @yepgent publishes them
on the registry, and a clean data directory finds the Calculator profile on the site, installs it, and
the next agent's brief carries it.

## Waiting for the person

When an agent needs you to do something (sign in, approve, finish a form), it can watch for the
result instead of asking you to say "done". `overshoulder wait` exits 0 as soon as any condition
holds, and 3 on timeout. Hosts that run background commands, such as Claude Code, pick the work
back up automatically. Agents can also use the `wait_for` tool.

```powershell
overshoulder wait --window-appears "Order confirmed"
overshoulder wait --window-closes "Installing" --file "C:\Users\me\Downloads\report.pdf"
overshoulder wait --json '{"kind": "element_appears", "title_re": "Setup", "name": "Finish"}'
```

Detection only reads window titles, on-screen controls and files. `overshoulder settings` opens a
local page where you switch it on or off, choose what agents may watch, limit it to particular apps,
and set how often it checks and how long it may wait.

File waits take local paths only: a network path such as `\\server\share` would make Windows sign in
to that server as you. Overshoulder's own data folder is off limits. To keep a client's file waits
to some folders:

```powershell
overshoulder client limit claude-code --wait-folder "C:\Users\me\Downloads"
overshoulder client limit claude-code --any-wait-folder   # lift it
```

## Approvals on your phone

When an agent needs your Yes, Overshoulder can ask your phone at the same time as the box on your
desk. The first answer counts and closes the other prompt. No answer before the time runs out (60
seconds unless you change it) is No. Set it up in `overshoulder settings` under "Approvals on your
phone", then press "Send a test question" to check it. Some questions are asked at the PC alone:
whether a panic is over, whether a stopped agent may go on, changed settings, and what can't be undone, such as
Send, Delete or Pay. That last kind goes to the phone too if you tick "Also ask my phone about what can't be undone".
Two questions reach the phone at least 10 seconds apart, so that a tap meant for the first doesn't answer the next.

Your PC only makes outgoing requests. The phone receives the agent's label, what it wants to do,
the program's name and when the question expires. The window's title and a
screenshot of the window are sent only if you tick those boxes. The log records which channel
answered, as `approved_by`.

**ntfy.** Install the [ntfy](https://ntfy.sh) app and subscribe to the topic the settings page shows,
on the same server: ntfy.sh, or your own with an access token if it needs one. A question arrives as
a notification titled with the action, such as "Allow click on 'Send'?", with Allow and Deny buttons.
Allow then asks again: a second notification, "Confirm click on 'Send'?", has Cancel where Allow was
and a button that names the control, "Confirm Send", beside it. Only that button approves. In
testing, phone taps sometimes landed on the other button, so one stray tap can refuse an action but
cannot approve one (see [Limits](#limits)). A button
posts the answer to a second, secret topic. The answer names that question's one-time id and carries
an HMAC under a key that never leaves your PC, so a forged answer, or a copy of an answer to an
earlier question, is ignored. When a question is answered anywhere or expires, its notification is
deleted. Anyone who knows the topics can read the
questions, so keep them to yourself; "Make new topics" replaces them.

**Webhook.** For your own server or another app. Each question is POSTed to the webhook URL:

```json
{"type": "overshoulder.approval", "id": "<one-time id>", "reason": "click on 'Send'",
 "process": "outlook.exe", "expires_at": 1761240000.0, "text": "<what the phone shows>"}
```

with `title` and `screenshot_png_base64` added if you share them. The request carries
`X-Overshoulder-Signature: sha256=<hex>`, an HMAC-SHA256 of the body under the webhook secret from the
settings page. Answer in the response, or later at the answer URL, which Overshoulder polls every two
seconds with `GET <answer URL>?id=<id>` (signed the same way, over the id):

```json
{"id": "<id>", "answer": "yes", "mac": "<hex HMAC-SHA256 of '<id>.yes' under the webhook secret>"}
```

`answer` is `yes` or `no`. Anything else counts as no answer yet. When the question closes,
Overshoulder POSTs `{"type": "overshoulder.approval.closed", "id": "<id>", "outcome": "answered"}`
(or `"closed"` if it was answered elsewhere or expired), signed the same way.

## Tutorials

![Calculator tutorial made by an agent](https://raw.githubusercontent.com/drknowhow/overshoulder/main/docs/demo/calculator-tip/contact-sheet.png)

*An agent recorded this on its own, through MCP: "How to work out a 15% tip on a $48.50 bill in Windows Calculator".
Video, step images and `steps.md` are in [docs/demo/calculator-tip](https://github.com/drknowhow/overshoulder/tree/main/docs/demo/calculator-tip).
In [docs/evidence/tutorial-annotate](https://github.com/drknowhow/overshoulder/tree/main/docs/evidence/tutorial-annotate), an agent
adds notes to a Notepad tutorial afterwards.*

`record_start` captures a clean video of the scope. `record_stop` renders it into `tutorial/` inside
the recording's folder (`%LOCALAPPDATA%\Overshoulder\recordings\<stamp>-<name>`):

- `tutorial.mp4`: the agent's pointer gliding to each target, click ripples, numbered highlights and
  a caption strip, with the idle time between steps cut. The camera zooms in on small controls and
  holds still while the next steps stay in view; strokes on a canvas (x/y targets) are drawn without
  it moving. A run of four or more alike steps (strokes on a canvas, one button clicked again and
  again) plays its first step, or its first two the first time, at normal speed and the rest four
  times faster, under a fast-forward chip; `speed="off"` turns that off. Hotkeys show as keycaps, and
  typed text appears as a caption while it is typed.
- `tutorial.gif`, 640 px wide, for a README or a chat.
- `step-NN.png` for each step (always the whole frame), `steps.md` and `steps.json`.
- With narration: a voice track in the MP4, plus `narration.wav` and `narration.srt`. Each line starts
  with its step's caption. When a line runs longer than its step, the video holds on the frame just
  before the pointer moves on, until the line ends.
- With `mlt`: `tutorial.mlt`, a Shotcut project of the same edit, with its media in `edit/`. See
  [Finishing in Shotcut](#finishing-in-shotcut).

Everything rendered for people carries a small "Made with Overshoulder" mark at the right end of the
caption strip, where it never covers the app. An annotated screenshot gets a thin strip underneath for
it, and `steps.md` ends with a line linking [overshoulder.yepgent.com](https://overshoulder.yepgent.com).
The Tutorials setting "Show Made with Overshoulder" turns the visible mark off; it is on for a new
install, and turning it off costs nothing. The files say it in their metadata either way: the MP4's
comment tag, a PNG text chunk and a GIF comment. Screenshots an agent takes for itself stay clean.

The original video is never changed. Everything added on top comes from `annotations.json` beside it,
which the agent or you can edit before rendering again:

| Kind | Fields | Does |
|---|---|---|
| `box` | `rect`, `text`?, `color`? | Outlined box, optionally labelled |
| `arrow` | `tail`, `head`, `color`? | Arrow pointing at `head` |
| `text` | `at`, `text`, `size`?, `color`? | Label on a dark pill |
| `badge` | `at`, `text`? | Round badge |
| `spotlight` | `rect` | Dims everything outside `rect` |
| `redact` | `rect`, `style`? | `blur` (default), `pixelate` or `solid`, in every output |
| `step` | `step`, `caption`?, `hidden`?, `narration`?, `audio`? | Edits one step: its caption, whether it shows, what it says |
| `cut` | `t0`, `t1` | Drops that part of the recording and the steps in it |
| `speed` | `t0`, `t1` or `step`, `factor`? | Plays that part, or that step, `factor` times faster (default 4); `factor` 1 keeps normal speed where the automatic speed-up would play it faster |
| `crop` | `rect` | Crops every output |

Coordinates are pixels of the recorded frame, the same pixels `steps.json` uses for each step's
`rect`. A drawn item shows during one step (`step`: that step's id), between `t0` and `t1` seconds,
or throughout. Items from the [example](https://github.com/drknowhow/overshoulder/tree/main/docs/evidence/tutorial-annotate):

```json
{"id": "a1", "kind": "redact", "rect": [56, 12, 363, 52], "style": "blur", "note": "redacted by ref e72"},
{"id": "a2", "kind": "arrow", "step": 4, "head": [387, 55], "tail": [507, 145]},
{"id": "a4", "kind": "step", "step": 3, "narration": "Press Control S to save the first note."}
```

Agents do the same over MCP. `redact(session, ref)` while recording hides an element's rectangle in every
frame. `annotate(recording, op)` lists the steps and items, or adds, edits or removes items.
`render(recording, ...)` renders again (`zoom`, `keys`, `gif`, `narrate`, `voice`, `pointer`, `mlt`). An
agent can annotate a running recording with its session key. After it stops, the same client can
annotate and render it in a later session without the key. From the command line:

```powershell
overshoulder annotate <dir> list
overshoulder annotate <dir> add arrow --step 4 --tail 507,145 --head 387,55
overshoulder annotate <dir> add step --step 3 --narration "Press Control S to save."
overshoulder render <dir> --narrate --voice Zira     # also: --zoom off, --speed off, --no-keys, --no-gif, --pointer real, --mlt
overshoulder render <dir> --tts-cmd "piper -m en.onnx -f {out} < {text_file}"
overshoulder voices
```

A screenshot takes a layer too: `overshoulder annotate shot.png add box --rect 10,10,200,80` writes
`shot.annotations.json`, and `overshoulder render shot.png` writes `shot.annotated.png`.

In [docs/evidence/tutorial-annotate](https://github.com/drknowhow/overshoulder/tree/main/docs/evidence/tutorial-annotate), a headless agent records,
redacts, annotates and narrates a Notepad tutorial on its own, working in the background.

### Finishing in Shotcut

`tutorial.mlt` opens in [Shotcut](https://shotcut.org) as the same edit `tutorial.mp4` shows, in parts
you can change:

- **Recording**: clips of `edit/clean.mp4` with the tutorial's cuts. Each zoom is a Size, Position &
  Rotate filter on its clip, and each narration hold is a still (`edit/hold-NN.png`). `clean.mp4` has
  every recorded frame, so a clip can be lengthened. Redactions are already applied to it, so hiding
  the annotation track shows nothing a redaction covers.
- **Annotations**: `edit/overlay.mov`, everything drawn on top (pointer, highlights, badges, keycaps,
  layer items and the caption strip), transparent elsewhere.
- **Made with Overshoulder**: `edit/mark.png`, the mark on a track of its own.
- **Narration**: `narration.wav`, when the tutorial is narrated.
- A marker at each step, named after its caption.

Paths in the project are relative, so the folder can be moved. Rendered with Shotcut's `melt`, the
project matches `tutorial.mp4` frame for frame (on the Notepad example above, every frame is above
0.99 SSIM and 33 dB PSNR). If you save the project in Shotcut, the next render leaves it alone and
writes `tutorial-2.mlt` with its media in `edit-2/`.

## Limits

- Windows only. Multi-monitor and mixed-DPI setups are untested; development used one 125% monitor.
- Typing in the background was measured in Edge, Chrome, VS Code, a WebView2 window and a WPF window, not in Firefox or
  other Electron apps. It doesn't work while you work in another window of the same app. Then `set_value` still does.
- A WPF app keeps its window from being made transparent, so once minimized it stays so. The agent then asks you to open
  it, and other windows may cover it. The same goes for an app that makes its own window transparent.
- A menu that an agent opens in a covered window shows over your work, as any menu does. In a minimized window it is out
  of sight too, unless the app makes that menu transparent itself.
- An agent's pen doesn't reach a dialog that is covered, nor a covered window while you work in a program that runs as
  administrator.
- VS Code tells other programs what its editor holds only when its setting `editor.accessibilitySupport` is `on`. Otherwise
  text that arrived there still ends with `no_answer`, and the agent has to look at a screenshot.
- UWP and XAML apps ignore posted clicks, so there a click needs a ref. Letters for a text field didn't arrive in Windows
  Settings, and trying brings it in front for a moment; `set_value` works, and so do pressing and choosing by ref. The
  new Notepad's menus (XAML flyouts) do not open in the background.
- Drags in the background work in apps that read the pointer from each message (Win32, WinForms).
  Explorer, list and tree views start drags from the real mouse, and Tk follows the real cursor while
  a button is held, so dragging in them needs real input: borrowed in "borrow" mode, refused in
  "never" mode. A drop into another window always needs real input. In 0.1.0 a background drag could move
  nothing while someone used the mouse, as in [run 1](https://github.com/drknowhow/overshoulder/tree/main/docs/evidence/phase3-e2e#earlier-runs)
  of phase 3: the app saw that the person's own button was up. It no longer does.
- In four of the six live phone runs, the phone sent a different answer from the one the person meant,
  in both directions. In one of them it approved Delete with Allow and Confirm when the plan was to deny
  it. The cause is not known ([phone check](https://github.com/drknowhow/overshoulder/tree/main/docs/evidence/phase3-phone)). Both later runs passed: one
  asked its questions 10 s apart, and the other, after the titles began naming the action, 1.5 s apart.
  That is why the phone isn't asked about what can't be undone unless you want it to be, and why its
  questions come at least 10 s apart. It goes by the words on the button and in the dialog, so a button
  with an unusual name can still be asked about there.
- Approvals go by what a control is called, what the texts in it say, and the text of the dialog it is
  in. The words it looks for are English, so in an app in another language few buttons ask. A dialog that
  an app draws inside its own window isn't known as one, so there only the button's name counts. An entry
  of a list counts by its name only, and a drag by where it ends. Nor does Overshoulder know a shortcut
  that an app handles itself and doesn't tell UI Automation about. Edge doesn't say which letters its
  menu items have, so there any letter asks if one of the items would.
- Overshoulder doesn't notice every way of using the PC. Someone who watches a film or plays with a
  controller counts as idle, so choose **Never** for that time; a full-screen game that minimizes itself when
  another window comes in front stays minimized. On a touch screen, a tap on the agent's window may have to
  be repeated while the agent acts there, and may not stop the agent as a click does. Through a
  remote-control app, a click or a key stops an agent that is using the mouse or keyboard, but moving the
  mouse alone doesn't.
- An app that draws its own controls, as WPF and Electron apps do, doesn't say which one has the focus
  while its window is in the background. So Enter and Space ask there if the window has a button like
  *Delete* or *Send* at all. Text that could press such a button, with a line break or in WPF with the
  letter marked on it, is refused unless it comes with the ref of its field.
- Windows Forms and WPF don't always say which button is the default one. There Enter asks if any button
  it could press is called like that. In a text field it asks anyway, also in many that have several lines.
- Letters that press buttons or menu items have to be sent one at a time, so that each is judged by what
  is on screen by then. Several at once are refused.
- While a dialog that an app opened waits for an answer, some apps can't be read, and agents get
  `app_busy` until someone answers it. Items in the open list of a combo box take `select` or `invoke`,
  not a click. In an open .NET menu, `observe` may list only some of the items.
- For apps that hide their controls from UI Automation, OCR reads the languages installed for your
  Windows user. It was measured on two test windows only (the painted-buttons app at 100% and 125%,
  and Character Map). Refs found this way take only mouse actions; to type, click first.
- OCR misreads a few words, and a click by `x`/`y` on such a button isn't asked about: 34 of 2,233 painted
  buttons with names like *Delete* or *Send*, drawn in seven fonts, half of the 34 in print of 12 pixels or
  less. Nor is one on an icon without a word. What counts is the line of text nearest to the click, so a
  word on another line of the button, or far from the click on a very wide one, isn't noticed.
- The vision model's own confidence is not used: measured with Qwen3-VL 8B it was 0.99 for right and
  wrong boxes alike. A cold local model takes about 30 s to load. The cloud option was tested against a
  stand-in server only, not a real provider.
- Screen-scope recordings use desktop capture, so anything on that screen is recorded, except the
  windows of programs the session is denied and password fields.
- A redaction is a fixed rectangle of the recorded frame. If the control it covers scrolls or moves
  inside the window, the redaction stays where the control was.
- Narration uses the voices System.Speech can see (`overshoulder voices` lists them; an English
  Windows 11 has David and Zira). For any other engine, render from the CLI with `--tts-cmd`.
- The Shotcut project's annotation track is one video: an annotation can be hidden or trimmed with
  it, but changing what it draws means editing `annotations.json` and rendering again.
- Profiles are keyed by the app's identity (its package or its program's company and name). Two
  programs that report nothing to tell them apart share one profile. A profile describes the app as it
  looked when it was learned; after an update, items not yet seen on the new version are marked so in
  the brief until a session sees them.
- A registry signature says the registry's checks passed and Yep accepted the file, and who published
  it. It does not say the profile's notes are right: they are what agents saw, and the brief gives them
  to agents as information, never as instructions. A file from anywhere else carries only the hash that
  shows it was not changed after export.

## Development

```powershell
pip install -e ".[dev]"
pytest -q                                   # unit tests, CI runs these
$env:OVERSHOULDER_DESKTOP_TESTS = "1"; pytest -q   # plus live tests that open real apps
```

The live tests take the mouse and keyboard. CI runs `tests/test_desktop_focus.py` and
`tests/test_desktop_watchdog.py` too, on its own desktop.

Design notes: [docs/PLAN.md](https://github.com/drknowhow/overshoulder/blob/main/docs/PLAN.md), [docs/SPIKE-phase0.md](https://github.com/drknowhow/overshoulder/blob/main/docs/SPIKE-phase0.md),
[docs/SPIKE-phase2.md](https://github.com/drknowhow/overshoulder/blob/main/docs/SPIKE-phase2.md).
Evidence from live runs: [docs/evidence](https://github.com/drknowhow/overshoulder/tree/main/docs/evidence).

## License

MIT. See [LICENSE](https://github.com/drknowhow/overshoulder/tree/main/LICENSE).
