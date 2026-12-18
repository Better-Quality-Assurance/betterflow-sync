"""Review fixes for "Were you in a meeting?" (desktop half).

A Yes becomes paid hours, so every uncertain path must end in "not counted"
while an explicit Yes must not be lost. Each class below pins one finding
through the real IdleManager, SyncEngine, queue and MeetingQuestion; only the
OS dialog (the ``ask`` callable) and the HTTP client are faked.
"""

import contextlib
import threading
import zoneinfo
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from src.config import Config, WorkingHoursConfig
from src.idle_manager import IdleManager
from src.meeting_confirm import MeetingQuestion
from src.meeting_dialog import NO, YES, DialogResult, build_text
from src.sync.bf_client import BetterFlowAuthError, SyncResult
from src.sync.front_window_log import FrontWindowLog
from src.sync.queue import OfflineQueue
from src.sync.sync_engine import EgressSnapshot, SyncEngine

BUCHAREST = zoneinfo.ZoneInfo("Europe/Bucharest")
TEAMS_URL = "https://teams.microsoft.com/v2/"
# The real incident (device 63): Safari on Teams, window event from 14:00:55 UTC,
# last input 14:01:29, back 14:33:06, titles hashed.
INC_WINDOW = datetime(2026, 12, 18, 14, 0, 55, tzinfo=timezone.utc)
INC_START = datetime(2026, 12, 18, 14, 1, 29, tzinfo=timezone.utc)
INC_END = datetime(2026, 12, 18, 14, 33, 6, tzinfo=timezone.utc)

B = datetime(2026, 12, 18, 10, 0, 0, tzinfo=timezone.utc)  # "last input" in unit tests


def secs(n):
    return timedelta(seconds=n)


# --- rig -------------------------------------------------------------------


def make_rig(tmp_path, *, account="alice@corp.test", enforced=False, work_end="23:59"):
    cfg = Config()
    cfg.update_from_server({"capabilities": ["meeting_confirm", "lock_time"]})
    cfg.working_hours.known = True
    cfg.working_hours.enforced = enforced
    cfg.working_hours.work_end = work_end
    bf = Mock()
    ok = SyncResult(success=True, events_synced=1)
    bf.send_events.return_value = ok
    bf.credential_generation.return_value = 1
    aw = Mock()
    queue = OfflineQueue(db_path=tmp_path / "q.db", max_size=1000)
    # Took over long ago, so the fixed December spans below belong to this account.
    queue.bind_account(account, restored_session=False, now=datetime(2020, 1, 1, tzinfo=timezone.utc))
    eng = SyncEngine(aw=aw, bf=bf, queue=queue, config=cfg, time_tracker=Mock())
    asked = []

    def ask(s, e):
        asked.append((s, e))
        return DialogResult(YES)

    question = MeetingQuestion(
        is_enabled=lambda: cfg.capabilities.meeting_confirm,
        session=lambda: (True, queue.owner_since),
        upload=eng.send_meeting_confirmed,
        ask=ask,
        clip=lambda s, e: cfg.working_hours.clip_span(s, e),
        min_span_seconds=20 * 60,
        supported=lambda: True,
    )
    mgr = IdleManager(eng, Mock(), aw, cfg, meeting_question=question)
    return eng, mgr, asked, cfg, bf


def front(eng, app, start, dur, url=None):
    """One window event through the same tap production uses."""
    eng._call_detector.process_event(app, "hashed-title", url, start, dur)


def meeting_events(bf):
    return [
        e
        for c in bf.send_events.call_args_list
        for e in c.args[0]
        if e["bucket_type"] == "meeting_confirmed"
    ]


def wait_dialog():
    for t in threading.enumerate():
        if t.name == "meeting-question":
            t.join(5)


def returns(mgr, start, end=None):
    """The person comes back after an idle span that began at ``start``."""
    mgr._idle_paused = True
    mgr._idle_start = start
    mgr.clear_idle_pause(person_returned=True)
    wait_dialog()


# --- finding 1: the window just AFTER the last input -----------------------


class TestFrontWindowAfterLastInput:
    def test_the_click_that_brought_teams_to_the_front(self):
        """Slack's last heartbeat 0.6 s before the click, Teams' first 1.4 s
        after: the exact click instant sits in the gap between them."""
        log = FrontWindowLog()
        log.record("Slack", None, B - secs(60.6), 60)
        log.record("Safari", TEAMS_URL, B + secs(1.4), 1900)
        assert log.teams_after(B) is True

    def test_old_window_ends_exactly_at_the_click(self):
        log = FrontWindowLog()
        log.record("Slack", None, B - secs(60), 60)  # ends at B
        log.record("Safari", TEAMS_URL, B, 1900)
        assert log.teams_after(B) is True

    def test_teams_to_teams_with_a_title_change(self):
        """A title change makes a new window event; both are Teams."""
        log = FrontWindowLog()
        log.record("Safari", TEAMS_URL, B - secs(300), 300.4)  # ends just after B
        log.record("Safari", TEAMS_URL, B + secs(0.9), 1900)
        assert log.teams_after(B) is True

    def test_a_switch_away_from_teams_at_the_last_moment_does_not_ask(self):
        log = FrontWindowLog()
        log.record("Safari", TEAMS_URL, B - secs(300), 300.3)  # last heartbeat after B
        log.record("Slack", None, B + secs(1.5), 1900)
        assert log.teams_after(B) is False

    def test_switch_away_with_a_gap_does_not_ask(self):
        log = FrontWindowLog()
        log.record("Safari", TEAMS_URL, B - secs(300), 299.4)  # ends before B
        log.record("Slack", None, B + secs(1.4), 1900)
        assert log.teams_after(B) is False

    def test_the_settle_instant_falls_in_a_gap_nearest_window_is_teams(self):
        log = FrontWindowLog()
        log.record("Safari", TEAMS_URL, B - secs(60), 62.0)  # ends B+2.0
        log.record("Safari", TEAMS_URL, B + secs(4.5), 1900)
        assert log.teams_after(B) is True

    def test_the_settle_instant_falls_in_a_gap_nearest_window_is_not_teams(self):
        log = FrontWindowLog()
        log.record("Safari", TEAMS_URL, B - secs(60), 62.0)  # ends B+2.0 (1.0 s away)
        log.record("Slack", None, B + secs(3.5), 1900)  # 0.5 s away
        assert log.teams_after(B) is False

    def test_steady_teams_still_asks(self):
        log = FrontWindowLog()
        log.record("Safari", TEAMS_URL, B - secs(34), 1900)
        assert log.teams_after(B) is True

    def test_no_window_just_after_fails_closed(self):
        """Teams ended long before, or only began long after: unknown, not Teams."""
        before = FrontWindowLog()
        before.record("Safari", TEAMS_URL, B - secs(600), 570)  # ends 30 s before
        assert before.teams_after(B) is False
        after = FrontWindowLog()
        after.record("Slack", None, B - secs(60), 60)
        after.record("Safari", TEAMS_URL, B + secs(30), 1900)  # 30 s later
        assert after.teams_after(B) is False

    def test_empty_log_and_naive_datetimes_are_not_teams(self):
        assert FrontWindowLog().teams_after(B) is False
        log = FrontWindowLog()
        log.record("Safari", TEAMS_URL, B - secs(34), 1900)
        assert log.teams_after(datetime(2026, 12, 18, 10, 0, 0)) is False

    def test_real_incident_is_asked_with_the_approved_local_times(self, tmp_path):
        eng, mgr, asked, *_ = make_rig(tmp_path)
        front(eng, "Safari", INC_WINDOW, (INC_END - INC_WINDOW).total_seconds(), TEAMS_URL)
        mgr._offer_meeting_question(INC_START, INC_END)
        wait_dialog()
        assert asked == [(INC_START, INC_END)]
        text = build_text(*asked[0], tz=BUCHAREST)
        assert "from 16:01 to 16:33?" in text

    def test_click_into_teams_asks_through_the_engine(self, tmp_path):
        eng, mgr, asked, *_ = make_rig(tmp_path)
        front(eng, "Slack", B - secs(60.6), 60)
        front(eng, "Safari", B + secs(1.4), 1900, TEAMS_URL)
        mgr._offer_meeting_question(B, B + secs(1900))
        wait_dialog()
        assert asked, "the click that brought Teams to the front must still ask"


# --- finding 2: a sleep, lock or display-off inside the span ---------------


class TestInterruptionInsideTheSpan:
    def _teams_span(self, tmp_path):
        eng, mgr, asked, cfg, bf = make_rig(tmp_path)
        start = datetime.now(timezone.utc) - timedelta(minutes=33)
        front(eng, "Safari", start - secs(30), 3000, TEAMS_URL)
        return eng, mgr, asked, bf, start

    def test_control_without_interruption_asks(self, tmp_path):
        eng, mgr, asked, bf, start = self._teams_span(tmp_path)
        returns(mgr, start)
        assert asked

    def test_an_interruption_after_the_start_means_no_question(self, tmp_path):
        eng, mgr, asked, bf, start = self._teams_span(tmp_path)
        mgr.record_interruption(start + timedelta(minutes=10))
        returns(mgr, start)
        assert asked == []
        assert meeting_events(bf) == []

    def test_an_interruption_before_the_start_does_not_block(self, tmp_path):
        eng, mgr, asked, bf, start = self._teams_span(tmp_path)
        mgr.record_interruption(start - timedelta(minutes=10))
        returns(mgr, start)
        assert asked

    @pytest.mark.parametrize(
        "event",
        [
            "on_system_sleep",
            "on_system_wake",
            "on_display_sleep",
            "on_display_wake",
            "on_screen_lock",
            "on_screen_unlock",
        ],
    )
    def test_every_sleep_lock_and_display_event_is_recorded(self, tmp_path, event):
        """on_display_wake used to return before any record when no display-off
        was open, and on_screen_unlock never recorded anything."""
        from src.system_event_handler import SystemEventHandler

        eng, mgr, asked, cfg, bf = make_rig(tmp_path)
        coordinator = Mock()
        coordinator.is_on_break = False
        coordinator.record_interruption.side_effect = mgr.record_interruption
        handler = SystemEventHandler(
            coordinator=coordinator,
            sync_engine=eng,
            bf=Mock(),
            aw=Mock(),
            tray=Mock(),
            reminder_manager=Mock(),
            pause_state_lock=threading.Lock(),
            shutdown_fn=Mock(),
        )
        assert mgr._last_interruption_ts is None
        with contextlib.suppress(Exception):  # its other side effects are not under test
            getattr(handler, event)()
        assert mgr._last_interruption_ts is not None, event

    def test_lock_unlock_then_stale_repause_never_asks(self, tmp_path):
        """After unlock a tick can re-pause with an idle_start from before the
        lock (the tracker has not polled yet). The asked span would contain the
        lock."""
        eng, mgr, asked, bf, start = self._teams_span(tmp_path)
        mgr.record_interruption(start + timedelta(minutes=5))  # lock
        mgr.record_interruption(start + timedelta(minutes=6))  # unlock
        returns(mgr, start)  # stale re-pause, same idle_start
        assert asked == []

    def test_the_same_span_is_asked_only_once(self, tmp_path):
        """A stale re-pause after the person returned offers the SAME start
        again; the remembered-span set is what stops a second dialog."""
        eng, mgr, asked, bf, start = self._teams_span(tmp_path)
        returns(mgr, start)
        returns(mgr, start)
        assert len(asked) == 1


# --- finding 3: one working-hours rule for the dialog and both senders -----


class TestWorkingHoursClip:
    def _wh(self, work_end="18:00"):
        wh = WorkingHoursConfig(enforced=True, known=True, work_end=work_end)
        return wh

    def test_clip_span_clamps_the_end_to_the_close(self):
        wh = self._wh("18:00")  # Bucharest, UTC+2: closes 16:00 UTC
        start = datetime(2026, 12, 18, 15, 57, 0, tzinfo=timezone.utc)
        end = datetime(2026, 12, 18, 16, 29, 0, tzinfo=timezone.utc)
        assert wh.clip_span(start, end) == (start, datetime(2026, 12, 18, 16, 0, tzinfo=timezone.utc))

    def test_clip_span_leaves_an_in_window_span_alone(self):
        wh = self._wh("18:00")
        start = datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc)
        end = datetime(2026, 12, 18, 9, 40, tzinfo=timezone.utc)
        assert wh.clip_span(start, end) == (start, end)

    def test_clip_span_refuses_a_start_outside_hours_and_an_unknown_schedule(self):
        wh = self._wh("18:00")
        late = datetime(2026, 12, 18, 17, 0, tzinfo=timezone.utc)  # 19:00 local
        assert wh.clip_span(late, late + timedelta(hours=1)) is None
        unknown = WorkingHoursConfig(enforced=True, known=False)
        assert unknown.clip_span(B, B + timedelta(hours=1)) is None

    def test_dialog_span_is_exactly_the_uploaded_span_at_the_close(self, tmp_path):
        """Dialog offered 17:57-18:29 and then uploaded 300 s."""
        eng, mgr, asked, cfg, bf = make_rig(tmp_path, enforced=True, work_end="23:59")
        now = datetime.now(timezone.utc)
        start = now - timedelta(minutes=60)
        close = now - timedelta(minutes=20)  # the window closes 40 min into the span
        cfg.working_hours.clip_span = lambda s, e: (s, min(e, close)) if s < close else None
        front(eng, "Safari", start - secs(30), 7200, TEAMS_URL)
        returns(mgr, start)
        assert len(asked) == 1
        shown = (asked[0][1] - asked[0][0]).total_seconds()
        paid = meeting_events(bf)[0]["duration"]
        assert shown == pytest.approx(40 * 60, abs=1)
        assert paid == pytest.approx(shown, abs=1)

    def test_nothing_or_too_little_remaining_asks_nothing(self, tmp_path):
        eng, mgr, asked, cfg, bf = make_rig(tmp_path)
        now = datetime.now(timezone.utc)
        start = now - timedelta(minutes=60)
        front(eng, "Safari", start - secs(30), 7200, TEAMS_URL)
        cfg.working_hours.clip_span = lambda s, e: None
        returns(mgr, start)
        assert asked == []
        # 5 minutes remain: under the 20 minute minimum
        cfg.working_hours.clip_span = lambda s, e: (s, s + secs(300))
        returns(mgr, start + secs(1))
        assert asked == []

    def test_a_server_config_update_replaces_the_schedule_the_dialog_uses(self, tmp_path):
        """update_from_server REPLACES config.working_hours; the dialog must read
        the new object, not one captured at wiring time."""
        eng, mgr, asked, cfg, bf = make_rig(tmp_path)
        cfg.working_hours = WorkingHoursConfig(enforced=True, known=True, work_end="18:00")
        late = datetime(2026, 12, 18, 17, 0, tzinfo=timezone.utc)  # 19:00 local
        front(eng, "Safari", late - secs(30), 7200, TEAMS_URL)
        mgr._offer_meeting_question(late, late + timedelta(minutes=40))
        wait_dialog()
        assert asked == []

    def test_the_production_wiring_reads_the_schedule_live(self, tmp_path):
        """create_meeting_question must not capture a bound method of the
        working-hours object that update_from_server later replaces."""
        from src.meeting_confirm import create_meeting_question

        eng, mgr, asked, cfg, bf = make_rig(tmp_path)
        question = create_meeting_question(eng, cfg, lambda: (True, None))
        late = datetime(2026, 12, 18, 17, 0, tzinfo=timezone.utc)  # 19:00 local
        assert question._clip(late, late + timedelta(hours=1)) == (late, late + timedelta(hours=1))
        cfg.working_hours = WorkingHoursConfig(enforced=True, known=True, work_end="18:00")
        assert question._clip(late, late + timedelta(hours=1)) is None

    def test_send_meeting_confirmed_uses_the_shared_rule(self, tmp_path):
        """Delete the end clamp from the sender and this goes red."""
        eng, mgr, asked, cfg, bf = make_rig(tmp_path, enforced=True, work_end="18:00")
        start = datetime(2026, 12, 18, 15, 57, 0, tzinfo=timezone.utc)
        end = datetime(2026, 12, 18, 16, 29, 0, tzinfo=timezone.utc)
        eng.send_meeting_confirmed(start, end)
        [ev] = meeting_events(bf)
        assert ev["duration"] == pytest.approx(180)

    def test_send_meeting_confirmed_drops_a_start_outside_hours(self, tmp_path):
        eng, mgr, asked, cfg, bf = make_rig(tmp_path, enforced=True, work_end="18:00")
        eng.send_meeting_confirmed(
            datetime(2026, 12, 18, 17, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 18, 18, 0, tzinfo=timezone.utc),
        )
        assert meeting_events(bf) == []

    def test_status_span_uses_the_shared_rule_too(self, tmp_path):
        eng, mgr, asked, cfg, bf = make_rig(tmp_path, enforced=True, work_end="18:00")
        eng.send_idle_event(
            datetime(2026, 12, 18, 15, 57, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 18, 16, 29, 0, tzinfo=timezone.utc),
        )
        [ev] = [e for c in bf.send_events.call_args_list for e in c.args[0]]
        assert ev["duration"] == pytest.approx(180)


# --- finding 4: one 401 must not lose a Yes --------------------------------


class TestAYesSurvivesAndNeverCrossesUsers:
    SPAN = (INC_START, INC_START + timedelta(minutes=30))

    def _rows(self, queue):
        return queue.size()

    def test_a_401_queues_the_yes(self, tmp_path):
        eng, mgr, asked, cfg, bf = make_rig(tmp_path)
        bf.send_events.side_effect = BetterFlowAuthError("401")
        eng.send_meeting_confirmed(*self.SPAN)
        assert eng.queue.size() == 1

    def test_an_offline_failure_queues_the_yes(self, tmp_path):
        eng, mgr, asked, cfg, bf = make_rig(tmp_path)
        bf.send_events.return_value = SyncResult(success=False, error="offline")
        eng.send_meeting_confirmed(*self.SPAN)
        assert eng.queue.size() == 1

    def test_the_queued_yes_is_delivered_later_to_the_same_account(self, tmp_path):
        eng, mgr, asked, cfg, bf = make_rig(tmp_path)
        bf.send_events.side_effect = BetterFlowAuthError("401")
        eng.send_meeting_confirmed(*self.SPAN)
        rows = eng.queue.dequeue(10)
        assert [r.event_data["bucket_type"] for r in rows] == ["meeting_confirmed"]

    def test_a_different_account_binding_drops_the_queued_yes(self, tmp_path):
        eng, mgr, asked, cfg, bf = make_rig(tmp_path, account="alice@corp.test")
        bf.send_events.side_effect = BetterFlowAuthError("401")
        eng.send_meeting_confirmed(*self.SPAN)
        assert eng.queue.size() == 1
        eng.queue.bind_account("bob@corp.test", restored_session=False)
        assert eng.queue.size() == 0
        assert eng.queue.dequeue(10) == []

    def test_enqueue_refuses_a_row_recorded_under_another_account(self, tmp_path):
        """_egress_enqueue pins the account of its snapshot; if bob took over
        between the snapshot and the write the row is refused, not re-tagged."""
        eng, mgr, asked, cfg, bf = make_rig(tmp_path, account="alice@corp.test")
        eng.queue.bind_account("bob@corp.test", restored_session=False)
        eng._egress_local.snapshot = EgressSnapshot(
            account="alice@corp.test", owner_since=None, generation=1
        )
        try:
            added = eng._egress_enqueue([{"id": "x", "timestamp": B.isoformat(), "duration": 5}])
        finally:
            eng._egress_local.snapshot = None
        assert added == 0
        assert eng.queue.size() == 0

    def test_a_yes_for_a_span_before_the_new_owner_took_over_is_never_sent(self, tmp_path):
        eng, mgr, asked, cfg, bf = make_rig(tmp_path, account="alice@corp.test")
        eng.queue.bind_account("bob@corp.test", restored_session=False)
        # alice's span ended before bob took over the machine
        old = eng.queue.owner_since - timedelta(hours=2)
        eng.send_meeting_confirmed(old, old + timedelta(minutes=30))
        assert bf.send_events.call_count == 0
        assert eng.queue.size() == 0

    def test_a_session_that_changed_while_the_dialog_was_open_uploads_nothing(self, tmp_path):
        eng, mgr, asked, cfg, bf = make_rig(tmp_path, account="alice@corp.test")
        now = datetime.now(timezone.utc)
        start = now - timedelta(minutes=33)
        front(eng, "Safari", start - secs(30), 3000, TEAMS_URL)
        question = mgr._meeting_question

        def ask_then_switch(s, e):
            eng.queue.bind_account("bob@corp.test", restored_session=False)
            return DialogResult(YES)

        question._ask = ask_then_switch
        returns(mgr, start)
        assert meeting_events(bf) == []
        assert eng.queue.size() == 0


# --- finding 5: a broken dialog is not a No --------------------------------


class TestBrokenDialogIsVisible:
    def _question(self, result, failures):
        return MeetingQuestion(
            is_enabled=lambda: True,
            session=lambda: (True, "who"),
            upload=lambda s, e: failures.append(("UPLOADED", s, e)),
            clip=lambda s, e: (s, e),
            ask=lambda s, e: result,
            min_span_seconds=60,
            supported=lambda: True,
            on_failed=lambda r: failures.append(("FAILED", r)),
        )

    def test_failed_is_reported_once_with_exit_code_and_stderr_and_never_counts(self):
        from src.meeting_dialog import FAILED

        seen = []
        failed = DialogResult(FAILED, 2, "osascript: no access")
        t = self._question(failed, seen).offer(B, B + secs(1800), True)
        t.join(5)
        assert seen == [("FAILED", failed)]

    @pytest.mark.parametrize("outcome", ["no", "timeout", "yes"])
    def test_a_no_a_timeout_and_a_yes_are_not_failures(self, outcome):
        seen = []
        t = self._question(DialogResult(outcome), seen).offer(B, B + secs(1800), True)
        t.join(5)
        assert [x for x in seen if x[0] == "FAILED"] == []

    def test_the_reporter_is_not_flooded_by_a_dialog_that_breaks_every_time(self):
        from src.error_reporter import ErrorReporter
        from src.meeting_confirm import _report_dialog_failure
        from src.meeting_dialog import FAILED

        reporter = ErrorReporter(endpoint="https://reports.invalid/x", dsn="dsn", release="t")
        posted = []
        reporter._post = posted.append
        engine = Mock()
        engine.error_reporter = reporter
        for i in range(5):
            _report_dialog_failure(engine, DialogResult(FAILED, i, f"err {i}"))
        for t in threading.enumerate():
            if t.name == "error-report":
                t.join(5)
        assert len(posted) == 1
        assert posted[0]["context"]["exit_code"] == 0
        assert posted[0]["fingerprint"] == "meeting-dialog-failed"

    def test_no_reporter_is_fine(self):
        from src.meeting_confirm import _report_dialog_failure
        from src.meeting_dialog import FAILED

        engine = Mock()
        engine.error_reporter = None
        _report_dialog_failure(engine, DialogResult(FAILED, 1, "x"))


# --- finding 5: one INFO line per Teams span, never a title or URL ---------


class TestSpanLogging:
    def _info(self, caplog):
        return [r.getMessage() for r in caplog.records if r.levelname == "INFO"
                and "meeting question" in r.getMessage()]

    def test_an_asked_span_logs_one_line_and_no_title_or_url(self, tmp_path, caplog):
        caplog.set_level("INFO")
        eng, mgr, asked, *_ = make_rig(tmp_path)
        eng._call_detector.process_event(
            "Safari", "SECRET-TITLE-123", "https://teams.microsoft.com/l/meetup/SECRETPATH",
            B - secs(30), 7200,
        )
        mgr._offer_meeting_question(B, B + secs(1900))
        wait_dialog()
        lines = self._info(caplog)
        assert any("asked for a Teams span" in m for m in lines)
        text = "\n".join(r.getMessage() for r in caplog.records)
        assert "SECRET" not in text and "teams.microsoft.com" not in text

    def test_a_refused_teams_span_logs_its_reason(self, tmp_path, caplog):
        caplog.set_level("INFO")
        eng, mgr, asked, cfg, bf = make_rig(tmp_path)
        front(eng, "Safari", B - secs(30), 7200, TEAMS_URL)
        mgr._offer_meeting_question(B, B + secs(60))  # far under the 20 minute minimum
        assert asked == []
        assert self._info(caplog) == ["meeting question not asked: too short after working-hours clip"]

    def test_an_interrupted_teams_span_logs_its_reason(self, tmp_path, caplog):
        caplog.set_level("INFO")
        eng, mgr, asked, cfg, bf = make_rig(tmp_path)
        front(eng, "Safari", B - secs(30), 7200, TEAMS_URL)
        mgr._offer_meeting_question(B, B + secs(1900), interrupted=True)
        assert asked == []
        assert len(self._info(caplog)) == 1 and "sleep, lock or display-off" in self._info(caplog)[0]

    def test_a_span_that_did_not_begin_in_teams_logs_nothing(self, tmp_path, caplog):
        caplog.set_level("INFO")
        eng, mgr, asked, cfg, bf = make_rig(tmp_path)
        front(eng, "Slack", B - secs(30), 7200)
        mgr._offer_meeting_question(B, B + secs(1900))
        assert self._info(caplog) == []


# --- finding 6: the front-window log keeps no title, URL or app name -------


class TestFrontWindowPrivacy:
    def test_only_a_yes_no_is_kept(self):
        log = FrontWindowLog()
        log.record("Safari", "https://teams.microsoft.com/l/meetup/SECRET?x=1", B, 60)
        log.record("Slack", "https://example.com/private/page", B + secs(70), 60)
        text = repr(list(log._entries))
        for leaked in ("SECRET", "teams.microsoft.com", "example.com", "Safari", "Slack"):
            assert leaked not in text
        assert [type(e[2]) for e in log._entries] == [bool, bool]

    def test_nothing_is_recorded_while_the_capability_is_off(self, tmp_path):
        eng, mgr, asked, cfg, bf = make_rig(tmp_path)
        cfg.capabilities.meeting_confirm = False
        front(eng, "Safari", B, 60, TEAMS_URL)
        assert list(eng._front_windows._entries) == []

    def test_switching_it_off_forgets_what_was_remembered(self, tmp_path):
        eng, mgr, asked, cfg, bf = make_rig(tmp_path)
        front(eng, "Safari", B, 60, TEAMS_URL)
        assert len(eng._front_windows._entries) == 1
        cfg.capabilities.meeting_confirm = False
        front(eng, "Safari", B + secs(61), 60, TEAMS_URL)
        assert list(eng._front_windows._entries) == []


# --- finding 6: the notice and the baseline say what the feature does ------


class TestDisclosure:
    def test_the_notice_says_the_question_may_be_asked_and_a_yes_saves_the_time(self):
        from src import privacy_notice

        text = privacy_notice.notice_text()
        assert (
            "On a Mac, after a quiet stretch with Microsoft Teams open, BetterFlow "
            "may ask whether you were in a Teams meeting. If you answer Yes, BetterFlow "
            "saves that time, and your answer, as work time."
        ) in text

    def test_meeting_confirm_is_pinned_off_and_live_not_waved_through_as_internal(self):
        from src.disclosure_baseline import BASELINE, DISCLOSED, LIVE

        declared = BASELINE["capabilities"]["meeting_confirm"]
        assert declared.kind == DISCLOSED
        assert declared.value is False
        assert declared.server == (LIVE,)


# --- second review round ----------------------------------------------------


def test_a_stretch_over_4_hours_is_never_asked_even_if_working_hours_shorten_it():
    """15:00 to 22:30 with hours ending at 18:00 must not become a 3 h meeting."""
    asked = []
    start = datetime(2026, 12, 18, 13, 0, tzinfo=timezone.utc)

    def offer(raw_hours):
        question = MeetingQuestion(
            is_enabled=lambda: True,
            session=lambda: (True, 1),
            upload=lambda s, e: None,
            clip=lambda s, e: (s, min(e, start + timedelta(hours=3))),
            ask=lambda s, e: asked.append((s, e)) or DialogResult(NO),
            min_span_seconds=60,
            supported=lambda: True,
        )
        thread = question.offer(start, start + timedelta(hours=raw_hours), True)
        if thread is not None:
            thread.join(5)

    offer(7.5)
    assert asked == []
    offer(3.5)  # control: within 4 h, so it is asked, clipped to 3 h
    assert asked == [(start, start + timedelta(hours=3))]


def test_the_real_coordinator_passes_an_interruption_to_the_idle_manager():
    """The handler tests use a fake coordinator; this is the production link."""
    from src import main

    coordinator = object.__new__(main.SyncCoordinator)
    coordinator.idle_mgr = Mock()
    coordinator.record_interruption()
    coordinator.idle_mgr.record_interruption.assert_called_once_with()
