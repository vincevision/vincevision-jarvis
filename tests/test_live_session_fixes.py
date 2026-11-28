"""Regression tests for the bugs seen in a live Kali session.

The transcript that prompted these:

    software_manager {'filter':'youtube','action':'installed'}  → "Installed (0 shown):"
    software_manager {'name':'youtube','url':'https://www.youtube.com',
                      'action':'install'}                      → apt-get install youtube
    software_manager {'confirm':'PHANTOM CONFIRMED','action':'update'}  → still asking
    computer_control {'action':'run_command',
                      'command':'sudo apt-get update && sudo apt-get upgrade -y'}
                                                               → timed out after 30s

Each behaviour below is pinned so it cannot regress. Nothing here touches the
real machine: subprocess, shutil.which and the sudo probe are all faked.
"""

import ast
import subprocess
from pathlib import Path

import pytest

from actions import computer_control as cc
from actions import software_manager as swm

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def soft(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_PACE", "0")
    monkeypatch.setenv("JARVIS_SHOW_ME", "1")
    monkeypatch.setattr(swm, "_base_dir", lambda: tmp_path)
    monkeypatch.setattr(swm, "primary_manager", lambda: "apt-get")
    monkeypatch.setattr(swm, "downloads_dir", lambda: tmp_path / "Downloads")
    # Never let a test write into the real ~/.local/share/applications.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(swm.os.path, "expanduser",
                        lambda p: str(tmp_path) + p[1:] if p.startswith("~") else p)
    return tmp_path


@pytest.fixture
def recorder(monkeypatch):
    """Record every command; report success with empty output by default."""
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv if isinstance(argv, list) else [argv])

        class P:
            returncode = 0
            stdout = ""
            stderr = ""
        return P()

    monkeypatch.setattr(swm.subprocess, "run", fake_run)
    monkeypatch.setattr(swm.subprocess, "Popen",
                        lambda *a, **k: calls.append(["popen"]))
    return calls


# ── BUG 1: the wrong CONFIRMED token looped forever ────────────────────────

@pytest.mark.parametrize("token", [
    "PHANTOM CONFIRMED", "SOFTWARE CONFIRMED", "HOTEL CONFIRMED",
    "FLIGHT CONFIRMED", "BOOKING CONFIRMED", "confirmed", "CONFIRMED",
    "true", "True", "yes", "1", "on", "y", "confirm",
])
def test_explicit_confirm_tokens_accepted(token):
    assert swm._confirmed({"confirm": token}) is True


@pytest.mark.parametrize("params", [
    {}, {"confirm": ""}, {"confirm": "   "}, {"confirm": "no"},
    {"confirm": "false"}, {"confirm": "0"}, {"confirm": None},
    {"confirm": "maybe"}, {"confirm": "not confirmed yet"},
])
def test_non_confirmations_rejected(params):
    assert swm._confirmed(params) is False


def test_phantom_token_actually_runs_the_update(soft, recorder, monkeypatch):
    """The exact call from the transcript must now execute, not re-prompt."""
    monkeypatch.setattr(swm, "sudo_state", lambda cmd: "ok")
    out = swm.software_manager({"action": "update", "confirm": "PHANTOM CONFIRMED"})
    assert "I would run" not in out
    assert "apt-get upgrade" in out
    assert recorder, "the update never executed"


def test_preview_mentions_accepted_tokens(soft, recorder):
    out = swm.software_manager({"action": "update"})
    assert "confirm=true" in out
    assert "CONFIRMED" in out


# ── BUG 2: "install youtube" proposed a package that cannot exist ─────────

@pytest.mark.parametrize("name", ["youtube", "gmail", "facebook", "instagram",
                                  "whatsapp", "netflix", "chatgpt", "notion"])
def test_known_sites_recognised_as_web_apps(name):
    assert swm.looks_like_web_app(name) is True
    assert swm.web_app_url(name).startswith("https://")


def test_website_url_is_a_web_app():
    assert swm.looks_like_web_app("whatever", "https://www.youtube.com") is True


@pytest.mark.parametrize("url", [
    "https://x.com/app.deb", "https://x.com/app.rpm", "https://x.com/App.AppImage",
    "https://x.com/setup.exe", "https://x.com/app.dmg", "https://x.com/a.tar.gz",
])
def test_installer_urls_are_not_web_apps(url):
    assert swm.is_installer_url(url) is True
    assert swm.looks_like_web_app("someapp", url) is False


def test_real_package_is_not_a_web_app():
    assert swm.looks_like_web_app("htop") is False
    assert swm.looks_like_web_app("firefox") is False


def test_install_youtube_never_proposes_apt(soft, recorder):
    """The exact transcript call."""
    out = swm.software_manager({"action": "install", "name": "youtube",
                                "url": "https://www.youtube.com"})
    assert "apt-get install" not in out
    assert "website" in out.lower()
    assert "launcher" in out.lower()
    assert recorder == []


def test_install_youtube_confirmed_makes_launcher(soft, recorder):
    out = swm.software_manager({"action": "install", "name": "youtube",
                                "url": "https://www.youtube.com",
                                "confirm": "true"})
    assert "applications menu" in out
    entries = list((soft / ".local" / "share" / "applications").glob("*.desktop"))
    assert len(entries) == 1
    text = entries[0].read_text()
    assert "youtube.com" in text and "[Desktop Entry]" in text
    assert recorder == []          # no package manager involved


def test_webapp_action(soft):
    out = swm.software_manager({"action": "webapp", "name": "youtube"})
    assert "applications menu" in out
    assert "youtube.com" in out


def test_webapp_with_custom_url(soft):
    out = swm.software_manager({"action": "webapp", "name": "My Portal",
                                "url": "portal.example.com"})
    assert "https://portal.example.com" in out


def test_webapp_without_target(soft):
    assert "Which site" in swm.software_manager({"action": "webapp"})


def test_desktop_entry_uses_app_window(monkeypatch):
    monkeypatch.setattr(swm.shutil, "which",
                        lambda n: "/usr/bin/chromium" if n == "chromium" else None)
    entry = swm.desktop_entry("youtube", "https://www.youtube.com")
    assert "--app=https://www.youtube.com" in entry
    assert "Terminal=false" in entry


def test_desktop_entry_falls_back_to_xdg_open(monkeypatch):
    monkeypatch.setattr(swm.shutil, "which", lambda n: None)
    assert "xdg-open" in swm.desktop_entry("x", "https://x.com")


def test_launcher_write_failure_is_reported(soft, monkeypatch):
    def boom(*a, **k):
        raise OSError("read-only home")
    monkeypatch.setattr(swm.Path, "mkdir", boom)
    out = swm.software_manager({"action": "webapp", "name": "youtube"})
    assert "Could not create" in out


# ── package existence ─────────────────────────────────────────────────────

def test_package_exists_false_on_apt_miss(monkeypatch):
    monkeypatch.setattr(swm, "run_captured", lambda cmd, timeout=0: {
        "ok": False, "output": "E: No packages found"})
    assert swm.package_exists("youtube", "apt-get") is False


def test_package_exists_true_on_hit(monkeypatch):
    monkeypatch.setattr(swm, "run_captured", lambda cmd, timeout=0: {
        "ok": True, "output": "Package: htop\nVersion: 3.2.2"})
    assert swm.package_exists("htop", "apt-get") is True


def test_package_exists_unknown_does_not_block(monkeypatch):
    monkeypatch.setattr(swm, "run_captured", lambda cmd, timeout=0: {
        "ok": True, "output": "(no output)"})
    assert swm.package_exists("htop", "apt-get") is None


def test_package_exists_unknown_manager():
    assert swm.package_exists("x", "nosuchmgr") is None


def test_package_exists_probe_exception_is_unknown(monkeypatch):
    def boom(cmd, timeout=0):
        raise RuntimeError("offline")
    monkeypatch.setattr(swm, "run_captured", boom)
    assert swm.package_exists("x", "apt-get") is None


def test_missing_package_is_not_installed(soft, recorder, monkeypatch):
    monkeypatch.setattr(swm, "package_exists", lambda n, m, runner=None: False)
    out = swm.software_manager({"action": "install", "name": "nosuchpkg",
                                "confirm": "true"})
    assert "isn't in the" in out
    assert "software search nosuchpkg" in out
    assert recorder == []


def test_missing_package_suggests_vendor_page(soft, recorder, monkeypatch):
    monkeypatch.setattr(swm, "package_exists", lambda n, m, runner=None: False)
    out = swm.software_manager({"action": "install", "name": "vscode",
                                "confirm": "true"})
    assert "visualstudio.com" in out


def test_unknown_existence_still_allows_install(soft, recorder, monkeypatch):
    monkeypatch.setattr(swm, "package_exists", lambda n, m, runner=None: None)
    monkeypatch.setattr(swm, "sudo_state", lambda cmd: "ok")
    out = swm.software_manager({"action": "install", "name": "htop",
                                "confirm": "true"})
    assert "apt-get install" in out


# ── BUG 3: "Installed (0 shown):" with no explanation ─────────────────────

def test_installed_filter_no_match_explains(soft, monkeypatch):
    monkeypatch.setattr(swm, "run_captured", lambda cmd, timeout=0: {
        "output": "ii firefox 121.0\nii vim 9.1"})
    out = swm.software_manager({"action": "installed", "filter": "youtube"})
    assert "Nothing installed matches 'youtube'" in out
    assert "2 packages checked" in out
    assert "website" in out.lower()


def test_installed_no_match_suggests_search(soft, monkeypatch):
    monkeypatch.setattr(swm, "run_captured", lambda cmd, timeout=0: {
        "output": "ii firefox 121.0"})
    out = swm.software_manager({"action": "installed", "filter": "nosuchthing"})
    assert "software search nosuchthing" in out


def test_installed_no_match_with_vendor_page(soft, monkeypatch):
    monkeypatch.setattr(swm, "run_captured", lambda cmd, timeout=0: {
        "output": "ii firefox 121.0"})
    out = swm.software_manager({"action": "installed", "filter": "chrome"})
    assert "google.com/chrome" in out


def test_installed_empty_list_is_honest(soft, monkeypatch):
    monkeypatch.setattr(swm, "run_captured", lambda cmd, timeout=0: {"output": ""})
    out = swm.software_manager({"action": "installed"})
    assert "Could not read" in out


def test_installed_match_still_lists(soft, monkeypatch):
    monkeypatch.setattr(swm, "run_captured", lambda cmd, timeout=0: {
        "output": "ii firefox 121.0\nii vim 9.1"})
    out = swm.software_manager({"action": "installed", "filter": "firefox"})
    assert "firefox" in out and "vim" not in out


# ── BUG 4: sudo prompt hung, then the 30s cap killed apt ──────────────────

def test_needs_root_detection():
    assert swm.needs_root("sudo apt-get upgrade") is True
    assert swm.needs_root("apt-get install htop") is True
    assert swm.needs_root("ls -la") is False


def test_sudo_state_unnecessary_for_plain_command():
    assert swm.sudo_state("ls -la") == "unnecessary"


def test_sudo_state_password_when_probe_fails(monkeypatch):
    monkeypatch.setattr(swm.shutil, "which", lambda n: "/usr/bin/sudo")
    monkeypatch.setattr(swm.os, "geteuid", lambda: 1000, raising=False)
    assert swm.sudo_state("sudo apt-get upgrade",
                          runner=lambda c, timeout=0: {"ok": False}) == "password"


def test_sudo_state_ok_when_probe_succeeds(monkeypatch):
    monkeypatch.setattr(swm.shutil, "which", lambda n: "/usr/bin/sudo")
    monkeypatch.setattr(swm.os, "geteuid", lambda: 1000, raising=False)
    assert swm.sudo_state("sudo apt-get upgrade",
                          runner=lambda c, timeout=0: {"ok": True}) == "ok"


def test_sudo_state_missing(monkeypatch):
    monkeypatch.setattr(swm.shutil, "which", lambda n: None)
    assert swm.sudo_state("sudo ls") == "missing"


def test_password_needing_update_goes_to_terminal(soft, recorder, monkeypatch):
    monkeypatch.setattr(swm, "sudo_state", lambda cmd: "password")
    monkeypatch.setattr(swm, "find_terminal", lambda: "konsole")
    out = swm.software_manager({"action": "update", "confirm": "true"})
    assert "sudo password" in out
    assert "Opened konsole" in out
    # It must NOT have tried to run apt captured.
    assert not any("apt-get" in " ".join(c) for c in recorder)


def test_missing_sudo_is_explained(soft, recorder, monkeypatch):
    monkeypatch.setattr(swm, "sudo_state", lambda cmd: "missing")
    out = swm.software_manager({"action": "update", "confirm": "true"})
    assert "sudo" in out and "root" in out


@pytest.mark.parametrize("command,expected", [
    ("sudo apt-get update && sudo apt-get upgrade -y", cc.LONG_TIMEOUT_S),
    ("apt-get install htop", cc.LONG_TIMEOUT_S),
    ("dnf upgrade -y", cc.LONG_TIMEOUT_S),
    ("pacman -Syu", cc.LONG_TIMEOUT_S),
    ("pip install requests", cc.LONG_TIMEOUT_S),
    ("npm install", cc.LONG_TIMEOUT_S),
    ("python -m playwright install chromium", cc.LONG_TIMEOUT_S),
    ("docker build .", cc.LONG_TIMEOUT_S),
    ("git clone https://github.com/x/y", cc.LONG_TIMEOUT_S),
    ("make -j8", cc.LONG_TIMEOUT_S),
    ("ls -la", 30),
    ("echo hello", 30),
    ("cat /etc/os-release", 30),
])
def test_long_commands_get_a_long_timeout(command, expected):
    assert cc.suggested_timeout(command) == expected


def test_apt_upgrade_is_not_capped_at_30():
    """The literal command from the transcript."""
    assert cc.suggested_timeout(
        "sudo apt-get update && sudo apt-get upgrade -y") >= 600


def test_computer_control_uses_suggested_timeout(monkeypatch):
    seen = {}

    def fake(command, timeout=30):
        seen["timeout"] = timeout
        return "done"
    monkeypatch.setattr(cc, "_run_shell_command", fake)
    monkeypatch.setattr(cc.shutil, "which", lambda n: None)
    cc.computer_control({"action": "run_command",
                         "command": "apt-get upgrade -y"})
    assert seen["timeout"] == cc.LONG_TIMEOUT_S


def test_computer_control_respects_explicit_timeout(monkeypatch):
    seen = {}

    def fake(command, timeout=30):
        seen["timeout"] = timeout
        return "done"
    monkeypatch.setattr(cc, "_run_shell_command", fake)
    monkeypatch.setattr(cc.shutil, "which", lambda n: None)
    cc.computer_control({"action": "run_command", "command": "ls", "timeout": 12})
    assert seen["timeout"] == 12


def test_computer_control_clamps_absurd_timeout(monkeypatch):
    seen = {}

    def fake(command, timeout=30):
        seen["timeout"] = timeout
        return "done"
    monkeypatch.setattr(cc, "_run_shell_command", fake)
    monkeypatch.setattr(cc.shutil, "which", lambda n: None)
    cc.computer_control({"action": "run_command", "command": "ls", "timeout": 999999})
    assert seen["timeout"] == 3600


def test_computer_control_bad_timeout_falls_back(monkeypatch):
    seen = {}

    def fake(command, timeout=30):
        seen["timeout"] = timeout
        return "done"
    monkeypatch.setattr(cc, "_run_shell_command", fake)
    monkeypatch.setattr(cc.shutil, "which", lambda n: None)
    cc.computer_control({"action": "run_command", "command": "ls", "timeout": "abc"})
    assert seen["timeout"] == 30


def test_computer_control_refuses_hidden_sudo_prompt(monkeypatch):
    monkeypatch.setattr(cc.shutil, "which",
                        lambda n: "/usr/bin/sudo" if n == "sudo" else None)

    class P:
        returncode = 1
    monkeypatch.setattr(cc.subprocess, "run", lambda *a, **k: P())
    called = []
    monkeypatch.setattr(cc, "_run_shell_command",
                        lambda *a, **k: called.append(a) or "ran")
    out = cc.computer_control({"action": "run_command",
                               "command": "sudo apt-get upgrade -y"})
    assert "sudo password" in out
    assert called == []


def test_computer_control_runs_sudo_when_passwordless(monkeypatch):
    monkeypatch.setattr(cc.shutil, "which",
                        lambda n: "/usr/bin/sudo" if n == "sudo" else None)

    class P:
        returncode = 0
    monkeypatch.setattr(cc.subprocess, "run", lambda *a, **k: P())
    monkeypatch.setattr(cc, "_run_shell_command", lambda *a, **k: "upgraded")
    out = cc.computer_control({"action": "run_command",
                               "command": "sudo apt-get upgrade -y"})
    assert out == "upgraded"


# ── BUG 5: the console preview cut words in half ──────────────────────────

def test_log_preview_does_not_cut_mid_word():
    src = (ROOT / "main.py").read_text(encoding="utf-8")
    assert 'result_str[:80]' not in src
    block = src.split('[JARVIS] 📤', 1)[0][-500:]
    assert 'rsplit(" ", 1)[0]' in block
    assert "…" in block


def test_preview_logic_keeps_whole_words():
    text = "📋 I would run:\n  sudo apt-get upgrade -y\n  ⚠️ runs as root"
    preview = " ".join(text.split())
    if len(preview) > 40:
        preview = preview[:40].rsplit(" ", 1)[0] + " …"
    assert not preview.rstrip(" …").endswith("roo")


# ── structural guarantees ─────────────────────────────────────────────────

def test_no_new_module_level_third_party_imports():
    for rel in ("actions/software_manager.py", "actions/computer_control.py"):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        banned = {"requests", "psutil", "pyautogui", "PyQt6", "playwright"}
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in banned, rel


def test_blocklist_still_wins_over_confirm(soft, recorder):
    out = swm.software_manager({"action": "run", "command": "rm -rf /",
                                "confirm": "PHANTOM CONFIRMED"})
    assert "won't run" in out
    assert recorder == []


def test_webapp_path_cannot_smuggle_a_shell_command(soft, recorder):
    out = swm.software_manager({"action": "webapp", "name": "x; rm -rf /",
                                "url": "https://x.com"})
    assert recorder == []
    entries = list((soft / ".local" / "share" / "applications").glob("*.desktop"))
    assert len(entries) == 1
    assert "rm -rf" not in entries[0].name
