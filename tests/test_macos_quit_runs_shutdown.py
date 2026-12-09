"""A quit that comes from macOS must run BetterFlow's shutdown (#332).

Logout, restart, shutdown and ``osascript ... to quit`` deliver the
kAEQuitApplication Apple Event. AppKit answers it with
``-[NSApplication terminate:]``, which exit()s from inside ``NSApp.run()``:
every Python ``finally`` is skipped, so ``BetterFlowApp.run``'s ``_shutdown``
never ran and the tracker server was left running.

The first test sends that real Apple Event from this process to a child running
the real tray event loop, and asserts the child ran its shutdown callback before
it exited. Before the fix the child exited 0 with no shutdown at all.
"""

from __future__ import annotations

import ast
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"

darwin_only = pytest.mark.skipif(sys.platform != "darwin", reason="macOS Apple Event quit path")

_CHILD = textwrap.dedent(
    """
    import os, sys
    sys.path.insert(0, sys.argv[1])
    marker = sys.argv[2]
    from ui.tray import TrayIcon

    def shutdown():
        with open(marker, "w") as f:
            f.write("shutdown-ran")

    tray = TrayIcon(on_quit=lambda: None)
    # Set after construction so this file runs unchanged against the pre-fix
    # tray, which had no such parameter: there the attribute is never read.
    tray._on_system_quit = shutdown
    print("ready", os.getpid(), flush=True)
    tray.run_blocking()
    """
)


def _send_quit_apple_event(pid: int) -> None:
    import Foundation

    target = Foundation.NSAppleEventDescriptor.descriptorWithProcessIdentifier_(pid)
    event = Foundation.NSAppleEventDescriptor.appleEventWithEventClass_eventID_targetDescriptor_returnID_transactionID_(
        int.from_bytes(b"aevt", "big"),  # kCoreEventClass
        int.from_bytes(b"quit", "big"),  # kAEQuitApplication
        target,
        -1,  # kAutoGenerateReturnID
        0,  # kAnyTransactionID
    )
    # kAEWaitReply (0x3): the reply arrives once the child has handled the quit.
    event.sendEventWithOptions_timeout_error_(0x3, 15.0, None)


@darwin_only
def test_quit_apple_event_runs_shutdown_before_the_process_exits(tmp_path):
    marker = tmp_path / "shutdown.marker"
    script = tmp_path / "child.py"
    script.write_text(_CHILD)
    child = subprocess.Popen(
        [sys.executable, str(script), str(SRC), str(marker)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        line = ""
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            line = child.stdout.readline()
            if line.startswith("ready") or not line:
                break
        assert line.startswith("ready"), f"child never reached the tray loop: {line!r}"
        time.sleep(2.0)  # let NSApp.run() start processing events
        assert child.poll() is None, "child exited before the quit event was sent"

        _send_quit_apple_event(child.pid)
        child.wait(timeout=20)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()

    assert marker.exists(), "macOS quit terminated the app without running its shutdown"
    assert marker.read_text() == "shutdown-ran"


@darwin_only
def test_terminate_handler_still_answers_terminate_now_when_shutdown_raises():
    import AppKit

    from src import macos_terminate

    app = AppKit.NSApplication.sharedApplication()
    calls = []

    def boom():
        calls.append("called")
        raise RuntimeError("cleanup failed")

    previous = app.delegate()
    try:
        delegate = macos_terminate.install_terminate_handler(app, boom)
        assert app.delegate() is delegate
        # Refusing (NSTerminateCancel) would cancel the user's logout or restart.
        assert delegate.applicationShouldTerminate_(app) == macos_terminate.NS_TERMINATE_NOW
        assert calls == ["called"]
    finally:
        app.setDelegate_(previous)


def test_install_is_a_no_op_off_macos(monkeypatch):
    from src import macos_terminate

    monkeypatch.setattr(macos_terminate.sys, "platform", "win32")
    assert macos_terminate.install_terminate_handler(object(), lambda: None) is None


def test_system_quit_runs_the_full_shutdown_synchronously(monkeypatch):
    from src import main as main_mod
    from src.main import BetterFlowApp

    armed = []
    monkeypatch.setattr(main_mod, "_arm_hard_exit", lambda *a, **k: armed.append((a, k)))

    app = BetterFlowApp.__new__(BetterFlowApp)
    app._shutdown_event = threading.Event()
    seen = []
    armed_during_shutdown = []

    def fake_shutdown(*a, **k):
        seen.append(threading.current_thread())
        armed_during_shutdown.append(len(armed))

    app._shutdown = Mock(side_effect=fake_shutdown)

    app._on_system_quit()

    # Synchronous, on the calling (main) thread, and draining: AppKit exits the
    # process the moment the callback returns.
    app._shutdown.assert_called_once_with()
    assert seen == [threading.current_thread()]
    assert app._shutdown_event.is_set()
    # Backstop for an NSApplication that swallows terminate: (in-process Tk):
    # a clean exit code, armed only after the shutdown has finished.
    assert armed_during_shutdown == [0], "hard exit armed before the shutdown finished"
    assert len(armed) == 1
    assert armed[0][1].get("exit_code") == 0


def test_system_quit_still_arms_the_exit_when_shutdown_raises(monkeypatch):
    from src import main as main_mod
    from src.main import BetterFlowApp

    armed = []
    monkeypatch.setattr(main_mod, "_arm_hard_exit", lambda *a, **k: armed.append((a, k)))
    app = BetterFlowApp.__new__(BetterFlowApp)
    app._shutdown_event = threading.Event()
    app._shutdown = Mock(side_effect=RuntimeError("cleanup failed"))

    with pytest.raises(RuntimeError):
        app._on_system_quit()

    assert len(armed) == 1
    assert armed[0][1].get("exit_code") == 0


@darwin_only
def test_delegate_returns_an_integer_reply_to_appkit():
    import objc

    from src import macos_terminate

    cls = macos_terminate._get_delegate_class()
    sig = objc.splitSignature(cls.applicationShouldTerminate_.signature)
    # NSApplicationTerminateReply is NSUInteger ('Q'); an object return ('@')
    # would hand AppKit a pointer instead of NSTerminateNow.
    assert sig[0] in (b"Q", b"I", b"L"), sig


def test_app_hands_its_system_quit_to_the_tray():
    tree = ast.parse((SRC / "main.py").read_text())
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "TrayIcon"
    ]
    assert calls, "BetterFlowApp no longer constructs TrayIcon"
    for call in calls:
        kw = {k.arg: k.value for k in call.keywords}
        assert "on_system_quit" in kw, "TrayIcon built without on_system_quit"
        value = kw["on_system_quit"]
        assert isinstance(value, ast.Attribute) and value.attr == "_on_system_quit"
