"""Offline tests for the profile vault and the booking/sign-up agent.

The encrypted vault is replaced with an in-memory dict, and the browser is
faked. Emphasis: secrets never leak by default, sign-ups store a strong
password, payment/CAPTCHA are always handed back, and nothing submits without
confirmation.
"""

import json

import pytest

from actions import booking_agent as ba
from core import user_profile as up


@pytest.fixture
def vault(monkeypatch, tmp_path):
    store = {}

    def save(service, key, value):
        store.setdefault(service, {})[key] = value

    def get(service, key, default=""):
        return store.get(service, {}).get(key, default)

    def delete(service, key=None):
        store.pop(service, None)
        return "deleted"

    import core.credential_manager as cm
    monkeypatch.setattr(cm, "save_credential", save)
    monkeypatch.setattr(cm, "get_credential", get)
    monkeypatch.setattr(cm, "delete_credential", delete)
    monkeypatch.setattr(up, "ACCOUNTS_PATH", tmp_path / "accounts.json")
    monkeypatch.setattr(up, "_base_dir", lambda: tmp_path)
    return store


@pytest.fixture
def browser(monkeypatch):
    calls = []
    pages = {"text": "Book your table\nFirst name\nEmail\nPhone\nSubmit"}

    def fake(params, player=None):
        calls.append(dict(params))
        action = params.get("action")
        if action == "get_text":
            return pages["text"]
        if action == "fill_form":
            return "Filled 1 field(s)"
        if action == "click":
            return "Clicked"
        return "opened"

    monkeypatch.setattr(ba, "_browser", fake)
    monkeypatch.setattr(ba, "FIELD_PAUSE_S", 0)
    monkeypatch.setattr(ba, "PAGE_SETTLE_S", 0)
    monkeypatch.setenv("JARVIS_PACE", "0")
    monkeypatch.setenv("JARVIS_SHOW_ME", "1")
    return {"calls": calls, "pages": pages}


@pytest.fixture
def profile(vault):
    up.save_profile({"full_name": "Vincent Vision", "email": "vincent@example.com",
                     "phone": "+254712345678", "city": "Nairobi", "country": "Kenya"})
    return up.load_profile()


# ── Profile helpers ────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("name", "full_name"), ("First Name", "first_name"), ("mobile", "phone"),
    ("e-mail", "email"), ("zip", "postal_code"), ("dob", "date_of_birth"),
    ("custom_field", "custom_field")])
def test_normalize_field(raw, expected):
    assert up.normalize_field(raw) == expected


def test_split_name():
    assert up.split_name("Vincent Vision") == ("Vincent", "Vision")
    assert up.split_name("Vincent") == ("Vincent", "")
    assert up.split_name("") == ("", "")
    assert up.split_name("A B C") == ("A", "B C")


def test_generated_passwords_are_strong_and_unique():
    passwords = {up.generate_password() for _ in range(30)}
    assert len(passwords) == 30
    for pwd in passwords:
        assert len(pwd) == 20
        assert any(c.islower() for c in pwd)
        assert any(c.isupper() for c in pwd)
        assert any(c.isdigit() for c in pwd)
        assert any(c in "!@#$%^&*-_=+" for c in pwd)


def test_password_length_clamped():
    assert len(up.generate_password(4)) == 12
    assert len(up.generate_password(500)) == 64


def test_mask_hides_most():
    assert up.mask("supersecret").startswith("su")
    assert "supersecret" != up.mask("supersecret")
    assert "•" in up.mask("supersecret")


@pytest.mark.parametrize("value,ok", [
    ("a@b.com", True), ("vincent@example.co.ke", True),
    ("nope", False), ("a@b", False), ("", False), ("a b@c.com", False)])
def test_validate_email(value, ok):
    assert up.validate_email(value) is ok


@pytest.mark.parametrize("value,ok", [
    ("+254712345678", True), ("0712345678", True), ("123", False), ("", False)])
def test_validate_phone(value, ok):
    assert up.validate_phone(value) is ok


# ── Profile storage ────────────────────────────────────────────────────────

def test_save_and_load(vault):
    res = up.save_profile({"full_name": "Jane Doe", "email": "jane@x.com",
                           "phone": "0712345678"})
    assert res["ok"] is True
    p = up.load_profile()
    assert p["full_name"] == "Jane Doe"
    assert p["first_name"] == "Jane" and p["last_name"] == "Doe"


def test_save_is_encrypted_not_plaintext(vault, tmp_path):
    up.save_profile({"email": "secret@example.com"})
    assert "profile" in vault
    for path in tmp_path.rglob("*.json"):
        assert "secret@example.com" not in path.read_text()


def test_save_rejects_bad_email(vault):
    res = up.save_profile({"email": "not-an-email"})
    assert "email" in res["rejected"]
    assert "email" not in up.load_profile()


def test_save_rejects_bad_phone(vault):
    res = up.save_profile({"phone": "12"})
    assert "phone" in res["rejected"]


def test_save_ignores_unknown_fields(vault):
    res = up.save_profile({"favourite_colour": "blue"})
    assert "favourite_colour" in res["rejected"]


def test_save_merges(vault):
    up.save_profile({"full_name": "A B"})
    up.save_profile({"email": "a@b.com"})
    p = up.load_profile()
    assert p["full_name"] == "A B" and p["email"] == "a@b.com"


def test_save_accepts_aliases(vault):
    up.save_profile({"name": "Alias Person", "mobile": "0712345678"})
    p = up.load_profile()
    assert p["full_name"] == "Alias Person" and p["phone"] == "0712345678"


def test_missing_for_booking(vault):
    assert set(up.missing_for_booking()) == {"full_name", "email", "phone"}
    up.save_profile({"full_name": "A B", "email": "a@b.com", "phone": "0712345678"})
    assert up.missing_for_booking() == []


def test_summary_masks_sensitive(vault):
    up.save_profile({"full_name": "A B", "email": "a@b.com", "phone": "0712345678",
                     "passport_number": "A1234567"})
    out = up.profile_summary()
    assert "A1234567" not in out
    assert "A1234567" in up.profile_summary(reveal=True)


def test_summary_empty(vault):
    assert "No details on file" in up.profile_summary()


def test_fill_values_includes_aliases(profile):
    values = up.fill_values()
    assert values["email"] == "vincent@example.com"
    assert values["mobile"] == "+254712345678"


def test_vault_failure_is_reported(monkeypatch, vault):
    import core.credential_manager as cm

    def boom(*a, **k):
        raise RuntimeError("vault locked")
    monkeypatch.setattr(cm, "save_credential", boom)
    res = up.save_profile({"email": "a@b.com"})
    assert res["ok"] is False and "Could not save" in res["error"]


# ── Account book ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("https://www.Example.com/signup", "example.com"),
    ("www.example.com", "example.com"), ("example.com/x", "example.com")])
def test_normalize_site(raw, expected):
    assert up.normalize_site(raw) == expected


def test_account_add_stores_password_in_vault(vault):
    book = up.AccountBook()
    res = book.add("example.com", "me@x.com", "Str0ng!Pass", "me@x.com")
    assert res["ok"] is True
    assert vault["account:example.com"]["password"] == "Str0ng!Pass"


def test_account_index_has_no_password(vault, tmp_path):
    book = up.AccountBook()
    book.add("example.com", "me", "Str0ng!Pass")
    text = (tmp_path / "accounts.json").read_text()
    assert "Str0ng!Pass" not in text


def test_account_credentials_roundtrip(vault):
    book = up.AccountBook()
    book.add("example.com", "me", "Str0ng!Pass", "me@x.com")
    creds = up.AccountBook().credentials("example.com")
    assert creds["password"] == "Str0ng!Pass" and creds["username"] == "me"


def test_account_replace_same_site(vault):
    book = up.AccountBook()
    book.add("example.com", "old", "pw1")
    book.add("example.com", "new", "pw2")
    assert len(up.AccountBook().list()) == 1
    assert up.AccountBook().credentials("example.com")["username"] == "new"


def test_account_remove(vault):
    book = up.AccountBook()
    book.add("example.com", "me", "pw")
    assert book.remove("example.com") is True
    assert up.AccountBook().get("example.com") is None
    assert "account:example.com" not in vault


def test_account_remove_unknown(vault):
    assert up.AccountBook().remove("nope.com") is False


def test_account_add_without_site(vault):
    assert up.AccountBook().add("", "me", "pw")["ok"] is False


def test_account_render_hides_passwords(vault):
    book = up.AccountBook()
    book.add("example.com", "me", "Str0ng!Pass")
    out = book.render()
    assert "Str0ng!Pass" not in out and "example.com" in out


def test_account_render_empty(vault):
    assert "No accounts" in up.AccountBook().render()


def test_corrupt_account_index(vault, tmp_path):
    (tmp_path / "accounts.json").write_text("{broken")
    assert up.AccountBook().list() == []


# ── Profile tool surface ───────────────────────────────────────────────────

def test_profile_show(vault, profile):
    out = up.user_profile({"action": "show"})
    assert "vincent@example.com" in out


def test_profile_set(vault):
    out = up.user_profile({"action": "set", "full_name": "New Person",
                           "email": "new@x.com"})
    assert "Saved" in out


def test_profile_set_without_values(vault):
    assert "Tell me what to save" in up.user_profile({"action": "set"})


def test_profile_missing(vault):
    assert "Still needed" in up.user_profile({"action": "missing"})


def test_profile_password_masked(vault):
    up.AccountBook().add("example.com", "me", "Str0ng!Pass")
    out = up.user_profile({"action": "password", "site": "example.com"})
    assert "Str0ng!Pass" not in out and "reveal=true" in out


def test_profile_password_reveal(vault):
    up.AccountBook().add("example.com", "me", "Str0ng!Pass")
    out = up.user_profile({"action": "password", "site": "example.com",
                           "reveal": "true"})
    assert "Str0ng!Pass" in out


def test_profile_password_unknown_site(vault):
    assert "No stored account" in up.user_profile({"action": "password", "site": "x.com"})


def test_profile_password_without_site(vault):
    assert "Which site" in up.user_profile({"action": "password"})


def test_profile_forget_needs_confirm(vault):
    up.AccountBook().add("example.com", "me", "pw")
    out = up.user_profile({"action": "forget", "site": "example.com"})
    assert "confirm=true" in out
    assert up.AccountBook().get("example.com") is not None


def test_profile_forget_confirmed(vault):
    up.AccountBook().add("example.com", "me", "pw")
    out = up.user_profile({"action": "forget", "site": "example.com",
                           "confirm": "true"})
    assert "Forgot" in out


def test_profile_dispatcher_never_raises(vault, monkeypatch):
    monkeypatch.setattr(up, "load_profile", lambda: 1 / 0)
    out = up.user_profile({"action": "show"})
    assert isinstance(out, str) and out


# ── Booking plans ─────────────────────────────────────────────────────────

def test_fill_plan_uses_split_names(profile):
    plan = ba.build_fill_plan(profile)
    fields = [s["field"] for s in plan]
    assert "first_name" in fields and "last_name" in fields
    assert "full_name" not in fields


def test_fill_plan_includes_contact_details(profile):
    plan = ba.build_fill_plan(profile)
    by_field = {s["field"]: s["value"] for s in plan}
    assert by_field["email"] == "vincent@example.com"
    assert by_field["phone"] == "+254712345678"


def test_fill_plan_travel_adds_passport(profile):
    up.save_profile({"passport_number": "A1234567", "nationality": "Kenyan"})
    plan = ba.build_fill_plan(up.load_profile(), "flight")
    assert "passport_number" in [s["field"] for s in plan]


def test_fill_plan_generic_omits_passport(profile):
    up.save_profile({"passport_number": "A1234567"})
    plan = ba.build_fill_plan(up.load_profile(), "generic")
    assert "passport_number" not in [s["field"] for s in plan]


def test_fill_plan_empty_profile():
    assert ba.build_fill_plan({}) == []


def test_signup_plan_has_password_twice(profile):
    plan = ba.build_signup_plan("https://x.com/signup", profile, "Str0ng!Pass")
    fields = [s["field"] for s in plan]
    assert "password" in fields and "confirm_password" in fields


def test_render_plan_hides_secrets(profile):
    plan = ba.build_signup_plan("https://x.com", profile, "Str0ng!Pass")
    out = ba.render_plan(plan)
    assert "Str0ng!Pass" not in out and "•" in out


def test_render_plan_empty():
    assert "Nothing to fill" in ba.render_plan([])


@pytest.mark.parametrize("text,kind,expected", [
    ("Please complete the CAPTCHA", "challenge", "captcha"),
    ("Verify you are human", "challenge", "verify you are human"),
    ("Enter your card number", "payment", "card number"),
    ("CVV required", "payment", "cvv"),
    ("Just a normal form", "challenge", ""),
])
def test_detect_blockers(text, kind, expected):
    assert ba.detect_blockers(text)[kind] == expected


def test_booking_sites_are_https():
    for kind, url in ba.BOOKING_SITES.items():
        assert url.startswith("https://"), kind


def test_suggest_username_prefers_email(profile):
    assert ba.suggest_username(profile, "x.com") == "vincent@example.com"


def test_apply_plan_reports_filled(profile, browser):
    plan = ba.build_fill_plan(profile)
    res = ba.apply_plan(plan, delay=0)
    assert "email" in res["filled"]
    assert all(c["headless"] is False for c in browser["calls"])


def test_apply_plan_reports_missed(profile, monkeypatch):
    monkeypatch.setattr(ba, "_browser", lambda p, player=None: "Filled 0 field(s)")
    res = ba.apply_plan(ba.build_fill_plan(profile), delay=0)
    assert res["filled"] == [] and res["missed"]


# ── Booking dispatcher ────────────────────────────────────────────────────

def test_booking_help(vault):
    assert "Bookings" in ba.booking_agent({"action": "help"})


def test_booking_status_missing(vault):
    out = ba.booking_agent({"action": "status"})
    assert "Add these first" in out


def test_booking_status_ready(vault, profile):
    assert "Ready to fill" in ba.booking_agent({"action": "status"})


def test_booking_plan_needs_no_browser(vault, profile, browser):
    out = ba.booking_agent({"action": "plan", "url": "https://x.com/book"})
    assert "I would type" in out
    assert browser["calls"] == []


def test_booking_plan_without_profile(vault, browser):
    assert "No details on file" in ba.booking_agent({"action": "plan"})


def test_booking_open_fills(vault, profile, browser):
    out = ba.booking_agent({"action": "open", "url": "https://x.com/book"})
    assert "Filled:" in out
    assert any(c["action"] == "go_to" for c in browser["calls"])


def test_booking_requires_details(vault, browser):
    out = ba.booking_agent({"action": "open", "url": "https://x.com/book"})
    assert "I'm missing" in out


def test_booking_hotel_uses_default_site(vault, profile, browser):
    ba.booking_agent({"action": "hotel"})
    assert any("booking.com" in str(c.get("url", "")) for c in browser["calls"])


def test_booking_rejects_bad_url(vault, profile, browser):
    out = ba.booking_agent({"action": "open", "url": "ftp://x"})
    assert "full booking URL" in out


def test_booking_stops_at_captcha(vault, profile, browser):
    browser["pages"]["text"] = "Please complete the CAPTCHA to continue"
    out = ba.booking_agent({"action": "open", "url": "https://x.com/book"})
    assert "CAPTCHA" in out or "captcha" in out
    assert not any(c["action"] == "fill_form" for c in browser["calls"])


def test_booking_warns_about_payment(vault, profile, browser):
    browser["pages"]["text"] = "Enter your card number to confirm"
    out = ba.booking_agent({"action": "open", "url": "https://x.com/book"})
    assert "Payment step detected" in out


def test_submit_needs_confirm(vault, profile, browser):
    out = ba.booking_agent({"action": "submit"})
    assert "confirm=true" in out
    assert not any(c["action"] == "click" for c in browser["calls"])


def test_submit_refuses_payment_page(vault, profile, browser):
    browser["pages"]["text"] = "Card number and CVV"
    out = ba.booking_agent({"action": "submit", "confirm": "true"})
    assert "don't enter card" in out
    assert not any(c["action"] == "click" for c in browser["calls"])


def test_submit_refuses_captcha(vault, profile, browser):
    browser["pages"]["text"] = "I'm not a robot"
    out = ba.booking_agent({"action": "submit", "confirm": "true"})
    assert "check on the page" in out


def test_submit_clicks_when_clean(vault, profile, browser):
    out = ba.booking_agent({"action": "submit", "confirm": "true"})
    assert "Pressed" in out


def test_signup_needs_url(vault, profile, browser):
    assert "sign-up page URL" in ba.booking_agent({"action": "signup"})


def test_signup_needs_email(vault, browser):
    up.save_profile({"full_name": "A B", "phone": "0712345678"})
    out = ba.booking_agent({"action": "signup", "url": "https://x.com/join"})
    assert "need your email" in out


def test_signup_preview_hides_password(vault, profile, browser):
    out = ba.booking_agent({"action": "signup", "url": "https://x.com/join"})
    assert "confirm=true" in out
    assert "•" in out
    assert browser["calls"] == []


def test_signup_stores_encrypted_login(vault, profile, browser):
    out = ba.booking_agent({"action": "signup", "url": "https://x.com/join",
                            "confirm": "true"})
    assert "encrypted vault" in out
    creds = up.AccountBook().credentials("x.com")
    assert len(creds["password"]) == 20
    assert creds["password"] not in out


def test_signup_stops_at_captcha(vault, profile, browser):
    browser["pages"]["text"] = "Complete the captcha first"
    out = ba.booking_agent({"action": "signup", "url": "https://x.com/join",
                            "confirm": "true"})
    assert "don't bypass" in out
    assert up.AccountBook().get("x.com") is None


def test_signup_existing_account_needs_confirm(vault, profile, browser):
    up.AccountBook().add("x.com", "me", "pw")
    out = ba.booking_agent({"action": "signup", "url": "https://x.com/join"})
    assert "already have an account" in out


def test_booking_unknown_action(vault):
    assert "Unknown booking action" in ba.booking_agent({"action": "wat"})


def test_booking_dispatcher_never_raises(vault, monkeypatch):
    monkeypatch.setattr(up, "load_profile", lambda: 1 / 0)
    out = ba.booking_agent({"action": "status"})
    assert isinstance(out, str) and out
