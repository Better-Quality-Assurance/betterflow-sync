"""Wrong computer clock: measure it, correct what we can, hold what we cannot.

Why this exists (#336)
----------------------
Every event this agent sends is dated by the computer's own clock. Device 20
ran for an hour with its clock 8 days ahead: the server refused every event as
``too_new``, the heartbeat stayed healthy, and the refused events sat in the
dead-letter table dated 25 December, where the replay would have delivered
them on that day and credited the hour to the wrong date.

The heartbeat already carries the server's clock (``server_time``), so the
offset between the two clocks is measurable. This module turns that
measurement into three decisions:

* **Correct** an event whose time can be established: it was recorded while
  the clock held an offset we measured and confirmed, so ``true time =
  recorded time + offset``.
* **Defer** an event whose period is still being measured (the clock just
  changed, or the agent just started on a machine known to have a wrong
  clock). It waits in the offline queue for the next heartbeat.
* **Hold** an event whose true time can never be established (recorded
  before this agent could measure the clock during a skew episode, or across
  a clock change, or rejected by the server as dated in the future under a
  clock setting other than the measured one that recorded it, or with no
  record of the setting it was refused under). Held events are kept in the dead-letter table marked
  terminal, with a reason, and are never replayed: a lost hour is visible in
  ``dead_letter_count``; an hour credited to the wrong day is not.

How a clock change is found
---------------------------
``time.monotonic()`` never jumps; the wall clock does when someone (or a bad
NTP source) sets it. Each observation compares ``wall - monotonic`` with the
previous one. A change larger than ``STEP_THRESHOLD_SECONDS`` ends the current
*segment* (a stretch of time under one clock setting) and starts a new one.

On macOS and Linux the monotonic clock also stops while the machine sleeps,
so waking up looks like the clock jumping forward. That is harmless: the new
segment is measured at the next heartbeat, and when its offset matches the
previous segment the two are merged back into one. A restart is handled the
same way: segments are persisted, the new process starts a fresh one, and the
first matching measurement bridges the gap.

When the computer's clock is right (the normal case, ``|offset| <= 5 min``)
nothing here changes what is sent: every decision is PASS with no correction,
exactly as before this module existed.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Callable, NamedTuple, Optional

logger = logging.getLogger(__name__)

#: A clock more than this far from the server's is "wrong": the person is
#: told, the heartbeat reports it, and events are corrected. Mirrors the
#: server's own future tolerance (internal-tool2 AgentEventProcessor rejects an
#: event more than 5 minutes ahead of its clock as ``too_new``), so a skew the
#: server would refuse is exactly a skew we act on.
SKEW_TOLERANCE_SECONDS = 300.0

#: A jump in ``wall - monotonic`` larger than this is a clock change, not
#: drift. NTP slews by milliseconds per second; a person setting the date, or
#: a sleep (see module docstring), moves it by far more.
STEP_THRESHOLD_SECONDS = 120.0

#: Two measurements within this of each other describe the same clock
#: setting. Well below STEP_THRESHOLD_SECONDS, so two segments with
#: "agreeing" offsets cannot be separated by a real clock change.
AGREEMENT_SECONDS = 60.0

#: How far the wall clock may move against the sleep-INCLUSIVE monotonic
#: clock across a jump that is still called a sleep. Both advance together
#: while asleep; only a few seconds of slew or wake-time rounding separate
#: them. Deliberately NOT AGREEMENT_SECONDS: a clock set by half a minute
#: during a sleep must not read as "proved".
SLEEP_PROOF_TOLERANCE_SECONDS = 5.0

#: Measurements a segment needs before its offset is trusted to rewrite an
#: event's time. One measurement could race a clock change made between the
#: request and the response; a second, agreeing one cannot.
STABLE_CONFIRMATIONS = 2

#: Successful heartbeats that gave no usable reading (no server_time, or a
#: round trip too long to read it by) before the agent stops waiting on a
#: reading for the current clock setting: a single reading is then trusted,
#: and with none at all events are handled as before #336. Bounds every DEFER.
UNUSABLE_READINGS_LIMIT = 3

#: A heartbeat round trip longer than this cannot place the server's clock
#: reading precisely enough (the midpoint is off by up to half of it).
MAX_READING_ROUND_TRIP_SECONDS = 2 * AGREEMENT_SECONDS

#: The server refuses events older than this (``too_old``). THE one copy:
#: queue.py imports it for eviction and the dead-letter replay, and the clock
#: check's windows below are derived from it.
EVENT_RETENTION_DAYS = 7

#: A skewed segment that ended longer ago than this no longer makes the
#: device "suspect": anything recorded under it is past the server's
#: retention window and unstorable anyway.
EVIDENCE_WINDOW_SECONDS = (EVENT_RETENTION_DAYS + 1) * 86400.0

#: Persisted segments kept. A device that changes its clock more often than
#: this between deliveries is beyond correcting; the oldest segments drop off
#: and events from them are held, never guessed.
MAX_SEGMENTS = 16

#: Slack on segment boundaries, for timestamp rounding.
_EDGE_SLACK_SECONDS = 1.0

#: A segment saved by a process that then quit ends at that process's last
#: observation, up to one sync cycle before it actually stopped recording.
#: Events that started in that tail were still recorded under the segment's
#: clock setting (nothing changed it: a change would have closed it by step).
_SHUTDOWN_TAIL_SECONDS = 300.0

#: The server's reason code for an event dated too far in the future
#: (internal-tool2 ``classifyTimestampRejection``). The agent records it in
#: ``last_error`` via ``summarize_per_event_errors``.
TOO_NEW_REASON = "too_new"


def _platform_sleep_inclusive_clock() -> Optional[Callable[[], float]]:
    """A monotonic clock that KEEPS COUNTING while the machine sleeps, or None
    when this platform has none we can rely on.

    ``time.monotonic()`` stops during sleep on macOS (mach_absolute_time) and
    on Linux (CLOCK_MONOTONIC), so against the wall clock a sleep looks like a
    forward step. These clocks do not stop: a sleep advances the wall clock
    AND them together, a clock being SET advances the wall clock only. That
    difference is the only thing that tells the two apart."""
    if hasattr(time, "clock_gettime"):
        if sys.platform == "darwin":
            # NOT the same clock as time.monotonic() here: Python's monotonic
            # is mach_absolute_time (time.get_clock_info), which stops in
            # sleep, while clock_gettime(CLOCK_MONOTONIC) "will continue to
            # increment while the system is asleep" (man clock_gettime; its
            # sleep-exclusive twin is CLOCK_UPTIME_RAW). On Linux it is the
            # other way round: time.monotonic is CLOCK_MONOTONIC (stops) and
            # CLOCK_BOOTTIME counts sleep. If this ever proved wrong the cost
            # is held events, never wrong sends.
            return lambda: time.clock_gettime(time.CLOCK_MONOTONIC)
        boottime = getattr(time, "CLOCK_BOOTTIME", None)
        if boottime is not None:
            return lambda: time.clock_gettime(boottime)
    return None  # Windows etc.: no discriminator, so no sleep is ever proved


_DEFAULT_CLOCK = object()


def is_skewed_offset(offset_seconds: Optional[float]) -> bool:
    """THE "is this clock wrong?" rule: every consumer (corrections, the tray
    row, the notification, the log line) asks this, never its own threshold."""
    return offset_seconds is not None and abs(offset_seconds) > SKEW_TOLERANCE_SECONDS


def was_rejected_too_new(last_error: object) -> bool:
    """True when a stored rejection says the server found the event dated in
    the future: the event was recorded under a clock that was ahead."""
    return isinstance(last_error, str) and TOO_NEW_REASON in last_error


class RefusalMark(NamedTuple):
    """The clock setting a ``too_new`` refusal happened under: the segment
    open when the row was sent (identified by its ``start``, which a
    segment keeps for life, persisted and reloaded) and the wall time of the
    send on that setting's clock. Stored at the head of the row's
    ``last_error`` so it travels everywhere the ``too_new`` marker does
    (retries, the dead-letter move, the replay)."""

    segment_start: float
    wall: float

    def same_setting(self, segment_start: float) -> bool:
        """THE "is this the setting the mark names?" test (exact up to
        float noise)."""
        return abs(self.segment_start - segment_start) <= 1e-6


_REFUSAL_MARK_RE = re.compile(
    r"\[clock-at-refusal s=(-?[0-9][0-9.e+-]*) w=(-?[0-9][0-9.e+-]*)\] "
)


def format_refusal_mark(mark: RefusalMark) -> str:
    """THE stored form of a RefusalMark: a prefix of ``last_error``, ending
    in one space. ``repr`` round-trips the floats exactly."""
    return f"[clock-at-refusal s={mark.segment_start!r} w={mark.wall!r}] "


def split_refusal_mark(text: str) -> tuple[Optional[RefusalMark], str]:
    """``text`` split into its leading RefusalMark (or None) and the rest."""
    m = _REFUSAL_MARK_RE.match(text)
    mark = parse_refusal_mark(text)
    if m is None or mark is None:
        return None, text
    return mark, text[m.end():]


def compose_too_new_reason(mark: Optional[RefusalMark], rest: str) -> str:
    """THE stored layout of a reason that must keep its ``too_new`` marker:
    the clock-at-refusal mark (if any), then the marker, then ``rest``. The
    queue writes it whenever a later failure or the length cap would lose
    the marker."""
    prefix = format_refusal_mark(mark) if mark is not None else ""
    return f"{prefix}{TOO_NEW_REASON}; {rest}"


def parse_refusal_mark(last_error: object) -> Optional[RefusalMark]:
    """The RefusalMark at the START of a stored ``last_error``, or None (no
    mark: a pre-upgrade row, a row sent corrected, a mark lost to a clock
    change during the send). Anchored at the start, where only the agent
    writes, never inside server-supplied text."""
    if not isinstance(last_error, str):
        return None
    m = _REFUSAL_MARK_RE.match(last_error)
    if m is None:
        return None
    try:
        return RefusalMark(float(m.group(1)), float(m.group(2)))
    except ValueError:
        return None


def describe_offset(offset_seconds: float) -> str:
    """Plain words for a measured offset (``server - local``).

    A NEGATIVE offset means the computer is AHEAD of the real time.
    """
    ahead = offset_seconds < 0
    size = abs(offset_seconds)
    if size >= 2 * 86400:
        amount = f"{round(size / 86400)} days"
    elif size >= 2 * 3600:
        amount = f"{round(size / 3600)} hours"
    elif size >= 120:
        amount = f"{round(size / 60)} minutes"
    else:
        amount = f"{round(size)} seconds"
    return f"{amount} {'ahead' if ahead else 'behind'}"


class Verdict(Enum):
    PASS = "pass"        # send as recorded
    CORRECT = "correct"  # send with timestamp + offset
    DEFER = "defer"      # keep queued; the offset for its period is not known yet
    HOLD = "hold"        # never send; its true time cannot be established

    @property
    def sends(self) -> bool:
        """THE verdict-to-action rule every consumer uses: PASS and CORRECT
        go on the wire; HOLD is held; anything else waits (fail closed)."""
        return self in (Verdict.PASS, Verdict.CORRECT)


@dataclass(frozen=True)
class ClockDecision:
    verdict: Verdict
    offset: float = 0.0
    reason: str = ""
    #: What to add to this computer's "now" to get the real time: the
    #: confirmed skew of the CURRENT clock setting, 0.0 when it is right (or
    #: cannot be measured: as before #336), None while it is still being
    #: confirmed. THE one corrected "now": every age cutoff the queue takes
    #: is shifted by it, and None means no irreversible step on age.
    now_offset: Optional[float] = 0.0


@dataclass
class _Segment:
    """A stretch of time under one clock setting, in that setting's own wall
    time (epoch seconds). ``end`` is None while the segment is the current
    one."""

    start: float
    end: Optional[float]
    offset: Optional[float] = None
    confirmations: int = 0
    #: Ended by a clock change (or a mid-run offset change). False for a
    #: segment that ended only because its process quit.
    by_step: bool = False
    #: Opened by a clock change seen in this process (not at start-up).
    #: Until measured, what was recorded under it cannot be trusted even on
    #: a device with no history of a wrong clock: someone just set the time.
    after_step: bool = False
    #: Ended because a reading disagreed with it while the wall clock did not
    #: jump (drift, or imprecise readings). A span that started under it
    #: belongs to it, but the shutdown tail does not apply: the next segment
    #: begins exactly where this one ends.
    by_split: bool = False
    #: Heartbeats under this setting that gave no usable reading.
    unusable: int = 0
    #: This run already asked for a reading before sending (measure first).
    reading_requested: bool = False
    #: The wall-clock jump (seconds, negative = set back) that closed this
    #: segment by_step, or None when it was not closed by a step (or the
    #: state was saved before this was recorded).
    closing_step: Optional[float] = None
    #: The forward jump that closed this segment was PROVED to be a sleep: the
    #: wall clock moved against the sleep-exclusive monotonic clock but NOT
    #: against the sleep-inclusive one, so real time passed. False when it
    #: could not be proved (a clock step, no such clock on this platform, or
    #: state saved before this was recorded): never read as "a sleep".
    closed_by_sleep: bool = False
    #: Starts of later segments merged into this one (same measured offset,
    #: so the same clock setting). A RefusalMark taken under one of them
    #: still names this setting; see ``names``.
    absorbed_starts: list = field(default_factory=list)

    def names(self, mark: "RefusalMark") -> bool:
        """THE "does this mark name this clock setting?" test: its own start
        or the start of a segment merged into it."""
        return mark.same_setting(self.start) or any(
            mark.same_setting(s) for s in self.absorbed_starts
        )

    def covers(self, start: float, end: float, now_wall: float) -> bool:
        if self.start - _EDGE_SLACK_SECONDS > start:
            return False
        if self.end is None:
            # The current setting: anything that STARTED by now could have
            # been recorded under it (its end may still be growing). A span
            # starting after now was not — it was recorded under a clock that
            # was ahead, which is exactly what a clock set back leaves behind.
            return start <= now_wall + SKEW_TOLERANCE_SECONDS
        if self.by_split:
            return start < self.end
        if not self.by_step:
            # Ended by its process quitting: the clock setting outlived the
            # saved end, so a span that STARTED under it (in the last cycle
            # before the quit, or still growing then) belongs to it.
            return start <= self.end + _SHUTDOWN_TAIL_SECONDS
        return end <= self.end + _EDGE_SLACK_SECONDS

    @property
    def stable(self) -> bool:
        """The offset is trusted: confirmed by a second reading, or the only
        reading there will be (UNUSABLE_READINGS_LIMIT heartbeats gave none)."""
        return self.offset is not None and (
            self.confirmations >= STABLE_CONFIRMATIONS
            or self.unusable >= UNUSABLE_READINGS_LIMIT
        )

    @property
    def unmeasurable(self) -> bool:
        """No reading, and the heartbeat has stopped offering one."""
        return self.offset is None and self.unusable >= UNUSABLE_READINGS_LIMIT

    def to_dict(self, close_at: Optional[float]) -> dict:
        return {
            "start": self.start,
            "end": self.end if self.end is not None else close_at,
            "offset": self.offset,
            "confirmations": self.confirmations,
            "by_step": self.by_step,
            "by_split": self.by_split,
            "closing_step": self.closing_step,
            "closed_by_sleep": self.closed_by_sleep,
            # Persisted so a segment trusted on its single reading (the
            # unusable-readings bound) is still trusted after a restart.
            "unusable": self.unusable,
            "absorbed_starts": list(self.absorbed_starts),
        }


def parse_event_timestamp(value: object) -> Optional[datetime]:
    """THE parse of an event's ``timestamp`` (ISO-8601; naive = UTC), or None
    when it cannot be read. queue.py's storability checks use this same
    function, so an event the queue can date is one the clock check can
    date too."""
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _parse_ts(value: object) -> Optional[float]:
    parsed = parse_event_timestamp(value)
    return None if parsed is None else parsed.timestamp()


def _duration(event: dict) -> float:
    value = event.get("duration")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return max(0.0, float(value))


def _fits_true_gap(start: float, offset: float, before: _Segment, after: _Segment) -> bool:
    """THE "could this setting have recorded it?" test for an event between
    two settings: under ``offset`` its true time must fall between
    ``before``'s true end and ``after``'s true start (both measured)."""
    lo = before.end + before.offset - AGREEMENT_SECONDS
    hi = after.start + after.offset + AGREEMENT_SECONDS
    return lo <= start + offset <= hi


class ClockLedger:
    """Thread-safe record of the computer clock's measured offsets.

    Read by the sync thread (``decide``, ``observe``) and written by whichever
    thread sends the heartbeat (``record_measurement``), so every access to
    the segment list is under ``_lock``.
    """

    def __init__(
        self,
        *,
        persisted: object = None,
        store: Optional[Callable[[str], None]] = None,
        wall: Callable[[], float] = time.time,
        mono: Callable[[], float] = time.monotonic,
        sleep_inclusive: object = _DEFAULT_CLOCK,
    ) -> None:
        self._lock = threading.Lock()
        self._wall = wall
        self._mono = mono
        self._store = store
        # The sleep discriminator. Only the real clocks have a real
        # sleep-inclusive partner; with a substituted wall or monotonic clock
        # (tests) the caller must supply its own, else none: a pair of clocks
        # that do not belong together would invent sleeps.
        if sleep_inclusive is _DEFAULT_CLOCK:
            real = wall is time.time and mono is time.monotonic
            sleep_inclusive = _platform_sleep_inclusive_clock() if real else None
        self._cont: Optional[Callable[[], float]] = sleep_inclusive  # type: ignore[assignment]
        self._anchor_cont: Optional[float] = None  # wall - sleep-inclusive clock
        # A skewed segment trimmed off the list still makes the device
        # suspect until this time (epoch, its end + EVIDENCE_WINDOW_SECONDS),
        # so events it covered are held, never sent as recorded.
        self._evidence_until = 0.0
        self._segments: list[_Segment] = []
        self._open: Optional[_Segment] = None
        self._anchor: Optional[float] = None
        self._last_wall: Optional[float] = None
        self._last_mono: Optional[float] = None
        self._latest_offset: Optional[float] = None
        self._segments = self._load(persisted)  # needs the fields above (trim)
        # A clock step found by ANY caller (a heartbeat on another thread can
        # be first to see it) is kept until observe() hands it to the sync
        # thread, which must rebase the ActivityWatch checkpoints.
        self._unreported_step = 0.0
        # Persist outside _lock (a SQLite write must never be made while
        # holding a lock the dead-letter replay's transaction waits on);
        # _seq keeps a slow older write from overwriting a newer one.
        self._store_lock = threading.Lock()
        self._seq = 0
        self._written_seq = 0

    # -- persistence -------------------------------------------------------

    def _load(self, persisted: object) -> list[_Segment]:
        if not isinstance(persisted, str) or not persisted:
            return []
        try:
            raw = json.loads(persisted)
        except (TypeError, ValueError):
            logger.warning("Clock ledger: persisted state unreadable, starting empty")
            return []
        if isinstance(raw, dict):
            try:
                self._evidence_until = float(raw.get("evidence_until") or 0.0)
            except (TypeError, ValueError):
                self._evidence_until = 0.0
        segments: list[_Segment] = []
        for item in raw.get("segments", []) if isinstance(raw, dict) else []:
            try:
                start = float(item["start"])
                end = float(item["end"])
                offset = item.get("offset")
                offset = None if offset is None else float(offset)
                confirmations = int(item.get("confirmations") or 0)
                by_step = bool(item.get("by_step"))
                unusable = int(item.get("unusable") or 0)
                by_split = bool(item.get("by_split"))
                closing = item.get("closing_step")
                closing = None if closing is None else float(closing)
                by_sleep = item.get("closed_by_sleep") is True
            except (KeyError, TypeError, ValueError) as e:
                logger.warning("Clock ledger: dropping unreadable persisted segment: %s", e)
                continue
            try:
                absorbed = [float(x) for x in (item.get("absorbed_starts") or [])]
            except (TypeError, ValueError) as e:
                # Costs only the merge history: a mark naming an absorbed
                # segment is then held, never misdated.
                logger.warning("Clock ledger: unreadable absorbed_starts, ignoring: %s", e)
                absorbed = []
            # Every persisted segment is closed: the process that owned it is
            # gone, so nothing more can be recorded under it by that process.
            segments.append(_Segment(
                start, end, offset, confirmations, by_step,
                unusable=unusable, by_split=by_split, closing_step=closing,
                closed_by_sleep=by_sleep, absorbed_starts=absorbed,
            ))
        self._segments = segments
        self._trim_locked()
        return self._segments

    def _snapshot_locked(self) -> Optional[tuple[int, str]]:
        if self._store is None:
            return None
        self._seq += 1
        return self._seq, json.dumps({
            "segments": [s.to_dict(self._last_wall) for s in self._segments],
            "evidence_until": self._evidence_until,
        })

    def _write(self, snapshot: Optional[tuple[int, str]]) -> None:
        """Store a snapshot taken under _lock. Called with _lock RELEASED."""
        if snapshot is None or self._store is None:
            return
        seq, payload = snapshot
        with self._store_lock:
            if seq <= self._written_seq:
                return
            try:
                self._store(payload)
                self._written_seq = seq
            except Exception as e:  # noqa: BLE001
                # A failed write costs the next restart its bridge (events
                # from before it are held, not corrected); never the sync.
                logger.warning(
                    "Clock ledger: could not persist (%s: %s)", type(e).__name__, e
                )

    # -- observation -------------------------------------------------------

    def observe(self, *, consume_step: bool = True) -> Optional[float]:
        """Record "now" on both clocks. Returns the size of a wall-clock jump
        (seconds, negative = set back) when one is detected, else None.

        ``consume_step=False`` notes the time without handing the step out:
        only the sync thread's checkpoint rebase may take it."""
        with self._lock:
            self._observe_locked()
            step = self._unreported_step or None
            if consume_step:
                self._unreported_step = 0.0
            else:
                step = None
            snapshot = self._snapshot_locked()
        self._write(snapshot)
        return step

    def _observe_locked(self) -> Optional[float]:
        w, m = self._wall(), self._mono()
        c = self._read_cont_locked()
        if self._anchor is None or self._open is None:
            self._open = _Segment(start=w, end=None)
            self._segments.append(self._open)
            self._trim_locked()
            self._remember_locked(w, m, c)
            return None
        gap = max(0.0, m - (self._last_mono or m))
        drift = (w - m) - self._anchor
        step: Optional[float] = None
        if abs(drift) > STEP_THRESHOLD_SECONDS:
            # Events recorded under the old setting can carry times up to the
            # moment the change happened, which is at most `gap` after the last
            # observation; events under the new one can start up to `gap`
            # before now. Widening both edges by `gap` keeps every event
            # attributable, and makes the uncertain stretch overlap (ambiguous,
            # held) rather than fall between the two.
            self._open.end = (self._last_wall or w) + gap
            self._open.by_step = True
            self._open.closing_step = drift
            # A sleep moves the wall clock and the sleep-inclusive clock
            # together (w - c unchanged); a clock being set moves the wall
            # clock alone. Observed HERE, in this process, at the moment of
            # the jump: nothing carries across a restart, so a jump seen
            # without both readings proves nothing.
            self._open.closed_by_sleep = (
                drift > 0
                and c is not None
                and self._anchor_cont is not None
                and abs((w - c) - self._anchor_cont) <= SLEEP_PROOF_TOLERANCE_SECONDS
            )
            self._open = _Segment(start=w - gap, end=None, after_step=True)
            self._segments.append(self._open)
            self._trim_locked()
            step = drift
            self._unreported_step += drift
            logger.warning(
                "Computer clock was set %s by %.0fs — re-measuring against "
                "the server before trusting its timestamps",
                "back" if drift < 0 else "forward (or the machine slept)", abs(drift),
            )
        self._remember_locked(w, m, c)
        return step

    def _read_cont_locked(self) -> Optional[float]:
        if self._cont is None:
            return None
        try:
            return float(self._cont())
        except Exception as e:  # noqa: BLE001
            logger.warning("Clock ledger: sleep-inclusive clock unreadable (%s)", e)
            return None

    def _remember_locked(self, w: float, m: float, c: Optional[float] = None) -> None:
        self._anchor_cont = None if c is None else w - c
        self._anchor = w - m
        self._last_wall = w
        self._last_mono = m

    def _trim_locked(self) -> None:
        """Keep at most MAX_SEGMENTS. Closed segments that never measured a
        wrong clock go first (a run of sleeps with no heartbeat between makes
        many). When a segment that DID measure one must go, its evidence is
        kept in _evidence_until: what it covered is then held, never sent as
        recorded."""
        while len(self._segments) > MAX_SEGMENTS:
            victim = next(
                (s for s in self._segments
                 if s is not self._open and not is_skewed_offset(s.offset)),
                self._segments[0],
            )
            if is_skewed_offset(victim.offset):
                ended = victim.end if victim.end is not None else (self._last_wall or 0.0)
                self._evidence_until = max(
                    self._evidence_until, ended + EVIDENCE_WINDOW_SECONDS
                )
            self._segments.remove(victim)

    def record_measurement(
        self,
        server_epoch: float,
        *,
        request_started: Optional[float] = None,
        response_received: Optional[float] = None,
    ) -> float:
        """Record one heartbeat's ``server_time``. Returns the offset
        (``server - local``, seconds).

        ``request_started``: the wall time the request was sent. The server
        stamped its time somewhere inside the round trip, so the reading is
        compared with the MIDPOINT; a round trip longer than
        MAX_READING_ROUND_TRIP_SECONDS is too vague to confirm or split a
        segment with, so it is reported and counted as unusable.

        ``response_received``: the wall time the answer came back. It ends the
        round trip, so work the caller did after the answer (server commands,
        version checks) never widens it. Defaults to now."""
        with self._lock:
            self._observe_locked()
            w = self._last_wall
            assert self._open is not None and w is not None
            end = w
            if response_received is not None and response_received <= w:
                end = response_received
            local = end
            if request_started is not None and request_started <= end:
                local = (end + request_started) / 2
            offset = server_epoch - local
            self._latest_offset = offset
            if request_started is not None and end - request_started > MAX_READING_ROUND_TRIP_SECONDS:
                self._open.unusable += 1
                logger.info(
                    "Clock check skipped: heartbeat round trip %.0fs is too "
                    "long to measure the clock by", end - request_started,
                )
            else:
                self._record_reading_locked(offset, w)
            snapshot = self._snapshot_locked()
        self._write(snapshot)
        return offset

    def note_unusable_reading(self) -> None:
        """A heartbeat succeeded but carried no usable ``server_time``."""
        with self._lock:
            self._observe_locked()
            if self._open is not None:
                self._open.unusable += 1
            snapshot = self._snapshot_locked()
        self._write(snapshot)

    def wants_first_reading(self) -> bool:
        """True ONCE per clock setting, before this run has any reading of it:
        the caller heartbeats before sending, so nothing is decided against
        a clock nobody checked (measure first)."""
        with self._lock:
            seg = self._open
            if seg is None or seg.offset is not None or seg.reading_requested:
                return False
            seg.reading_requested = True
            return True

    def _record_reading_locked(self, offset: float, w: float) -> None:
        seg = self._open
        assert seg is not None
        if seg.offset is None:
            seg.offset = offset
            seg.confirmations = 1
        elif abs(offset - seg.offset) <= AGREEMENT_SECONDS:
            # Keep the FIRST offset: a re-sent event must be corrected to
            # the same time every time, not jitter by the request latency.
            seg.confirmations += 1
        else:
            # The offset moved by less than a detectable step but more than
            # jitter (drift, or two imprecise readings). Start a new segment
            # rather than rewrite the offset events were already corrected
            # with. NOT by_step: the wall clock did not jump, so a span that
            # started under the old reading and grew past it still belongs to
            # it (covered by its start), rather than to neither.
            seg.end = w
            seg.by_split = True
            self._open = _Segment(start=w, end=None, offset=offset, confirmations=1)
            self._segments.append(self._open)
            self._trim_locked()
        self._merge_with_previous_locked()

    def _merge_with_previous_locked(self) -> None:
        """Join the current segment to the one before it when both measured
        the same offset: the clock was not changed between them (a sleep or a
        restart), so the gap between them was under the same setting too."""
        if len(self._segments) < 2 or self._open is not self._segments[-1]:
            return
        prev, cur = self._segments[-2], self._segments[-1]
        if prev.offset is None or cur.offset is None:
            return
        if abs(prev.offset - cur.offset) > AGREEMENT_SECONDS:
            return
        prev.end = None
        prev.by_step = False
        prev.by_split = False
        prev.after_step = cur.after_step and not prev.stable
        prev.confirmations += cur.confirmations
        prev.absorbed_starts.extend([cur.start, *cur.absorbed_starts])
        self._segments.pop()
        self._open = prev

    # -- reading -----------------------------------------------------------

    @property
    def latest_offset(self) -> Optional[float]:
        """The most recent measurement this process made, or None."""
        with self._lock:
            return self._latest_offset

    def is_skewed(self) -> bool:
        return is_skewed_offset(self.latest_offset)

    def offset_at(self, wall_epoch: float) -> Optional[float]:
        """The confirmed wrong-clock offset in force at ``wall_epoch`` (a time
        read off this computer's clock), or None when it was right, unknown,
        or ambiguous. Used to move an ActivityWatch checkpoint written under a
        wrong clock to the true time it stood for."""
        with self._lock:
            w = self._wall()
            hits = [s for s in self._segments if s.covers(wall_epoch, wall_epoch, w)]
            if len(hits) != 1 or not hits[0].stable:
                return None
            offset = hits[0].offset
            return offset if is_skewed_offset(offset) else None

    def refusal_mark(self) -> Optional[RefusalMark]:
        """The current clock setting and wall time, taken around a send so a
        ``too_new`` refusal can later be tied to the setting it happened
        under (see ``_refusal_explained_locked``). None before the first
        observation."""
        with self._lock:
            if self._open is None:
                return None
            return RefusalMark(self._open.start, self._wall())

    def wants_measurement(self) -> bool:
        """True while the current clock setting has not been confirmed, so
        the caller should heartbeat now rather than at its usual cadence."""
        with self._lock:
            return self._open is not None and not self._open.stable

    def _evidence_locked(self, now_wall: float) -> bool:
        """A wrong clock was measured recently on this device (this process or
        a persisted earlier one). While true, an event whose time cannot be
        checked is held or deferred instead of being sent as recorded."""
        if now_wall <= self._evidence_until:
            return True
        for seg in self._segments:
            if not is_skewed_offset(seg.offset):
                continue
            if seg.end is None or seg.end >= now_wall - EVIDENCE_WINDOW_SECONDS:
                return True
        return False

    def _unmeasured_among_healthy_neighbours_locked(self, seg: _Segment) -> bool:
        """``seg`` is a closed segment that never got a reading, it ended in a
        forward jump PROVED to be a sleep, and the nearest MEASURED segment on
        each side (one on each side is required) confirmed a right clock.
        Then nothing shows it was wrong. Only the current open segment is
        covered elsewhere (``unmeasurable``).

        Why "proved": a forward jump has two causes that look identical in
        the wall clock. (a) The machine slept: time really passed and the
        clock was right throughout. (b) The clock RAN BEHIND while the agent
        was offline and NTP stepped it forward (or it was set back and later
        fixed forward): events recorded in it carry the wrong time and would
        go out early, possibly on the wrong day. Only a sleep-inclusive
        monotonic clock separates them (see ``_platform_sleep_inclusive_clock``)
        and it only works within one process, so the evidence is recorded on
        the segment when the jump is seen (``closed_by_sleep``) and persisted.

        Trade-off: where the proof is missing (a restart between the jump and
        its observation, a platform without such a clock, state saved by an
        older version) the segment is NOT passed, so an offline restart after
        a skew episode can still hold good events. That is the safe
        direction: a held hour is counted and visible, an hour sent at the
        wrong time is not."""
        if seg is self._open or seg.end is None or seg.offset is not None:
            return False
        if not seg.closed_by_sleep:
            # Closed by a clock SET BACK, by a forward jump that was a clock
            # STEP, or by a jump nobody could classify: real or possible
            # evidence the clock was moved. Held.
            return False
        try:
            i = self._segments.index(seg)
        except ValueError:
            return False

        def nearest(rng) -> Optional[_Segment]:
            for j in rng:
                if self._segments[j].offset is not None:
                    return self._segments[j]
            return None

        before = nearest(range(i - 1, -1, -1))
        after = nearest(range(i + 1, len(self._segments)))
        return all(
            n is not None and n.stable and not is_skewed_offset(n.offset)
            for n in (before, after)
        )

    def _gap_owner_locked(self, start: float) -> Optional[_Segment]:
        """The clock setting an UNCOVERED event was recorded under, when only
        one fits. An event between two measured settings A and B (the agent
        was not running, or the change fell between observations) was
        recorded under one of them; its true time under each is ``start +
        offset``, and only a setting that puts it INSIDE the gap's true-time
        interval can have recorded it. Ambiguous or unmeasured: None."""
        owners = []
        segs = self._segments
        for a, b in zip(segs, segs[1:]):
            if a.end is None or not (a.stable and b.stable):
                continue
            for seg in (a, b):
                if _fits_true_gap(start, seg.offset, a, b) and seg not in owners:
                    owners.append(seg)
        if len(owners) != 1:
            return None
        return owners[0]

    def _later_setting_could_own_locked(self, owner: _Segment, start: float) -> bool:
        """``owner`` is the only segment whose WALL range covers an event, but
        a later setting with a reading could have recorded it too. A segment saved
        by a process that quit covers wall times past its end (the shutdown
        tail, the growing end of a skewed clock), while the next setting is
        only seen from the relaunch on: a clock fixed while the agent was not
        running leaves events between the fix and the relaunch that fit both.
        The test is ``_gap_owner_locked``'s: a later setting ``b`` could own
        the event when ``start + b.offset`` falls between the owner's true end
        and ``b``'s true start. Settings that agree on the offset give the
        same true time either way, so they are never ambiguous.

        Unlike ``_gap_owner_locked`` (which PICKS an owner and so needs both
        settings confirmed), any reading of ``b`` counts here, an unconfirmed
        one included: this only ever withholds a send, and a single reading
        is already evidence the clock was set differently."""
        if owner.end is None or owner.offset is None:
            return False
        later = None
        for i, seg in enumerate(self._segments):
            if seg is owner:
                later = self._segments[i + 1:]
                break
        if later is None:
            # Unreachable (owner comes from this list under the same lock);
            # if it ever happens, ambiguous is the safe answer: held.
            logger.warning("Clock ledger: owning segment not in the ledger; holding")
            return True
        for b in later:
            if b.offset is None or abs(b.offset - owner.offset) <= AGREEMENT_SECONDS:
                continue
            if _fits_true_gap(start, b.offset, owner, b):
                return True
        return False

    def decide(
        self,
        event: object,
        *,
        prior_too_new: bool = False,
        refused_under: Optional[RefusalMark] = None,
    ) -> ClockDecision:
        """What to do with one event before it goes on the wire.

        ``prior_too_new``: the server already refused this event as dated in
        the future, so it was recorded under a clock that was ahead.
        ``refused_under``: the clock setting that refusal happened under,
        when it was recorded (``parse_refusal_mark``); None when unknown.

        Every DEFER is bounded twice. It waits on a reading of the current
        clock setting, and after UNUSABLE_READINGS_LIMIT heartbeats that
        answered without one the setting is trusted on its single reading,
        or (no reading at all) events recorded under it are handled as
        before #336, past evidence or not. A heartbeat that FAILED proves
        nothing about the clock and does not count. While the heartbeat
        fails for days, the queue's own retention eviction
        (OfflineQueue.evict_unstorable, EVENT_RETENTION_DAYS) is the bound:
        it MOVES the row to the dead-letter table, counted and reported,
        never drops it silently. A row the server itself refused as
        ``too_new`` is still never sent unattributed.
        """
        with self._lock:
            return replace(
                self._decide_locked(event, prior_too_new, refused_under),
                now_offset=self._now_offset_locked(),
            )

    def _now_offset_locked(self) -> Optional[float]:
        """``ClockDecision.now_offset``: the real time is this computer's
        "now" plus this, or None while the current setting is unconfirmed."""
        seg = self._open
        if seg is None:
            return None if self._evidence_locked(self._wall()) else 0.0
        if seg.stable:
            return seg.offset if is_skewed_offset(seg.offset) else 0.0
        if seg.unmeasurable:
            return 0.0
        return None

    def _refusal_explained_locked(
        self, owner: _Segment, start: float, mark: Optional[RefusalMark]
    ) -> bool:
        """A ``too_new`` refusal is explained by ``owner``'s offset, so the
        row may be corrected by it, only when all of these hold:

        * the refusal happened under ``owner`` itself (the recorded mark names
          its start). A refusal under an EARLIER setting says nothing about
          this one: a row refused under +8 days lands inside a +3 day
          segment's wall range once that clock passes its timestamp, and
          correcting it by -3 days still misdates it by 5;
        * the row was recorded before the refusal on that same clock
          (corrected time <= refusal time);
        * sent as recorded, the server, at the refusal's true time ``wall +
          offset``, would have refused it (a right clock, or an offset too
          small, does not explain it).

        No mark (every pre-upgrade row, a row sent corrected, a clock change
        during the send): not explained, held. A mark naming a segment later
        merged into ``owner`` names ``owner``: the merge already established
        they are one clock setting with one offset."""
        if mark is None or owner.offset is None:
            return False
        if not owner.names(mark):
            return False
        if start > mark.wall + _EDGE_SLACK_SECONDS:
            return False
        return start > mark.wall + owner.offset + SKEW_TOLERANCE_SECONDS

    def _decide_locked(
        self, event: object, prior_too_new: bool,
        refused_under: Optional[RefusalMark] = None,
    ) -> ClockDecision:
        if not isinstance(event, dict):
            return ClockDecision(Verdict.PASS)
        start = _parse_ts(event.get("timestamp"))
        if start is None:
            # Unreadable timestamps are the queue's business (is_event_storable).
            return ClockDecision(Verdict.PASS)
        end = start + _duration(event)
        w = self._wall()
        open_seg = self._open
        suspect = prior_too_new or self._evidence_locked(w)
        # What the clock reads against real time NOW, only once trusted:
        # judging "dated in the future" (a terminal HOLD) against an
        # unconfirmed clock would hold good events right after someone
        # sets the clock, so those cases wait instead.
        # Deliberately NOT _now_offset_locked (ClockDecision.now_offset, the
        # queue's day-scale age correction): the future-dated test needs the
        # RAW reading, an in-tolerance one included (rounding it to 0.0 moves
        # the HOLD boundary by up to SKEW_TOLERANCE_SECONDS against the
        # server's own), and no reading at all on an unmeasurable clock
        # (where now_offset is 0.0) so nothing there is held as "future".
        cur_ok = open_seg is not None and open_seg.stable
        current_reading = open_seg.offset if cur_ok else None
        waiting = open_seg is not None and not cur_ok and not open_seg.unmeasurable

        def wait_or(verdict: ClockDecision, why: str) -> ClockDecision:
            if waiting:
                return ClockDecision(Verdict.DEFER, reason=why)
            return verdict

        if waiting and (
            open_seg.after_step or suspect or is_skewed_offset(open_seg.offset)
        ):
            # The clock just changed, or is (or recently was) wrong, and
            # this run has not confirmed it yet.
            return ClockDecision(
                Verdict.DEFER, reason="checking the computer clock first"
            )

        candidates = [s for s in self._segments if s.covers(start, end, w)]
        if len(candidates) == 1:
            owner: Optional[_Segment] = candidates[0]
            if self._later_setting_could_own_locked(owner, start):
                # Two clock settings fit and they disagree on the true
                # time: held, never corrected by the wrong one.
                why = "the computer clock was changed while the agent was not running"
                return wait_or(ClockDecision(Verdict.HOLD, reason=why), why)
        elif not candidates:
            owner = self._gap_owner_locked(start)
        else:
            owner = None

        if (
            owner is not None and owner.stable and prior_too_new
            and not self._refusal_explained_locked(owner, start, refused_under)
        ):
            # The server found this row dated in the future when it was
            # sent. A right clock cannot have recorded it, and a wrong one
            # explains it only when the refusal happened under that same
            # setting (_refusal_explained_locked). A segment covering it in
            # wall time is otherwise not evidence of its true time: held,
            # never sent. Explained: corrected below like any other row.
            why = "rejected by the server as dated in the future"
            return wait_or(ClockDecision(Verdict.HOLD, reason=why), why)

        if owner is not None and owner.stable:
            offset = owner.offset if is_skewed_offset(owner.offset) else 0.0
            true_start = start + offset
            if current_reading is not None:
                if true_start > w + current_reading + SKEW_TOLERANCE_SECONDS:
                    return ClockDecision(
                        Verdict.HOLD,
                        reason="dated in the future even after clock correction",
                    )
            elif true_start > w + SKEW_TOLERANCE_SECONDS and waiting:
                return ClockDecision(
                    Verdict.DEFER, reason="dated ahead of this computer's clock"
                )
            if offset:
                return ClockDecision(Verdict.CORRECT, offset=offset)
            return ClockDecision(Verdict.PASS)

        if (
            owner is open_seg
            and open_seg is not None
            and open_seg.unmeasurable
            and not prior_too_new
        ):
            # Recorded under a setting the heartbeat cannot measure: as
            # before #336 (the bound on waiting), whatever happened before.
            suspect = False
        if (
            suspect
            and owner is not None
            and not prior_too_new
            and self._unmeasured_among_healthy_neighbours_locked(owner)
        ):
            # An unmeasured CLOSED segment (a run that restarted offline,
            # then ended at a lid close) is held only on real evidence
            # that THIS stretch ran under a wrong clock. Skew somewhere
            # else on the device in the last 8 days is not that evidence:
            # the nearest measured segments on both sides read right, so
            # it is handled as it would be on a device with no history
            # (sent as recorded). A skewed neighbour, a neighbour that
            # was never measured, or a server "too_new" refusal keeps the
            # hold or wait.
            suspect = False
        if suspect:
            if owner is not None:
                why = "recorded while the computer clock was never confirmed"
            elif len(candidates) > 1:
                why = "the computer clock was changed during this span"
            elif prior_too_new:
                why = "rejected by the server as dated in the future"
            else:
                why = "recorded before the computer clock could be checked"
            return wait_or(ClockDecision(Verdict.HOLD, reason=why), why)

        # No sign of a wrong clock: send as recorded, unless it is dated
        # in the future, which a correct clock cannot record.
        if current_reading is None:
            if start > w + SKEW_TOLERANCE_SECONDS and waiting:
                return ClockDecision(
                    Verdict.DEFER,
                    reason="dated ahead of this computer's clock; checking the time first",
                )
            return ClockDecision(Verdict.PASS)
        if start > w + current_reading + SKEW_TOLERANCE_SECONDS:
            return ClockDecision(Verdict.HOLD, reason="dated in the future")
        return ClockDecision(Verdict.PASS)


def corrected_copy(event: dict, offset: float) -> dict:
    """The wire copy of ``event`` with its timestamp moved by ``offset``.

    Never mutates ``event``: callers re-queue their own dicts on failure, and
    the queue must keep the AS-RECORDED time so the next attempt is corrected
    once, from the ledger, rather than corrected twice."""
    start = _parse_ts(event.get("timestamp"))
    if start is None or not offset:
        return event
    copy = dict(event)
    copy["timestamp"] = datetime.fromtimestamp(start + offset, tz=timezone.utc).isoformat()
    return copy
