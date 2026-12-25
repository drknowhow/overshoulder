"""The two login tasks: installing again restarts both, and the panic key stays the one the person chose."""

import re
import subprocess

import pytest

from overshoulder import autostart

WATCHDOG = "Overshoulder Watchdog"


@pytest.fixture
def tasks(monkeypatch):
    """PowerShell with two registered tasks: `args` is what each starts, `scripts` everything it ran."""
    class Tasks:
        scripts, args = [], {}

    def ps(script):
        Tasks.scripts.append(script)
        name = re.search(r"-TaskName '([^']+)'", script).group(1)
        if new := re.search(r"-Argument '([^']+)'", script):
            Tasks.args[name] = new.group(1)
        return subprocess.CompletedProcess(script, 0, Tasks.args.get(name, ""), "")

    monkeypatch.setattr(autostart, "_ps", ps)
    return Tasks


def test_the_chosen_panic_key_stays_when_it_is_installed_again(tasks):
    out = autostart.install(hotkey="Ctrl + Alt + O")
    assert out["panic_key"] == "ctrl+alt+o"
    assert tasks.args == {"Overshoulder Gateway": "-m overshoulder.launch serve",
                          WATCHDOG: "-m overshoulder.launch watchdog --hotkey ctrl+alt+o"}
    autostart.install()  # after an update
    assert tasks.args[WATCHDOG].endswith("--hotkey ctrl+alt+o")
    autostart.install(hotkey="ctrl+alt+p")
    assert tasks.args[WATCHDOG].endswith("--hotkey ctrl+alt+p")


def test_a_first_install_uses_the_usual_key(tasks):
    assert autostart.install()["panic_key"] == "ctrl+alt+p"


@pytest.mark.parametrize("wrong", ["p", "ctrl+alt", "ctrl+win+p", "ctrl+a+p", "ctrl+alt+nosuchkey",
                                   "ctrl+alt+'; calc; '"])
def test_a_key_that_cannot_work_changes_nothing(tasks, wrong):
    with pytest.raises(ValueError):
        autostart.install(hotkey=wrong)
    assert not tasks.args


def test_installing_again_restarts_what_runs(tasks):
    """Otherwise the programs from before an update run on, and a new gateway waits for a new watchdog."""
    autostart.install()
    scripts = [s for s in tasks.scripts if "Register-ScheduledTask" in s]
    assert len(scripts) == 2
    for s in scripts:
        assert s.index("Stop-ScheduledTask") < s.index("Register-ScheduledTask") < s.index("\nStart-ScheduledTask")


def test_the_commands_say_what_is_wrong_with_the_key_and_start_nothing(tasks, monkeypatch, capsys):
    from overshoulder import cli, watchdog
    monkeypatch.setattr(watchdog, "run", lambda *a: pytest.fail("the watchdog started"))
    for args in (["watchdog", "--hotkey", "ctrl+win+p"], ["autostart", "install", "--hotkey", "ctrl+win+p"]):
        assert cli.main(args) == 2
        assert "one other key" in capsys.readouterr().err
    tasks.args[WATCHDOG] = "-m overshoulder.launch watchdog --hotkey ctrl+win+p"  # chosen when it was still taken
    assert cli.main(["autostart", "install"]) == 2
    err = capsys.readouterr().err
    assert "'ctrl+win+p'" in err and "--hotkey" in err
    assert not any("Register-ScheduledTask" in s for s in tasks.scripts)
