"""Start the gateway and watchdog when the user logs in, as two per-user scheduled tasks.

Both run in the interactive session (UI Automation, SendInput and the watchdog's hooks need the
user's desktop) with the limited token: the gateway refuses to run elevated. They restart up to three
times if they crash. Agents can act only while both run.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
from pathlib import Path

TASKS = {"serve": "Overshoulder Gateway", "watchdog": "Overshoulder Watchdog"}
ASK_S = 5.0  # how long the gateway that runs gets to say whether a panic is on


def _pythonw() -> Path:
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return w if w.exists() else exe


def _ps(script: str) -> subprocess.CompletedProcess:
    return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW)


def _quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def _chosen_hotkey() -> str | None:
    """The panic key that the watchdog's task was registered with."""
    name = _quote(TASKS["watchdog"])
    r = _ps(f"(Get-ScheduledTask -TaskName {name} -ErrorAction SilentlyContinue).Actions.Arguments")
    m = re.search(r"--hotkey (\S+)", r.stdout)
    return m and m.group(1)


def _running_status() -> dict:
    """The status of the gateway that runs, or {}. On a thread of its own, for another program on the gateway's port
    may answer without end."""
    from overshoulder.server import DEFAULT_PORT, ensure_operator_key
    from overshoulder.watchdog import Operator
    got = []

    def ask():
        try:
            got.append(Operator(DEFAULT_PORT, ensure_operator_key())._req("status", method="GET"))
        except (OSError, ValueError):  # the key file can't be read
            pass

    t = threading.Thread(target=ask, daemon=True)
    t.start()
    t.join(ASK_S)
    return got[0] or {} if got else {}


def _keep_panic() -> str | None:
    """Record a panic that the running gateway holds in memory only, as version 0.1.0 does, so that the gateway that
    takes its place starts with it. Returns what to tell the person, or None when there was nothing to record."""
    from overshoulder.gateway import core
    from overshoulder.gateway.clients import default_home
    from overshoulder.gateway.lease import PANIC_SUFFIX
    paused, record = _running_status().get("paused"), default_home() / core.PANIC_FILE
    if not isinstance(paused, str) or not paused.endswith(PANIC_SUFFIX) or record.exists():
        return None
    try:
        core.Gateway.write_panic(record, paused.removesuffix(PANIC_SUFFIX))
    except OSError as e:
        return f"not kept ({e}): press the panic key again if agents are to stay stopped"
    return "kept: agents stay stopped until you run `overshoulder resume` and answer Yes"


def install(start_now: bool = True, hotkey: str | None = None) -> dict:
    """Register both tasks and start them. What still runs from before, such as before an update, is stopped
    first; a panic that is on stays on. The panic key stays the one that was chosen last, unless hotkey names
    another."""
    from overshoulder.watchdog import DEFAULT_HOTKEY, parse_hotkey
    hotkey = re.sub(r"\s", "", hotkey or _chosen_hotkey() or DEFAULT_HOTKEY).lower()
    parse_hotkey(hotkey)  # one that can't work must fail here, not at the next login
    panic = _keep_panic()  # before the gateway that holds it is stopped
    out = {}
    for cmd, name in TASKS.items():
        delay = "PT10S" if cmd == "watchdog" else "PT0S"  # let the gateway bind its port first
        args = f"-m overshoulder.launch {cmd}" + (f" --hotkey {hotkey}" if cmd == "watchdog" else "")
        script = f"""
$ErrorActionPreference = 'Stop'
Stop-ScheduledTask -TaskName {_quote(name)} -ErrorAction SilentlyContinue
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute {_quote(str(_pythonw()))} -Argument {_quote(args)}
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$trigger.Delay = '{delay}'
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
  -MultipleInstances IgnoreNew -StartWhenAvailable -Priority 5  # as programs you start; the usual 7 is less
Register-ScheduledTask -TaskName {_quote(name)} -Action $action -Trigger $trigger -Principal $principal `
  -Settings $settings -Description 'Overshoulder: desktop hand for AI agents' -Force | Out-Null
{f"Start-ScheduledTask -TaskName {_quote(name)}" if start_now else ""}
"""
        r = _ps(script)
        out[name] = "registered" if r.returncode == 0 else f"failed: {r.stderr.strip()[:300]}"
    return {**out, "panic_key": hotkey, **({"panic": panic} if panic else {})}


def uninstall() -> dict:
    out = {}
    for name in TASKS.values():
        _ps(f"Stop-ScheduledTask -TaskName {_quote(name)} -ErrorAction SilentlyContinue")
        r = _ps(f"Unregister-ScheduledTask -TaskName {_quote(name)} -Confirm:$false")
        out[name] = "removed" if r.returncode == 0 else f"not removed: {r.stderr.strip()[:200]}"
    return out


def status() -> dict:
    names = ",".join(_quote(n) for n in TASKS.values())
    r = _ps(f"Get-ScheduledTask -TaskName {names} -ErrorAction SilentlyContinue | "
            "ForEach-Object { [pscustomobject]@{name=$_.TaskName; state=[string]$_.State; "
            "last=[string](($_ | Get-ScheduledTaskInfo).LastTaskResult)} } | ConvertTo-Json")
    try:
        rows = json.loads(r.stdout) if r.stdout.strip() else []
    except json.JSONDecodeError:
        rows = []
    rows = rows if isinstance(rows, list) else [rows]
    return {row["name"]: {"state": row["state"], "last_result": row["last"]} for row in rows}
