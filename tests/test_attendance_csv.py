"""The attendance CSV must not let a typed-in value run as a spreadsheet formula."""

import csv
import io
from datetime import datetime

import pytest

from backend import db


@pytest.mark.parametrize("name", [
    "=1+1", "+Made Up", "-Made Up", "@Made Up", "\t=1+1", "\r=1+1",
])
def test_a_formula_like_name_is_exported_as_text(client, monkeypatch, name):
    row = {"id": 1, "uid": "FAKE0001", "student_id": "T001", "student_name": name,
           "ts": datetime(2026, 1, 5, 7, 0), "method": "nfc", "status": "present",
           "face_score": -0.12, "face_match": False,
           "liveness_score": None, "liveness_pass": None}
    monkeypatch.setattr(db, "get_attendance_csv", lambda **kw: [row])

    reply = client.get("/api/attendance.csv")

    assert reply.status_code == 200
    out = next(csv.DictReader(io.StringIO(reply.text, newline="")))
    assert out["student_name"] == "'" + name
    assert out["student_id"] == "T001"
    assert out["face_score"] == "-0.12"  # a number, not a typed-in value
