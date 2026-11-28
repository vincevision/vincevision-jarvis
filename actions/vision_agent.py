"""
Vision for JARVIS — look at pictures, screenshots and the live screen
─────────────────────────────────────────────────────────────────────
  vision look <path|url> [question=…]   — describe / answer about an image
  vision screen [question=…]            — screenshot the desktop, then read it
  vision read <path>                    — OCR-style text extraction
  vision compare <path> <path>          — what changed between two images
  vision ask <path> question=…          — anything you want to know about it

Routes to Gemini vision first (fast, cheap), then Claude vision. Both are
called over plain HTTPS with `requests`, so no extra SDK is required and a
missing key fails soft with a readable message instead of a crash.

Privacy: images are only sent to the model provider you configured, only when
you ask. Nothing is uploaded in the background.
"""

from __future__ import annotations

import base64
import mimetypes
import os
import re
import time
from pathlib import Path

from core.safe_run import safe_tool
from core.visible import Narrator

MAX_IMAGE_BYTES = 12_000_000
MAX_IMAGES = 4
SUPPORTED = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
SCREENSHOT_DIR = Path("memory") / "screenshots"


def _base_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def _keys() -> dict:
    try:
        from core.ai_router import _load_keys
        return _load_keys()
    except Exception:
        return {}


def guess_mime(path: str) -> str:
    mime, _ = mimetypes.guess_type(str(path))
    if mime and mime.startswith("image/"):
        return mime
    ext = Path(str(path)).suffix.lower()
    return {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp"
            }.get(ext, "image/png")


def is_image(path: str) -> bool:
    return Path(str(path)).suffix.lower() in SUPPORTED


def resolve_image(ref: str) -> Path | None:
    """Accept an absolute path, a repo-relative path, or ~/… ."""
    raw = str(ref or "").strip().strip('"').strip("'")
    if not raw:
        return None
    candidates = [Path(os.path.expanduser(raw))]
    if not Path(raw).is_absolute():
        candidates.append(_base_dir() / raw)
    for cand in candidates:
        try:
            if cand.is_file() and is_image(str(cand)):
                return cand
        except OSError:
            continue
    return None


def fetch_image(url: str, dest_dir=None) -> Path | None:
    """Download an image URL to a temp file for analysis."""
    if not str(url).startswith(("http://", "https://")):
        return None
    try:
        import requests
    except ImportError:
        return None
    folder = Path(dest_dir) if dest_dir else _base_dir() / SCREENSHOT_DIR
    try:
        folder.mkdir(parents=True, exist_ok=True)
        resp = requests.get(url, timeout=60, stream=True)
        if resp.status_code >= 400:
            return None
        ctype = resp.headers.get("content-type", "").split(";")[0].strip()
        if ctype and not ctype.startswith("image/"):
            return None
        ext = {v: k for k, v in
               {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp",
                "image/gif": ".gif"}.items()}.get(ctype, "")
        if not ext:
            ext = Path(url.split("?")[0]).suffix.lower()
            if ext not in SUPPORTED:
                ext = ".png"
        target = folder / f"web-{int(time.time())}{ext}"
        size = 0
        with open(target, "wb") as fh:
            for chunk in resp.iter_content(65536):
                size += len(chunk)
                if size > MAX_IMAGE_BYTES:
                    fh.close()
                    target.unlink(missing_ok=True)
                    return None
                fh.write(chunk)
        return target
    except Exception:
        return None


def load_image_bytes(path) -> tuple[bytes, str]:
    p = Path(path)
    data = p.read_bytes()
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError(f"Image is {len(data)/1_048_576:.1f} MB — over the "
                         f"{MAX_IMAGE_BYTES/1_048_576:.0f} MB limit.")
    return data, guess_mime(str(p))


def take_screenshot(dest_dir=None) -> Path | None:
    """Capture the desktop with whatever is available. Never raises."""
    folder = Path(dest_dir) if dest_dir else _base_dir() / SCREENSHOT_DIR
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    target = folder / f"screen-{int(time.time())}.png"

    try:
        import pyautogui
        shot = pyautogui.screenshot()
        shot.save(str(target))
        return target
    except Exception:
        pass
    try:
        from PIL import ImageGrab
        ImageGrab.grab().save(str(target))
        return target
    except Exception:
        pass
    import shutil
    import subprocess
    for argv in (["gnome-screenshot", "-f", str(target)],
                 ["scrot", str(target)],
                 ["import", "-window", "root", str(target)],
                 ["screencapture", "-x", str(target)]):
        if not shutil.which(argv[0]):
            continue
        try:
            subprocess.run(argv, capture_output=True, timeout=30)
            if target.exists():
                return target
        except Exception:
            continue
    return None


# ── Providers ──────────────────────────────────────────────────────────────

def ask_gemini_vision(images: list[tuple[bytes, str]], question: str,
                      model: str = "gemini-2.5-flash") -> str:
    keys = _keys()
    api_key = keys.get("gemini_api_key", "")
    if not api_key:
        raise ValueError("No Gemini API key configured.")
    import requests  # noqa: I001  (lazy: keeps a bare clone importable)
    parts = [{"text": question}]
    for data, mime in images:
        parts.append({"inline_data": {"mime_type": mime,
                                      "data": base64.b64encode(data).decode("ascii")}})
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{model}:generateContent?key={api_key}")
    resp = requests.post(url, json={"contents": [{"parts": parts}]}, timeout=120)
    if resp.status_code >= 400:
        raise RuntimeError(f"Gemini vision HTTP {resp.status_code}: {resp.text[:160]}")
    data = resp.json()
    texts = []
    for cand in data.get("candidates", []):
        for part in (cand.get("content", {}) or {}).get("parts", []):
            if part.get("text"):
                texts.append(part["text"])
    out = "\n".join(texts).strip()
    if not out:
        raise RuntimeError("Gemini returned no description")
    return out


def ask_claude_vision(images: list[tuple[bytes, str]], question: str,
                      model: str = "claude-sonnet-4-5") -> str:
    keys = _keys()
    api_key = keys.get("anthropic_api_key", "")
    if not api_key:
        raise ValueError("No Claude API key configured.")
    import requests  # noqa: I001  (lazy: keeps a bare clone importable)
    content = []
    for data, mime in images:
        content.append({"type": "image", "source": {
            "type": "base64", "media_type": mime,
            "data": base64.b64encode(data).decode("ascii")}})
    content.append({"type": "text", "text": question})
    resp = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={"x-api-key": api_key, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        json={"model": model, "max_tokens": 2048,
              "messages": [{"role": "user", "content": content}]},
        timeout=120)
    if resp.status_code >= 400:
        raise RuntimeError(f"Claude vision HTTP {resp.status_code}: {resp.text[:160]}")
    data = resp.json()
    out = "".join(b.get("text", "") for b in data.get("content", [])
                  if isinstance(b, dict) and b.get("type") == "text").strip()
    if not out:
        raise RuntimeError("Claude returned no description")
    return out


VISION_PROVIDERS = (("gemini", ask_gemini_vision), ("claude", ask_claude_vision))


def analyze(images: list[tuple[bytes, str]], question: str,
            preferred: str = "") -> dict:
    """Try each configured vision provider. Returns a structured result."""
    order = list(VISION_PROVIDERS)
    if preferred:
        order.sort(key=lambda kv: 0 if kv[0] == preferred.lower() else 1)
    errors = []
    for name, fn in order:
        try:
            text = fn(images, question)
            return {"ok": True, "provider": name, "text": text, "errors": errors}
        except Exception as exc:
            errors.append(f"{name}: {str(exc)[:140]}")
    return {"ok": False, "provider": "", "text": "", "errors": errors}


DEFAULT_QUESTION = ("Describe this image clearly: what is in it, any text you can "
                    "read, and anything notable or actionable.")
READ_QUESTION = ("Transcribe every piece of text visible in this image, preserving "
                 "line breaks and layout as best you can. Output only the text.")
COMPARE_QUESTION = ("These are two images. Describe precisely what changed between "
                    "the first and the second.")


def _gather(params: dict) -> tuple[list[tuple[bytes, str]], list[str], str]:
    """Collect images from path(s) or url(s). Returns (images, labels, error)."""
    refs = []
    for key in ("path", "image", "file", "url"):
        val = params.get(key)
        if val:
            refs.append(str(val))
    for key in ("paths", "images", "urls"):
        val = params.get(key)
        if isinstance(val, (list, tuple)):
            refs.extend(str(v) for v in val)
        elif isinstance(val, str) and val:
            refs.extend(v.strip() for v in val.split(",") if v.strip())
    second = params.get("path2") or params.get("image2")
    if second:
        refs.append(str(second))

    images, labels = [], []
    for ref in refs[:MAX_IMAGES]:
        if ref.startswith(("http://", "https://")):
            got = fetch_image(ref)
            if got is None:
                return [], [], f"Could not download an image from {ref}"
            path = got
        else:
            path = resolve_image(ref)
            if path is None:
                return [], [], f"No readable image at '{ref}'."
        try:
            data, mime = load_image_bytes(path)
        except (OSError, ValueError) as exc:
            return [], [], str(exc)
        images.append((data, mime))
        labels.append(str(path))
    if not images:
        return [], [], "Give me an image path or URL."
    return images, labels, ""


HELP = """👁️ Vision
  vision look <path|url> [question=…]  — describe or answer about an image
  vision screen [question=…]           — screenshot the desktop and read it
  vision read <path|url>               — pull the text out of an image
  vision compare <path> <path2>        — what changed
  vision providers                     — which vision models are configured
Images go only to your configured provider, only when you ask.
"""


@safe_tool("vision_agent")
def vision_agent(parameters: dict, player=None, speak=None) -> str:
    params = dict(parameters or {})
    action = str(params.get("action", "look")).lower().strip()
    n = Narrator(player=player, speak=speak, prefix="vision")

    if action in ("help", "capabilities", "status"):
        return HELP

    if action == "providers":
        keys = _keys()
        lines = ["👁️ Vision providers:"]
        lines.append(f"  {'✅' if keys.get('gemini_api_key') else '⚪'} Gemini")
        lines.append(f"  {'✅' if keys.get('anthropic_api_key') else '⚪'} Claude")
        if not (keys.get("gemini_api_key") or keys.get("anthropic_api_key")):
            lines.append("Add a key in the setup panel to enable vision.")
        return "\n".join(lines)

    if action in ("screen", "screenshot", "desktop"):
        n.doing("Taking a screenshot of your screen")
        shot = take_screenshot()
        if shot is None:
            return ("Could not capture the screen. Install pyautogui or a "
                    "screenshot tool (gnome-screenshot, scrot, screencapture).")
        params["path"] = str(shot)
        n.done(f"Captured {shot.name}")

    question = str(params.get("question") or params.get("prompt") or "").strip()
    if action in ("read", "ocr", "text"):
        question = question or READ_QUESTION
    elif action == "compare":
        question = question or COMPARE_QUESTION
    else:
        question = question or DEFAULT_QUESTION

    images, labels, err = _gather(params)
    if err:
        return f"👁️ {err}"
    if action == "compare" and len(images) < 2:
        return "Compare needs two images: path=… path2=…"

    n.doing(f"Looking at {len(images)} image(s)")
    result = analyze(images, question, str(params.get("provider", "")))
    if not result["ok"]:
        detail = "; ".join(result["errors"]) or "no vision provider configured"
        return (f"👁️ I couldn't analyse that — {detail}.\n"
                "Add a Gemini or Claude key in the setup panel.")
    n.done(f"Read it with {result['provider']}")
    header = f"👁️ {', '.join(Path(p).name for p in labels)} · {result['provider']}"
    return f"{header}\n\n{result['text']}"
