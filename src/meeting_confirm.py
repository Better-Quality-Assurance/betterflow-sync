"""Decide whether to ask "Were you in a meeting?", and upload only on a Yes.

A "yes" adds paid hours, so every uncertain path ends in "not counted".

``MeetingQuestion.offer`` is called when an idle stretch has just ended because
the PERSON came back (IdleManager decides that). It asks only when ALL hold:

* the server switched the feature on (``capabilities.meeting_confirm``);
* this platform has a dialog (macOS, Windows) and nobody is mid-question;
* Teams was the front window when the stretch began (``front_was_teams``);
* the span is at least the idle threshold and at most 4 hours;
* a person is logged in, and the span has not been asked about already.

The dialog runs on its own daemon thread, so sync and the idle tick never wait
on it. After an explicit Yes it re-checks that the capability is still on and
that the same person is still logged in, then uploads exactly that span once.
"""

import logging
import threading
from collections import OrderedDict
from datetime import datetime
from typing import Callable, Optional

try:
    from . import meeting_dialog
except ImportError:  # PyInstaller bundle (src/ is import root)
    import meeting_dialog

logger = logging.getLogger(__name__)

#: Longest span that is ever asked about, or uploaded (also enforced server-side).
MAX_SPAN_SECONDS = 4 * 3600


class MeetingQuestion:
    #: How many already-asked spans are remembered (one question per span).
    MAX_REMEMBERED = 64

    def __init__(
        self,
        *,
        is_enabled: Callable[[], bool],
        session: Callable[[], tuple],
        upload: Callable[[datetime, datetime], None],
        ask: Callable[[datetime, datetime], bool] = meeting_dialog.ask,
        min_span_seconds: float,
        supported: Callable[[], bool] = meeting_dialog.is_supported,
    ) -> None:
        self._is_enabled = is_enabled
        # (logged_in, who): who must be equal at ask time and at answer time.
        self._session = session
        self._upload = upload
        self._ask = ask
        self._min_span = float(min_span_seconds)
        self._supported = supported
        self._lock = threading.Lock()
        self._busy = False
        self._asked: "OrderedDict[float, None]" = OrderedDict()

    def offer(
        self, start: datetime, end: datetime, front_was_teams: bool
    ) -> Optional[threading.Thread]:
        """Start the question if every condition holds. Returns the dialog thread
        (daemon, already started) or None when no question is asked. Never blocks."""
        try:
            if front_was_teams is not True:
                return None
            span = (end - start).total_seconds()
            if span < self._min_span or span > MAX_SPAN_SECONDS:
                return None
            if not self._supported() or not self._is_enabled():
                return None
            logged_in, who = self._session()
            if logged_in is not True:
                return None
            key = start.timestamp()
        except Exception as e:
            logger.debug("meeting question not offered: %s", e)
            return None
        with self._lock:
            if self._busy or key in self._asked:
                return None
            self._busy = True
            self._asked[key] = None
            while len(self._asked) > self.MAX_REMEMBERED:
                self._asked.popitem(last=False)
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
        return thread

    def _run(self, start: datetime, end: datetime, who) -> None:
        try:
            answer = self._ask(start, end)
            if answer is not True:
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


def create_meeting_question(sync_engine, config, session) -> MeetingQuestion:
    """The production wiring. ``session`` returns (logged_in, who)."""
    return MeetingQuestion(
        is_enabled=lambda: config.capabilities.meeting_confirm is True,
        session=session,
        upload=sync_engine.send_meeting_confirmed,
        min_span_seconds=config.sync.idle_pause_minutes * 60,
    )
