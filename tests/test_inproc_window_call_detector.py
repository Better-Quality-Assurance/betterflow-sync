"""#300 item 1: with ``in_process_window`` on, the in-process window stream feeds
the call detector, so a meeting window in front is seen as a call (the idle
manager's in-call suppression reads ``is_in_call()``). Before, only the
ActivityWatch window path called the detector."""

from tests.test_inproc_window_fraud_score import _engine, _inproc_windows  # noqa: F401
from src.sync.aw_client import BUCKET_TYPE_CALL


def _calls(sent):
    return [e for e in sent if e.get("bucket_type") == BUCKET_TYPE_CALL]


def test_a_meeting_window_in_front_is_a_call_on_the_inproc_stream():
    eng, sent = _engine([(50, "zoom.us", "Zoom Meeting"), (30, "zoom.us", "Zoom Meeting")])
    eng.input_source._on_press(10)

    eng.sync()

    assert eng.is_in_call(), "the in-process stream never reached the call detector"
    assert _calls(sent), f"no call event uploaded: {sent!r}"


def test_a_non_meeting_window_is_not_a_call():
    eng, sent = _engine([(50, "Editor", "report.docx"), (30, "Editor", "report.docx")])
    eng.input_source._on_press(10)

    eng.sync()

    assert not eng.is_in_call()
    assert not _calls(sent)
