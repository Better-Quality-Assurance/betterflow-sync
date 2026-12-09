"""Cold start must not spend seconds retrying a tracker server it has not started.

Repro (Martin's Mac, 2026-12-09, every launch since at least 2026-11-27): the
app logged "Auto-login successful", then eight "AW connection failed — reset+retry"
lines over ~3 s, and only then "Capture allowed (startup) — starting trackers".

Mechanism: on a cold start `_apply_capture_policy("startup")` sees the capture
state change from unknown to allowed and calls `_advance_checkpoints_to_now`
BEFORE it starts the trackers. That method asked the tracker server for buckets
four times (window, web, afk, input). All four go to the same `/buckets/`
endpoint, the server is not running yet, and each call goes through AWClient's
3-attempt retry with backoff. Four failures in a row = ~3 s of dead time on
every launch, after which the method gave up anyway.

The fix stops after the first fetch that gets no connection at all, on the
cold-start reason only ("capture_resume"): the other three would ask the same
server the same question. Pause, resume and Private Time keep every fetch. These tests use a REAL AWClient against a local port
with nothing listening, so the connection refusal is the real one.
"""

import contextlib
import re
import socket
from datetime import datetime, timezone
from unittest.mock import Mock

import responses

from src.config import Config
from src.sync import aw_client as aw_mod
from src.sync.activity_analyzer import ActivityAnalyzer
from src.sync.aw_client import AWClient
from src.sync.daily_time_tracker import DailyTimeTracker
from src.sync.sync_engine import SyncEngine


class _FakeQueue:
    account = None
    owner_since = None

    def __init__(self):
        self._cp = {}

    def state_lock(self):
        return contextlib.nullcontext()

    def set_checkpoint(self, bucket_id, ts, event_id=None):
        self._cp[bucket_id] = ts

    def set_checkpoint_forward(self, bucket_id, ts, event_id=None):
        if bucket_id not in self._cp or ts > self._cp[bucket_id]:
            self._cp[bucket_id] = ts

    def get_checkpoint(self, bucket_id):
        return self._cp.get(bucket_id)


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _engine(aw) -> SyncEngine:
    return SyncEngine(aw=aw, bf=Mock(), queue=_FakeQueue(), config=Config(),
                      activity_analyzer=Mock(spec=ActivityAnalyzer),
                      time_tracker=Mock(spec=DailyTimeTracker))


def test_tracker_server_down_is_asked_once_not_four_times(monkeypatch):
    sleeps = []
    monkeypatch.setattr(aw_mod.time, "sleep", lambda s: sleeps.append(s))

    aw = AWClient(host="127.0.0.1", port=_free_port(), timeout=2)
    calls = []
    real_request = aw._session.request

    def counting_request(*a, **kw):
        calls.append(a[1] if len(a) > 1 else kw.get("url"))
        return real_request(*a, **kw)

    # reset_session() swaps the session after each failure; count across swaps.
    real_reset = aw.reset_session

    def reset_and_wrap():
        real_reset()
        nonlocal real_request
        real_request = aw._session.request
        aw._session.request = counting_request

    monkeypatch.setattr(aw, "reset_session", reset_and_wrap)
    aw._session.request = counting_request

    eng = _engine(aw)
    eng._advance_checkpoints_to_now("capture_resume")

    # One fetch with its own retries, not four.
    assert len(calls) == AWClient._CONNECT_ATTEMPTS, calls
    assert len(sleeps) == AWClient._CONNECT_ATTEMPTS - 1, sleeps


@responses.activate
def test_tracker_server_up_still_advances_every_bucket_type():
    """Control: with the server up, every bucket type is still advanced."""
    responses.add(
        responses.GET,
        "http://localhost:5600/api/0/buckets/",
        json={
            bid: {"name": bid, "type": btype, "client": "c", "hostname": "h",
                  "created": "2026-01-01T00:00:00Z"}
            for bid, btype in [
                ("aw-watcher-window_h", "currentwindow"),
                ("aw-watcher-web_h", "aw-watcher-web"),
                ("aw-watcher-afk_h", "afkstatus"),
                ("aw-watcher-input_h", "aw-watcher-input"),
            ]
        },
        status=200,
    )
    responses.add(
        responses.GET,
        re.compile(r"http://localhost:5600/api/0/buckets/.+/events.*"),
        json=[],
        status=200,
    )

    eng = _engine(AWClient())
    before = datetime.now(timezone.utc)
    eng._advance_checkpoints_to_now("capture_resume")

    for bid in ("aw-watcher-window_h", "aw-watcher-web_h",
                "aw-watcher-afk_h", "aw-watcher-input_h"):
        cp = eng.queue.get_checkpoint(bid)
        assert cp is not None and cp >= before, (bid, cp)


@responses.activate
def test_one_read_timeout_with_server_up_does_not_skip_the_other_buckets():
    """Only no-connection stops the loop. A READ timeout means the server is
    up; skipping the remaining fetches would leave their checkpoints behind a
    pause/private window and upload it later."""
    import requests

    url = "http://localhost:5600/api/0/buckets/"
    responses.add(responses.GET, url, body=requests.exceptions.ReadTimeout("slow"))
    responses.add(
        responses.GET,
        url,
        json={
            bid: {"name": bid, "type": btype, "client": "c", "hostname": "h",
                  "created": "2026-01-01T00:00:00Z"}
            for bid, btype in [
                ("aw-watcher-web_h", "aw-watcher-web"),
                ("aw-watcher-afk_h", "afkstatus"),
                ("aw-watcher-input_h", "aw-watcher-input"),
            ]
        },
        status=200,
    )
    responses.add(
        responses.GET,
        re.compile(r"http://localhost:5600/api/0/buckets/.+/events.*"),
        json=[],
        status=200,
    )

    eng = _engine(AWClient())
    before = datetime.now(timezone.utc)
    eng._advance_checkpoints_to_now("private_time")

    for bid in ("aw-watcher-web_h", "aw-watcher-afk_h", "aw-watcher-input_h"):
        cp = eng.queue.get_checkpoint(bid)
        assert cp is not None and cp >= before, (bid, cp)


_FOUR_BUCKETS = {
    bid: {"name": bid, "type": btype, "client": "c", "hostname": "h",
          "created": "2026-01-01T00:00:00Z"}
    for bid, btype in [
        ("aw-watcher-window_h", "currentwindow"),
        ("aw-watcher-web_h", "aw-watcher-web"),
        ("aw-watcher-afk_h", "afkstatus"),
        ("aw-watcher-input_h", "aw-watcher-input"),
    ]
}


@responses.activate
def test_private_time_end_keeps_retrying_through_a_short_server_restart(monkeypatch):
    """The early stop is for the cold start only. Leaving Private Time while
    the tracker server restarts (one fetch's connect retries all refused, then
    it answers) must still advance the buckets the later fetches can reach;
    otherwise their checkpoints stay at Private Time start and the next sync
    uploads the private window. Before the scoping, all four stayed behind."""
    import requests

    monkeypatch.setattr(aw_mod.time, "sleep", lambda s: None)
    url = "http://localhost:5600/api/0/buckets/"
    for _ in range(AWClient._CONNECT_ATTEMPTS):
        responses.add(responses.GET, url,
                      body=requests.exceptions.ConnectionError("refused"))
    responses.add(responses.GET, url, json=_FOUR_BUCKETS, status=200)
    responses.add(
        responses.GET,
        re.compile(r"http://localhost:5600/api/0/buckets/.+/events.*"),
        json=[],
        status=200,
    )

    eng = _engine(AWClient())
    before = datetime.now(timezone.utc)
    eng._advance_checkpoints_to_now("private_time_end")

    for bid in ("aw-watcher-web_h", "aw-watcher-afk_h", "aw-watcher-input_h"):
        cp = eng.queue.get_checkpoint(bid)
        assert cp is not None and cp >= before, (bid, cp)


@responses.activate
def test_one_http_error_with_server_up_does_not_skip_the_other_buckets():
    """Twin of the read-timeout control: an HTTP error means a connection was
    made, so it must not stop the loop, even on the cold-start reason."""
    url = "http://localhost:5600/api/0/buckets/"
    responses.add(responses.GET, url, status=503)
    responses.add(responses.GET, url, json=_FOUR_BUCKETS, status=200)
    responses.add(
        responses.GET,
        re.compile(r"http://localhost:5600/api/0/buckets/.+/events.*"),
        json=[],
        status=200,
    )

    eng = _engine(AWClient())
    before = datetime.now(timezone.utc)
    eng._advance_checkpoints_to_now("capture_resume")

    for bid in ("aw-watcher-web_h", "aw-watcher-afk_h", "aw-watcher-input_h"):
        cp = eng.queue.get_checkpoint(bid)
        assert cp is not None and cp >= before, (bid, cp)
