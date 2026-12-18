"""The "Were you in a meeting?" dialog.

A "yes" adds paid hours, so this module is built around one rule: ONLY an
explicit Yes has outcome ``YES``. ``ask`` says what happened in four words:

* ``YES``: the person pressed "Yes, count it" (the only outcome that counts);
* ``NO``: the No button, Escape, an unsupported platform, or a quit while the
  dialog was open;
* ``TIMEOUT``: the dialog gave up on its own after two minutes;
* ``FAILED``: the dialog is broken (could not start, non-zero exit, output we do
  not recognise, hung past its own timeout). The result carries the exit code
  and a short stderr, so a broken dialog is visible and never reads as a No.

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
from dataclasses import dataclass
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

_MAC_ANSWER_PREFIX = "BF-ANSWER:"
_MAC_YES_OUTPUT = f"{_MAC_ANSWER_PREFIX}{YES_LABEL}:false"
# osascript exit when the person presses Escape or Cmd-period: not a failure.
_MAC_USER_CANCELED = "(-128)"

#: What a dialog can end in. Only YES counts as work.
YES = "yes"
NO = "no"
TIMEOUT = "timeout"
FAILED = "failed"

#: How much child stderr is kept (it is logged and sent to the error reporter).
MAX_STDERR_CHARS = 300


@dataclass(frozen=True)
class DialogResult:
    outcome: str
    returncode: Optional[int] = None
    stderr: str = ""

# WScript.Shell.Popup: MB_YESNO (4) + MB_ICONQUESTION (32) + MB_DEFBUTTON2 (256,
# the second button, No) + MB_TOPMOST (0x40000, or it opens behind Teams).
WINDOWS_POPUP_FLAGS = 4 + 32 + 256 + 0x40000
WINDOWS_POPUP_SECONDS = DIALOG_SECONDS
WINDOWS_TEXT_ENV = "BETTERFLOW_MEETING_TEXT"
# WScript.Shell.Popup return values: IDYES, IDNO, and -1 when it timed out.
_WINDOWS_ANSWERS = {"6": YES, "7": NO, "-1": TIMEOUT}

_open_lock = threading.Lock()
_open: list = []


def is_supported() -> bool:
    return sys.platform == "darwin" or sys.platform == "win32"


def is_released() -> bool:
    """Platforms where people are asked today. Mac only (Tudor Brad, 2026-12-18):
    the Windows popup cannot show the approved button label, browser Teams is not
    seen there, and nobody has tried it on a real Windows laptop yet."""
    return sys.platform == "darwin"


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


def _classify(returncode, stdout: str, stderr: str) -> DialogResult:
    """Turn what the child printed into one outcome. Anything unrecognised is
    FAILED (never YES): a Yes needs the exact answer text AND a zero exit."""
    failed = DialogResult(FAILED, returncode, _short(stderr))
    answer = (stdout or "").strip()
    if sys.platform == "darwin":
        if returncode != 0:
            if _MAC_USER_CANCELED in (stderr or ""):
                return DialogResult(NO, returncode)
            return failed
        if not answer.startswith(_MAC_ANSWER_PREFIX):
            return failed
        button, _, gave_up = answer[len(_MAC_ANSWER_PREFIX):].rpartition(":")
        if gave_up == "true":
            return DialogResult(TIMEOUT, returncode)
        if gave_up == "false" and button == YES_LABEL:
            return DialogResult(YES, returncode)
        if gave_up == "false" and button == NO_LABEL:
            return DialogResult(NO, returncode)
        return failed
    if sys.platform == "win32":
        outcome = _WINDOWS_ANSWERS.get(answer) if returncode == 0 else None
        return DialogResult(outcome, returncode) if outcome else failed
    return failed


def _short(text) -> str:
    return " ".join((text or "").split())[:MAX_STDERR_CHARS]


def ask(start: datetime, end: datetime) -> DialogResult:
    """Show the dialog and wait. Only ``outcome == YES`` counts. Blocking: call
    it from its own thread. Never raises."""
    if not is_supported():
        return DialogResult(NO)
    try:
        cmd, env, flags = _command(build_text(start, end))
        kwargs = dict(stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if env is not None:
            kwargs["env"] = env
        if flags:
            kwargs["creationflags"] = flags
        proc = subprocess.Popen(cmd, **kwargs)
    except Exception as e:
        logger.warning("meeting dialog could not start: %s", e)
        return DialogResult(FAILED, None, _short(str(e)))
    box = {"proc": proc, "closed": False}
    with _open_lock:
        _open.append(box)
    try:
        try:
            stdout, stderr = proc.communicate(timeout=_KILL_AFTER_SECONDS)
        except subprocess.TimeoutExpired:
            _kill(proc)
            return DialogResult(FAILED, None, "dialog outlived its own timeout")
        if box["closed"]:
            return DialogResult(NO)
        return _classify(proc.returncode, stdout, stderr)
    except Exception as e:
        logger.warning("meeting dialog failed: %s", e)
        _kill(proc)
        return DialogResult(FAILED, None, _short(str(e)))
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
