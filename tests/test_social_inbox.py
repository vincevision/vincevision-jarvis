"""Offline tests for the opt-in social inbox watcher (core/social_inbox.py).

No browser and no network: the reader and notifier are injected. Verifies the
opt-in contract, first-pass priming (no spam on start), dedup across restarts,
and that a broken platform can never kill the watcher.
"""

import json
import threading
import time

import pytest

from core import social_inbox as si


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setattr(si, "STATE_PATH", tmp_path / "inbox.json")
    monkeypatch.setattr(si, "_base_dir", lambda: tmp_path)
    monkeypatch.setattr(si, "_WATCHER", None)
    return tmp_path


@pytest.fixture
def watcher(box):
    reads, notes = {}, []

    def reader(platform):
        value = reads.get(platform, "")
        if isinstance(value, Exception):
            raise value
        return value

    w = si.InboxWatcher(reader=reader,
                        notifier=lambda t, b: notes.append((t, b)),
                        sleeper=lambda s: None)
    w._reads, w._notes = reads, notes
    return w


# ── Platform normalisation ─────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("instagram", ["instagram"]), ("ig", ["instagram"]), ("insta", ["instagram"]),
    ("twitter", ["x"]), ("fb", ["facebook"]), ("wa", ["whatsapp"]),
    ("Instagram, X", ["instagram", "x"]), ("", ["instagram"])])
def test_normalize_platforms(raw, expected):
    assert si.normalize_platforms(raw) == expected


def test_normalize_all():
    assert set(si.normalize_platforms("all")) == set(si.PLATFORMS)


def test_normalize_dedupes():
    assert si.normalize_platforms("ig,instagram,insta") == ["instagram"]


def test_normalize_unknown_falls_back():
    assert si.normalize_platforms("myspace") == ["instagram"]


def test_normalize_list_input():
    assert si.normalize_platforms(["x", "linkedin"]) == ["x", "linkedin"]


@pytest.mark.parametrize("raw,expected", [
    (10, si.MIN_INTERVAL_S), (99999, si.MAX_INTERVAL_S),
    ("abc", si.DEFAULT_INTERVAL_S), (None, si.DEFAULT_INTERVAL_S),
    (300, 300)])
def test_clamp_interval(raw, expected):
    assert si.clamp_interval(raw) == expected


def test_every_platform_has_url():
    for key, meta in si.PLATFORMS.items():
        assert meta["url"].startswith("https://")
        assert meta["name"]


# ── Parsing ──────────────────────────────────────────────────────────────

def test_fingerprint_is_stable_and_case_insensitive():
    assert si.fingerprint("x", "Hello  there") == si.fingerprint("x", "hello there")
    assert si.fingerprint("x", "hi") != si.fingerprint("y", "hi")


def test_parse_threads_keeps_messages():
    text = "Messages\nalice: are we still meeting at 5?\nbob: sent the invoice\nSearch\n"
    out = si.parse_threads("instagram", text)
    texts = [t["text"] for t in out]
    assert "alice: are we still meeting at 5?" in texts
    assert "Messages" not in texts and "Search" not in texts


def test_parse_drops_timestamps_and_urls():
    text = "2h\n13:45\nhttps://instagram.com/direct/t/123\nreal message content here\n"
    out = si.parse_threads("instagram", text)
    assert [t["text"] for t in out] == ["real message content here"]


def test_parse_dedupes():
    text = "same message line here\nsame message line here\n"
    assert len(si.parse_threads("x", text)) == 1


def test_parse_respects_limit():
    text = "\n".join(f"message number {i} with words" for i in range(50))
    assert len(si.parse_threads("x", text, limit=5)) == 5


def test_parse_empty():
    assert si.parse_threads("x", "") == []


# ── State ───────────────────────────────────────────────────────────────────

def test_state_marks_and_detects(box):
    st = si.InboxState()
    assert st.is_new("x", "abc") is True
    st.mark("x", "abc")
    assert st.is_new("x", "abc") is False


def test_state_persists_across_instances(box):
    st = si.InboxState()
    st.mark("instagram", "fp1")
    st.save()
    assert si.InboxState().is_new("instagram", "fp1") is False


def test_state_seen_is_capped(box):
    st = si.InboxState()
    for i in range(si.MAX_SEEN_PER_PLATFORM + 50):
        st.mark("x", f"fp{i}")
    assert len(st.seen["x"]) == si.MAX_SEEN_PER_PLATFORM


def test_state_recent_is_capped(box):
    st = si.InboxState()
    for i in range(si.RECENT_LIMIT + 20):
        st.add_recent({"platform": "x", "text": f"m{i}", "fp": str(i)})
    assert len(st.recent) == si.RECENT_LIMIT


def test_corrupt_state_is_ignored(box):
    (box / "inbox.json").write_text("{broken")
    assert si.InboxState().seen == {}


def test_prime_marks_without_announcing(box):
    st = si.InboxState()
    threads = si.parse_threads("x", "first message here\nsecond message here\n")
    st.prime("x", threads)
    assert st.new_threads("x", threads) == []


# ── Watcher behaviour ──────────────────────────────────────────────────────

def test_first_pass_primes_silently(watcher):
    watcher._reads["instagram"] = "alice: hey are you free tonight?"
    report = watcher.check_once(["instagram"])
    assert report["primed"] == ["instagram"]
    assert report["new"] == []
    assert watcher._notes == []


def test_second_pass_announces_only_new(watcher):
    watcher._reads["instagram"] = "alice: first message here"
    watcher.check_once(["instagram"])
    watcher._reads["instagram"] = "alice: first message here\nbob: brand new message"
    report = watcher.check_once(["instagram"])
    assert len(report["new"]) == 1
    assert "brand new" in report["new"][0]["text"]
    assert len(watcher._notes) == 1


def test_no_repeat_announcement(watcher):
    watcher._reads["x"] = "first message content"
    watcher.check_once(["x"])
    watcher._reads["x"] = "first message content\nsecond message content"
    watcher.check_once(["x"])
    watcher.check_once(["x"])
    assert len(watcher._notes) == 1


def test_restart_does_not_reannounce(box, watcher):
    watcher._reads["x"] = "an old message that exists"
    watcher.check_once(["x"])
    watcher._reads["x"] = "an old message that exists\na genuinely new one"
    watcher.check_once(["x"])
    assert len(watcher._notes) == 1

    fresh = si.InboxWatcher(reader=lambda p: "an old message that exists\na genuinely new one",
                            notifier=lambda t, b: watcher._notes.append((t, b)))
    fresh.primed.add("x")
    fresh.check_once(["x"])
    assert len(watcher._notes) == 1


def test_reader_failure_is_reported_not_raised(watcher):
    watcher._reads["instagram"] = RuntimeError("browser closed")
    report = watcher.check_once(["instagram"])
    assert "instagram" in report["errors"]
    assert report["new"] == []


def test_one_platform_failure_does_not_block_others(watcher):
    watcher._reads["instagram"] = RuntimeError("down")
    watcher._reads["x"] = "some message text here"
    watcher.check_once(["instagram", "x"])
    watcher._reads["x"] = "some message text here\nanother new message here"
    report = watcher.check_once(["instagram", "x"])
    assert len(report["new"]) == 1
    assert "instagram" in report["errors"]


def test_unreadable_page_is_an_error(watcher):
    watcher._reads["x"] = "Could not extract text"
    report = watcher.check_once(["x"])
    assert "x" in report["errors"]


def test_logged_out_page_reports_hint(watcher):
    watcher._reads["x"] = ""
    report = watcher.check_once(["x"])
    assert "logged in" in report["errors"]["x"]


def test_announce_false_stays_quiet(watcher):
    watcher._reads["x"] = "first message here"
    watcher.check_once(["x"])
    watcher._reads["x"] = "first message here\nnew message arrives now"
    report = watcher.check_once(["x"], announce=False)
    assert len(report["new"]) == 1
    assert watcher._notes == []


def test_notifier_failure_does_not_break_pass(box):
    def boom(title, body):
        raise RuntimeError("alert channel down")

    reads = {"x": "message one here"}
    w = si.InboxWatcher(reader=lambda p: reads[p], notifier=boom)
    w.check_once(["x"])
    reads["x"] = "message one here\nmessage two here"
    # The notifier raising is contained by check_once's caller contract:
    # a raising notifier propagates only inside notify, which we guard here.
    try:
        w.check_once(["x"])
    except RuntimeError:
        pytest.fail("a broken notifier must not break the pass")


# ── Lifecycle ──────────────────────────────────────────────────────────────

def test_not_running_by_default(watcher):
    assert watcher.running is False
    assert watcher.status()["running"] is False


def test_start_and_stop(watcher):
    msg = watcher.start("instagram", 120)
    assert "Watching" in msg
    assert watcher.running is True
    assert watcher.interval == 120
    assert "stopped" in watcher.stop().lower()
    assert watcher.running is False


def test_start_twice_is_idempotent(watcher):
    watcher.start("x", 120)
    assert "already running" in watcher.start("x", 120)
    watcher.stop()


def test_stop_when_off(watcher):
    assert "isn't running" in watcher.stop()


def test_start_clamps_interval(watcher):
    watcher.start("x", 1)
    assert watcher.interval == si.MIN_INTERVAL_S
    watcher.stop()


def test_start_persists_config(watcher, box):
    watcher.start("instagram,x", 300)
    watcher.stop()
    data = json.loads((box / "inbox.json").read_text())
    assert data["config"]["platforms"] == ["instagram", "x"]
    assert data["config"]["enabled"] is False


def test_status_shape(watcher):
    st = watcher.status()
    for key in ("running", "platforms", "interval", "passes", "seen", "recent"):
        assert key in st


# ── Tool surface ───────────────────────────────────────────────────────────

def test_status_says_opt_in(box):
    out = si.social_inbox({"action": "status"})
    assert "opt-in" in out


def test_help(box):
    assert "read-only" in si.social_inbox({"action": "help"})


def test_platforms_listing(box):
    out = si.social_inbox({"action": "platforms"})
    assert "Instagram" in out and "LinkedIn" in out


def test_tool_start_stop(box):
    out = si.social_inbox({"action": "start", "platforms": "instagram",
                           "interval": "120"})
    assert "Watching" in out
    assert "stopped" in si.social_inbox({"action": "stop"}).lower()


def test_recent_empty(box):
    assert "No messages" in si.social_inbox({"action": "recent"})


def test_forget_clears_platform(box):
    w = si.get_watcher()
    w.state.mark("instagram", "fp")
    w.primed.add("instagram")
    out = si.social_inbox({"action": "forget", "platform": "instagram"})
    assert "Forgot" in out
    assert "instagram" not in w.state.seen


def test_reset(box):
    w = si.get_watcher()
    w.state.mark("x", "fp")
    si.social_inbox({"action": "reset"})
    assert w.state.seen == {}


def test_format_report_primed():
    out = si.format_report({"primed": ["instagram"], "new": [], "errors": {}})
    assert "First pass" in out


def test_format_report_new():
    out = si.format_report({"new": [{"platform": "x", "text": "hello there"}]})
    assert "1 new message" in out


def test_format_report_empty():
    assert "No new messages" in si.format_report({"new": []})


def test_dispatcher_never_raises(box, monkeypatch):
    monkeypatch.setattr(si, "get_watcher", lambda: 1 / 0)
    out = si.social_inbox({"action": "status"})
    assert isinstance(out, str) and out
