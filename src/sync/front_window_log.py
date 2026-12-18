"""What was the frontmost window at a given moment, and was it Teams?

Fed from every window event the call detector sees (ActivityWatch and
in-process streams alike), so it reuses window data the app already has and adds
no probe of its own. Only the app name and the URL host are read, never a title,
so it works when titles are hashed.

Built for "Were you in a meeting?": the question needs the window that was
frontmost when an idle stretch BEGAN, which is gone from live state by the time
the person returns. Anything uncertain answers False (not Teams, so no question).
"""

import threading
from collections import deque
from datetime import datetime, timedelta
from typing import Optional

try:
    from .call_detector import is_teams_window
except ImportError:  # PyInstaller bundle (src/ is import root)
    from sync.call_detector import is_teams_window


class FrontWindowLog:
    """A bounded log of (start, end, is_teams) window spans."""

    MAX_ENTRIES = 2000

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # [start, end, is_teams, app_key, url_key]; newest last.
        self._entries: deque = deque(maxlen=self.MAX_ENTRIES)

    def record(self, app, url, timestamp: datetime, duration) -> None:
        """Note one window event. The watcher heartbeats ONE growing event per
        unchanged window (same timestamp, growing duration), so an entry with the
        same start and window is extended, not duplicated. Malformed input is
        ignored: it can never create a Teams entry."""
        try:
            seconds = max(0.0, float(duration))
            end = timestamp + timedelta(seconds=seconds)
            app_key = app if isinstance(app, str) else ""
            url_key = url if isinstance(url, str) else ""
            teams = is_teams_window(app_key, url_key)
        except (TypeError, ValueError, OverflowError, AttributeError):
            return
        with self._lock:
            for entry in reversed(self._entries):
                if entry[0] == timestamp and entry[3] == app_key and entry[4] == url_key:
                    if end > entry[1]:
                        entry[1] = end
                    return
            self._entries.append([timestamp, end, teams, app_key, url_key])

    def teams_at(self, when: datetime) -> bool:
        """True only if at least one logged window covered ``when`` and EVERY
        window covering it was Teams. No covering window (unknown) is False, and
        so is a disagreement between two window streams."""
        try:
            with self._lock:
                covering = [e[2] for e in self._entries if e[0] <= when <= e[1]]
        except TypeError:  # naive vs aware datetime: unknown, never Teams
            return False
        return bool(covering) and all(covering)
