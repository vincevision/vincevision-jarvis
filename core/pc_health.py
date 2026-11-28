"""
PC health — the quiet background check-up
──────────────────────────────────────────
Samples the machine (disk, memory, load, battery, temperature, failed services,
pending updates) and tells you what actually needs attention — in plain
language, with the command that would fix it.

    pc_health check                  — one full check-up now
    pc_health start interval=900     — background watch (opt-in)
    pc_health stop / status / history

Rules
─────
• **Opt-in.** Nothing runs in the background until you start it. The daemon
  stays off by default and this does not change that.
• **Read-only.** Every probe reads; nothing is installed, changed or restarted.
  Fixes are *suggested* as commands you can run through software_manager.
• **No nagging.** A finding is alerted once; it only re-alerts if it gets
  worse or clears and comes back.
• Every probe is individually guarded — a missing tool or an unreadable
  /proc file degrades that one check, never the session.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from core.safe_run import guard, safe_tool

STATE_PATH = Path("memory") / "pc_health.json"
CONFIG_PATH = Path("config") / "pc_health.json"

MIN_INTERVAL_S = 120
DEFAULT_INTERVAL_S = 900
MAX_INTERVAL_S = 86400
HISTORY_LIMIT = 60
UPDATE_CHECK_EVERY_S = 21600  # package repos: at most every 6 hours

DEFAULT_THRESHOLDS = {
    "disk_percent": 90.0,
    "memory_percent": 90.0,
    "load_per_cpu": 2.0,
    "battery_percent": 15.0,
    "temp_c": 85.0,
    "failed_services": 1,
    "updates": 1,
}

SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}


def _base_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def load_thresholds(path=None) -> dict:
    cfg = dict(DEFAULT_THRESHOLDS)
    p = Path(path) if path else _base_dir() / CONFIG_PATH
    try:
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k, v in data.items():
                    if k in cfg:
                        try:
                            cfg[k] = float(v)
                        except (TypeError, ValueError):
                            pass
    except Exception:
        pass
    return cfg


def clamp_interval(value, default: int = DEFAULT_INTERVAL_S) -> int:
    try:
        n = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(MIN_INTERVAL_S, min(n, MAX_INTERVAL_S))


def _run(argv: list[str], timeout: int = 20) -> str:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return (proc.stdout or "") + (proc.stderr or "")
    except Exception:
        return ""


# ── Probes (each independently guarded) ────────────────────────────────────

def probe_disk(path: str = "/") -> dict:
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return {}
    total = usage.total or 1
    return {"path": path, "total_gb": round(usage.total / 2**30, 1),
            "free_gb": round(usage.free / 2**30, 1),
            "percent": round(100.0 * usage.used / total, 1)}


def probe_memory() -> dict:
    try:
        import psutil
        vm = psutil.virtual_memory()
        return {"percent": float(vm.percent),
                "total_gb": round(vm.total / 2**30, 1),
                "available_gb": round(vm.available / 2**30, 1)}
    except Exception:
        pass
    try:
        info = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, rest = line.partition(":")
            info[key.strip()] = float(rest.strip().split()[0])
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", info.get("MemFree", 0))
        if total:
            return {"percent": round(100.0 * (total - avail) / total, 1),
                    "total_gb": round(total / 2**20, 1),
                    "available_gb": round(avail / 2**20, 1)}
    except Exception:
        pass
    return {}


def probe_load() -> dict:
    try:
        one, five, fifteen = os.getloadavg()
    except (OSError, AttributeError):
        return {}
    cpus = os.cpu_count() or 1
    return {"load1": round(one, 2), "load5": round(five, 2),
            "load15": round(fifteen, 2), "cpus": cpus,
            "per_cpu": round(one / cpus, 2)}


def probe_battery() -> dict:
    try:
        import psutil
        bat = psutil.sensors_battery()
        if bat is not None:
            return {"percent": float(bat.percent), "plugged": bool(bat.power_plugged)}
    except Exception:
        pass
    root = Path("/sys/class/power_supply")
    try:
        for entry in sorted(root.glob("BAT*")):
            cap = (entry / "capacity").read_text().strip()
            status = (entry / "status").read_text().strip().lower()
            return {"percent": float(cap), "plugged": status != "discharging"}
    except Exception:
        pass
    return {}


def probe_temperature() -> dict:
    try:
        import psutil
        temps = psutil.sensors_temperatures()
        readings = [t.current for group in temps.values() for t in group
                    if t.current]
        if readings:
            return {"max_c": round(max(readings), 1)}
    except Exception:
        pass
    try:
        readings = []
        for zone in Path("/sys/class/thermal").glob("thermal_zone*/temp"):
            readings.append(float(zone.read_text().strip()) / 1000.0)
        if readings:
            return {"max_c": round(max(readings), 1)}
    except Exception:
        pass
    return {}


def probe_failed_services() -> dict:
    if not shutil.which("systemctl"):
        return {}
    out = _run(["systemctl", "--failed", "--no-legend", "--plain"], timeout=20)
    names = []
    for line in out.splitlines():
        parts = line.split()
        if parts and parts[0].endswith((".service", ".socket", ".mount", ".timer")):
            names.append(parts[0])
    return {"count": len(names), "names": names[:10]}


def probe_uptime() -> dict:
    try:
        seconds = float(Path("/proc/uptime").read_text().split()[0])
        return {"seconds": int(seconds), "days": round(seconds / 86400, 1)}
    except Exception:
        return {}


def probe_updates(max_age_s: int = UPDATE_CHECK_EVERY_S, cache: dict | None = None,
                  now: float | None = None) -> dict:
    """Read-only package check, throttled so we never hammer the repos."""
    now = time.time() if now is None else now
    cache = cache if cache is not None else {}
    if cache.get("t") and now - float(cache["t"]) < max_age_s:
        return dict(cache.get("value") or {})
    try:
        from actions.software_manager import (
            check_updates_command, parse_upgradable, primary_manager,
            run_captured,
        )
        mgr = primary_manager()
        cmd = check_updates_command(mgr)
        if not cmd:
            return {"count": 0, "names": [], "manager": ""}
        result = run_captured(cmd, timeout=120)
        items = parse_upgradable(result.get("output", ""), mgr)
        return {"count": len(items),
                "names": [i["name"] for i in items[:10]], "manager": mgr}
    except Exception:
        return {"count": 0, "names": [], "manager": ""}


def collect(check_updates: bool = False, update_cache: dict | None = None) -> dict:
    metrics = {
        "t": time.time(),
        "disk": guard(probe_disk, default={}),
        "memory": guard(probe_memory, default={}),
        "load": guard(probe_load, default={}),
        "battery": guard(probe_battery, default={}),
        "temperature": guard(probe_temperature, default={}),
        "services": guard(probe_failed_services, default={}),
        "uptime": guard(probe_uptime, default={}),
    }
    if check_updates:
        value = guard(probe_updates, default={}, cache=update_cache)
        metrics["updates"] = value
        if update_cache is not None:
            update_cache["t"] = time.time()
            update_cache["value"] = value
    return metrics


# ── Findings ───────────────────────────────────────────────────────────────

def evaluate(metrics: dict, thresholds: dict | None = None) -> list[dict]:
    """Turn raw numbers into plain-language findings with a suggested fix."""
    th = thresholds or DEFAULT_THRESHOLDS
    out = []

    disk = metrics.get("disk") or {}
    if disk and disk.get("percent", 0) >= th["disk_percent"]:
        out.append({
            "id": "disk", "severity": "critical" if disk["percent"] >= 97 else "warning",
            "title": f"Disk {disk['percent']}% full",
            "detail": f"Only {disk.get('free_gb', '?')} GB free on {disk.get('path', '/')}.",
            "fix": "software run command='sudo apt-get autoremove && sudo apt-get clean' confirm=true",
            "value": disk["percent"],
        })

    mem = metrics.get("memory") or {}
    if mem and mem.get("percent", 0) >= th["memory_percent"]:
        out.append({
            "id": "memory", "severity": "warning",
            "title": f"Memory {mem['percent']}% used",
            "detail": f"{mem.get('available_gb', '?')} GB available of "
                      f"{mem.get('total_gb', '?')} GB.",
            "fix": "Close unused browser tabs or apps; 'pc_health top' shows the hogs.",
            "value": mem["percent"],
        })

    load = metrics.get("load") or {}
    if load and load.get("per_cpu", 0) >= th["load_per_cpu"]:
        out.append({
            "id": "load", "severity": "warning",
            "title": f"CPU load {load['load1']} across {load['cpus']} cores",
            "detail": "Something is working the machine hard.",
            "fix": "pc_health top",
            "value": load["per_cpu"],
        })

    bat = metrics.get("battery") or {}
    if bat and not bat.get("plugged") and bat.get("percent", 100) <= th["battery_percent"]:
        out.append({
            "id": "battery", "severity": "critical" if bat["percent"] <= 5 else "warning",
            "title": f"Battery at {bat['percent']:.0f}%",
            "detail": "Not plugged in.",
            "fix": "Plug in the charger.",
            "value": bat["percent"],
        })

    temp = metrics.get("temperature") or {}
    if temp and temp.get("max_c", 0) >= th["temp_c"]:
        out.append({
            "id": "temperature", "severity": "critical",
            "title": f"Running hot: {temp['max_c']}°C",
            "detail": "Sustained heat throttles the CPU and shortens hardware life.",
            "fix": "Check the fans and vents; close heavy background jobs.",
            "value": temp["max_c"],
        })

    svc = metrics.get("services") or {}
    if svc and svc.get("count", 0) >= th["failed_services"]:
        out.append({
            "id": "services", "severity": "warning",
            "title": f"{svc['count']} failed service(s)",
            "detail": ", ".join(svc.get("names", [])[:5]),
            "fix": "software run command='systemctl --failed' confirm=true",
            "value": svc["count"],
        })

    upd = metrics.get("updates") or {}
    if upd and upd.get("count", 0) >= th["updates"]:
        out.append({
            "id": "updates", "severity": "info",
            "title": f"{upd['count']} software update(s) available",
            "detail": ", ".join(upd.get("names", [])[:6]),
            "fix": "software update all confirm=true",
            "value": upd["count"],
        })

    out.sort(key=lambda f: SEVERITY_ORDER.get(f["severity"], 3))
    return out


def format_findings(findings: list[dict], metrics: dict | None = None) -> str:
    lines = ["🩺 PC check-up"]
    m = metrics or {}
    summary = []
    if m.get("disk"):
        summary.append(f"disk {m['disk'].get('percent')}%")
    if m.get("memory"):
        summary.append(f"RAM {m['memory'].get('percent')}%")
    if m.get("load"):
        summary.append(f"load {m['load'].get('load1')}")
    if m.get("battery"):
        summary.append(f"battery {m['battery'].get('percent'):.0f}%")
    if m.get("temperature"):
        summary.append(f"{m['temperature'].get('max_c')}°C")
    if summary:
        lines.append("  " + " · ".join(summary))
    if not findings:
        lines.append("  ✅ Nothing needs attention right now.")
        return "\n".join(lines)
    icons = {"critical": "🔴", "warning": "🟠", "info": "🔵"}
    for f in findings:
        lines.append(f"  {icons.get(f['severity'], '•')} {f['title']} — {f['detail']}")
        if f.get("fix"):
            lines.append(f"     ↳ {f['fix']}")
    return "\n".join(lines)


def top_processes(limit: int = 8) -> str:
    try:
        import psutil
        procs = []
        for p in psutil.process_iter(["name", "memory_percent", "cpu_percent"]):
            try:
                procs.append((p.info["memory_percent"] or 0, p.info["name"] or "?"))
            except Exception:
                continue
        procs.sort(reverse=True)
        lines = ["🧠 Top memory users:"]
        lines += [f"  {name[:32]:34} {pct:.1f}%" for pct, name in procs[:limit]]
        return "\n".join(lines)
    except Exception:
        pass
    out = _run(["ps", "-eo", "pmem,comm", "--sort=-pmem"], timeout=15)
    lines = [ln for ln in out.splitlines() if ln.strip()][1:limit + 1]
    return "🧠 Top memory users:\n" + "\n".join(f"  {ln}" for ln in lines) if lines \
        else "Could not read the process list."


class HealthWatcher:
    """Opt-in background check-up. Alerts once per finding, not every pass."""

    def __init__(self, state_path=None, collector=None, notifier=None):
        self.path = Path(state_path) if state_path else _base_dir() / STATE_PATH
        self._collect = collector or collect
        self._notifier = notifier
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.running = False
        self.interval = DEFAULT_INTERVAL_S
        self.passes = 0
        self.last_run = 0.0
        self.last_error = ""
        self.last_findings: list[dict] = []
        self._update_cache: dict = {}
        data = self._load()
        self.active: dict = data.get("active", {})
        self.history: list = data.get("history", [])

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
                "active": self.active, "history": self.history[-HISTORY_LIMIT:],
                "interval": self.interval,
            }, indent=2), encoding="utf-8")
        except OSError:
            pass

    def notify(self, title: str, body: str, level: str = "info"):
        """A broken alert channel must never break the check-up."""
        try:
            if self._notifier is not None:
                return self._notifier(title, body, level)
            from core import alerts
            return alerts.notify(title=title, body=body, level=level)
        except Exception as exc:
            self.last_error = f"alert failed: {str(exc)[:120]}"
            return {"ok": False, "error": str(exc)}

    def check_once(self, check_updates: bool = True, announce: bool = True) -> dict:
        try:
            metrics = self._collect(check_updates=check_updates,
                                    update_cache=self._update_cache)
        except Exception as exc:
            self.last_error = str(exc)[:160]
            return {"metrics": {}, "findings": [], "new": [], "error": self.last_error}

        findings = evaluate(metrics, load_thresholds())
        self.last_findings = findings
        fresh, current = [], {}
        for f in findings:
            current[f["id"]] = f["value"]
            previous = self.active.get(f["id"])
            worse = previous is None or float(f["value"]) > float(previous)
            if worse:
                fresh.append(f)
                if announce:
                    self.notify(f["title"], f"{f['detail']}\n↳ {f.get('fix', '')}",
                                f["severity"])
        cleared = [k for k in self.active if k not in current]
        self.active = current
        self.history = (self.history + [{
            "t": metrics.get("t", time.time()),
            "findings": [f["id"] for f in findings],
        }])[-HISTORY_LIMIT:]
        self.last_run = time.time()
        self.passes += 1
        self.save()
        return {"metrics": metrics, "findings": findings, "new": fresh,
                "cleared": cleared}

    def start(self, interval=None) -> str:
        if self.running:
            return "The PC health watch is already running."
        self.interval = clamp_interval(interval)
        self._stop.clear()
        self.running = True

        def loop():
            while not self._stop.is_set():
                try:
                    self.check_once()
                except Exception as exc:
                    self.last_error = str(exc)[:160]
                self._stop.wait(self.interval)
            self.running = False

        self._thread = threading.Thread(target=loop, name="jarvis-pc-health", daemon=True)
        self._thread.start()
        return (f"🩺 PC health watch on — checking every {self.interval // 60} min. "
                "Read-only; I'll tell you when something needs attention.")

    def stop(self) -> str:
        if not self.running:
            return "The PC health watch isn't running."
        self._stop.set()
        self.running = False
        return "🛑 PC health watch stopped."

    def status(self) -> dict:
        return {"running": self.running, "interval": self.interval,
                "passes": self.passes, "last_run": self.last_run,
                "active": self.active, "last_error": self.last_error,
                "history": len(self.history)}


_WATCHER: HealthWatcher | None = None


def get_watcher() -> HealthWatcher:
    global _WATCHER
    if _WATCHER is None:
        _WATCHER = HealthWatcher()
    return _WATCHER


HELP = """🩺 PC health (read-only, opt-in)
  pc_health check              — full check-up right now
  pc_health start interval=900 — background watch, alerts once per issue
  pc_health stop / status
  pc_health top                — what's eating memory
  pc_health history            — recent check-ups
Nothing is changed on your machine; fixes are suggested, never applied silently.
"""


@safe_tool("pc_health")
def pc_health(parameters: dict, player=None, speak=None) -> str:
    params = parameters or {}
    action = str(params.get("action", "check")).lower().strip()
    watcher = get_watcher()

    if action in ("help", "capabilities"):
        return HELP

    if action in ("start", "watch", "monitor", "enable"):
        return watcher.start(params.get("interval"))

    if action in ("stop", "disable", "off"):
        return watcher.stop()

    if action in ("top", "processes", "hogs"):
        return top_processes(int(params.get("limit", 8) or 8))

    if action == "history":
        if not watcher.history:
            return "No check-ups recorded yet."
        lines = ["🩺 Recent check-ups:"]
        for entry in reversed(watcher.history[-10:]):
            stamp = datetime.fromtimestamp(entry.get("t", 0)).strftime("%m-%d %H:%M")
            issues = ", ".join(entry.get("findings") or []) or "all clear"
            lines.append(f"  {stamp} · {issues}")
        return "\n".join(lines)

    if action == "status":
        st = watcher.status()
        lines = [f"🩺 PC health watch: {'running' if st['running'] else 'off (opt-in)'}",
                 f"  Interval: {st['interval'] // 60} min · passes: {st['passes']}"]
        if st["last_run"]:
            lines.append("  Last check: "
                         + datetime.fromtimestamp(st["last_run"]).strftime("%Y-%m-%d %H:%M"))
        if st["active"]:
            lines.append("  Open issues: "
                         + ", ".join(f"{k}={v}" for k, v in st["active"].items()))
        if st["last_error"]:
            lines.append(f"  ⚠️ {st['last_error']}")
        return "\n".join(lines)

    result = watcher.check_once(check_updates=bool(params.get("updates", True)),
                                announce=False)
    if result.get("error"):
        return f"🩺 Check-up failed: {result['error']}"
    return format_findings(result["findings"], result["metrics"])
