"""
In-UI first-run setup — no more popup hiding behind the window
──────────────────────────────────────────────────────────────
The old flow built a **tkinter** window from a worker thread while PyQt6 owned
the GUI. Two toolkits in one process, and a window created off the GUI thread,
means it never reliably surfaces — it "hides in the background".

This module is the handshake that lets setup happen inside the existing UI:

    worker thread                     GUI thread
    ─────────────                     ──────────
    request_setup()      ──────────►  overlay appears in the main window
    wait_for_setup()                  user types keys, presses Initialise
                         ◄──────────  submit_setup({...})
    continues, keys saved

Stdlib only and Qt-free, so the whole handshake is unit-testable. The UI layer
just calls `pending()` / `submit_setup()`; the worker calls `wait_for_setup()`.

Keys are stored in the encrypted vault (core/credential_manager) and mirrored
into config/api_keys.json for the legacy readers. Nothing is printed or logged.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from core.safe_run import safe_tool

CONFIG_PATH = Path("config") / "api_keys.json"

# provider id -> (json field, vault service, where to get it, required?)
PROVIDERS = {
    "gemini": ("gemini_api_key", "gemini", "https://aistudio.google.com/apikey", True),
    "groq": ("groq_api_key", "groq", "https://console.groq.com/keys", False),
    "claude": ("anthropic_api_key", "anthropic", "https://console.anthropic.com/settings/keys", False),
}

PLACEHOLDER_MARKERS = ("YOUR_", "_HERE", "CHANGE_ME", "PASTE", "XXXX")
OS_CHOICES = ("linux", "windows", "mac")


def _base_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def config_path() -> Path:
    return _base_dir() / CONFIG_PATH


def detect_os() -> str:
    import platform
    return {"Darwin": "mac", "Windows": "windows"}.get(platform.system(), "linux")


def looks_like_placeholder(value: str) -> bool:
    v = str(value or "").strip().upper()
    if not v:
        return True
    return any(marker in v for marker in PLACEHOLDER_MARKERS)


def validate_key(provider: str, value: str) -> tuple[bool, str]:
    """Cheap shape checks — never a network call, never logs the key."""
    v = str(value or "").strip()
    if not v:
        return False, "empty"
    if looks_like_placeholder(v):
        return False, "still a placeholder"
    if len(v) < 20:
        return False, "too short to be a real key"
    if any(ch.isspace() for ch in v):
        return False, "contains whitespace"
    prefixes = {"groq": "gsk_", "claude": "sk-ant-"}
    want = prefixes.get(provider)
    if want and not v.startswith(want):
        return False, f"should start with {want}"
    return True, ""


def load_config(path=None) -> dict:
    p = Path(path) if path else config_path()
    try:
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def missing_providers(path=None) -> list[str]:
    cfg = load_config(path)
    out = []
    for pid, (field, _svc, _url, required) in PROVIDERS.items():
        if required and looks_like_placeholder(cfg.get(field, "")):
            out.append(pid)
    return out


def needs_setup(path=None) -> bool:
    """True when a required key or the OS choice is missing."""
    cfg = load_config(path)
    if missing_providers(path):
        return True
    return str(cfg.get("os_system", "")).lower() not in OS_CHOICES


def configured_providers(path=None) -> list[str]:
    cfg = load_config(path)
    return [pid for pid, (field, *_rest) in PROVIDERS.items()
            if not looks_like_placeholder(cfg.get(field, ""))]


def apply_setup(values: dict, path=None) -> dict:
    """Persist what the user entered. Returns a per-provider report.

    Only non-empty, valid values are written; a blank optional field leaves any
    existing key untouched. Secrets go to the encrypted vault first.
    """
    values = values or {}
    p = Path(path) if path else config_path()
    cfg = load_config(p)
    report, saved = {}, []

    for pid, (field, service, _url, required) in PROVIDERS.items():
        raw = str(values.get(pid, "") or "").strip()
        if not raw:
            report[pid] = "unchanged" if not required else "skipped (required)"
            continue
        ok, why = validate_key(pid, raw)
        if not ok:
            report[pid] = f"rejected: {why}"
            continue
        cfg[field] = raw
        saved.append(pid)
        report[pid] = "saved"
        try:
            from core.credential_manager import save_credential
            save_credential(service, "api_key", raw)
        except Exception:
            pass  # the JSON mirror below is still written

    os_choice = str(values.get("os_system", "") or "").lower().strip()
    if os_choice in OS_CHOICES:
        cfg["os_system"] = os_choice
    elif str(cfg.get("os_system", "")).lower() not in OS_CHOICES:
        cfg["os_system"] = detect_os()

    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
    except OSError as exc:
        return {"ok": False, "error": f"Could not write {p}: {exc}", "providers": report}

    try:
        from core.credential_manager import mark_setup_complete
        mark_setup_complete()
    except Exception:
        pass

    return {"ok": True, "saved": saved, "providers": report,
            "os_system": cfg.get("os_system", ""), "complete": not needs_setup(p)}


# ── The worker ⇄ GUI handshake ─────────────────────────────────────────────

class SetupBridge:
    """One-shot, thread-safe handoff. No Qt, no tkinter."""

    def __init__(self):
        self._lock = threading.Lock()
        self._requested = threading.Event()
        self._answered = threading.Event()
        self._values: dict | None = None

    def request(self) -> None:
        """Worker: ask the UI to show setup."""
        with self._lock:
            self._answered.clear()
            self._values = None
        self._requested.set()

    def pending(self) -> bool:
        """GUI: is a setup request waiting to be shown?"""
        return self._requested.is_set() and not self._answered.is_set()

    def submit(self, values: dict) -> None:
        """GUI: the user finished. Wakes the worker."""
        with self._lock:
            self._values = dict(values or {})
        self._requested.clear()
        self._answered.set()

    def cancel(self) -> None:
        self.submit({})

    def wait(self, timeout: float | None = None) -> dict | None:
        """Worker: block until the UI answers (or timeout)."""
        if self._answered.wait(timeout):
            with self._lock:
                return dict(self._values or {})
        return None

    def reset(self) -> None:
        with self._lock:
            self._values = None
        self._requested.clear()
        self._answered.clear()


BRIDGE = SetupBridge()


def request_setup() -> None:
    BRIDGE.request()


def pending() -> bool:
    return BRIDGE.pending()


def submit_setup(values: dict) -> dict:
    """GUI thread: save the values and release the worker."""
    result = apply_setup(values)
    BRIDGE.submit(values)
    return result


def wait_for_setup(timeout: float | None = 900.0) -> dict | None:
    return BRIDGE.wait(timeout)


def setup_summary(path=None) -> str:
    cfg = load_config(path)
    lines = ["🔑 JARVIS setup"]
    for pid, (field, _svc, url, required) in PROVIDERS.items():
        have = not looks_like_placeholder(cfg.get(field, ""))
        tag = "required" if required else "optional"
        lines.append(f"  {'✅' if have else '⚪'} {pid} ({tag})"
                     + ("" if have else f" — {url}"))
    lines.append(f"  OS: {cfg.get('os_system') or '(not set)'}")
    lines.append("Say 'setup' to reopen the setup panel in the window.")
    return "\n".join(lines)


@safe_tool("setup_control")
def setup_control(parameters: dict, player=None, speak=None) -> str:
    params = parameters or {}
    action = str(params.get("action", "status")).lower().strip()

    if action in ("status", "help"):
        return setup_summary()

    if action in ("open", "reopen", "start", "setup"):
        request_setup()
        writer = getattr(player, "show_setup_overlay", None)
        if callable(writer):
            try:
                writer()
            except Exception:
                pass
        return ("🔑 Setup panel opened in the JARVIS window. Paste your keys there "
                "and press Initialise.")

    if action == "set":
        provider = str(params.get("provider", "")).lower().strip()
        if provider not in PROVIDERS:
            return f"Which provider? Options: {', '.join(PROVIDERS)}."
        value = str(params.get("value") or params.get("key") or "")
        result = apply_setup({provider: value})
        return f"🔑 {provider}: {result.get('providers', {}).get(provider, 'not saved')}"

    if action == "os":
        choice = str(params.get("os_system") or params.get("value") or "").lower()
        if choice not in OS_CHOICES:
            return f"os_system must be one of {', '.join(OS_CHOICES)}."
        apply_setup({"os_system": choice})
        return f"🖥️ OS set to {choice}."

    return f"Unknown setup action '{action}'. Try status, open, set, os."
