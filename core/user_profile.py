"""
Your details on file — for bookings, forms and sign-ups
────────────────────────────────────────────────────────
One place for the details JARVIS needs to fill things in for you: name, phone,
email, address, and the accounts it created on your behalf.

Storage
───────
• Profile fields live in the **encrypted vault** (core/credential_manager),
  service `profile`. A plaintext mirror is never written.
• Account passwords are generated locally with `secrets`, stored in the vault
  under `account:<site>`, and are **never printed in full** unless you
  explicitly ask to reveal one.
• `memory/accounts.json` holds only non-secret metadata (site, username,
  created date) so listings work without decrypting anything.

Boundaries
──────────
• JARVIS fills forms and stops. Submitting a booking, a payment or a sign-up
  is confirmed by you.
• No CAPTCHA or 2FA bypass — those steps are handed back to you.
• Only your own details, only your own accounts.
"""

from __future__ import annotations

import json
import re
import secrets
import string
import time
from datetime import datetime
from pathlib import Path

from core.safe_run import safe_tool

ACCOUNTS_PATH = Path("memory") / "accounts.json"
PROFILE_SERVICE = "profile"

FIELDS = (
    "full_name", "first_name", "last_name", "email", "phone", "address",
    "city", "country", "postal_code", "date_of_birth", "nationality",
    "passport_number", "company", "emergency_contact",
)
SENSITIVE_FIELDS = {"passport_number", "date_of_birth", "emergency_contact"}
REQUIRED_FOR_BOOKING = ("full_name", "email", "phone")

FIELD_ALIASES = {
    "name": "full_name", "fullname": "full_name", "your_name": "full_name",
    "firstname": "first_name", "given_name": "first_name",
    "lastname": "last_name", "surname": "last_name", "family_name": "last_name",
    "mail": "email", "email_address": "email", "e-mail": "email",
    "mobile": "phone", "telephone": "phone", "phone_number": "phone",
    "tel": "phone", "street": "address", "street_address": "address",
    "town": "city", "zip": "postal_code", "zipcode": "postal_code",
    "postcode": "postal_code", "dob": "date_of_birth", "birthday": "date_of_birth",
    "organisation": "company", "organization": "company",
}

PASSWORD_ALPHABET = string.ascii_letters + string.digits + "!@#$%^&*-_=+"


def _base_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def normalize_field(name: str) -> str:
    raw = str(name or "").strip().lower()
    if raw in FIELD_ALIASES:          # "e-mail" is an alias as written
        return FIELD_ALIASES[raw]
    key = re.sub(r"[\s-]+", "_", raw)
    return FIELD_ALIASES.get(key, key)


def split_name(full_name: str) -> tuple[str, str]:
    parts = [p for p in str(full_name or "").split() if p]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], " ".join(parts[1:])


def generate_password(length: int = 20) -> str:
    """Strong, locally generated. Guaranteed one of each character class."""
    n = max(12, min(int(length or 20), 64))
    while True:
        pwd = "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(n))
        if (any(c.islower() for c in pwd) and any(c.isupper() for c in pwd)
                and any(c.isdigit() for c in pwd)
                and any(c in "!@#$%^&*-_=+" for c in pwd)):
            return pwd


def mask(value: str, keep: int = 2) -> str:
    v = str(value or "")
    if len(v) <= keep:
        return "•" * len(v)
    return v[:keep] + "•" * max(4, len(v) - keep)


def validate_email(value: str) -> bool:
    return bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}", str(value or "").strip()))


def validate_phone(value: str) -> bool:
    digits = re.sub(r"[^\d]", "", str(value or ""))
    return 7 <= len(digits) <= 15


# ── Profile ────────────────────────────────────────────────────────────────

def _vault():
    from core import credential_manager
    return credential_manager


def load_profile() -> dict:
    try:
        cm = _vault()
        raw = cm.get_credential(PROFILE_SERVICE, "data", "")
        if raw:
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def save_profile(values: dict) -> dict:
    """Merge validated fields into the encrypted profile."""
    current = load_profile()
    saved, rejected = [], {}
    for key, value in (values or {}).items():
        field = normalize_field(key)
        if field not in FIELDS:
            rejected[str(key)] = "unknown field"
            continue
        text = str(value or "").strip()
        if not text:
            continue
        if field == "email" and not validate_email(text):
            rejected[field] = "not a valid email"
            continue
        if field == "phone" and not validate_phone(text):
            rejected[field] = "not a valid phone number"
            continue
        current[field] = text
        saved.append(field)

    if "full_name" in saved and not (current.get("first_name") or current.get("last_name")):
        first, last = split_name(current["full_name"])
        current["first_name"], current["last_name"] = first, last

    try:
        cm = _vault()
        cm.save_credential(PROFILE_SERVICE, "data", json.dumps(current))
    except Exception as exc:
        return {"ok": False, "error": f"Could not save the profile: {exc}",
                "saved": [], "rejected": rejected}
    return {"ok": True, "saved": saved, "rejected": rejected, "profile": current}


def missing_for_booking(profile: dict | None = None) -> list[str]:
    p = profile if profile is not None else load_profile()
    return [f for f in REQUIRED_FOR_BOOKING if not str(p.get(f, "")).strip()]


def profile_summary(profile: dict | None = None, reveal: bool = False) -> str:
    p = profile if profile is not None else load_profile()
    if not p:
        return ("📇 No details on file yet. Tell me your name, email and phone "
                "and I'll keep them for bookings and forms.")
    lines = ["📇 Your details on file:"]
    for field in FIELDS:
        if field not in p:
            continue
        value = str(p[field])
        shown = value if (reveal or field not in SENSITIVE_FIELDS) else mask(value)
        lines.append(f"  {field}: {shown}")
    gaps = missing_for_booking(p)
    if gaps:
        lines.append(f"  ⚠️ Still needed for bookings: {', '.join(gaps)}")
    return "\n".join(lines)


def fill_values(profile: dict | None = None) -> dict:
    """Field-name → value map for form filling, including common aliases."""
    p = profile if profile is not None else load_profile()
    out = {}
    for field, value in p.items():
        out[field] = value
    for alias, canonical in FIELD_ALIASES.items():
        if canonical in p:
            out.setdefault(alias, p[canonical])
    return out


# ── Accounts JARVIS created for you ────────────────────────────────────────

def normalize_site(raw: str) -> str:
    site = str(raw or "").strip().lower()
    site = re.sub(r"^https?://", "", site)
    site = site.split("/")[0]
    return site.removeprefix("www.")


class AccountBook:
    """Non-secret index. Passwords stay in the encrypted vault."""

    def __init__(self, path=None):
        self.path = Path(path) if path else _base_dir() / ACCOUNTS_PATH
        self.items = self._load()

    def _load(self) -> list:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    return data
        except Exception:
            pass
        return []

    def save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.items, indent=2), encoding="utf-8")
        except OSError:
            pass

    def add(self, site: str, username: str, password: str, email: str = "",
            notes: str = "", now: float | None = None) -> dict:
        site_key = normalize_site(site)
        if not site_key:
            return {"ok": False, "error": "Which site?"}
        try:
            cm = _vault()
            cm.save_credential(f"account:{site_key}", "username", str(username or ""))
            cm.save_credential(f"account:{site_key}", "password", str(password or ""))
            if email:
                cm.save_credential(f"account:{site_key}", "email", str(email))
        except Exception as exc:
            return {"ok": False, "error": f"Vault unavailable: {exc}"}
        entry = {"site": site_key, "username": str(username or ""),
                 "email": str(email or ""), "notes": str(notes or "")[:200],
                 "created": time.time() if now is None else now}
        self.items = [i for i in self.items if i["site"] != site_key] + [entry]
        self.save()
        return {"ok": True, "account": entry}

    def list(self) -> list:
        return list(self.items)

    def get(self, site: str) -> dict | None:
        key = normalize_site(site)
        return next((i for i in self.items if i["site"] == key), None)

    def credentials(self, site: str) -> dict:
        key = normalize_site(site)
        try:
            cm = _vault()
            return {"username": cm.get_credential(f"account:{key}", "username", ""),
                    "password": cm.get_credential(f"account:{key}", "password", ""),
                    "email": cm.get_credential(f"account:{key}", "email", "")}
        except Exception:
            return {}

    def remove(self, site: str) -> bool:
        key = normalize_site(site)
        before = len(self.items)
        self.items = [i for i in self.items if i["site"] != key]
        if len(self.items) == before:
            return False
        self.save()
        try:
            _vault().delete_credential(f"account:{key}")
        except Exception:
            pass
        return True

    def render(self) -> str:
        if not self.items:
            return "No accounts stored yet."
        lines = ["🔐 Accounts on file (passwords hidden):"]
        for item in sorted(self.items, key=lambda i: i["site"]):
            stamp = datetime.fromtimestamp(item.get("created", 0)).strftime("%Y-%m-%d")
            lines.append(f"  {item['site']:28} {item.get('username') or item.get('email')}"
                         f"  · added {stamp}")
        lines.append("Ask 'show my password for <site>' to reveal one.")
        return "\n".join(lines)


HELP = """📇 Profile & accounts
  profile show / set <field>=<value>       — your details, encrypted at rest
  profile missing                          — what bookings still need
  profile accounts                         — sites JARVIS signed you up for
  profile password <site> [reveal=true]    — stored login for a site
  profile forget <site>                    — delete a stored account
"""


@safe_tool("user_profile")
def user_profile(parameters: dict, player=None, speak=None) -> str:
    params = dict(parameters or {})
    action = str(params.get("action", "show")).lower().strip()

    if action in ("help", "capabilities"):
        return HELP

    if action in ("set", "save", "update", "add"):
        values = dict(params.get("fields") or {})
        for key, value in params.items():
            if key in ("action", "fields", "confirm", "reveal"):
                continue
            values[key] = value
        if not values:
            return "Tell me what to save, e.g. profile set full_name=… email=… phone=…"
        result = save_profile(values)
        if not result.get("ok"):
            return result.get("error", "Could not save.")
        parts = []
        if result["saved"]:
            parts.append("Saved: " + ", ".join(result["saved"]))
        if result["rejected"]:
            parts.append("Rejected: " + ", ".join(
                f"{k} ({v})" for k, v in result["rejected"].items()))
        return "📇 " + ("; ".join(parts) or "Nothing changed.")

    if action == "missing":
        gaps = missing_for_booking()
        return ("📇 Ready for bookings — name, email and phone are on file."
                if not gaps else f"📇 Still needed: {', '.join(gaps)}")

    if action in ("accounts", "list_accounts", "logins"):
        return AccountBook().render()

    if action in ("password", "credentials", "login"):
        site = str(params.get("site") or params.get("url") or "").strip()
        if not site:
            return "Which site? e.g. profile password booking.com"
        book = AccountBook()
        entry = book.get(site)
        if not entry:
            return f"No stored account for {normalize_site(site)}."
        creds = book.credentials(site)
        reveal = str(params.get("reveal", "")).lower() in ("1", "true", "yes")
        pwd = creds.get("password", "")
        shown = pwd if reveal else mask(pwd, 3)
        return (f"🔐 {entry['site']}\n  username: {creds.get('username') or '(none)'}\n"
                f"  email: {creds.get('email') or '(none)'}\n  password: {shown}"
                + ("" if reveal else "\n  (say reveal=true to see it in full)"))

    if action in ("forget", "delete", "remove"):
        site = str(params.get("site") or "").strip()
        if not site:
            return "Which site should I forget?"
        if str(params.get("confirm", "")).lower() not in ("1", "true", "yes"):
            return (f"⚠️ Deleting the stored login for {normalize_site(site)}. "
                    "Confirm with confirm=true.")
        return (f"🗑️ Forgot {normalize_site(site)}." if AccountBook().remove(site)
                else f"No stored account for {normalize_site(site)}.")

    reveal = str(params.get("reveal", "")).lower() in ("1", "true", "yes")
    return profile_summary(reveal=reveal)
