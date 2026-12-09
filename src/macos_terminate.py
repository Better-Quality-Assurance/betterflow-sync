"""Route a macOS-initiated quit through BetterFlow's own shutdown (#332).

Quit from the tray menu stops pystray's run loop, ``run_blocking()`` returns,
and ``BetterFlowApp.run``'s ``finally`` runs ``_shutdown``: idle span flushed,
Private Time closed, trackers stopped.

A quit that comes from macOS does not take that road. Logout, restart, shutdown
and ``osascript -e 'tell application id "co.betterqa.betterflow" to quit'`` all
deliver the ``kAEQuitApplication`` Apple Event, which AppKit handles by calling
``-[NSApplication terminate:]``. With no application delegate (pystray installs
none) ``terminate:`` ends in a C ``exit()`` straight from inside ``NSApp.run()``.
Python's ``finally`` blocks never run, so ``_shutdown`` is skipped and the
bundled tracker server is left running, reparented to launchd.

The one hook AppKit offers before that ``exit()`` is the delegate's
``applicationShouldTerminate:``. We run the shutdown synchronously there and
answer ``NSTerminateNow``.

Why not ``NSTerminateCancel`` followed by the normal tray quit: cancelling the
terminate during a logout or restart cancels the logout itself ("BetterFlow
cancelled log out"), so the user would have to log out twice.
"""

from __future__ import annotations

import logging
import sys
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# NSApplicationTerminateReply values (NSApplication.h).
NS_TERMINATE_CANCEL = 0
NS_TERMINATE_NOW = 1

# Strong reference: NSApplication.delegate is a weak (assign) property in
# AppKit's contract; PyObjC happens to keep the proxy alive today, but holding
# our own reference does not depend on that.
_installed_delegate = None
_delegate_class = None


def _get_delegate_class():
    global _delegate_class
    if _delegate_class is not None:
        return _delegate_class

    # AppKit must be loaded before the class is defined: its metadata is what
    # types applicationShouldTerminate: as returning NSUInteger. Without it
    # PyObjC types the method as returning an object, and NSTerminateNow would
    # reach AppKit as an NSNumber pointer.
    import AppKit  # noqa: F401
    import objc
    from Foundation import NSObject

    class BetterFlowTerminateDelegate(NSObject):
        _on_terminate = objc.ivar()

        def applicationShouldTerminate_(self, sender):  # noqa: N802, ANN001
            callback = self._on_terminate
            logger.info("Quit requested by macOS (logout, restart, shutdown or quit event)")
            if callback is not None:
                try:
                    callback()
                except Exception:
                    # Still answer NSTerminateNow: refusing would block the
                    # user's logout or restart over a failed cleanup.
                    logger.exception("Shutdown on macOS quit failed; terminating anyway")
            return NS_TERMINATE_NOW

    _delegate_class = BetterFlowTerminateDelegate
    return _delegate_class


def install_terminate_handler(nsapp, on_terminate: Callable[[], None]) -> Optional[object]:
    """Make ``nsapp`` run ``on_terminate`` before macOS terminates the process.

    ``on_terminate`` runs on the main thread, inside AppKit's terminate
    sequence, and must finish the app's shutdown before it returns: AppKit
    exits the process right after. Returns the installed delegate, or None
    when not on macOS or pyobjc is unavailable. Safe to call again (the tray
    retries its event loop); the newest callback wins.
    """
    global _installed_delegate
    if sys.platform != "darwin" or nsapp is None:
        return None
    try:
        cls = _get_delegate_class()
    except ImportError:
        logger.warning("pyobjc not available; a macOS quit will skip BetterFlow's shutdown")
        return None

    existing = nsapp.delegate()
    if existing is not None and existing is not _installed_delegate:
        logger.warning("Replacing an existing NSApplication delegate (%r) to handle macOS quit", existing)

    delegate = cls.alloc().init()
    delegate._on_terminate = on_terminate
    nsapp.setDelegate_(delegate)
    _installed_delegate = delegate
    logger.debug("macOS terminate handler installed")
    return delegate
