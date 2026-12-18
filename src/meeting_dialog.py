"""The "Were you in a meeting?" dialog.

A "yes" adds paid hours, so this module is built around one rule: ONLY an
explicit Yes returns True. A timeout, a closed or cancelled dialog, a missing
tool, a non-zero exit, output we do not recognise, an unsupported platform and
a quit while the dialog is open all return False.

The dialog is a separate OS process, so it can never block the sync or idle
threads, and it closes itself after two minutes:

* macOS: ``osascript`` ``display dialog ... giving up after 120``.
* Windows: ``WScript.Shell.Popup`` through PowerShell. Both ship with Windows,
  so no new dependency and nothing for PyInstaller to bundle. (tkinter cannot be
  used here: a Tk window must live on the main thread, and re-launching the
  frozen exe as a Tk helper would need an entry-point mode.)
* Linux: no dialog.

The text is fixed strings plus two formatted times. It is passed to the child
as an argument (macOS) or an environment variable (Windows), never spliced into
script source, and no window title can reach it.
"""

import atexit
import logging
import os
import subprocess
import sys
import threading
from datetime import datetime, tzinfo
from typing import Optional

logger = logging.getLogger(__name__)

DIALOG_TITLE = "BetterFlow"
NO_LABEL = "No"
YES_LABEL = "Yes, count it"

#: The dialog gives up on its own after this long (always counts as No).
DIALOG_SECONDS = 120
#: Backstop: if the child outlives its own timeout by this much it is killed.
_KILL_AFTER_SECONDS = DIALOG_SECONDS + 30

_MAC_YES_OUTPUT = f"BF-ANSWER:{YES_LABEL}:false"

# WScript.Shell.Popup: MB_YESNO (4) + MB_ICONQUESTION (32) + MB_DEFBUTTON2 (256,
# the second button, No) + MB_TOPMOST (0x40000, or it opens behind Teams).
WINDOWS_POPUP_FLAGS = 4 + 32 + 256 + 0x40000
WINDOWS_POPUP_SECONDS = DIALOG_SECONDS
WINDOWS_TEXT_ENV = "BETTERFLOW_MEETING_TEXT"
_WINDOWS_YES_OUTPUT = "6"  # IDYES

_open_lock = threading.Lock()
_open: list = []


def is_supported() -> bool:
    return sys.platform == "darwin" or sys.platform == "win32"


def build_text(start: datetime, end: datetime, tz: Optional[tzinfo] = None) -> str:
    """The question, in local 24 h time. ``tz`` is for tests; None = this machine."""
    a = start.astimezone(tz).strftime("%H:%M")
    b = end.astimezone(tz).strftime("%H:%M")
    return (
        f"Were you in a meeting from {a} to {b}? Microsoft Teams was open and "
        "BetterFlow saw no typing or mouse movement. If you say yes, this time "
        "will count as work."
    )


def macos_script_lines() -> list:
    """AppleScript, one statement per line (each becomes an ``osascript -e``).
    The question text arrives as argv item 1; the default button is No."""
    return [
        "on run argv",
        "set r to display dialog (item 1 of argv) "
        f'with title "{DIALOG_TITLE}" '
        f'buttons {{"{NO_LABEL}", "{YES_LABEL}"}} '
        f'default button "{NO_LABEL}" with icon note '
        f"giving up after {DIALOG_SECONDS}",
        'return "BF-ANSWER:" & (button returned of r) & ":" & (gave up of r as text)',
        "end run",
    ]


def windows_powershell_script() -> str:
    return (
        "$r = (New-Object -ComObject WScript.Shell).Popup("
        f"$env:{WINDOWS_TEXT_ENV}, {WINDOWS_POPUP_SECONDS}, '{DIALOG_TITLE}', "
        f"{WINDOWS_POPUP_FLAGS}); Write-Output $r"
    )


def _command(text: str):
    """(argv, env, creationflags) for this platform."""
    if sys.platform == "darwin":
        cmd = ["osascript"]
        for line in macos_script_lines():
            cmd += ["-e", line]
        cmd.append(text)
        return cmd, None, 0
    env = dict(os.environ)
    env[WINDOWS_TEXT_ENV] = text
    cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
           windows_powershell_script()]
    return cmd, env, getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _is_yes(returncode, stdout: str) -> bool:
    if returncode != 0:
        return False
    answer = (stdout or "").strip()
    if sys.platform == "darwin":
        return answer == _MAC_YES_OUTPUT
    if sys.platform == "win32":
        return answer == _WINDOWS_YES_OUTPUT
    return False


def ask(start: datetime, end: datetime) -> bool:
    """Show the dialog and wait. True ONLY for an explicit Yes. Blocking: call
    it from its own thread. Never raises."""
    if not is_supported():
        return False
    try:
        cmd, env, flags = _command(build_text(start, end))
        kwargs = dict(stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        if env is not None:
            kwargs["env"] = env
        if flags:
            kwargs["creationflags"] = flags
        proc = subprocess.Popen(cmd, **kwargs)
    except Exception as e:
        logger.warning("meeting dialog could not start: %s", e)
        return False
    box = {"proc": proc, "closed": False}
    with _open_lock:
        _open.append(box)
    try:
        try:
            stdout, _ = proc.communicate(timeout=_KILL_AFTER_SECONDS)
        except subprocess.TimeoutExpired:
            _kill(proc)
            return False
        if box["closed"]:
            return False
        return _is_yes(proc.returncode, stdout)
    except Exception as e:
        logger.warning("meeting dialog failed: %s", e)
        _kill(proc)
        return False
    finally:
        with _open_lock:
            if box in _open:
                _open.remove(box)


def _kill(proc) -> None:
    try:
        proc.kill()
    except Exception as e:
        logger.debug("meeting dialog kill failed: %s", e)


def close_open_dialog() -> None:
    """Close any dialog that is open (app quit). Its answer becomes No."""
    with _open_lock:
        boxes = list(_open)
    for box in boxes:
        box["closed"] = True
        _kill(box["proc"])


atexit.register(close_open_dialog)
