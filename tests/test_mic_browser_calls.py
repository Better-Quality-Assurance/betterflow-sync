"""Browser calls on Windows: what the mic detector credits TODAY, pinned.

Why this file exists: the feature request was "count active Teams and Zoom calls
held in a web browser". Reading ``mic_activity.py`` showed a browser that holds
the microphone is ALREADY credited on Windows, for ANY site, because the browser
executables are on the conferencing list and ``mic_signal`` defaults to True.
Nothing here changes behaviour. These tests pin the constraints Dot set, each one
as a property of the existing path, so a later change cannot break them silently:

  * an open / background / audible tab alone is not a call (mic must be HELD);
  * browser + desktop signals for one span never add (union, not sum);
  * nothing but {app, call_type, status, synthetic} leaves the device;
  * a reconnect inside the off-grace keeps ONE span; a wedged mic stops at the cap;
  * macOS is unchanged (no detector at all).

``WindowsMicProbe`` is driven through a fake ``winreg`` carrying the real
consent-store key shape (NonPackaged keys encode the exe path with ``#``), so
the exe-name extraction and the conferencing match are exercised together.
"""

import json
import sys
import time
import types
from datetime import datetime, timedelta, timezone

import pytest

from src.config import Config
from src.sync.afk_source import AfkSource
from src.sync.mic_activity import (
    MicActivityDetector,
    MicSample,
    WindowsMicProbe,
    create_mic_detector,
)

CHROME_KEY = "C:#Program Files#Google#Chrome#Application#chrome.exe"
EDGE_KEY = "C:#Program Files (x86)#Microsoft#Edge#Application#msedge.exe"
TEAMS_DESKTOP_KEY = "MSTeams_8wekyb3d8bbwe"
RECORDER_KEY = "C:#Program Files#Audacity#audacity.exe"

# Exactly the keys a mic span may carry. Anything added here widens what leaves
# the device and needs the owner's sign-off (disclosure_baseline.py).
ALLOWED_DATA_KEYS = {"app", "call_type", "status", "synthetic"}


def _ts(minutes: float = 0) -> datetime:
    return datetime(2026, 12, 6, 9, 0, 0, tzinfo=timezone.utc) + timedelta(minutes=minutes)


def _fake_winreg(entries: dict) -> types.SimpleNamespace:
    """A winreg stand-in. ``entries`` maps NonPackaged key name -> (start, stop).

    Only the NonPackaged hive is populated; the packaged root is empty, which is
    what a machine with only classic desktop browsers looks like.
    """
    root = (
        r"Software\Microsoft\Windows\CurrentVersion"
        r"\CapabilityAccessManager\ConsentStore\microphone"
    )
    nonpackaged = root + r"\NonPackaged"

    class _Key:
        def __init__(self, path, values=None):
            self.path = path
            self.values = values or {}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def OpenKey(parent, name):  # noqa: N802 - mirrors winreg
        if parent == "HKCU":
            if name == nonpackaged:
                return _Key(nonpackaged)
            if name == root:
                return _Key(root)
            raise OSError("no such key")
        if isinstance(parent, _Key) and parent.path == nonpackaged and name in entries:
            start, stop = entries[name]
            return _Key(name, {"LastUsedTimeStart": start, "LastUsedTimeStop": stop})
        raise OSError("no such key")

    def EnumKey(key, index):  # noqa: N802
        if key.path == nonpackaged:
            names = list(entries)
            if index < len(names):
                return names[index]
        raise OSError("no more")

    def QueryValueEx(key, name):  # noqa: N802
        return key.values[name], 4

    return types.SimpleNamespace(
        HKEY_CURRENT_USER="HKCU",
        OpenKey=OpenKey,
        EnumKey=EnumKey,
        QueryValueEx=QueryValueEx,
    )


HELD = (133_000_000_000_000_000, 0)  # started, not stopped = mic in use now
RELEASED = (133_000_000_000_000_000, 133_000_000_000_500_000)  # stopped
NEVER_USED = (0, 0)  # granted, never used


class _ScriptedProbe:
    def __init__(self, sample: MicSample):
        self.current = sample

    def sample(self) -> MicSample:
        return self.current


def _detector(probe, **kw) -> MicActivityDetector:
    base = dict(
        hostname="winhost",
        probe=probe,
        min_session_seconds=30.0,
        max_credit_seconds=14400.0,
        off_grace_seconds=90.0,
    )
    base.update(kw)
    return MicActivityDetector(**base)


def _windows_sample(monkeypatch, entries) -> MicSample:
    monkeypatch.setitem(sys.modules, "winreg", _fake_winreg(entries))
    return WindowsMicProbe().sample()


class TestBrowserHoldingTheMicIsACall:
    @pytest.mark.parametrize("key", [CHROME_KEY, EDGE_KEY])
    def test_browser_holding_mic_is_attributed_and_credited(self, monkeypatch, key):
        # An active Teams/Zoom call in a browser: the browser exe holds the mic.
        sample = _windows_sample(monkeypatch, {key: HELD})
        assert sample.in_use is True
        assert len(sample.apps) == 1 and sample.apps[0].endswith(".exe")

        det = _detector(_ScriptedProbe(sample))
        det.observe(_ts(0))
        assert det.is_active(), "a browser holding the mic is a credited call"
        det.observe(_ts(10))
        ev = det.flush()
        assert ev is not None and ev["data"]["call_type"] == "mic"

    def test_idle_tab_mic_not_held_is_not_a_call(self, monkeypatch):
        # Idle Teams tab, or YouTube with sound: the browser played audio but
        # never opened the microphone, so its consent-store entry is released.
        sample = _windows_sample(monkeypatch, {CHROME_KEY: RELEASED})
        assert sample.in_use is False
        det = _detector(_ScriptedProbe(sample))
        for m in range(0, 30):
            det.observe(_ts(m))
        assert not det.is_active()
        assert det.get_last_active_at(None, _ts(30)) is None, "no AFK credit either"

    def test_granted_but_never_used_is_not_a_call(self, monkeypatch):
        sample = _windows_sample(monkeypatch, {CHROME_KEY: NEVER_USED})
        assert sample.in_use is False

    def test_mic_held_by_a_recorder_is_not_a_call(self, monkeypatch):
        sample = _windows_sample(monkeypatch, {RECORDER_KEY: HELD})
        det = _detector(_ScriptedProbe(sample))
        det.observe(_ts(0))
        assert not det.is_active()

    def test_browser_holding_mic_on_any_site_is_credited_today(self, monkeypatch):
        # CHARACTERISATION, and the owner decision this PR flags. The detector
        # cannot see which tab holds the mic: the consent store names the
        # browser exe, never a site. So a Google Meet call, a Discord-in-browser
        # call and a voice-recorder web app are all credited alike. Teams and
        # Zoom in a browser are therefore already covered; narrowing to those
        # domains would drop Meet and the rest. If this test is changed, that is
        # a billing-behaviour change and needs the owner.
        for _site in ("meet.google.com", "discord.com", "online-voice-recorder.com"):
            sample = _windows_sample(monkeypatch, {CHROME_KEY: HELD})
            det = _detector(_ScriptedProbe(sample))
            det.observe(_ts(0))
            assert det.is_active(), _site

    def test_prejoin_lobby_with_mic_open_counts(self, monkeypatch):
        # Teams/Zoom/Meet open the mic in the pre-join lobby (the mic-check bar).
        # The detector cannot tell lobby from call, so a lobby the user sits in
        # for N minutes is credited for N minutes. Documented, not fixed.
        sample = _windows_sample(monkeypatch, {EDGE_KEY: HELD})
        det = _detector(_ScriptedProbe(sample))
        det.observe(_ts(0))
        det.observe(_ts(5))
        assert det.is_active()
        assert det.snapshot()["duration"] == 300.0


class TestSpanContinuity:
    def test_reconnect_inside_off_grace_keeps_one_span(self):
        probe = _ScriptedProbe(MicSample(True, ("chrome.exe",)))
        det = _detector(probe)
        det.observe(_ts(0))
        det.observe(_ts(5))
        first_id = det.snapshot()["id"]
        probe.current = MicSample(False)  # reconnect: mic released briefly
        assert det.observe(_ts(5.75)) is None  # 45s < 90s grace
        probe.current = MicSample(True, ("chrome.exe",))
        det.observe(_ts(6.5))
        det.observe(_ts(10))
        ev = det.flush()
        assert ev["id"] == first_id, "same deterministic id: server upserts one row"
        assert ev["duration"] == 600.0

    def test_drop_longer_than_off_grace_ends_the_span(self):
        probe = _ScriptedProbe(MicSample(True, ("chrome.exe",)))
        det = _detector(probe)
        det.observe(_ts(0))
        det.observe(_ts(5))
        probe.current = MicSample(False)
        ended = det.observe(_ts(8))  # 3 min cold > 90s grace
        assert ended is not None and ended["data"]["status"] == "completed"
        assert not det.is_active()

    def test_muted_call_with_mic_still_held_continues(self):
        # Muting in Teams/Zoom web does not release the capture stream; while
        # the browser still holds the mic nothing distinguishes muted from
        # unmuted, so the span continues. (If a browser DID release the mic on
        # mute, the span would end after the grace; that is not asserted here.)
        probe = _ScriptedProbe(MicSample(True, ("chrome.exe",)))
        det = _detector(probe)
        for m in range(0, 40):
            assert det.observe(_ts(m)) is None
        assert det.is_active()
        assert det.snapshot()["duration"] == 39 * 60.0

    def test_wedged_browser_mic_stops_at_the_cap_and_does_not_reopen(self):
        probe = _ScriptedProbe(MicSample(True, ("chrome.exe",)))
        det = _detector(probe, max_credit_seconds=600.0)
        ended = None
        for m in range(0, 30):
            ended = det.observe(_ts(m)) or ended
        # Closed on the first sample at/after the cap; the span ends at the last
        # HOT sample before it (9 min), never past the cap.
        assert ended is not None and ended["duration"] <= 600.0
        assert not det.is_active(), "latched: a mic that never goes cold stays closed"


class TestNoDoubleCounting:
    def test_browser_and_desktop_teams_holding_mic_is_one_session(self):
        probe = _ScriptedProbe(MicSample(True, ("chrome.exe", "MSTeams_8wekyb3d8bbwe")))
        det = _detector(probe)
        det.observe(_ts(0))
        det.observe(_ts(20))
        ev = det.flush()
        assert ev["duration"] == 1200.0, "one 20 min span, not two"

    def test_browser_span_and_desktop_call_signal_union_in_the_afk_stream(self):
        class DesktopCall:
            """Stands in for CallDetector: engaged for the same 49 minutes."""

            def get_last_active_at(self, base_last_input, now):
                return now

        base = _ts(0)
        clock = {"now": base}
        det = _detector(_ScriptedProbe(MicSample(True, ("chrome.exe",))))
        afk = AfkSource(
            afk_timeout_seconds=600.0,
            hostname="winhost",
            activity_sources=[det, DesktopCall()],
            idle_clock=lambda: (clock["now"] - base).total_seconds(),
        )
        for m in range(0, 50):
            clock["now"] = _ts(m)
            det.observe(_ts(m))
            afk.record_sample(_ts(m))

        events = afk.build_afk_events(_ts(0), _ts(49))
        assert {e["data"]["status"] for e in events} == {"not-afk"}
        assert sum(e["duration"] for e in events) == pytest.approx(49 * 60.0)
        # Non-overlapping: each event starts where the previous one ended.
        ordered = sorted(events, key=lambda e: e["timestamp"])
        for prev, nxt in zip(ordered, ordered[1:]):
            prev_end = datetime.fromisoformat(prev["timestamp"]) + timedelta(
                seconds=prev["duration"]
            )
            assert datetime.fromisoformat(nxt["timestamp"]) >= prev_end


class TestWhatLeavesTheDevice:
    def test_span_payload_carries_only_the_fixed_keys(self):
        det = _detector(_ScriptedProbe(MicSample(True, ("chrome.exe",))))
        det.observe(_ts(0))
        det.observe(_ts(10))
        for ev in (det.snapshot(), det.flush()):
            assert set(ev["data"]) == ALLOWED_DATA_KEYS
            assert ev["data"]["call_type"] == "mic"

    def test_engine_upload_has_no_url_path_title_or_domain(self):
        # End to end through the real engine with the opt-in browser URL tracker
        # holding a full meeting URL: none of it may appear in what is sent.
        from tests.test_mic_activity import TestSyncEngineMicIntegration

        harness = TestSyncEngineMicIntegration()
        engine = harness._build_engine()
        secret_url = "https://teams.microsoft.com/v2/#/meeting/SECRETPATH123?title=Layoffs"
        from src.browser_tracker import BrowserURLTracker

        tracker = BrowserURLTracker()
        tracker.record(time.time(), secret_url)
        assert tracker.url_at(time.time()) == secret_url, "tracker really holds the URL"
        engine.set_enrichment_trackers(browser_tracker=tracker, display_tracker=None)
        probe = _ScriptedProbe(MicSample(True, ("chrome.exe",)))
        det = harness._inject_detector(engine, probe)
        det.observe(datetime.now(timezone.utc) - timedelta(minutes=10))

        engine.sync()

        sent = harness._sent_mic_events(engine)
        assert sent, "the browser mic span must actually have been uploaded"
        blob = json.dumps(sent)
        for forbidden in ("SECRETPATH123", "Layoffs", "teams.microsoft.com", "http"):
            assert forbidden not in blob
        for ev in sent:
            assert set(ev["data"]) == ALLOWED_DATA_KEYS


class TestMacOsUnchanged:
    def test_macos_builds_no_detector_even_with_a_browser_running(self, monkeypatch):
        import src.sync.mic_activity as mod

        monkeypatch.setattr(mod.sys, "platform", "darwin")
        monkeypatch.setattr(mod, "_conferencing_process_running", lambda: True)
        assert create_mic_detector(Config(), "h") is None

    def test_windows_builds_the_windows_probe(self, monkeypatch):
        import src.sync.mic_activity as mod

        monkeypatch.setattr(mod.sys, "platform", "win32")
        det = create_mic_detector(Config(), "h")
        assert isinstance(det._probe, WindowsMicProbe)
