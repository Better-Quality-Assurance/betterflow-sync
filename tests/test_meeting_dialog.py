"""The "Were you in a meeting?" dialog (src/meeting_dialog.py).

A "yes" adds paid hours, so the contract under test is one-sided: ONLY an
explicit Yes counts. Every other outcome (No, timeout, closed, error, non-zero
exit, unexpected output, unsupported platform) is "not counted", but a BROKEN
dialog (cannot start, non-zero exit, output we do not recognise) is reported as
"failed", never as a plain No, so it is visible instead of reading as a refusal.

Only the subprocess boundary is faked (subprocess.Popen). No real dialog is
ever opened by these tests.
"""

import shutil
import subprocess
import sys
import threading
import types
from datetime import datetime, timedelta, timezone

import pytest

from src import meeting_dialog

START = datetime(2026, 12, 18, 14, 1, 29, tzinfo=timezone.utc)
END = datetime(2026, 12, 18, 14, 33, 6, tzinfo=timezone.utc)
CEST = timezone(timedelta(hours=2))

MAC_YES = "BF-ANSWER:Yes, count it:false\n"
MAC_NO = "BF-ANSWER:No:false\n"


class FakePopen:
    """Stands in for subprocess.Popen: records the command, answers with a
    scripted (returncode, stdout) and never starts anything."""

    instances: list = []
    script = (0, "")
    stderr = ""
    start_error = None
    communicate_error = None

    def __init__(self, cmd, **kwargs):
        if FakePopen.start_error is not None:
            raise FakePopen.start_error
        self.cmd = cmd
        self.kwargs = kwargs
        self.returncode = None
        self.killed = False
        FakePopen.instances.append(self)

    def communicate(self, timeout=None):
        if FakePopen.communicate_error is not None:
            raise FakePopen.communicate_error
        self.returncode, out = FakePopen.script
        return out, FakePopen.stderr

    def kill(self):
        self.killed = True

    def terminate(self):
        self.killed = True

    def poll(self):
        return self.returncode


@pytest.fixture(autouse=True)
def fake_subprocess(monkeypatch):
    FakePopen.instances = []
    FakePopen.script = (0, "")
    FakePopen.stderr = ""
    FakePopen.start_error = None
    FakePopen.communicate_error = None
    # Replace only the module's view of subprocess, so the osacompile tests (which
    # call the real subprocess.run) still spawn real processes.
    monkeypatch.setattr(
        meeting_dialog,
        "subprocess",
        types.SimpleNamespace(
            Popen=FakePopen,
            PIPE=subprocess.PIPE,
            DEVNULL=subprocess.DEVNULL,
            TimeoutExpired=subprocess.TimeoutExpired,
        ),
    )
    yield FakePopen


def _on(monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)


# --- only an explicit Yes counts -------------------------------------------


def test_macos_explicit_yes_counts(monkeypatch):
    _on(monkeypatch, "darwin")
    FakePopen.script = (0, MAC_YES)
    assert meeting_dialog.ask(START, END).outcome == meeting_dialog.YES


@pytest.mark.parametrize(
    "returncode,stdout,expected",
    [
        (0, MAC_NO, meeting_dialog.NO),  # the No button
        (0, "BF-ANSWER:Yes, count it:true\n", meeting_dialog.TIMEOUT),  # gave up
        (0, "BF-ANSWER::true\n", meeting_dialog.TIMEOUT),  # what osascript prints on give-up
        (0, "", meeting_dialog.FAILED),  # nothing said
        (0, "BF-ANSWER:Yes:false\n", meeting_dialog.FAILED),  # not our button label
        (0, "BF-ANSWER:Yes, count it:false, extra\n", meeting_dialog.FAILED),
        (0, "button returned:Yes, count it, gave up:false\n", meeting_dialog.FAILED),
        (0, "Yes, count it", meeting_dialog.FAILED),
        (0, "YES", meeting_dialog.FAILED),
        (1, MAC_YES, meeting_dialog.FAILED),  # non-zero exit with a Yes-looking body
        (1, "", meeting_dialog.FAILED),  # a crash, not a refusal
        (-9, MAC_YES, meeting_dialog.FAILED),  # killed
    ],
)
def test_macos_everything_but_an_explicit_yes_is_not_a_yes(
    monkeypatch, returncode, stdout, expected
):
    _on(monkeypatch, "darwin")
    FakePopen.script = (returncode, stdout)
    assert meeting_dialog.ask(START, END).outcome == expected


def test_macos_escape_or_cancel_is_a_no_not_a_failure(monkeypatch):
    """osascript exits 1 with error -128 when the person presses Escape."""
    _on(monkeypatch, "darwin")
    FakePopen.script = (1, "")
    FakePopen.stderr = "execution error: User canceled. (-128)\n"
    assert meeting_dialog.ask(START, END).outcome == meeting_dialog.NO


def test_a_failed_dialog_carries_its_exit_code_and_stderr(monkeypatch):
    _on(monkeypatch, "darwin")
    FakePopen.script = (2, "")
    FakePopen.stderr = "osascript: not allowed assistive access"
    result = meeting_dialog.ask(START, END)
    assert result.outcome == meeting_dialog.FAILED
    assert result.returncode == 2
    assert "not allowed assistive access" in result.stderr


def test_a_long_stderr_is_truncated(monkeypatch):
    _on(monkeypatch, "darwin")
    FakePopen.script = (2, "")
    FakePopen.stderr = "x" * 5000
    assert len(meeting_dialog.ask(START, END).stderr) <= meeting_dialog.MAX_STDERR_CHARS


def test_stderr_is_captured_not_discarded(monkeypatch):
    _on(monkeypatch, "darwin")
    FakePopen.script = (0, MAC_NO)
    meeting_dialog.ask(START, END)
    assert FakePopen.instances[0].kwargs["stderr"] == subprocess.PIPE


def test_windows_explicit_yes_counts(monkeypatch):
    _on(monkeypatch, "win32")
    FakePopen.script = (0, "6\r\n")
    assert meeting_dialog.ask(START, END).outcome == meeting_dialog.YES


@pytest.mark.parametrize(
    "returncode,stdout,expected",
    [
        (0, "7\r\n", meeting_dialog.NO),  # No
        (0, "-1\r\n", meeting_dialog.TIMEOUT),  # timed out
        (0, "", meeting_dialog.FAILED),
        (0, "66", meeting_dialog.FAILED),
        (0, "6 7", meeting_dialog.FAILED),
        (0, "yes", meeting_dialog.FAILED),
        (1, "6\r\n", meeting_dialog.FAILED),  # non-zero exit with a Yes-looking body
    ],
)
def test_windows_everything_but_an_explicit_yes_is_not_a_yes(
    monkeypatch, returncode, stdout, expected
):
    _on(monkeypatch, "win32")
    FakePopen.script = (returncode, stdout)
    assert meeting_dialog.ask(START, END).outcome == expected


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_failure_to_start_the_dialog_is_failed(monkeypatch, platform):
    _on(monkeypatch, platform)
    FakePopen.start_error = FileNotFoundError("no osascript / powershell")
    result = meeting_dialog.ask(START, END)
    assert result.outcome == meeting_dialog.FAILED
    assert "no osascript" in result.stderr


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_a_dialog_that_outlives_its_own_timeout_is_killed_and_failed(monkeypatch, platform):
    _on(monkeypatch, platform)
    FakePopen.communicate_error = subprocess.TimeoutExpired("dialog", 150)
    assert meeting_dialog.ask(START, END).outcome == meeting_dialog.FAILED
    assert FakePopen.instances[0].killed is True


@pytest.mark.parametrize("platform", ["linux", "freebsd13", "cygwin"])
def test_other_platforms_never_open_a_dialog(monkeypatch, platform):
    _on(monkeypatch, platform)
    FakePopen.script = (0, MAC_YES)
    assert meeting_dialog.is_supported() is False
    assert meeting_dialog.ask(START, END).outcome == meeting_dialog.NO
    assert FakePopen.instances == []


def test_supported_platforms(monkeypatch):
    _on(monkeypatch, "darwin")
    assert meeting_dialog.is_supported() is True
    _on(monkeypatch, "win32")
    assert meeting_dialog.is_supported() is True


# --- default button is No, dialog closes itself ----------------------------


def test_macos_default_button_is_no_and_it_gives_up_after_two_minutes():
    script = "\n".join(meeting_dialog.macos_script_lines())
    assert 'default button "No"' in script
    assert "giving up after 120" in script
    assert 'buttons {"No", "Yes, count it"}' in script
    assert 'default button "Yes' not in script


def test_windows_default_button_is_the_second_one_which_is_no():
    flags = meeting_dialog.WINDOWS_POPUP_FLAGS
    assert flags & 0xF == 4, "Yes/No buttons"
    assert flags & 0xF00 == 0x100, "MB_DEFBUTTON2: the default is No"
    assert meeting_dialog.WINDOWS_POPUP_SECONDS == 120
    ps = meeting_dialog.windows_powershell_script()
    assert str(flags) in ps
    assert "Popup($env:" in ps


def test_macos_spawn_is_osascript_with_the_text_as_an_argument_not_in_the_script(monkeypatch):
    _on(monkeypatch, "darwin")
    FakePopen.script = (0, MAC_NO)
    meeting_dialog.ask(START, END)
    cmd = FakePopen.instances[0].cmd
    assert cmd[0] == "osascript"
    text = meeting_dialog.build_text(START, END)
    assert cmd[-1] == text
    assert text not in "\n".join(cmd[:-1]), "the text must never be spliced into the script"


def test_windows_spawn_passes_the_text_by_environment_and_hides_the_console(monkeypatch):
    _on(monkeypatch, "win32")
    FakePopen.script = (0, "7")
    meeting_dialog.ask(START, END)
    popen = FakePopen.instances[0]
    text = meeting_dialog.build_text(START, END)
    assert text not in " ".join(popen.cmd)
    assert popen.kwargs["env"][meeting_dialog.WINDOWS_TEXT_ENV] == text


# --- wording ---------------------------------------------------------------


def test_text_is_the_approved_wording_in_local_24h_time():
    assert meeting_dialog.build_text(START, END, tz=CEST) == (
        "Were you in a meeting from 16:01 to 16:33? Microsoft Teams was open and "
        "BetterFlow saw no typing or mouse movement. If you say yes, this time "
        "will count as work."
    )


def test_text_uses_24h_clock_for_the_afternoon():
    start = datetime(2026, 12, 18, 13, 5, tzinfo=timezone.utc)
    end = datetime(2026, 12, 18, 13, 59, tzinfo=timezone.utc)
    text = meeting_dialog.build_text(start, end, tz=timezone.utc)
    assert "from 13:05 to 13:59?" in text
    assert "PM" not in text and "pm" not in text


def test_text_is_built_from_fixed_strings_and_times_only():
    """No window title can reach the dialog: build_text takes no title at all."""
    import inspect

    params = list(inspect.signature(meeting_dialog.build_text).parameters)
    assert params == ["start", "end", "tz"]


def test_title_and_buttons():
    assert meeting_dialog.DIALOG_TITLE == "BetterFlow"
    assert meeting_dialog.NO_LABEL == "No"
    assert meeting_dialog.YES_LABEL == "Yes, count it"


# --- the AppleScript really compiles (no dialog is shown) ------------------


@pytest.mark.skipif(shutil.which("osacompile") is None, reason="needs macOS osacompile")
def test_macos_script_compiles(tmp_path):
    out = tmp_path / "meeting.scpt"
    cmd = ["osacompile", "-o", str(out)]
    for line in meeting_dialog.macos_script_lines():
        cmd += ["-e", line]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert out.exists() and out.stat().st_size > 0


@pytest.mark.skipif(shutil.which("osacompile") is None, reason="needs macOS osacompile")
def test_osacompile_control_rejects_a_broken_script(tmp_path):
    """Negative control: the compile probe must be able to fail."""
    out = tmp_path / "broken.scpt"
    result = subprocess.run(
        ["osacompile", "-o", str(out), "-e", 'display dialog "x" buttons {'],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode != 0


# --- quitting never hangs on an open dialog --------------------------------


def test_close_open_dialog_unblocks_a_waiting_ask_and_answers_no(monkeypatch):
    _on(monkeypatch, "darwin")
    release = threading.Event()

    class BlockingPopen(FakePopen):
        def communicate(self, timeout=None):
            release.wait(5)
            # Worst case: the child had already printed Yes when quit killed it.
            self.returncode = 0
            return MAC_YES, ""

        def kill(self):
            super().kill()
            release.set()

        terminate = kill

    monkeypatch.setattr(meeting_dialog.subprocess, "Popen", BlockingPopen)
    answers = []
    t = threading.Thread(target=lambda: answers.append(meeting_dialog.ask(START, END)))
    t.start()
    for _ in range(100):
        if BlockingPopen.instances:
            break
        threading.Event().wait(0.01)
    assert BlockingPopen.instances, "the dialog never started"
    meeting_dialog.close_open_dialog()
    t.join(5)
    assert not t.is_alive(), "quit must not hang on an open dialog"
    assert [a.outcome for a in answers] == [meeting_dialog.NO], "a dialog closed by quit is never a Yes"
    assert BlockingPopen.instances[0].killed is True


def test_close_open_dialog_with_nothing_open_is_harmless():
    meeting_dialog.close_open_dialog()


@pytest.mark.skipif(shutil.which("osascript") is None, reason="needs macOS osascript")
def test_macos_script_answer_format_matches_what_ask_accepts(tmp_path):
    """Run the REAL script with only the `display dialog` line swapped for a
    canned answer record (so no dialog is shown) and check osascript prints the
    exact text ask() treats as Yes, and that No / timeout print something else."""
    lines = meeting_dialog.macos_script_lines()
    dialog = next(i for i, ln in enumerate(lines) if "display dialog" in ln)

    def run(record):
        patched = list(lines)
        patched[dialog] = f"set r to {record}"
        cmd = ["osascript"]
        for ln in patched:
            cmd += ["-e", ln]
        cmd.append("text")
        return subprocess.run(cmd, capture_output=True, text=True, timeout=60)

    yes = run('{button returned:"Yes, count it", gave up:false}')
    assert yes.returncode == 0, yes.stderr
    assert yes.stdout.strip() == meeting_dialog._MAC_YES_OUTPUT
    no = run('{button returned:"No", gave up:false}')
    assert no.stdout.strip() != meeting_dialog._MAC_YES_OUTPUT
    timeout = run('{button returned:"Yes, count it", gave up:true}')
    assert timeout.stdout.strip() != meeting_dialog._MAC_YES_OUTPUT


# --- released on macOS only ------------------------------------------------


@pytest.mark.parametrize("platform,asks", [("darwin", True), ("win32", False), ("linux", False)])
def test_the_question_is_asked_on_macs_only(monkeypatch, platform, asks):
    """Uses the production default, not an injected ``supported``: an eligible
    span opens a dialog on a Mac and nowhere else."""
    from src.meeting_confirm import MeetingQuestion

    _on(monkeypatch, platform)
    opened = []
    question = MeetingQuestion(
        is_enabled=lambda: True,
        session=lambda: (True, 1),
        upload=lambda s, e: None,
        clip=lambda s, e: (s, e),
        ask=lambda s, e: opened.append((s, e)) or meeting_dialog.DialogResult(meeting_dialog.NO),
        min_span_seconds=60,
    )
    thread = question.offer(START, END, True)
    if thread is not None:
        thread.join(5)
    assert bool(opened) is asks
