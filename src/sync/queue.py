"""Offline queue for storing events when BetterFlow is unreachable."""

import json
import logging
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator, NamedTuple, Optional

try:
    from ..config import Config, MAX_QUEUE_SIZE
    from .clock_skew import (
        EVENT_RETENTION_DAYS,
        ClockDecision,
        Verdict,
        compose_too_new_reason,
        corrected_copy,
        parse_event_timestamp,
        split_refusal_mark,
        was_rejected_too_new,
    )
except ImportError:
    from config import Config, MAX_QUEUE_SIZE
    from sync.clock_skew import (
        EVENT_RETENTION_DAYS,
        ClockDecision,
        Verdict,
        compose_too_new_reason,
        corrected_copy,
        parse_event_timestamp,
        split_refusal_mark,
        was_rejected_too_new,
    )

__all__ = [
    "OfflineQueue",
    "QueuedEvent",
    "is_event_storable",
    "is_permanently_unstorable",
    "storable_after_clock_correction",
    "normalized_project_id",
    "MAX_EVENT_DURATION_SECONDS",
    "EVENT_RETENTION_DAYS",
]

logger = logging.getLogger(__name__)

# The server (internal-tool2 AgentEventController) accepts a single event only
# when its duration is within [0, MAX_EVENT_DURATION_SECONDS]. A longer span — a
# >24h weekend lid-close sleep, or a Private-Time session left on across a
# weekend — 4xx-rejects the WHOLE batch it rides in, and _process_queue's
# whole-batch retry bump then drags its storable neighbours to the drop ceiling
# in lockstep. Evicting the over-long span first keeps every batch clean.
MAX_EVENT_DURATION_SECONDS = 86400  # 24h, mirrors the server-side validator
# Cap on the stored rejection text. Server-controlled and unbounded at the
# source, written to every event in a failing batch.
_MAX_LAST_ERROR_CHARS = 500

# The server's retention window: it rejects an event whose timestamp is older
# than this, so the agent treats such an event as unstorable rather than holding
# it forever. ONE definition, deliberately — this was written four times (three
# `stale_after_days` defaults here plus a bare `timedelta(days=7)` in
# SyncEngine._batch_has_storable_activity), and eviction and the dead-letter
# replay are now a PAIRED loop. A drift between two copies is self-sustaining,
# not merely wrong: widen one and eviction drops a row the replay resurrects
# every cooldown, with `dropped_at` restamped on each pass so the cooldown never
# terminates it. Same reasoning that gave MAX_EVENT_DURATION_SECONDS its name.
# EVENT_RETENTION_DAYS itself is defined in clock_skew.py (imported above):
# the clock check derives its own windows from it, and clock_skew cannot
# import queue (queue imports it).


#: Default for enqueue/dequeue's ``account``: "whatever account is bound".
_BOUND = object()


def normalize_account(value: object) -> Optional[str]:
    """The account key rows are tagged with: the signed-in email, trimmed and
    lowercased so 'Alice@Corp' and 'alice@corp' are one person. None when
    there is no usable value."""
    if not isinstance(value, str):
        return None
    return value.strip().lower() or None


def _parse_timestamp(ts: object) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp, or None if it cannot be read.

    Split out from ``_timestamp_within`` because the two questions are NOT the
    same and conflating them deleted data. ``_timestamp_within`` answers "is
    this provably fresh?", and returns False for both "provably old" and "age
    unknown" — correct there, because an unreadable event is unstorable either
    way. Any caller acting IRREVERSIBLY on age needs to tell those apart, so it
    asks this and requires a non-None answer first.
    """
    return parse_event_timestamp(ts)


def _timestamp_within(ts: Optional[str], cutoff: datetime) -> bool:
    """True when ``ts`` (ISO-8601) parses and is at/after ``cutoff``. A missing
    or unparseable timestamp is treated as NOT within (unstorable)."""
    parsed = _parse_timestamp(ts)
    return parsed is not None and parsed >= cutoff


def is_permanently_unstorable(ev: object, *, terminal_cutoff: datetime) -> bool:
    """True when this row can never be delivered, so the replay should stop
    re-examining it. MARKS ONLY — the caller never deletes.

    That distinction is the whole rule, and getting it wrong cost real data. An
    earlier version DELETED on `not _timestamp_within(...)`, which is False for
    an unreadable timestamp as well as an old one, so it destroyed rows whose
    age it had no evidence about — including one captured an hour earlier.

    The correction was to stop deleting, and the caution about absent evidence
    was inherited from that design. Under MARKING it is the wrong caution and it
    caused a second bug: unreadable rows were left unmarked, held their slots in
    the replay's `ORDER BY dropped_at` ordering, and starved it at
    ``_REPLAY_MAX_SCAN`` — reproducing the original defect at 20,000 rows
    instead of 200. Worse, the exception existed to protect "the likely shape of
    a serialisation bug", and a serialisation bug is SYSTEMATIC: it produces
    that shape in bulk, which is the only volume at which starvation happens.
    The shape the exception protected was the shape that defeated it.

    Permanence never required knowing the AGE. ``is_event_storable`` demands a
    timestamp that PARSES, so a row whose timestamp cannot be read can never be
    storable; and a dead-letter payload is immutable (the only UPDATE on that
    table sets this flag, and ``backfill_status_bucket_ids`` repairs
    ``queued_events`` only). Every branch below is therefore terminal in fact:

    - a payload that is not a dict, or whose timestamp is missing or unparseable
      — unroutable, and nothing can repair it;
    - a MISSING ``bucket_id`` — nowhere to route it;
    - a ``duration`` that IS a number and outside the accepted bounds;
    - a timestamp that parses and is older than ``terminal_cutoff``.

    Marking one of these costs nothing that deleting it would have cost: the row
    is RETAINED, still returned by ``get_dead_letter_events``, and still counted
    by ``dead_letter_count`` — which is the only fleet-visible signal that this
    device lost activity. A serialisation bug stays just as diagnosable; it
    simply stops blocking the replay for every other event behind it.
    """
    if not isinstance(ev, dict):
        return True
    if not ev.get("bucket_id"):
        return True
    duration = ev.get("duration")
    # bool is an int subclass and is never a valid duration. Skip only THIS
    # branch — returning here would let an unrelated field exempt a provably
    # ancient row from marking.
    if not isinstance(duration, bool) and isinstance(duration, (int, float)):
        if not (0 <= duration <= MAX_EVENT_DURATION_SECONDS):
            return True
    parsed = _parse_timestamp(ev.get("timestamp"))
    if parsed is None:
        return True
    return parsed < terminal_cutoff


def is_event_storable(ev: object, *, stale_cutoff: datetime) -> bool:
    """True when the server would accept this event once online, so the offline
    queue must HOLD it for retry rather than evict it as unstorable poison.

    The single source of truth for "storable", shared by ``evict_unstorable``,
    ``failed_event_summary`` and ``SyncEngine._batch_has_storable_activity`` (so
    the three can never drift). Storable requires ALL of:

    - a ``bucket_id`` to route it. A bucketless span was the 2026-06
      "buckets=unknown" drop; every emitted span now carries one, and legacy
      bucketless status spans queued by <=1.5.95 are given theirs at startup
      (see ``OfflineQueue.backfill_status_bucket_ids``). Keeping the bucket_id
      requirement preserves the prod-proven poison-drop protection rather than
      loosening the rule the fleet already relies on.
    - a ``timestamp`` present, parseable, and within the retention window.
    - a ``duration`` within the server's accepted 0..MAX bounds. An over-long
      span 4xx-rejects the whole batch (the weekend-suspend poison); a
      missing/non-numeric duration is left to the server, not evicted here.
    """
    if not isinstance(ev, dict):
        return False
    if not ev.get("bucket_id"):
        return False
    if not _timestamp_within(ev.get("timestamp"), stale_cutoff):
        return False
    duration = ev.get("duration")
    # bool is an int subclass but is never a valid duration.
    if isinstance(duration, bool):
        return False
    if isinstance(duration, (int, float)):
        return 0 <= duration <= MAX_EVENT_DURATION_SECONDS
    # Missing/non-numeric duration: not our call to evict — leave it to the server.
    return True


class ClockJudgement(NamedTuple):
    """What ``storable_after_clock_correction`` found for one row."""

    #: The server would accept the row at the time it will be sent.
    storable: bool
    #: The row as it will be sent (the corrected copy under CORRECT).
    judged: object
    #: False when the clock ledger could not place the row YET (DEFER: the
    #: current clock setting is still being measured). Its age is then judged
    #: as recorded, which is fine for a REVERSIBLE step (eviction moves the
    #: row to the dead-letter table, where the replay finds it again) and
    #: wrong for an IRREVERSIBLE one: the next heartbeat may well correct it.
    #: Also False while the CURRENT clock setting is unconfirmed (the
    #: decision's ``now_offset`` is None): "now" itself is then unknown.
    settled: bool = True
    #: The ledger's correction of "now" (``ClockDecision.now_offset``), to be
    #: added to every OTHER local-clock age cutoff the caller takes for this
    #: row, so all of them judge age against the same corrected time.
    now_shift: timedelta = timedelta(0)
    #: The guard's answer for this row, None without a guard. Callers that
    #: also act on the verdict reuse it rather than asking again, so one row
    #: gets one answer per pass.
    decision: Optional[ClockDecision] = None


def storable_after_clock_correction(
    ev: object,
    last_error: Optional[str],
    *,
    stale_cutoff: datetime,
    clock_guard: Optional[Callable[[object, Optional[str]], ClockDecision]],
) -> ClockJudgement:
    """``is_event_storable`` judged at the time the row will be SENT at.

    A row recorded under a wrong computer clock is delivered at its corrected
    time (``ClockDecision.CORRECT``), so its age is the corrected age: a clock
    that was 8 days behind makes a fresh row look 8 days old, and evicting it
    on the recorded time loses it before the correction applies (#336). A
    clock that was 8 days AHEAD makes a 7.5-day-old row look fresh, while
    the send path corrects it to 7.5 days and the server refuses it.

    ONE rule, not a second copy: the row is put to the same ``clock_guard``
    (``SyncEngine._clock_decision_for_row``) the send path and the dead-letter
    replay use. A CORRECT verdict moves the row's time; any other verdict, or
    no guard, keeps the recorded time (a row the ledger cannot place is
    judged exactly as before). With a guard, EVERY row is asked, a storable-
    looking one too: one ledger lookup per row (in memory, under its lock),
    because no as-recorded answer can stand in for the corrected one.

    "Now" is the corrected time too (``ClockDecision.now_offset``): a clock
    set 8 days AHEAD makes a 2-day-old row look 10 days old against the local
    clock, while the send path, judging against real time, sends it. The
    cutoff is shifted by the same correction decide() uses, so the two agree.

    Returns a ``ClockJudgement``: ``(storable, judged, settled, now_shift,
    decision)``;
    ``judged`` is the corrected copy when a correction applied, else ``ev``
    itself. ``settled`` is False on a DEFER verdict or an unconfirmed "now":
    every caller that would act IRREVERSIBLY on an unstorable answer (the
    replay's terminal mark) must skip the row instead.
    """
    if clock_guard is None or not isinstance(ev, dict):
        return ClockJudgement(is_event_storable(ev, stale_cutoff=stale_cutoff), ev)
    decision = clock_guard(ev, last_error)
    # A guard answer without a "now" correction is no answer about now:
    # unsettled (fail closed), never a terminal step on age.
    now_offset = getattr(decision, "now_offset", None)
    settled = decision.verdict is not Verdict.DEFER and now_offset is not None
    now_shift = timedelta(seconds=now_offset or 0.0)
    judged = ev
    if decision.verdict is Verdict.CORRECT:
        judged = corrected_copy(ev, decision.offset)
    return ClockJudgement(
        is_event_storable(judged, stale_cutoff=stale_cutoff + now_shift),
        judged, settled, now_shift, decision,
    )


def normalized_project_id(value: object) -> Optional[int]:
    """Return a backend-safe project id, or None when the payload should omit it.

    Shared with SyncEngine's stamping path so the queue migration and the live
    stamp can never disagree about which ids the backend will accept.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.isdecimal():
        parsed = int(value)
        return parsed if parsed > 0 else None
    return None


@dataclass
class QueuedEvent:
    """An event stored in the offline queue."""

    id: int
    event_data: dict
    created_at: datetime
    retry_count: int = 0
    # The server's last rejection text for this row, when it gave one. Read by
    # the clock guard (#336): a row the server refused as ``too_new`` was
    # recorded under a clock that was ahead.
    last_error: Optional[str] = None

    @classmethod
    def from_row(cls, row: tuple) -> Optional["QueuedEvent"]:
        """Create from database row. Returns None if the row is corrupt."""
        try:
            event_data = json.loads(row[1])
            created_at = datetime.fromisoformat(row[2])
        except (json.JSONDecodeError, TypeError, ValueError):
            logger.error(f"[queue] Corrupt event row id={row[0]}, discarding")
            return None
        return cls(
            id=row[0],
            event_data=event_data,
            created_at=created_at,
            retry_count=row[3],
            last_error=row[4] if len(row) > 4 else None,
        )


def clock_held_reason(reason: str, previous: Optional[str]) -> str:
    """THE ``last_error`` of a row held for a wrong computer clock (#336),
    whether held from the live queue or at dead-letter replay, so one search
    finds both."""
    text = f"held, never replayed (clock): {reason}"
    if previous:
        text = f"{text}; previously: {previous}"
    return text[:_MAX_LAST_ERROR_CHARS]


class OfflineQueue:
    """SQLite-based offline queue for events."""

    def __init__(self, db_path: Optional[Path] = None, max_size: int = MAX_QUEUE_SIZE):
        """Initialize the offline queue.

        Args:
            db_path: Path to SQLite database file
            max_size: Maximum number of events to store
        """
        if db_path is None:
            db_path = Config.get_data_dir() / "offline_queue.db"

        self.db_path = db_path
        self.max_size = max_size
        self._local = threading.local()
        # Track connections for cleanup in close() (M4)
        self._connections: list[sqlite3.Connection] = []
        self._connections_lock = threading.Lock()
        self._closed = False
        self._last_integrity_check: float = time.monotonic()
        self._integrity_check_interval: float = 3600.0  # 1 hour
        self._integrity_lock = threading.Lock()
        # Account binding. Every queued / dead-lettered row is tagged with the
        # account signed in when it was recorded and is only ever handed out
        # for delivery while that same account is bound. The queue used to be
        # one per MACHINE: a laptop handed to a new person drained the previous
        # person's backlog under the new person's token, as their hours.
        # _state_lock makes "rebind + put the new token live" (bind_account's
        # `activate`) one step as seen by SyncEngine's egress snapshot, which
        # reads (account, owner_since, credential generation) under it. Held
        # only for that step and the snapshot — NEVER across network I/O.
        self._state_lock = threading.Lock()
        self._account: Optional[str] = None
        self._owner_since: Optional[datetime] = None
        self._init_db()
        self._load_owner()

    def _get_connection(self) -> sqlite3.Connection:
        """Get thread-local database connection.

        Recreates the connection if the queue was closed and reopened,
        or if this thread's handle was closed by close().

        The liveness probe runs outside the lock to avoid blocking other
        threads during I/O. Connection creation and registration happen
        under the lock with a second _closed check to prevent races.
        """
        # Fast path: check existing connection outside the lock
        with self._connections_lock:
            if self._closed:
                raise sqlite3.ProgrammingError("OfflineQueue has been closed")
            existing = getattr(self._local, "connection", None)

        if existing is not None:
            try:
                existing.execute("SELECT 1")
                return existing
            except (sqlite3.ProgrammingError, sqlite3.OperationalError):
                # Stale connection — will create a new one below
                if hasattr(self._local, "connection"):
                    del self._local.connection

        # Create connection outside the lock to avoid blocking other threads
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row

        with self._connections_lock:
            if self._closed:
                conn.close()
                raise sqlite3.ProgrammingError("OfflineQueue has been closed")
            self._connections.append(conn)
            self._local.connection = conn
        return self._local.connection

    @contextmanager
    def _cursor(self, *, immediate: bool = False) -> Iterator[sqlite3.Cursor]:
        """Context manager for database cursor.

        ``immediate=True`` opens the transaction with ``BEGIN IMMEDIATE`` BEFORE
        the first statement runs. Required for every read-then-write sequence
        that claims atomicity, because pysqlite's implicit transaction does not
        begin until the first DML statement — so a ``SELECT`` that CHOOSES the
        rows a later ``INSERT``/``DELETE`` acts on runs in autocommit, outside
        the transaction, and is not protected by it.

        Connections are per-thread here, so two threads reach the same file with
        two connections and can both read the same rows before either writes.
        That is reachable in production, not theoretical:
        ``main._acquire_sync_slot`` abandons a wedged cycle after 420s and starts
        a fresh ``_do_sync`` while the zombie thread is still inside
        ``_process_queue``.

        This does not add a new way to fail. Every caller that needs it already
        had to take the same write lock for its ``INSERT``; ``BEGIN IMMEDIATE``
        only takes it earlier, so the contention window shrinks rather than
        grows. A conflicting writer blocks for the connection's busy timeout
        exactly as it did before.
        """
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            if immediate:
                cursor.execute("BEGIN IMMEDIATE")
            yield cursor
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.close()

    def _init_db(self) -> None:
        """Initialize the database schema."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        # Integrity check — reset on corruption (close connection even on failure)
        try:
            with sqlite3.connect(str(self.db_path)) as conn:
                result = conn.execute("PRAGMA integrity_check").fetchone()
                if result[0] != "ok":
                    logger.error(f"SQLite integrity check failed: {result[0]} — resetting database")
                    backup = self.db_path.with_suffix(".db.corrupt")
                    self.db_path.rename(backup)
        except sqlite3.DatabaseError as e:
            logger.error(f"SQLite corruption detected: {e} — resetting database")
            backup = self.db_path.with_suffix(".db.corrupt")
            try:
                self.db_path.rename(backup)
            except OSError:
                self.db_path.unlink(missing_ok=True)

        with self._cursor() as cursor:
            # Enable WAL mode for crash resilience
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS queued_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_data TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    retry_count INTEGER DEFAULT 0,
                    last_error TEXT
                )
                """
            )
            # Additive migration for queues created before this column existed.
            # The reason a batch was REJECTED has to be recorded when the send
            # fails and read when the event is finally dropped, and those happen
            # on different sync cycles — remove_failed runs at the top of
            # _process_queue, decoupled from the batch that failed. Nullable and
            # unread by delivery, so an agent that downgrades still works.
            cols = {r[1] for r in cursor.execute("PRAGMA table_info(queued_events)")}
            if "last_error" not in cols:
                cursor.execute("ALTER TABLE queued_events ADD COLUMN last_error TEXT")
            cursor.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_created_at ON queued_events(created_at)
                """
            )

            # Dead-letter table: events that exhausted their retries are MOVED
            # here rather than hard-deleted. An event only reaches the retry
            # ceiling on a DEFINITIVE 4xx (transient 5xx/timeout deliberately
            # don't increment), which can still be real aw-watcher-afk /
            # aw-watcher-input activity — so a blind DELETE was permanent data
            # loss. Preserving event_data (plus bucket_id, timestamps,
            # retry_count, and dropped_at/last_error) keeps the activity
            # inspectable and replayable instead of gone.
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS dead_letter_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    original_id INTEGER,
                    event_data TEXT NOT NULL,
                    bucket_id TEXT,
                    created_at TEXT NOT NULL,
                    retry_count INTEGER,
                    last_error TEXT,
                    dropped_at TEXT NOT NULL,
                    terminal INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            # Additive migration. `terminal` marks a row the server can never
            # accept again, so the replay can exclude it from its candidate
            # ordering instead of re-examining it every cycle forever. Marking
            # rather than DELETING is deliberate: a mis-marked row costs a
            # missed replay, a wrongly-deleted one costs the activity.
            dl_cols = {r[1] for r in cursor.execute(
                "PRAGMA table_info(dead_letter_events)")}
            if "terminal" not in dl_cols:
                cursor.execute(
                    "ALTER TABLE dead_letter_events "
                    "ADD COLUMN terminal INTEGER NOT NULL DEFAULT 0"
                )
            cursor.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_dead_letter_dropped_at
                ON dead_letter_events(dropped_at)
                """
            )

            # Additive migration: the account that recorded each row (see
            # bind_account). Rows written before this column existed stay NULL
            # ("legacy") and are settled exactly once, by the first bind after
            # the upgrade. Nullable, so a downgraded agent still works.
            if "account" not in cols:
                cursor.execute("ALTER TABLE queued_events ADD COLUMN account TEXT")
            if "account" not in dl_cols:
                cursor.execute(
                    "ALTER TABLE dead_letter_events ADD COLUMN account TEXT")
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS queue_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
                """
            )

            # Also track sync checkpoints
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS sync_checkpoints (
                    bucket_id TEXT PRIMARY KEY,
                    last_event_id INTEGER,
                    last_timestamp TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )

            # App category mappings (synced from server, user-overridable)
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS app_categories (
                    app_name TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'server',
                    updated_at TEXT NOT NULL
                )
                """
            )

            # Per-event counted active-seconds, persisted so the in-memory
            # time-dedup cache survives a restart. Without this, a restart
            # (or the start-of-day backlog reconcile that re-fetches the whole
            # day) re-counts already-counted events into the local daily total,
            # inflating the tray's "active time". Keyed by (bucket_id, event_id);
            # `day` scopes load/prune to the local day the time belongs to.
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS counted_time (
                    bucket_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    day TEXT NOT NULL,
                    counted_seconds REAL NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (bucket_id, event_id)
                )
                """
            )
            cursor.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_counted_time_day ON counted_time(day)
                """
            )

    def check_integrity(self) -> bool:
        """Run periodic SQLite integrity check (N2).

        Returns True if database is healthy, False if corruption detected.
        Automatically resets the database on corruption.
        """
        with self._integrity_lock:
            now = time.monotonic()
            if now - self._last_integrity_check < self._integrity_check_interval:
                return True
            # Claim the slot immediately to prevent concurrent threads from
            # also passing the threshold and running duplicate checks.
            self._last_integrity_check = now
        try:
            with self._cursor() as cursor:
                cursor.execute("PRAGMA quick_check")
                result = cursor.fetchone()
                if result[0] != "ok":
                    logger.error(f"SQLite quick_check failed: {result[0]}")
                    with self._integrity_lock:
                        self._last_integrity_check = 0.0  # reset so next call retries
                    return False
            return True
        except sqlite3.DatabaseError as e:
            logger.error(f"SQLite integrity check error: {e}")
            with self._integrity_lock:
                self._last_integrity_check = 0.0  # reset so next call retries
            return False

    # Account binding ------------------------------------------------------

    _META_OWNER = "owner_account"
    _META_OWNER_SINCE = "owner_since"
    _META_LEGACY_RESOLVED = "legacy_resolved"

    def _load_owner(self) -> None:
        """Restore the bound account across a restart, so rows recorded before
        the session is restored are still tagged with their owner."""
        with self._cursor() as cursor:
            cursor.execute("SELECT key, value FROM queue_meta")
            meta = {row[0]: row[1] for row in cursor.fetchall()}
        self._account = normalize_account(meta.get(self._META_OWNER))
        since = meta.get(self._META_OWNER_SINCE)
        self._owner_since = _parse_timestamp(since) if since else None

    @property
    def account(self) -> Optional[str]:
        """The account rows are currently recorded for and delivered under."""
        return self._account

    @property
    def owner_since(self) -> Optional[datetime]:
        """When the bound account took over this machine, or None when it has
        no predecessor here (or it predates this field). ActivityWatch data
        older than this was recorded by someone else and must not be fetched
        for upload (SyncEngine reads it)."""
        return self._owner_since

    def get_meta(self, key: str) -> Optional[str]:
        """One value from ``queue_meta``, or None."""
        with self._cursor() as cursor:
            cursor.execute("SELECT value FROM queue_meta WHERE key = ?", (key,))
            row = cursor.fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        """Write one ``queue_meta`` value (upsert)."""
        with self._cursor() as cursor:
            cursor.execute(
                "INSERT INTO queue_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    @contextmanager
    def state_lock(self) -> Iterator[None]:
        """Held by SyncEngine only while taking its egress snapshot (account,
        owner_since and the HTTP client's credential generation), so the
        snapshot can never pair one account with another account's token.
        Never hold it across network I/O."""
        with self._state_lock:
            yield

    def bind_account(
        self,
        account: Optional[str],
        *,
        restored_session: bool,
        activate: Optional[Callable[[], None]] = None,
        now: Optional[datetime] = None,
    ) -> dict:
        """Bind the queue to the account that is about to sign in.

        MUST run before that account's token is handed to the HTTP client:
        from the moment it returns, the queue hands out only this account's
        rows. Every row recorded under any other account is DROPPED, from the
        live queue and the dead-letter table alike, and the count is logged.
        Dropped rather than quarantined: the rows can never be delivered under
        their owner's token from here (the device has changed hands), and
        keeping them would leave the previous person's window titles on the
        next person's laptop.

        Legacy rows (written before rows carried an account) are settled once,
        on the first bind after the upgrade:
        - ``restored_session=True``: the session restored from the keychain is
          the one that was signed in when the agent upgraded, so the legacy
          backlog is its own. Claimed and delivered.
        - otherwise (a fresh sign-in with no session to restore): whoever
          recorded the backlog is unknowable, so it is dropped with a count.

        A SWITCH is "the signing-in account differs from the one bound here"
        (or, on the first bind after the upgrade, a sign-in with no session to
        restore). The same person signing in again, however they got there (a
        keychain macOS stopped letting us read, an expired token), is not a
        switch: nothing is dropped and nothing is moved. A switch moves every
        ActivityWatch checkpoint up to ``now`` and records ``owner_since``;
        SyncEngine drops or clips anything that starts before it, at egress.

        ``activate`` (LoginManager: put the new token live) runs under the
        same state lock as the rebinding, after it commits, so no egress
        snapshot can pair the new account with the old token or vice versa.
        No in-flight send is waited for: a batch prepared under the previous
        credentials is refused before egress (expected_generation), and its
        rows are refused re-entry by enqueue's owner check.
        """
        account = normalize_account(account)
        now = now or datetime.now(timezone.utc)
        with self._state_lock:
            result = self._bind_account_locked(account, restored_session, now)
            if activate is not None:
                activate()
        self._log_bind(result, now)
        return result

    def _bind_account_locked(
        self, account: Optional[str], restored_session: bool, now: datetime
    ) -> dict:
        result = {
            "dropped_queued": 0, "dropped_dead_letter": 0,
            "claimed_legacy": 0, "dropped_legacy_queued": 0,
            "dropped_legacy_dead_letter": 0, "switched": False,
        }
        with self._cursor(immediate=True) as cursor:
            cursor.execute("SELECT key, value FROM queue_meta")
            meta = {row[0]: row[1] for row in cursor.fetchall()}
            first_bind = meta.get(self._META_LEGACY_RESOLVED) != "1"
            previous = normalize_account(meta.get(self._META_OWNER))

            if first_bind:
                if restored_session:
                    for table in ("queued_events", "dead_letter_events"):
                        cursor.execute(
                            f"UPDATE {table} SET account = ? WHERE account IS NULL",
                            (account,),
                        )
                        result["claimed_legacy"] += max(cursor.rowcount, 0)
                else:
                    cursor.execute("DELETE FROM queued_events WHERE account IS NULL")
                    result["dropped_legacy_queued"] = max(cursor.rowcount, 0)
                    cursor.execute(
                        "DELETE FROM dead_letter_events WHERE account IS NULL")
                    result["dropped_legacy_dead_letter"] = max(cursor.rowcount, 0)
                # An upgrade with a session to restore keeps today's backlog
                # (it is that session's); a fresh sign-in cannot vouch for it.
                switched = not restored_session
            else:
                switched = previous != account

            # `IS NOT` so NULL compares as a value: an untagged row is never
            # delivered under a named account once the legacy rule has run.
            cursor.execute(
                "DELETE FROM queued_events WHERE account IS NOT ?", (account,))
            result["dropped_queued"] = max(cursor.rowcount, 0)
            cursor.execute(
                "DELETE FROM dead_letter_events WHERE account IS NOT ?", (account,))
            result["dropped_dead_letter"] = max(cursor.rowcount, 0)

            owner_since = self._owner_since
            if switched:
                owner_since = now
                cursor.execute(
                    "UPDATE sync_checkpoints SET last_timestamp = ?, updated_at = ? "
                    "WHERE last_timestamp < ?",
                    (now.isoformat(), now.isoformat(), now.isoformat()),
                )
            cursor.executemany(
                "INSERT INTO queue_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                [
                    (self._META_OWNER, account),
                    (self._META_OWNER_SINCE,
                     owner_since.isoformat() if owner_since else None),
                    (self._META_LEGACY_RESOLVED, "1"),
                ],
            )
            # Set INSIDE the write transaction: enqueue reads the tag inside
            # its own BEGIN IMMEDIATE, so it sees either the old binding (and
            # its rows were just deleted) or the new one, never a mix.
            self._account = account
            self._owner_since = owner_since
            result["switched"] = switched
        return result

    def _log_bind(self, result: dict, now: datetime) -> None:
        if result["claimed_legacy"]:
            logger.info(
                "[queue] %d untagged pre-upgrade event(s) assigned to the "
                "restored session's account", result["claimed_legacy"],
            )
        if result["dropped_legacy_queued"] or result["dropped_legacy_dead_letter"]:
            logger.warning(
                "[queue] Dropped %d queued and %d dead-lettered untagged "
                "pre-upgrade event(s): no session was restored, so whoever "
                "recorded them is unknown and they must not upload as this "
                "account's time",
                result["dropped_legacy_queued"], result["dropped_legacy_dead_letter"],
            )
        if result["dropped_queued"] or result["dropped_dead_letter"]:
            logger.warning(
                "[queue] Dropped %d queued and %d dead-lettered event(s) recorded "
                "under another account on this machine — they must never upload "
                "under the account now signing in",
                result["dropped_queued"], result["dropped_dead_letter"],
            )
        if result["switched"]:
            logger.info(
                "[queue] Account changed on this machine; ActivityWatch data "
                "before %s will not be uploaded", now.isoformat(),
            )

    def _owner_check(self, account: object, what: str) -> tuple[bool, Optional[str]]:
        """THE owner rule for enqueue, dequeue and dead-letter replay: a caller
        naming an account (SyncEngine's egress snapshot) is served only while
        that account is still the bound one. Returns (owned, bound account);
        a refusal is logged. Call it inside the operation's transaction, so the
        binding cannot change before the rows are touched."""
        bound = self._account
        if account is _BOUND or normalize_account(account) == bound:
            return True, bound
        logger.warning(
            "[queue] Refused %s: recorded under another account than the one "
            "now signed in on this machine", what,
        )
        return False, bound

    def enqueue(self, events: list[dict], *, account: object = _BOUND) -> int:
        """Add events to the queue.

        Args:
            events: List of event dictionaries
            account: The account the events were recorded under (SyncEngine
                passes its egress snapshot's). If that is no longer the bound
                account, the events are REFUSED — dropped with a logged count —
                never re-tagged as the account that is signed in now.

        Returns:
            Number of events added
        """
        if not events:
            return 0

        # If batch is larger than max_size, only keep newest events
        if len(events) > self.max_size:
            events = events[-self.max_size:]
            logger.warning(f"Batch larger than max_size, truncated to {len(events)} events")

        now = datetime.now(timezone.utc).isoformat()
        with self._cursor(immediate=True) as cursor:
            # Owner check FIRST, before eviction can make room for rows that
            # are about to be refused.
            # Read inside the BEGIN IMMEDIATE transaction: bind_account swaps
            # the binding inside its own, so this tag is never stale.
            owned, account = self._owner_check(account, f"{len(events)} event(s)")
            if not owned:
                return 0
            # Atomic: check size + evict + insert in a single transaction.
            # immediate=True is what makes that claim TRUE — the COUNT decides
            # how many rows to evict, so it has to be inside the transaction the
            # eviction runs in. Without it two concurrent enqueues both read the
            # same count, both decide there is room, and the queue overshoots
            # max_size.
            cursor.execute("SELECT COUNT(*) FROM queued_events")
            current_size = cursor.fetchone()[0]
            if current_size + len(events) > self.max_size:
                to_remove = current_size + len(events) - self.max_size
                cursor.execute(
                    """
                    DELETE FROM queued_events
                    WHERE id IN (
                        SELECT id FROM queued_events
                        ORDER BY created_at ASC
                        LIMIT ?
                    )
                    """,
                    (to_remove,),
                )
                logger.warning(f"Queue full, removed {to_remove} oldest events")

            count = len(events)
            cursor.executemany(
                """
                INSERT INTO queued_events (event_data, created_at, account)
                VALUES (?, ?, ?)
                """,
                [(json.dumps(e), now, account) for e in events],
            )
            return count

    def dequeue(
        self, batch_size: int = 100, max_retries: int = 5, *, account: object = _BOUND
    ) -> list[QueuedEvent]:
        """Get a batch of events from the queue (oldest first).

        Skips events that have exceeded max_retries (N7).

        Args:
            batch_size: Maximum number of events to return
            max_retries: Skip events with retry_count >= this value

        Returns:
            List of QueuedEvent objects
        """
        # Periodic integrity check (N2)
        if not self.check_integrity():
            logger.error("[queue] Skipping dequeue due to integrity failure")
            return []
        with self._cursor() as cursor:
            owned, account = self._owner_check(account, "dequeue")
            if not owned:
                return []
            cursor.execute(
                """
                SELECT id, event_data, created_at, retry_count, last_error
                FROM queued_events
                WHERE retry_count < ? AND account IS ?
                ORDER BY created_at ASC
                LIMIT ?
                """,
                # Only the bound account's rows are ever handed out for
                # delivery (bind_account drops the rest; this is the second
                # wall, at the read every send starts from).
                (max_retries, account, batch_size),
            )
            rows = cursor.fetchall()
            result: list[QueuedEvent] = []
            corrupt_ids: list[int] = []
            for row in rows:
                event = QueuedEvent.from_row(tuple(row))
                if event is None:
                    # Corrupt JSON: schedule for removal so it doesn't
                    # permanently shrink every future dequeue batch.
                    # Without this, retry_count never increments for these
                    # rows (only dequeued events go through increment_retry),
                    # so remove_failed never sees them and expire_old is the
                    # only cleanup path (up to 30 days later).
                    corrupt_ids.append(row[0])
                else:
                    result.append(event)
            if corrupt_ids:
                placeholders = ",".join("?" * len(corrupt_ids))
                cursor.execute(
                    f"DELETE FROM queued_events WHERE id IN ({placeholders})",
                    corrupt_ids,
                )
                logger.warning(
                    "[queue] Removed %d corrupt event row(s) during dequeue",
                    len(corrupt_ids),
                )
            return result

    def remove(self, event_ids: list[int]) -> int:
        """Remove events from the queue.

        Args:
            event_ids: List of event IDs to remove

        Returns:
            Number of events removed
        """
        if not event_ids:
            return 0

        with self._cursor() as cursor:
            placeholders = ",".join("?" * len(event_ids))
            cursor.execute(
                f"""
                DELETE FROM queued_events
                WHERE id IN ({placeholders})
                """,
                event_ids,
            )
            return cursor.rowcount

    def increment_retry(
        self, event_ids: list[int], last_error: Optional[str] = None
    ) -> None:
        """Increment retry count for events, recording WHY the send failed.

        Args:
            event_ids: List of event IDs to update
            last_error: The server's own rejection text, when it gave one. Only
                written when supplied, so a later reason-less failure cannot
                erase a definitive 4xx we already captured — the drop happens
                cycles later and that string is the only evidence of the cause.
                Truncated at the WRITE: this is unbounded server-controlled
                text (http_client passes the response body's "message"
                through verbatim) landing on every event in a failing batch,
                and the queue holds up to max_size of them.
        """
        if not event_ids:
            return
        if last_error is not None:
            full = str(last_error)
            last_error = full[:_MAX_LAST_ERROR_CHARS]
            if was_rejected_too_new(full) and not was_rejected_too_new(last_error):
                # The cap must never cut off the too_new marker (a long
                # multi-reason summary can name it late): the clock check
                # reads it (#336). Kept right after any clock-at-refusal mark.
                last_error = compose_too_new_reason(
                    *split_refusal_mark(full)
                )[:_MAX_LAST_ERROR_CHARS]

        # IMMEDIATE: the sticky-marker branch below reads each row's reason
        # and writes it back; nothing may change it in between.
        with self._cursor(immediate=True) as cursor:
            placeholders = ",".join("?" * len(event_ids))
            if last_error is None:
                cursor.execute(
                    f"""
                    UPDATE queued_events
                    SET retry_count = retry_count + 1
                    WHERE id IN ({placeholders})
                    """,
                    event_ids,
                )
            elif was_rejected_too_new(last_error):
                # A new too_new refusal replaces the old reason whole, its
                # clock-at-refusal mark included (or the lack of one).
                cursor.execute(
                    f"""
                    UPDATE queued_events
                    SET retry_count = retry_count + 1, last_error = ?
                    WHERE id IN ({placeholders})
                    """,
                    [last_error, *event_ids],
                )
            else:
                # A row the server once refused as dated in the future keeps
                # that marker, AND the clock setting the refusal happened
                # under (clock_skew.parse_refusal_mark), through later,
                # different failures: the clock check reads both (#336), and
                # losing the marker would send the event on its wrong date.
                # Per row, because each row's mark is its own.
                cursor.execute(
                    f"SELECT id, last_error FROM queued_events WHERE id IN ({placeholders})",
                    event_ids,
                )
                updates = []
                for row_id, old in cursor.fetchall():
                    new = last_error
                    if was_rejected_too_new(old):
                        mark, _ = split_refusal_mark(old)
                        new = compose_too_new_reason(mark, last_error)[:_MAX_LAST_ERROR_CHARS]
                    updates.append((new, row_id))
                cursor.executemany(
                    "UPDATE queued_events SET retry_count = retry_count + 1, "
                    "last_error = ? WHERE id = ?",
                    updates,
                )

    def failed_event_summary(
        self,
        max_retries: int = 5,
        *,
        now: Optional[datetime] = None,
        stale_after_days: int = EVENT_RETENTION_DAYS,
        clock_guard: Optional[Callable[[object, Optional[str]], ClockDecision]] = None,
    ) -> dict:
        """Summarize events at/over the retry ceiling that remove_failed() is
        about to drop. Read-only — does NOT delete.

        Dropping queued events is normally permanent data loss, but not every
        drop is real loss: the server legitimately rejects events that are
        unstorable BY NATURE — older than its retention window (``stale_after_days``,
        the >7d-stale rule) or carrying no ``bucket_id`` (nowhere to route them).
        Those exhaust their retries and get flushed, which is benign. We classify
        each so the caller can warn only on genuine loss (recent + bucketed) and
        log the benign flushes quietly instead of paging ops.

        Returns {count, bucket_ids, oldest, newest, real_loss_count,
        unstorable_count, last_errors} — all zero/empty when clean.

        ``last_errors`` is the sorted set of DISTINCT rejection texts recorded
        by ``increment_retry``, so ``_report_dropped_events`` can name the
        CAUSE rather than only the count. A set rather than one string because
        a single drop cycle routinely carries events from several batches with
        several different rejections, and reporting one of them as "the" cause
        answers the malformed-vs-receiving-side question wrongly and
        confidently.

        ``now`` is injectable for deterministic tests (defaults to UTC now).
        """
        now = now or datetime.now(timezone.utc)
        stale_cutoff = now - timedelta(days=stale_after_days)

        with self._cursor() as cursor:
            cursor.execute(
                "SELECT event_data, last_error FROM queued_events "
                "WHERE retry_count >= ?",
                (max_retries,),
            )
            rows = cursor.fetchall()

        bucket_ids: set[str] = set()
        timestamps: list[str] = []
        real_loss = 0
        unstorable = 0
        # Every DISTINCT reason, not one row's. The predicate here is
        # ``retry_count >= max_retries`` over the WHOLE table, so these rows
        # accumulate across many batches and many cycles — they do NOT share a
        # rejection. There is also no ORDER BY and nothing records WHEN a reason
        # was written, so "the newest" is not computable from what is stored;
        # picking one row's string reports a confident wrong cause for the rest.
        reasons: set[str] = set()
        for row in rows:
            if row[1]:
                reasons.add(str(row[1]))
            try:
                ev = json.loads(row[0])
            except (json.JSONDecodeError, TypeError):
                # Can't even parse it → it could never be stored. Benign flush.
                unstorable += 1
                continue
            bid = ev.get("bucket_id")
            if bid:
                bucket_ids.add(str(bid))
            ts = ev.get("timestamp")
            if ts:
                timestamps.append(str(ts))
            # A drop is real loss only if the event was actually storable — same
            # classifier the eviction path uses, so the two never disagree.
            if storable_after_clock_correction(
                ev, row[1], stale_cutoff=stale_cutoff, clock_guard=clock_guard,
            )[0]:
                real_loss += 1
            else:
                unstorable += 1
        timestamps.sort()
        return {
            "count": len(rows),
            "bucket_ids": sorted(bucket_ids),
            "oldest": timestamps[0] if timestamps else None,
            "newest": timestamps[-1] if timestamps else None,
            "real_loss_count": real_loss,
            "unstorable_count": unstorable,
            "last_errors": sorted(reasons),
        }

    @staticmethod
    def _timestamp_within(ts: Optional[str], cutoff: datetime) -> bool:
        """Retained thin wrapper over the module-level ``_timestamp_within`` for
        callers/tests that reach for it on the class."""
        return _timestamp_within(ts, cutoff)

    def remove_failed(
        self,
        max_retries: int = 5,
        *,
        last_error: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> int:
        """Move events that have exceeded max retries to the dead-letter table.

        Previously this HARD-DELETED exhausted events, permanently losing real
        activity that hit a definitive 4xx (transient 5xx/timeout don't increment
        retry_count, so anything here is a genuine rejection — but still real
        aw-watcher-afk / aw-watcher-input data worth keeping). Now each row is
        MOVED to ``dead_letter_events`` with its event_data, bucket_id (parsed
        out for queryability), created_at, retry_count, an optional last_error,
        and a dropped_at stamp — nothing is silently lost.

        The selecting SELECT, the INSERT and the matching DELETE all run inside
        the SAME ``BEGIN IMMEDIATE`` ``_cursor()`` transaction (committed
        atomically on exit), so a crash can never both drop the events from the
        queue AND fail to record the dead letter. The DELETE targets the exact
        ids that were moved (not the ``>= max_retries`` predicate) so a
        concurrent writer that pushes another event over the ceiling between the
        SELECT and the DELETE can't have it deleted without first being
        dead-lettered.

        ``immediate=True`` is load-bearing for the same reason as in
        ``requeue_storable_dead_letter``: pysqlite opens the implicit
        transaction at the first DML, so the SELECT that CHOOSES the rows used
        to run in autocommit. Two threads then both selected the same event and
        wrote TWO dead-letter rows for it — and the replay resurrects both, so
        the same billable span is delivered twice.

        Args:
            max_retries: Maximum retry attempts
            last_error: Optional context recorded on each dead-lettered row
            now: Injectable clock for deterministic tests (defaults to UTC now),
                matching ``evict_unstorable`` and ``requeue_storable_dead_letter``.
                Load-bearing, not a convenience: ``dropped_at`` is the column the
                replay's cooldown filters on (``WHERE dropped_at <= cutoff``).
                Stamping it from the real clock while a caller injects ``now``
                into the reader makes the two drift apart the moment wall-clock
                passes the fixture's date — every dead-lettered row then sorts
                AFTER the cutoff, the replay selects nothing, and the failure
                looks like a broken feature rather than a stale fixture.

        Returns:
            Number of events moved out of the queue
        """
        now = (now or datetime.now(timezone.utc)).isoformat()
        with self._cursor(immediate=True) as cursor:
            cursor.execute(
                """
                SELECT id, event_data, created_at, retry_count, last_error,
                       account
                FROM queued_events
                WHERE retry_count >= ?
                """,
                (max_retries,),
            )
            rows = cursor.fetchall()
            if not rows:
                return 0

            # The server's own words win over the agent's generic string.
            # "exceeded max retries (5); definitive rejection" describes what
            # WE did, never why the server refused — and that distinction is
            # the whole difference between a malformed event and a
            # receiving-side change, which have opposite fixes.
            self._move_rows_to_dead_letter(
                cursor, rows, lambda row: row[4] or last_error, now, terminal=False
            )
            count = cursor.rowcount
            if count > 0:
                logger.warning(
                    "Moved %d event(s) that exceeded max retries to "
                    "dead_letter_events",
                    count,
                )
            return count

    @staticmethod
    def _move_rows_to_dead_letter(
        cursor, rows, reason_for: Callable, dropped_at: str, *, terminal: bool
    ) -> None:
        """THE move of queued rows into ``dead_letter_events``, inside the
        caller's ``BEGIN IMMEDIATE`` transaction (the SELECT that chose
        ``rows`` must be in the same one, so a row is moved exactly once).

        ``rows`` are ``(id, event_data, created_at, retry_count, last_error,
        account)``; ``reason_for(row)`` gives the stored ``last_error``. The
        caller reads ``cursor.rowcount`` afterwards for the number moved.
        """
        dead_rows = []
        for row in rows:
            bucket_id = None
            try:
                parsed = json.loads(row[1])
                if isinstance(parsed, dict):
                    bucket_id = parsed.get("bucket_id")
            except (json.JSONDecodeError, TypeError):
                # Keep the raw event_data regardless; only the queryable
                # bucket_id column is left NULL for an unparseable payload.
                bucket_id = None
            dead_rows.append((
                row[0], row[1], bucket_id, row[2], row[3], reason_for(row),
                dropped_at, row[5], 1 if terminal else 0,
            ))
        cursor.executemany(
            """
            INSERT INTO dead_letter_events
                (original_id, event_data, bucket_id, created_at,
                 retry_count, last_error, dropped_at, account, terminal)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            dead_rows,
        )
        ids = [row[0] for row in rows]
        placeholders = ",".join("?" * len(ids))
        cursor.execute(
            f"DELETE FROM queued_events WHERE id IN ({placeholders})", ids
        )

    def hold_queued(
        self, reasons: dict[int, str], *, now: Optional[datetime] = None
    ) -> int:
        """MOVE queued rows to ``dead_letter_events`` marked TERMINAL, each with
        its reason, so they are kept but never replayed (#336).

        For events whose true time cannot be established (recorded under a
        wrong computer clock with no measured offset to correct them by).
        Replaying one would credit the time to whatever day its wrong
        timestamp names; holding it costs the time but keeps it visible in
        ``dead_letter_count`` and inspectable in the table.

        SELECT, INSERT and DELETE run in one ``BEGIN IMMEDIATE`` transaction,
        like ``remove_failed``, so a row is moved exactly once.
        """
        if not reasons:
            return 0
        now_iso = (now or datetime.now(timezone.utc)).isoformat()
        ids = list(reasons)
        with self._cursor(immediate=True) as cursor:
            placeholders = ",".join("?" * len(ids))
            cursor.execute(
                f"""
                SELECT id, event_data, created_at, retry_count, last_error, account
                FROM queued_events WHERE id IN ({placeholders})
                """,
                ids,
            )
            rows = cursor.fetchall()
            if not rows:
                return 0
            self._move_rows_to_dead_letter(
                cursor, rows,
                lambda row: clock_held_reason(reasons[row[0]], row[4]),
                now_iso, terminal=True,
            )
            count = cursor.rowcount
        if count:
            logger.warning(
                "Held %d queued event(s) recorded under a wrong computer clock: "
                "true time unknown, kept in dead_letter_events and never replayed",
                count,
            )
        return count

    def evict_unstorable(
        self,
        *,
        now: Optional[datetime] = None,
        stale_after_days: int = EVENT_RETENTION_DAYS,
        last_error: Optional[str] = None,
        clock_guard: Optional[Callable[[object, Optional[str]], ClockDecision]] = None,
    ) -> dict:
        """Move events the server can NEVER accept out of the active queue and
        into ``dead_letter_events`` BEFORE they are batched with storable events.

        "Unstorable" is the SAME classification (``is_event_storable``) that
        ``failed_event_summary`` and ``SyncEngine._batch_has_storable_activity``
        use: an event with no ``bucket_id`` (nowhere to route it), a ``timestamp``
        already past the server's retention window (``stale_after_days``), or a
        ``duration`` outside the server's accepted 0..MAX bounds (an over-long
        weekend-suspend span 4xx's the whole batch). The only change is WHEN it's
        applied — proactively, up front — instead of only at the retry ceiling
        after the damage is done.

        Why up front: ``dequeue`` returns events oldest-first, so an unstorable
        event sits at the queue head and is batched with storable events behind
        it. The server 4xx-rejects the whole batch on account of the unstorable
        "poison", and ``_process_queue``'s whole-batch retry bump then increments
        EVERY event in the batch — the storable ones in lockstep with the poison.
        After ``max_retries`` cycles the storable events cross the ceiling and are
        dropped as "real lost activity" (the 2026-07 warnings: N real
        aw-watcher-input/window events dropped alongside "M other unstorable").
        Evicting the unstorable events first keeps every batch storable-only.

        Storable events (``bucket_id`` present AND timestamp within retention) are
        NEVER touched — a transient outage still holds them for retry. Each evicted
        row is MOVED (not hard-deleted) to ``dead_letter_events`` in one
        transaction, so nothing is silently lost.

        Returns a summary shaped like ``failed_event_summary`` so the caller can
        report it through the same path: ``{count, bucket_ids, oldest, newest,
        real_loss_count, unstorable_count}``. Bucketless / past-retention
        evictions are benign flushes (``unstorable``); a recent, routable event
        evicted here can only be over-long-duration — real activity the server
        rejected for size — so it counts as ``real_loss`` and the caller warns.
        All zero/empty when the queue holds nothing unstorable.

        ``clock_guard`` (#336): age is judged at the time the row will be sent
        (see ``storable_after_clock_correction``), so a row the clock ledger
        will CORRECT is not evicted for the age of its wrong recorded time.

        ``now`` is injectable for deterministic tests (defaults to UTC now).
        """
        now = now or datetime.now(timezone.utc)
        stale_cutoff = now - timedelta(days=stale_after_days)
        dropped_at = now.isoformat()

        empty = {
            "count": 0,
            "bucket_ids": [],
            "oldest": None,
            "newest": None,
            "real_loss_count": 0,
            "unstorable_count": 0,
        }

        # immediate=True: same shape as remove_failed — the SELECT chooses which
        # rows get MOVED, so it belongs inside the write transaction. Two
        # concurrent evictions would otherwise both select the same event and
        # write it to dead_letter twice.
        with self._cursor(immediate=True) as cursor:
            cursor.execute(
                "SELECT id, event_data, created_at, retry_count, last_error, "
                "account FROM queued_events"
            )
            rows = cursor.fetchall()
            if not rows:
                return empty

            dead_rows = []
            evict_ids: list[int] = []
            bucket_ids: set[str] = set()
            timestamps: list[str] = []
            real_loss = 0
            unstorable = 0
            for row in rows:
                rid, raw, created_at, retry_count = row[0], row[1], row[2], row[3]
                # A reason already recorded against this row (a real 4xx the
                # server gave) outranks the eviction's generic string. Without
                # this an event that took a definitive rejection and LATER aged
                # past retention is dead-lettered as "unstorable — evicted",
                # silently overwriting the only evidence of why it failed.
                row_error = row[4]
                ev = None
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        ev = parsed
                except (json.JSONDecodeError, TypeError):
                    # Unparseable payload → can never be stored → evict it.
                    ev = None
                # A DEFER row (not ``settled``) is still evicted on its
                # recorded age: eviction is reversible for the account that
                # recorded it (the row moves to the dead-letter table and the
                # replay, which never marks an unsettled row terminal, brings
                # it back once the clock is confirmed), and keeping a
                # 7-day-old row at the queue head would poison every batch it
                # rides in. Like every dead-letter row, it does not survive a
                # sign-in to a DIFFERENT account (bind_account discards them).
                storable, judged, _settled, now_shift, _decision = (
                    storable_after_clock_correction(
                        ev, row_error, stale_cutoff=stale_cutoff,
                        clock_guard=clock_guard,
                    )
                )
                if storable:
                    continue
                bucket_id = ev.get("bucket_id") if ev else None
                ts = ev.get("timestamp") if ev else None
                # The loss/benign split below reads the age of the event AS
                # JUDGED (corrected when the ledger corrects it), the same
                # time the eviction decision used.
                judged_ts = judged.get("timestamp") if isinstance(judged, dict) else None
                evict_ids.append(rid)
                if bucket_id:
                    bucket_ids.add(str(bucket_id))
                if ts:
                    timestamps.append(str(ts))
                # A recent, routable event reaching eviction can ONLY be failing
                # the duration bound (bucketless / past-retention are the benign
                # flushes). That's real recent activity the server rejected purely
                # for size — e.g. a >24h private_time span whose loss overbills the
                # window via trailing-grace — so surface it as loss (warning),
                # never a quiet "benign flush" info log.
                if bool(bucket_id) and _timestamp_within(
                    judged_ts, stale_cutoff + now_shift
                ):
                    real_loss += 1
                else:
                    unstorable += 1
                dead_rows.append(
                    (rid, raw, bucket_id, created_at, retry_count,
                     row_error or last_error, dropped_at, row[5])
                )

            if not evict_ids:
                return empty

            cursor.executemany(
                """
                INSERT INTO dead_letter_events
                    (original_id, event_data, bucket_id, created_at,
                     retry_count, last_error, dropped_at, account)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                dead_rows,
            )
            placeholders = ",".join("?" * len(evict_ids))
            cursor.execute(
                f"DELETE FROM queued_events WHERE id IN ({placeholders})",
                evict_ids,
            )
            count = cursor.rowcount

        if count > 0:
            logger.info(
                "Evicted %d unstorable queued event(s) (no bucket / past "
                "retention / over-long duration) to dead_letter before batching",
                count,
            )
        timestamps.sort()
        return {
            "count": count,
            "bucket_ids": sorted(bucket_ids),
            "oldest": timestamps[0] if timestamps else None,
            "newest": timestamps[-1] if timestamps else None,
            "real_loss_count": real_loss,
            "unstorable_count": unstorable,
        }

    def backfill_status_bucket_ids(self, hostname: str) -> int:
        """One-time migration: give legacy status spans (idle/break/private/
        sleep) queued by <=1.5.95 a ``bucket_id`` so they stay storable under
        the bucket-keyed classifier instead of being evicted to dead-letter on
        the first post-upgrade cycle.

        Before betterflow-sync #129 these spans were emitted WITHOUT a
        ``bucket_id``. ``is_event_storable`` requires one, so a legacy span
        sitting in the queue at upgrade time would be classified unstorable and
        evicted — yet the server accepts it (it types the event off
        ``bucket_type``), so that eviction is a lost billing carve-out. This
        rewrites their ``event_data`` to carry the same ``bf-status_<host>`` id
        every current span already gets, making them first-class and
        deliverable.

        Idempotent and narrow: only touches events that have NO ``bucket_id``
        AND whose ``bucket_type`` ends in ``_time`` (the status-span signature),
        so real bucketed activity and anything unparseable is left untouched.
        Must run at startup BEFORE the first ``evict_unstorable``.

        Returns the number of events backfilled.
        """
        bucket_id = f"bf-status_{hostname}"
        with self._cursor() as cursor:
            cursor.execute("SELECT id, event_data FROM queued_events")
            rows = cursor.fetchall()
            updates: list[tuple[str, int]] = []
            for rid, raw in rows:
                try:
                    ev = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    continue
                if not isinstance(ev, dict) or ev.get("bucket_id"):
                    continue
                bucket_type = ev.get("bucket_type")
                if not (isinstance(bucket_type, str) and bucket_type.endswith("_time")):
                    continue
                ev["bucket_id"] = bucket_id
                updates.append((json.dumps(ev), rid))
            if updates:
                cursor.executemany(
                    "UPDATE queued_events SET event_data = ? WHERE id = ?",
                    updates,
                )
        if updates:
            logger.info(
                "Backfilled bucket_id on %d legacy bucketless status span(s) so "
                "they deliver instead of being evicted on upgrade",
                len(updates),
            )
        return len(updates)

    def sanitize_project_ids(self) -> int:
        """Normalize queued ``project_id`` fields to the backend's integer FK.

        Release 1.5.104 stamped the active project onto SyncEngine-built events.
        If a stale/corrupt project payload put a UUID/string/zero in the queue,
        the backend could keep rejecting an otherwise valid status span until it
        exhausted retries and reported ``buckets=bf-status`` real loss. Queued
        events are account-local and the project id is optional, so the safe
        migration is: keep positive integer ids, coerce digit strings, and omit
        anything else before the first queue drain.

        Returns the number of queued rows rewritten.
        """
        with self._cursor() as cursor:
            cursor.execute("SELECT id, event_data FROM queued_events")
            rows = cursor.fetchall()
            updates: list[tuple[str, int]] = []
            for rid, raw in rows:
                try:
                    ev = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    continue
                if not isinstance(ev, dict) or "project_id" not in ev:
                    continue
                normalized = normalized_project_id(ev.get("project_id"))
                if normalized is None:
                    ev.pop("project_id", None)
                else:
                    ev["project_id"] = normalized
                updated = json.dumps(ev)
                if updated != raw:
                    updates.append((updated, rid))
            if updates:
                cursor.executemany(
                    "UPDATE queued_events SET event_data = ? WHERE id = ?",
                    updates,
                )
        if updates:
            logger.info(
                "Sanitized project_id on %d queued event(s) before delivery",
                len(updates),
            )
        return len(updates)

    def dead_letter_count(self) -> int:
        """Number of events currently held in the dead-letter table."""
        with self._cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM dead_letter_events")
            return cursor.fetchone()[0]

    def get_dead_letter_events(self, limit: int = 100) -> list[dict]:
        """Return dead-lettered events (newest first) for inspection/replay.

        Read-only helper — does not modify the table.
        """
        with self._cursor() as cursor:
            cursor.execute(
                """
                SELECT original_id, event_data, bucket_id, created_at,
                       retry_count, last_error, dropped_at
                FROM dead_letter_events
                ORDER BY dropped_at DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            )
            return [dict(row) for row in cursor.fetchall()]

    # A dead-lettered row must sit at least this long before the replay retries
    # it. Two reasons: (1) it keeps the replay from immediately re-resurrecting a
    # row that ``remove_failed`` JUST dropped for a genuine definitive 4xx —
    # without it, a poison-but-storable batch would drop→resurrect→drop every
    # cycle and re-block the queue head (defeating the head-of-line-block drop).
    # (2) the case the replay exists for — a brief bad-deploy / server-validation
    # window that 4xx-rejected good events — has passed by the time the cooldown
    # elapses, so the retry lands after the transient condition cleared. Longer
    # than the bad-deploy windows seen in the incident history (~1-2h would still
    # get a retry every cooldown until it succeeds or ages out of retention).
    _DEAD_LETTER_REPLAY_COOLDOWN_SECONDS = 1800  # 30 min
    # Replay scan budget. Terminal (past-retention) rows are skipped rather than
    # removed, so the scan has to be able to walk PAST them to reach recoverable
    # rows behind them — a fixed one-page window let 200 of them starve the
    # replay permanently. Page size keeps each query small; the max bounds
    # per-cycle cost on a large table. Parsing is the cost, ~1.5ms per 1000 rows.
    _REPLAY_SCAN_PAGE = 500
    _REPLAY_MAX_SCAN = 20000
    # Extra margin BEYOND retention before a row is MARKED terminal.
    # At retention+margin the server has refused the event for a fortnight and
    # always will, so the row no longer preserves recoverable ACTIVITY - only
    # the fact that some was lost, which the prune WARNING keeps. The margin
    # exists so anything a human might still be asked to inspect survives well
    # past the point it stopped being deliverable.
    _REPLAY_TERMINAL_MARGIN_DAYS = 7

    def _mark_terminal_rows(self, cursor, terminal_ids: list[int]) -> int:
        """Flag dead letters the server can never accept again. Never deletes.

        Called only from the replay scan, inside its transaction. A row reaching
        here has a timestamp that PARSED and is older than retention plus
        ``_REPLAY_TERMINAL_MARGIN_DAYS``, so the server has refused it for a
        fortnight and always will.

        Marking rather than deleting is the whole point. The row keeps its
        payload, its ``last_error`` and its ``dropped_at``, so it stays
        inspectable and stays counted by ``dead_letter_count`` — which is the
        only fleet-visible signal that this device lost activity. Deleting would
        have walked that number back down to zero, and a metric returning to
        zero reads as recovery rather than loss.

        A mis-marked row costs one missed replay attempt. A wrongly-deleted row
        costs the activity. Those are not the same mistake.
        """
        if not terminal_ids:
            return 0
        marked = 0
        for i in range(0, len(terminal_ids), 500):  # keep well under SQLITE_MAX_VARIABLE_NUMBER
            chunk = terminal_ids[i:i + 500]
            placeholders = ",".join("?" * len(chunk))
            cursor.execute(
                f"UPDATE dead_letter_events SET terminal = 1 "
                f"WHERE id IN ({placeholders})",
                chunk,
            )
            marked += len(chunk)
        logger.info(
            "Marked %d dead-lettered event(s) terminal (past retention + %dd; "
            "the server will never accept them). They are RETAINED and still "
            "counted — this only takes them out of the replay's candidate scan.",
            marked, self._REPLAY_TERMINAL_MARGIN_DAYS,
        )
        return marked

    def requeue_storable_dead_letter(
        self,
        *,
        limit: int = 200,
        now: Optional[datetime] = None,
        stale_after_days: int = EVENT_RETENTION_DAYS,
        min_dead_age_seconds: Optional[float] = None,
        account: object = _BOUND,
        clock_guard: Optional[Callable[[object, Optional[str]], ClockDecision]] = None,
    ) -> dict:
        """Resurrect dead-lettered rows that are STORABLE again — move them back
        into the live queue for another delivery attempt.

        Dead-lettering preserves rejected events (``remove_failed`` /
        ``evict_unstorable``) but nothing re-enqueued them, so real activity that
        hit a transient-looking-definitive 4xx (a server-side validation bug, a
        brief bad-deploy window) sat in ``dead_letter_events`` forever. This is
        the bounded, conservative replay path.

        A row is eligible only if it is storable NOW by the shared
        ``is_event_storable`` — the SAME function (not "the same rule") that
        ``evict_unstorable``, ``failed_event_summary`` and
        ``_batch_has_storable_activity`` call, so the replay can never resurrect
        something eviction would immediately remove again. That requires a
        ``bucket_id`` to route to, a ``timestamp`` still within the server's
        retention window (``stale_after_days``), AND a ``duration`` inside the
        server's accepted 0..``MAX_EVENT_DURATION_SECONDS`` bounds. Rows with no
        bucket, an unparseable payload, an over-long duration, or a timestamp
        that has since aged past retention are genuinely unstorable and are LEFT
        in the dead-letter table — never resurrected into a batch the server
        would only reject again.

        Conservative by construction:
        - **Cooldown** — a row is skipped until it has sat in the dead-letter
          table for ``min_dead_age_seconds`` (default
          ``_DEAD_LETTER_REPLAY_COOLDOWN_SECONDS``). This stops the replay from
          instantly re-resurrecting a row ``remove_failed`` just dropped for a
          genuine definitive rejection (which would re-block the queue head and
          thrash drop→resurrect→drop every cycle), and gives a transient
          server-side condition time to clear before the retry.
        - **Bounded** — at most ``limit`` rows per call (oldest dead-letter
          first), so a large table can't flood one cycle.
        - **Capacity-respecting** — bounded a second time by the live queue's
          remaining headroom (``max_size`` minus current size), so the replay
          can approach ``max_size`` but never cross it. It does NOT reuse
          ``enqueue``'s oldest-eviction: evicting live, never-rejected events to
          make room for already-rejected ones is the wrong trade for billed
          time. Rows that don't fit stay dead-lettered for a later cycle.
        - **MOVE, not copy** — the candidate SELECT, the ``queued_events``
          INSERT and the ``dead_letter_events`` DELETE all run inside ONE
          ``BEGIN IMMEDIATE`` transaction, so a row can never be resurrected
          twice (no double-send), and a crash can't both drop it from the
          dead-letter table and fail to re-enqueue it. The SELECT has to be
          inside it: pysqlite's implicit transaction does not open until the
          first DML, so a plain ``_cursor()`` left the row-choosing read in
          autocommit and two threads could both select the same ids and both
          INSERT a copy. Reachable via ``main._acquire_sync_slot``, which
          abandons a wedged cycle after 420s and starts a fresh ``_do_sync``
          while the zombie is still inside ``_process_queue``.
        - **Fresh retry budget** — the row re-enters with ``retry_count`` reset
          to 0 (the default), so it isn't instantly re-dropped at the ceiling.
        - **Self-limiting churn** — a genuinely-poison row that keeps getting
          re-rejected is retried at most once per cooldown, and only until its
          timestamp ages past the retention window, after which it's classified
          unstorable and left alone. The server also upserts by event id, so a
          resurrected event that was actually already stored is deduped, not
          duplicated.

        Returns ``{examined, requeued, skipped_unstorable}`` — ``examined``
        counts only rows past the cooldown (younger rows aren't looked at).

        ``clock_guard`` (#336) is asked about every otherwise-storable row,
        with its stored ``last_error``, and answers a ``ClockDecision``.
        Only PASS and CORRECT replay (the correction is applied at send);
        HOLD marks the row terminal; DEFER, and any verdict this code does not
        know, leave it for a later cycle (fail closed). A row recorded under a
        wrong computer clock whose true time cannot be established is marked
        TERMINAL with the reason and never resurrected: a row the server
        refused as ``too_new`` is dated in the future, and once the real date
        reaches its wrong timestamp the storability check alone would let it
        through onto that day. ``defer`` leaves the row for a later cycle.

        ``now`` is injectable for deterministic tests (defaults to UTC now).
        """
        now = now or datetime.now(timezone.utc)
        if min_dead_age_seconds is None:
            min_dead_age_seconds = self._DEAD_LETTER_REPLAY_COOLDOWN_SECONDS
        stale_cutoff = now - timedelta(days=stale_after_days)
        # Anchored to the module constant, NOT stale_after_days — see the
        # marking branch below for why the caller's window must not move it.
        terminal_cutoff = now - timedelta(
            days=EVENT_RETENTION_DAYS + self._REPLAY_TERMINAL_MARGIN_DAYS
        )
        cooldown_cutoff = (now - timedelta(seconds=min_dead_age_seconds)).isoformat()
        requeued_at = now.isoformat()

        # immediate=True: the SELECT below CHOOSES the rows the INSERT/DELETE act
        # on, so it must be inside the write transaction, not ahead of it.
        with self._cursor(immediate=True) as cursor:
            # Only the bound account's dead letters are resurrected (read
            # inside the transaction, like enqueue's tag) — or the caller's
            # snapshot account, which then must still be the bound one.
            owned, account = self._owner_check(account, "dead-letter replay")
            if not owned:
                return {"examined": 0, "requeued": 0, "skipped_unstorable": 0,
                        "marked_terminal": 0}
            # Capacity first, and read INSIDE this transaction so it can't go
            # stale before the INSERT below acts on it. ``enqueue`` enforces
            # max_size by evicting the OLDEST queued events; this raw-INSERT
            # path bypassed that entirely, and dead_letter_events is never
            # pruned — so on the first post-upgrade drain a device carrying
            # weeks of dead letters resurrects up to ``limit`` rows per cycle
            # straight past max_size, and capacity_percent() pins at 1.0 for
            # good, killing every capacity signal built on it.
            #
            # We deliberately do NOT reuse enqueue()'s oldest-eviction here.
            # That would delete LIVE, never-rejected events to make room for
            # ALREADY-REJECTED ones — and resurrected rows re-enter with a fresh
            # created_at, so they would be the newest rows and the live events
            # would be the ones evicted. Strictly the wrong trade for billed
            # time. Instead the replay takes only the headroom that exists: it
            # can approach max_size but never cross it, and the rows that don't
            # fit stay preserved in dead_letter_events for a later cycle rather
            # than costing anything. (Keeping the capacity read here rather than
            # calling enqueue() also preserves the MOVE atomicity — enqueue()
            # opens its own _cursor()/transaction, which would split the INSERT
            # from the dead-letter DELETE and reintroduce the double-send this
            # function's BEGIN IMMEDIATE exists to close.)
            cursor.execute("SELECT COUNT(*) FROM queued_events")
            headroom = self.max_size - cursor.fetchone()[0]
            if headroom <= 0:
                logger.info(
                    "Dead-letter replay skipped: live queue at capacity "
                    "(%d/%d). Preserved rows stay dead-lettered for a later "
                    "cycle — never dropped to make room.",
                    self.max_size - headroom, self.max_size,
                )
                return {"examined": 0, "requeued": 0, "skipped_unstorable": 0,
                        "marked_terminal": 0}
            effective_limit = min(limit, headroom)

            # Only rows that have sat past the cooldown are candidates. The
            # lexical comparison on ISO-8601 strings is chronological (every
            # dropped_at is a tz-aware UTC isoformat), matching set_checkpoint_forward.
            # Scan PAST terminal rows instead of letting them own the window.
            #
            # This was a single `ORDER BY dropped_at ASC LIMIT effective_limit`.
            # A row whose timestamp has aged past retention can never become
            # storable again — wall-clock only moves forward — and the check
            # below SKIPS such a row without removing it, so it holds its slot
            # in that ordering permanently. Once a device carried `limit` of
            # them the replay examined the same terminal rows every cycle and
            # resurrected nothing; any genuinely recoverable event dead-lettered
            # afterwards then aged out of retention and was lost for real.
            # Measured on the pre-fix code at the default limit=200:
            #     terminal=199 -> requeued 1      terminal=200 -> requeued 0
            # Silent loss of billable activity, on the one path whose entire
            # purpose is to preserve it.
            #
            # Keyset pagination over the same ordering (not OFFSET, which
            # rescans from the start on every page), stopping as soon as enough
            # storable rows are found or the scan budget is spent. The budget
            # bounds per-cycle cost on a large table.
            move_ids: list[int] = []
            new_rows: list[tuple] = []
            terminal_ids: list[int] = []
            clock_held: list[tuple] = []
            examined = 0
            cursor_key = None
            while len(new_rows) < effective_limit and examined < self._REPLAY_MAX_SCAN:
                page = min(self._REPLAY_SCAN_PAGE, self._REPLAY_MAX_SCAN - examined)
                if cursor_key is None:
                    cursor.execute(
                        """
                        SELECT id, event_data, dropped_at, account, last_error
                        FROM dead_letter_events
                        WHERE dropped_at <= ? AND terminal = 0 AND account IS ?
                        ORDER BY dropped_at ASC, id ASC
                        LIMIT ?
                        """,
                        (cooldown_cutoff, account, page),
                    )
                else:
                    cursor.execute(
                        """
                        SELECT id, event_data, dropped_at, account, last_error
                        FROM dead_letter_events
                        WHERE dropped_at <= ? AND terminal = 0 AND account IS ?
                          AND (dropped_at, id) > (?, ?)
                        ORDER BY dropped_at ASC, id ASC
                        LIMIT ?
                        """,
                        (cooldown_cutoff, account, cursor_key[0], cursor_key[1],
                         page),
                    )
                rows = cursor.fetchall()
                if not rows:
                    break
                cursor_key = (rows[-1][2], rows[-1][0])
                examined += len(rows)
                for row in rows:
                    if len(new_rows) >= effective_limit:
                        break
                    dead_id, raw = row[0], row[1]
                    try:
                        ev = json.loads(raw)
                    except (json.JSONDecodeError, TypeError):
                        # Unparseable -> can never be stored -> leave it
                        # dead-lettered. is_event_storable also returns False
                        # for a non-dict, so this None needs no separate branch.
                        ev = None
                    # THE shared classifier — never a local re-implementation.
                    # A hand-rolled `bucket_id AND timestamp-in-window` pair
                    # (what this was) silently omits the duration bound, so the
                    # exact poison ``evict_unstorable`` had just removed — an
                    # over-long weekend lid-close span — was resurrected a
                    # cooldown later, AFTER that cycle's eviction gate had run.
                    # It then 4xx-rejected the whole batch it rode in, and
                    # _process_queue's whole-batch retry bump dragged its
                    # healthy neighbours to the drop ceiling; the re-eviction
                    # restamped ``dropped_at``, restarting the cooldown, so the
                    # loop repeated every 30 min for the full retention window.
                    storable, judged, settled, now_shift, decision = (
                        storable_after_clock_correction(
                            ev, row[4], stale_cutoff=stale_cutoff,
                            clock_guard=clock_guard,
                        )
                    )
                    if not storable and not settled:
                        # The clock ledger cannot place this row yet (DEFER),
                        # or cannot tell what time it is now (the current
                        # setting is unconfirmed): its recorded age may be
                        # the age of a wrong clock, and the next heartbeat
                        # may correct it. A terminal mark is irreversible,
                        # so the row waits for a later cycle instead.
                        continue
                    if not storable:
                        # Mark - never delete - a row the server can never
                        # accept again, so it leaves the candidate ordering
                        # instead of holding its slot forever.
                        #
                        # The predicate must be POSITIVE: parse the timestamp,
                        # require the parse to SUCCEED, then require it to be
                        # old. `not _timestamp_within(...)` is not that test —
                        # it returns False for a missing, null, wrong-typed or
                        # unparseable timestamp too, so "provably ancient" and
                        # "age unreadable" collapse into one branch. Measured on
                        # the first version of this fix: six rows with
                        # unreadable timestamps were marked terminal, including
                        # one captured an hour earlier, because the code had no
                        # evidence of their age at all and acted anyway.
                        #
                        # An unreadable timestamp is the likely shape of a
                        # serialisation bug and must stay visible and
                        # replayable, so it is deliberately NOT marked.
                        #
                        # Anchored to EVENT_RETENTION_DAYS, never to the
                        # caller's stale_after_days: a caller may legitimately
                        # shrink the window for a SKIP (reversible), and must
                        # not thereby widen a durable mark.
                        if is_permanently_unstorable(
                            judged, terminal_cutoff=terminal_cutoff + now_shift
                        ):
                            terminal_ids.append(dead_id)
                        continue
                    if clock_guard is not None:
                        # Asked once, in storable_after_clock_correction
                        # (every row with a guard is asked there).
                        if decision.verdict is Verdict.HOLD:
                            clock_held.append((dead_id, decision.reason, row[4]))
                            continue
                        if not getattr(decision.verdict, "sends", False):
                            continue  # DEFER, or a verdict unknown here: fail closed
                    move_ids.append(dead_id)
                    # Re-enter with a fresh created_at and retry_count 0,
                    # still owned by the account that recorded it. A
                    # ``too_new`` rejection travels with it (#336): it is the
                    # only record that this row was dated under a clock that
                    # was ahead, and the drain's clock check reads it.
                    new_rows.append((
                        raw, requeued_at, row[3],
                        row[4] if was_rejected_too_new(row[4]) else None,
                    ))

            if examined == 0:
                return {"examined": 0, "requeued": 0, "skipped_unstorable": 0,
                        "marked_terminal": 0}

            marked = self._mark_terminal_rows(cursor, terminal_ids)
            if clock_held:
                cursor.executemany(
                    "UPDATE dead_letter_events SET terminal = 1, last_error = ? "
                    "WHERE id = ?",
                    [
                        (
                            clock_held_reason(why, prev),
                            dead_id,
                        )
                        for dead_id, why, prev in clock_held
                    ],
                )
                marked += len(clock_held)
                logger.warning(
                    "Dead-letter replay: held %d event(s) recorded under a wrong "
                    "computer clock — true time unknown, never replayed",
                    len(clock_held),
                )

            if not move_ids:
                return {
                    "examined": examined,
                    "requeued": 0,
                    "skipped_unstorable": examined,
                    "marked_terminal": marked,
                }

            cursor.executemany(
                "INSERT INTO queued_events (event_data, created_at, account, "
                "last_error) VALUES (?, ?, ?, ?)",
                new_rows,
            )
            placeholders = ",".join("?" * len(move_ids))
            cursor.execute(
                f"DELETE FROM dead_letter_events WHERE id IN ({placeholders})",
                move_ids,
            )
            requeued = len(move_ids)

        if requeued > 0:
            logger.info(
                "Resurrected %d storable dead-lettered event(s) back into the "
                "queue for another delivery attempt",
                requeued,
            )
        return {
            "examined": examined,
            "requeued": requeued,
            "skipped_unstorable": examined - requeued,
            "marked_terminal": marked,
        }

    def size(self) -> int:
        """Get the current queue size."""
        with self._cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM queued_events")
            return cursor.fetchone()[0]

    def is_empty(self) -> bool:
        """Check if queue is empty."""
        return self.size() == 0

    def capacity_percent(self) -> float:
        """Get current queue capacity as a percentage (0.0 to 1.0)."""
        return min(self.size() / self.max_size, 1.0)

    def is_near_capacity(self, threshold: float = 0.8) -> bool:
        """Check if queue is approaching capacity.

        Args:
            threshold: Capacity threshold (default 80%)

        Returns:
            True if queue is at or above threshold
        """
        return self.capacity_percent() >= threshold

    def expire_old(self, max_age_days: int = 30) -> int:
        """Remove events older than max_age_days.

        Args:
            max_age_days: Maximum age in days

        Returns:
            Number of events removed
        """
        cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
        with self._cursor() as cursor:
            cursor.execute(
                """
                DELETE FROM queued_events
                WHERE created_at < ?
                """,
                (cutoff.isoformat(),),
            )
            count = cursor.rowcount
            if count > 0:
                logger.info(f"Expired {count} queue events older than {max_age_days} days")
            return count

    def clear(self) -> int:
        """Clear all events from the queue."""
        with self._cursor() as cursor:
            cursor.execute("DELETE FROM queued_events")
            return cursor.rowcount

    # Checkpoint management

    def get_checkpoint(self, bucket_id: str) -> Optional[datetime]:
        """Get the last sync timestamp for a bucket.

        Args:
            bucket_id: The ActivityWatch bucket ID

        Returns:
            Last synced timestamp, or None if never synced
        """
        with self._cursor() as cursor:
            cursor.execute(
                """
                SELECT last_timestamp FROM sync_checkpoints
                WHERE bucket_id = ?
                """,
                (bucket_id,),
            )
            row = cursor.fetchone()
            if row:
                return datetime.fromisoformat(row[0])
            return None

    def set_checkpoint(
        self, bucket_id: str, timestamp: datetime, event_id: Optional[int] = None
    ) -> None:
        """Set the sync checkpoint for a bucket.

        Args:
            bucket_id: The ActivityWatch bucket ID
            timestamp: Last synced timestamp
            event_id: Optional last event ID
        """
        now = datetime.now(timezone.utc).isoformat()
        with self._cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO sync_checkpoints (bucket_id, last_event_id, last_timestamp, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(bucket_id) DO UPDATE SET
                    last_event_id = excluded.last_event_id,
                    last_timestamp = excluded.last_timestamp,
                    updated_at = excluded.updated_at
                """,
                (bucket_id, event_id, timestamp.isoformat(), now),
            )

    def set_checkpoint_forward(
        self, bucket_id: str, timestamp: datetime, event_id: Optional[int] = None
    ) -> None:
        """Advance a bucket's checkpoint, but only forward (monotonic).

        Identical to ``set_checkpoint`` except the write is a no-op when the
        bucket already has a checkpoint at or after ``timestamp``. The guard is
        a ``WHERE`` on the existing row inside a single statement, so two sync
        threads can't race a checkpoint backward (no read-then-write). Use this
        on the normal per-cycle advance path; reserve the raw ``set_checkpoint``
        for intentional resets (first-sync seed, pause skip-forward).

        The comparison is lexical on the stored ISO-8601 strings. Every writer
        passes a tz-aware UTC datetime (``isoformat()`` -> ``...+00:00``), so the
        fixed-width prefix compares chronologically; sub-second format
        differences only ever bias toward NOT rewinding, which is the safe
        direction.
        """
        now = datetime.now(timezone.utc).isoformat()
        with self._cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO sync_checkpoints (bucket_id, last_event_id, last_timestamp, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(bucket_id) DO UPDATE SET
                    last_event_id = excluded.last_event_id,
                    last_timestamp = excluded.last_timestamp,
                    updated_at = excluded.updated_at
                WHERE excluded.last_timestamp > sync_checkpoints.last_timestamp
                """,
                (bucket_id, event_id, timestamp.isoformat(), now),
            )

    def get_all_checkpoints(self) -> dict[str, datetime]:
        """Get all sync checkpoints."""
        with self._cursor() as cursor:
            cursor.execute(
                """
                SELECT bucket_id, last_timestamp FROM sync_checkpoints
                """
            )
            return {
                row["bucket_id"]: datetime.fromisoformat(row["last_timestamp"])
                for row in cursor.fetchall()
            }

    # Per-event counted-time persistence (restart-safe time dedup)

    def get_counted_times(self, day: str) -> dict[tuple[str, str], float]:
        """Return all counted active-seconds for a given local day.

        Args:
            day: Local date in ISO format (``YYYY-MM-DD``).

        Returns:
            Dict mapping ``(bucket_id, event_id)`` -> counted_seconds. Used to
            repopulate the in-memory time-dedup cache on startup so replayed
            events are not double-counted into the daily total.
        """
        with self._cursor() as cursor:
            cursor.execute(
                """
                SELECT bucket_id, event_id, counted_seconds FROM counted_time
                WHERE day = ?
                """,
                (day,),
            )
            return {
                (row["bucket_id"], row["event_id"]): float(row["counted_seconds"])
                for row in cursor.fetchall()
            }

    def set_counted_time(
        self, bucket_id: str, event_id: str, counted_seconds: float, day: str
    ) -> None:
        """Upsert the cumulative counted active-seconds for one event.

        Idempotent: re-counting the same event with the same total is a no-op
        for the daily figure because the caller only adds the positive delta.

        Args:
            bucket_id: ActivityWatch bucket ID.
            event_id: ActivityWatch event ID (stringified).
            counted_seconds: Cumulative seconds counted for this event so far.
            day: Local date the time belongs to (ISO ``YYYY-MM-DD``).
        """
        now = datetime.now(timezone.utc).isoformat()
        with self._cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO counted_time
                    (bucket_id, event_id, day, counted_seconds, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(bucket_id, event_id) DO UPDATE SET
                    counted_seconds = excluded.counted_seconds,
                    day = excluded.day,
                    updated_at = excluded.updated_at
                """,
                (bucket_id, event_id, day, float(counted_seconds), now),
            )

    def prune_counted_time(self, before_day: str) -> int:
        """Delete counted-time rows for days strictly before ``before_day``.

        Keeps the table bounded — only recent days are ever replayed.

        Args:
            before_day: Local date in ISO format; rows with ``day < before_day``
                are removed.

        Returns:
            Number of rows deleted.
        """
        with self._cursor() as cursor:
            cursor.execute(
                "DELETE FROM counted_time WHERE day < ?",
                (before_day,),
            )
            return cursor.rowcount

    # App category management

    def get_category(self, app_name: str) -> Optional[str]:
        """Get the category for an app.

        Args:
            app_name: Application name

        Returns:
            Category string, or None if not mapped
        """
        with self._cursor() as cursor:
            cursor.execute(
                "SELECT category FROM app_categories WHERE app_name = ?",
                (app_name,),
            )
            row = cursor.fetchone()
            return row[0] if row else None

    def get_all_categories(self) -> dict[str, str]:
        """Get all app-to-category mappings.

        Returns:
            Dict mapping app_name -> category
        """
        with self._cursor() as cursor:
            cursor.execute("SELECT app_name, category FROM app_categories")
            return {row[0]: row[1] for row in cursor.fetchall()}

    def set_category(
        self, app_name: str, category: str, source: str = "server"
    ) -> None:
        """Set or update a single app category.

        User overrides (source='user') are never clobbered by server or
        fallback writes.  Priority: user > server > fallback.

        Args:
            app_name: Application name
            category: Category string
            source: 'server', 'user', or 'fallback'
        """
        if not app_name or not category:
            return
        now = datetime.now(timezone.utc).isoformat()
        with self._cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO app_categories (app_name, category, source, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(app_name) DO UPDATE SET
                    category = CASE
                        WHEN app_categories.source = 'user' THEN app_categories.category
                        ELSE excluded.category
                    END,
                    source = CASE
                        WHEN app_categories.source = 'user' THEN 'user'
                        ELSE excluded.source
                    END,
                    updated_at = excluded.updated_at
                """,
                (app_name, category, source, now),
            )

    def close(self) -> None:
        """Permanently close all tracked database connections.

        After close(), any call to _get_connection() will raise
        sqlite3.ProgrammingError.  The queue cannot be reopened.
        """
        with self._connections_lock:
            self._closed = True  # inside lock to prevent new connections
            for conn in self._connections:
                try:
                    conn.close()
                except Exception as e:
                    logger.debug("OfflineQueue conn.close() raised: %s", e)
            self._connections.clear()
        # Clear the calling thread's reference. Other threads calling into
        # _get_connection will raise sqlite3.ProgrammingError immediately
        # via the `if self._closed` guard — they do NOT fall through to the
        # stale-handle replacement path (that path only handles open-but-stale
        # handles after a previous close, when the queue is then reopened).
        if hasattr(self._local, "connection"):
            del self._local.connection
