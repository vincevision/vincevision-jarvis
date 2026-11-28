"""
Bookings & sign-ups — JARVIS fills it in, you press the final button
────────────────────────────────────────────────────────────────────
  booking fill                     — fill the open page with your details
  booking open <url>               — open a booking page and fill it
  booking restaurant / hotel / flight / appointment
  booking signup <url>             — create an account for you, store the login
  booking plan <url>               — show exactly what would be typed, no browser
  booking status                   — what's on file, what's missing

How it behaves
──────────────
• The browser opens **on screen** and each field is narrated as it's filled.
• It **stops before submitting** anything that commits you: payment, final
  booking, or account creation. `confirm=true` lets it press submit; payment
  details are never entered by JARVIS.
• CAPTCHA and 2FA are handed straight back to you — never bypassed.
• Sign-up passwords are generated locally and stored in the encrypted vault;
  ask `profile password <site> reveal=true` to see one later.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

from core.safe_run import safe_tool
from core.visible import Narrator, visible

CONFIRM_TEXT = "BOOKING CONFIRMED"
MAX_FIELDS = 25
FIELD_PAUSE_S = 0.25
PAGE_SETTLE_S = 2.0   # let the page finish rendering before reading it

# Likely selectors per profile field, most specific first. These are heuristics
# against common form markup — a site that differs simply reports "not filled".
SELECTORS = {
    "full_name": ["input[name='name']", "input[name='full_name']",
                  "input[id*='fullname' i]", "input[autocomplete='name']",
                  "input[placeholder*='full name' i]"],
    "first_name": ["input[name='first_name']", "input[name='firstName']",
                   "input[autocomplete='given-name']", "input[id*='first' i]",
                   "input[placeholder*='first name' i]"],
    "last_name": ["input[name='last_name']", "input[name='lastName']",
                  "input[autocomplete='family-name']", "input[id*='last' i]",
                  "input[placeholder*='last name' i]"],
    "email": ["input[type='email']", "input[name='email']",
              "input[autocomplete='email']", "input[id*='email' i]"],
    "phone": ["input[type='tel']", "input[name='phone']",
              "input[autocomplete='tel']", "input[id*='phone' i]",
              "input[name*='mobile' i]"],
    "address": ["input[name='address']", "input[autocomplete='street-address']",
                "input[id*='address' i]", "textarea[name='address']"],
    "city": ["input[name='city']", "input[autocomplete='address-level2']",
             "input[id*='city' i]"],
    "country": ["select[name='country']", "input[name='country']",
                "select[autocomplete='country']"],
    "postal_code": ["input[name='postal_code']", "input[name='zip']",
                    "input[autocomplete='postal-code']", "input[id*='zip' i]"],
    "company": ["input[name='company']", "input[autocomplete='organization']"],
    "date_of_birth": ["input[name='dob']", "input[name='date_of_birth']",
                      "input[id*='birth' i]"],
    "nationality": ["select[name='nationality']", "input[name='nationality']"],
    "passport_number": ["input[name='passport']", "input[name='passport_number']"],
}

USERNAME_SELECTORS = ["input[name='username']", "input[id*='username' i]",
                      "input[autocomplete='username']", "input[name='user']"]
PASSWORD_SELECTORS = ["input[type='password']", "input[name='password']",
                      "input[autocomplete='new-password']"]
CONFIRM_PASSWORD_SELECTORS = ["input[name='confirm_password']",
                              "input[name='password_confirmation']",
                              "input[id*='confirm' i][type='password']",
                              "input[autocomplete='new-password']:nth-of-type(2)"]

SUBMIT_WORDS = ("submit", "book now", "confirm booking", "complete booking",
                "create account", "sign up", "register", "continue")
PAYMENT_WORDS = ("card number", "credit card", "cvv", "cvc", "payment",
                 "card details", "billing")
CHALLENGE_WORDS = ("captcha", "i'm not a robot", "verify you are human",
                   "two-factor", "2fa", "verification code", "enter the code")

BOOKING_SITES = {
    "restaurant": "https://www.opentable.com/",
    "hotel": "https://www.booking.com/",
    "flight": "https://www.google.com/travel/flights",
    "appointment": "https://calendly.com/",
    "train": "https://www.thetrainline.com/",
    "bus": "https://www.busbud.com/",
    "event": "https://www.eventbrite.com/",
    "car": "https://www.rentalcars.com/",
}


def _browser(params: dict, player=None) -> str:
    from actions.browser_control import browser_control
    return browser_control(parameters=visible(params), player=player)


def build_fill_plan(profile: dict, kind: str = "generic") -> list[dict]:
    """Ordered (field, selector, value) plan. Pure — no browser involved."""
    from core.user_profile import split_name
    p = dict(profile or {})
    if p.get("full_name") and not (p.get("first_name") or p.get("last_name")):
        first, last = split_name(p["full_name"])
        p.setdefault("first_name", first)
        p.setdefault("last_name", last)

    order = ["first_name", "last_name", "full_name", "email", "phone",
             "address", "city", "country", "postal_code", "company"]
    if kind in ("travel", "flight", "international"):
        order += ["date_of_birth", "nationality", "passport_number"]

    plan = []
    used_full_name = False
    for field in order:
        value = str(p.get(field, "")).strip()
        if not value:
            continue
        if field == "full_name" and (p.get("first_name") and p.get("last_name")):
            continue
        if field in ("first_name", "last_name"):
            used_full_name = True
        for selector in SELECTORS.get(field, []):
            plan.append({"field": field, "selector": selector, "value": value})
            break
        if len(plan) >= MAX_FIELDS:
            break
    _ = used_full_name
    return plan


def build_signup_plan(url: str, profile: dict, password: str) -> list[dict]:
    p = dict(profile or {})
    username = str(p.get("email", "")).strip()
    plan = []
    if username:
        plan.append({"field": "email", "selector": SELECTORS["email"][0],
                     "value": username})
        plan.append({"field": "username", "selector": USERNAME_SELECTORS[0],
                     "value": username})
    for field in ("first_name", "last_name", "full_name", "phone"):
        value = str(p.get(field, "")).strip()
        if value and SELECTORS.get(field):
            plan.append({"field": field, "selector": SELECTORS[field][0],
                         "value": value})
    if password:
        plan.append({"field": "password", "selector": PASSWORD_SELECTORS[0],
                     "value": password})
        plan.append({"field": "confirm_password",
                     "selector": CONFIRM_PASSWORD_SELECTORS[0], "value": password})
    return plan


def detect_blockers(page_text: str) -> dict:
    """What must be handed back to the human?"""
    text = str(page_text or "").lower()
    return {
        "challenge": next((w for w in CHALLENGE_WORDS if w in text), ""),
        "payment": next((w for w in PAYMENT_WORDS if w in text), ""),
    }


def suggest_username(profile: dict, site: str) -> str:
    email = str(profile.get("email", "")).strip()
    if email:
        return email
    base = re.sub(r"[^a-z0-9]", "", str(profile.get("full_name", "")).lower())
    return f"{base or 'user'}@{site}"


def render_plan(plan: list[dict], hide_secrets: bool = True) -> str:
    if not plan:
        return "Nothing to fill — no matching details on file."
    lines = ["📋 I would type:"]
    for step in plan:
        value = step["value"]
        if hide_secrets and step["field"] in ("password", "confirm_password",
                                              "passport_number"):
            value = "•" * min(12, len(value))
        lines.append(f"  {step['field']:18} → {value}")
    return "\n".join(lines)


def apply_plan(plan: list[dict], player=None, narrator: Narrator | None = None,
               delay: float | None = None) -> dict:
    """Fill each field, trying its selector then the alternates."""
    n = narrator or Narrator(player=player)
    filled, missed = [], []
    pause = FIELD_PAUSE_S if delay is None else delay
    for step in plan:
        field = step["field"]
        selectors = ([step["selector"]] +
                     [s for s in SELECTORS.get(field, []) if s != step["selector"]])
        if field == "username":
            selectors = USERNAME_SELECTORS
        elif field in ("password", "confirm_password"):
            selectors = (PASSWORD_SELECTORS if field == "password"
                         else CONFIRM_PASSWORD_SELECTORS + PASSWORD_SELECTORS)
        ok = False
        for selector in selectors:
            try:
                res = _browser({"action": "fill_form",
                                "fields": {selector: step["value"]},
                                "headless": False}, player)
            except Exception:
                continue
            if "Filled 0" not in str(res):
                ok = True
                break
        if ok:
            filled.append(field)
            label = "••••••" if field in ("password", "confirm_password") else step["value"]
            n.info(f"{field}: {label}")
        else:
            missed.append(field)
        if pause:
            n.pause(pause)
    return {"filled": filled, "missed": missed}


HELP = """📅 Bookings & sign-ups (you press the final button)
  booking status                    — details on file, what's missing
  booking plan <url>                — preview exactly what I'd type
  booking open <url>                — open + fill, stop before submit
  booking fill                      — fill the page that's already open
  booking hotel / flight / restaurant / appointment / train / event / car
  booking signup <url> confirm=true — create the account, store the login
  booking submit confirm=true       — press submit (never enters payment)
Payment details, CAPTCHA and 2FA are always yours.
"""


def _confirmed(params: dict) -> bool:
    flag = str(params.get("confirm", "")).strip()
    return flag.lower() in ("1", "true", "yes") or flag == CONFIRM_TEXT


@safe_tool("booking_agent")
def booking_agent(parameters: dict, player=None, speak=None) -> str:
    from core.user_profile import (
        AccountBook, generate_password, load_profile, missing_for_booking,
        normalize_site, profile_summary,
    )

    params = dict(parameters or {})
    action = str(params.get("action", "status")).lower().strip()
    n = Narrator(player=player, speak=speak, prefix="booking")
    profile = load_profile()

    if action in ("help", "capabilities"):
        return HELP

    if action == "status":
        gaps = missing_for_booking(profile)
        head = profile_summary(profile)
        tail = ("\n✅ Ready to fill bookings." if not gaps
                else f"\n⚠️ Add these first: {', '.join(gaps)}")
        return head + tail

    kind = action if action in BOOKING_SITES else str(params.get("kind", "generic"))
    url = str(params.get("url") or "").strip()
    if not url and action in BOOKING_SITES:
        url = BOOKING_SITES[action]

    if action == "plan":
        if not profile:
            return "📇 No details on file yet — set your name, email and phone first."
        plan = build_fill_plan(profile, kind)
        return render_plan(plan) + (f"\n\nOn: {url}" if url else "")

    if action == "signup":
        if not url.startswith(("http://", "https://")):
            return "Give me the sign-up page URL."
        if not profile.get("email"):
            return "📇 I need your email first: profile set email=you@example.com"
        site = normalize_site(url)
        book = AccountBook()
        existing = book.get(site)
        if existing and not _confirmed(params):
            return (f"You already have an account for {site} "
                    f"({existing.get('username')}). Say confirm=true to make another.")
        password = generate_password(int(params.get("password_length", 20)))
        plan = build_signup_plan(url, profile, password)
        if not _confirmed(params):
            return (f"📝 Sign-up plan for {site}:\n" + render_plan(plan)
                    + "\n\nA strong password is generated and stored encrypted. "
                      "Confirm with confirm=true — I stop at any CAPTCHA or 2FA.")
        n.doing(f"Opening the sign-up page for {site}")
        _browser({"action": "go_to", "url": url, "headless": False}, player)
        n.pause(PAGE_SETTLE_S)
        text = str(_browser({"action": "get_text", "limit": 8000,
                             "headless": False}, player) or "")
        blockers = detect_blockers(text)
        if blockers["challenge"]:
            n.warn(f"{site} is asking for a human check — over to you.")
            return (f"🛑 {site} shows a '{blockers['challenge']}' step. I don't bypass "
                    "CAPTCHA or 2FA. Complete it in the window and say 'booking fill'.")
        n.doing("Filling in your details")
        result = apply_plan(plan, player, n)
        stored = book.add(site, suggest_username(profile, site), password,
                          profile.get("email", ""), notes="created by JARVIS")
        lines = [f"📝 {site}: filled {', '.join(result['filled']) or 'nothing'}."]
        if result["missed"]:
            lines.append(f"  Not found on this page: {', '.join(result['missed'])}")
        if stored.get("ok"):
            lines.append("🔐 Login saved to the encrypted vault. Ask "
                         f"'profile password {site} reveal=true' to see it.")
        else:
            lines.append(f"⚠️ Could not store the login: {stored.get('error')}")
        lines.append("Press the final Create Account button yourself, or say "
                     "'booking submit confirm=true'.")
        return "\n".join(lines)

    if action == "submit":
        if not _confirmed(params):
            return (f"⚠️ Submitting commits you. Repeat with confirm=true "
                    f"(or confirm={CONFIRM_TEXT}). I never enter payment details.")
        text = str(_browser({"action": "get_text", "limit": 8000,
                             "headless": False}, player) or "")
        blockers = detect_blockers(text)
        if blockers["payment"]:
            n.warn("This page wants payment details — that's yours to enter.")
            return ("🛑 This step asks for payment details. I don't enter card "
                    "numbers. Finish it yourself in the window.")
        if blockers["challenge"]:
            return (f"🛑 There's a '{blockers['challenge']}' check on the page — "
                    "complete it yourself, then ask me to submit again.")
        word = str(params.get("button") or "").strip()
        candidates = [word] if word else list(SUBMIT_WORDS)
        for label in candidates:
            res = str(_browser({"action": "click", "description": label,
                                "headless": False}, player) or "")
            if "could not" not in res.lower() and "not found" not in res.lower():
                n.done(f"Pressed '{label}'")
                return f"✅ Pressed '{label}'.\n{res}"
        return "Couldn't find a submit button on this page."

    if action in ("fill", "open", "book", "start") or action in BOOKING_SITES:
        gaps = missing_for_booking(profile)
        if gaps:
            return (f"📇 I'm missing {', '.join(gaps)}. Add them with "
                    "'profile set …' and I'll fill everything in.")
        if url:
            if not url.startswith(("http://", "https://")):
                return "Give me a full booking URL."
            n.doing(f"Opening {url}")
            _browser({"action": "go_to", "url": url, "headless": False}, player)
            n.pause(PAGE_SETTLE_S)
        elif action == "fill":
            n.doing("Filling the page that's already open")
        else:
            return "Which site? Give a URL, or say booking hotel / flight / restaurant."

        text = str(_browser({"action": "get_text", "limit": 8000,
                             "headless": False}, player) or "")
        blockers = detect_blockers(text)
        if blockers["challenge"]:
            n.warn("Human check on the page — handing it to you.")
            return (f"🛑 '{blockers['challenge']}' detected. Complete it in the "
                    "window, then say 'booking fill'.")

        plan = build_fill_plan(profile, kind)
        if not plan:
            return "Nothing to fill from your profile."
        n.doing(f"Filling {len(plan)} field(s) with your details")
        result = apply_plan(plan, player, n)
        n.done(f"Filled {len(result['filled'])} field(s)")
        lines = [f"📅 Filled: {', '.join(result['filled']) or 'nothing matched'}."]
        if result["missed"]:
            lines.append(f"Not on this page: {', '.join(result['missed'])}")
        if blockers["payment"]:
            lines.append("💳 Payment step detected — that part is yours.")
        lines.append("Check it on screen, then submit yourself or say "
                     "'booking submit confirm=true'.")
        return "\n".join(lines)

    return f"Unknown booking action '{action}'.\n\n{HELP}"
