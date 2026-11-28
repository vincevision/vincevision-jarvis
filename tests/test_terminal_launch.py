"""Offline tests for core/terminal.py — opening a REAL system terminal.

Pins the three root causes of "it can't open a system terminal":
  1. Kali's qterminal (and 10+ others) were missing from the candidate list.
  2. x-terminal-emulator is a symlink; its target decides the argv style.
  3. No session environment and no liveness check meant a terminal that died
     instantly was still reported as "Opened".

No window is ever opened: Popen is injected throughout.
"""

import os
import subprocess

import pytest

from core import terminal as term


class FakeProc:
    def __init__(self, returncode=None, pid=4321):
        self._rc = returncode
        self.pid = pid

    def poll(self):
        return self._rc


@pytest.fixture
def spawn(monkeypatch):
    """Record the argv/env and return a process that stays alive."""
    seen = {}

    def fake_popen(argv, **kwargs):
        seen["argv"] = argv
        seen["env"] = kwargs.get("env")
        seen["stderr"] = kwargs.get("stderr")
        seen["new_session"] = kwargs.get("start_new_session")
        return FakeProc(returncode=None)

    monkeypatch.setattr(term.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(term, "SETTLE_S", 0)
    return seen


# ── CAUSE 1: the candidate list ────────────────────────────────────────────

@pytest.mark.parametrize("name", [
    "qterminal",        # Kali / LXQt — the one that broke it
    "xfce4-terminal", "gnome-terminal", "konsole", "mate-terminal",
    "lxterminal", "tilix", "terminator", "alacritty", "kitty",
    "wezterm", "foot", "deepin-terminal", "sakura", "xterm", "urxvt", "st",
])
def test_common_terminals_are_candidates(name):
    assert name in term.LINUX_TERMINALS


def test_kali_default_is_looked_for_early():
    assert term.LINUX_TERMINALS.index("qterminal") < 4


def test_find_terminal_picks_kali_default():
    found = term.find_terminal(
        which=lambda n: "/usr/bin/qterminal" if n == "qterminal" else None)
    assert found == "/usr/bin/qterminal"


def test_find_terminal_prefers_alternatives_symlink():
    found = term.find_terminal(which=lambda n: f"/usr/bin/{n}"
                               if n in ("x-terminal-emulator", "qterminal") else None)
    assert term.resolve_name(found) == "x-terminal-emulator"


def test_find_terminal_none():
    assert term.find_terminal(which=lambda n: None) == ""


def test_find_terminal_scans_bin_dirs_when_path_stripped(monkeypatch, tmp_path):
    """sudo/systemd can strip PATH; the binary is still on disk."""
    fake_bin = tmp_path / "usr" / "bin"
    fake_bin.mkdir(parents=True)
    exe = fake_bin / "qterminal"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    monkeypatch.setattr(term, "EXTRA_BIN_DIRS", (str(fake_bin),))
    monkeypatch.setattr(term.shutil, "which", lambda n: None)   # PATH stripped
    found = term.find_terminal()
    assert found == str(exe)


def test_explicit_which_is_authoritative(monkeypatch, tmp_path):
    """A caller-supplied finder must not be second-guessed by a disk scan."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    exe = fake_bin / "xterm"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    monkeypatch.setattr(term, "EXTRA_BIN_DIRS", (str(fake_bin),))
    assert term.find_terminal(which=lambda n: None) == ""


def test_installed_terminals_lists_all():
    found = term.installed_terminals(
        which=lambda n: f"/usr/bin/{n}" if n in ("qterminal", "xterm") else None)
    assert found == ["qterminal", "xterm"]


def test_windows_and_mac_candidates():
    assert "wt" in term.candidates("Windows")
    assert "Terminal" in term.candidates("Darwin")


# ── CAUSE 2: symlink resolution + per-terminal argv ────────────────────────

def test_resolve_name_follows_symlink(tmp_path):
    real = tmp_path / "qterminal"
    real.write_text("#!/bin/sh\n")
    link = tmp_path / "x-terminal-emulator"
    link.symlink_to(real)
    assert term.resolve_name(str(link)) == "qterminal"


def test_resolve_name_plain_path():
    assert term.resolve_name("/usr/bin/konsole") == "konsole"


def test_symlinked_alternative_gets_target_argv(tmp_path):
    """x-terminal-emulator → gnome-terminal must use '--', not '-e'."""
    real = tmp_path / "gnome-terminal"
    real.write_text("#!/bin/sh\n")
    link = tmp_path / "x-terminal-emulator"
    link.symlink_to(real)
    argv = term.terminal_argv(str(link), "ls", system="Linux")
    assert "--" in argv
    assert "-e" not in argv


def test_symlinked_alternative_to_qterminal_uses_dash_e(tmp_path):
    real = tmp_path / "qterminal"
    real.write_text("#!/bin/sh\n")
    link = tmp_path / "x-terminal-emulator"
    link.symlink_to(real)
    argv = term.terminal_argv(str(link), "ls", system="Linux")
    assert "-e" in argv and "--" not in argv


@pytest.mark.parametrize("name,flag", [
    ("gnome-terminal", "--"), ("mate-terminal", "--"),
    ("xfce4-terminal", "-x"), ("konsole", "-e"), ("qterminal", "-e"),
    ("lxterminal", "-e"), ("tilix", "-e"), ("alacritty", "-e"),
    ("xterm", "-e"), ("urxvt", "-e"), ("st", "-e"),
])
def test_argv_flag_per_terminal(name, flag):
    argv = term.terminal_argv(f"/usr/bin/{name}", "echo hi", system="Linux")
    assert flag in argv
    assert "echo hi; exec bash" in argv


def test_terminator_takes_a_single_command_string():
    argv = term.terminal_argv("/usr/bin/terminator", "echo hi", system="Linux")
    assert argv[1] == "-e"
    assert isinstance(argv[2], str) and argv[2].startswith("bash -lc ")
    assert len(argv) == 3


def test_foot_takes_command_directly():
    argv = term.terminal_argv("/usr/bin/foot", "echo hi", system="Linux")
    assert argv[1:] == ["bash", "-lc", "echo hi; exec bash"]


def test_wezterm_uses_start():
    argv = term.terminal_argv("/usr/bin/wezterm", "echo hi", system="Linux")
    assert argv[1] == "start" and "--" in argv


@pytest.mark.parametrize("name", ["gnome-terminal", "konsole", "qterminal",
                                  "xterm", "alacritty", "xfce4-terminal"])
def test_window_stays_open(name):
    argv = term.terminal_argv(f"/usr/bin/{name}", "ls", system="Linux")
    assert "exec bash" in " ".join(argv)


def test_no_command_just_opens_the_terminal():
    assert term.terminal_argv("/usr/bin/qterminal", "", system="Linux") == \
        ["/usr/bin/qterminal"]


def test_windows_shells_recognised_by_name():
    assert "-NoExit" in term.terminal_argv("powershell", "Get-Process")
    assert "/k" in term.terminal_argv("cmd", "dir")
    assert "powershell" in term.terminal_argv("wt", "ls")


def test_pwsh_on_linux_uses_powershell_flags():
    argv = term.terminal_argv("/usr/bin/pwsh", "Get-Process", system="Linux")
    assert "-NoExit" in argv and "-Command" in argv


def test_macos_uses_osascript():
    argv = term.terminal_argv("Terminal", "ls", system="Darwin")
    assert argv[0] == "osascript"
    assert "do script" in argv[-1]


def test_macos_without_command_opens_app():
    argv = term.terminal_argv("Terminal", "", system="Darwin")
    assert argv == ["open", "-a", "Terminal"]


def test_command_with_quotes_is_not_broken():
    argv = term.terminal_argv("/usr/bin/terminator", "echo 'hello world'",
                              system="Linux")
    assert "hello world" in argv[2]


# ── CAUSE 3: session environment ──────────────────────────────────────────

def test_gui_env_sets_display_when_missing():
    env = term.gui_env({})
    assert env["DISPLAY"] == ":0"


def test_gui_env_keeps_existing_display():
    assert term.gui_env({"DISPLAY": ":1"})["DISPLAY"] == ":1"


def test_gui_env_uses_sudo_uid_for_the_real_session(monkeypatch, tmp_path):
    runtime = tmp_path / "run" / "user" / "1000"
    runtime.mkdir(parents=True)
    (runtime / "bus").write_text("")
    xauth = tmp_path / ".Xauthority"
    xauth.write_text("x")
    monkeypatch.setattr(term, "Path", term.Path)  # keep real Path
    env = term.gui_env({"SUDO_UID": "1000", "SUDO_HOME": str(tmp_path),
                        "DISPLAY": ":0"})
    assert env["HOME"] == str(tmp_path)
    assert "SUDO_UID" not in env and "SUDO_USER" not in env


def test_gui_env_strips_sudo_variables():
    env = term.gui_env({"SUDO_USER": "vincent", "SUDO_UID": "1000",
                        "SUDO_GID": "1000", "SUDO_COMMAND": "/usr/bin/python"})
    for var in ("SUDO_USER", "SUDO_UID", "SUDO_GID", "SUDO_COMMAND"):
        assert var not in env


def test_gui_env_finds_xauthority(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".Xauthority").write_text("cookie")
    monkeypatch.setattr(term, "_session_ids", lambda env=None: (1000, str(home)))
    env = term.gui_env({})
    assert env["XAUTHORITY"] == str(home / ".Xauthority")


def test_gui_env_respects_existing_xauthority():
    env = term.gui_env({"XAUTHORITY": "/custom/xauth"})
    assert env["XAUTHORITY"] == "/custom/xauth"


def test_session_ids_prefers_sudo_uid():
    uid, home = term._session_ids({"SUDO_UID": "1000", "SUDO_HOME": "/home/vincent"})
    assert uid == 1000 and home == "/home/vincent"


def test_session_ids_bad_sudo_uid_falls_back():
    uid, _ = term._session_ids({"SUDO_UID": "not-a-number"})
    assert isinstance(uid, int)


# ── CAUSE 3b: liveness verification ───────────────────────────────────────

def test_launch_success(spawn):
    res = term.launch("ls", terminal="/usr/bin/qterminal")
    assert res["ok"] is True
    assert res["pid"] == 4321
    assert spawn["env"]["DISPLAY"]
    assert spawn["new_session"] is True


def test_launch_passes_session_env(spawn):
    term.launch("ls", terminal="/usr/bin/qterminal",
                env={"DISPLAY": ":2", "SUDO_UID": "1000"})
    assert spawn["env"]["DISPLAY"] == ":2"
    assert "SUDO_UID" not in spawn["env"]


def test_launch_no_terminal_installed(monkeypatch):
    monkeypatch.setattr(term, "find_terminal", lambda **k: "")
    res = term.launch("ls")
    assert res["ok"] is False
    assert "No terminal emulator" in res["error"]
    assert res["hint"]


def test_launch_detects_instant_exit(monkeypatch):
    """A terminal that dies immediately must NOT be reported as opened."""
    monkeypatch.setattr(term, "SETTLE_S", 0)

    def fake(argv, **kwargs):
        kwargs["stderr"].write("cannot open display :0")
        return FakeProc(returncode=1)
    monkeypatch.setattr(term.subprocess, "Popen", fake)
    res = term.launch("ls", terminal="/usr/bin/qterminal")
    assert res["ok"] is False
    assert "cannot open display" in res["error"]
    assert "DISPLAY" in res["hint"]


def test_launch_rejected_arguments_get_a_hint(monkeypatch):
    monkeypatch.setattr(term, "SETTLE_S", 0)

    def fake(argv, **kwargs):
        kwargs["stderr"].write("Unknown option -e\nUsage: terminal [OPTIONS]")
        return FakeProc(returncode=2)
    monkeypatch.setattr(term.subprocess, "Popen", fake)
    res = term.launch("ls", terminal="/usr/bin/weirdterm")
    assert res["ok"] is False
    assert "rejected the arguments" in res["hint"]


def test_launch_exit_without_stderr_still_fails(monkeypatch):
    monkeypatch.setattr(term, "SETTLE_S", 0)
    monkeypatch.setattr(term.subprocess, "Popen",
                        lambda argv, **kw: FakeProc(returncode=3))
    res = term.launch("ls", terminal="/usr/bin/qterminal")
    assert res["ok"] is False and "code 3" in res["error"]


def test_launch_exit_zero_is_success(monkeypatch):
    """Some terminals fork and exit 0 immediately — that is a success."""
    monkeypatch.setattr(term, "SETTLE_S", 0)
    monkeypatch.setattr(term.subprocess, "Popen",
                        lambda argv, **kw: FakeProc(returncode=0))
    res = term.launch("ls", terminal="/usr/bin/qterminal")
    assert res["ok"] is True


def test_launch_missing_binary(monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError("no such file")
    monkeypatch.setattr(term.subprocess, "Popen", boom)
    res = term.launch("ls", terminal="/usr/bin/ghost")
    assert res["ok"] is False and "not executable" in res["error"]


def test_launch_generic_exception(monkeypatch):
    def boom(*a, **k):
        raise OSError("permission denied")
    monkeypatch.setattr(term.subprocess, "Popen", boom)
    res = term.launch("ls", terminal="/usr/bin/qterminal")
    assert res["ok"] is False and "permission denied" in res["error"]


def test_launch_poll_failure_is_not_fatal(monkeypatch):
    class BadProc:
        pid = 7

        def poll(self):
            raise RuntimeError("cannot poll")
    monkeypatch.setattr(term, "SETTLE_S", 0)
    monkeypatch.setattr(term.subprocess, "Popen", lambda argv, **kw: BadProc())
    res = term.launch("ls", terminal="/usr/bin/qterminal")
    assert res["ok"] is True and res["pid"] == 7


def test_launch_never_runs_the_command_itself(spawn):
    """The command goes to the terminal, not to a shell we spawn."""
    term.launch("rm -rf /tmp/whatever", terminal="/usr/bin/qterminal")
    assert spawn["argv"][0] == "/usr/bin/qterminal"
    assert "rm -rf" in " ".join(spawn["argv"])


# ── install hints & diagnostics ───────────────────────────────────────────

@pytest.mark.parametrize("manager,fragment", [
    ("apt-get", "apt-get install -y"), ("pacman", "pacman -S"),
    ("dnf", "dnf install -y"), ("apk", "apk add"), ("brew", "brew install"),
])
def test_install_hints(manager, fragment):
    assert fragment in term.install_hint(manager)


def test_install_hint_unknown_manager():
    assert "terminal emulator" in term.install_hint("")


def test_diagnostics_when_none_installed(monkeypatch):
    monkeypatch.setattr(term, "find_terminal", lambda **k: "")
    monkeypatch.setattr(term, "installed_terminals", lambda **k: [])
    out = term.diagnostics()
    assert "No terminal emulator found" in out
    assert "DISPLAY" in out


def test_diagnostics_when_installed(monkeypatch):
    monkeypatch.setattr(term, "installed_terminals", lambda **k: ["qterminal"])
    monkeypatch.setattr(term, "find_terminal", lambda **k: "/usr/bin/qterminal")
    out = term.diagnostics()
    assert "qterminal" in out
    assert "Would use" in out
    assert "argv style" in out


def test_diagnostics_flags_root_vs_user_session(monkeypatch):
    monkeypatch.setattr(term, "installed_terminals", lambda **k: ["qterminal"])
    monkeypatch.setattr(term, "find_terminal", lambda **k: "/usr/bin/qterminal")
    monkeypatch.setattr(term.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(term, "_session_ids", lambda env=None: (1000, "/home/vincent"))
    out = term.diagnostics()
    assert "Running as root" in out


# ── integration with the callers ──────────────────────────────────────────

def test_software_manager_uses_the_shared_launcher(monkeypatch):
    from actions import software_manager as swm
    seen = {}

    def fake_launch(command="", terminal="", **kw):
        seen["command"], seen["terminal"] = command, terminal
        return {"ok": True, "terminal": terminal, "argv": [], "pid": 1,
                "error": "", "hint": ""}
    monkeypatch.setattr(term, "launch", fake_launch)
    monkeypatch.setattr(swm, "find_terminal", lambda: "/usr/bin/qterminal")
    out = swm.open_terminal("neofetch")
    assert "qterminal" in out
    assert seen == {"command": "neofetch", "terminal": "/usr/bin/qterminal"}


def test_software_manager_reports_failure(monkeypatch):
    from actions import software_manager as swm
    monkeypatch.setattr(swm, "find_terminal", lambda: "/usr/bin/qterminal")
    monkeypatch.setattr(term, "launch", lambda *a, **k: {
        "ok": False, "terminal": "/usr/bin/qterminal", "argv": [], "pid": 0,
        "error": "cannot open display", "hint": "export DISPLAY"})
    out = swm.open_terminal("ls")
    assert "Could not open" in out and "export DISPLAY" in out
    assert "Opened" not in out


def test_software_manager_no_terminal_offers_install(monkeypatch):
    from actions import software_manager as swm
    monkeypatch.setattr(swm, "find_terminal", lambda: "")
    monkeypatch.setattr(swm, "primary_manager", lambda: "apt-get")
    out = swm.open_terminal("ls")
    assert "apt-get install" in out


def test_terminal_diag_action(monkeypatch):
    from actions import software_manager as swm
    monkeypatch.setattr(term, "installed_terminals", lambda **k: ["qterminal"])
    monkeypatch.setattr(term, "find_terminal", lambda **k: "/usr/bin/qterminal")
    out = swm.software_manager({"action": "terminal_diag"})
    assert "Terminal diagnostics" in out


def test_pc_controller_uses_the_shared_launcher(monkeypatch):
    from actions import pc_controller as pc
    monkeypatch.setattr(term, "launch", lambda *a, **k: {
        "ok": True, "terminal": "/usr/bin/qterminal", "argv": [], "pid": 1,
        "error": "", "hint": ""})
    out = pc.pc_controller({"action": "open_app", "name": "terminal"})
    assert "qterminal" in out


def test_no_third_party_imports_at_module_level():
    import ast
    from pathlib import Path
    src = Path(term.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    banned = {"requests", "psutil", "pyautogui", "PyQt6", "playwright"}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in banned
