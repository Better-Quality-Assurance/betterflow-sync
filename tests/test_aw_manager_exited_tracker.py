"""A tracker that keeps EXITING is counted, explained and backed off (#345).

One Mac restarted bf-idle-tracker every sync for days: it exited 255 with
"Another instance is already running", stderr went to DEVNULL, nothing counted
the restarts and the fleet view said healthy.
"""

import itertools
import logging
import platform
import random
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import responses

import src.aw_manager as aw_mod
from src.aw_manager import AWManager
from src.config import Config
from src.sync.bf_client import BetterFlowClient
from tests.test_alert_message_constant import _coordinator, _failed_stats

IDLE = "bf-idle-tracker"
WINDOW = "bf-window-tracker"
SERVER = "bf-data-service"
LOCKED = "[ERROR]: Another instance is already running, quitting.  (aw_client:45)\n"


class Trackers:
    """Fake processes: ``exit_code[name]`` None means it launches and stays up."""

    def __init__(self, monkeypatch):
        self.now = 10_000.0
        self.exit_code = {IDLE: 255}
        self.server_up = True
        self.launches: list[tuple[float, str]] = []
        self.stderr_targets: dict[str, object] = {}
        monkeypatch.setattr(aw_mod.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(aw_mod.subprocess, "Popen", self._popen)
        monkeypatch.setattr(
            aw_mod, "_resolve_binary_path", lambda _dir, name: f"/fake/{name}"
        )

        self.mgr = AWManager()
        self.mgr._get_binaries_dir = lambda: "/fake"
        self.mgr._get_latest_afk_event_age = lambda: None
        self.mgr._get_latest_window_event_age = lambda: None
        self.mgr._window_titles_captured_recently = lambda: None
        self.mgr._window_tracker_reachable = lambda: False
        self.mgr._wait_for_server = lambda: True
        self.mgr._server_responding = lambda: self.server_up

    def _popen(self, args, **kwargs):
        name = args[0].rsplit("/", 1)[-1]
        self.launches.append((self.now, name))
        self.stderr_targets[name] = kwargs["stderr"]
        code = self.exit_code.get(name)
        if code is not None and kwargs["stderr"] is not subprocess.DEVNULL:
            kwargs["stderr"].write(LOCKED.encode())
        proc = MagicMock(pid=1, returncode=code)
        proc.poll.return_value = code
        return proc

    def start(self, *names):
        for name in names or (IDLE,):
            self.mgr._start_component(name, "/fake")
        self.launches.clear()

    def tick(self, times=1, every=60):
        for _ in range(times):
            self.now += every
            self.mgr.restart_if_needed()

    def count(self, name=IDLE):
        return sum(1 for _, launched in self.launches if launched == name)


@pytest.fixture
def trackers(monkeypatch):
    return Trackers(monkeypatch)


# --- telemetry ---------------------------------------------------------------


def test_an_exiting_idle_tracker_shows_even_with_inproc_afk(trackers):
    trackers.mgr.set_inproc_afk_active(True)
    trackers.start()

    trackers.tick(2)

    snap = trackers.mgr.health_snapshot()
    assert snap.get("idle_tracker_exit_streak") == 2
    assert snap["idle_tracker_stale_restarts"] == 0, "stale keeps its meaning"


@responses.activate
def test_the_heartbeat_forwards_the_exit_streak():
    responses.add(
        responses.POST,
        "https://betterflow.eu/api/agent/heartbeat",
        json={"status": "active", "commands": []},
        status=200,
    )
    client = BetterFlowClient(
        api_url="https://betterflow.eu/api/agent", token="t", device_id="d"
    )
    try:
        client.heartbeat(health={"idle_tracker_exit_streak": 7})
    finally:
        client.close()

    assert b'"idle_tracker_exit_streak": 7' in responses.calls[-1].request.body


def test_the_restart_loop_alert_fires_for_an_exiting_tracker(trackers):
    trackers.start()
    coord = _coordinator(_failed_stats([]))
    del coord._monitor_capture_health  # the real one, not the stub
    coord.aw_manager = trackers.mgr

    for _ in range(30):
        trackers.now += 60
        coord._monitor_capture_health()

    alerts = [
        c
        for c in coord.error_reporter.capture.call_args_list
        if c.kwargs.get("fingerprint") == "idle-tracker-restart-loop"
    ]
    assert len(alerts) == 1
    assert alerts[0].kwargs["context"]["stale_restarts"] == 0
    assert alerts[0].kwargs["context"]["idle_tracker_exit_streak"] >= 5


def test_a_recovered_tracker_reports_zero(trackers):
    trackers.start()
    trackers.tick(10)
    assert trackers.mgr.health_snapshot().get("idle_tracker_exit_streak", 0) >= 3

    trackers.exit_code = {}
    trackers.tick(40)

    assert trackers.mgr.health_snapshot().get("idle_tracker_exit_streak") == 0


@pytest.mark.parametrize(
    "stop",
    [
        lambda mgr: mgr.stop(),
        lambda mgr: mgr.set_inproc_afk_active(True),
    ],
    ids=["whole-stack", "idle-tracker-only"],
)
def test_a_tracker_stopped_on_purpose_reports_zero(trackers, stop):
    trackers.mgr._stop_external_when_inproc = True
    trackers.mgr._reap_orphan_processes = lambda *a: None
    trackers.start()
    trackers.tick(10)

    stop(trackers.mgr)

    assert trackers.mgr.health_snapshot().get("idle_tracker_exit_streak") == 0


def _relaunched_after_three_exits(trackers):
    trackers.start()
    trackers.tick(2)
    trackers.exit_code = {}
    trackers.tick()  # third exit in a row: held back
    trackers.tick(every=120)  # relaunched, up for now


def test_alive_for_29_seconds_is_not_a_successful_run(trackers):
    _relaunched_after_three_exits(trackers)
    trackers.tick(every=29)

    proc = trackers.mgr._processes[IDLE]
    proc.poll.return_value = proc.returncode = 255
    trackers.tick()

    assert trackers.mgr.idle_tracker_exit_streak() == 4


def test_alive_for_31_seconds_is_a_successful_run(trackers):
    _relaunched_after_three_exits(trackers)
    trackers.tick(every=31)

    assert trackers.mgr.idle_tracker_exit_streak() == 0


# --- diagnosis ---------------------------------------------------------------


def test_the_log_says_why_the_tracker_exited(trackers, caplog):
    trackers.start()

    with caplog.at_level(logging.WARNING, logger="src.aw_manager"):
        trackers.tick()

    assert any(
        "bf-idle-tracker exited with code 255" in m
        and "Another instance is already running" in m
        for m in caplog.messages
    ), caplog.messages


def test_the_window_tracker_error_output_is_never_captured(trackers):
    """Its stderr could carry a window title into the uploaded log."""
    trackers.start(IDLE, WINDOW)

    assert trackers.stderr_targets[WINDOW] is subprocess.DEVNULL
    assert trackers.stderr_targets[IDLE] is not subprocess.DEVNULL


def test_the_capture_file_is_bounded(trackers):
    trackers.exit_code = {}
    trackers.start()
    path = Config.get_log_dir() / "bf-idle-tracker.stderr.log"
    path.write_bytes(b"x" * (aw_mod.STDERR_CAPTURE_MAX_BYTES + 1))

    trackers.tick()

    assert path.stat().st_size == 0


@pytest.mark.skipif(platform.system() == "Windows", reason="POSIX shell script")
def test_a_real_child_process_leaves_its_reason_behind(tmp_path, monkeypatch, caplog):
    script = tmp_path / "tracker.sh"
    script.write_text(f"#!/bin/sh\necho '{LOCKED.strip()}' >&2\nexit 255\n")
    script.chmod(0o755)
    monkeypatch.setattr(aw_mod, "_resolve_binary_path", lambda _d, _n: str(script))
    mgr = AWManager()
    mgr._get_binaries_dir = lambda: str(tmp_path)

    mgr._start_component(IDLE, str(tmp_path))
    mgr._processes[IDLE].wait(timeout=10)
    mgr._start_component = MagicMock()
    with caplog.at_level(logging.WARNING, logger="src.aw_manager"):
        mgr.restart_if_needed()

    assert "code 255: [ERROR]: Another instance is already running" in caplog.text


def test_the_capture_path_resolves_the_way_the_frozen_app_imports():
    """entry_point puts src/ on sys.path and imports modules top-level, where a
    relative import inside a method raises ImportError on every tracker start."""
    src = Path(aw_mod.__file__).parent
    code = "import aw_manager; aw_manager.AWManager._stderr_path('bf-idle-tracker')"

    done = subprocess.run(
        [sys.executable, "-c", code], cwd=src, capture_output=True, text=True
    )

    assert done.returncode == 0, done.stderr


# --- backoff -----------------------------------------------------------------


def test_repeated_exits_back_off_up_to_the_cap(trackers):
    trackers.start()

    trackers.tick(600)  # ten hours of minute ticks

    times = [t for t, _ in trackers.launches]
    gaps = [int(b - a) for a, b in zip(times, times[1:], strict=False)]
    # Two immediate restarts, then 2, 4, 8, 16 and 30 minutes apart (each gap
    # includes the one tick it takes to notice the next exit).
    assert gaps[:7] == [60, 180, 300, 540, 1020, 1860, 1860], gaps
    assert max(gaps) == aw_mod.EXIT_BACKOFF_MAX + 60


def test_a_successful_run_resets_the_backoff(trackers):
    trackers.start()
    trackers.tick(10)
    trackers.exit_code = {}  # the other instance went away
    trackers.tick(40)  # next retry comes up and stays up
    assert trackers.mgr.idle_tracker_exit_streak() == 0

    trackers.mgr._processes[IDLE].poll.return_value = 255
    trackers.mgr._processes[IDLE].returncode = 255
    before = trackers.count()
    trackers.tick()

    assert trackers.count() == before + 1, "first exit again restarts at once"


def test_a_different_exit_code_starts_a_new_streak(trackers):
    trackers.start()
    trackers.tick(2)
    trackers.exit_code = {IDLE: 1}
    trackers.tick(10)

    assert trackers.mgr.idle_tracker_exit_streak() >= 1
    times = [int(t) for t, _ in trackers.launches]
    assert times[3] - times[2] == 60, "a new code restarts immediately"


def test_a_healthy_tracker_is_left_alone(trackers):
    trackers.exit_code = {}
    trackers.start(SERVER, IDLE, WINDOW)

    trackers.tick(30)

    assert trackers.launches == []
    assert trackers.mgr.idle_tracker_exit_streak() == 0


def test_the_data_server_is_never_held_back(trackers):
    trackers.exit_code = {SERVER: 255}
    trackers.start(SERVER)

    trackers.tick(10)

    assert trackers.count(SERVER) == 10


def test_an_outage_that_kills_everything_leaves_no_watcher_held_back(trackers):
    trackers.exit_code = {}
    trackers.start(SERVER, IDLE, WINDOW)
    trackers.server_up = False
    trackers.exit_code = {SERVER: 1, IDLE: 1, WINDOW: 1}
    for proc in trackers.mgr._processes.values():
        proc.poll.return_value = proc.returncode = 1
    trackers.tick(10)

    trackers.server_up = True
    trackers.exit_code = {}
    before = trackers.count(WINDOW), trackers.count(IDLE)
    trackers.tick()

    assert trackers.count(WINDOW) == before[0] + 1
    assert trackers.count(IDLE) == before[1] + 1
    assert all(p.poll() is None for p in trackers.mgr._processes.values())


def test_the_idle_tracker_comes_back_when_the_server_answers_again(trackers):
    """No server restart here: it is alive but not answering, then it is."""
    trackers.server_up = False
    trackers.exit_code = {IDLE: 1}
    trackers.start(SERVER, IDLE)
    trackers.tick(10)  # deep into the backoff

    trackers.server_up = True
    trackers.exit_code = {}
    before = trackers.count()
    trackers.tick()

    assert trackers.count() == before + 1
    trackers.tick()  # alive past the threshold
    assert trackers.mgr.idle_tracker_exit_streak() == 0


def _every_other_probe_fails():
    answers = itertools.cycle([False, True])
    return lambda: next(answers)


def _one_probe_in_ten_fails():
    rng = random.Random(345)
    return lambda: rng.random() >= 0.10


@pytest.mark.parametrize(
    "probe",
    [_every_other_probe_fails, _one_probe_in_ten_fails],
    ids=["every-other", "one-in-ten"],
)
def test_missed_probes_of_a_healthy_server_keep_the_backoff(trackers, probe):
    trackers.mgr._server_responding = probe()  # exit 255 is not the server's doing
    trackers.start()
    trackers.tick(240, every=30)  # two hours: well into the backoff
    before = trackers.count()

    streaks = []
    for _ in range(120):  # one more hour
        trackers.tick(every=30)
        streaks.append(trackers.mgr.idle_tracker_exit_streak())

    assert trackers.count() - before <= 3
    assert min(streaks) > 0


@pytest.mark.parametrize("missed, lifted", [(2, 0), (3, 1)])
def test_the_server_counts_as_down_after_three_missed_probes(trackers, missed, lifted):
    trackers.start()
    trackers.tick(10)  # deep into the backoff
    before = trackers.count()

    trackers.server_up = False
    trackers.tick(missed, every=5)
    trackers.server_up = True
    trackers.tick(every=5)

    assert trackers.count() - before == lifted


def test_missed_probes_do_not_carry_over_to_the_next_streak(trackers):
    trackers.start()
    trackers.tick(3)
    trackers.server_up = False
    trackers.tick(2, every=5)  # two misses, then the tracker recovers
    trackers.exit_code = {}
    trackers.tick(40)
    assert trackers.mgr.idle_tracker_exit_streak() == 0

    trackers.exit_code = {IDLE: 255}
    proc = trackers.mgr._processes[IDLE]
    proc.poll.return_value = proc.returncode = 255
    trackers.server_up = True
    trackers.tick(5)
    before = trackers.count()
    trackers.server_up = False
    trackers.tick(every=5)  # one miss in the new streak
    trackers.server_up = True
    trackers.tick(every=5)

    assert trackers.count() == before


def test_a_server_restart_lifts_the_idle_backoff(trackers):
    trackers.start(SERVER, IDLE)
    trackers.exit_code = {IDLE: 255}
    trackers.mgr._processes[IDLE].poll.return_value = 255
    trackers.mgr._processes[IDLE].returncode = 255
    trackers.tick(10)

    trackers.mgr._processes[SERVER].poll.return_value = 1
    trackers.mgr._processes[SERVER].returncode = 1
    before = trackers.count()
    trackers.tick()

    assert trackers.count() == before + 1


def test_the_window_tracker_is_never_held_back(trackers):
    trackers.exit_code = {WINDOW: 255}
    trackers.start(WINDOW)

    trackers.tick(10)

    assert trackers.count(WINDOW) == 10
    assert trackers.mgr.idle_tracker_exit_streak() == 0


def test_a_tracker_backing_off_is_not_logged_every_sync(trackers, caplog):
    trackers.start()
    trackers.tick(40)  # deep into the backoff: 30 minutes between launches
    launched = trackers.count()
    while trackers.count() == launched:
        trackers.tick()
    trackers.tick()  # notices that exit and says so, once
    caplog.clear()

    with caplog.at_level(logging.INFO, logger="src.aw_manager"):
        trackers.tick(5)

    assert not [m for m in caplog.messages if IDLE in m], caplog.messages
