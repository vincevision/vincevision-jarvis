"""
Social inbox watcher — tell me when a new message lands
────────────────────────────────────────────────────────
Polls the inboxes of accounts **you are already logged into**, remembers what
it has seen, and alerts you only about genuinely new threads/messages.

    social_inbox start platforms=instagram,x interval=120
    social_inbox check          # one pass, right now
    social_inbox status / stop / recent

Design rules that matter
────────────────────────
• **Opt-in.** Nothing polls until you say start. The daemon stays off by
  default; this watcher is independent of it and never auto-starts.
• **Your accounts only.** It reuses the browser profile you logged into
  manually. No credential stuffing, no CAPTCHA/2FA bypass, no scraping other
  people's private data.
• **Read-only.** It never sends, replies, likes or follows.
• Deduplicated by a stable hash, persisted to memory/, so a restart does not
  re-announce old messages.
• Alerts go through core/alerts.py (file/console by default).
• Every pass is wrapped so a site change or a closed browser cannot crash the
  session or kill the watcher.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from datetime import datetime
from pathlib import Path

from core.safe_run import safe_tool

STATE_PATH = Path("memory") / "social_inbox.json"
CONFIG_PATH = Path("config") / "social_inbox.json"

PLATFORMS = {
    "instagram": {"name": "Instagram", "url": "https://www.instagram.com/direct/inbox/"},
    "x": {"name": "X / Twitter", "url": "https://x.com/messages"},
    "facebook": {"name": "Facebook", "url": "https://www.facebook.com/messages/"},
    "linkedin": {"name": "LinkedIn", "url": "https://www.linkedin.com/messaging/"},
    "whatsapp": {"name": "WhatsApp Web", "url": "https://web.whatsapp.com/"},
    "telegram": {"name": "Telegram Web", "url": "https://web.telegram.org/a/"},
    "tiktok": {"name": "TikTok", "url": "https://www.tiktok.com/messages"},
}

MIN_INTERVAL_S = 60
DEFAULT_INTERVAL_S = 180
MAX_INTERVAL_S = 3600
MAX_SEEN_PER_PLATFORM = 400
MAX_THREADS = 25
RECENT_LIMIT = 40


def _base_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def normalize_platforms(raw) -> list[str]:
    if not raw:
        return ["instagram"]
    if isinstance(raw, str):
        parts = [p.strip().lower() for p in raw.replace(";", ",").split(",") if p.strip()]
    else:
        parts = [str(p).strip().lower() for p in raw]
    if "all" in parts:
        return list(PLATFORMS)
    aliases = {"twitter": "x", "ig": "instagram", "insta": "instagram",
               "fb": "facebook", "wa": "whatsapp", "tg": "telegram"}
    out, seen = [], set()
    for p in parts:
        p = aliases.get(p, p)
        if p in PLATFORMS and p not in seen:
            seen.add(p)
            out.append(p)
    return out or ["instagram"]


def clamp_interval(value, default: int = DEFAULT_INTERVAL_S) -> int:
    try:
        n = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(MIN_INTERVAL_S, min(n, MAX_INTERVAL_S))


def fingerprint(platform: str, text: str) -> str:
    norm = " ".join(str(text or "").split()).lower()
    return hashlib.sha256(f"{platform}|{norm}".encode("utf-8")).hexdigest()[:16]


def parse_threads(platform: str, text: str, limit: int = MAX_THREADS) -> list[dict]:
    """Turn inbox page text into candidate threads.

    Best-effort and deliberately conservative: short lines, timestamps and
    navigation chrome are dropped so we do not alert on UI furniture.
    """
    if not text:
        return []
    noise = {"messages", "inbox", "chats", "new message", "search", "requests",
             "all messages", "unread", "settings", "home", "explore", "reels",
             "profile", "more", "menu", "loading", "see all", "message requests"}
    out, seen = [], set()
    for raw in str(text).splitlines():
        line = " ".join(raw.split()).strip()
        if len(line) < 6 or len(line) > 200:
            continue
        if line.lower() in noise:
            continue
        if line.startswith(("http://", "https://")):
            continue
        # Pure timestamps / counters are not messages.
        if len(line.split()) <= 2 and any(c.isdigit() for c in line) and len(line) < 14:
            continue
        fp = fingerprint(platform, line)
        if fp in seen:
            continue
        seen.add(fp)
        out.append({"platform": platform, "text": line[:200], "fp": fp})
        if len(out) >= limit:
            break
    return out


class InboxState:
    """What we've already announced, so restarts stay quiet."""

    def __init__(self, path=None):
        self.path = Path(path) if path else _base_dir() / STATE_PATH
        data = self._load()
        self.seen: dict[str, list[str]] = data.get("seen", {})
        self.recent: list[dict] = data.get("recent", [])
        self.config: dict = data.get("config", {})

    def _load(self) -> dict:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
        return {}

    def save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({
                "seen": self.seen, "recent": self.recent[-RECENT_LIMIT:],
                "config": self.config,
            }, indent=2), encoding="utf-8")
        except OSError:
            pass

    def is_new(self, platform: str, fp: str) -> bool:
        return fp not in self.seen.get(platform, [])

    def mark(self, platform: str, fp: str):
        bucket = self.seen.setdefault(platform, [])
        if fp not in bucket:
            bucket.append(fp)
        self.seen[platform] = bucket[-MAX_SEEN_PER_PLATFORM:]

    def add_recent(self, item: dict, now: float | None = None):
        entry = dict(item)
        entry["t"] = time.time() if now is None else now
        self.recent = (self.recent + [entry])[-RECENT_LIMIT:]

    def new_threads(self, platform: str, threads: list[dict]) -> list[dict]:
        return [t for t in threads if self.is_new(platform, t["fp"])]

    def prime(self, platform: str, threads: list[dict]):
        """First run: remember everything, announce nothing."""
        for t in threads:
            self.mark(platform, t["fp"])


class InboxWatcher:
    """Background poller. Started explicitly, stopped explicitly."""

    def __init__(self, state: InboxState | None = None, reader=None, notifier=None,
                 sleeper=None):
        self.state = state or InboxState()
        self._reader = reader
        self._notifier = notifier
        self._sleep = sleeper or time.sleep
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.running = False
        self.platforms: list[str] = []
        self.interval = DEFAULT_INTERVAL_S
        self.last_run = 0.0
        self.last_error = ""
        self.passes = 0
        self.primed: set[str] = set()

    # ── I/O seams (patched in tests) ──────────────────────────────────────
    def read_inbox(self, platform: str) -> str:
        if self._reader is not None:
            return self._reader(platform)
        from actions.browser_control import browser_control
        from core.visible import visible
        url = PLATFORMS[platform]["url"]
        browser_control(parameters=visible({"action": "go_to", "url": url,
                                            "headless": False}))
        self._sleep(3)
        return str(browser_control(parameters=visible(
            {"action": "get_text", "limit": 20000, "headless": False})) or "")

    def notify(self, title: str, body: str):
        """A broken alert channel must never break the watching pass."""
        try:
            if self._notifier is not None:
                return self._notifier(title, body)
            from core import alerts
            return alerts.notify(title=title, body=body, level="info")
        except Exception as exc:
            self.last_error = f"alert failed: {str(exc)[:120]}"
            return {"ok": False, "error": str(exc)}

    # ── One pass ──────────────────────────────────────────────────────────
    def check_once(self, platforms=None, announce: bool = True) -> dict:
        targets = normalize_platforms(platforms or self.platforms)
        report = {"checked": targets, "new": [], "errors": {}, "primed": []}
        for platform in targets:
            try:
                text = self.read_inbox(platform)
            except Exception as exc:
                report["errors"][platform] = str(exc)[:140]
                self.last_error = f"{platform}: {str(exc)[:140]}"
                continue
            if not text or "Could not extract" in str(text):
                report["errors"][platform] = "no readable inbox text (logged in?)"
                continue
            threads = parse_threads(platform, text)
            if platform not in self.primed:
                self.state.prime(platform, threads)
                self.primed.add(platform)
                report["primed"].append(platform)
                self.state.save()
                continue
            fresh = self.state.new_threads(platform, threads)
            for t in fresh:
                self.state.mark(platform, t["fp"])
                self.state.add_recent(t)
                report["new"].append(t)
                if announce:
                    self.notify(f"New {PLATFORMS[platform]['name']} message",
                                t["text"][:200])
            self.state.save()
        self.last_run = time.time()
        self.passes += 1
        return report

    # ── Lifecycle ─────────────────────────────────────────────────────────
    def start(self, platforms=None, interval=None) -> str:
        if self.running:
            return "The inbox watcher is already running."
        self.platforms = normalize_platforms(platforms)
        self.interval = clamp_interval(interval if interval is not None
                                       else self.state.config.get("interval"))
        self._stop.clear()
        self.running = True
        self.state.config = {"platforms": self.platforms, "interval": self.interval,
                             "enabled": True}
        self.state.save()

        def loop():
            while not self._stop.is_set():
                try:
                    self.check_once(self.platforms)
                except Exception as exc:
                    self.last_error = str(exc)[:160]
                self._stop.wait(self.interval)
            self.running = False

        self._thread = threading.Thread(target=loop, name="jarvis-inbox", daemon=True)
        self._thread.start()
        return (f"👁️ Watching {', '.join(self.platforms)} every {self.interval}s. "
                "First pass only learns what's already there; you'll hear about "
                "new messages after that.")

    def stop(self) -> str:
        if not self.running:
            return "The inbox watcher isn't running."
        self._stop.set()
        self.running = False
        self.state.config["enabled"] = False
        self.state.save()
        return "🛑 Inbox watcher stopped."

    def status(self) -> dict:
        return {
            "running": self.running, "platforms": self.platforms,
            "interval": self.interval, "passes": self.passes,
            "last_run": self.last_run, "last_error": self.last_error,
            "seen": {k: len(v) for k, v in self.state.seen.items()},
            "recent": len(self.state.recent),
        }


_WATCHER: InboxWatcher | None = None


def get_watcher() -> InboxWatcher:
    global _WATCHER
    if _WATCHER is None:
        _WATCHER = InboxWatcher()
    return _WATCHER


def format_report(report: dict) -> str:
    lines = []
    if report.get("primed"):
        lines.append("🧠 First pass — learned the existing inbox for "
                     + ", ".join(report["primed"]) + ". Nothing announced yet.")
    fresh = report.get("new") or []
    if fresh:
        lines.append(f"📬 {len(fresh)} new message(s):")
        for t in fresh[:10]:
            lines.append(f"  • [{t['platform']}] {t['text'][:120]}")
    elif not report.get("primed"):
        lines.append("📭 No new messages.")
    for platform, err in (report.get("errors") or {}).items():
        lines.append(f"  ⚠️ {platform}: {err}")
    return "\n".join(lines) or "Nothing to report."


HELP = """📬 Social inbox watcher (opt-in, read-only, your accounts)
  social_inbox start platforms=instagram,x interval=180
  social_inbox check [platforms=…]     — one pass now
  social_inbox status / stop
  social_inbox recent                  — last messages seen
  social_inbox platforms               — what's supported
  social_inbox forget <platform>       — relearn that inbox
Log in to each site manually first; JARVIS never bypasses 2FA or CAPTCHA.
"""


@safe_tool("social_inbox")
def social_inbox(parameters: dict, player=None, speak=None) -> str:
    params = parameters or {}
    action = str(params.get("action", "status")).lower().strip()
    watcher = get_watcher()

    if action in ("help", "capabilities"):
        return HELP

    if action == "platforms":
        return "📬 Supported inboxes:\n" + "\n".join(
            f"  {k}: {v['name']}" for k, v in PLATFORMS.items())

    if action in ("start", "watch", "monitor", "enable"):
        return watcher.start(params.get("platforms") or params.get("platform"),
                             params.get("interval"))

    if action in ("stop", "disable", "off"):
        return watcher.stop()

    if action in ("check", "check_now", "poll", "run"):
        report = watcher.check_once(params.get("platforms") or params.get("platform")
                                    or watcher.platforms)
        return format_report(report)

    if action == "recent":
        items = watcher.state.recent[-int(params.get("limit", 10) or 10):]
        if not items:
            return "No messages recorded yet."
        lines = ["📬 Recently seen:"]
        for it in reversed(items):
            stamp = datetime.fromtimestamp(it.get("t", 0)).strftime("%m-%d %H:%M")
            lines.append(f"  {stamp} [{it['platform']}] {it['text'][:120]}")
        return "\n".join(lines)

    if action == "forget":
        platform = normalize_platforms(params.get("platform") or params.get("platforms"))[0]
        watcher.state.seen.pop(platform, None)
        watcher.primed.discard(platform)
        watcher.state.save()
        return f"Forgot the {platform} inbox — the next check will relearn it."

    if action == "reset":
        watcher.state.seen = {}
        watcher.state.recent = []
        watcher.primed.clear()
        watcher.state.save()
        return "Inbox memory cleared."

    st = watcher.status()
    state = "running" if st["running"] else "off (opt-in)"
    lines = [f"📬 Inbox watcher: {state}",
             f"  Platforms: {', '.join(st['platforms']) or '(none yet)'}",
             f"  Interval: {st['interval']}s · passes: {st['passes']}"]
    if st["last_run"]:
        lines.append("  Last check: "
                     + datetime.fromtimestamp(st["last_run"]).strftime("%Y-%m-%d %H:%M"))
    if st["seen"]:
        lines.append("  Remembered: "
                     + ", ".join(f"{k}={v}" for k, v in st["seen"].items()))
    if st["last_error"]:
        lines.append(f"  ⚠️ {st['last_error']}")
    lines.append("Say 'start watching my inbox' to turn it on.")
    return "\n".join(lines)
