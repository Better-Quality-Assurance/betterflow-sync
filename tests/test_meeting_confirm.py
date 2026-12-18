"""Were you in a meeting? Teams detection, the ask gate, and the upload.

The ask gate (src/meeting_confirm.py MeetingQuestion) decides whether the person
is asked at all; each condition below is broken ON ITS OWN against an otherwise
eligible span, so a condition that is quietly dropped turns exactly one test red.
"""

import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest

from src.config import Config
from src.meeting_confirm import MAX_SPAN_SECONDS, MeetingQuestion
from src.meeting_dialog import FAILED, NO, TIMEOUT, YES, DialogResult
from src.sync.call_detector import CallDetector, is_teams_window
from src.sync.front_window_log import FrontWindowLog
from src.sync.queue import OfflineQueue
from src.sync.sync_engine import SyncEngine

T0 = datetime(2026, 12, 18, 14, 1, 29, tzinfo=timezone.utc)
T1 = T0 + timedelta(seconds=1897)
THRESHOLD = 20 * 60


# --- which windows count as Teams ------------------------------------------


@pytest.mark.parametrize(
    "app,url",
    [
        ("Microsoft Teams", None),  # macOS native
        ("Microsoft Teams (work or school)", None),
        ("ms-teams", None),  # Windows new Teams process
        ("ms-teams.exe", None),
        ("Teams", None),
        ("Safari", "https://teams.microsoft.com/v2/"),
        ("Safari", "https://teams.live.com/v2/"),
        ("Google Chrome", "https://teams.cloud.microsoft/"),
        ("Safari", "https://TEAMS.MICROSOFT.COM/v2/?x=1"),  # case-insensitive host
        ("Safari", "teams.microsoft.com/v2/"),  # no scheme
        ("Safari", "https://teams.microsoft.com:443/v2/"),  # explicit port
    ],
)
def test_teams_windows_are_recognised(app, url):
    assert is_teams_window(app, url) is True


@pytest.mark.parametrize(
    "app,url",
    [
        ("Safari", None),
        ("Safari", "https://example.com/teams.microsoft.com"),  # host in the path
        ("Safari", "https://teams.microsoft.com.evil.example/"),  # suffix trick
        ("Safari", "https://evilteams.microsoft.com/"),  # prefix trick
        ("Safari", "https://example.com/?next=https://teams.microsoft.com"),
        ("Safari", "https://user@teams.microsoft.com.evil.example/"),
        ("Safari", "https://teams.microsoft.com@evil.example/"),  # userinfo trick
        ("Safari", "https://microsoft.com/"),
        ("TeamSpeak", None),
        ("TeamViewer", None),
        ("Zoom", None),
        ("", None),
        ("", ""),
    ],
)
def test_other_windows_are_not_teams(app, url):
    assert is_teams_window(app, url) is False


def test_a_hashed_title_changes_nothing():
    """Matching never reads the title, so hashing titles cannot hide Teams."""
    import inspect

    assert list(inspect.signature(is_teams_window).parameters) == ["app", "url"]


# --- remembering what was frontmost when the stretch began -----------------


def _log_with(*windows):
    log = FrontWindowLog()
    for app, url, start, dur in windows:
        log.record(app, url, start, dur)
    return log


def test_teams_at_idle_start_is_remembered_after_the_window_changes_later():
    """What counts is the window when the stretch BEGAN, not when they returned."""
    log = _log_with(
        ("Safari", "https://teams.microsoft.com/v2/", T0 - timedelta(minutes=5), 600),
        ("Safari", "https://example.com/", T0 + timedelta(minutes=40), 30),
    )
    assert log.teams_after(T0) is True


def test_non_teams_at_idle_start_stays_no_even_if_teams_comes_to_the_front_later():
    log = _log_with(
        ("Safari", "https://example.com/", T0 - timedelta(minutes=5), 600),
        ("Microsoft Teams", None, T0 + timedelta(minutes=40), 30),
    )
    assert log.teams_after(T0) is False


def test_unknown_front_window_is_not_teams():
    assert FrontWindowLog().teams_after(T0) is False
    gap = _log_with(("Microsoft Teams", None, T0 - timedelta(hours=2), 60))
    assert gap.teams_after(T0) is False, "a window that ended long before is not 'front at T0'"


def test_a_growing_heartbeat_event_is_one_window_not_many():
    log = FrontWindowLog()
    for dur in (10, 70, 130, 1900):
        log.record("Microsoft Teams", None, T0 - timedelta(seconds=5), dur)
    assert log.teams_after(T0) is True
    assert len(log._entries) == 1


def test_two_buckets_that_disagree_fail_closed():
    log = _log_with(
        ("Microsoft Teams", None, T0 - timedelta(seconds=5), 600),
        ("Safari", "https://example.com/", T0 - timedelta(seconds=5), 600),
    )
    assert log.teams_after(T0) is False


def test_the_log_is_bounded():
    log = FrontWindowLog()
    for i in range(FrontWindowLog.MAX_ENTRIES + 500):
        log.record("Safari", None, T0 + timedelta(seconds=i * 10), 5)
    assert len(log._entries) == FrontWindowLog.MAX_ENTRIES


def test_malformed_events_never_raise_and_never_count():
    log = FrontWindowLog()
    log.record(None, None, T0, 10)
    log.record("Microsoft Teams", None, T0, None)
    log.record("Microsoft Teams", None, T0, "x")
    assert log.teams_after(T0) is False


def test_call_detector_feeds_the_log_for_every_window_event():
    """The feed rides on CallDetector.process_event. Today only the ActivityWatch
    window stream passes through it; the in-process stream does so only once
    PR #335 lands, so this does NOT prove the in-process stream is fed."""
    log = FrontWindowLog()
    det = CallDetector()
    det.window_observer = log.record
    det.process_event("Safari", "Weekly sync", "https://teams.microsoft.com/v2/", T0, 1800)
    assert log.teams_after(T0 + timedelta(seconds=60)) is True


def test_a_failing_observer_never_breaks_call_detection():
    det = CallDetector()
    det.window_observer = Mock(side_effect=RuntimeError("boom"))
    det.process_event("zoom.us", "Zoom Meeting", None, T0, 60)
    assert det.is_in_call() is True


# --- the ask gate ----------------------------------------------------------


class Harness:
    """A MeetingQuestion wired to fakes. ask() records its calls and answers
    with whatever .answer is (or blocks on .gate when set)."""

    def __init__(self, **over):
        self.enabled = True
        self.session = (True, "owner-A")
        self.uploads = []
        self.asked = []
        self.answer = DialogResult(YES)
        self.gate = None
        self.ask_error = None
        kw = dict(
            is_enabled=lambda: self.enabled,
            session=lambda: self.session,
            upload=lambda s, e: self.uploads.append((s, e)),
            ask=self._ask,
            clip=lambda s, e: (s, e),
            min_span_seconds=THRESHOLD,
            supported=lambda: True,
        )
        kw.update(over)
        self.q = MeetingQuestion(**kw)

    def _ask(self, start, end):
        self.asked.append((start, end))
        if self.gate is not None:
            self.gate.wait(5)
        if self.ask_error is not None:
            raise self.ask_error
        return self.answer

    def offer(self, start=T0, end=T1, front=True):
        t = self.q.offer(start, end, front)
        if t is not None:
            t.join(5)
            assert not t.is_alive()
        return t


def test_the_eligible_span_asks_once_and_a_yes_uploads_exactly_that_span():
    h = Harness()
    assert h.offer() is not None
    assert h.asked == [(T0, T1)]
    assert h.uploads == [(T0, T1)]


@pytest.mark.parametrize(
    "name,over,offer_kw",
    [
        ("capability off", {"is_enabled": lambda: False}, {}),
        ("front window not Teams", {}, {"front": False}),
        ("span under the idle threshold", {}, {"end": T0 + timedelta(seconds=THRESHOLD - 1)}),
        ("span over 4 hours", {}, {"end": T0 + timedelta(seconds=MAX_SPAN_SECONDS + 1)}),
        ("unsupported platform", {"supported": lambda: False}, {}),
        ("not logged in", {"session": lambda: (False, "owner-A")}, {}),
        ("end before start", {}, {"end": T0 - timedelta(seconds=1)}),
    ],
)
def test_each_ask_condition_failing_alone_means_no_question(name, over, offer_kw):
    h = Harness(**over)
    assert h.offer(**offer_kw) is None, name
    assert h.asked == [], name
    assert h.uploads == [], name


def test_exactly_four_hours_is_still_asked_and_just_over_is_not():
    h = Harness()
    assert h.offer(end=T0 + timedelta(seconds=MAX_SPAN_SECONDS)) is not None
    h2 = Harness()
    assert h2.offer(end=T0 + timedelta(seconds=MAX_SPAN_SECONDS + 1)) is None


def test_exactly_the_threshold_is_asked():
    h = Harness()
    assert h.offer(end=T0 + timedelta(seconds=THRESHOLD)) is not None


@pytest.mark.parametrize(
    "answer",
    [
        DialogResult(NO),
        DialogResult(TIMEOUT),
        DialogResult(FAILED, 1, "boom"),
        True,  # the old bool contract: never a Yes any more
        "yes",
        None,
        DialogResult("YES"),
        DialogResult("Yes, count it"),
    ],
)
def test_only_the_yes_outcome_uploads(answer):
    h = Harness()
    h.answer = answer
    h.offer()
    assert h.uploads == []


def test_a_no_uploads_nothing():
    h = Harness()
    h.answer = DialogResult(NO)
    h.offer()
    assert h.asked and h.uploads == []


def test_a_dialog_that_raises_is_a_no():
    h = Harness()
    h.ask_error = RuntimeError("osascript exploded")
    h.offer()
    assert h.asked and h.uploads == []


def test_an_upload_that_raises_does_not_crash_the_thread_or_retry():
    def boom(s, e):
        raise RuntimeError("network")

    h = Harness(upload=boom)
    h.offer()  # must not raise out of the thread
    assert h.asked == [(T0, T1)]


def test_capability_turned_off_while_the_dialog_was_open_uploads_nothing():
    h = Harness()

    def ask_then_rollback(start, end):
        h.enabled = False  # the server rolled the switch back mid-dialog
        return DialogResult(YES)

    h.q._ask = ask_then_rollback
    h.offer()
    assert h.uploads == []


def test_logging_out_while_the_dialog_was_open_uploads_nothing():
    h = Harness()

    def ask_then_logout(start, end):
        h.session = (False, "owner-A")
        return DialogResult(YES)

    h.q._ask = ask_then_logout
    h.offer()
    assert h.uploads == []


def test_a_different_user_signing_in_while_the_dialog_was_open_uploads_nothing():
    h = Harness()

    def ask_then_switch_user(start, end):
        h.session = (True, "owner-B")
        return DialogResult(YES)

    h.q._ask = ask_then_switch_user
    h.offer()
    assert h.uploads == []


def test_one_question_per_span():
    h = Harness()
    assert h.offer() is not None
    assert h.offer() is None, "the same span must never be asked twice"
    assert len(h.asked) == 1
    # a different span is a new question
    later = T0 + timedelta(hours=6)
    assert h.offer(start=later, end=later + timedelta(seconds=1897)) is not None
    assert len(h.asked) == 2


def test_a_no_does_not_get_asked_again_for_the_same_span():
    h = Harness()
    h.answer = DialogResult(NO)
    h.offer()
    h.offer()
    assert len(h.asked) == 1


def test_no_second_dialog_while_one_is_open():
    h = Harness()
    h.gate = threading.Event()
    first = h.q.offer(T0, T1, True)
    assert first is not None
    for _ in range(200):
        if h.asked:
            break
        time.sleep(0.01)
    other = T0 + timedelta(hours=6)
    assert h.q.offer(other, other + timedelta(seconds=1897), True) is None
    assert len(h.asked) == 1
    h.gate.set()
    first.join(5)
    # once closed, a later span may ask again
    assert h.q.offer(other, other + timedelta(seconds=1897), True) is not None


def test_offer_returns_at_once_while_the_dialog_is_open_so_sync_is_not_blocked():
    h = Harness()
    h.gate = threading.Event()
    began = time.monotonic()
    t = h.q.offer(T0, T1, True)
    returned_after = time.monotonic() - began
    assert t is not None and t.is_alive(), "the dialog is open on its own thread"
    assert returned_after < 1.0
    assert t.daemon is True, "an open dialog must never keep the app from quitting"
    h.gate.set()
    t.join(5)


def test_a_failed_offer_does_not_burn_the_span():
    """A refused offer (e.g. capability off) must not mark the span as asked, so
    it is not silently lost if the condition was transient."""
    h = Harness()
    h.enabled = False
    assert h.offer() is None
    h.enabled = True
    assert h.offer() is not None


def test_the_asked_set_is_bounded():
    h = Harness()
    for i in range(300):
        s = T0 + timedelta(days=i)
        h.offer(start=s, end=s + timedelta(seconds=1897))
    assert len(h.q._asked) <= MeetingQuestion.MAX_REMEMBERED


# --- capability: follows lock_time exactly ---------------------------------


def test_capability_defaults_off():
    assert Config().capabilities.meeting_confirm is False


def test_server_advertising_meeting_confirm_turns_it_on_and_lock_time_is_independent():
    cfg = Config()
    cfg.update_from_server({"capabilities": ["meeting_confirm"]})
    assert cfg.capabilities.meeting_confirm is True
    assert cfg.capabilities.lock_time is False
    cfg.update_from_server({"capabilities": ["lock_time"]})
    assert cfg.capabilities.meeting_confirm is False
    assert cfg.capabilities.lock_time is True


@pytest.mark.parametrize(
    "value",
    [None, [], ["something_else"], "meeting_confirm", {"meeting_confirm": True}, 7],
)
def test_absent_or_malformed_capabilities_fail_closed(value):
    cfg = Config()
    cfg.capabilities.meeting_confirm = True  # a previous fetch had it on
    payload = {} if value is None else {"capabilities": value}
    cfg.update_from_server(payload)
    assert cfg.capabilities.meeting_confirm is False


def test_capability_is_recomputed_fresh_every_fetch():
    cfg = Config()
    cfg.update_from_server({"capabilities": ["meeting_confirm"]})
    assert cfg.capabilities.meeting_confirm is True
    cfg.update_from_server({"capabilities": []})
    assert cfg.capabilities.meeting_confirm is False


def test_capability_is_never_persisted_as_on():
    import json

    cfg = Config()
    cfg.update_from_server({"capabilities": ["meeting_confirm"]})
    assert cfg.capabilities.meeting_confirm is True
    # conftest redirects get_config_file() to a temp dir; read what save() wrote.
    on_disk = json.loads(Config.get_config_file().read_text())
    assert "capabilities" in on_disk, "control: the file really was written"
    assert "meeting_confirm" not in on_disk.get("capabilities", {})
    assert Config.load().capabilities.meeting_confirm is False


def test_a_hand_edited_config_cannot_turn_it_on():
    import json

    Config().save()
    path = Config.get_config_file()
    data = json.loads(path.read_text())
    data["capabilities"] = {"meeting_confirm": True, "lock_time": True}
    path.write_text(json.dumps(data))
    loaded = Config.load()
    assert loaded.capabilities.meeting_confirm is False
    assert loaded.capabilities.lock_time is False


# --- the uploaded payload --------------------------------------------------


def _engine(tmp: Path, cfg: Config) -> SyncEngine:
    cfg.working_hours.known = True
    eng = SyncEngine(
        aw=Mock(),
        bf=Mock(),
        queue=OfflineQueue(db_path=tmp / "q.db", max_size=10000),
        config=cfg,
        time_tracker=Mock(),
    )
    ok = MagicMock()
    ok.success = True
    eng.bf.send_events.return_value = ok
    return eng


def _on(tmp_path):
    cfg = Config()
    cfg.update_from_server({"capabilities": ["meeting_confirm"]})
    return _engine(tmp_path, cfg)


def test_send_meeting_confirmed_is_a_no_op_with_the_gate_off(tmp_path):
    eng = _engine(tmp_path, Config())
    eng.queue.enqueue = Mock()
    eng.send_meeting_confirmed(T0, T1)
    eng.bf.send_events.assert_not_called()
    eng.queue.enqueue.assert_not_called()


def test_the_exact_uploaded_payload(tmp_path):
    eng = _on(tmp_path)
    eng.send_meeting_confirmed(T0, T1)
    eng.bf.send_events.assert_called_once()
    (events,), _ = eng.bf.send_events.call_args
    assert len(events) == 1
    ev = events[0]
    assert ev["bucket_type"] == "meeting_confirmed"
    assert ev["bucket_id"] == f"bf-meeting_{eng._hostname}"
    assert ev["bucket_id"] != f"bf-status_{eng._hostname}", "must not share the idle_time row key"
    assert ev["id"] == f"meeting_confirmed_{int(T0.timestamp())}"
    assert ev["timestamp"] == T0.isoformat()
    assert ev["duration"] == round((T1 - T0).total_seconds(), 2)
    assert ev["data"] == {"status": "meeting_confirmed", "app": "Microsoft Teams"}
    assert set(ev) <= {"id", "timestamp", "duration", "bucket_id", "bucket_type", "data", "project_id"}


def test_payload_carries_no_window_title_or_url(tmp_path):
    eng = _on(tmp_path)
    eng.send_meeting_confirmed(T0, T1)
    (events,), _ = eng.bf.send_events.call_args
    flat = repr(events)
    assert "http" not in flat and "title" not in flat


def test_the_id_is_deterministic_so_a_resend_patches_the_same_row(tmp_path):
    eng = _on(tmp_path)
    eng.send_meeting_confirmed(T0, T1)
    eng.send_meeting_confirmed(T0, T1)
    first, second = (c.args[0][0] for c in eng.bf.send_events.call_args_list)
    assert first["id"] == second["id"]


def test_duration_is_capped_at_four_hours_whatever_the_caller_says(tmp_path):
    eng = _on(tmp_path)
    eng.send_meeting_confirmed(T0, T0 + timedelta(hours=9))
    (events,), _ = eng.bf.send_events.call_args
    assert events[0]["duration"] == MAX_SPAN_SECONDS


def test_a_sub_second_span_sends_nothing(tmp_path):
    eng = _on(tmp_path)
    eng.send_meeting_confirmed(T0, T0 + timedelta(milliseconds=500))
    eng.bf.send_events.assert_not_called()


def test_a_failed_send_is_queued_for_retry(tmp_path):
    eng = _on(tmp_path)
    bad = MagicMock()
    bad.success = False
    bad.error = "offline"
    eng.bf.send_events.return_value = bad
    eng._egress_enqueue = Mock()
    eng.send_meeting_confirmed(T0, T1)
    eng._egress_enqueue.assert_called_once()
    assert eng._egress_enqueue.call_args.args[0][0]["bucket_type"] == "meeting_confirmed"


def test_outside_working_hours_nothing_is_sent(tmp_path):
    eng = _on(tmp_path)
    eng.config.working_hours.allows = Mock(return_value=False)
    eng.send_meeting_confirmed(T0, T1)
    eng.bf.send_events.assert_not_called()


def test_teams_was_front_at_reads_the_log_fed_by_the_call_detector(tmp_path):
    eng = _on(tmp_path)
    eng._call_detector.process_event(
        "Safari", "Weekly sync", "https://teams.microsoft.com/v2/", T0, 1800
    )
    assert eng.teams_was_front_at(T0 + timedelta(seconds=30)) is True
    assert eng.teams_was_front_at(T0 - timedelta(hours=3)) is False
