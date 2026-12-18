"""Idle detection: pause/resume sync based on AFK status."""

import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

logger = logging.getLogger(__name__)


class IdleManager:
    """Monitors user idle state and adjusts sync frequency.

    Owns its own _state_lock (leaf lock, no nesting with other locks).
    """

    def __init__(
        self,
        sync_engine,
        tray,
        aw,
        config,
        *,
        on_idle_pause: Optional[Callable[[bool], None]] = None,
        meeting_question=None,
    ) -> None:
        self.sync_engine = sync_engine
        self.tray = tray
        self.aw = aw
        self.config = config
        self._on_idle_pause = on_idle_pause
        # "Were you in a meeting?" (meeting_confirm.MeetingQuestion). None = never ask.
        self._meeting_question = meeting_question

        self._state_lock = threading.Lock()
        self._idle_paused = False
        self._idle_start: Optional[datetime] = None
        self._idle_pause_threshold = config.sync.idle_pause_minutes * 60
        # Most recent system-wake instant, set via record_wake() (called by
        # SystemEventHandler.on_system_wake). Used to clamp idle_start so a
        # post-wake idle pause can never reach back before the machine woke
        # up. See _clamp_to_last_wake for why this matters.
        self._last_wake_ts: Optional[datetime] = None
        # Most recent system sleep / wake, screen lock / unlock, or display
        # off / on, from SystemEventHandler. Unlike _last_wake_ts it never moves
        # idle_start: it only answers "did anything like that fall inside this
        # idle span?", which the meeting question must refuse (record_interruption).
        self._last_interruption_ts: Optional[datetime] = None
        # Most recent instant an engagement context (call / mic meeting / dev
        # session) was observed active. The AFK stream backdates idle to the
        # last real INPUT, so a pause entered right after a hands-off meeting
        # would otherwise send an idle_time span reaching back INTO the
        # meeting the uploaded AFK stream just credited as active — the two
        # records contradict, and idle_time spans exist to carve tracked time.
        self._last_engaged_ts: Optional[datetime] = None
        self._IDLE_SYNC_INTERVAL = 300
        # A healthy AFK watcher heartbeats its current event continuously, so the
        # event's end-time tracks "now". If the latest AFK event ended more than
        # this many seconds ago, the tracker has frozen/crashed/gone blind — its
        # stale 'afk' must NOT be trusted as the live idle state (that is what
        # pins an active user as Idle forever). Generously above any normal
        # heartbeat/poll cadence so only a genuinely dead tracker trips it.
        self._afk_staleness_grace = 120.0

        # In-process input watcher (macOS), injected post-construction by the
        # app after it is created. It holds the MAIN app's Input Monitoring
        # grant, so it is authoritative over the AFK bucket — which comes from
        # bf-idle-tracker, a SEPARATE TCC subject that can be blind (missing
        # the grant) or stuck and report 'afk' while the user is typing. See
        # _has_recent_input(). None on platforms without an in-process watcher
        # (Windows/Linux) or before startup wiring — handled defensively.
        self.input_watcher = None

    @property
    def idle_paused(self) -> bool:
        with self._state_lock:
            return self._idle_paused

    def clear_idle_pause(
        self, send_event: bool = True, *, person_returned: bool = False
    ) -> None:
        """Clear idle pause state and optionally send the idle_time event.

        ``person_returned`` is True ONLY on the two paths where the person
        themselves is back (recent input, AFK cleared). Every other caller (an
        engagement resume, pause, private time, sleep, lock, logout, shutdown)
        leaves it False, so none of them can lead to the meeting question.
        """
        with self._state_lock:
            was_paused = self._idle_paused
            idle_start = self._idle_start
            interrupted = self._interrupted_since(idle_start)
            self._idle_paused = False
            self._idle_start = None
        # The span's end is frozen ONCE, so idle_time and the question cover
        # exactly the same span (_send_status_span would otherwise take its own
        # "now" a moment later).
        end = datetime.now(timezone.utc)
        if was_paused and send_event and idle_start:
            self.sync_engine.send_idle_event(idle_start, end)
            if person_returned:
                self._offer_meeting_question(idle_start, end, interrupted)
        if was_paused and self._on_idle_pause:
            self._on_idle_pause(False)

    def _interrupted_since(self, idle_start: Optional[datetime]) -> bool:
        """True when a sleep, wake, lock, unlock or display change was recorded
        after ``idle_start``. Caller holds _state_lock."""
        if idle_start is None:
            return False
        return any(
            ts is not None and ts > idle_start
            for ts in (self._last_wake_ts, self._last_interruption_ts)
        )

    def _offer_meeting_question(
        self, start: datetime, end: datetime, interrupted: bool = False
    ) -> None:
        """Hand a finished idle span to the meeting question. A span with a
        sleep, lock or display-off inside it is never asked about (the person
        was not necessarily at the machine, and the span is not one stretch of
        Teams). Any failure is swallowed: the question is an extra, it must never
        break resuming."""
        question = self._meeting_question
        if question is None:
            return
        try:
            try:
                front_was_teams = self.sync_engine.teams_was_front_at(start) is True
            except Exception as e:
                logger.debug("front-window lookup failed: %s", e)
                front_was_teams = False
            if front_was_teams and interrupted:
                logger.info(
                    "meeting question not asked: a sleep, lock or display-off fell inside the span"
                )
                return
            question.offer(start, end, front_was_teams)
        except Exception as e:
            logger.warning("meeting question offer failed: %s", e)

    def record_interruption(self, when: Optional[datetime] = None) -> None:
        """Note a system sleep/wake, screen lock/unlock or display off/on. Called
        by SystemEventHandler for EVERY such event, including the ones that
        return early, because an idle span containing any of them must never be
        asked about. Idle spans themselves are untouched (see record_wake)."""
        with self._state_lock:
            self._last_interruption_ts = when or datetime.now(timezone.utc)

    def record_wake(self, wake_ts: Optional[datetime] = None) -> None:
        """Record the most recent system-wake instant.

        Called by SystemEventHandler.on_system_wake as soon as wake fires.
        The idle subsystem otherwise has no wake awareness: after a laptop
        lid-open, if the user doesn't type immediately, bf-idle-tracker
        resumes heartbeating the SAME 'afk' event it had before the suspend
        (its start time never moved), so `aw.get_latest_afk_event()` reports
        an event whose `timestamp` is the last keystroke BEFORE the lid
        closed while its `duration` stretches to cover ~now. Without a wake
        anchor, `check_idle_status` would backdate the resulting idle_start
        to that pre-suspend keystroke, and the idle_time event sent on
        resume would then reach back across the suspend — re-carving real
        work the user logged before closing the lid (undoing the
        server-side sleep-time grace bridge). `_clamp_to_last_wake` uses
        this timestamp to prevent that.
        """
        with self._state_lock:
            self._last_wake_ts = wake_ts or datetime.now(timezone.utc)

    def _clamp_to_last_wake(self, idle_start: datetime) -> datetime:
        """Never let an idle span start before the most recent system wake.

        A no-op for ordinary at-desk idle (no intervening suspend): either no
        wake has ever been recorded, or the idle_start being computed already
        falls after the last wake, so `max()` returns it unchanged. It only
        moves idle_start forward for a pause entered shortly after a resume,
        clamping it to the wake instant instead of a pre-suspend timestamp.
        """
        with self._state_lock:
            last_wake = self._last_wake_ts
        if last_wake is not None and idle_start < last_wake:
            return last_wake
        return idle_start

    def flush_idle_event(self) -> None:
        """Send idle_time event for current idle period (e.g. on shutdown)."""
        with self._state_lock:
            idle_start = self._idle_start
            self._idle_start = None
            self._idle_paused = False
        if idle_start:
            self.sync_engine.send_idle_event(idle_start)

    def _has_recent_input(self, within_seconds: float) -> bool:
        """True if the in-process input watcher observed input within
        `within_seconds`.

        This is the authoritative override for the AFK bucket. bf-idle-tracker
        runs under its own TCC subject and can be blind (no Input Monitoring
        grant) or stuck, emitting 'afk' while the user types — the recurring
        "shows idle while I'm working" report. The in-process watcher DOES hold
        the main app's grant, so positive recent input means the user is NOT
        idle no matter what the AFK bucket claims.

        Conservative by design: no watcher, no observation yet, or any error
        returns False. It can only SUPPRESS a false idle, never fabricate
        activity — so a genuinely idle user is still detected via the AFK path.
        """
        watcher = self.input_watcher
        if watcher is None:
            return False
        try:
            last_input = watcher.get_last_input_at()
        except Exception as e:
            logger.debug("_has_recent_input: input watcher query failed: %s", e)
            return False
        if last_input is None:
            return False
        return (datetime.now(timezone.utc) - last_input) <= timedelta(seconds=within_seconds)

    def _afk_event_age_seconds(self, event) -> Optional[float]:
        """Seconds since the AFK event ended (``timestamp + duration``), or None
        if it can't be computed — a missing/None timestamp or duration (e.g. the
        AW API returned ``{"duration": null}``) is treated as unusable so the
        caller falls back to the OS idle clock rather than raising."""
        try:
            event_end = event.timestamp + timedelta(seconds=event.duration)
            return (datetime.now(timezone.utc) - event_end).total_seconds()
        except (TypeError, AttributeError):
            return None

    def _afk_event_is_current(self, event) -> bool:
        """True if the AFK event still covers ~now.

        The AFK watcher heartbeats its current event (afk OR not-afk), so for a
        healthy tracker the event's end-time tracks now. A frozen/blind/crashed
        tracker stops emitting, leaving an old event as "latest" — typically an
        'afk' whose end is well in the past. Trusting that stale 'afk' is what
        marks an active user Idle indefinitely (no fresh not-afk event ever
        lands to clear it). Returns False for such stale (or malformed) events so
        the caller falls back to the OS idle clock instead.
        """
        age = self._afk_event_age_seconds(event)
        return age is not None and age <= self._afk_staleness_grace

    def _is_in_call(self) -> bool:
        """Whether a call/meeting is active, via the sync engine. Defensive:
        any error (or a sync engine without the method) means 'not in a call'
        so idle detection still works."""
        try:
            return bool(self.sync_engine.is_in_call())
        except Exception:
            return False

    def _is_engaged_without_input(self) -> bool:
        """Whether a non-input engagement context is active — a call/meeting
        (window-title detector), a mic-in-use meeting (system-level signal that
        survives the call window losing focus), OR an active foreground-CPU
        session (Claude Code / build / render in the focused window). Any of
        them suppresses the idle pause: the user is engaged even without
        keyboard/mouse input. Defensive: any error means 'not engaged' so idle
        detection still works.

        A True answer also stamps ``_last_engaged_ts`` so a later idle pause
        can never backdate its idle_start into the engaged span (see
        ``_clamp_to_last_engagement``)."""
        engaged = False
        if self._is_in_call():
            engaged = True
        if not engaged:
            try:
                engaged = bool(self.sync_engine.is_mic_meeting_active())
            except Exception as e:
                logger.debug("_is_engaged_without_input: mic check failed: %s", e)
        if not engaged:
            try:
                engaged = bool(self.sync_engine.is_active_dev_session())
            except Exception as e:
                logger.debug(
                    "_is_engaged_without_input: dev-session check failed: %s", e
                )
        if engaged:
            with self._state_lock:
                self._last_engaged_ts = datetime.now(timezone.utc)
        return engaged

    def _clamp_to_last_engagement(self, idle_start: datetime) -> datetime:
        """Never let an idle span start before the most recent observed
        engagement (call / mic meeting / dev session).

        The AFK stream backdates idle to the last real INPUT, so a pause
        entered right after a hands-off meeting computes idle_start at the
        meeting's first minute. Sending that idle_time span would carve the
        very hour the uploaded AFK stream just credited as active — two
        directly contradictory records for the meeting. A no-op when no
        engagement was ever observed or the idle_start is already later
        (mirrors ``_clamp_to_last_wake``)."""
        with self._state_lock:
            last_engaged = self._last_engaged_ts
        if last_engaged is not None and idle_start < last_engaged:
            return last_engaged
        return idle_start

    def check_idle_status(
        self,
        *,
        logged_in: bool,
        is_on_break: bool,
        reschedule: Callable[[int], None],
        trigger_sync: Callable[[str], None],
    ) -> None:
        """Check AFK bucket - pause sync if user idle for threshold+ minutes."""
        try:
            from .ui.tray import TrayState
        except ImportError:
            from ui.tray import TrayState

        if not logged_in:
            return

        with self._state_lock:
            was_idle_paused = self._idle_paused

        if not was_idle_paused:
            if self.sync_engine.is_paused or self.sync_engine.is_private:
                return
            if is_on_break:
                return

        try:
            # Authoritative override: if the in-process input watcher (which
            # holds the main app's Input Monitoring grant) saw input within the
            # idle threshold, the user is active — regardless of the AFK bucket,
            # which comes from the separate-TCC-subject bf-idle-tracker and can
            # be blind/stuck and report 'afk' while the user types. Without this
            # the blind tracker paints live work as Idle until the health-check
            # restart lands (v1.5.50 still showed this). Checked BEFORE the AFK
            # fetch so positive input short-circuits the whole pause decision.
            if self._has_recent_input(self._idle_pause_threshold):
                if was_idle_paused:
                    logger.info(
                        "Recent in-process input - clearing idle pause "
                        "(AFK bucket was blind/stale)"
                    )
                    self.clear_idle_pause(send_event=True, person_returned=True)
                    reschedule(self.config.sync.interval_seconds)
                    self.tray.set_state(TrayState.SYNCING)
                    trigger_sync("idle_resume_sync")
                return

            is_afk = False
            afk_duration = 0.0
            idle_start: Optional[datetime] = None

            # Canonical AFK read: prefers BetterFlow's bf-idle-tracker bucket
            # over a stale vanilla aw-watcher-afk bucket frozen at 'afk', and
            # falls back to the newest event across all AFK buckets. (Supersedes
            # the inline bucket-preference from #46 — same intent, centralized in
            # AWClient.get_latest_afk_event.)
            latest = self.aw.get_latest_afk_event()
            if latest is not None and self._afk_event_is_current(latest):
                is_afk = latest.status == "afk"
                afk_duration = latest.duration
                idle_start = latest.timestamp
            else:
                # No AFK event, OR the tracker froze on a stale one (end well in
                # the past while a live tracker would be heartbeating now). A
                # stale 'afk' must never pause an active user — fall back to the
                # OS idle clock, which reflects real keyboard/mouse activity
                # independent of the (possibly dead) bf-idle-tracker. On Windows
                # this is the ONLY safety net (no in-process input watcher).
                if latest is not None:
                    age = self._afk_event_age_seconds(latest)
                    logger.debug(
                        "AFK event not current (age=%s) — tracker likely frozen; "
                        "using OS idle clock instead of its '%s' status",
                        f"{age:.0f}s" if age is not None else "unknown",
                        getattr(latest, "status", "?"),
                    )
                system_idle = self._get_system_idle_seconds()
                if system_idle is not None:
                    is_afk = system_idle >= self._idle_pause_threshold
                    afk_duration = system_idle
                    idle_start = datetime.now(timezone.utc) - timedelta(seconds=system_idle)

            if is_afk and afk_duration >= self._idle_pause_threshold:
                engaged = self._is_engaged_without_input()
                if was_idle_paused:
                    # Already idle-paused, but an engagement context (a call, or
                    # an active foreground-CPU session) has since started while
                    # the user stays AFK. They're now engaged (listening/watching
                    # a meeting, or supervising a running session), so resume —
                    # otherwise the span stays painted Idle for as long as they
                    # don't touch the keyboard. The guard below only blocks
                    # ENTERING idle; this is the symmetric exit when engagement
                    # begins during an existing idle pause (Windows has no
                    # in-process input watcher, so AFK never clears on its own).
                    if engaged:
                        logger.info(
                            "Engagement active while idle-paused — resuming to track it"
                        )
                        self.clear_idle_pause(send_event=True)
                        reschedule(self.config.sync.interval_seconds)
                        self.tray.set_state(TrayState.SYNCING)
                        trigger_sync("engaged_resume_sync")
                    # else: still idle with no engagement — stay paused.
                else:
                    # Don't mark idle while the user is engaged without input —
                    # in a call/meeting (listening/watching) or supervising an
                    # active foreground-CPU session (Claude Code / build / render
                    # in the focused window). The AFK watcher is the only idle
                    # signal on Windows (no in-process input watcher), so a long
                    # engaged span otherwise trips this pause and paints the whole
                    # span Idle even though the user was present throughout.
                    if engaged:
                        logger.debug(
                            "AFK for %ds but engaged without input — not pausing as idle",
                            int(afk_duration),
                        )
                        return
                    if idle_start is None:
                        idle_start = datetime.now(timezone.utc)
                    clamped_idle_start = self._clamp_to_last_wake(idle_start)
                    if clamped_idle_start != idle_start:
                        logger.info(
                            "idle_start %s clamped to last wake %s — post-suspend idle "
                            "must not reach back across the sleep",
                            idle_start.isoformat(),
                            clamped_idle_start.isoformat(),
                        )
                    idle_start = clamped_idle_start
                    clamped_idle_start = self._clamp_to_last_engagement(idle_start)
                    if clamped_idle_start != idle_start:
                        logger.info(
                            "idle_start %s clamped to last engagement %s — "
                            "post-meeting idle must not reach back into the "
                            "credited meeting",
                            idle_start.isoformat(),
                            clamped_idle_start.isoformat(),
                        )
                    idle_start = clamped_idle_start
                    logger.info(
                        f"User idle for {int(afk_duration)}s (>= {self._idle_pause_threshold}s) "
                        f"- backing off sync to {self._IDLE_SYNC_INTERVAL}s"
                    )
                    with self._state_lock:
                        self._idle_paused = True
                        self._idle_start = idle_start
                    reschedule(self._IDLE_SYNC_INTERVAL)
                    self.tray.set_state(TrayState.PAUSED, "Idle")
                    if self._on_idle_pause:
                        self._on_idle_pause(True)
            else:
                if was_idle_paused:
                    logger.info("User active again - restoring normal sync interval")
                    self.clear_idle_pause(send_event=True, person_returned=True)
                    reschedule(self.config.sync.interval_seconds)
                    self.tray.set_state(TrayState.SYNCING)
                    trigger_sync("idle_resume_sync")

        except Exception as e:
            logger.warning("Idle check error: %s", e)

    @staticmethod
    def _get_system_idle_seconds() -> Optional[float]:
        """OS-level idle duration (seconds since last keyboard/mouse input).

        macOS: HIDIdleTime via ioreg. Windows: GetLastInputInfo via ctypes —
        this is Windows' safety net against a frozen bf-idle-tracker (Windows
        has no in-process input watcher), giving it the same real-activity
        signal macOS gets. Returns None on Linux / on any error. Implementation
        is shared with SyncEngine via sync.os_idle (single source of the
        platform syscalls)."""
        try:
            from .sync.os_idle import get_system_idle_seconds
        except ImportError:
            from sync.os_idle import get_system_idle_seconds
        return get_system_idle_seconds()
