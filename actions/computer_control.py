import io
import json
import re
import shutil
import string
import subprocess
import sys
import time
import random
from pathlib import Path

try:
    import pyautogui
    pyautogui.FAILSAFE = True
    pyautogui.PAUSE    = 0.05
    _PYAUTOGUI = True
except ImportError:
    _PYAUTOGUI = False

try:
    import pyperclip
    _PYPERCLIP = True
except ImportError:
    _PYPERCLIP = False


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


_BASE        = _base_dir()
_CONFIG_PATH = _BASE / "config" / "api_keys.json"
_MEMORY_PATH = _BASE / "memory" / "long_term.json"


def _load_config() -> dict:
    try:
        return json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _get_os() -> str:
    return _load_config().get("os_system", "linux").lower()


def _get_api_key() -> str:
    return _load_config().get("gemini_api_key", "")


_SAFE_SCREENSHOT_ROOTS = (Path.home(),)


def _safe_screenshot_path(requested: str | None) -> Path:
    fallback = Path.home() / "Desktop" / "jarvis_screenshot.png"
    if not requested:
        return fallback
    try:
        p = Path(requested).expanduser().resolve()
        for root in _SAFE_SCREENSHOT_ROOTS:
            if p.is_relative_to(root.resolve()):
                p.parent.mkdir(parents=True, exist_ok=True)
                return p
    except Exception:
        pass
    return fallback


def _require_pyautogui():
    if not _PYAUTOGUI:
        raise RuntimeError(
            "PyAutoGUI not installed. Run: pip install pyautogui"
        )


# ── Random data generators ────────────────────────────────────────────────────
_FIRST_NAMES = [
    "Alex", "Jordan", "Taylor", "Morgan", "Casey", "Riley", "Drew", "Quinn",
    "Avery", "Blake", "Cameron", "Dakota", "Emerson", "Finley", "Harper",
]
_LAST_NAMES = [
    "Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller",
    "Davis", "Wilson", "Moore", "Taylor", "Anderson", "Thomas", "Jackson",
]
_DOMAINS = ["gmail.com", "yahoo.com", "outlook.com", "proton.me", "mail.com"]


def _random_data(data_type: str) -> str:
    dt = data_type.lower().strip()
    if dt == "first_name":
        return random.choice(_FIRST_NAMES)
    if dt == "last_name":
        return random.choice(_LAST_NAMES)
    if dt == "name":
        return f"{random.choice(_FIRST_NAMES)} {random.choice(_LAST_NAMES)}"
    if dt == "email":
        first = random.choice(_FIRST_NAMES).lower()
        last  = random.choice(_LAST_NAMES).lower()
        num   = random.randint(10, 999)
        return f"{first}.{last}{num}@{random.choice(_DOMAINS)}"
    if dt == "username":
        return (
            f"{random.choice(_FIRST_NAMES).lower()}"
            f"{random.randint(100, 9999)}"
        )
    if dt == "password":
        chars = string.ascii_letters + string.digits + "!@#$%"
        raw = (
            random.choice(string.ascii_uppercase)
            + random.choice(string.digits)
            + random.choice("!@#$%")
            + "".join(random.choices(chars, k=9))
        )
        return "".join(random.sample(raw, len(raw)))
    if dt == "phone":
        return (
            f"+1{random.randint(200, 999)}"
            f"{random.randint(1_000_000, 9_999_999)}"
        )
    if dt == "birthday":
        y = random.randint(1980, 2000)
        m = random.randint(1, 12)
        d = random.randint(1, 28)
        return f"{m:02d}/{d:02d}/{y}"
    if dt == "address":
        num    = random.randint(100, 9999)
        street = random.choice(
            ["Main St", "Oak Ave", "Park Blvd", "Elm St", "Cedar Ln"]
        )
        return f"{num} {street}"
    if dt == "zip_code":
        return str(random.randint(10000, 99999))
    if dt == "city":
        return random.choice(
            ["New York", "Los Angeles", "Chicago", "Houston", "Phoenix"]
        )
    return f"random_{data_type}_{random.randint(1000, 9999)}"


def _user_profile() -> dict:
    """Read identity fields from long-term memory."""
    try:
        if _MEMORY_PATH.exists():
            data     = json.loads(_MEMORY_PATH.read_text(encoding="utf-8"))
            identity = data.get("identity", {})
            return {k: v.get("value", "") for k, v in identity.items()}
    except Exception:
        pass
    return {}


# ── Core action helpers ───────────────────────────────────────────────────────

def _type(text: str, interval: float = 0.03) -> str:
    _require_pyautogui()
    time.sleep(0.3)
    pyautogui.typewrite(text, interval=interval)
    return f"Typed: {text[:60]}{'…' if len(text) > 60 else ''}"


def _smart_type(text: str, clear_first: bool = True) -> str:
    _require_pyautogui()
    if clear_first:
        _clear_field()
        time.sleep(0.1)
    if len(text) > 20 and _PYPERCLIP:
        pyperclip.copy(text)
        time.sleep(0.1)
        pyautogui.hotkey("ctrl", "v")
        return (
            f"Smart-typed (clipboard): "
            f"{text[:60]}{'…' if len(text) > 60 else ''}"
        )
    pyautogui.typewrite(text, interval=0.04)
    return f"Smart-typed: {text[:60]}{'…' if len(text) > 60 else ''}"


def _click(x=None, y=None, button: str = "left", clicks: int = 1) -> str:
    _require_pyautogui()
    if x is not None and y is not None:
        pyautogui.click(x, y, button=button, clicks=clicks)
        return (
            f"{'Double-c' if clicks == 2 else 'C'}licked "
            f"({x}, {y}) [{button}]"
        )
    pyautogui.click(button=button, clicks=clicks)
    return f"Clicked at current position [{button}]"


def _hotkey(*keys) -> str:
    _require_pyautogui()
    pyautogui.hotkey(*keys)
    return f"Hotkey: {'+'.join(keys)}"


def _press(key: str) -> str:
    _require_pyautogui()
    pyautogui.press(key)
    return f"Pressed: {key}"


def _scroll(direction: str = "down", amount: int = 3) -> str:
    _require_pyautogui()
    vertical = direction in ("up", "down")
    clicks   = amount if direction in ("up", "right") else -amount
    if vertical:
        pyautogui.scroll(clicks)
    else:
        pyautogui.hscroll(clicks)
    return f"Scrolled {direction} ×{amount}"


def _move(x: int, y: int, duration: float = 0.3) -> str:
    _require_pyautogui()
    pyautogui.moveTo(x, y, duration=duration)
    return f"Mouse → ({x}, {y})"


def _drag(
    x1: int, y1: int, x2: int, y2: int, duration: float = 0.5
) -> str:
    _require_pyautogui()
    pyautogui.moveTo(x1, y1, duration=0.2)
    pyautogui.dragTo(x2, y2, duration=duration, button="left")
    return f"Dragged ({x1},{y1}) → ({x2},{y2})"


def _clipboard_get() -> str:
    if _PYPERCLIP:
        return pyperclip.paste()
    _hotkey("ctrl", "c")
    time.sleep(0.2)
    return "(copied — pyperclip unavailable for read)"


def _clipboard_paste(text: str) -> str:
    if _PYPERCLIP:
        pyperclip.copy(text)
        time.sleep(0.1)
        _require_pyautogui()
        pyautogui.hotkey("ctrl", "v")
        return f"Pasted: {text[:60]}{'…' if len(text) > 60 else ''}"
    return "pyperclip not available"


def _screenshot(save_path: str | None = None) -> str:
    _require_pyautogui()
    path = _safe_screenshot_path(save_path)
    img  = pyautogui.screenshot()
    img.save(str(path))
    return f"Screenshot saved: {path}"


def _clear_field() -> str:
    _require_pyautogui()
    pyautogui.hotkey("ctrl", "a")
    time.sleep(0.1)
    pyautogui.press("delete")
    return "Field cleared"


def _focus_window(title: str) -> str:
    os_name = _get_os()

    if os_name == "windows":
        try:
            script = (
                f'(New-Object -ComObject WScript.Shell)'
                f'.AppActivate("{title}")'
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive",
                 "-Command", script],
                capture_output=True, timeout=5,
            )
            time.sleep(0.3)
            return f"Focused window: {title}"
        except Exception as e:
            return f"focus_window (Windows) failed: {e}"

    if os_name in ("mac", "darwin"):
        script = (
            f'tell application "System Events" to '
            f'set frontmost of (first process whose name '
            f'contains "{title}") to true'
        )
        try:
            subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, timeout=5,
            )
            time.sleep(0.3)
            return f"Focused window: {title}"
        except Exception as e:
            return f"focus_window (macOS) failed: {e}"

    if os_name == "linux":
        try:
            result = subprocess.run(
                ["wmctrl", "-a", title],
                capture_output=True, timeout=5,
            )
            if result.returncode == 0:
                time.sleep(0.3)
                return f"Focused window: {title}"
        except FileNotFoundError:
            pass
        try:
            subprocess.run(
                ["xdotool", "search", "--name", title, "windowactivate"],
                capture_output=True, timeout=5,
            )
            time.sleep(0.3)
            return f"Focused window: {title}"
        except FileNotFoundError:
            return "focus_window (Linux) requires wmctrl or xdotool"
        except Exception as e:
            return f"focus_window (Linux) failed: {e}"

    return f"focus_window: unknown OS '{os_name}'"


def _screen_find(description: str) -> tuple[int, int] | None:
    api_key = _get_api_key()
    if not api_key:
        print("[ComputerControl] ⚠️ No API key for screen_find")
        return None
    try:
        from google import genai
        from google.genai import types as gtypes

        _require_pyautogui()
        w, h = pyautogui.size()
        img  = pyautogui.screenshot()
        buf  = io.BytesIO()
        img.save(buf, format="PNG")
        image_bytes = buf.getvalue()

        client = genai.Client(api_key=api_key)
        prompt = (
            f"This is a screenshot of a {w}×{h} pixel screen. "
            f"Locate the UI element described as: '{description}'. "
            f"Reply with ONLY the center coordinates as: x,y "
            f"If the element is not visible, reply: NOT_FOUND"
        )

        response = client.models.generate_content(
            model="gemini-2.5-flash-lite",
            contents=[
                gtypes.Part.from_bytes(
                    data=image_bytes, mime_type="image/png"
                ),
                prompt,
            ],
        )

        text = (response.text or "").strip()
        if "NOT_FOUND" in text.upper():
            return None

        match = re.search(r"(\d+)\s*,\s*(\d+)", text)
        if match:
            return int(match.group(1)), int(match.group(2))

    except Exception as e:
        print(f"[ComputerControl] ⚠️ screen_find failed: {e}")

    return None


# Commands that legitimately take minutes. A 30s cap killed `apt-get upgrade`
# mid-transaction, which is both useless and risky.
LONG_RUNNING = (
    r"\b(apt-get|apt|dnf|yum|pacman|zypper|apk|brew|winget|choco|snap|flatpak)\b",
    r"\b(pip|pip3|npm|yarn|pnpm|cargo|gem)\b.*\b(install|update|upgrade|add)\b",
    r"\b(make|cmake|ninja|docker\s+(build|pull)|git\s+clone)\b",
    r"\b(playwright)\b.*\binstall\b",
)
LONG_TIMEOUT_S = 900


def suggested_timeout(command: str, default: int = 30) -> int:
    """Give package managers and builds room to finish."""
    cmd = str(command or "")
    for pattern in LONG_RUNNING:
        if re.search(pattern, cmd, re.IGNORECASE):
            return LONG_TIMEOUT_S
    return default


def _run_shell_command(command: str, timeout: int = 30) -> str:
    """Execute a raw shell command safely."""
    try:
        result = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=timeout
        )
        output = result.stdout.strip() or result.stderr.strip() or "Done."
        return output[:500]
    except subprocess.TimeoutExpired:
        return f"Command timed out after {timeout}s"
    except Exception as e:
        return f"Command error: {e}"


# ── Main dispatch ─────────────────────────────────────────────────────────────

def computer_control(
    parameters: dict,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    """
    Dispatch table for all computer control actions.

    Actions:
      type          — type text at cursor
      smart_type    — clear field + type (clipboard-backed)
      click         — left click
      double_click  — double left click
      right_click   — right click
      move          — move mouse
      drag          — click-drag between two points
      hotkey        — key combination
      press         — single key
      scroll        — scroll the wheel
      copy          — read clipboard
      paste         — write + paste clipboard
      screenshot    — capture screen
      wait          — sleep N seconds
      clear_field   — select-all + delete
      focus_window  — bring window to foreground
      screen_find   — AI element finder (returns x,y)
      screen_click  — AI element finder + click
      random_data   — generate fake form data
      user_data     — pull real data from memory
      run_command   — run a raw shell command
      shell         — alias for run_command
    """
    params = parameters or {}
    action = params.get("action", "").lower().strip()

    if not action:
        return "No action specified for computer_control."

    if player:
        player.write_log(f"[Computer] {action}")

    print(f"[ComputerControl] ▶ {action}  {params}")

    try:

        # ── run_command / shell ───────────────────────────────────────────────
        if action in ("run_command", "shell", "bash", "terminal"):
            command = (
                params.get("command", "")
                or params.get("text", "")
                or params.get("cmd", "")
            )
            if not command:
                return "No command provided."
            requested = params.get("timeout")
            try:
                timeout = int(requested) if requested is not None else \
                    suggested_timeout(command)
            except (TypeError, ValueError):
                timeout = suggested_timeout(command)
            timeout = max(5, min(timeout, 3600))
            # A captured sudo password prompt is invisible and hangs forever.
            if re.search(r"\bsudo\b", command) and shutil.which("sudo"):
                try:
                    probe = subprocess.run(["sudo", "-n", "true"],
                                           capture_output=True, timeout=10)
                    needs_password = probe.returncode != 0
                except Exception:
                    needs_password = False   # can't tell — let the command try
                if needs_password:
                    return ("This command needs your sudo password. I can't type "
                            "it into a hidden prompt — say 'open a terminal and "
                            "run it' so you can enter it yourself.")
            if player:
                player.write_log(f"[CMD] {command[:100]}")
            result = _run_shell_command(command, timeout=timeout)
            if player:
                player.write_log(f"[CMD] → {result[:200]}")
            return result

        # ── type ──────────────────────────────────────────────────────────────
        if action == "type":
            return _type(params.get("text", ""))

        # ── smart_type ────────────────────────────────────────────────────────
        if action == "smart_type":
            return _smart_type(
                params.get("text", ""),
                clear_first=params.get("clear_first", True),
            )

        # ── click variants ────────────────────────────────────────────────────
        if action in ("click", "left_click"):
            return _click(params.get("x"), params.get("y"), "left", 1)

        if action == "double_click":
            return _click(params.get("x"), params.get("y"), "left", 2)

        if action == "right_click":
            return _click(params.get("x"), params.get("y"), "right", 1)

        # ── move ──────────────────────────────────────────────────────────────
        if action == "move":
            return _move(
                int(params.get("x", 0)), int(params.get("y", 0))
            )

        # ── drag ──────────────────────────────────────────────────────────────
        if action == "drag":
            return _drag(
                int(params.get("x1", 0)), int(params.get("y1", 0)),
                int(params.get("x2", 0)), int(params.get("y2", 0)),
            )

        # ── hotkey ────────────────────────────────────────────────────────────
        if action == "hotkey":
            raw  = params.get("keys", "")
            keys = (
                [k.strip() for k in raw.split("+")]
                if isinstance(raw, str) else raw
            )
            return _hotkey(*keys)

        # ── press ─────────────────────────────────────────────────────────────
        if action == "press":
            return _press(params.get("key", "enter"))

        # ── scroll ────────────────────────────────────────────────────────────
        if action == "scroll":
            return _scroll(
                direction=params.get("direction", "down"),
                amount=int(params.get("amount", 3)),
            )

        # ── clipboard ─────────────────────────────────────────────────────────
        if action == "copy":
            return _clipboard_get()

        if action == "paste":
            return _clipboard_paste(params.get("text", ""))

        # ── screenshot ────────────────────────────────────────────────────────
        if action == "screenshot":
            return _screenshot(params.get("path"))

        # ── screen find / click ───────────────────────────────────────────────
        if action == "screen_find":
            coords = _screen_find(params.get("description", ""))
            return (
                f"{coords[0]},{coords[1]}" if coords else "NOT_FOUND"
            )

        if action == "screen_click":
            desc   = params.get("description", "")
            coords = _screen_find(desc)
            if coords:
                time.sleep(0.2)
                _click(x=coords[0], y=coords[1])
                return f"Clicked '{desc}' at {coords}"
            return f"Element not found on screen: '{desc}'"

        # ── wait ──────────────────────────────────────────────────────────────
        if action == "wait":
            secs = float(params.get("seconds", 1.0))
            secs = min(secs, 30.0)
            time.sleep(secs)
            return f"Waited {secs}s"

        # ── clear field ───────────────────────────────────────────────────────
        if action == "clear_field":
            return _clear_field()

        # ── focus window ──────────────────────────────────────────────────────
        if action == "focus_window":
            return _focus_window(params.get("title", ""))

        # ── random data ───────────────────────────────────────────────────────
        if action == "random_data":
            dt     = params.get("type", "name")
            result = _random_data(dt)
            print(f"[ComputerControl] 🎲 random {dt} → {result}")
            return result

        # ── user data ─────────────────────────────────────────────────────────
        if action == "user_data":
            field   = params.get("field", "name")
            profile = _user_profile()
            value   = profile.get(field, "")
            if not value:
                value = _random_data(field)
                print(
                    f"[ComputerControl] ⚠️ No '{field}' in memory, "
                    f"using random: {value}"
                )
            return value

        # ── unknown ───────────────────────────────────────────────────────────
        return (
            f"Unknown action: '{action}'. "
            f"Valid actions: type, smart_type, click, double_click, "
            f"right_click, move, drag, hotkey, press, scroll, copy, paste, "
            f"screenshot, wait, clear_field, focus_window, screen_find, "
            f"screen_click, random_data, user_data, run_command, shell"
        )

    except Exception as e:
        print(f"[ComputerControl] ❌ {action}: {e}")
        return f"computer_control '{action}' failed: {e}"