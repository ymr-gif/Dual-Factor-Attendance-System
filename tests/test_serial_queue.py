"""The reader's saved-tap file: one damaged line must not stop the reader."""

import json

import pytest

from backend import serial_reader


@pytest.fixture
def queue(monkeypatch, tmp_path):
    path = tmp_path / "failed_taps.jsonl"
    monkeypatch.setattr(serial_reader, "QUEUE_PATH", str(path))
    return path


@pytest.fixture
def posted(monkeypatch):
    uids = []
    monkeypatch.setattr(serial_reader, "post_tap", lambda uid: uids.append(uid) or True)
    return uids


def line(uid):
    return json.dumps({"uid": uid, "queued_at": 1.0}).encode() + b"\n"


@pytest.mark.parametrize("bad", [
    b'{"uid": "FAKE00', b"\x00\x00\x00", b"\xff\xfe junk", b'{"queued_at": 1.0}',
    b'["FAKE0003"]', b'{"uid": 7}',
], ids=["cut-short", "nulls", "not-utf8", "no-uid", "not-an-object", "uid-not-text"])
def test_a_bad_line_is_kept_aside_and_the_rest_are_sent(queue, posted, capsys, bad):
    queue.write_bytes(line("FAKE0001") + bad + b"\n" + line("FAKE0002"))

    serial_reader.flush_queue()

    assert posted == ["FAKE0001", "FAKE0002"]
    assert queue.read_bytes() == b""
    assert (queue.parent / "failed_taps.jsonl.bad").read_bytes() == bad + b"\n"
    assert "skipped 1 bad line" in capsys.readouterr().out


def test_a_tap_saved_after_an_unterminated_line_stays_readable(queue, monkeypatch):
    queue.write_bytes(line("FAKE0001").rstrip(b"\n"))
    monkeypatch.setattr(serial_reader, "post_tap", lambda uid: False)

    serial_reader.flush_queue()
    serial_reader.queue_failed_tap("FAKE0002")

    assert [json.loads(l)["uid"] for l in queue.read_text().splitlines()] == [
        "FAKE0001", "FAKE0002"]
