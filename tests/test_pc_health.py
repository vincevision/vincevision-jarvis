"""Offline tests for the PC health check-up (core/pc_health.py).

All probes are injected, so nothing touches the real machine and no package
manager is invoked. Covers thresholds, plain-language findings, the
alert-once contract, opt-in lifecycle, and probe failure isolation.
"""

import json

import pytest

from core import pc_health as ph


@pytest.fixture
def health(tmp_path, monkeypatch):
    monkeypatch.setattr(ph, "STATE_PATH", tmp_path / "health.json")
    monkeypatch.setattr(ph, "CONFIG_PATH", tmp_path / "health_cfg.json")
    monkeypatch.setattr(ph, "_base_dir", lambda: tmp_path)
    monkeypatch.setattr(ph, "_WATCHER", None)
    return tmp_path


def metrics(**overrides):
    base = {
        "t": 1_800_000_000.0,
        "disk": {"path": "/", "percent": 40.0, "free_gb": 100.0, "total_gb": 200.0},
        "memory": {"percent": 45.0, "total_gb": 16.0, "available_gb": 8.0},
        "load": {"load1": 0.5, "cpus": 8, "per_cpu": 0.06},
        "battery": {"percent": 80.0, "plugged": True},
        "temperature": {"max_c": 55.0},
        "services": {"count": 0, "names": []},
        "updates": {"count": 0, "names": []},
    }
    base.update(overrides)
    return base


@pytest.fixture
def watcher(health):
    box = {"metrics": metrics(), "notes": []}

    def collector(check_updates=False, update_cache=None):
        value = box["metrics"]
        if isinstance(value, Exception):
            raise value
        return value

    w = ph.HealthWatcher(collector=collector,
                         notifier=lambda t, b, l: box["notes"].append((t, b, l)))
    w._box = box
    return w


# ── Thresholds ────────────────────────────────────────────────────────────

def test_defaults_are_sane():
    th = ph.load_thresholds()
    assert th["disk_percent"] == 90.0
    assert th["battery_percent"] == 15.0


def test_thresholds_from_config(health):
    (health / "health_cfg.json").write_text(json.dumps({"disk_percent": 75}))
    assert ph.load_thresholds()["disk_percent"] == 75.0


def test_bad_threshold_value_ignored(health):
    (health / "health_cfg.json").write_text(json.dumps({"disk_percent": "abc"}))
    assert ph.load_thresholds()["disk_percent"] == 90.0


def test_corrupt_thresholds_ignored(health):
    (health / "health_cfg.json").write_text("{broken")
    assert ph.load_thresholds() == ph.DEFAULT_THRESHOLDS


@pytest.mark.parametrize("raw,expected", [
    (10, ph.MIN_INTERVAL_S), (999999, ph.MAX_INTERVAL_S),
    ("x", ph.DEFAULT_INTERVAL_S), (600, 600)])
def test_clamp_interval(raw, expected):
    assert ph.clamp_interval(raw) == expected


# ── Evaluation ───────────────────────────────────────────────────────────

def test_healthy_machine_has_no_findings():
    assert ph.evaluate(metrics()) == []


def test_disk_warning():
    found = ph.evaluate(metrics(disk={"percent": 92.0, "free_gb": 8.0, "path": "/"}))
    assert found[0]["id"] == "disk" and found[0]["severity"] == "warning"
    assert "8.0 GB free" in found[0]["detail"]


def test_disk_critical_at_97():
    found = ph.evaluate(metrics(disk={"percent": 98.0, "free_gb": 1.0, "path": "/"}))
    assert found[0]["severity"] == "critical"


def test_memory_warning():
    found = ph.evaluate(metrics(memory={"percent": 95.0, "available_gb": 0.5,
                                        "total_gb": 16.0}))
    assert any(f["id"] == "memory" for f in found)


def test_load_warning():
    found = ph.evaluate(metrics(load={"load1": 20.0, "cpus": 8, "per_cpu": 2.5}))
    assert any(f["id"] == "load" for f in found)


def test_battery_warning_only_when_unplugged():
    assert ph.evaluate(metrics(battery={"percent": 10.0, "plugged": True})) == []
    found = ph.evaluate(metrics(battery={"percent": 10.0, "plugged": False}))
    assert found[0]["id"] == "battery"


def test_battery_critical_at_5():
    found = ph.evaluate(metrics(battery={"percent": 3.0, "plugged": False}))
    assert found[0]["severity"] == "critical"


def test_temperature_critical():
    found = ph.evaluate(metrics(temperature={"max_c": 95.0}))
    assert found[0]["id"] == "temperature" and found[0]["severity"] == "critical"


def test_failed_services():
    found = ph.evaluate(metrics(services={"count": 2, "names": ["a.service", "b.service"]}))
    assert any(f["id"] == "services" and "a.service" in f["detail"] for f in found)


def test_updates_are_info():
    found = ph.evaluate(metrics(updates={"count": 12, "names": ["firefox", "vim"]}))
    assert found[0]["id"] == "updates" and found[0]["severity"] == "info"
    assert "software update all" in found[0]["fix"]


def test_findings_sorted_by_severity():
    found = ph.evaluate(metrics(
        disk={"percent": 98.0, "free_gb": 1.0, "path": "/"},
        updates={"count": 5, "names": ["x"]},
        memory={"percent": 95.0, "available_gb": 0.5, "total_gb": 16.0}))
    assert found[0]["severity"] == "critical"
    assert found[-1]["severity"] == "info"


def test_missing_probes_are_skipped():
    assert ph.evaluate({"t": 0}) == []


def test_every_finding_has_a_fix():
    found = ph.evaluate(metrics(
        disk={"percent": 99.0, "free_gb": 0.5, "path": "/"},
        temperature={"max_c": 99.0},
        services={"count": 1, "names": ["x.service"]}))
    assert all(f.get("fix") for f in found)


def test_format_all_clear():
    out = ph.format_findings([], metrics())
    assert "Nothing needs attention" in out


def test_format_includes_summary_and_fix():
    m = metrics(disk={"percent": 95.0, "free_gb": 5.0, "path": "/"})
    out = ph.format_findings(ph.evaluate(m), m)
    assert "disk 95.0%" in out and "↳" in out


# ── Probe isolation ───────────────────────────────────────────────────────

def test_probe_disk_returns_numbers():
    out = ph.probe_disk("/")
    assert out == {} or 0 <= out["percent"] <= 100


def test_probe_disk_bad_path():
    assert ph.probe_disk("/definitely/not/here") == {}


def test_probe_memory_shape():
    out = ph.probe_memory()
    assert out == {} or "percent" in out


def test_probe_load_shape():
    out = ph.probe_load()
    assert out == {} or out["cpus"] >= 1


def test_probe_updates_uses_cache(monkeypatch):
    calls = []

    def fake_run(cmd, timeout=0):
        calls.append(cmd)
        return {"output": ""}
    import actions.software_manager as swm
    monkeypatch.setattr(swm, "run_captured", fake_run)
    monkeypatch.setattr(swm, "primary_manager", lambda: "apt-get")
    cache = {"t": 1_800_000_000.0, "value": {"count": 3, "names": ["a"]}}
    out = ph.probe_updates(cache=cache, now=1_800_000_100.0)
    assert out["count"] == 3 and calls == []


def test_probe_updates_refreshes_when_stale(monkeypatch):
    import actions.software_manager as swm
    monkeypatch.setattr(swm, "primary_manager", lambda: "apt-get")
    monkeypatch.setattr(swm, "run_captured", lambda cmd, timeout=0: {
        "output": "firefox/stable 121.0 amd64 [upgradable from: 120.0]"})
    cache = {"t": 1_000_000.0, "value": {"count": 0}}
    out = ph.probe_updates(cache=cache, now=1_800_000_000.0)
    assert out["count"] == 1


def test_collect_survives_broken_probe(monkeypatch):
    monkeypatch.setattr(ph, "probe_disk", lambda *a, **k: 1 / 0)
    monkeypatch.setattr(ph, "probe_memory", lambda: {"percent": 50.0})
    out = ph.collect()
    assert out["disk"] == {} and out["memory"]["percent"] == 50.0


def test_collect_without_updates_skips_repo(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not check updates")
    monkeypatch.setattr(ph, "probe_updates", boom)
    assert "updates" not in ph.collect(check_updates=False)


# ── Watcher ───────────────────────────────────────────────────────────────

def test_off_by_default(watcher):
    assert watcher.running is False


def test_check_once_reports_findings(watcher):
    watcher._box["metrics"] = metrics(disk={"percent": 95.0, "free_gb": 4.0, "path": "/"})
    res = watcher.check_once(announce=False)
    assert res["findings"][0]["id"] == "disk"
    assert watcher._box["notes"] == []


def test_alert_once_then_silent(watcher):
    watcher._box["metrics"] = metrics(disk={"percent": 95.0, "free_gb": 4.0, "path": "/"})
    watcher.check_once()
    assert len(watcher._box["notes"]) == 1
    watcher.check_once()
    watcher.check_once()
    assert len(watcher._box["notes"]) == 1


def test_realerts_when_it_gets_worse(watcher):
    watcher._box["metrics"] = metrics(disk={"percent": 92.0, "free_gb": 8.0, "path": "/"})
    watcher.check_once()
    watcher._box["metrics"] = metrics(disk={"percent": 97.0, "free_gb": 3.0, "path": "/"})
    watcher.check_once()
    assert len(watcher._box["notes"]) == 2


def test_clears_and_can_alert_again(watcher):
    watcher._box["metrics"] = metrics(disk={"percent": 95.0, "free_gb": 4.0, "path": "/"})
    watcher.check_once()
    watcher._box["metrics"] = metrics()
    res = watcher.check_once()
    assert "disk" in res["cleared"]
    watcher._box["metrics"] = metrics(disk={"percent": 95.0, "free_gb": 4.0, "path": "/"})
    watcher.check_once()
    assert len(watcher._box["notes"]) == 2


def test_collector_failure_is_contained(watcher):
    watcher._box["metrics"] = RuntimeError("probe exploded")
    res = watcher.check_once()
    assert res["findings"] == [] and res["error"]


def test_notifier_failure_is_contained(health):
    def boom(t, b, l):
        raise RuntimeError("channel down")

    w = ph.HealthWatcher(collector=lambda **k: metrics(
        disk={"percent": 95.0, "free_gb": 4.0, "path": "/"}), notifier=boom)
    res = w.check_once()
    assert res["findings"]


def test_state_persists(health, watcher):
    watcher._box["metrics"] = metrics(disk={"percent": 95.0, "free_gb": 4.0, "path": "/"})
    watcher.check_once(announce=False)
    fresh = ph.HealthWatcher(collector=lambda **k: metrics())
    assert "disk" in fresh.active


def test_history_capped(health, watcher):
    for _ in range(ph.HISTORY_LIMIT + 10):
        watcher.check_once(announce=False)
    assert len(watcher.history) == ph.HISTORY_LIMIT


def test_start_and_stop(watcher):
    msg = watcher.start(600)
    assert "watch on" in msg and watcher.running is True
    assert "stopped" in watcher.stop().lower()
    assert watcher.running is False


def test_start_twice(watcher):
    watcher.start(600)
    assert "already running" in watcher.start(600)
    watcher.stop()


def test_stop_when_off(watcher):
    assert "isn't running" in watcher.stop()


def test_start_clamps(watcher):
    watcher.start(1)
    assert watcher.interval == ph.MIN_INTERVAL_S
    watcher.stop()


def test_corrupt_state_ignored(health):
    (health / "health.json").write_text("{broken")
    assert ph.HealthWatcher().active == {}


# ── Tool surface ──────────────────────────────────────────────────────────

def test_help(health):
    assert "read-only" in ph.pc_health({"action": "help"})


def test_status_says_opt_in(health):
    assert "opt-in" in ph.pc_health({"action": "status"})


def test_check_action(health, monkeypatch):
    w = ph.HealthWatcher(collector=lambda **k: metrics())
    monkeypatch.setattr(ph, "get_watcher", lambda: w)
    out = ph.pc_health({"action": "check"})
    assert "Nothing needs attention" in out


def test_check_reports_issue(health, monkeypatch):
    w = ph.HealthWatcher(collector=lambda **k: metrics(
        disk={"percent": 96.0, "free_gb": 2.0, "path": "/"}))
    monkeypatch.setattr(ph, "get_watcher", lambda: w)
    out = ph.pc_health({"action": "check"})
    assert "Disk 96.0% full" in out


def test_start_stop_actions(health):
    assert "watch on" in ph.pc_health({"action": "start", "interval": "600"})
    assert "stopped" in ph.pc_health({"action": "stop"}).lower()


def test_history_empty(health):
    assert "No check-ups" in ph.pc_health({"action": "history"})


def test_history_after_check(health, monkeypatch):
    w = ph.HealthWatcher(collector=lambda **k: metrics())
    monkeypatch.setattr(ph, "get_watcher", lambda: w)
    ph.pc_health({"action": "check"})
    assert "all clear" in ph.pc_health({"action": "history"})


def test_top_action(health):
    out = ph.pc_health({"action": "top"})
    assert isinstance(out, str) and out


def test_dispatcher_never_raises(health, monkeypatch):
    monkeypatch.setattr(ph, "get_watcher", lambda: 1 / 0)
    out = ph.pc_health({"action": "check"})
    assert isinstance(out, str) and out
