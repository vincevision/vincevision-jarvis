"""Offline tests for vision (actions/vision_agent.py).

No network and no real screenshots: `requests` is a stub module (CI installs
only pytest) and the providers are faked. Covers image resolution, size limits,
provider fallback, and honest failure messages.
"""

import base64
import sys
import types

import pytest

from actions import vision_agent as va


@pytest.fixture
def stub_requests(monkeypatch):
    mod = types.ModuleType("requests")
    mod.post = lambda *a, **k: None
    mod.get = lambda *a, **k: None
    monkeypatch.setitem(sys.modules, "requests", mod)
    return mod


@pytest.fixture
def vis(tmp_path, monkeypatch):
    monkeypatch.setattr(va, "_base_dir", lambda: tmp_path)
    monkeypatch.setattr(va, "SCREENSHOT_DIR", tmp_path / "shots")
    monkeypatch.setenv("JARVIS_PACE", "0")
    monkeypatch.setenv("JARVIS_SHOW_ME", "1")
    return tmp_path


@pytest.fixture
def image(vis):
    # A tiny valid PNG header is enough — the providers are faked.
    path = vis / "photo.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 200)
    return path


# ── Helpers ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name,expected", [
    ("a.png", "image/png"), ("a.JPG", "image/jpeg"), ("a.jpeg", "image/jpeg"),
    ("a.webp", "image/webp"), ("a.gif", "image/gif"), ("a.unknown", "image/png")])
def test_guess_mime(name, expected):
    assert va.guess_mime(name) == expected


@pytest.mark.parametrize("name,expected", [
    ("a.png", True), ("a.jpg", True), ("a.txt", False), ("a.pdf", False)])
def test_is_image(name, expected):
    assert va.is_image(name) is expected


def test_resolve_absolute(image):
    assert va.resolve_image(str(image)) == image


def test_resolve_relative(vis, image):
    assert va.resolve_image("photo.png") == image


def test_resolve_missing(vis):
    assert va.resolve_image("nope.png") is None


def test_resolve_non_image(vis):
    txt = vis / "notes.txt"
    txt.write_text("hi")
    assert va.resolve_image(str(txt)) is None


def test_resolve_empty():
    assert va.resolve_image("") is None


def test_resolve_strips_quotes(image):
    assert va.resolve_image(f'"{image}"') == image


def test_load_image_bytes(image):
    data, mime = va.load_image_bytes(image)
    assert data and mime == "image/png"


def test_load_rejects_oversize(vis, monkeypatch):
    big = vis / "big.png"
    big.write_bytes(b"x" * 100)
    monkeypatch.setattr(va, "MAX_IMAGE_BYTES", 10)
    with pytest.raises(ValueError, match="limit"):
        va.load_image_bytes(big)


# ── Providers ─────────────────────────────────────────────────────────────

def test_gemini_vision_requires_key(monkeypatch):
    monkeypatch.setattr(va, "_keys", lambda: {})
    with pytest.raises(ValueError, match="No Gemini API key"):
        va.ask_gemini_vision([(b"x", "image/png")], "what is this?")


def test_claude_vision_requires_key(monkeypatch):
    monkeypatch.setattr(va, "_keys", lambda: {})
    with pytest.raises(ValueError, match="No Claude API key"):
        va.ask_claude_vision([(b"x", "image/png")], "what is this?")


def test_gemini_vision_sends_base64(monkeypatch, stub_requests):
    monkeypatch.setattr(va, "_keys", lambda: {"gemini_api_key": "fake-key"})
    seen = {}

    class Resp:
        status_code = 200

        def json(self):
            return {"candidates": [{"content": {"parts": [{"text": "a cat"}]}}]}

    def post(url, json=None, timeout=None):
        seen["url"], seen["payload"] = url, json
        return Resp()
    monkeypatch.setattr(stub_requests, "post", post)
    out = va.ask_gemini_vision([(b"abc", "image/png")], "describe")
    assert out == "a cat"
    parts = seen["payload"]["contents"][0]["parts"]
    assert parts[0]["text"] == "describe"
    assert parts[1]["inline_data"]["data"] == base64.b64encode(b"abc").decode()


def test_gemini_vision_http_error(monkeypatch, stub_requests):
    monkeypatch.setattr(va, "_keys", lambda: {"gemini_api_key": "k"})

    class Resp:
        status_code = 400
        text = "bad request"
    monkeypatch.setattr(stub_requests, "post", lambda *a, **k: Resp())
    with pytest.raises(RuntimeError, match="400"):
        va.ask_gemini_vision([(b"x", "image/png")], "q")


def test_gemini_vision_empty_answer(monkeypatch, stub_requests):
    monkeypatch.setattr(va, "_keys", lambda: {"gemini_api_key": "k"})

    class Resp:
        status_code = 200

        def json(self):
            return {"candidates": []}
    monkeypatch.setattr(stub_requests, "post", lambda *a, **k: Resp())
    with pytest.raises(RuntimeError, match="no description"):
        va.ask_gemini_vision([(b"x", "image/png")], "q")


def test_claude_vision_payload(monkeypatch, stub_requests):
    monkeypatch.setattr(va, "_keys", lambda: {"anthropic_api_key": "sk-ant-x"})
    seen = {}

    class Resp:
        status_code = 200

        def json(self):
            return {"content": [{"type": "text", "text": "a dog"}]}

    def post(url, headers=None, json=None, timeout=None):
        seen["payload"] = json
        seen["headers"] = headers
        return Resp()
    monkeypatch.setattr(stub_requests, "post", post)
    assert va.ask_claude_vision([(b"abc", "image/jpeg")], "describe") == "a dog"
    content = seen["payload"]["messages"][0]["content"]
    assert content[0]["type"] == "image"
    assert content[0]["source"]["media_type"] == "image/jpeg"
    assert content[-1]["text"] == "describe"


def test_claude_vision_http_error(monkeypatch, stub_requests):
    monkeypatch.setattr(va, "_keys", lambda: {"anthropic_api_key": "k"})

    class Resp:
        status_code = 529
        text = "overloaded"
    monkeypatch.setattr(stub_requests, "post", lambda *a, **k: Resp())
    with pytest.raises(RuntimeError, match="529"):
        va.ask_claude_vision([(b"x", "image/png")], "q")


def test_analyze_prefers_named_provider():
    calls = []

    def gem(images, q):
        calls.append("gemini")
        return "gemini answer"

    def claude(images, q):
        calls.append("claude")
        return "claude answer"

    import unittest.mock as mock
    with mock.patch.object(va, "VISION_PROVIDERS",
                           (("gemini", gem), ("claude", claude))):
        res = va.analyze([(b"x", "image/png")], "q", preferred="claude")
    assert res["ok"] is True and res["provider"] == "claude"
    assert calls == ["claude"]


def test_analyze_falls_back():
    def broken(images, q):
        raise RuntimeError("no key")

    def works(images, q):
        return "fallback answer"

    import unittest.mock as mock
    with mock.patch.object(va, "VISION_PROVIDERS",
                           (("gemini", broken), ("claude", works))):
        res = va.analyze([(b"x", "image/png")], "q")
    assert res["ok"] is True and res["provider"] == "claude"
    assert res["errors"] and "no key" in res["errors"][0]


def test_analyze_all_fail():
    def broken(images, q):
        raise RuntimeError("down")

    import unittest.mock as mock
    with mock.patch.object(va, "VISION_PROVIDERS",
                           (("gemini", broken), ("claude", broken))):
        res = va.analyze([(b"x", "image/png")], "q")
    assert res["ok"] is False and len(res["errors"]) == 2


# ── Image gathering ───────────────────────────────────────────────────────

def test_gather_from_path(image):
    images, labels, err = va._gather({"path": str(image)})
    assert len(images) == 1 and not err


def test_gather_multiple(image, vis):
    second = vis / "two.jpg"
    second.write_bytes(b"\xff\xd8" + b"0" * 50)
    images, labels, err = va._gather({"path": str(image), "path2": str(second)})
    assert len(images) == 2 and not err


def test_gather_list(image):
    images, _, err = va._gather({"paths": [str(image), str(image)]})
    assert len(images) == 2 and not err


def test_gather_comma_string(image):
    images, _, err = va._gather({"images": f"{image},{image}"})
    assert len(images) == 2 and not err


def test_gather_caps_count(image):
    images, _, _ = va._gather({"paths": [str(image)] * 10})
    assert len(images) == va.MAX_IMAGES


def test_gather_missing_file(vis):
    _, _, err = va._gather({"path": "ghost.png"})
    assert "No readable image" in err


def test_gather_no_input():
    _, _, err = va._gather({})
    assert "Give me an image" in err


def test_gather_bad_url(monkeypatch):
    monkeypatch.setattr(va, "fetch_image", lambda url: None)
    _, _, err = va._gather({"url": "https://x.com/a.png"})
    assert "Could not download" in err


def test_fetch_rejects_non_http():
    assert va.fetch_image("file:///etc/passwd") is None


def test_fetch_rejects_non_image_content(vis, monkeypatch, stub_requests):
    class Resp:
        status_code = 200
        headers = {"content-type": "text/html"}

        def iter_content(self, n):
            return [b"<html>"]
    monkeypatch.setattr(stub_requests, "get", lambda *a, **k: Resp())
    assert va.fetch_image("https://x.com/page", dest_dir=vis) is None


def test_fetch_saves_image(vis, monkeypatch, stub_requests):
    class Resp:
        status_code = 200
        headers = {"content-type": "image/png"}

        def iter_content(self, n):
            return [b"\x89PNG", b"data"]
    monkeypatch.setattr(stub_requests, "get", lambda *a, **k: Resp())
    got = va.fetch_image("https://x.com/a.png", dest_dir=vis / "dl")
    assert got is not None and got.exists()


def test_fetch_http_error(vis, monkeypatch, stub_requests):
    class Resp:
        status_code = 404
        headers = {}
    monkeypatch.setattr(stub_requests, "get", lambda *a, **k: Resp())
    assert va.fetch_image("https://x.com/a.png", dest_dir=vis) is None


# ── Dispatcher ────────────────────────────────────────────────────────────

def test_help(vis):
    assert "Vision" in va.vision_agent({"action": "help"})


def test_providers_without_keys(vis, monkeypatch):
    monkeypatch.setattr(va, "_keys", lambda: {})
    out = va.vision_agent({"action": "providers"})
    assert "Add a key" in out


def test_providers_with_keys(vis, monkeypatch):
    monkeypatch.setattr(va, "_keys", lambda: {"gemini_api_key": "k"})
    out = va.vision_agent({"action": "providers"})
    assert "✅ Gemini" in out


def test_look_describes_image(vis, image, monkeypatch):
    monkeypatch.setattr(va, "analyze",
                        lambda imgs, q, pref="": {"ok": True, "provider": "gemini",
                                                  "text": "A photo of a cat.",
                                                  "errors": []})
    out = va.vision_agent({"action": "look", "path": str(image)})
    assert "A photo of a cat." in out and "gemini" in out


def test_look_passes_question(vis, image, monkeypatch):
    seen = {}

    def fake(imgs, q, pref=""):
        seen["q"] = q
        return {"ok": True, "provider": "gemini", "text": "answer", "errors": []}
    monkeypatch.setattr(va, "analyze", fake)
    va.vision_agent({"action": "look", "path": str(image),
                     "question": "how many people?"})
    assert seen["q"] == "how many people?"


def test_read_uses_ocr_prompt(vis, image, monkeypatch):
    seen = {}

    def fake(imgs, q, pref=""):
        seen["q"] = q
        return {"ok": True, "provider": "gemini", "text": "text", "errors": []}
    monkeypatch.setattr(va, "analyze", fake)
    va.vision_agent({"action": "read", "path": str(image)})
    assert "Transcribe" in seen["q"]


def test_compare_needs_two(vis, image, monkeypatch):
    monkeypatch.setattr(va, "analyze",
                        lambda *a, **k: {"ok": True, "provider": "g", "text": "x",
                                         "errors": []})
    out = va.vision_agent({"action": "compare", "path": str(image)})
    assert "two images" in out


def test_compare_with_two(vis, image, monkeypatch):
    second = vis / "b.png"
    second.write_bytes(b"\x89PNG" + b"0" * 50)
    monkeypatch.setattr(va, "analyze",
                        lambda *a, **k: {"ok": True, "provider": "claude",
                                         "text": "the button moved", "errors": []})
    out = va.vision_agent({"action": "compare", "path": str(image),
                           "path2": str(second)})
    assert "the button moved" in out


def test_screen_action_captures(vis, monkeypatch):
    shot = vis / "screen.png"
    shot.write_bytes(b"\x89PNG" + b"0" * 50)
    monkeypatch.setattr(va, "take_screenshot", lambda *a, **k: shot)
    monkeypatch.setattr(va, "analyze",
                        lambda *a, **k: {"ok": True, "provider": "gemini",
                                         "text": "a terminal window", "errors": []})
    out = va.vision_agent({"action": "screen"})
    assert "a terminal window" in out


def test_screen_without_capture_tool(vis, monkeypatch):
    monkeypatch.setattr(va, "take_screenshot", lambda *a, **k: None)
    out = va.vision_agent({"action": "screen"})
    assert "Could not capture" in out


def test_no_provider_configured_is_honest(vis, image, monkeypatch):
    monkeypatch.setattr(va, "analyze",
                        lambda *a, **k: {"ok": False, "provider": "", "text": "",
                                         "errors": ["gemini: no key"]})
    out = va.vision_agent({"action": "look", "path": str(image)})
    assert "couldn't analyse" in out and "setup panel" in out


def test_missing_image_is_friendly(vis):
    out = va.vision_agent({"action": "look", "path": "ghost.png"})
    assert "No readable image" in out


def test_dispatcher_never_raises(vis, monkeypatch):
    monkeypatch.setattr(va, "_gather", lambda p: 1 / 0)
    out = va.vision_agent({"action": "look", "path": "x.png"})
    assert isinstance(out, str) and out
