"""Pure note callback contracts; no Nexus database or device access."""
import sys
import json
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_nexus.core.note_payload import note_payload
from mino_nexus.loop.script_callback import _note
from mino_nexus.loop.script_runtime import _note_fields, CaseRuntime

def rejected(fields, reason, message="probe"):
    try:
        note_payload(message, fields)
    except ValueError as exc:
        assert str(exc) == reason, (str(exc), reason)
    else:
        raise AssertionError("invalid note accepted")


def contract():
    data = {"create": {"editing": True, "url": "/checkout"},
            "billing": {"rows": [{"fee": "0.00", "eta": [7, 12]}, {}]},
            "long": "x" * 1800, "many": list(range(60)), "final_editing": True}
    copied = note_payload("probe", data)
    assert copied["fields"] == data and copied["fields"] is not data
    copied["fields"]["billing"]["rows"][0]["eta"].append(99)
    assert data["billing"]["rows"][0]["eta"] == [7, 12]
    for bad in [float("nan"), float("inf"), object(), (1, 2), {1: "bad"}, "\ud800"]:
        rejected({"data": bad}, "note_data_invalid")
    overhead = len(json.dumps({"text": "probe", "fields": {"data": ""}}, separators=(",", ":")).encode())
    boundary = "x" * (65536 - overhead)
    assert note_payload("probe", {"data": boundary})["fields"]["data"] == boundary
    rejected({"data": boundary + "x"}, "note_payload_too_large")
    rejected({"data": "汉" * 22000}, "note_payload_too_large")
    rejected({"data": "\\" * 33000}, "note_payload_too_large")
    rejected({}, "note_message_too_large", "m" * 501)
    assert len(note_payload("m" * 500, {})["text"]) == 500
    rejected({"status": "pass"}, "note_reserved_field")
    deep = {}; current = deep
    for _ in range(9):
        current["nested"] = {}; current = current["nested"]
    rejected(deep, "note_depth_exceeded")
    cyclic = []; cyclic.append(cyclic)
    rejected({"data": cyclic}, "note_depth_exceeded")
    safe = note_payload("probe", {"data": {"token": "secret", "nested": [{"client_secret": "secret"}], "value": 1}})
    assert safe["fields"]["data"] == {"token": "[REDACTED]", "nested": [{"client_secret": "[REDACTED]"}], "value": 1}
    return data


def main():
    data = contract()
    assert _note_fields(data) == data
    events = []
    admission = SimpleNamespace(writer=SimpleNamespace(append=lambda *v: events.append(v)))
    for envelope in ({"op": "note", "text": "probe", "fields": data}, {"text": "probe", **data}):
        _note(admission, {"run_id": "run", "session_id": "session", **envelope})
        typ, payload = events[-1]
        assert typ == "script/note" and payload["text"] == "probe"
        assert all(payload[key] == value for key, value in data.items())
        assert "op" not in payload and "run_id" not in payload
    runtime = object.__new__(CaseRuntime)
    runtime._guard = lambda: None
    runtime._step_fields = lambda: {}
    runtime._emit = lambda **kwargs: None
    runtime._log_seq = 0; runtime.phase = "do"; runtime.writer = admission.writer
    runtime.note("legacy", **data)
    assert events[-1][1]["billing"] == data["billing"]
    assert runtime._log_seq == 1
    try:
        runtime.note("invalid", data=object())
    except ValueError:
        pass
    else:
        raise AssertionError("invalid legacy note accepted")
    assert runtime._log_seq == 1
    count = len(events)
    for fields in (None, [], {"bad": object()}, {"status": "pass"}):
        try:
            _note(admission, {"text": "probe", "fields": fields})
        except ValueError:
            pass
        else:
            raise AssertionError("invalid note persisted")
    assert len(events) == count
    print("PASS: nested JSON, long strings/lists, bounds/types/cycles, redaction, Scout envelope and flat legacy callback, no partial writes")


if __name__ == "__main__":
    main()
