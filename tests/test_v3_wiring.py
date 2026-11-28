"""Offline integration tests for the v3 wiring (setup-in-UI + 7 new agents).

Parses main.py / executor.py / planner.py with `ast` — main.py is never
imported, since it pulls in audio and GUI dependencies. Also asserts the
first-run path no longer builds a tkinter dialog on a worker thread.
"""

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

NEW_TOOLS = ["setup_control", "shopping_manager", "social_inbox",
             "software_manager", "vision_agent", "booking_agent",
             "user_profile", "pc_health"]

MODULES = {
    "setup_control": "core/setup_flow.py",
    "shopping_manager": "actions/shopping_manager.py",
    "social_inbox": "core/social_inbox.py",
    "software_manager": "actions/software_manager.py",
    "vision_agent": "actions/vision_agent.py",
    "booking_agent": "actions/booking_agent.py",
    "user_profile": "core/user_profile.py",
    "pc_health": "core/pc_health.py",
}


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def declarations():
    tree = ast.parse(read("main.py"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == "TOOL_DECLARATIONS":
                    return ast.literal_eval(node.value)
    raise AssertionError("TOOL_DECLARATIONS not found")


# ── Declarations ───────────────────────────────────────────────────────────

def test_no_duplicate_declarations(declarations):
    names = [d["name"] for d in declarations]
    assert len(names) == len(set(names))


@pytest.mark.parametrize("tool", NEW_TOOLS)
def test_tool_declared(declarations, tool):
    assert tool in [d["name"] for d in declarations]


@pytest.mark.parametrize("tool", NEW_TOOLS)
def test_declaration_requires_action(declarations, tool):
    decl = next(d for d in declarations if d["name"] == tool)
    assert "action" in decl["parameters"]["properties"]
    assert "action" in decl["parameters"]["required"]


@pytest.mark.parametrize("tool", NEW_TOOLS)
def test_declaration_described(declarations, tool):
    decl = next(d for d in declarations if d["name"] == tool)
    assert len(decl["description"]) > 60


@pytest.mark.parametrize("tool", NEW_TOOLS)
def test_imported_in_main(tool):
    assert re.search(rf"^from [\w.]+ +import {tool}$", read("main.py"), re.M), tool


@pytest.mark.parametrize("tool", NEW_TOOLS)
def test_dispatched_in_main(tool):
    src = read("main.py")
    assert f'elif name == "{tool}":' in src
    block = src.split(f'elif name == "{tool}":', 1)[1][:400]
    assert f"{tool}(parameters=args" in block
    assert "player=self.ui" in block and "speak=self.speak" in block


@pytest.mark.parametrize("tool", NEW_TOOLS)
def test_dispatched_in_executor(tool):
    src = read("agent/executor.py")
    assert f'elif tool == "{tool}":' in src
    block = src.split(f'elif tool == "{tool}":', 1)[1][:300]
    assert f"import {tool}" in block
    assert "parameters=parameters" in block


@pytest.mark.parametrize("tool", NEW_TOOLS)
def test_documented_for_planner(tool):
    src = read("agent/planner.py")
    assert re.search(rf"^{tool}$", src, re.M), tool


@pytest.mark.parametrize("tool,path", sorted(MODULES.items()))
def test_module_exists_and_compiles(tool, path):
    src = read(path)
    ast.parse(src)
    assert f"def {tool}(" in src


@pytest.mark.parametrize("tool,path", sorted(MODULES.items()))
def test_dispatcher_is_crash_guarded(tool, path):
    src = read(path)
    assert f'@safe_tool("{tool}")' in src


@pytest.mark.parametrize("tool,path", sorted(MODULES.items()))
def test_no_module_level_third_party_imports(tool, path):
    """CI installs only pytest: heavy imports must stay inside functions."""
    tree = ast.parse(read(path))
    banned = {"requests", "playwright", "psutil", "pyautogui", "openai",
              "google", "anthropic", "PyQt6", "tkinter", "selenium", "PIL"}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in banned, f"{path}: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in banned, f"{path}: {node.module}"


# ── Setup lives in the UI ──────────────────────────────────────────────────

def test_main_waits_for_ui_setup():
    src = read("main.py")
    assert "from core.setup_flow import" in src
    assert "request_setup()" in src
    assert "wait_for_setup(timeout=900)" in src
    assert "ui.show_setup_overlay()" in src


def test_terminal_wizard_is_only_a_fallback():
    src = read("main.py")
    runner = src.split("def runner():", 1)[1][:2600]
    # The wizard call must sit behind the "not answered" branch.
    assert "answered is None" in runner
    assert runner.index("wait_for_setup") < runner.index("run_setup_wizard()")


def test_ui_polls_for_setup_on_gui_thread():
    src = read("ui.py")
    assert "_poll_setup_request" in src
    assert "self._setup_poll = QTimer(self)" in src
    assert "def show_setup_overlay(self)" in src


def test_ui_setup_raises_the_window():
    src = read("ui.py")
    show = src.split("def _show_setup(self):", 1)[1][:1400]
    assert "self.raise_()" in show and "self.activateWindow()" in show


def test_setup_overlay_collects_three_providers():
    src = read("ui.py")
    overlay = src.split("class SetupOverlay(QWidget):", 1)[1][:6000]
    for provider in ("gemini", "groq", "claude"):
        assert f'("{provider}"' in overlay, provider
    assert "submitted = pyqtSignal(dict)" in overlay


def test_setup_overlay_validates_before_submit():
    src = read("ui.py")
    submit = src.split("def _submit(self):", 1)[1][:1800]
    assert "validate_key" in submit
    assert "self.submitted.emit(values)" in submit


def test_ui_saves_through_shared_flow():
    src = read("ui.py")
    assert "def _on_setup_submitted(self, values: dict)" in src
    assert "from core.setup_flow import submit_setup" in src


def test_setup_flow_has_no_gui_toolkit():
    """The bridge must stay Qt-free and tkinter-free (docstrings may mention them)."""
    tree = ast.parse(read("core/setup_flow.py"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "tkinter" not in imported
    assert "PyQt6" not in imported


# ── Safety contracts that must not regress ────────────────────────────────

def test_daemon_still_off_by_default(monkeypatch, tmp_path):
    """Behavioural, not textual: with no env var and no config it must be False."""
    import importlib.util
    monkeypatch.delenv("JARVIS_DAEMON", raising=False)
    spec = importlib.util.spec_from_file_location("_daemon_probe", ROOT / "core" / "daemon.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.daemon_enabled_by_default(tmp_path / "absent.json") is False
    monkeypatch.setenv("JARVIS_DAEMON", "1")
    assert mod.daemon_enabled_by_default(tmp_path / "absent.json") is True


def test_watchers_do_not_auto_start():
    for path in ("core/social_inbox.py", "core/pc_health.py"):
        src = read(path)
        assert "self.running = False" in src
        # No thread is started at import time.
        tree = ast.parse(src)
        for node in tree.body:
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                name = getattr(node.value.func, "attr", "")
                assert name not in ("start", "check_once"), path


def test_shopping_never_pays():
    src = read("actions/shopping_manager.py")
    assert "I do not pay or place orders" in src
    assert "CONFIRM_TEXT" in src


def test_booking_never_enters_payment():
    src = read("actions/booking_agent.py")
    assert "PAYMENT_WORDS" in src
    assert "don't enter card" in src


def test_software_blocklist_present():
    src = read("actions/software_manager.py")
    assert "BLOCKED_PATTERNS" in src
    assert "def command_risk" in src


def test_social_inbox_is_read_only():
    src = read("core/social_inbox.py")
    assert "Read-only" in src
    assert "def op_dm_send" not in src


def test_profile_passwords_masked_by_default():
    src = read("core/user_profile.py")
    assert "def mask(" in src
    assert "reveal" in src


def test_vision_providers_are_lazy():
    src = read("actions/vision_agent.py")
    assert "import requests" in src
    tree = ast.parse(src)
    assert not any(isinstance(n, ast.Import) and
                   any(a.name == "requests" for a in n.names)
                   for n in tree.body)
