"""A computer whose clock is wrong must not lose, or misdate, tracked time (#336).

Device 20, 2026-12-17: its clock ran 8 days ahead for an hour. The server
refused every event as ``too_new``, the heartbeat reported healthy, the refused
events were dead-lettered dated 25 December, and the dead-letter replay would
have delivered them on that day.

Every test here drives code that existed before the fix (the heartbeat, the
send path, the queue drain, the dead-letter replay, the health telemetry), so
each one fails on an ASSERTION against the pre-fix tree, not on an import.

The "computer clock" in these tests is the real wall clock (or a time_machine
travel of it); the server's clock is whatever ``server_time`` the mocked
heartbeat reports. "Clock 8 days ahead" therefore means the server answers
``now - 8 days``.
"""

import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import time_machine

from src.config import Config
from src.main import SyncCoordinator
from src.sync.bf_client import BetterFlowClient, SyncResult
from src.sync.queue import OfflineQueue
from src.sync.sync_engine import SyncEngine, SyncStats

EIGHT_DAYS = timedelta(days=8)
BUCKET = "aw-watcher-window_host"


def _engine(tmp: Path) -> SyncEngine:
    engine = SyncEngine(
        aw=Mock(),
        bf=Mock(),
        queue=OfflineQueue(db_path=tmp / "q.db", max_size=10000),
        config=Config(),
        time_tracker=Mock(),
    )
    engine.bf.send_events = Mock(side_effect=lambda events, **kw: SyncResult(
        success=True, events_synced=len(events),
        accepted_ids=[e["id"] for e in events],
    ))
    return engine


def _heartbeat(engine: SyncEngine, server_offset: timedelta, times: int = 2) -> None:
    """``times`` heartbeats whose server_time is the computer's clock plus
    ``server_offset`` (negative offset = the computer is AHEAD)."""
    for _ in range(times):
        server_now = datetime.now(timezone.utc) + server_offset
        engine.bf.heartbeat = Mock(return_value={
            "data": {"server_time": server_now.isoformat(), "commands": []},
        })
        engine._send_heartbeat()


def _event(eid: str, ts: datetime, duration: float = 60.0) -> dict:
    return {
        "id": eid,
        "timestamp": ts.isoformat(),
        "duration": duration,
        "bucket_id": BUCKET,
        "data": {"app": "Terminal"},
    }


def _sent(engine: SyncEngine) -> dict:
    """id -> timestamp of every event that reached bf.send_events."""
    out = {}
    for call in engine.bf.send_events.call_args_list:
        for ev in call.args[0]:
            out[ev["id"]] = datetime.fromisoformat(ev["timestamp"])
    return out


def _drain(engine: SyncEngine) -> None:
    engine._queue_backoff_until = datetime.now(timezone.utc) - timedelta(seconds=1)
    engine._process_queue(SyncStats())


def _close(a: datetime, b: datetime, seconds: float = 30) -> bool:
    return abs((a - b).total_seconds()) <= seconds


# -- 1. the person is told --------------------------------------------------


def test_wrong_clock_is_reported_to_the_app_after_heartbeat():
    engine = _engine(Path(tempfile.mkdtemp()))
    seen = []
    engine.on_clock_skew = seen.append

    _heartbeat(engine, -EIGHT_DAYS, times=1)

    assert seen, "the heartbeat measured an 8-day skew and told nobody"
    assert abs(seen[-1] + EIGHT_DAYS.total_seconds()) < 60, seen


def _coordinator(sync_engine) -> SyncCoordinator:
    aw_manager = MagicMock()
    aw_manager.health_snapshot.return_value = {}
    tray = MagicMock()
    tray.model = MagicMock()
    tray.model.clock_skew_seconds = None
    return SyncCoordinator(
        config=MagicMock(), aw=MagicMock(), bf=MagicMock(),
        queue=OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db"),
        sync_engine=sync_engine, tray=tray, aw_manager=aw_manager,
    )


def test_wrong_clock_shows_a_notification_and_a_tray_row_then_clears():
    coord = _coordinator(MagicMock())
    with patch("src.main.send_notification") as notify:
        coord.on_clock_skew(-EIGHT_DAYS.total_seconds())
        coord.on_clock_skew(-EIGHT_DAYS.total_seconds())  # throttled
    assert notify.call_count == 1
    title, body = notify.call_args.args
    assert "clock" in title.lower()
    assert "8 days ahead" in body
    assert coord.tray.model.clock_skew_seconds == -691200

    with patch("src.main.send_notification") as notify:
        coord.on_clock_skew(2.0)  # fixed
    notify.assert_not_called()
    assert coord.tray.model.clock_skew_seconds is None


def test_tray_menu_shows_the_clock_row_only_while_wrong():
    from src.ui.tray import TrayIcon, clock_skew_menu_label

    assert clock_skew_menu_label(-691200) == (
        "⚠️  Computer clock is 8 days ahead — fix date & time"
    )
    tray = TrayIcon.__new__(TrayIcon)
    from src.ui.tray import TrayModel
    tray.model = TrayModel()

    def labels():
        # pystray binds a display backend at import time and has none on a
        # headless Linux runner (Item is None there), so record what the REAL
        # menu build hands to Item instead of reading pystray's objects.
        seen = []

        def record(label, *a, **kw):
            seen.append(str(label))
            return MagicMock()

        with patch("src.ui.tray.pystray"), patch("src.ui.tray.Item", side_effect=record):
            tray._create_menu()
        return seen

    with patch.object(TrayIcon, "_get_status_text", return_value="ok"):
        assert not any("Computer clock" in t for t in labels())
        tray.model.clock_skew_seconds = -691200
        assert any("8 days ahead" in t for t in labels())


# -- 2. admins see it on the heartbeat ---------------------------------------


def _heartbeat_payload(health: dict) -> dict:
    c = BetterFlowClient.__new__(BetterFlowClient)
    c._request = Mock(return_value={})
    c._detect_timezone = Mock(return_value="Europe/Bucharest")
    c.heartbeat(agent_version="1.5.155", health=health)
    return c._request.call_args.kwargs["data"]


def test_measured_clock_skew_reaches_the_heartbeat_wire():
    """Producer (the coordinator's telemetry, reading the real engine) AND the
    egress allowlist: a value the allowlist drops never reaches admins."""
    engine = _engine(Path(tempfile.mkdtemp()))
    _heartbeat(engine, -EIGHT_DAYS, times=1)
    telemetry = _coordinator(engine)._build_health_telemetry()
    data = _heartbeat_payload(telemetry)
    assert "clock_skew_seconds" in data, sorted(data)
    assert abs(data["clock_skew_seconds"] + 691200) < 60


def test_clock_skew_is_omitted_until_measured():
    engine = _engine(Path(tempfile.mkdtemp()))
    telemetry = _coordinator(engine)._build_health_telemetry()
    assert "clock_skew_seconds" not in telemetry


# -- 3. events land on the right day -----------------------------------------


def test_clock_ahead_events_are_sent_at_true_time():
    engine = _engine(Path(tempfile.mkdtemp()))
    _heartbeat(engine, -EIGHT_DAYS)
    recorded = datetime.now(timezone.utc)

    engine._send_events([_event("ahead-1", recorded)], SyncStats())

    sent = _sent(engine)
    assert "ahead-1" in sent, "a correctable event must be delivered, not held"
    assert _close(sent["ahead-1"], recorded - EIGHT_DAYS), (
        f"sent at {sent['ahead-1']}, recorded {recorded} on a clock 8 days ahead"
    )


def test_clock_behind_events_are_sent_at_true_time():
    engine = _engine(Path(tempfile.mkdtemp()))
    two_days = timedelta(days=2)
    _heartbeat(engine, two_days)  # server is 2 days AHEAD of this computer
    recorded = datetime.now(timezone.utc)

    engine._send_events([_event("behind-1", recorded)], SyncStats())

    sent = _sent(engine)
    assert "behind-1" in sent
    assert _close(sent["behind-1"], recorded + two_days), sent


def test_right_clock_changes_nothing():
    engine = _engine(Path(tempfile.mkdtemp()))
    _heartbeat(engine, timedelta(seconds=3))
    recorded = datetime.now(timezone.utc)
    engine._send_events([_event("ok-1", recorded)], SyncStats())
    assert _sent(engine)["ok-1"] == recorded


def test_unconfirmed_offset_defers_and_then_corrects_from_the_queue():
    """One measurement is not enough to rewrite a timestamp: the event waits
    in the queue and is corrected after the confirming heartbeat."""
    engine = _engine(Path(tempfile.mkdtemp()))
    _heartbeat(engine, -EIGHT_DAYS, times=1)
    recorded = datetime.now(timezone.utc)
    engine._send_events([_event("wait-1", recorded)], SyncStats())
    assert "wait-1" not in _sent(engine)
    assert engine.queue.size() == 1

    _heartbeat(engine, -EIGHT_DAYS, times=1)
    _drain(engine)
    sent = _sent(engine)
    assert _close(sent["wait-1"], recorded - EIGHT_DAYS), sent
    assert engine.queue.size() == 0


def test_event_whose_time_cannot_be_established_is_held_never_sent():
    """Recorded before this process could check the clock, on a device whose
    clock is measured wrong: true time unknown. Held in the dead-letter table,
    terminal, with a reason; never sent."""
    engine = _engine(Path(tempfile.mkdtemp()))
    before_check = datetime.now(timezone.utc) - timedelta(hours=1)
    _heartbeat(engine, -EIGHT_DAYS)
    engine.queue.enqueue([_event("pre-1", before_check)])

    _drain(engine)

    assert "pre-1" not in _sent(engine)
    rows = engine.queue.get_dead_letter_events()
    assert len(rows) == 1 and engine.queue.size() == 0
    assert "clock" in (rows[0]["last_error"] or "")
    with engine.queue._cursor() as cur:
        cur.execute("SELECT terminal FROM dead_letter_events")
        assert cur.fetchone()[0] == 1


def test_clock_corrected_while_running():
    """Clock 8 days ahead, then set right while the agent runs.

    - the ActivityWatch checkpoint, left 8 days in the future of the fixed
      clock, is moved back so new activity is read at all;
    - an event queued under the wrong clock is delivered at its TRUE time;
    - an event recorded after the fix is delivered as recorded.
    """
    real_now = datetime.now(timezone.utc)
    with time_machine.travel(real_now + EIGHT_DAYS - timedelta(seconds=100), tick=True) as traveller:
        engine = _engine(Path(tempfile.mkdtemp()))
        engine.aw.is_running.return_value = False
        engine.bf.is_reachable.return_value = False
        engine.sync()  # the agent is running ...
        # ... for 100s (under the clock-change threshold, so not a "change")
        traveller.move_to(real_now + EIGHT_DAYS)
        _heartbeat(engine, -EIGHT_DAYS)
        # A finished event: recorded a minute ago, ended now.
        wrong_clock_time = datetime.now(timezone.utc) - timedelta(seconds=60)
        engine.queue.set_checkpoint(BUCKET, wrong_clock_time + timedelta(seconds=60))
        engine.queue.enqueue([_event("under-wrong-clock", wrong_clock_time)])

        traveller.move_to(real_now + timedelta(seconds=5))  # person fixes the clock
        engine.sync()
        cp = engine.queue.get_checkpoint(BUCKET)
        assert cp <= datetime.now(timezone.utc) + timedelta(seconds=60), (
            f"checkpoint {cp} left in the future: nothing new would be read for 8 days"
        )

        _heartbeat(engine, timedelta(0))
        _drain(engine)
        after_fix = datetime.now(timezone.utc)
        engine._send_events([_event("after-fix", after_fix)], SyncStats())

    sent = _sent(engine)
    assert _close(sent["under-wrong-clock"], wrong_clock_time - EIGHT_DAYS), sent
    assert sent["after-fix"] == after_fix


# -- 4. the dead-letter replay never delivers onto the wrong day --------------


def test_dead_lettered_too_new_event_is_never_replayed_onto_its_wrong_day():
    """Device 20's 72 rows: refused as ``too_new``, dated 25 December. Once the
    real date reaches 25 December they look storable and fresh — and the
    replay used to send them, crediting the hour to that day. Here the agent
    has no measurement at all (clock since fixed, new process): only the
    stored rejection says the time is wrong, and that must be enough."""
    engine = _engine(Path(tempfile.mkdtemp()))
    dated = datetime.now(timezone.utc) - timedelta(minutes=30)  # "25 Dec, today"
    engine.queue.enqueue([_event("dev20", dated)])
    ids = [q.id for q in engine.queue.dequeue(batch_size=10)]
    for _ in range(5):
        engine.queue.increment_retry(ids, "1 event(s) rejected: too_new")
    engine.queue.remove_failed(
        max_retries=5, now=datetime.now(timezone.utc) - timedelta(hours=2)
    )
    assert engine.queue.dead_letter_count() == 1

    engine._observe_clock()  # what sync() does first
    _drain(engine)
    assert "dev20" not in _sent(engine), "replayed onto the day its wrong timestamp names"
    _heartbeat(engine, timedelta(0))  # this clock is right now
    engine._observe_clock()
    _drain(engine)
    _drain(engine)

    assert "dev20" not in _sent(engine), "replayed onto the day its wrong timestamp names"
    rows = engine.queue.get_dead_letter_events()
    assert len(rows) == 1
    assert "held, never replayed" in (rows[0]["last_error"] or "")
    with engine.queue._cursor() as cur:
        cur.execute("SELECT terminal FROM dead_letter_events")
        assert cur.fetchone()[0] == 1


def test_future_dated_queued_event_is_held_once_clock_is_known_right():
    engine = _engine(Path(tempfile.mkdtemp()))
    _heartbeat(engine, timedelta(0))
    engine.queue.enqueue([_event("future", datetime.now(timezone.utc) + timedelta(days=7))])
    _drain(engine)
    assert "future" not in _sent(engine)
    assert engine.queue.dead_letter_count() == 1


def test_restart_keeps_correcting_what_the_previous_run_recorded():
    """The clock ledger is persisted: an event recorded and queued by the
    previous process, under a clock measured 8 days ahead, is corrected by the
    next one as soon as it re-measures the same offset — not held, not sent
    as recorded."""
    tmp = Path(tempfile.mkdtemp())
    first = _engine(tmp)
    _heartbeat(first, -EIGHT_DAYS)
    recorded = datetime.now(timezone.utc)
    first.queue.enqueue([_event("before-restart", recorded, duration=0)])
    first.queue.close()

    second = _engine(tmp)
    _heartbeat(second, -EIGHT_DAYS, times=1)
    _drain(second)

    sent = _sent(second)
    assert "before-restart" in sent, "held although the offset was known"
    assert _close(sent["before-restart"], recorded - EIGHT_DAYS), sent


def test_clock_step_first_seen_by_the_heartbeat_still_moves_checkpoints():
    """The heartbeat runs on its own thread and can be the first to notice the
    clock was set back; the sync cycle must still move the checkpoints."""
    real_now = datetime.now(timezone.utc)
    with time_machine.travel(real_now + EIGHT_DAYS, tick=True) as traveller:
        engine = _engine(Path(tempfile.mkdtemp()))
        engine._observe_clock()
        engine.queue.set_checkpoint(BUCKET, datetime.now(timezone.utc))
        traveller.move_to(real_now)
        _heartbeat(engine, timedelta(0), times=1)  # sees the step first
        engine._observe_clock()
        cp = engine.queue.get_checkpoint(BUCKET)
    assert cp <= real_now + timedelta(seconds=60), cp


def test_restart_after_clock_fixed_moves_future_checkpoints_by_the_measured_offset():
    """Clock 8 days ahead, agent quit, clock fixed, agent started again: this
    process never saw a step, yet the checkpoints are 8 days in its future.
    They move to the TRUE time they stood for (from the persisted offset), so
    activity recorded since is read rather than skipped."""
    tmp = Path(tempfile.mkdtemp())
    real_now = datetime.now(timezone.utc)
    with time_machine.travel(real_now - timedelta(hours=1) + EIGHT_DAYS, tick=True) as traveller:
        first = _engine(tmp)
        first._observe_clock()
        _heartbeat(first, -EIGHT_DAYS)
        wrong = datetime.now(timezone.utc)
        first.queue.set_checkpoint(BUCKET, wrong)
        first._observe_clock()
        first.queue.close()

        traveller.move_to(real_now)  # fixed while the agent was not running
        second = _engine(tmp)
        second._observe_clock()
        cp = second.queue.get_checkpoint(BUCKET)
    assert _close(cp, wrong - EIGHT_DAYS, seconds=60), (cp, wrong - EIGHT_DAYS)


def test_backlog_after_restart_waits_for_the_first_clock_check_instead_of_being_held():
    """Device with a wrong clock recently measured, agent off for a while: the
    backlog recorded while it was off is covered by no segment until this
    run's first measurement bridges the gap. It must wait for that, not be
    held before the heartbeat had a chance to run."""
    tmp = Path(tempfile.mkdtemp())
    first = _engine(tmp)
    first._observe_clock()
    _heartbeat(first, -EIGHT_DAYS)
    first.queue.close()

    with time_machine.travel(datetime.now(timezone.utc) + timedelta(hours=2), tick=True):
        second = _engine(tmp)
        second._observe_clock()
        while_off = datetime.now(timezone.utc) - timedelta(hours=1)
        second.queue.enqueue([_event("while-off", while_off, duration=0)])
        _drain(second)  # before any heartbeat in this run
        assert second.queue.dead_letter_count() == 0, "held before the clock was checked"
        assert "while-off" not in _sent(second)

        _heartbeat(second, -EIGHT_DAYS)  # same offset: the gap is bridged
        _drain(second)
    sent = _sent(second)
    assert _close(sent["while-off"], while_off - EIGHT_DAYS), sent


def _dead_letter_one(queue: OfflineQueue, ev: dict, last_error: str) -> None:
    queue.enqueue([ev])
    ids = [q.id for q in queue.dequeue(batch_size=10)]
    for _ in range(5):
        queue.increment_retry(ids, last_error)
    queue.remove_failed(max_retries=5, now=datetime.now(timezone.utc) - timedelta(hours=2))


def _terminal(queue: OfflineQueue) -> list:
    with queue._cursor() as cur:
        cur.execute("SELECT terminal, last_error FROM dead_letter_events")
        return cur.fetchall()


def test_replay_guard_verdicts_at_the_queue():
    """The queue acts on the guard's verdict: HOLD marks the row terminal with
    the reason (kept, never deleted); DEFER and an unknown verdict leave it
    alone (fail closed); PASS replays it."""
    from src.sync.clock_skew import ClockDecision, Verdict

    def run(decision):
        q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db")
        _dead_letter_one(q, _event("x", datetime.now(timezone.utc) - timedelta(hours=1)), "boom")
        stats = q.requeue_storable_dead_letter(
            min_dead_age_seconds=0, clock_guard=lambda ev, err: decision,
        )
        return q, stats

    q, stats = run(ClockDecision(Verdict.HOLD, reason="the reason"))
    assert q.size() == 0 and stats["marked_terminal"] == 1
    (terminal, err), = _terminal(q)
    assert terminal == 1 and "the reason" in err and "previously: boom" in err

    q, _ = run(ClockDecision(Verdict.DEFER, reason="later"))
    assert q.size() == 0 and _terminal(q)[0][0] == 0

    class Odd:
        verdict = object()
        reason = ""
    q, _ = run(Odd())
    assert q.size() == 0 and _terminal(q)[0][0] == 0, "unknown verdict replayed"

    q, stats = run(ClockDecision(Verdict.PASS))
    assert q.size() == 1 and stats["requeued"] == 1


def test_hold_queued_moves_each_row_once_with_its_reason():
    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db")
    q.enqueue([_event("a", datetime.now(timezone.utc)), _event("b", datetime.now(timezone.utc))])
    rows = q.dequeue(batch_size=10)
    a = next(r for r in rows if r.event_data["id"] == "a")
    q.hold_queued({a.id: "x" * 2000})
    q.hold_queued({a.id: "again"})  # already moved: no second copy
    assert q.size() == 1
    (terminal, err), = _terminal(q)
    assert terminal == 1 and err.startswith("held, never replayed (clock): x")
    assert len(err) <= 500


def test_ledger_persists_without_holding_its_lock():
    """The store is a SQLite write; the dead-letter replay holds a write
    transaction while asking the ledger. Writing under the ledger's lock
    would make each wait on the other."""
    from src.sync.clock_skew import ClockLedger

    seen = []
    ledger = None

    def store(payload):
        seen.append(ledger._lock.locked())

    ledger = ClockLedger(store=store)
    ledger.observe()
    ledger.record_measurement(datetime.now(timezone.utc).timestamp())
    assert seen and not any(seen), seen


def test_last_cycle_before_quitting_is_corrected_after_the_clock_is_fixed():
    """The ledger saves a segment's end at the last cycle; the agent keeps
    recording until it quits. A queued event from that tail, recorded under
    the confirmed wrong offset, is corrected after a restart on a fixed clock,
    not held."""
    tmp = Path(tempfile.mkdtemp())
    real_now = datetime.now(timezone.utc)
    with time_machine.travel(real_now - timedelta(hours=1) + EIGHT_DAYS, tick=True) as traveller:
        first = _engine(tmp)
        first._observe_clock()
        _heartbeat(first, -EIGHT_DAYS)  # last ledger write of this run
        traveller.shift(timedelta(seconds=90))
        tail = datetime.now(timezone.utc)
        first.queue.enqueue([_event("tail", tail, duration=30)])
        first.queue.close()

        traveller.move_to(real_now)
        second = _engine(tmp)
        second._observe_clock()
        _heartbeat(second, timedelta(0))
        _drain(second)
    sent = _sent(second)
    assert "tail" in sent, second.queue.get_dead_letter_events()
    assert _close(sent["tail"], tail - EIGHT_DAYS), sent


def test_a_mixed_batch_names_the_events_held_back_for_the_clock():
    """A batch with one event the agent keeps off the wire (its period not
    confirmed) and one it sends: the held-back one is named as such, so no
    caller counts it as a server rejection."""
    engine = _engine(Path(tempfile.mkdtemp()))
    engine._observe_clock()
    _heartbeat(engine, timedelta(0))
    now = datetime.now(timezone.utc)
    ok = _event("ok", now - timedelta(minutes=1))
    wait = _event("wait", now - timedelta(minutes=2))
    from src.sync.clock_skew import ClockDecision, Verdict
    decided = {id(ok): ClockDecision(Verdict.PASS), id(wait): ClockDecision(Verdict.DEFER)}
    result = engine._egress_send([ok, wait], decided=decided)
    assert result.accepted_ids == ["ok"] and result.events_queued == 1
    assert [e["id"] for e in engine.bf.send_events.call_args.args[0]] == ["ok"]



def test_replayed_too_new_row_keeps_its_rejection_marker():
    """A too_new row replayed because its offset is known carries the marker
    back into the queue, so a later check still knows its time was wrong."""
    from src.sync.clock_skew import ClockDecision, Verdict
    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db")
    _dead_letter_one(q, _event("x", datetime.now(timezone.utc) - timedelta(hours=1)),
                     "1 event(s) rejected: too_new x1")
    q.requeue_storable_dead_letter(
        min_dead_age_seconds=0,
        clock_guard=lambda ev, err: ClockDecision(Verdict.CORRECT, offset=-60.0),
    )
    (row,) = q.dequeue(batch_size=10)
    assert "too_new" in (row.last_error or "")


def test_skew_evidence_survives_segment_trimming():
    """A confirmed wrong clock, then many sleeps with no heartbeat between
    them (each wake opens an unmeasured segment). The skewed segment must not
    be trimmed away with its evidence: events it covered stay correctable,
    and anything unattributable is held, never sent as recorded."""
    from src.sync import clock_skew
    from src.sync.clock_skew import ClockLedger, Verdict

    wall = [1_800_000_000.0]
    mono = [1000.0]
    stored = {}
    ledger = ClockLedger(store=lambda p: stored.update(p=p),
                         wall=lambda: wall[0], mono=lambda: mono[0])
    ledger.observe()
    two_days = 2 * 86400.0
    ledger.record_measurement(wall[0] + two_days)
    ledger.record_measurement(wall[0] + two_days)
    recorded = wall[0]
    for _ in range(clock_skew.MAX_SEGMENTS + 4):
        wall[0] += 3600  # an hour asleep: wall moves, monotonic does not
        ledger.observe()
        mono[0] += 1
    ev = _event("x", datetime.fromtimestamp(recorded, tz=timezone.utc), duration=0)
    d = ledger.decide(ev)
    assert d.verdict is not Verdict.PASS, d

    reloaded = ClockLedger(persisted=stored["p"], wall=lambda: wall[0], mono=lambda: mono[0])
    reloaded.observe()
    assert reloaded.decide(ev).verdict is not Verdict.PASS


def test_clock_set_back_on_a_healthy_machine_defers_instead_of_holding():
    """Clock right (stable, offset ~0), then set back a day. Before the new
    setting is measured, queued events look "in the future" of the clock:
    they must wait for the measurement, not be held for good."""
    from src.sync.clock_skew import ClockLedger, Verdict

    wall = [1_800_000_000.0]
    mono = [1000.0]
    ledger = ClockLedger(wall=lambda: wall[0], mono=lambda: mono[0])
    ledger.observe()
    ledger.record_measurement(wall[0])
    ledger.record_measurement(wall[0])
    ev = _event("x", datetime.fromtimestamp(wall[0], tz=timezone.utc), duration=0)
    wall[0] -= 86400
    mono[0] += 5
    ledger.observe()
    assert ledger.decide(ev).verdict is Verdict.DEFER
    ledger.record_measurement(wall[0] + 86400)
    ledger.record_measurement(wall[0] + 86400)
    assert ledger.decide(ev).verdict is Verdict.PASS


def test_too_new_flag_is_per_row_not_per_event_id():
    """Two queued rows share an event id; only one was refused as too_new.
    The other, recorded on a right clock, must be sent, not held."""
    engine = _engine(Path(tempfile.mkdtemp()))
    engine._observe_clock()
    _heartbeat(engine, timedelta(0))
    t = datetime.now(timezone.utc) - timedelta(minutes=5)
    engine.queue.enqueue([_event("same", t, duration=0)])
    ids = [q.id for q in engine.queue.dequeue(batch_size=10)]
    engine.queue.increment_retry(ids, "1 event(s) rejected: too_new x1")
    engine.queue.enqueue([_event("same", t + timedelta(seconds=1), duration=0)])
    _drain(engine)
    sent_batches = [e for c in engine.bf.send_events.call_args_list for e in c.args[0]]
    assert any(e["timestamp"] == (t + timedelta(seconds=1)).isoformat() for e in sent_batches), (
        engine.queue.get_dead_letter_events()
    )


def test_a_slow_heartbeat_does_not_split_a_confirmed_clock_setting():
    from src.sync.clock_skew import ClockLedger, Verdict

    wall = [1_800_000_000.0]
    mono = [1000.0]
    ledger = ClockLedger(wall=lambda: wall[0], mono=lambda: mono[0])
    ledger.observe()
    ahead = -8 * 86400.0
    ledger.record_measurement(wall[0] + ahead, request_started=wall[0])
    ledger.record_measurement(wall[0] + ahead, request_started=wall[0])
    recorded = wall[0] + 10
    # a 94 s round trip against a hung server: the server stamped its time
    # early, the response arrived 94 s later
    started = wall[0] + 20
    wall[0] += 114
    mono[0] += 114
    ledger.record_measurement(started + ahead, request_started=started)
    ev = _event("x", datetime.fromtimestamp(recorded, tz=timezone.utc), duration=0)
    d = ledger.decide(ev)
    assert d.verdict is Verdict.CORRECT and abs(d.offset - ahead) < 1, d


def test_clock_warning_rewarns_when_the_clock_is_set_wrong_the_other_way():
    coord = _coordinator(MagicMock())
    with patch("src.main.send_notification") as notify, \
            patch("src.main.time.monotonic", side_effect=[1000.0, 1000.0 + 5 * 3600]):
        coord.on_clock_skew(-EIGHT_DAYS.total_seconds())
        coord.on_clock_skew(2 * 86400.0)  # now 2 days behind, 5 h later
    assert notify.call_count == 2


def test_clock_set_back_on_a_healthy_machine_holds_new_events_until_measured():
    """No history of a wrong clock; someone sets it back 3 days. Events
    recorded before the next heartbeat must not go out dated 3 days early
    (the server would accept them onto the wrong day): they are queued, and
    sent corrected once the new setting is measured."""
    real_now = datetime.now(timezone.utc)
    with time_machine.travel(real_now, tick=True) as traveller:
        engine = _engine(Path(tempfile.mkdtemp()))
        engine._observe_clock()
        _heartbeat(engine, timedelta(0))
        traveller.move_to(real_now - timedelta(days=3))
        engine._observe_clock()
        recorded = datetime.now(timezone.utc)
        result = engine._egress_send([_event("set-back", recorded, duration=0)],
                                     queue_excluded=True)
        assert result.success and result.events_queued == 1, result
        assert "set-back" not in _sent(engine)

        _heartbeat(engine, timedelta(days=3))
        _drain(engine)
    sent = _sent(engine)
    assert _close(sent["set-back"], recorded + timedelta(days=3)), sent


def test_live_batch_with_a_held_back_event_reads_as_success_and_queues_it():
    engine = _engine(Path(tempfile.mkdtemp()))
    engine._observe_clock()
    _heartbeat(engine, -EIGHT_DAYS, times=1)  # measured once: not confirmed
    now = datetime.now(timezone.utc)
    stats = SyncStats()
    engine._send_events([_event("live", now, duration=0)], stats)
    assert not any("not accepted" in e or "transient" in e for e in stats.errors), stats.errors
    assert engine.queue.size() == 1


def test_activity_recorded_while_the_agent_was_off_after_the_clock_was_fixed_is_sent():
    """Clock 8 days ahead and measured; the person fixes it; the agent was not
    running while ActivityWatch kept recording with correct times. Those
    events fit only the fixed clock, so they are sent as recorded, not held."""
    tmp = Path(tempfile.mkdtemp())
    real_now = datetime.now(timezone.utc)
    with time_machine.travel(real_now - timedelta(hours=3) + EIGHT_DAYS, tick=True) as traveller:
        first = _engine(tmp)
        first._observe_clock()
        _heartbeat(first, -EIGHT_DAYS)
        first.queue.close()

        traveller.move_to(real_now)
        second = _engine(tmp)
        second._observe_clock()
        while_off = datetime.now(timezone.utc) - timedelta(hours=1)
        second.queue.enqueue([_event("while-off", while_off, duration=0)])
        _heartbeat(second, timedelta(0))
        _drain(second)
    assert _sent(second).get("while-off") == while_off, second.queue.get_dead_letter_events()


def test_waiting_for_a_clock_reading_is_bounded():
    """Heartbeats that never carry server_time: after a few, the agent stops
    waiting and sends as before #336 rather than stalling the queue."""
    from src.sync.clock_skew import UNUSABLE_READINGS_LIMIT

    real_now = datetime.now(timezone.utc)
    with time_machine.travel(real_now, tick=True) as traveller:
        engine = _engine(Path(tempfile.mkdtemp()))
        engine._observe_clock()
        _heartbeat(engine, timedelta(0))
        traveller.move_to(real_now - timedelta(days=1))  # set back: must wait
        engine._observe_clock()
        engine.queue.enqueue([_event("e", datetime.now(timezone.utc), duration=0)])
        _drain(engine)
        assert "e" not in _sent(engine)
        engine.bf.heartbeat = Mock(return_value={"data": {"commands": []}})
        for _ in range(UNUSABLE_READINGS_LIMIT):
            engine._send_heartbeat()
        _drain(engine)
    assert "e" in _sent(engine)


def test_clock_wrong_at_start_up_is_measured_before_anything_is_sent():
    """The clock went 2 days behind while the agent was off, on a device with
    no history of a wrong clock. The first cycle reads the clock (inside the
    cycle, before sending), so events of that cycle are not sent dated 2 days
    early."""
    real_now = datetime.now(timezone.utc)
    with time_machine.travel(real_now - timedelta(days=2), tick=True):
        engine = _engine(Path(tempfile.mkdtemp()))
        engine.bf.heartbeat = Mock(return_value={"data": {
            "server_time": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
            "commands": []}})
        assert engine.clock_check_if_due() is None  # what the app runs before sync()
        assert engine.bf.heartbeat.called, "no clock reading before the cycle's sends"
        engine._observe_clock()
        recorded = datetime.now(timezone.utc)
        engine._send_events([_event("first-cycle", recorded, duration=0)], SyncStats())
        # The reading is confirmed by the next heartbeat; then the queued
        # event goes out at its true time, 2 days later than recorded.
        engine.clock_check_if_due()
        _heartbeat(engine, timedelta(days=2))
        _drain(engine)
    sent = _sent(engine)
    assert "first-cycle" in sent, engine.queue.get_dead_letter_events()
    assert _close(sent["first-cycle"], recorded + timedelta(days=2)), sent


def test_a_batch_held_only_for_the_clock_does_not_clear_the_send_backoff():
    engine = _engine(Path(tempfile.mkdtemp()))
    engine._observe_clock()
    _heartbeat(engine, -EIGHT_DAYS, times=1)  # one reading: not confirmed
    until = datetime.now(timezone.utc) + timedelta(minutes=10)
    engine._queue_backoff_until = until
    stats = SyncStats()
    engine._send_events([_event("held", datetime.now(timezone.utc), duration=0)], stats)
    assert engine._queue_backoff_until == until
    assert stats.events_queued == 1


def test_a_setting_trusted_on_one_reading_stays_trusted_after_a_restart():
    from src.sync.clock_skew import UNUSABLE_READINGS_LIMIT, ClockLedger, Verdict

    wall = [1_800_000_000.0]
    mono = [1000.0]
    stored = {}
    ledger = ClockLedger(store=lambda p: stored.update(p=p),
                         wall=lambda: wall[0], mono=lambda: mono[0])
    ledger.observe()
    ledger.record_measurement(wall[0] - 8 * 86400.0)
    for _ in range(UNUSABLE_READINGS_LIMIT):
        ledger.note_unusable_reading()
    ev = _event("x", datetime.fromtimestamp(wall[0], tz=timezone.utc), duration=0)
    assert ledger.decide(ev).verdict is Verdict.CORRECT

    # The person fixes the clock and the agent restarts: the clock now reads
    # true time, 8 days behind what the previous run's clock read.
    wall[0] += 600
    fixed = lambda: wall[0] - 8 * 86400.0  # noqa: E731
    later = ClockLedger(persisted=stored["p"], wall=fixed, mono=lambda: mono[0])
    later.observe()
    later.record_measurement(fixed())  # offset 0 now
    later.record_measurement(fixed())
    d = later.decide(ev)
    assert d.verdict is Verdict.CORRECT, d


def test_the_clock_check_runs_once_per_clock_setting_outside_the_cycle():
    """One extra heartbeat per clock setting, never one per cycle; and none
    from inside sync(), which holds the sync lock."""
    engine = _engine(Path(tempfile.mkdtemp()))
    engine.bf.heartbeat = Mock(return_value={"data": {
        "server_time": datetime.now(timezone.utc).isoformat(), "commands": []}})
    engine.clock_check_if_due()
    engine.clock_check_if_due()
    assert engine.bf.heartbeat.call_count == 1

    other = _engine(Path(tempfile.mkdtemp()))
    other.bf.heartbeat = Mock(return_value={"data": {"commands": []}})
    other.aw.is_running.return_value = False
    other.bf.is_reachable.return_value = False
    other.sync()
    assert not other.bf.heartbeat.called


def test_app_runs_the_clock_check_before_taking_the_sync_lock():
    from src.main import SyncCoordinator

    order = []
    coord = SyncCoordinator.__new__(SyncCoordinator)
    coord.sync_engine = Mock()
    coord.sync_engine.clock_check_if_due.side_effect = lambda: order.append("clock")
    coord._acquire_sync_slot = lambda: order.append("lock")  # returns None: skip
    coord._do_sync()
    assert order == ["clock", "lock"]


def test_the_app_clock_check_does_not_steal_the_clock_step_from_the_checkpoint_rebase():
    """The app's clock check runs first in every cycle; the step it notices
    must still reach _observe_clock, which moves checkpoints back BY it."""
    real_now = datetime.now(timezone.utc)
    with time_machine.travel(real_now + timedelta(hours=5), tick=True) as traveller:
        engine = _engine(Path(tempfile.mkdtemp()))
        engine.bf.heartbeat = Mock(return_value={"data": {"commands": []}})
        engine._observe_clock()
        cp_before = datetime.now(timezone.utc)
        engine.queue.set_checkpoint(BUCKET, cp_before)
        traveller.move_to(real_now)
        engine.clock_check_if_due()
        engine._observe_clock()
        cp = engine.queue.get_checkpoint(BUCKET)
    assert _close(cp, cp_before - timedelta(hours=5), seconds=60), cp


def test_a_span_across_a_reading_split_is_still_corrected():
    from src.sync.clock_skew import ClockLedger, Verdict

    wall = [1_800_000_000.0]
    mono = [1000.0]
    ledger = ClockLedger(wall=lambda: wall[0], mono=lambda: mono[0])
    ledger.observe()
    ahead = -8 * 86400.0
    ledger.record_measurement(wall[0] + ahead)
    ledger.record_measurement(wall[0] + ahead)
    started = wall[0] + 10
    wall[0] += 600
    mono[0] += 600
    ledger.record_measurement(wall[0] + ahead + 90)  # drifted 90 s: split
    ledger.record_measurement(wall[0] + ahead + 90)  # new reading confirmed
    ev = _event("long", datetime.fromtimestamp(started, tz=timezone.utc), duration=900)
    d = ledger.decide(ev)
    assert d.verdict is Verdict.CORRECT and abs(d.offset - ahead) < 1, d


def test_a_held_back_event_never_reaches_the_wire_even_when_the_send_fails():
    from src.sync.clock_skew import ClockDecision, Verdict

    engine = _engine(Path(tempfile.mkdtemp()))
    now = datetime.now(timezone.utc)
    ok, wait = _event("ok", now), _event("wait", now)
    engine.bf.send_events = Mock(return_value=SyncResult(
        success=False, accepted_ids=[], errors=[{"event": "ok", "reason": "bad"}]))
    engine._egress_send([ok, wait], decided={
        id(ok): ClockDecision(Verdict.PASS), id(wait): ClockDecision(Verdict.DEFER)})
    assert [e["id"] for e in engine.bf.send_events.call_args.args[0]] == ["ok"]


def test_a_clipped_copy_keeps_the_callers_clock_verdict():
    from src.sync.clock_skew import ClockDecision, Verdict

    engine = _engine(Path(tempfile.mkdtemp()))
    now = datetime.now(timezone.utc)
    ev = _event("x", now - timedelta(minutes=10), duration=600)
    engine._egress_snapshot = lambda: Mock(owner_since=now - timedelta(minutes=5), generation=1)
    result = engine._egress_send([ev], decided={id(ev): ClockDecision(Verdict.DEFER)})
    assert not engine.bf.send_events.called
    assert result.success is False and result.transient is True


def test_events_starting_just_after_a_reading_split_are_not_held():
    from src.sync.clock_skew import ClockLedger, Verdict

    wall = [1_800_000_000.0]
    mono = [1000.0]
    ledger = ClockLedger(wall=lambda: wall[0], mono=lambda: mono[0])
    ledger.observe()
    ahead = -8 * 86400.0
    ledger.record_measurement(wall[0] + ahead)
    ledger.record_measurement(wall[0] + ahead)
    wall[0] += 600
    mono[0] += 600
    split_at = wall[0]
    ledger.record_measurement(wall[0] + ahead + 90)
    ledger.record_measurement(wall[0] + ahead + 90)
    ev = _event("after", datetime.fromtimestamp(split_at + 60, tz=timezone.utc), duration=0)
    d = ledger.decide(ev)
    assert d.verdict is Verdict.CORRECT and abs(d.offset - (ahead + 90)) < 1, d


def test_unmeasurable_clock_sends_new_events_as_before_even_with_past_evidence():
    from src.sync.clock_skew import UNUSABLE_READINGS_LIMIT, ClockLedger, Verdict

    wall = [1_800_000_000.0]
    mono = [1000.0]
    ledger = ClockLedger(wall=lambda: wall[0], mono=lambda: mono[0])
    ledger.observe()
    ledger.record_measurement(wall[0] - 8 * 86400.0)
    ledger.record_measurement(wall[0] - 8 * 86400.0)
    wall[0] -= 8 * 86400.0  # the person fixes the clock
    mono[0] += 5
    ledger.observe()
    for _ in range(UNUSABLE_READINGS_LIMIT):
        ledger.note_unusable_reading()
    ev = _event("new", datetime.fromtimestamp(wall[0], tz=timezone.utc), duration=0)
    assert ledger.decide(ev).verdict is Verdict.PASS
    assert ledger.decide(ev, prior_too_new=True).verdict is Verdict.HOLD


def test_a_small_clock_set_back_still_moves_checkpoints_by_the_step():
    real_now = datetime.now(timezone.utc)
    with time_machine.travel(real_now + timedelta(seconds=250), tick=True) as traveller:
        engine = _engine(Path(tempfile.mkdtemp()))
        engine._observe_clock()
        cp_before = datetime.now(timezone.utc)
        engine.queue.set_checkpoint(BUCKET, cp_before)
        traveller.move_to(real_now)
        engine._observe_clock()
        cp = engine.queue.get_checkpoint(BUCKET)
    assert _close(cp, cp_before - timedelta(seconds=250), seconds=5), cp


def test_failing_heartbeats_neither_trust_the_clock_nor_wait_forever():
    from src.sync.bf_client import BetterFlowClientError
    from src.sync.clock_skew import EVENT_RETENTION_DAYS, UNUSABLE_READINGS_LIMIT, Verdict

    real_now = datetime.now(timezone.utc)
    with time_machine.travel(real_now, tick=True) as traveller:
        engine = _engine(Path(tempfile.mkdtemp()))
        engine._observe_clock()
        _heartbeat(engine, timedelta(0))
        traveller.move_to(real_now - timedelta(days=1))
        engine._observe_clock()
        recorded = datetime.now(timezone.utc)
        engine.queue.enqueue([_event("e", recorded, duration=0)])
        engine.bf.heartbeat = Mock(side_effect=BetterFlowClientError("503"))
        for _ in range(UNUSABLE_READINGS_LIMIT + 2):
            engine._send_heartbeat()
        _drain(engine)
        # Failed heartbeats say nothing about the clock: still waiting.
        assert "e" not in _sent(engine)
        assert engine._clock.decide(_event("e", recorded, duration=0)).verdict is Verdict.DEFER
        # The bound: once past retention the queue MOVES it, counted.
        summary = engine.queue.evict_unstorable(
            now=recorded + timedelta(days=EVENT_RETENTION_DAYS, minutes=1))
    assert summary["count"] == 1
    assert engine.queue.dead_letter_count() >= 1


def test_a_too_new_marker_survives_a_later_different_failure():
    from src.sync.clock_skew import was_rejected_too_new

    engine = _engine(Path(tempfile.mkdtemp()))
    engine.queue.enqueue([_event("e", datetime.now(timezone.utc))])
    row = engine.queue.dequeue(10)[0]
    engine.queue.increment_retry([row.id], "too_new")
    engine.queue.increment_retry([row.id], "duplicate_key")
    row = engine.queue.dequeue(10)[0]
    assert was_rejected_too_new(row.last_error), row.last_error
    assert "duplicate_key" in row.last_error


def test_only_the_row_refused_as_too_new_carries_too_new():
    from src.sync.clock_skew import was_rejected_too_new

    engine = _engine(Path(tempfile.mkdtemp()))
    now = datetime.now(timezone.utc)
    engine.queue.enqueue([_event("a", now), _event("b", now - timedelta(minutes=1))])
    engine.bf.send_events = Mock(return_value=SyncResult(
        success=False, accepted_ids=[], errors=[
            {"event": "a", "reason": "too_new"},
            {"event": "b", "reason": "bad_bucket"},
        ]))
    _drain(engine)
    rows = {q.event_data["id"]: q.last_error for q in engine.queue.dequeue(10)}
    assert was_rejected_too_new(rows["a"]), rows
    assert not was_rejected_too_new(rows["b"]), rows


def test_work_after_the_heartbeat_answer_does_not_count_as_round_trip():
    from src.sync.clock_skew import ClockLedger, MAX_READING_ROUND_TRIP_SECONDS

    wall = [1_800_000_000.0]
    ledger = ClockLedger(wall=lambda: wall[0], mono=lambda: wall[0] - 1_799_000_000.0)
    ledger.observe()
    sent = wall[0]
    answered = sent + 2
    # Server commands and version checks ran after the answer, longer than
    # any round trip the clock check accepts.
    wall[0] = answered + MAX_READING_ROUND_TRIP_SECONDS + 60
    offset = ledger.record_measurement(
        sent + 1 + 3600, request_started=sent, response_received=answered)
    assert abs(offset - 3600) < 1, offset
    assert ledger._open.unusable == 0 and ledger._open.confirmations == 1


def test_a_clock_jumping_days_ahead_never_ages_good_events_into_a_hold():
    from src.sync.clock_skew import ClockLedger, Verdict

    wall = [1_800_000_000.0]
    mono = [1000.0]
    ledger = ClockLedger(wall=lambda: wall[0], mono=lambda: mono[0])
    ledger.observe()
    ledger.record_measurement(wall[0])
    ledger.record_measurement(wall[0])
    ev = _event("x", datetime.fromtimestamp(wall[0] - 60, tz=timezone.utc), duration=0)
    wall[0] += 8 * 86400  # device 20: set 8 days ahead, not measured yet
    mono[0] += 5
    ledger.observe()
    decision = ledger.decide(ev)
    assert decision.verdict is not Verdict.HOLD, decision


# -- 6. review round 2: restart-offline hold, and eviction before correction --

_T0 = 1_800_000_000.0


class _Rig:
    """A ClockLedger on a fake wall and monotonic clock. ``off`` is the
    server's time minus the computer's (negative = computer ahead)."""

    def __init__(self, persisted=None):
        self.wall = [_T0]
        self.mono = [1000.0]
        self.cont = [5000.0]   # the sleep-INCLUSIVE monotonic clock
        self.has_cont = True
        self.off = 0.0
        self.saved: dict = {}
        self.new_ledger(persisted)

    def new_ledger(self, persisted=None):
        from src.sync.clock_skew import ClockLedger

        self.ledger = ClockLedger(
            persisted=persisted,
            store=lambda p: self.saved.__setitem__("p", p),
            wall=lambda: self.wall[0], mono=lambda: self.mono[0],
            sleep_inclusive=(lambda: self.cont[0]) if self.has_cont else None,
        )

    def tick(self, seconds, sleep=False):
        # A sleep advances wall and the sleep-inclusive clock, not mono. A
        # clock being SET moves the wall alone (``wall[0] += n`` directly).
        self.wall[0] += seconds
        self.cont[0] += seconds
        self.mono[0] += 0 if sleep else seconds

    def read(self):
        w = self.wall[0]
        self.ledger.record_measurement(
            w + self.off, request_started=w - 0.1, response_received=w)

    def ev(self, eid, at, duration=5.0):
        return _event(eid, datetime.fromtimestamp(at, tz=timezone.utc), duration)


def _skew_episode_then_restart_offline(skewed_just_before: bool) -> tuple:
    """Clock 1h ahead, fixed (a skewed segment stays 8 days), two days pass,
    the agent restarts OFFLINE, records an event, the lid closes, and it comes
    back online with two readings. Returns (rig, event recorded offline).
    ``skewed_just_before``: no healthy segment between the episode and the
    restart (the clock is fixed while the agent is off)."""
    r = _Rig()
    r.off = -3600.0
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    if not skewed_just_before:
        r.tick(-3600 + 30); r.ledger.observe(); r.off = 0.0
        r.tick(30); r.read(); r.tick(30); r.read(); r.ledger.observe()
    r.tick(2 * 86400)
    r.mono[0] = 50.0                       # reboot
    r.new_ledger(r.saved["p"])
    r.ledger.observe(); r.tick(600); r.ledger.observe()
    ev = r.ev("offline", r.wall[0] - 100)
    r.off = 0.0
    r.tick(3600, sleep=True); r.ledger.observe()   # lid closed
    r.tick(30); r.read(); r.tick(30); r.read()
    return r, ev


def test_offline_restart_after_a_skew_episode_does_not_hold_good_events():
    """Important 1. The skew was fixed days ago and measured right on both
    sides of the unmeasured run: it is not held as 'never confirmed'."""
    from src.sync.clock_skew import Verdict

    r, ev = _skew_episode_then_restart_offline(skewed_just_before=False)
    decision = r.ledger.decide(ev)
    assert decision.verdict is Verdict.PASS, decision


def test_healthy_restart_with_no_skew_history_still_passes():
    """The reviewer's control: the same sequence without the episode."""
    from src.sync.clock_skew import Verdict

    r = _Rig()
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    r.tick(30); r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    r.ledger.observe(); r.tick(2 * 86400); r.mono[0] = 50.0
    r.new_ledger(r.saved["p"])
    r.ledger.observe(); r.tick(600); r.ledger.observe()
    ev = r.ev("offline", r.wall[0] - 100)
    r.tick(3600, sleep=True); r.ledger.observe()
    r.tick(30); r.read(); r.tick(30); r.read()
    assert r.ledger.decide(ev).verdict is Verdict.PASS


def test_unmeasured_run_straight_after_a_skewed_segment_is_still_held():
    """Real evidence keeps the hold: the nearest measured segment BEFORE the
    unmeasured run was skewed, and nobody knows when it was fixed."""
    from src.sync.clock_skew import Verdict

    r, ev = _skew_episode_then_restart_offline(skewed_just_before=True)
    decision = r.ledger.decide(ev)
    assert decision.verdict is Verdict.HOLD, decision


def test_unmeasured_run_before_a_skewed_segment_is_still_held():
    """Same, the other side: the next measured segment reads skewed."""
    from src.sync.clock_skew import Verdict

    r = _Rig()
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    # an old skew episode keeps the device suspect
    r.off = -3600.0; r.tick(30); r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    r.off = 0.0; r.tick(-3600 + 30); r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    r.ledger.observe(); r.tick(86400); r.mono[0] = 50.0
    r.new_ledger(r.saved["p"])
    r.ledger.observe(); r.tick(600); r.ledger.observe()
    ev = r.ev("offline", r.wall[0] - 100)
    r.off = 7200.0                               # next run's clock is 2h behind
    r.tick(3600, sleep=True); r.ledger.observe()
    r.tick(30); r.read(); r.tick(30); r.read()
    assert r.ledger.decide(ev).verdict is Verdict.HOLD


def test_a_server_too_new_refusal_still_holds_an_unmeasured_run():
    from src.sync.clock_skew import Verdict

    r, ev = _skew_episode_then_restart_offline(skewed_just_before=False)
    decision = r.ledger.decide(ev, prior_too_new=True)
    assert decision.verdict is Verdict.HOLD, decision


def _clock_set_forward_eight_days():
    """Computer 8 days BEHIND, offset +8d stable, one event recorded, then the
    clock is fixed (wall jumps +8d) and the new segment reads offset 0."""
    day8 = 8 * 86400.0
    r = _Rig()
    r.wall[0] = _T0 - day8
    r.off = day8
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    ev = r.ev("late", r.wall[0] - 20, duration=10)
    r.tick(30); r.ledger.observe()
    r.wall[0] += day8; r.mono[0] += 30; r.ledger.observe(); r.off = 0.0
    r.tick(30); r.read(); r.tick(30); r.read()
    return r, ev


def _now(r):
    return datetime.fromtimestamp(r.wall[0], tz=timezone.utc)


def test_a_row_the_ledger_will_correct_is_not_evicted_for_its_recorded_age():
    """Important 2. Recorded 8 days ago by the wrong clock, it is fresh once
    corrected: eviction asks the same ledger decision the send path uses."""
    from src.sync.clock_skew import Verdict

    r, ev = _clock_set_forward_eight_days()
    assert r.ledger.decide(ev).verdict is Verdict.CORRECT
    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
    q.enqueue([ev])
    out = q.evict_unstorable(
        now=_now(r), clock_guard=lambda e, err: r.ledger.decide(e),
    )
    assert out["count"] == 0 and q.size() == 1, out


def test_a_row_the_ledger_cannot_place_is_still_evicted_for_its_age():
    from src.sync.clock_skew import ClockDecision, Verdict

    r, ev = _clock_set_forward_eight_days()
    for decision in (ClockDecision(Verdict.PASS), ClockDecision(Verdict.DEFER, reason="x")):
        q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
        q.enqueue([ev])
        out = q.evict_unstorable(now=_now(r), clock_guard=lambda e, err: decision)
        assert out["count"] == 1 and q.size() == 0, (decision, out)
    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
    q.enqueue([ev])
    assert q.evict_unstorable(now=_now(r))["count"] == 1   # no guard: as before
    # only a CORRECT verdict moves the age, whatever offset the answer carries
    for verdict in (Verdict.HOLD, Verdict.PASS, Verdict.DEFER):
        q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
        q.enqueue([ev])
        out = q.evict_unstorable(
            now=_now(r),
            clock_guard=lambda e, err, v=verdict: ClockDecision(v, offset=8 * 86400.0))
        assert out["count"] == 1, verdict


def test_a_corrected_row_that_is_still_too_old_is_evicted():
    from src.sync.clock_skew import ClockDecision, Verdict

    r, ev = _clock_set_forward_eight_days()
    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
    q.enqueue([ev])
    out = q.evict_unstorable(
        now=_now(r), clock_guard=lambda e, err: ClockDecision(Verdict.CORRECT, offset=60.0))
    assert out["count"] == 1


def test_the_drain_evicts_with_the_clock_decision_of_the_send_path(tmp_path):
    """_process_queue hands the engine's own per-row clock decision to the
    eviction, so a correctable row survives the cycle's eviction step."""
    import inspect
    from src.sync import sync_engine

    seen = {}
    engine = _engine(tmp_path)
    real = engine.queue.evict_unstorable

    def spy(**kw):
        seen.update(kw)
        return real(**kw)

    engine.queue.evict_unstorable = spy
    try:
        _drain(engine)
    finally:
        engine.queue.close()
    assert seen.get("clock_guard") == engine._clock_decision_for_row, seen


def test_dead_letter_replay_judges_age_at_the_corrected_time():
    """The replay's storability check uses the same corrected time, so a row
    already evicted by the old rule comes back and is corrected at send."""
    from src.sync.clock_skew import ClockDecision, Verdict

    r, ev = _clock_set_forward_eight_days()
    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
    _dead_letter_one(q, ev, "boom")
    stats = q.requeue_storable_dead_letter(
        now=_now(r) + timedelta(hours=3), min_dead_age_seconds=0,
        clock_guard=lambda e, err: r.ledger.decide(e),
    )
    assert stats["requeued"] == 1 and q.size() == 1, stats


def test_replay_does_not_mark_a_correctable_row_terminal_on_its_recorded_age():
    """Recorded 20 days ago (past the terminal mark), 10 days old once
    corrected: unstorable for now, but not permanently."""
    from src.sync.clock_skew import ClockDecision, Verdict

    now = datetime.now(timezone.utc)
    ev = _event("old", now - timedelta(days=20))
    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
    _dead_letter_one(q, ev, "boom")
    q.requeue_storable_dead_letter(
        now=now, min_dead_age_seconds=0,
        clock_guard=lambda e, err: ClockDecision(Verdict.CORRECT, offset=10 * 86400.0),
    )
    assert _terminal(q)[0][0] == 0, "marked terminal on the wrong clock's age"


def test_unmeasured_run_ended_by_a_clock_set_back_is_held_despite_healthy_neighbours():
    """A clock that ran ahead while the agent was offline and was pulled back
    by a time sync leaves healthy readings on both sides of the run, but a
    backward jump cannot be a sleep: the hold stays."""
    from src.sync.clock_skew import Verdict

    r = _Rig()
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    r.off = -3600.0; r.tick(30); r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    r.off = 0.0; r.tick(-3600 + 30); r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    r.ledger.observe(); r.tick(86400); r.mono[0] = 50.0
    r.new_ledger(r.saved["p"])
    r.ledger.observe(); r.tick(600); r.ledger.observe()
    ev = r.ev("offline", r.wall[0] - 100)          # recorded 1h ahead of true time
    for _ in range(200):                            # still offline, awake, observing
        r.tick(30); r.ledger.observe()
    r.wall[0] -= 3570; r.ledger.observe()           # time sync sets the clock back (wall only)
    r.tick(30); r.read(); r.tick(30); r.read()
    decision = r.ledger.decide(ev)
    assert decision.verdict is Verdict.HOLD, decision


def test_a_stuck_head_batch_of_correctable_rows_is_not_shed_as_unstorable(tmp_path):
    """_batch_has_storable_activity decides whether a stuck head batch is shed
    toward the drop; a batch the ledger will correct is live activity."""
    r, ev = _clock_set_forward_eight_days()
    engine = _engine(tmp_path)
    engine._clock = r.ledger
    try:
        assert engine._batch_has_storable_activity([ev], now=_now(r)) is True
        assert engine._batch_has_storable_activity(
            [dict(ev, bucket_id="")], now=_now(r)) is False
    finally:
        engine.queue.close()


def test_the_drop_report_does_not_count_a_correctable_row_as_unstorable():
    from src.sync.clock_skew import ClockDecision, Verdict

    now = datetime.now(timezone.utc)
    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
    q.enqueue([_event("old", now - timedelta(days=10))])
    ids = [x.id for x in q.dequeue(batch_size=10)]
    for _ in range(5):
        q.increment_retry(ids, "boom")
    plain = q.failed_event_summary(max_retries=5, now=now)
    guarded = q.failed_event_summary(
        max_retries=5, now=now,
        clock_guard=lambda e, err: ClockDecision(Verdict.CORRECT, offset=9 * 86400.0))
    assert plain["real_loss_count"] == 0 and guarded["real_loss_count"] == 1


def test_an_overlong_corrected_row_is_reported_as_real_loss_not_a_benign_flush():
    """Evicted only for its duration once corrected: that is lost activity,
    not an age flush, so the split reads the corrected time too."""
    from src.sync.clock_skew import ClockDecision, Verdict
    from src.sync.queue import MAX_EVENT_DURATION_SECONDS

    now = datetime.now(timezone.utc)
    ev = _event("long", now - timedelta(days=9), duration=MAX_EVENT_DURATION_SECONDS + 1)
    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
    q.enqueue([ev])
    out = q.evict_unstorable(
        now=now,
        clock_guard=lambda e, err: ClockDecision(Verdict.CORRECT, offset=9 * 86400.0))
    assert out["count"] == 1 and out["real_loss_count"] == 1, out


def test_the_drop_report_in_the_drain_uses_the_engines_clock_decision(tmp_path):
    seen = {}
    engine = _engine(tmp_path)
    real = engine.queue.failed_event_summary

    def spy(*a, **kw):
        seen.update(kw)
        return real(*a, **kw)

    engine.queue.failed_event_summary = spy
    try:
        _drain(engine)
    finally:
        engine.queue.close()
    assert seen.get("clock_guard") == engine._clock_decision_for_row, seen


# -- 7. review round 3: a forward jump passes only when PROVED to be a sleep --

def _old_skew_episode_then_healthy(r):
    """Clock 1h ahead then fixed (an old skew episode, so the device is
    suspect for 8 days) followed by healthy readings, then two days pass."""
    r.off = -3600.0
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    r.tick(-3600 + 30); r.ledger.observe(); r.off = 0.0
    r.tick(30); r.read(); r.tick(30); r.read(); r.ledger.observe()
    r.tick(2 * 86400)


def _restart(r):
    r.mono[0] = 50.0
    r.cont[0] = 90.0
    r.new_ledger(r.saved["p"])


def test_clock_that_ran_behind_offline_then_stepped_forward_is_not_passed():
    """The reviewer's case 1. After a skew episode the agent restarts offline
    with the wall clock 1h BEHIND, records an event, then NTP steps the clock
    +1h (wall only). Good readings follow on both sides. The jump is a clock
    step, not a sleep: the event carries a time 1h early and must be held."""
    from src.sync.clock_skew import Verdict

    r = _Rig()
    _old_skew_episode_then_healthy(r)
    r.wall[0] -= 3600                              # booted with the clock behind
    _restart(r)
    r.ledger.observe(); r.tick(600); r.ledger.observe()
    ev = r.ev("behind", r.wall[0] - 100)
    r.wall[0] += 3600; r.ledger.observe()          # NTP step: wall only
    r.tick(30); r.read(); r.tick(30); r.read()
    decision = r.ledger.decide(ev)
    assert not decision.verdict.sends, decision


def test_clock_set_back_then_fixed_forward_is_not_passed():
    """The reviewer's case 2: the clock is set back 1h while the agent runs
    offline, an event is recorded under it, and the clock is then fixed
    forward. Same signature as a sleep; not a sleep."""
    from src.sync.clock_skew import Verdict

    r = _Rig()
    _old_skew_episode_then_healthy(r)
    _restart(r)
    r.ledger.observe(); r.tick(600); r.ledger.observe()
    r.wall[0] -= 3600; r.ledger.observe()          # set back (wall only)
    r.tick(300); r.ledger.observe()
    ev = r.ev("setback", r.wall[0] - 100)
    r.wall[0] += 3600; r.ledger.observe()          # fixed forward (wall only)
    r.tick(30); r.read(); r.tick(30); r.read()
    decision = r.ledger.decide(ev)
    assert not decision.verdict.sends, decision


def test_a_real_sleep_in_one_process_after_skew_history_still_passes():
    """A forward jump matched by the sleep-inclusive clock IS time passing:
    the clock was right, so the event goes out as recorded."""
    from src.sync.clock_skew import Verdict

    r = _Rig()
    _old_skew_episode_then_healthy(r)
    _restart(r)
    r.ledger.observe(); r.tick(600); r.ledger.observe()
    ev = r.ev("slept", r.wall[0] - 100)
    r.tick(3600, sleep=True); r.ledger.observe()
    r.tick(30); r.read(); r.tick(30); r.read()
    decision = r.ledger.decide(ev)
    assert decision.verdict is Verdict.PASS, decision


def test_the_sleep_proof_survives_a_later_restart():
    """It is persisted on the segment: a second restart (the unmeasured run
    ends in a sleep, and the agent restarts before it is ever read) keeps it."""
    from src.sync.clock_skew import Verdict

    r = _Rig()
    _old_skew_episode_then_healthy(r)
    _restart(r)
    r.ledger.observe(); r.tick(600); r.ledger.observe()
    ev = r.ev("slept", r.wall[0] - 100)
    r.tick(3600, sleep=True); r.ledger.observe()
    r.tick(30); r.read(); r.tick(30); r.read(); r.ledger.observe()
    _restart(r)
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    assert r.ledger.decide(ev).verdict is Verdict.PASS


def test_without_a_sleep_inclusive_clock_no_jump_is_passed():
    """No discriminator on this platform: the sleep case cannot be proved, so
    the unmeasured run is held (the safe direction)."""
    r = _Rig()
    r.has_cont = False
    r.new_ledger()
    _old_skew_episode_then_healthy(r)
    _restart(r)
    r.ledger.observe(); r.tick(600); r.ledger.observe()
    ev = r.ev("nodisc", r.wall[0] - 100)
    r.tick(3600, sleep=True); r.ledger.observe()
    r.tick(30); r.read(); r.tick(30); r.read()
    assert not r.ledger.decide(ev).verdict.sends


def test_a_segment_saved_without_the_sleep_proof_is_not_passed():
    """State saved before the proof existed (no ``closed_by_sleep`` key) is
    never read as a sleep."""
    import json
    from src.sync.clock_skew import Verdict

    r = _Rig()
    _old_skew_episode_then_healthy(r)
    _restart(r)
    r.ledger.observe(); r.tick(600); r.ledger.observe()
    ev = r.ev("old", r.wall[0] - 100)
    r.tick(3600, sleep=True); r.ledger.observe()
    r.tick(30); r.read(); r.tick(30); r.read(); r.ledger.observe()
    state = json.loads(r.saved["p"])
    for seg in state["segments"]:
        seg.pop("closed_by_sleep", None)
    r.new_ledger(json.dumps(state))
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    assert not r.ledger.decide(ev).verdict.sends


def test_the_real_platform_clock_pair_is_wired_only_for_the_real_clocks():
    """Default construction uses a platform sleep-inclusive clock only with the
    real wall and monotonic clocks; a substituted pair gets none."""
    from src.sync.clock_skew import ClockLedger

    assert ClockLedger(wall=lambda: 1.0)._cont is None


def test_real_clocks_get_the_platform_sleep_inclusive_clock():
    """Positive half: on macOS and Linux a default ledger HAS the discriminator
    (else every real sleep would be held), and it is a real, readable clock
    that agrees with the wall clock to within the proof tolerance's order."""
    import sys
    from src.sync.clock_skew import ClockLedger

    if not (sys.platform == "darwin" or sys.platform.startswith("linux")):
        return
    cont = ClockLedger()._cont
    assert cont is not None
    a = cont(); time.sleep(0.05); b = cont()
    assert 0.04 <= b - a < 1.0


def test_a_clock_set_back_a_little_during_a_sleep_is_not_proved():
    """The wall clock moved 30s against the sleep-inclusive one: that is a
    clock change inside the jump, not a pure sleep."""
    r = _Rig()
    _old_skew_episode_then_healthy(r)
    _restart(r)
    r.ledger.observe(); r.tick(600); r.ledger.observe()
    ev = r.ev("nudged", r.wall[0] - 100)
    r.tick(3600, sleep=True); r.wall[0] -= 30; r.ledger.observe()
    r.tick(30); r.read(); r.tick(30); r.read()
    assert not r.ledger.decide(ev).verdict.sends


# -- round 4 (pre-merge audit): the fix lands while the agent is NOT running --

_DEV20_SKEW = -258000.0  # device 20: computer ~71.7h AHEAD


def _long_skew_episode(r, days=4):
    r.off = _DEV20_SKEW
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    for _ in range(days * 24):
        r.tick(3600); r.ledger.observe(); r.read()


def _fixed_at_reboot(r, skew):
    """Quit, the clock is fixed while the agent is off (NTP at boot), and the
    agent relaunches 10 minutes later on a right clock. Returns the wall time
    of an event ActivityWatch recorded after the fix, before the relaunch."""
    payload = r.saved["p"]
    r.wall[0] = r.wall[0] + skew + 600
    r.mono[0] = 50.0
    r.cont[0] = 50.0
    r.off = 0.0
    r.new_ledger(payload)
    recorded = r.wall[0] - 300
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    return recorded


def _never_sent_at_a_wrong_time(decision, recorded_true_time, recorded_wall):
    """HOLD and DEFER are acceptable for an ambiguous event; a send is
    acceptable only at the event's true time."""
    from src.sync.clock_skew import Verdict

    if not decision.verdict.sends:
        return True
    offset = decision.offset if decision.verdict is Verdict.CORRECT else 0.0
    return abs(recorded_wall + offset - recorded_true_time) <= 60


def test_fix_at_reboot_after_long_episode_never_misdates():
    """Reviewer A (round 4). The saved skewed segment covers wall times after
    the fix through its shutdown tail; the right-clock segment starts only at
    relaunch. The event between the two must not be corrected by the old
    skew (sent 71.7h early): both settings could have recorded it, so it is
    held. Was: CORRECT by -258000s."""
    r = _Rig()
    _long_skew_episode(r)
    rec = _fixed_at_reboot(r, _DEV20_SKEW)
    d1 = r.ledger.decide(r.ev("between-fix-and-relaunch", rec, 60))
    assert _never_sent_at_a_wrong_time(d1, rec, rec), d1   # true time == recorded
    # After the relaunch: both segments cover its wall time (the escalated
    # "hold up to S of right-clock time" case); only "never misdated" is
    # asserted here.
    r.tick(600); r.ledger.observe()
    at = r.wall[0] - 120
    d2 = r.ledger.decide(r.ev("after-relaunch", at, 60))
    assert _never_sent_at_a_wrong_time(d2, at, at), d2


def test_short_skew_fixed_at_reboot_never_misdates():
    r = _Rig()
    r.off = -7200.0  # 2h ahead
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    for _ in range(5):
        r.tick(3600); r.ledger.observe(); r.read()
    rec = _fixed_at_reboot(r, -7200.0)
    d = r.ledger.decide(r.ev("x", rec, 60))
    assert _never_sent_at_a_wrong_time(d, rec, rec), d


def test_engine_drain_does_not_send_a_post_fix_event_three_days_early(tmp_path):
    r = _Rig()
    _long_skew_episode(r)
    rec = _fixed_at_reboot(r, _DEV20_SKEW)
    eng = _engine(tmp_path)
    eng._clock = r.ledger
    eng.queue.enqueue([r.ev("between", rec, 60)])
    _drain(eng)
    sent = _sent(eng)
    if "between" in sent:
        assert sent["between"] == datetime.fromtimestamp(rec, tz=timezone.utc), sent


def test_a_later_segment_with_the_same_offset_is_not_ambiguous():
    """Control for the fix above: a restart where the clock was NOT changed
    (same skew on both sides) keeps correcting the event in the old
    segment's shutdown tail."""
    from src.sync.clock_skew import Verdict

    r = _Rig()
    r.off = -7200.0
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    for _ in range(5):
        r.tick(3600); r.ledger.observe(); r.read()
    tail = r.wall[0] + 100   # recorded in the last cycle before the quit
    payload = r.saved["p"]
    r.wall[0] += 600; r.mono[0] = 50.0; r.cont[0] = 50.0
    r.new_ledger(payload)
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    d = r.ledger.decide(r.ev("tail", tail, 5))
    assert d.verdict is Verdict.CORRECT and abs(d.offset + 7200.0) < 1, d


# -- round 4, finding B: a too_new refusal outranks a segment that covers it --


def test_too_new_row_is_not_replayed_when_a_healthy_running_segment_reaches_its_date():
    """A pre-upgrade row the server refused as too_new is dated two days
    ahead. The agent runs on a right clock until the wall clock passes that
    date: the healthy segment now covers it, but a right clock cannot have
    recorded a row the server found in the future. Was: PASS."""
    from src.sync.clock_skew import Verdict

    r = _Rig()
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    row = r.ev("dev20-row", r.wall[0] + 2 * 86400, 60)
    for _ in range(3 * 24):
        r.tick(3600); r.ledger.observe(); r.read()
    d = r.ledger.decide(row, prior_too_new=True)
    assert d.verdict is Verdict.HOLD, d
    assert r.ledger.decide(row).verdict is Verdict.PASS   # control: no refusal


def test_too_new_row_from_an_earlier_bigger_skew_is_not_corrected_by_the_current_one():
    """Refused under +8 days before the upgrade; the clock is +3 days ahead
    now and its segment's wall range has reached the row's timestamp.
    Correcting by -3 days would still put it 5 days in the future of its
    true time. Was: CORRECT by -258000s."""
    from src.sync.clock_skew import Verdict

    r = _Rig()
    r.off = _DEV20_SKEW
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    row = r.ev("dev20-17dec", r.wall[0] + 3600, 60)
    for _ in range(3):
        r.tick(3600); r.ledger.observe(); r.read()
    d = r.ledger.decide(row, prior_too_new=True)
    assert d.verdict is Verdict.HOLD, d


def test_engine_does_not_replay_a_too_new_dead_letter_onto_its_wrong_day(tmp_path):
    r = _Rig()
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    row = r.ev("dev20", r.wall[0] + 2 * 86400, 60)
    eng = _engine(tmp_path)
    _dead_letter_one(eng.queue, row, "1 event(s) rejected: too_new")
    assert eng.queue.dead_letter_count() == 1
    for _ in range(3 * 24):
        r.tick(3600); r.ledger.observe(); r.read()
    eng._clock = r.ledger
    _drain(eng); _drain(eng)
    assert "dev20" not in _sent(eng), "too_new row replayed onto the day its wrong timestamp names"


# -- round 4, finding C: DEFER never leads to an irreversible mark -----------

_DAY = 86400.0


def _behind_20d_then_fixed(sleep_after_fix: bool):
    """Clock 20 days behind (stable), one event, then the clock is fixed.
    Without ``sleep_after_fix`` the new setting is not confirmed yet (the
    DEFER window); with it, it is confirmed and then the lid closes for an
    hour, so the setting after the wake is unconfirmed again."""
    from src.sync.clock_skew import Verdict

    r = _Rig()
    r.wall[0] -= 20 * _DAY
    r.off = 20 * _DAY
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    ev = r.ev("late", r.wall[0] - 20, duration=10)
    r.tick(30); r.ledger.observe()
    r.wall[0] += 20 * _DAY; r.mono[0] += 30; r.ledger.observe(); r.off = 0.0
    if sleep_after_fix:
        r.tick(30); r.read(); r.tick(30); r.read()
        assert r.ledger.decide(ev).verdict is Verdict.CORRECT
        r.tick(3600, sleep=True); r.ledger.observe()
    assert r.ledger.decide(ev).verdict is Verdict.DEFER
    return r, ev


def _replay_dead_letter(r, ev):
    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
    _dead_letter_one(q, ev, "boom")
    q.requeue_storable_dead_letter(
        now=_now(r), min_dead_age_seconds=0,
        clock_guard=lambda e, err: r.ledger.decide(e),
    )
    return q


def test_replay_in_the_defer_window_after_a_clock_fix_does_not_terminal_a_correctable_row():
    """Recorded 20 days ago by the wall clock, fresh once corrected. Right
    after the fix the ledger DEFERs; the replay used to judge the row by its
    recorded age and mark it terminal, one cycle before it would CORRECT."""
    from src.sync.clock_skew import Verdict

    r, ev = _behind_20d_then_fixed(sleep_after_fix=False)
    assert r.ledger.decide(ev).verdict is Verdict.DEFER
    q = _replay_dead_letter(r, ev)
    assert [t for t, _ in _terminal(q)] == [0], "correctable row marked terminal during DEFER"
    r.tick(30); r.read(); r.tick(30); r.read()
    assert r.ledger.decide(ev).verdict is Verdict.CORRECT


def test_replay_after_a_wake_does_not_terminal_a_correctable_row():
    r, ev = _behind_20d_then_fixed(sleep_after_fix=True)
    q = _replay_dead_letter(r, ev)
    assert [t for t, _ in _terminal(q)] == [0], "correctable row marked terminal after a sleep"


def test_replay_after_confirmation_requeues_the_corrected_row():
    """Control: once the new setting is confirmed the row is replayed."""
    r, ev = _behind_20d_then_fixed(sleep_after_fix=False)
    r.tick(30); r.read(); r.tick(30); r.read()
    q = _replay_dead_letter(r, ev)
    assert _terminal(q) == [] and q.size() == 1


def test_replay_still_marks_an_old_row_terminal_on_a_pass_verdict():
    """Control: a PASS (or no guard) row past retention is still marked."""
    from src.sync.clock_skew import ClockDecision, Verdict

    old = _event("old", datetime.now(timezone.utc) - timedelta(days=30))
    for guard in (None, lambda e, err: ClockDecision(Verdict.PASS)):
        q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
        _dead_letter_one(q, old, "boom")
        q.requeue_storable_dead_letter(min_dead_age_seconds=0, clock_guard=guard)
        assert [t for t, _ in _terminal(q)] == [1], guard


# -- round 4, finding D: "now" is the corrected time at every age cutoff -----


def _queued_then_clock_set_ahead(confirm: bool):
    """Clock right; an event is recorded; two days pass; the clock is set 8
    days AHEAD (device 20's state). With ``confirm`` the new setting is read
    twice, else not at all yet."""
    r = _Rig()
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    ev = r.ev("pre", r.wall[0] - 20)          # recorded under the right clock
    for _ in range(48):                        # 2 days, no heartbeat
        r.tick(3600); r.ledger.observe()
    r.wall[0] += 8 * _DAY; r.mono[0] += 30; r.ledger.observe(); r.off = -8 * _DAY
    if confirm:
        r.tick(30); r.read(); r.tick(30); r.read()
    return r, ev


def test_clock_now_ahead_send_path_and_eviction_agree():
    """Reviewer D. The send path PASSes the 2-day-old row; eviction judged
    its age against the skewed local now (10 days later) and evicted it as
    a benign flush (real_loss 0). Was: evicted, count 1."""
    r, ev = _queued_then_clock_set_ahead(confirm=True)
    assert r.ledger.decide(ev).verdict.sends
    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
    q.enqueue([ev])
    out = q.evict_unstorable(now=_now(r), clock_guard=lambda e, err: r.ledger.decide(e))
    assert out["count"] == 0, out
    assert q.size() == 1


def test_clock_now_ahead_a_dropped_row_is_counted_as_real_loss():
    """The same row reaching the retry ceiling is real activity, not a
    benign stale flush."""
    r, ev = _queued_then_clock_set_ahead(confirm=True)
    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
    q.enqueue([ev])
    ids = [x.id for x in q.dequeue(batch_size=10)]
    for _ in range(5):
        q.increment_retry(ids, "boom")
    out = q.failed_event_summary(
        now=_now(r), clock_guard=lambda e, err: r.ledger.decide(e))
    assert out["real_loss_count"] == 1 and out["unstorable_count"] == 0, out


def test_replay_does_not_terminal_on_age_while_the_current_clock_is_unconfirmed():
    """The agent restarts on a clock set 20 days ahead while it was off and
    has no reading yet: "now" is unknown, so a 5-day-old row is not marked
    terminal for a 25-day recorded age. Once the reading confirms the clock,
    the row is replayed."""
    from src.sync.clock_skew import Verdict

    r = _Rig()
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    ev = r.ev("five-days", r.wall[0] - 20)
    r.tick(5 * _DAY)
    r.ledger.observe(); r.read(); r.tick(30); r.read()
    payload = r.saved["p"]
    r.wall[0] += 20 * _DAY; r.mono[0] = 50.0; r.cont[0] = 50.0; r.off = -20 * _DAY
    r.new_ledger(payload)
    r.ledger.observe()
    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
    _dead_letter_one(q, ev, "boom")
    q.requeue_storable_dead_letter(
        now=_now(r), min_dead_age_seconds=0,
        clock_guard=lambda e, err: r.ledger.decide(e))
    assert [t for t, _ in _terminal(q)] == [0], "marked terminal against an unconfirmed clock"
    r.tick(30); r.read(); r.tick(30); r.read()
    assert r.ledger.decide(ev).verdict is Verdict.PASS
    q.requeue_storable_dead_letter(
        now=_now(r), min_dead_age_seconds=0,
        clock_guard=lambda e, err: r.ledger.decide(e))
    assert _terminal(q) == [] and q.size() == 1


def test_now_correction_is_none_until_confirmed_and_zero_on_a_right_clock():
    """The ledger's "now" correction: none (unknown) while the current
    setting is unconfirmed, the measured skew once confirmed, and exactly 0
    on a right clock, so every cutoff there is the pre-#336 one."""
    r = _Rig()
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    assert r.ledger.decide(r.ev("x", r.wall[0] - 10)).now_offset == 0.0
    r, ev = _queued_then_clock_set_ahead(confirm=False)
    assert r.ledger.decide(ev).now_offset is None
    r.tick(30); r.read(); r.tick(30); r.read()
    assert abs(r.ledger.decide(ev).now_offset + 8 * _DAY) < 1


# -- audit round 5, finding 1: a too_new refusal the recording setting explains --


def _refused_under_the_current_unmeasured_setting(r, *, via_bound: bool):
    """Device 20 just upgraded (no saved ledger), clock 258000 s ahead. The
    measure-first heartbeat gives no reading (failed, or ``via_bound``: three
    heartbeats with no server_time), so a live event goes out as recorded
    and the server refuses it ``too_new``. Returns (event, recorded wall
    time, the RefusalMark taken at the send)."""
    from src.sync.clock_skew import Verdict

    r.off = _DEV20_SKEW
    r.ledger.observe()
    if via_bound:
        for _ in range(3):
            r.tick(60); r.ledger.note_unusable_reading()
    else:
        r.tick(30)
    at = r.wall[0] - 10
    ev = r.ev("live", at, 5)
    assert r.ledger.decide(ev).verdict is Verdict.PASS   # sent as recorded
    return ev, at, r.ledger.refusal_mark()


def test_too_new_refused_under_its_own_setting_is_corrected_once_that_setting_is_confirmed():
    """Two good heartbeats then confirm the SAME setting the row was recorded
    and refused under (no clock change since start-up): its true time is
    recorded + offset, exactly. Was (461f839): HOLD, terminal."""
    from src.sync.clock_skew import Verdict

    r = _Rig()
    ev, at, mark = _refused_under_the_current_unmeasured_setting(r, via_bound=False)
    r.tick(60); r.ledger.observe(); r.read(); r.tick(60); r.read()
    d = r.ledger.decide(ev, prior_too_new=True, refused_under=mark)
    assert d.verdict is Verdict.CORRECT and abs(d.offset - _DEV20_SKEW) < 1, d
    # Control: the same row with no record of its refusal's setting (every
    # pre-upgrade row) is still held.
    assert r.ledger.decide(ev, prior_too_new=True).verdict is Verdict.HOLD


def test_too_new_refused_while_unmeasurable_is_corrected_once_a_reading_arrives():
    from src.sync.clock_skew import Verdict

    r = _Rig()
    ev, at, mark = _refused_under_the_current_unmeasured_setting(r, via_bound=True)
    r.tick(60); r.read()   # trusted on one reading (the bound)
    d = r.ledger.decide(ev, prior_too_new=True, refused_under=mark)
    assert d.verdict is Verdict.CORRECT and abs(d.offset - _DEV20_SKEW) < 1, d


def test_too_new_refused_under_an_earlier_bigger_skew_is_held_even_with_its_mark():
    """The mark names the +8 day setting the refusal happened under; the row
    now sits in the +3 day segment's wall range. Different setting: held."""
    from src.sync.clock_skew import Verdict

    r = _Rig()
    r.off = -8 * _DAY
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    row = r.ev("under-8d", r.wall[0] - 10, 60)
    mark = r.ledger.refusal_mark()
    r.tick(60)
    r.wall[0] -= 5 * _DAY; r.off = -3 * _DAY          # clock set back to +3 days
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    for _ in range(5 * 24 + 2):
        r.tick(3600); r.ledger.observe(); r.read()
    d = r.ledger.decide(row, prior_too_new=True, refused_under=mark)
    assert d.verdict is Verdict.HOLD, d


def test_too_new_refused_under_a_healthy_setting_is_held_even_with_its_mark():
    """A right clock cannot explain a too_new refusal, mark or not."""
    from src.sync.clock_skew import Verdict

    r = _Rig()
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    row = r.ev("future", r.wall[0] + 2 * 86400, 60)
    mark = r.ledger.refusal_mark()
    for _ in range(3 * 24):
        r.tick(3600); r.ledger.observe(); r.read()
    assert r.ledger.decide(row, prior_too_new=True, refused_under=mark).verdict is Verdict.HOLD


def test_a_row_recorded_after_its_refusal_mark_is_not_explained_by_it():
    """A mark older than the row (it cannot have been refused before it was
    recorded) does not explain the refusal: held."""
    from src.sync.clock_skew import Verdict

    r = _Rig()
    r.off = _DEV20_SKEW
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    mark = r.ledger.refusal_mark()
    r.tick(600)
    row = r.ev("later", r.wall[0] - 10, 5)
    assert r.ledger.decide(row, prior_too_new=True, refused_under=mark).verdict is Verdict.HOLD
    # Control: a mark taken after it was recorded explains it.
    later = r.ledger.refusal_mark()
    assert r.ledger.decide(row, prior_too_new=True, refused_under=later).verdict is Verdict.CORRECT


def _refuse_too_new(eng):
    eng.bf.send_events = Mock(side_effect=lambda events, **kw: SyncResult(
        success=False, events_synced=0, accepted_ids=[],
        errors=[{"event": e["id"], "reason": "too_new"} for e in events]))


def _accept_all(eng):
    eng.bf.send_events = Mock(side_effect=lambda events, **kw: SyncResult(
        success=True, events_synced=len(events), accepted_ids=[e["id"] for e in events]))


def test_engine_corrects_a_too_new_row_refused_under_its_own_setting(tmp_path):
    """Through the real drain: the refusal's setting is recorded on the row
    by the engine, and once that setting is confirmed the row is sent at its
    true time instead of being held."""
    r = _Rig()
    r.off = _DEV20_SKEW
    eng = _engine(tmp_path)
    eng._clock = r.ledger
    r.ledger.observe(); r.tick(30)
    at = r.wall[0] - 10
    eng.queue.enqueue([r.ev("live", at, 5)])
    _refuse_too_new(eng)
    _drain(eng)
    row = eng.queue.dequeue(10)[0]
    from src.sync.clock_skew import was_rejected_too_new
    assert was_rejected_too_new(row.last_error), row.last_error
    _accept_all(eng)
    r.tick(60); r.ledger.observe(); r.read(); r.tick(60); r.read()
    _drain(eng); _drain(eng)
    sent = _sent(eng)
    assert "live" in sent, ("recoverable row not sent", eng.queue.dead_letter_count())
    true = datetime.fromtimestamp(at + _DEV20_SKEW, tz=timezone.utc)
    assert _close(sent["live"], true, seconds=1), sent


def test_engine_marks_only_rows_sent_as_recorded(tmp_path):
    """A row the server refused although it went out CORRECTED gets no mark:
    its correction did not explain the refusal, so it must stay held."""
    from src.sync.clock_skew import parse_refusal_mark, was_rejected_too_new

    r = _Rig()
    r.off = _DEV20_SKEW
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    eng = _engine(tmp_path)
    eng._clock = r.ledger
    eng.queue.enqueue([r.ev("corrected", r.wall[0] - 10, 5)])
    _refuse_too_new(eng)
    _drain(eng)
    row = eng.queue.dequeue(10)[0]
    assert was_rejected_too_new(row.last_error), row.last_error
    assert parse_refusal_mark(row.last_error) is None, row.last_error


def test_a_refusal_mark_survives_a_later_different_failure_and_the_dead_letter_round_trip():
    from src.sync.clock_skew import (
        ClockDecision, RefusalMark, Verdict, format_refusal_mark, parse_refusal_mark,
    )

    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
    mark = RefusalMark(_T0, _T0 + 50.25)
    q.enqueue([_event("e", datetime.now(timezone.utc))])
    ids = [x.id for x in q.dequeue(10)]
    q.increment_retry(ids, format_refusal_mark(mark) + "1 event(s) rejected: too_new")
    q.increment_retry(ids, "duplicate_key")
    row = q.dequeue(10)[0]
    assert parse_refusal_mark(row.last_error) == mark, row.last_error
    assert "duplicate_key" in row.last_error
    for _ in range(3):
        q.increment_retry(ids, "duplicate_key")
    q.remove_failed(max_retries=5, now=datetime.now(timezone.utc) - timedelta(hours=2))
    assert q.dead_letter_count() == 1
    seen = []

    def guard(e, err):
        seen.append(err)
        return ClockDecision(Verdict.PASS)

    q.requeue_storable_dead_letter(min_dead_age_seconds=0, clock_guard=guard)
    assert [parse_refusal_mark(err) for err in seen] == [mark], seen
    assert q.size() == 1
    assert parse_refusal_mark(q.dequeue(10)[0].last_error) == mark


def test_the_length_cap_never_cuts_off_the_too_new_marker_or_its_refusal_mark():
    from src.sync.clock_skew import (
        RefusalMark, format_refusal_mark, parse_refusal_mark, was_rejected_too_new,
    )

    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
    q.enqueue([_event("e", datetime.now(timezone.utc))])
    ids = [x.id for x in q.dequeue(10)]
    mark = RefusalMark(_T0, _T0 + 1.5)
    long_summary = "9 event(s) rejected: " + ", ".join(
        f"reason_{i} x1" for i in range(60)) + ", too_new x1"
    assert len(long_summary) > 600
    q.increment_retry(ids, format_refusal_mark(mark) + long_summary)
    row = q.dequeue(10)[0]
    assert len(row.last_error) <= 500
    assert was_rejected_too_new(row.last_error), row.last_error
    assert parse_refusal_mark(row.last_error) == mark, row.last_error


def test_engine_drops_the_refusal_mark_when_the_clock_changes_during_the_send(tmp_path):
    """The clock is set during the send: the refusal's setting is unknown, so
    the row carries no mark and stays held, never corrected by a guess."""
    from src.sync.clock_skew import parse_refusal_mark, was_rejected_too_new

    r = _Rig()
    r.off = _DEV20_SKEW
    eng = _engine(tmp_path)
    eng._clock = r.ledger
    r.ledger.observe(); r.tick(30)
    eng.queue.enqueue([r.ev("live", r.wall[0] - 10, 5)])

    def refuse_and_set_clock(events, **kw):
        r.wall[0] -= 3 * _DAY
        r.ledger.observe()
        return SyncResult(success=False, events_synced=0, accepted_ids=[],
                          errors=[{"event": e["id"], "reason": "too_new"} for e in events])

    eng.bf.send_events = Mock(side_effect=refuse_and_set_clock)
    _drain(eng)
    row = eng.queue.dequeue(10)[0]
    assert was_rejected_too_new(row.last_error), row.last_error
    assert parse_refusal_mark(row.last_error) is None, row.last_error


def test_engine_marks_a_too_new_row_in_a_partially_accepted_batch(tmp_path):
    from src.sync.clock_skew import parse_refusal_mark, was_rejected_too_new

    r = _Rig()
    r.off = _DEV20_SKEW
    eng = _engine(tmp_path)
    eng._clock = r.ledger
    r.ledger.observe(); r.tick(30)
    eng.queue.enqueue([r.ev("ok", r.wall[0] - 20, 5), r.ev("refused", r.wall[0] - 10, 5)])
    eng.bf.send_events = Mock(return_value=SyncResult(
        success=False, events_synced=1, accepted_ids=["ok"],
        errors=[{"event": "refused", "reason": "too_new"}]))
    _drain(eng)
    rows = eng.queue.dequeue(10)
    assert [x.event_data["id"] for x in rows] == ["refused"]
    assert was_rejected_too_new(rows[0].last_error), rows[0].last_error
    assert parse_refusal_mark(rows[0].last_error) is not None, rows[0].last_error


def test_a_refusal_mark_naming_another_setting_does_not_explain_the_refusal():
    """The mark names a segment start the owner does not have (a setting
    since merged away, or any other one): held, even though the owner's
    offset alone would fit."""
    from src.sync.clock_skew import RefusalMark, Verdict

    r = _Rig()
    ev, at, mark = _refused_under_the_current_unmeasured_setting(r, via_bound=False)
    r.tick(60); r.ledger.observe(); r.read(); r.tick(60); r.read()
    other = RefusalMark(mark.segment_start - 1000.0, mark.wall)
    assert r.ledger.decide(ev, prior_too_new=True, refused_under=other).verdict is Verdict.HOLD
    assert r.ledger.decide(ev, prior_too_new=True, refused_under=mark).verdict is Verdict.CORRECT


def test_a_refusal_the_owners_offset_cannot_explain_is_held():
    """Same setting, row recorded before the refusal, but the setting is
    right: sent as recorded the server would have accepted it, so the
    refusal says something else is wrong. Held, not passed."""
    from src.sync.clock_skew import Verdict

    r = _Rig()
    r.ledger.observe(); r.tick(30)
    ev = r.ev("past", r.wall[0] - 10, 5)
    mark = r.ledger.refusal_mark()
    assert mark is not None
    r.tick(30); r.read(); r.tick(30); r.read()
    assert r.ledger.decide(ev, prior_too_new=True, refused_under=mark).verdict is Verdict.HOLD
    assert r.ledger.decide(ev).verdict is Verdict.PASS   # control: no refusal


# -- audit round 5, finding 2: a row recorded under a clock that WAS ahead ----


def _recorded_ahead_then_fixed(days_after_fix):
    """Clock 8 days AHEAD (confirmed). An event is recorded offline (never
    sent, so no too_new marker). The clock is then fixed (wall -8 days) and
    confirmed, and ``days_after_fix`` real days pass. The row LOOKS fresh
    (recorded age about 0) while its true age is ``days_after_fix``."""
    r = _Rig()
    r.wall[0] += 8 * _DAY
    r.off = -8 * _DAY
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    ev = r.ev("ahead", r.wall[0] - 20, duration=10)
    r.tick(30); r.ledger.observe()
    r.wall[0] -= 8 * _DAY; r.mono[0] += 30; r.ledger.observe(); r.off = 0.0
    r.tick(30); r.read(); r.tick(30); r.read()
    for _ in range(int(days_after_fix * 24)):
        r.tick(3600); r.ledger.observe()
    r.tick(30); r.read(); r.tick(30); r.read()
    return r, ev


def _assert_send_path_corrects_it_past_retention(r, ev):
    from src.sync.clock_skew import Verdict

    d = r.ledger.decide(ev)
    assert d.verdict is Verdict.CORRECT, d
    true_ts = datetime.fromisoformat(ev["timestamp"]) + timedelta(seconds=d.offset)
    assert (_now(r) - true_ts) > timedelta(days=7)   # the server refuses it too_old


def test_a_row_recorded_ahead_and_now_too_old_is_evicted_like_the_send_path_judges_it():
    r, ev = _recorded_ahead_then_fixed(7.5)
    _assert_send_path_corrects_it_past_retention(r, ev)
    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
    q.enqueue([ev])
    out = q.evict_unstorable(now=_now(r), clock_guard=lambda e, err: r.ledger.decide(e))
    assert out["count"] == 1, ("the send path corrects it to 7.5 days old; eviction kept it", out)


def test_a_dropped_row_recorded_ahead_and_now_too_old_is_a_benign_flush():
    r, ev = _recorded_ahead_then_fixed(7.5)
    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
    q.enqueue([ev])
    ids = [x.id for x in q.dequeue(batch_size=10)]
    for _ in range(5):
        q.increment_retry(ids, "too_old")
    out = q.failed_event_summary(now=_now(r), clock_guard=lambda e, err: r.ledger.decide(e))
    assert out["real_loss_count"] == 0 and out["unstorable_count"] == 1, out


def test_a_dead_letter_recorded_ahead_and_now_too_old_is_not_replayed():
    r, ev = _recorded_ahead_then_fixed(7.5)
    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
    _dead_letter_one(q, ev, "too_old")
    st = q.requeue_storable_dead_letter(
        now=_now(r), min_dead_age_seconds=0,
        clock_guard=lambda e, err: r.ledger.decide(e))
    assert st["requeued"] == 0, ("stale-after-correction row resurrected", st)


def test_a_row_recorded_ahead_still_inside_retention_is_kept():
    """Control: 5 days after the fix the corrected row is 5 days old,
    storable, so nothing evicts it."""
    r, ev = _recorded_ahead_then_fixed(5)
    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
    q.enqueue([ev])
    out = q.evict_unstorable(now=_now(r), clock_guard=lambda e, err: r.ledger.decide(e))
    assert out["count"] == 0 and q.size() == 1, out



# -- audit round 5, item 3: witnesses for the "now" corrections ---------------


def test_an_overlong_row_evicted_under_an_ahead_clock_is_real_loss():
    """Recorded 2 days ago under a right clock, over-long duration (evicted
    for size). The current clock is 8 days ahead, confirmed. Recent activity
    lost for size is real loss, not a benign stale flush: the loss/benign
    split judges age against the corrected now (queue eviction)."""
    r, ev = _queued_then_clock_set_ahead(confirm=True)
    ev = dict(ev, duration=10 ** 9)
    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
    q.enqueue([ev])
    out = q.evict_unstorable(now=_now(r), clock_guard=lambda e, err: r.ledger.decide(e))
    assert out["count"] == 1 and out["real_loss_count"] == 1, out


def test_the_replay_terminal_cutoff_uses_the_corrected_now():
    """Current clock 8 days ahead (confirmed). A dead-letter row recorded 9
    REAL days ago under a right clock: 17 days old against the local clock
    (past the 14-day terminal mark), 9 days old in real time (inside it)."""
    r, ev = _queued_then_clock_set_ahead(confirm=True)
    old = _event("nine", datetime.fromisoformat(ev["timestamp"]) - timedelta(days=7))
    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
    _dead_letter_one(q, old, "boom")
    q.requeue_storable_dead_letter(
        now=_now(r), min_dead_age_seconds=0,
        clock_guard=lambda e, err: r.ledger.decide(e))
    assert [t for t, _ in _terminal(q)] == [0]


def test_an_unmeasurable_clock_still_marks_ancient_rows_terminal():
    """A heartbeat that never carries server_time (unmeasurable clock) is
    handled as before #336: "now" is the local clock (correction 0, not
    unknown), so a 30-day-old dead letter is marked terminal rather than
    re-scanned forever."""
    r = _Rig()
    r.ledger.observe()
    for _ in range(3):
        r.tick(30); r.ledger.note_unusable_reading()
    old = _event("old", _now(r) - timedelta(days=30))
    assert r.ledger.decide(old).now_offset == 0.0
    q = OfflineQueue(db_path=Path(tempfile.mkdtemp()) / "q.db", max_size=100)
    _dead_letter_one(q, old, "boom")
    q.requeue_storable_dead_letter(
        now=_now(r), min_dead_age_seconds=0,
        clock_guard=lambda e, err: r.ledger.decide(e))
    assert [t for t, _ in _terminal(q)] == [1]


# -- 10. round 6: a refusal mark survives its segment being merged ----------

def _refused_on_restart_after_a_long_gap(gap_days: float):
    """Device 20 ran with the ledger (clock +258000 s, measured), then sat
    unused for ``gap_days`` with the same clock setting. On restart the
    measure-first heartbeat fails, a live event goes out as recorded and is
    refused too_new under the new segment S0. Two good heartbeats then
    measure the SAME offset, so S0 merges into the old segment."""
    from src.sync.clock_skew import Verdict

    r = _Rig()
    r.off = _DEV20_SKEW
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    r.tick(600); r.ledger.observe()
    persisted = r.saved["p"]
    r.tick(gap_days * _DAY)
    r.new_ledger(persisted)
    r.ledger.observe()
    r.tick(30)                                   # measure-first heartbeat failed
    ev = r.ev("live", r.wall[0] - 10, 5)
    assert r.ledger.decide(ev).verdict is Verdict.PASS   # sent as recorded
    mark = r.ledger.refusal_mark()
    r.tick(60); r.ledger.observe(); r.read(); r.tick(60); r.read()
    return r, ev, mark


def test_a_refusal_under_a_segment_merged_into_an_older_one_is_still_explained():
    """The merge says both segments are one clock setting, so the mark naming
    the absorbed segment still names the owner: corrected, not held."""
    from src.sync.clock_skew import Verdict

    r, ev, mark = _refused_on_restart_after_a_long_gap(9)
    assert len(r.ledger._segments) == 1, "precondition: the two segments merged"
    d = r.ledger.decide(ev, prior_too_new=True, refused_under=mark)
    assert d.verdict is Verdict.CORRECT and abs(d.offset - _DEV20_SKEW) < 1, d


def test_a_merged_owner_does_not_accept_another_settings_refusal_mark():
    """Absorbed starts widen what the owner names only by those exact starts: a
    mark from any other setting still does not explain the refusal (held)."""
    from src.sync.clock_skew import RefusalMark, Verdict

    r, ev, mark = _refused_on_restart_after_a_long_gap(9)
    assert len(r.ledger._segments) == 1 and r.ledger._segments[0].absorbed_starts
    other = RefusalMark(mark.segment_start - 1000.0, mark.wall)
    assert r.ledger.decide(ev, prior_too_new=True, refused_under=other).verdict is Verdict.HOLD
    assert r.ledger.decide(ev, prior_too_new=True, refused_under=mark).verdict is Verdict.CORRECT


def test_absorbed_segment_starts_survive_a_restart():
    """The absorbed starts are persisted: after another restart the same mark
    still names the merged setting."""
    from src.sync.clock_skew import Verdict

    r, ev, mark = _refused_on_restart_after_a_long_gap(9)
    r.ledger.observe()
    r.mono[0] = 50.0
    r.new_ledger(r.saved["p"])
    r.ledger.observe(); r.tick(30); r.read(); r.tick(30); r.read()
    d = r.ledger.decide(ev, prior_too_new=True, refused_under=mark)
    assert d.verdict is Verdict.CORRECT and abs(d.offset - _DEV20_SKEW) < 1, d
