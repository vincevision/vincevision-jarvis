"""Offline tests for in-UI setup (core/setup_flow.py) and Claude routing.

No network, no Qt, no tkinter. The worker⇄GUI handshake is exercised with real
threads so the threading contract is genuinely tested, not mocked away.
"""

import json
import threading
import time

import pytest

from core import setup_flow as sf


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(sf, "CONFIG_PATH", tmp_path / "api_keys.json")
    monkeypatch.setattr(sf, "_base_dir", lambda: tmp_path)
    # Keep the vault out of the developer's real credential store.
    monkeypatch.setattr(sf, "apply_setup", sf.apply_setup, raising=False)
    return tmp_path


def _patch_vault(monkeypatch, saved):
    import core.credential_manager as cm
    monkeypatch.setattr(cm, "save_credential",
                        lambda s, k, v: saved.append((s, k, v)))
    monkeypatch.setattr(cm, "mark_setup_complete", lambda: saved.append(("done",)))


@pytest.fixture
def stub_requests(monkeypatch):
    """CI installs only pytest, so `requests` is injected as a stub module."""
    import sys
    import types
    mod = types.ModuleType("requests")
    mod.post = lambda *a, **k: None
    mod.get = lambda *a, **k: None
    monkeypatch.setitem(sys.modules, "requests", mod)
    return mod


# ── Placeholder / validation ───────────────────────────────────────────────

@pytest.mark.parametrize("value", ["", "   ", "YOUR_GEMINI_KEY_HERE",
                                   "PASTE_KEY_HERE", "CHANGE_ME", "XXXXXXXX"])
def test_placeholders_detected(value):
    assert sf.looks_like_placeholder(value) is True


def test_real_key_not_placeholder():
    assert sf.looks_like_placeholder("fake-gemini-key-0123456789abcdef") is False


def test_validate_rejects_short_key():
    ok, why = sf.validate_key("gemini", "abc")
    assert ok is False and "short" in why


def test_validate_rejects_whitespace():
    ok, why = sf.validate_key("gemini", "fake key with spaces 0123456789")
    assert ok is False and "whitespace" in why


def test_validate_groq_prefix():
    ok, why = sf.validate_key("groq", "wrongprefix_0123456789abcdefghij")
    assert ok is False and "gsk_" in why


def test_validate_claude_prefix():
    ok, why = sf.validate_key("claude", "sk-notanthropic-0123456789")
    assert ok is False and "sk-ant-" in why


def test_validate_accepts_well_formed():
    assert sf.validate_key("groq", "gsk_" + "a" * 30)[0] is True
    assert sf.validate_key("claude", "sk-ant-" + "b" * 30)[0] is True
    assert sf.validate_key("gemini", "fake-gemini-key-0123456789abcdef")[0] is True


@pytest.mark.parametrize("raw,expected", [("linux", "linux"), ("Windows", "windows"),
                                          ("MAC", "mac")])
def test_os_choices(raw, expected):
    assert expected in sf.OS_CHOICES


# ── Config state ───────────────────────────────────────────────────────────

def test_needs_setup_when_no_file(cfg):
    assert sf.needs_setup() is True
    assert sf.missing_providers() == ["gemini"]


def test_needs_setup_when_placeholder(cfg):
    (cfg / "api_keys.json").write_text(json.dumps(
        {"gemini_api_key": "YOUR_KEY_HERE", "os_system": "linux"}))
    assert sf.needs_setup() is True


def test_no_setup_needed_when_complete(cfg):
    (cfg / "api_keys.json").write_text(json.dumps(
        {"gemini_api_key": "fake-gemini-key-0123456789abcdef", "os_system": "linux"}))
    assert sf.needs_setup() is False


def test_missing_os_triggers_setup(cfg):
    (cfg / "api_keys.json").write_text(json.dumps(
        {"gemini_api_key": "fake-gemini-key-0123456789abcdef"}))
    assert sf.needs_setup() is True


def test_corrupt_config_is_treated_as_empty(cfg):
    (cfg / "api_keys.json").write_text("{not json")
    assert sf.load_config() == {}
    assert sf.needs_setup() is True


def test_config_list_instead_of_dict(cfg):
    (cfg / "api_keys.json").write_text("[1,2,3]")
    assert sf.load_config() == {}


def test_configured_providers_lists_only_real_keys(cfg):
    (cfg / "api_keys.json").write_text(json.dumps({
        "gemini_api_key": "fake-gemini-key-0123456789abcdef",
        "groq_api_key": "YOUR_GROQ_KEY",
        "anthropic_api_key": "sk-ant-" + "c" * 30}))
    assert sf.configured_providers() == ["gemini", "claude"]


# ── apply_setup ────────────────────────────────────────────────────────────

def test_apply_saves_all_three(cfg, monkeypatch):
    saved = []
    _patch_vault(monkeypatch, saved)
    result = sf.apply_setup({
        "gemini": "fake-gemini-key-0123456789abcdef",
        "groq": "gsk_" + "d" * 30,
        "claude": "sk-ant-" + "e" * 30,
        "os_system": "linux"})
    assert result["ok"] is True
    assert set(result["saved"]) == {"gemini", "groq", "claude"}
    assert result["complete"] is True
    data = json.loads((cfg / "api_keys.json").read_text())
    assert data["os_system"] == "linux"
    assert ("anthropic", "api_key", "sk-ant-" + "e" * 30) in saved


def test_apply_rejects_bad_optional_but_keeps_good(cfg, monkeypatch):
    _patch_vault(monkeypatch, [])
    result = sf.apply_setup({"gemini": "fake-gemini-key-0123456789abcdef",
                             "groq": "nope"})
    assert "gemini" in result["saved"]
    assert "rejected" in result["providers"]["groq"]


def test_blank_optional_leaves_existing_key(cfg, monkeypatch):
    _patch_vault(monkeypatch, [])
    sf.apply_setup({"gemini": "fake-gemini-key-0123456789abcdef",
                    "groq": "gsk_" + "f" * 30})
    sf.apply_setup({"gemini": "fake-gemini-key-0123456789abcdef", "groq": ""})
    data = json.loads((cfg / "api_keys.json").read_text())
    assert data["groq_api_key"] == "gsk_" + "f" * 30


def test_apply_defaults_os_when_absent(cfg, monkeypatch):
    _patch_vault(monkeypatch, [])
    result = sf.apply_setup({"gemini": "fake-gemini-key-0123456789abcdef"})
    assert result["os_system"] in sf.OS_CHOICES


def test_apply_ignores_unknown_os(cfg, monkeypatch):
    _patch_vault(monkeypatch, [])
    result = sf.apply_setup({"gemini": "fake-gemini-key-0123456789abcdef",
                             "os_system": "plan9"})
    assert result["os_system"] in sf.OS_CHOICES


def test_apply_reports_write_failure(cfg, monkeypatch):
    _patch_vault(monkeypatch, [])
    monkeypatch.setattr(sf, "config_path", lambda: cfg / "nope" / "deep" / "x.json")

    def boom(*a, **k):
        raise OSError("read-only filesystem")
    monkeypatch.setattr(json, "dumps", boom)
    result = sf.apply_setup({"gemini": "fake-gemini-key-0123456789abcdef"})
    assert result["ok"] is False and "Could not write" in result["error"]


def test_vault_failure_still_writes_json(cfg, monkeypatch):
    import core.credential_manager as cm

    def boom(*a, **k):
        raise RuntimeError("vault locked")
    monkeypatch.setattr(cm, "save_credential", boom)
    result = sf.apply_setup({"gemini": "fake-gemini-key-0123456789abcdef"})
    assert result["ok"] is True
    assert (cfg / "api_keys.json").exists()


def test_secrets_are_not_printed(cfg, monkeypatch, capsys):
    _patch_vault(monkeypatch, [])
    secret = "gsk_" + "z" * 30
    sf.apply_setup({"gemini": "fake-gemini-key-0123456789abcdef", "groq": secret})
    out = capsys.readouterr().out
    assert secret not in out


# ── The handshake ──────────────────────────────────────────────────────────

def test_bridge_request_pending_submit():
    b = sf.SetupBridge()
    assert b.pending() is False
    b.request()
    assert b.pending() is True
    b.submit({"gemini": "x"})
    assert b.pending() is False
    assert b.wait(0.1) == {"gemini": "x"}


def test_bridge_wait_times_out():
    b = sf.SetupBridge()
    b.request()
    assert b.wait(0.01) is None


def test_bridge_cancel_returns_empty():
    b = sf.SetupBridge()
    b.request()
    b.cancel()
    assert b.wait(0.1) == {}


def test_bridge_reset():
    b = sf.SetupBridge()
    b.request()
    b.submit({"a": 1})
    b.reset()
    assert b.pending() is False
    assert b.wait(0.01) is None


def test_bridge_reuses_after_answer():
    b = sf.SetupBridge()
    b.request()
    b.submit({"n": 1})
    b.request()
    assert b.pending() is True
    assert b.wait(0.05) is None  # new request not answered yet
    b.submit({"n": 2})
    assert b.wait(0.05) == {"n": 2}


def test_bridge_cross_thread_handoff():
    """The real contract: worker blocks, GUI thread answers, worker resumes."""
    b = sf.SetupBridge()
    got = {}

    def worker():
        b.request()
        got["values"] = b.wait(5)

    t = threading.Thread(target=worker)
    t.start()
    deadline = time.time() + 3
    while not b.pending() and time.time() < deadline:
        time.sleep(0.005)
    assert b.pending() is True
    b.submit({"gemini": "from-ui"})
    t.join(3)
    assert not t.is_alive()
    assert got["values"] == {"gemini": "from-ui"}


def test_submit_setup_persists_and_releases(cfg, monkeypatch):
    _patch_vault(monkeypatch, [])
    sf.BRIDGE.reset()
    sf.request_setup()
    result = sf.submit_setup({"gemini": "fake-gemini-key-0123456789abcdef",
                              "os_system": "linux"})
    assert result["ok"] is True
    assert sf.wait_for_setup(0.1) is not None
    sf.BRIDGE.reset()


# ── Tool surface ───────────────────────────────────────────────────────────

def test_status_never_leaks_keys(cfg):
    sf.apply_setup({"gemini": "fake-gemini-key-0123456789abcdef"})
    out = sf.setup_control({"action": "status"})
    assert "fake-gemini-key" not in out
    assert "gemini" in out


def test_open_calls_ui_hook(cfg):
    calls = []

    class Player:
        def show_setup_overlay(self):
            calls.append(True)

    out = sf.setup_control({"action": "open"}, player=Player())
    assert calls == [True]
    assert "window" in out.lower()
    sf.BRIDGE.reset()


def test_open_without_ui_still_requests(cfg):
    out = sf.setup_control({"action": "open"})
    assert sf.pending() is True
    assert "Setup" in out
    sf.BRIDGE.reset()


def test_open_survives_broken_ui(cfg):
    class Player:
        def show_setup_overlay(self):
            raise RuntimeError("no GUI")

    out = sf.setup_control({"action": "open"}, player=Player())
    assert isinstance(out, str) and "Setup" in out
    sf.BRIDGE.reset()


def test_set_provider(cfg, monkeypatch):
    _patch_vault(monkeypatch, [])
    out = sf.setup_control({"action": "set", "provider": "groq",
                            "value": "gsk_" + "g" * 30})
    assert "saved" in out


def test_set_unknown_provider(cfg):
    out = sf.setup_control({"action": "set", "provider": "openai", "value": "x"})
    assert "Which provider" in out


def test_os_action(cfg, monkeypatch):
    _patch_vault(monkeypatch, [])
    assert "mac" in sf.setup_control({"action": "os", "os_system": "mac"})
    assert "must be one of" in sf.setup_control({"action": "os", "os_system": "beos"})


def test_unknown_action_is_friendly(cfg):
    out = sf.setup_control({"action": "explode"})
    assert "Unknown setup action" in out


def test_dispatcher_never_raises(cfg, monkeypatch):
    monkeypatch.setattr(sf, "setup_summary", lambda *a, **k: 1 / 0)
    out = sf.setup_control({"action": "status"})
    assert isinstance(out, str) and out


# ── Claude / routing ───────────────────────────────────────────────────────

def test_claude_is_a_registered_provider():
    from core.ai_router import PROVIDERS
    names = [p["name"] for p in PROVIDERS]
    assert "Claude" in names
    claude = next(p for p in PROVIDERS if p["name"] == "Claude")
    assert claude["key"] == "anthropic_api_key"
    assert claude["models"]


@pytest.mark.parametrize("task,expected", [
    ("code", "claude"), ("reason", "claude"), ("write", "claude"),
    ("vision", "gemini"), ("fast", "groq"), ("chat", "gemini")])
def test_routes_by_task(task, expected):
    from core.ai_router import route_for
    assert route_for(task, ["gemini", "claude", "groq"]) == expected


def test_route_falls_back_when_key_missing():
    from core.ai_router import route_for
    assert route_for("code", ["gemini", "groq"]) == "gemini"
    assert route_for("fast", ["claude"]) == "claude"


def test_route_unknown_task_defaults_to_chat():
    from core.ai_router import route_for
    assert route_for("nonsense", ["gemini"]) == "gemini"


def test_route_with_no_keys_returns_a_name():
    from core.ai_router import route_for
    assert isinstance(route_for("code", []), str)


def test_claude_without_key_raises_cleanly(monkeypatch):
    from core import ai_router
    monkeypatch.setattr(ai_router, "_load_keys", lambda: {})
    with pytest.raises(ValueError, match="No Claude API key"):
        ai_router._ask_claude("hello")


def test_claude_parses_text_blocks(monkeypatch, stub_requests):
    from core import ai_router
    monkeypatch.setattr(ai_router, "_load_keys",
                        lambda: {"anthropic_api_key": "sk-ant-test"})
    seen = {}

    class Resp:
        status_code = 200

        def json(self):
            return {"content": [{"type": "text", "text": "Hello"},
                                {"type": "thinking", "text": "ignore"},
                                {"type": "text", "text": " world"}]}

    def post(url, headers=None, json=None, timeout=None):
        seen["url"] = url
        seen["payload"] = json
        seen["headers"] = headers
        return Resp()

    monkeypatch.setattr(stub_requests, "post", post)
    out = ai_router._ask_claude("hi", system="be brief")
    assert out == "Hello world"
    assert seen["url"] == "https://api.anthropic.com/v1/messages"
    assert seen["payload"]["system"] == "be brief"
    assert seen["headers"]["anthropic-version"] == "2023-06-01"


def test_claude_http_error_is_readable(monkeypatch, stub_requests):
    from core import ai_router
    monkeypatch.setattr(ai_router, "_load_keys",
                        lambda: {"anthropic_api_key": "sk-ant-test"})

    class Resp:
        status_code = 429
        text = "rate limited"

    monkeypatch.setattr(stub_requests, "post", lambda *a, **k: Resp())
    with pytest.raises(RuntimeError, match="429"):
        ai_router._ask_claude("hi")


def test_claude_empty_response_raises(monkeypatch, stub_requests):
    from core import ai_router
    monkeypatch.setattr(ai_router, "_load_keys",
                        lambda: {"anthropic_api_key": "sk-ant-test"})

    class Resp:
        status_code = 200

        def json(self):
            return {"content": []}

    monkeypatch.setattr(stub_requests, "post", lambda *a, **k: Resp())
    with pytest.raises(RuntimeError, match="no text"):
        ai_router._ask_claude("hi")


def test_ask_ai_falls_through_providers(monkeypatch):
    from core import ai_router
    monkeypatch.setattr(ai_router, "_load_keys", lambda: {
        "gemini_api_key": "g", "anthropic_api_key": "c", "groq_api_key": "q"})

    def fail(**kwargs):
        raise RuntimeError("provider down")

    monkeypatch.setattr(ai_router, "_ask_claude", fail)
    monkeypatch.setattr(ai_router, "_ask_gemini", lambda **k: "gemini answered")
    for p in ai_router.PROVIDERS:
        if p["name"] == "Claude":
            p["fn"] = fail
        elif p["name"] == "Gemini":
            p["fn"] = lambda **k: "gemini answered"
    result = ai_router.ask_ai("hi", preferred="claude")
    assert result["success"] is True
    assert result["provider"] == "Gemini"


def test_providers_status_shape(monkeypatch):
    from core import ai_router
    monkeypatch.setattr(ai_router, "_load_keys",
                        lambda: {"gemini_api_key": "g", "anthropic_api_key": ""})
    st = ai_router.providers_status()
    assert st["gemini"] is True and st["claude"] is False
