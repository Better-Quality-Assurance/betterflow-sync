"""Decide whether to ask "Were you in a meeting?", and upload only on a Yes.

A "yes" adds paid hours, so every uncertain path ends in "not counted".

``MeetingQuestion.offer`` is called when an idle stretch has just ended because
the PERSON came back (IdleManager decides that). It asks only when ALL hold:

* the server switched the feature on (``capabilities.meeting_confirm``);
* the question is released on this platform (macOS only for now, see
  ``meeting_dialog.is_released``) and nobody is mid-question;
* Teams was the front window when the stretch began (``front_was_teams``);
* the whole quiet stretch is at most 4 hours, before any clipping;
* working hours leave at least the idle threshold of it: it is clipped by the ONE
  working-hours rule (``WorkingHoursConfig.clip_span``), so the dialog shows
  exactly the span that will be uploaded;
* a person is logged in, and the span has not been asked about already.

The dialog runs on its own daemon thread, so sync and the idle tick never wait
on it. Only an explicit Yes (``DialogResult.outcome == YES``) counts: No, a
timeout and a broken dialog all end in "not counted", and a broken one is also
reported (``on_failed``). After a Yes it re-checks that the capability is still
on and that the same person is still logged in, then uploads exactly that span.

Every Teams span that is offered or refused logs one INFO line with the reason.
No window title or URL is ever logged.
"""

import logging
import threading
from collections import OrderedDict
from datetime import datetime
from typing import Callable, Optional

try:
    from . import meeting_dialog
    from .config import MEETING_CONFIRM_MAX_SPAN_SECONDS as MAX_SPAN_SECONDS
except ImportError:  # PyInstaller bundle (src/ is import root)
    import meeting_dialog
    from config import MEETING_CONFIRM_MAX_SPAN_SECONDS as MAX_SPAN_SECONDS

logger = logging.getLogger(__name__)

# MAX_SPAN_SECONDS (imported above, defined in config.py so the sync engine does
# not import this dialog module): longest span ever asked about or uploaded.


class MeetingQuestion:
    #: How many already-asked spans are remembered (one question per span).
    MAX_REMEMBERED = 64

    def __init__(
        self,
        *,
        is_enabled: Callable[[], bool],
        session: Callable[[], tuple],
        upload: Callable[[datetime, datetime], None],
        clip: Callable[[datetime, datetime], Optional[tuple]],
        ask: Callable[[datetime, datetime], "meeting_dialog.DialogResult"] = meeting_dialog.ask,
        min_span_seconds: float,
        supported: Callable[[], bool] = meeting_dialog.is_released,
        on_failed: Optional[Callable[["meeting_dialog.DialogResult"], None]] = None,
    ) -> None:
        self._is_enabled = is_enabled
        # (logged_in, who): who must be equal at ask time and at answer time.
        self._session = session
        self._upload = upload
        # (start, end) -> (start, clipped_end) or None: the working-hours rule.
        # Required, no default: a default that clips nothing would fail open.
        self._clip = clip
        self._ask = ask
        self._on_failed = on_failed
        self._min_span = float(min_span_seconds)
        self._supported = supported
        self._lock = threading.Lock()
        self._busy = False
        self._asked: "OrderedDict[float, None]" = OrderedDict()

    def offer(
        self, start: datetime, end: datetime, front_was_teams: bool
    ) -> Optional[threading.Thread]:
        """Start the question if every condition holds. Returns the dialog thread
        (daemon, already started) or None when no question is asked. Never blocks.
        A span that did not begin in Teams is not our business and logs nothing;
        every Teams span ends in exactly one INFO line, asked or refused."""
        if front_was_teams is not True:
            return None
        try:
            clipped, reason = self._check(start, end)
        except Exception as e:
            logger.info("meeting question not asked: error (%s)", type(e).__name__)
            logger.debug("meeting question check failed: %s", e)
            return None
        if clipped is None:
            logger.info("meeting question not asked: %s", reason)
            return None
        start, end, who = clipped
        key = start.timestamp()
        with self._lock:
            if self._busy:
                reason = "another question is open"
            elif key in self._asked:
                reason = "this span was already asked about"
            else:
                reason = None
                self._busy = True
                self._asked[key] = None
                while len(self._asked) > self.MAX_REMEMBERED:
                    self._asked.popitem(last=False)
        if reason is not None:
            logger.info("meeting question not asked: %s", reason)
            return None
        thread = threading.Thread(
            target=self._run, args=(start, end, who), name="meeting-question", daemon=True
        )
        try:
            thread.start()
        except Exception as e:
            logger.warning("meeting question thread failed to start: %s", e)
            with self._lock:
                self._busy = False
            return None
        logger.info("meeting question asked for a Teams span of %.0f s", (end - start).total_seconds())
        return thread

    def _check(self, start: datetime, end: datetime) -> tuple:
        """((start, end, who) | None, refusal reason). The 4 h limit reads the RAW
        quiet stretch: working hours must not turn a 7 h absence into a 3 h
        meeting. Then the span is clipped to working hours, and the minimum, the
        dialog text and the upload all see that same clipped span."""
        if not self._supported():
            return None, "not released on this platform"
        if not self._is_enabled():
            return None, "server has not enabled it"
        logged_in, who = self._session()
        if logged_in is not True:
            return None, "nobody is logged in"
        if (end - start).total_seconds() > MAX_SPAN_SECONDS:
            return None, "longer than 4 hours"
        clipped = self._clip(start, end)
        if clipped is None:
            return None, "outside working hours"
        start, end = clipped
        span = (end - start).total_seconds()
        if span < self._min_span:
            return None, "too short after working-hours clip"
        return (start, end, who), None

    def _run(self, start: datetime, end: datetime, who) -> None:
        try:
            result = self._ask(start, end)
            outcome = getattr(result, "outcome", None)
            logger.info("meeting question answered: %s", outcome)
            if outcome == meeting_dialog.FAILED:
                self._report_failed(result)
                return
            if outcome != meeting_dialog.YES:
                return
            # Re-check at ANSWER time: the dialog was open for up to two minutes.
            logged_in, who_now = self._session()
            if not self._is_enabled() or logged_in is not True or who_now != who:
                logger.info("meeting confirmed but conditions changed — not counted")
                return
            self._upload(start, end)
        except Exception as e:
            logger.warning("meeting question failed — not counted: %s", e)
        finally:
            with self._lock:
                self._busy = False

    def _report_failed(self, result) -> None:
        logger.warning(
            "meeting dialog failed (exit %s): %s",
            getattr(result, "returncode", None), getattr(result, "stderr", ""),
        )
        if self._on_failed is None:
            return
        try:
            self._on_failed(result)
        except Exception as e:
            logger.debug("meeting dialog failure report failed: %s", e)


def _report_dialog_failure(sync_engine, result) -> None:
    """Send a broken dialog to the error reporter. One fixed fingerprint and a
    one-hour cooldown, so a machine whose dialog breaks every time sends one
    report an hour, not one per idle stretch."""
    reporter = getattr(sync_engine, "error_reporter", None)
    if reporter is None:
        return
    reporter.capture(
        "Meeting question dialog failed",
        level="warning",
        tags={"component": "meeting-question"},
        context={"exit_code": result.returncode, "stderr": result.stderr},
        fingerprint="meeting-dialog-failed",
        dedup_window=3600,
    )


def create_meeting_question(sync_engine, config, session) -> MeetingQuestion:
    """The production wiring. ``session`` returns (logged_in, who)."""
    return MeetingQuestion(
        is_enabled=lambda: config.capabilities.meeting_confirm is True,
        session=session,
        upload=sync_engine.send_meeting_confirmed,
        # Looked up per call: update_from_server REPLACES config.working_hours,
        # so a bound method captured here would keep the old schedule forever.
        clip=lambda start, end: config.working_hours.clip_span(start, end),
        min_span_seconds=config.sync.idle_pause_minutes * 60,
        on_failed=lambda result: _report_dialog_failure(sync_engine, result),
    )
