"""What was the frontmost window just after the last input, and was it Teams?

Fed from the window events the call detector sees, so it reuses window data the
app already has and adds no probe of its own. Only the app name and the URL HOST
are read (never a title), and only a yes/no "is Teams" is KEPT: no app name, URL
or host stays in memory, so it works when titles are hashed and holds nothing
worth reading if the process memory is.

Built for "Were you in a meeting?": the question needs the window in front when
an idle stretch BEGAN, which is gone from live state by the time the person
returns. The watcher polls every ~2 s, so the instant of the last input usually
falls BETWEEN two heartbeats, and the click that brought Teams forward is the
last input of exactly the person we want to ask. So the window that counts is
the one in front just AFTER the last input (``SETTLE_SECONDS`` later, once that
input's effect has landed). Anything uncertain answers False (no question).
"""

import threading
from collections import deque
from datetime import datetime, timedelta

try:
    from .call_detector import is_teams_window
except ImportError:  # PyInstaller bundle (src/ is import root)
    from sync.call_detector import is_teams_window


class FrontWindowLog:
    """A bounded log of (start, end, is_teams) window spans."""

    MAX_ENTRIES = 2000
    #: The window counts as of this long after the last input, so a click that
    #: brings Teams forward (or a switch away) has taken effect.
    SETTLE_SECONDS = 3.0
    #: Longest gap between window events we bridge. The watcher heartbeats every
    #: ~2 s, so anything further from the settle instant is "unknown", not Teams.
    GAP_SECONDS = 4.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # [start, end, is_teams]; newest last. Nothing identifying is kept.
        self._entries: deque = deque(maxlen=self.MAX_ENTRIES)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def record(self, app, url, timestamp: datetime, duration) -> None:
        """Note one window event. The watcher heartbeats ONE growing event per
        unchanged window (same timestamp, growing duration), so an entry with the
        same start and the same Teams-ness is extended, not duplicated. Malformed
        input is ignored: it can never create a Teams entry."""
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
                if entry[0] == timestamp and entry[2] == teams:
                    if end > entry[1]:
                        entry[1] = end
                    return
            self._entries.append([timestamp, end, teams])

    def teams_after(self, when: datetime) -> bool:
        """True only if the window in front just after ``when`` (the last input)
        was Teams. That is the window covering ``when + SETTLE_SECONDS``; if none
        covers it (the instant fell in a gap between heartbeats) the nearest
        window within ``GAP_SECONDS`` of it. EVERY window at that distance must
        be Teams: no window, or two that disagree, is False."""
        try:
            at = when + timedelta(seconds=self.SETTLE_SECONDS)
            with self._lock:
                covering = [e[2] for e in self._entries if e[0] <= at <= e[1]]
                if covering:
                    return all(covering)
                near = []
                for e in self._entries:
                    distance = max((e[0] - at).total_seconds(), (at - e[1]).total_seconds())
                    if distance <= self.GAP_SECONDS:
                        near.append((distance, e[2]))
        except TypeError:  # naive vs aware datetime: unknown, never Teams
            return False
        if not near:
            return False
        nearest = min(d for d, _ in near)
        return all(teams for d, teams in near if d == nearest)
