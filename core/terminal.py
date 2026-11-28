"""
Opening a REAL system terminal — properly
──────────────────────────────────────────
Three things used to break this, all silently:

1. **The candidate list was too short.** Kali ships **qterminal**; LXQt, MATE,
   XFCE, Tilix, Terminator, foot, wezterm and friends were never looked for, so
   `find_terminal()` returned nothing on a stock Kali box.
2. **`x-terminal-emulator` is a symlink.** Its *target* decides the argv style
   (`gnome-terminal` needs `--`, `qterminal` needs `-e`). Treating the symlink
   name as the terminal produced an argv the real binary rejects.
3. **No GUI environment and no verification.** Under `sudo`, DISPLAY /
   XAUTHORITY / DBUS point at root's (nonexistent) session, so the terminal
   exits instantly — and because stderr went to DEVNULL and nothing checked
   the child, we still claimed "Opened".

This module fixes all three: a wide candidate list, symlink resolution,
per-terminal argv, a session-correct environment, and a liveness check that
reports the real error instead of a false success.

Stdlib only. Nothing here executes a user command — it only opens a window.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

SYSTEM = __import__("platform").system()

# Ordered: the distro's alternatives symlink first, then desktop defaults,
# then the common independents. Kali's qterminal is deliberately near the top.
LINUX_TERMINALS = (
    "x-terminal-emulator",
    "qterminal",          # Kali / LXQt default
    "xfce4-terminal",     # XFCE (Kali's other flavour)
    "gnome-terminal",     # GNOME
    "konsole",            # KDE Plasma
    "mate-terminal",      # MATE
    "lxterminal",         # LXDE
    "tilix", "terminator",
    "alacritty", "kitty", "wezterm", "foot",
    "deepin-terminal", "sakura", "guake", "hyper",
    "xterm", "urxvt", "rxvt", "st", "eterm", "roxterm",
)

MAC_TERMINALS = ("Terminal", "iTerm", "Alacritty", "kitty", "wezterm")
WINDOWS_TERMINALS = ("wt", "powershell", "pwsh", "cmd")

# Extra places to look when PATH is stripped (sudo, systemd, cron).
EXTRA_BIN_DIRS = ("/usr/bin", "/bin", "/usr/local/bin", "/usr/sbin",
                  "/snap/bin", "/var/lib/flatpak/exports/bin")

# Which argv style each *resolved* binary wants.
DASH_DASH = {"gnome-terminal", "mate-terminal", "deepin-terminal", "roxterm"}
DASH_X = {"xfce4-terminal"}
DASH_E_MULTI = {"konsole", "qterminal", "lxterminal", "tilix", "alacritty",
                "xterm", "urxvt", "rxvt", "st", "sakura", "eterm", "kitty"}
DASH_E_SINGLE = {"terminator", "guake"}
NO_FLAG = {"foot", "wezterm"}

SETTLE_S = 0.8   # how long to wait before deciding the window survived

INSTALL_PACKAGES = {
    "apt-get": "xfce4-terminal", "apt": "xfce4-terminal",
    "dnf": "gnome-terminal", "yum": "gnome-terminal",
    "pacman": "alacritty", "zypper": "xfce4-terminal", "apk": "xfce4-terminal",
    "brew": "iterm2",
}


def candidates(system: str = "") -> tuple[str, ...]:
    sysname = system or SYSTEM
    if sysname == "Darwin":
        return MAC_TERMINALS
    if sysname == "Windows":
        return WINDOWS_TERMINALS
    return LINUX_TERMINALS


def resolve_name(path: str) -> str:
    """Follow symlinks so x-terminal-emulator reports its real binary."""
    try:
        return Path(path).resolve().name
    except (OSError, RuntimeError):
        return Path(str(path)).name


def find_terminal(which=None, system: str = "") -> str:
    """First installed terminal, as a usable path. '' when none exists."""
    finder = which or shutil.which
    for name in candidates(system):
        found = finder(name)
        if found:
            return found
    # PATH can be stripped under sudo/systemd — look in the usual places.
    # An explicit `which` is authoritative, so skip the scan in that case.
    if which is None and (system or SYSTEM) not in ("Darwin", "Windows"):
        for folder in EXTRA_BIN_DIRS:
            for name in candidates(system):
                path = Path(folder) / name
                try:
                    if path.exists() and os.access(path, os.X_OK):
                        return str(path)
                except OSError:
                    continue
    return ""


def installed_terminals(which=None, system: str = "") -> list[str]:
    finder = which or shutil.which
    return [n for n in candidates(system) if finder(n)]


def _shell_line(command: str) -> str:
    """Run the command, then keep the window open whatever the exit code."""
    return f"{command}; exec bash"


def terminal_argv(terminal: str, command: str = "", system: str = "") -> list[str]:
    """Correct argv for the *resolved* terminal binary."""
    sysname = system or SYSTEM
    real = resolve_name(terminal)
    cmd = str(command or "").strip()

    if real == "wt":
        return [terminal, "powershell", "-NoExit", "-Command", cmd] if cmd else [terminal]
    if real in ("powershell", "pwsh"):
        return [terminal, "-NoExit", "-Command", cmd] if cmd else [terminal]
    if real in ("cmd", "cmd.exe"):
        return [terminal, "/k", cmd] if cmd else [terminal]

    if sysname == "Darwin":
        if not cmd:
            return ["open", "-a", real if real != "Terminal" else "Terminal"]
        script = f'tell application "{real}" to do script {shlex.quote(cmd)}'
        return ["osascript", "-e", script]

    if not cmd:
        return [terminal]

    line = _shell_line(cmd)
    if real in DASH_DASH:
        return [terminal, "--", "bash", "-lc", line]
    if real in DASH_X:
        return [terminal, "-x", "bash", "-lc", line]
    if real in DASH_E_SINGLE:
        return [terminal, "-e", f"bash -lc {shlex.quote(line)}"]
    if real == "wezterm":
        return [terminal, "start", "--", "bash", "-lc", line]
    if real == "foot":
        return [terminal, "bash", "-lc", line]
    if real in DASH_E_MULTI:
        return [terminal, "-e", "bash", "-lc", line]
    # Unknown terminal: -e with a full argv is the most widely accepted form.
    return [terminal, "-e", "bash", "-lc", line]


def _session_ids(env: dict | None = None) -> tuple[int, str]:
    """The uid/home of the human owning the desktop, even under sudo."""
    e = env if env is not None else os.environ
    sudo_uid = e.get("SUDO_UID")
    if sudo_uid:
        try:
            uid = int(sudo_uid)
        except (TypeError, ValueError):
            uid = os.getuid() if hasattr(os, "getuid") else 0
        home = e.get("SUDO_HOME") or ""
        if not home:
            try:
                import pwd
                home = pwd.getpwuid(uid).pw_dir
            except Exception:
                home = str(Path.home())
        return uid, home
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return uid, str(Path.home())


def gui_env(env: dict | None = None, uid: int | None = None,
            home: str = "") -> dict:
    """An environment that can actually reach the user's X/Wayland session."""
    base = dict(env if env is not None else os.environ)
    detected_uid, detected_home = _session_ids(base)
    uid = detected_uid if uid is None else uid
    home = home or detected_home

    if not base.get("DISPLAY"):
        base["DISPLAY"] = ":0"
    if home:
        base.setdefault("HOME", home)

    runtime = f"/run/user/{uid}"
    if Path(runtime).is_dir():
        base["XDG_RUNTIME_DIR"] = runtime
        bus = Path(runtime) / "bus"
        if bus.exists():
            base["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"

    if not base.get("XAUTHORITY"):
        for cand in (Path(home) / ".Xauthority",
                     Path(runtime) / ".mutter-Xwaylandauth",
                     Path(runtime) / "xauth_0"):
            try:
                if cand.is_file():
                    base["XAUTHORITY"] = str(cand)
                    break
            except OSError:
                continue

    for var in ("SUDO_USER", "SUDO_UID", "SUDO_GID", "SUDO_HOME", "SUDO_COMMAND"):
        base.pop(var, None)
    return base


def install_hint(manager: str = "") -> str:
    pkg = INSTALL_PACKAGES.get(manager, "xfce4-terminal")
    if manager in ("apt-get", "apt"):
        return f"sudo {manager} install -y {pkg}"
    if manager == "pacman":
        return f"sudo pacman -S --noconfirm {pkg}"
    if manager in ("dnf", "yum", "zypper"):
        return f"sudo {manager} install -y {pkg}"
    if manager == "apk":
        return f"sudo apk add {pkg}"
    if manager == "brew":
        return f"brew install --cask {pkg}"
    return f"install a terminal emulator (e.g. {pkg}) with your package manager"


def launch(command: str = "", terminal: str = "", settle: float | None = None,
           popen=None, env: dict | None = None, sleeper=None) -> dict:
    """Open a terminal and verify it survived. Never claims a false success.

    Returns {ok, terminal, argv, pid, error, hint}.
    """
    sleep = sleeper or time.sleep
    settle = SETTLE_S if settle is None else settle
    term = terminal or find_terminal()
    if not term:
        return {"ok": False, "terminal": "", "argv": [], "pid": 0,
                "error": "No terminal emulator is installed.",
                "hint": install_hint(_detect_manager())}

    argv = terminal_argv(term, command)
    spawn = popen or subprocess.Popen
    err_file = None
    try:
        err_file = tempfile.TemporaryFile(mode="w+")
        proc = spawn(argv, stdout=subprocess.DEVNULL, stderr=err_file,
                     env=gui_env(env), start_new_session=True)
    except FileNotFoundError:
        if err_file:
            err_file.close()
        return {"ok": False, "terminal": term, "argv": argv, "pid": 0,
                "error": f"'{resolve_name(term)}' is not executable or not on PATH.",
                "hint": install_hint(_detect_manager())}
    except Exception as exc:
        if err_file:
            err_file.close()
        return {"ok": False, "terminal": term, "argv": argv, "pid": 0,
                "error": str(exc)[:200], "hint": ""}

    # Give it a moment: a terminal with a broken DISPLAY exits immediately.
    try:
        sleep(max(0.0, float(settle)))
    except Exception:
        pass

    code = None
    try:
        code = proc.poll()
    except Exception:
        pass

    if code is not None and code != 0:
        detail = ""
        try:
            err_file.seek(0)
            detail = err_file.read().strip()[:300]
        except Exception:
            pass
        finally:
            try:
                err_file.close()
            except Exception:
                pass
        hint = ""
        low = detail.lower()
        if "display" in low or "x authority" in low or "xauth" in low or "wayland" in low:
            hint = ("The terminal could not reach your desktop session. Run JARVIS "
                    "as your normal user (not through sudo), or export DISPLAY "
                    "and XAUTHORITY for your session.")
        elif "unknown option" in low or "unrecognized" in low or "usage:" in low:
            hint = (f"'{resolve_name(term)}' rejected the arguments. Try another "
                    "terminal, or report this so the argv style can be fixed.")
        return {"ok": False, "terminal": term, "argv": argv, "pid": 0,
                "error": detail or f"{resolve_name(term)} exited with code {code}.",
                "hint": hint}

    try:
        err_file.close()
    except Exception:
        pass
    return {"ok": True, "terminal": term, "argv": argv,
            "pid": getattr(proc, "pid", 0), "error": "", "hint": ""}


def _detect_manager() -> str:
    try:
        from actions.software_manager import primary_manager
        return primary_manager()
    except Exception:
        return ""


def diagnostics() -> str:
    """Explain exactly what is and isn't available — for 'why won't it open?'."""
    found = installed_terminals()
    chosen = find_terminal()
    env = gui_env()
    lines = ["🖥️ Terminal diagnostics"]
    lines.append(f"  Installed: {', '.join(found) or '(none found)'}")
    if chosen:
        lines.append(f"  Would use: {chosen} → {resolve_name(chosen)}")
        lines.append(f"  argv style: {' '.join(terminal_argv(chosen, 'echo hi')[:4])} …")
    else:
        lines.append(f"  ⚠️ No terminal emulator found. Fix: {install_hint(_detect_manager())}")
    lines.append(f"  DISPLAY={env.get('DISPLAY', '(unset)')}")
    lines.append(f"  XAUTHORITY={env.get('XAUTHORITY', '(unset)')}")
    lines.append(f"  XDG_RUNTIME_DIR={env.get('XDG_RUNTIME_DIR', '(unset)')}")
    uid, home = _session_ids()
    lines.append(f"  Desktop session uid={uid} home={home}")
    if hasattr(os, "geteuid") and os.geteuid() == 0 and uid != 0:
        lines.append("  ⚠️ Running as root but the desktop belongs to another user — "
                     "GUI apps may be refused. Prefer running JARVIS as that user.")
    if not Path("/tmp/.X11-unix").exists() and SYSTEM == "Linux":
        lines.append("  ⚠️ No X11 socket at /tmp/.X11-unix — is a desktop running?")
    return "\n".join(lines)
