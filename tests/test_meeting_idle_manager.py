"""IdleManager hands a finished idle span to the meeting question, but only
when the PERSON came back. Every other way an idle pause ends (engagement
resume, pause, private time, sleep, lock, logout, shutdown) never asks.
"""

import types
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, Mock

import pytest

from src.config import Config
from src.idle_manager import IdleManager
from src.meeting_confirm import MeetingQuestion
from src.meeting_dialog import YES, DialogResult

IDLE_START = datetime(2026, 12, 18, 14, 1, 29, tzinfo=timezone.utc)


def _make(*, afk=True, recent_input_secs=None, in_call=False, front_teams=True):
    config = Config()
    now = datetime.now(timezone.utc)
    afk_event = types.SimpleNamespace(
        status="afk" if afk else "not-afk",
        duration=2 * 3600.0,
        timestamp=now - timedelta(hours=2),
    )
    aw = Mock()
    aw.get_latest_afk_event.return_value = afk_event
    eng = Mock()
    eng.is_paused = False
    eng.is_private = False
    eng.is_in_call.return_value = in_call
    eng.is_active_dev_session.return_value = False
    eng.is_mic_meeting_active.return_value = False
    eng.teams_was_front_at.return_value = front_teams
    question = Mock()
    mgr = IdleManager(eng, Mock(), aw, config, meeting_question=question)
    if recent_input_secs is not None:
        w = Mock()
        w.get_last_input_at.return_value = now - timedelta(seconds=recent_input_secs)
        mgr.input_watcher = w
    return mgr, eng, question


def _pause(mgr, start=None):
    mgr._idle_paused = True
    mgr._idle_start = start or IDLE_START


def _check(mgr):
    mgr.check_idle_status(
        logged_in=True,
        is_on_break=False,
        reschedule=Mock(),
        trigger_sync=Mock(),
    )


# --- the person is back: ask -----------------------------------------------


def test_recent_input_ends_the_pause_and_offers_the_question():
    mgr, eng, question = _make(recent_input_secs=3)
    _pause(mgr)
    _check(mgr)
    assert mgr.idle_paused is False
    question.offer.assert_called_once()
    start, end, front = question.offer.call_args.args
    assert start == IDLE_START and front is True
    assert end > start


def test_afk_cleared_ends_the_pause_and_offers_the_question():
    mgr, eng, question = _make(afk=False)
    _pause(mgr)
    _check(mgr)
    assert mgr.idle_paused is False
    question.offer.assert_called_once()


def test_idle_time_and_the_question_cover_the_same_span():
    """The end is frozen ONCE: idle_time and the question get the same object."""
    mgr, eng, question = _make(recent_input_secs=3)
    _pause(mgr)
    _check(mgr)
    eng.send_idle_event.assert_called_once()
    sent_start, sent_end = eng.send_idle_event.call_args.args
    q_start, q_end, _ = question.offer.call_args.args
    assert (sent_start, sent_end) == (q_start, q_end)
    assert sent_end is q_end


def test_idle_time_is_still_sent_when_a_question_is_offered():
    mgr, eng, question = _make(afk=False)
    _pause(mgr)
    _check(mgr)
    eng.send_idle_event.assert_called_once()
    question.offer.assert_called_once()


def test_the_front_window_is_looked_up_at_the_idle_start_not_at_return():
    mgr, eng, question = _make(afk=False)
    _pause(mgr)
    _check(mgr)
    eng.teams_was_front_at.assert_called_once_with(IDLE_START)


# --- every other way the pause ends: never ask ------------------------------


def test_engagement_resume_never_asks():
    mgr, eng, question = _make(afk=True, in_call=True)
    _pause(mgr)
    _check(mgr)  # still AFK but a call began: the engaged-resume path
    assert mgr.idle_paused is False
    eng.send_idle_event.assert_called_once()
    question.offer.assert_not_called()


@pytest.mark.parametrize("send_event", [True, False])
def test_a_plain_clear_never_asks(send_event):
    """Sleep, lock, display-off, pause, private time and logout all call
    clear_idle_pause() with no 'person returned' flag."""
    mgr, eng, question = _make()
    _pause(mgr)
    mgr.clear_idle_pause(send_event=send_event)
    question.offer.assert_not_called()


def test_flush_on_shutdown_never_asks():
    mgr, eng, question = _make()
    _pause(mgr)
    mgr.flush_idle_event()
    eng.send_idle_event.assert_called_once()
    question.offer.assert_not_called()


def test_a_return_with_no_idle_pause_open_never_asks():
    mgr, eng, question = _make()
    mgr.clear_idle_pause(person_returned=True)
    question.offer.assert_not_called()


def test_a_return_that_does_not_send_the_idle_event_never_asks():
    mgr, eng, question = _make()
    _pause(mgr)
    mgr.clear_idle_pause(send_event=False, person_returned=True)
    question.offer.assert_not_called()


def test_a_wake_inside_the_span_never_asks():
    mgr, eng, question = _make(afk=False)
    _pause(mgr)
    mgr.record_wake(IDLE_START + timedelta(minutes=10))
    _check(mgr)
    eng.send_idle_event.assert_called_once()
    question.offer.assert_not_called()


def test_a_wake_before_the_span_does_not_block_the_question():
    mgr, eng, question = _make(afk=False)
    _pause(mgr)
    mgr.record_wake(IDLE_START - timedelta(minutes=10))
    _check(mgr)
    question.offer.assert_called_once()


def test_a_wake_exactly_at_the_span_start_does_not_block_the_question():
    """idle_start is clamped TO the wake instant after a resume."""
    mgr, eng, question = _make(afk=False)
    _pause(mgr)
    mgr.record_wake(IDLE_START)
    _check(mgr)
    question.offer.assert_called_once()


# --- an unknown front window is passed as not-Teams ------------------------


def test_a_front_window_lookup_that_raises_is_not_teams():
    mgr, eng, question = _make(afk=False)
    eng.teams_was_front_at.side_effect = RuntimeError("log broke")
    _pause(mgr)
    _check(mgr)
    assert question.offer.call_args.args[2] is False
    eng.send_idle_event.assert_called_once()


def test_a_question_that_raises_never_breaks_the_resume():
    mgr, eng, question = _make(afk=False)
    question.offer.side_effect = RuntimeError("dialog layer broke")
    _pause(mgr)
    _check(mgr)
    assert mgr.idle_paused is False
    eng.send_idle_event.assert_called_once()


def test_without_a_question_wired_nothing_changes():
    config = Config()
    eng = Mock()
    mgr = IdleManager(eng, Mock(), Mock(), config)
    _pause(mgr)
    mgr.clear_idle_pause(person_returned=True)
    eng.send_idle_event.assert_called_once()
    eng.teams_was_front_at.assert_not_called()


# --- end to end: real question, real engine, only the dialog is faked ------


def test_yes_sends_exactly_one_meeting_event_and_idle_time_is_still_sent(tmp_path):
    from src.sync.queue import OfflineQueue
    from src.sync.sync_engine import SyncEngine

    cfg = Config()
    cfg.update_from_server({"capabilities": ["meeting_confirm"]})
    cfg.working_hours.known = True
    cfg.working_hours.allows = Mock(return_value=True)
    cfg.working_hours.window_close_after = Mock(return_value=None)
    bf = Mock()
    ok = MagicMock()
    ok.success = True
    bf.send_events.return_value = ok
    eng = SyncEngine(
        aw=Mock(), bf=bf, queue=OfflineQueue(db_path=tmp_path / "q.db", max_size=1000),
        config=cfg, time_tracker=Mock(),
    )
    start = datetime.now(timezone.utc) - timedelta(minutes=40)
    eng._call_detector.process_event(
        "Safari", "Weekly sync", "https://teams.microsoft.com/v2/",
        start - timedelta(minutes=1), 3000,
    )
    answers = []

    def ask(s, e):
        answers.append((s, e))
        return DialogResult(YES)

    question = MeetingQuestion(
        is_enabled=lambda: cfg.capabilities.meeting_confirm,
        session=lambda: (True, None),
        upload=eng.send_meeting_confirmed,
        ask=ask,
        clip=lambda s, e: cfg.working_hours.clip_span(s, e),
        min_span_seconds=cfg.sync.idle_pause_minutes * 60,
        supported=lambda: True,
    )
    mgr = IdleManager(eng, Mock(), Mock(), cfg, meeting_question=question)
    mgr._idle_paused = True
    mgr._idle_start = start

    mgr.clear_idle_pause(person_returned=True)
    # wait for the dialog thread
    import threading

    for t in threading.enumerate():
        if t.name == "meeting-question":
            t.join(5)

    batches = [c.args[0] for c in bf.send_events.call_args_list]
    kinds = sorted(ev["bucket_type"] for b in batches for ev in b)
    assert kinds == ["idle_time", "meeting_confirmed"]
    idle = next(ev for b in batches for ev in b if ev["bucket_type"] == "idle_time")
    meeting = next(ev for b in batches for ev in b if ev["bucket_type"] == "meeting_confirmed")
    assert idle["timestamp"] == meeting["timestamp"]
    assert idle["duration"] == meeting["duration"], "same span, same end"
    assert len(answers) == 1


# --- the production wiring (callsite guard) --------------------------------


def _coordinator():
    from src.main import SyncCoordinator

    cfg = Config()
    cfg.update_from_server({"capabilities": ["meeting_confirm"]})
    return SyncCoordinator(
        config=cfg, aw=MagicMock(), bf=MagicMock(), queue=MagicMock(),
        sync_engine=MagicMock(), tray=MagicMock(), aw_manager=MagicMock(),
    )


def test_the_coordinator_wires_a_meeting_question_into_the_idle_manager():
    coord = _coordinator()
    q = coord.idle_mgr._meeting_question
    assert isinstance(q, MeetingQuestion)
    assert q._upload == coord.sync_engine.send_meeting_confirmed
    assert q._min_span == coord.config.sync.idle_pause_minutes * 60


def test_the_wired_question_follows_the_capability_and_the_login():
    coord = _coordinator()
    q = coord.idle_mgr._meeting_question
    assert q._is_enabled() is True
    coord.config.capabilities.meeting_confirm = False
    assert q._is_enabled() is False
    coord.logged_in = False
    assert q._session()[0] is False
    coord.logged_in = True
    assert q._session()[0] is True


def test_a_different_account_taking_over_changes_the_session_token():
    coord = _coordinator()
    coord.logged_in = True
    coord.sync_engine.queue.owner_since = datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc)
    before = coord.idle_mgr._meeting_question._session()
    coord.sync_engine.queue.owner_since = datetime(2026, 12, 18, 14, 10, tzinfo=timezone.utc)
    after = coord.idle_mgr._meeting_question._session()
    assert before != after
