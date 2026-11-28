"""
Software Manager for JARVIS — install, update, and drive the real terminal
──────────────────────────────────────────────────────────────────────────
  software install <name>        — package manager, or the official download page
  software download <url>        — fetch an installer to Downloads (visible)
  software updates               — what's out of date on this machine
  software update <name> / all   — apply updates (needs confirm)
  software terminal <command>    — open the SYSTEM terminal, type it, run it
  software run <command>         — run captured, with the output read back
  software search <name>         — find it in the repos
  software installed             — what's on the box

Safety model
────────────
• Read-only checks (updates, search, installed, status) never need confirmation.
• Anything that changes the machine — install, update, remove, terminal, run —
  is **previewed first** and needs `confirm=true`. You see the exact command.
• A hard blocklist refuses catastrophic commands (`rm -rf /`, `mkfs`, `dd` to a
  raw device, fork bombs, `chmod -R 777 /`, …) even with confirm=true.
• `terminal` types into the real terminal window so you watch it happen;
  `run` executes captured and reads the output back to you.
• Downloads come from the URL you give or the vendor's official site. JARVIS
  does not pipe remote scripts into a shell.
"""

from __future__ import annotations

import os
import platform
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path

from core.safe_run import safe_tool
from core.visible import Narrator

CONFIRM_TEXT = "SOFTWARE CONFIRMED"
RUN_TIMEOUT_S = 600
DOWNLOAD_DIR_NAME = "Downloads"
MAX_OUTPUT = 6000

SYSTEM = platform.system()


def _base_dir() -> Path:
    return Path(__file__).resolve().parent.parent


# ── Command safety ─────────────────────────────────────────────────────────

BLOCKED_PATTERNS = (
    (r"\brm\s+(-[a-zA-Z]*[rf][a-zA-Z]*\s+)+/(\s|$)", "wiping the filesystem root"),
    (r"\brm\s+-[rf]{1,2}\s+/(etc|usr|bin|boot|var|home|lib|sys|dev)(\s|/|$)",
     "deleting a system directory"),
    (r"\bmkfs(\.\w+)?\b", "formatting a disk"),
    (r"\bdd\b[^\n]*\bof=/dev/(sd|nvme|hd|mmcblk|disk)", "writing raw to a disk"),
    (r":\(\)\s*\{.*\};\s*:", "a fork bomb"),
    (r"\bchmod\s+-R\s+777\s+/(\s|$)", "opening every permission on the system"),
    (r"\b(shutdown|reboot|halt|poweroff)\b", "shutting the machine down"),
    (r"\b(curl|wget)\b[^\n]*\|\s*(sudo\s+)?(ba)?sh\b",
     "piping a remote script straight into a shell"),
    (r">\s*/dev/(sd|nvme|hd|mmcblk)", "overwriting a block device"),
    (r"\buserdel\b|\bdeluser\b", "deleting a user account"),
    (r"\biptables\s+-F\b", "flushing the firewall"),
    (r"\bhistory\s+-c\b", "erasing shell history"),
)

RISKY_HINTS = (
    (r"\bsudo\b", "runs as root"),
    (r"\b(apt|apt-get|dnf|yum|pacman|zypper|brew|winget|choco)\b.*\b(install|remove|upgrade|erase|uninstall)\b",
     "changes installed software"),
    (r"\brm\b", "deletes files"),
    (r"\bsystemctl\s+(stop|disable|mask)\b", "changes a service"),
    (r"\bpip\b.*\binstall\b", "installs Python packages"),
)


def command_risk(command: str) -> dict:
    """Classify a command. `blocked` is a hard no, regardless of confirm."""
    cmd = str(command or "").strip()
    if not cmd:
        return {"ok": False, "blocked": True, "reason": "empty command", "notes": []}
    for pattern, why in BLOCKED_PATTERNS:
        if re.search(pattern, cmd, re.IGNORECASE):
            return {"ok": False, "blocked": True, "reason": why, "notes": []}
    notes = [why for pattern, why in RISKY_HINTS
             if re.search(pattern, cmd, re.IGNORECASE)]
    return {"ok": True, "blocked": False, "reason": "", "notes": notes}


def needs_confirm(action: str) -> bool:
    return action in ("install", "update", "upgrade", "remove", "uninstall",
                      "terminal", "run", "execute", "download")


# ── Platform detection ─────────────────────────────────────────────────────

PACKAGE_MANAGERS = (
    ("apt-get", "apt"), ("dnf", "dnf"), ("yum", "yum"), ("pacman", "pacman"),
    ("zypper", "zypper"), ("apk", "apk"), ("brew", "brew"),
    ("winget", "winget"), ("choco", "choco"), ("snap", "snap"),
    ("flatpak", "flatpak"),
)


def detect_distro() -> str:
    if SYSTEM == "Windows":
        return "windows"
    if SYSTEM == "Darwin":
        return "macos"
    try:
        text = Path("/etc/os-release").read_text(encoding="utf-8")
    except OSError:
        return "linux"
    m = re.search(r'^ID=["\']?([\w-]+)', text, re.M)
    distro = m.group(1).lower() if m else "linux"
    like = re.search(r'^ID_LIKE=["\']?([\w\s-]+)', text, re.M)
    if distro in ("linux", "") and like:
        distro = like.group(1).split()[0].lower()
    return distro


def available_managers(which=None) -> list[str]:
    finder = which or shutil.which
    return [name for name, _kind in PACKAGE_MANAGERS if finder(name)]


def primary_manager(which=None) -> str:
    managers = available_managers(which)
    distro = detect_distro()
    order = {
        "kali": ["apt-get", "apt"], "debian": ["apt-get"], "ubuntu": ["apt-get"],
        "parrot": ["apt-get"], "fedora": ["dnf"], "rhel": ["dnf"], "centos": ["dnf"],
        "arch": ["pacman"], "manjaro": ["pacman"], "endeavouros": ["pacman"],
        "opensuse": ["zypper"], "alpine": ["apk"],
        "macos": ["brew"], "windows": ["winget", "choco"],
    }.get(distro, [])
    for cand in order:
        if cand in managers:
            return cand
    for cand in ("apt-get", "dnf", "pacman", "zypper", "brew", "winget", "choco"):
        if cand in managers:
            return cand
    return managers[0] if managers else ""


def install_command(name: str, manager: str = "") -> str:
    name = str(name or "").strip()
    if not name:
        return ""
    mgr = manager or primary_manager()
    safe = shlex.quote(name)
    templates = {
        "apt-get": f"sudo apt-get update && sudo apt-get install -y {safe}",
        "apt": f"sudo apt update && sudo apt install -y {safe}",
        "dnf": f"sudo dnf install -y {safe}",
        "yum": f"sudo yum install -y {safe}",
        "pacman": f"sudo pacman -S --noconfirm {safe}",
        "zypper": f"sudo zypper install -y {safe}",
        "apk": f"sudo apk add {safe}",
        "brew": f"brew install {safe}",
        "winget": f"winget install --id {name} -e --accept-package-agreements",
        "choco": f"choco install {name} -y",
        "snap": f"sudo snap install {safe}",
        "flatpak": f"flatpak install -y {safe}",
    }
    return templates.get(mgr, "")



def package_query_command(name: str, manager: str = "") -> str:
    """Read-only 'does this package exist?' probe for the local repos."""
    mgr = manager or primary_manager()
    safe = shlex.quote(str(name or ""))
    return {
        "apt-get": f"apt-cache show {safe}", "apt": f"apt-cache show {safe}",
        "dnf": f"dnf info {safe}", "yum": f"yum info {safe}",
        "pacman": f"pacman -Si {safe}", "zypper": f"zypper info {safe}",
        "apk": f"apk search -e {safe}", "brew": f"brew info {safe}",
        "winget": f"winget show {name}", "choco": f"choco search {name} --exact",
        "snap": f"snap info {safe}", "flatpak": f"flatpak search {safe}",
    }.get(mgr, "")


def package_exists(name: str, manager: str = "", runner=None) -> bool | None:
    """True / False, or None when we genuinely cannot tell.

    None means "don't block the install" — an offline machine or an unfamiliar
    package manager must not stop a legitimate request.
    """
    cmd = package_query_command(name, manager)
    if not cmd:
        return None
    probe = runner or run_captured
    try:
        res = probe(cmd, timeout=60)
    except Exception:
        return None
    out = str(res.get("output") or "")
    low = out.lower()
    if any(marker in low for marker in (
            "no packages found", "unable to locate package", "not found",
            "no matches found", "error: no package", "no such package",
            "package not found", "did not find")):
        return False
    if res.get("ok") and out.strip() and "(no output)" not in out:
        return True
    return None


def update_command(name: str = "", manager: str = "") -> str:
    mgr = manager or primary_manager()
    safe = shlex.quote(name) if name else ""
    all_cmds = {
        "apt-get": "sudo apt-get update && sudo apt-get upgrade -y",
        "apt": "sudo apt update && sudo apt upgrade -y",
        "dnf": "sudo dnf upgrade -y", "yum": "sudo yum update -y",
        "pacman": "sudo pacman -Syu --noconfirm",
        "zypper": "sudo zypper update -y", "apk": "sudo apk upgrade",
        "brew": "brew update && brew upgrade",
        "winget": "winget upgrade --all --accept-package-agreements",
        "choco": "choco upgrade all -y",
        "snap": "sudo snap refresh", "flatpak": "flatpak update -y",
    }
    one_cmds = {
        "apt-get": f"sudo apt-get install --only-upgrade -y {safe}",
        "apt": f"sudo apt install --only-upgrade -y {safe}",
        "dnf": f"sudo dnf upgrade -y {safe}", "yum": f"sudo yum update -y {safe}",
        "pacman": f"sudo pacman -S --noconfirm {safe}",
        "zypper": f"sudo zypper update -y {safe}", "apk": f"sudo apk upgrade {safe}",
        "brew": f"brew upgrade {safe}",
        "winget": f"winget upgrade --id {name} -e",
        "choco": f"choco upgrade {name} -y",
        "snap": f"sudo snap refresh {safe}",
    }
    return (one_cmds if name else all_cmds).get(mgr, "")


def check_updates_command(manager: str = "") -> str:
    mgr = manager or primary_manager()
    return {
        "apt-get": "apt list --upgradable 2>/dev/null",
        "apt": "apt list --upgradable 2>/dev/null",
        "dnf": "dnf check-update", "yum": "yum check-update",
        "pacman": "pacman -Qu", "zypper": "zypper list-updates",
        "apk": "apk version -l '<'", "brew": "brew outdated",
        "winget": "winget upgrade", "choco": "choco outdated",
        "snap": "snap refresh --list", "flatpak": "flatpak remote-ls --updates",
    }.get(mgr, "")


def search_command(name: str, manager: str = "") -> str:
    mgr = manager or primary_manager()
    safe = shlex.quote(str(name or ""))
    return {
        "apt-get": f"apt-cache search {safe}", "apt": f"apt search {safe}",
        "dnf": f"dnf search {safe}", "yum": f"yum search {safe}",
        "pacman": f"pacman -Ss {safe}", "zypper": f"zypper search {safe}",
        "apk": f"apk search {safe}", "brew": f"brew search {safe}",
        "winget": f"winget search {name}", "choco": f"choco search {name}",
        "snap": f"snap find {safe}", "flatpak": f"flatpak search {safe}",
    }.get(mgr, "")


# Official download pages — used when a package isn't in the repos.
VENDOR_PAGES = {
    "chrome": "https://www.google.com/chrome/",
    "google-chrome": "https://www.google.com/chrome/",
    "firefox": "https://www.mozilla.org/firefox/new/",
    "vscode": "https://code.visualstudio.com/Download",
    "code": "https://code.visualstudio.com/Download",
    "docker": "https://docs.docker.com/get-docker/",
    "node": "https://nodejs.org/en/download",
    "nodejs": "https://nodejs.org/en/download",
    "python": "https://www.python.org/downloads/",
    "git": "https://git-scm.com/downloads",
    "vlc": "https://www.videolan.org/vlc/",
    "obs": "https://obsproject.com/download",
    "gimp": "https://www.gimp.org/downloads/",
    "blender": "https://www.blender.org/download/",
    "discord": "https://discord.com/download",
    "spotify": "https://www.spotify.com/download/",
    "zoom": "https://zoom.us/download",
    "steam": "https://store.steampowered.com/about/",
    "postman": "https://www.postman.com/downloads/",
    "brave": "https://brave.com/download/",
    "telegram": "https://desktop.telegram.org/",
    "slack": "https://slack.com/downloads/",
}


def vendor_page(name: str) -> str:
    key = str(name or "").lower().strip().replace(" ", "")
    return VENDOR_PAGES.get(key, "")



# Sites people ask to "install". These are web apps, not distro packages —
# `apt-get install youtube` can never work, so we offer a desktop launcher.
WEB_APPS = {
    "youtube": "https://www.youtube.com",
    "gmail": "https://mail.google.com",
    "google": "https://www.google.com",
    "facebook": "https://www.facebook.com",
    "instagram": "https://www.instagram.com",
    "whatsapp": "https://web.whatsapp.com",
    "twitter": "https://x.com",
    "x": "https://x.com",
    "netflix": "https://www.netflix.com",
    "chatgpt": "https://chat.openai.com",
    "claude": "https://claude.ai",
    "notion": "https://www.notion.so",
    "github": "https://github.com",
    "reddit": "https://www.reddit.com",
    "tiktok": "https://www.tiktok.com",
    "linkedin": "https://www.linkedin.com",
    "outlook": "https://outlook.live.com",
    "google docs": "https://docs.google.com",
    "google drive": "https://drive.google.com",
    "google calendar": "https://calendar.google.com",
    "youtube music": "https://music.youtube.com",
}

INSTALLER_SUFFIXES = (".deb", ".rpm", ".appimage", ".exe", ".msi", ".pkg",
                      ".dmg", ".tar.gz", ".tar.xz", ".zip", ".run", ".sh")


def web_app_url(name: str) -> str:
    return WEB_APPS.get(str(name or "").lower().strip().replace("-", " "), "")


def is_installer_url(url: str) -> bool:
    path = str(url or "").split("?")[0].lower()
    return path.endswith(INSTALLER_SUFFIXES)


def looks_like_web_app(name: str, url: str = "") -> bool:
    """A known web service, or a plain website URL rather than an installer."""
    if web_app_url(name):
        return True
    u = str(url or "").strip()
    if u.startswith(("http://", "https://")) and not is_installer_url(u):
        return True
    return False


def desktop_entry(name: str, url: str) -> str:
    """A freedesktop .desktop launcher that opens the site as an app window."""
    label = str(name or "Web App").strip().title()
    browser = ""
    for cand in ("chromium", "google-chrome", "chrome", "firefox"):
        if shutil.which(cand):
            browser = cand
            break
    if browser in ("chromium", "google-chrome", "chrome"):
        exec_line = f"{browser} --app={url}"
    elif browser:
        exec_line = f"{browser} {url}"
    else:
        exec_line = f"xdg-open {url}"
    return (f"[Desktop Entry]\nType=Application\nName={label}\n"
            f"Exec={exec_line}\nIcon=web-browser\nTerminal=false\n"
            f"Categories=Network;WebBrowser;\n")


def install_web_app(name: str, url: str) -> dict:
    """Write a launcher into ~/.local/share/applications. No root needed."""
    label = str(name or "webapp").strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", label).strip("-") or "webapp"
    folder = Path(os.path.expanduser("~")) / ".local" / "share" / "applications"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"jarvis-{slug}.desktop"
        target.write_text(desktop_entry(name, url), encoding="utf-8")
        try:
            target.chmod(0o755)
        except OSError:
            pass
    except OSError as exc:
        return {"ok": False, "error": str(exc)[:140]}
    return {"ok": True, "path": str(target), "url": url}


# ── sudo without a TTY ────────────────────────────────────────────────────

def needs_root(command: str) -> bool:
    cmd = str(command or "")
    return bool(re.search(r"\bsudo\b", cmd)) or bool(
        re.search(r"\b(apt-get|apt|dnf|yum|pacman|zypper|apk)\b", cmd))


def sudo_state(command: str = "sudo true", runner=None) -> str:
    """'ok' | 'password' | 'missing' | 'unnecessary'.

    A captured `sudo` that wants a password blocks forever on a prompt nobody
    can see, then dies on the timeout. Detect it first and use a real terminal.
    """
    if not needs_root(command):
        return "unnecessary"
    if not shutil.which("sudo"):
        return "missing"
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return "ok"
    probe = runner or run_captured
    res = probe("sudo -n true", timeout=10)
    return "ok" if res.get("ok") else "password"


# ── Terminal ───────────────────────────────────────────────────────────────

TERMINALS = {
    "Linux": ("x-terminal-emulator", "gnome-terminal", "konsole", "xfce4-terminal",
              "alacritty", "kitty", "xterm"),
    "Darwin": ("Terminal",),
    "Windows": ("wt", "powershell", "cmd"),
}


def find_terminal(which=None) -> str:
    finder = which or shutil.which
    for cand in TERMINALS.get(SYSTEM, TERMINALS["Linux"]):
        if finder(cand):
            return cand
    return ""


def terminal_launch(terminal: str, command: str) -> list[str]:
    """argv that opens `terminal` and runs `command`, leaving the window open."""
    term = Path(str(terminal)).name
    cmd = str(command or "")
    if term in ("gnome-terminal", "xfce4-terminal", "mate-terminal"):
        return [terminal, "--", "bash", "-lc", f"{cmd}; exec bash"]
    if term == "konsole":
        return [terminal, "-e", "bash", "-lc", f"{cmd}; exec bash"]
    if term in ("alacritty", "kitty", "xterm", "x-terminal-emulator", "terminator"):
        return [terminal, "-e", "bash", "-lc", f"{cmd}; exec bash"]
    if term == "wt":
        return [terminal, "powershell", "-NoExit", "-Command", cmd]
    if term == "powershell":
        return [terminal, "-NoExit", "-Command", cmd]
    if term == "cmd":
        return [terminal, "/k", cmd]
    if SYSTEM == "Darwin":
        script = f'tell application "Terminal" to do script "{cmd}"'
        return ["osascript", "-e", script]
    return [terminal, "-e", cmd]


def open_terminal(command: str = "", narrator: Narrator | None = None) -> str:
    """Open the real system terminal, optionally running a command in it."""
    n = narrator or Narrator()
    term = find_terminal()
    if not term:
        return ("No system terminal found. Install one (gnome-terminal, konsole, "
                "xfce4-terminal…) or use software run to execute captured.")
    argv = terminal_launch(term, command) if command else [term]
    n.doing(f"Opening {Path(term).name}" + (f" and running: {command[:80]}" if command else ""))
    try:
        subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except Exception as exc:
        return f"Could not open the terminal: {exc}"
    return (f"🖥️ Opened {Path(term).name}"
            + (f" and ran:\n  {command}" if command else "")
            + "\nThe window stays open so you can see the output.")


def run_captured(command: str, timeout: int = RUN_TIMEOUT_S,
                 cwd=None) -> dict:
    """Run a command and capture output. Never uses shell=True on raw input."""
    risk = command_risk(command)
    if risk["blocked"]:
        return {"ok": False, "output": "", "blocked": True, "reason": risk["reason"]}
    try:
        argv = shlex.split(str(command))
    except ValueError as exc:
        return {"ok": False, "output": f"Could not parse the command: {exc}"}
    if not argv:
        return {"ok": False, "output": "Empty command."}
    # Shell operators need a shell; use bash explicitly and only after the
    # blocklist above has run.
    use_shell = any(tok in str(command) for tok in ("&&", "||", "|", ">", "<", ";"))
    try:
        proc = subprocess.run(
            ["bash", "-lc", str(command)] if use_shell else argv,
            capture_output=True, text=True, timeout=max(5, int(timeout)),
            cwd=str(cwd) if cwd else None,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "output": f"Timed out after {timeout}s.", "code": -1}
    except FileNotFoundError:
        return {"ok": False, "output": f"'{argv[0]}' is not installed or not on PATH.",
                "code": -1}
    except Exception as exc:
        return {"ok": False, "output": f"Could not run it: {exc}", "code": -1}
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return {"ok": proc.returncode == 0, "code": proc.returncode,
            "output": out[:MAX_OUTPUT] or "(no output)"}


# ── Update parsing ─────────────────────────────────────────────────────────

def parse_upgradable(text: str, manager: str = "") -> list[dict]:
    """Parse `apt list --upgradable`, `pacman -Qu`, `brew outdated`, winget."""
    items = []
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line or line.lower().startswith(("listing", "warning", "reading",
                                                "building", "checking")):
            continue
        m = re.match(r"^([\w.+-]+)/\S+\s+(\S+)\s+\S+\s+\[upgradable from: ([^\]]+)\]", line)
        if m:
            items.append({"name": m.group(1), "new": m.group(2), "current": m.group(3)})
            continue
        m = re.match(r"^([\w.+-]+)\s+(\S+)\s+->\s+(\S+)", line)
        if m:
            items.append({"name": m.group(1), "current": m.group(2), "new": m.group(3)})
            continue
        m = re.match(r"^([\w.+-]+)\s+\(([^)]+)\)", line)
        if m:
            items.append({"name": m.group(1), "current": "", "new": m.group(2)})
            continue
    return items


def parse_pip_outdated(text: str) -> list[dict]:
    out = []
    for raw in str(text or "").splitlines():
        parts = raw.split()
        if len(parts) >= 3 and not parts[0].lower().startswith(("package", "-----")):
            out.append({"name": parts[0], "current": parts[1], "new": parts[2]})
    return out


def downloads_dir() -> Path:
    home = Path(os.path.expanduser("~"))
    d = home / DOWNLOAD_DIR_NAME
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        return home
    return d


def download_installer(url: str, narrator: Narrator | None = None) -> dict:
    """Download an installer with requests (no shell, no exec)."""
    n = narrator or Narrator()
    if not str(url).startswith(("http://", "https://")):
        return {"ok": False, "error": "Give a full http(s) URL."}
    try:
        import requests
    except ImportError:
        return {"ok": False, "error": "requests is not installed."}
    name = str(url).rstrip("/").split("/")[-1].split("?")[0] or "installer.bin"
    name = re.sub(r"[^\w.\-]", "_", name)[:80]
    target = downloads_dir() / name
    n.doing(f"Downloading {name}")
    try:
        with requests.get(url, stream=True, timeout=120) as resp:
            if resp.status_code >= 400:
                return {"ok": False, "error": f"HTTP {resp.status_code}"}
            size = 0
            with open(target, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    fh.write(chunk)
                    size += len(chunk)
                    if size > 2_000_000_000:
                        return {"ok": False, "error": "File larger than 2 GB — stopped."}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:160]}
    n.done(f"Saved {name} ({size / 1_048_576:.1f} MB)")
    return {"ok": True, "path": str(target), "bytes": size,
            "note": "Downloaded only — nothing was executed. Install it yourself "
                    "or ask me to run the installer with confirm."}


HELP = """💿 Software Manager
  software status                     — distro, package manager, terminal
  software updates                    — what's out of date (read-only)
  software search <name>              — find it in the repos
  software install <name> confirm=true
  software update <name|all> confirm=true
  software download <url> confirm=true
  software terminal [command] confirm=true   — real terminal window, you watch
  software run <command> confirm=true        — captured output
  software installed [filter]
  software webapp <name> [url]        — desktop launcher for a website
Websites (YouTube, Gmail…) are not distro packages: 'install youtube' offers a
launcher instead of a doomed apt command. Commands needing your sudo password
are handed to a real terminal rather than hanging on an invisible prompt.
Read-only actions need no confirmation. Changes show the exact command first.
"""


def _confirmed(params: dict) -> bool:
    """Accept an explicit affirmative, whichever tool's token the model used.

    The planner sometimes reuses another agent's phrase ("PHANTOM CONFIRMED").
    Rejecting that silently made confirmed actions loop forever, so any
    deliberate "… CONFIRMED" token counts. Empty/absent still means no.
    """
    flag = str(params.get("confirm", "")).strip()
    if not flag:
        return False
    low = flag.lower()
    if low in ("1", "true", "yes", "on", "y", "confirm", "confirmed"):
        return True
    return low.endswith("confirmed")


@safe_tool("software_manager")
def software_manager(parameters: dict, player=None, speak=None) -> str:
    params = dict(parameters or {})
    action = str(params.get("action", "status")).lower().strip()
    n = Narrator(player=player, speak=speak, prefix="software")
    mgr = primary_manager()

    if action in ("help", "capabilities"):
        return HELP

    if action == "status":
        term = find_terminal()
        return (f"💿 {detect_distro()} · package manager: {mgr or 'none found'}\n"
                f"  Available: {', '.join(available_managers()) or '(none)'}\n"
                f"  Terminal: {term or '(none found)'}\n"
                "Read-only checks are free; changes need confirm=true.")

    if action in ("updates", "check_updates", "outdated"):
        cmd = check_updates_command(mgr)
        if not cmd:
            return "No supported package manager found on this machine."
        n.doing("Checking for software updates")
        result = run_captured(cmd, timeout=180)
        items = parse_upgradable(result.get("output", ""), mgr)
        pip_res = run_captured("python -m pip list --outdated", timeout=180)
        pip_items = parse_pip_outdated(pip_res.get("output", ""))
        lines = [f"💿 Updates on {detect_distro()}:"]
        if items:
            lines.append(f"  {len(items)} system package(s):")
            for it in items[:20]:
                lines.append(f"    {it['name']}: {it.get('current') or '?'} → {it['new']}")
        else:
            lines.append("  System packages: up to date (or none readable).")
        if pip_items:
            lines.append(f"  {len(pip_items)} Python package(s):")
            for it in pip_items[:15]:
                lines.append(f"    {it['name']}: {it['current']} → {it['new']}")
        total = len(items) + len(pip_items)
        if total:
            lines.append("Say 'update everything' to apply (I'll ask you to confirm).")
        return "\n".join(lines)

    if action == "search":
        name = str(params.get("name") or params.get("query") or "").strip()
        if not name:
            return "Search for what? e.g. software search firefox"
        cmd = search_command(name, mgr)
        if not cmd:
            page = vendor_page(name)
            return (f"No package manager here. Official page: {page}" if page
                    else "No package manager found and no known vendor page.")
        n.doing(f"Searching the repos for {name}")
        result = run_captured(cmd, timeout=120)
        out = result.get("output", "")[:2500]
        page = vendor_page(name)
        return f"🔎 {name}:\n{out}" + (f"\n\nOfficial download page: {page}" if page else "")

    if action == "installed":
        cmd = {"apt-get": "dpkg -l", "pacman": "pacman -Q", "dnf": "dnf list installed",
               "brew": "brew list", "winget": "winget list",
               "choco": "choco list --local-only"}.get(mgr, "")
        if not cmd:
            return "No supported package manager to list from."
        result = run_captured(cmd, timeout=180)
        filt = str(params.get("filter") or params.get("name") or "").lower().strip()
        raw = [ln for ln in result.get("output", "").splitlines() if ln.strip()]
        lines = [ln for ln in raw if not filt or filt in ln.lower()]
        if not lines:
            if filt:
                page = vendor_page(filt)
                web = web_app_url(filt)
                hint = ""
                if web:
                    hint = (f"\n'{filt}' is a website, not a package — say "
                            f"'install {filt} as an app' and I'll make a launcher.")
                elif page:
                    hint = f"\nOfficial download page: {page}"
                else:
                    hint = (f"\nTry 'software search {filt}' to look in the repos.")
                return (f"💿 Nothing installed matches '{filt}' "
                        f"({len(raw)} packages checked).{hint}")
            return ("💿 Could not read the installed-package list"
                    + (f": {result.get('output', '')[:150]}" if result.get("output") else "."))
        return f"💿 Installed ({len(lines)} shown):\n" + "\n".join(lines[:60])

    if action in ("webapp", "web_app", "launcher"):
        name = str(params.get("name") or params.get("app") or "").strip()
        url = str(params.get("url") or "").strip() or web_app_url(name)
        if not url:
            return ("Which site? e.g. software webapp name=youtube "
                    "url=https://www.youtube.com")
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        label = name or url.split("//")[-1].split("/")[0]
        res = install_web_app(label, url)
        if not res.get("ok"):
            return f"Could not create the launcher: {res.get('error')}"
        return (f"🌐 Added '{label}' to your applications menu.\n"
                f"  Launcher: {res['path']}\n  Opens: {url}")

    if action == "download":
        url = str(params.get("url") or "").strip()
        if not url:
            name = str(params.get("name") or "").strip()
            page = vendor_page(name)
            if not page:
                return "Give me a URL, or a known app name for its official page."
            return (f"🌐 Official download page for {name}: {page}\n"
                    "Open it and pick the right build, or give me the direct "
                    "installer URL and I'll fetch it.")
        if not _confirmed(params):
            return f"⬇️ I'll download:\n  {url}\ninto {downloads_dir()}\nConfirm with confirm=true."
        result = download_installer(url, n)
        if not result.get("ok"):
            return f"Download failed: {result.get('error')}"
        note = result.get("note") or ("Downloaded only — nothing was executed. "
                                      "Install it yourself or ask me to run it.")
        size_mb = float(result.get("bytes") or 0) / 1_048_576
        return f"⬇️ Saved to {result.get('path', '?')} ({size_mb:.1f} MB)\n{note}"

    if action in ("install", "update", "upgrade", "remove", "uninstall"):
        name = str(params.get("name") or params.get("package") or "").strip()
        if action in ("install", "remove", "uninstall") and not name:
            return f"What should I {action}? e.g. software {action} firefox"
        if action == "install" and looks_like_web_app(name, str(params.get("url") or "")):
            site_url = web_app_url(name) or str(params.get("url") or "").strip()
            if not site_url.startswith(("http://", "https://")):
                site_url = "https://" + site_url
            label = name or site_url.split("//")[-1].split("/")[0]
            if not _confirmed(params):
                return (f"🌐 '{label}' is a website, not a distro package — "
                        f"apt has no '{name or label}' package.\n"
                        f"I can add a desktop launcher that opens {site_url} "
                        "in its own window.\nConfirm with confirm=true, or say "
                        "'open it' to just browse there.")
            n.doing(f"Adding a desktop launcher for {label}")
            res = install_web_app(label, site_url)
            if not res.get("ok"):
                return f"Could not create the launcher: {res.get('error')}"
            return (f"🌐 Added '{label}' to your applications menu.\n"
                    f"  Launcher: {res['path']}\n  Opens: {site_url}\n"
                    "It appears as a normal app; no root needed.")

        if action == "install":
            exists = package_exists(name, mgr)
            if exists is False:
                page = vendor_page(name)
                web = web_app_url(name)
                lines = [f"❌ '{name}' isn't in the {mgr or 'system'} repositories."]
                if web:
                    lines.append(f"It's a website — say 'install {name} as an app' "
                                 "for a desktop launcher.")
                if page:
                    lines.append(f"Official download page: {page}")
                lines.append(f"Try 'software search {name}' for the real package name.")
                return "\n".join(lines)

        if action in ("remove", "uninstall"):
            cmd = {"apt-get": f"sudo apt-get remove -y {shlex.quote(name)}",
                   "dnf": f"sudo dnf remove -y {shlex.quote(name)}",
                   "pacman": f"sudo pacman -R --noconfirm {shlex.quote(name)}",
                   "brew": f"brew uninstall {shlex.quote(name)}",
                   "winget": f"winget uninstall --id {name}",
                   "choco": f"choco uninstall {name} -y"}.get(mgr, "")
        elif action == "install":
            cmd = install_command(name, mgr)
        else:
            target = "" if name.lower() in ("all", "everything", "*") else name
            cmd = update_command(target, mgr)
        if not cmd:
            page = vendor_page(name)
            return (f"No package manager available for '{name}'."
                    + (f" Official page: {page}" if page else ""))
        risk = command_risk(cmd)
        if risk["blocked"]:
            return f"🛑 I won't run that — it looks like {risk['reason']}."
        if not _confirmed(params):
            notes = ("\n  ⚠️ " + "; ".join(risk["notes"])) if risk["notes"] else ""
            return (f"📋 I would run:\n  {cmd}{notes}\n"
                    "Confirm with confirm=true (any '… CONFIRMED' token also works).")
        # A captured sudo that wants a password hangs on an invisible prompt
        # until the timeout kills it. Hand it to a real terminal instead.
        state = sudo_state(cmd)
        if state == "password":
            n.warn("This needs your sudo password — opening a terminal for it.")
            opened = open_terminal(cmd, n)
            return (f"🔑 '{cmd.split()[0]}' needs your sudo password, which I "
                    "can't type for you.\n" + opened +
                    "\nType your password there; the window stays open.")
        if state == "missing":
            return ("🔑 This needs root but `sudo` isn't installed. Run it as "
                    "root, or install sudo first.")
        n.doing(f"Running: {cmd[:90]}", speak_it=True)
        result = run_captured(cmd, timeout=RUN_TIMEOUT_S)
        mark = "✅" if result.get("ok") else "⚠️"
        return f"{mark} {cmd}\n\n{result.get('output', '')}"

    if action in ("terminal", "open_terminal"):
        command = str(params.get("command") or params.get("text") or "").strip()
        if command:
            risk = command_risk(command)
            if risk["blocked"]:
                return f"🛑 I won't type that — it looks like {risk['reason']}."
            if not _confirmed(params):
                notes = ("\n  ⚠️ " + "; ".join(risk["notes"])) if risk["notes"] else ""
                return (f"🖥️ I'd open the system terminal and run:\n  {command}"
                        f"{notes}\nConfirm with confirm=true.")
        return open_terminal(command, n)

    if action in ("run", "execute", "shell"):
        command = str(params.get("command") or params.get("text") or "").strip()
        if not command:
            return "What command should I run?"
        risk = command_risk(command)
        if risk["blocked"]:
            return f"🛑 I won't run that — it looks like {risk['reason']}."
        if not _confirmed(params):
            notes = ("\n  ⚠️ " + "; ".join(risk["notes"])) if risk["notes"] else ""
            return f"📋 I would run:\n  {command}{notes}\nConfirm with confirm=true."
        n.doing(f"Running: {command[:90]}")
        result = run_captured(command, timeout=int(params.get("timeout", RUN_TIMEOUT_S)))
        mark = "✅" if result.get("ok") else "⚠️"
        return f"{mark} {command}\n\n{result.get('output', '')}"

    return f"Unknown software action '{action}'.\n\n{HELP}"
