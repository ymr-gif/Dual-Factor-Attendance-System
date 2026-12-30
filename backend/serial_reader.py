import json
import os
import time

import requests
import serial

from . import ports

PORT = os.environ.get("SERIAL_PORT", ports.DEFAULT_PORT)
BAUD = int(os.environ.get("SERIAL_BAUD", "9600"))
TAP_URL = os.environ.get("TAP_URL", "http://localhost:8001/tap")
QUEUE_PATH = os.environ.get(
    "FAILED_TAPS_QUEUE",
    os.path.join(os.path.dirname(__file__), "failed_taps.jsonl"),
)
RECONNECT_DELAY = 3


def post_tap(uid: str) -> bool:
    try:
        resp = requests.post(TAP_URL, json={"uid": uid}, timeout=5)
        print(resp.status_code, resp.json())
        return resp.ok
    except requests.RequestException as e:
        print(f"post failed: {e}")
        return False


def queue_failed_tap(uid: str):
    with open(QUEUE_PATH, "a") as f:
        f.write(json.dumps({"uid": uid, "queued_at": time.time()}) + "\n")


def _queued_uid(line: bytes) -> str | None:
    """The card UID in one saved line, or None if the line is damaged."""
    try:
        uid = json.loads(line.decode())["uid"]
    except (ValueError, KeyError, TypeError):
        return None
    return uid if isinstance(uid, str) and uid else None


def flush_queue():
    if not os.path.exists(QUEUE_PATH):
        return
    # Bytes, so a damaged line (e.g. power cut mid-write) is kept exactly as found.
    with open(QUEUE_PATH, "rb") as f:
        lines = [l.rstrip(b"\r\n") + b"\n" for l in f if l.strip()]
    if not lines:
        return
    remaining, bad = [], []
    for line in lines:
        uid = _queued_uid(line)
        if uid is None:
            bad.append(line)
        elif not post_tap(uid):
            remaining.append(line)
    if bad:
        # Saved before the queue is rewritten, so the line is never only in memory.
        with open(QUEUE_PATH + ".bad", "ab") as f:
            f.writelines(bad)
        print(f"warning: skipped {len(bad)} bad line(s) in the saved-tap file, "
              f"copy kept in {QUEUE_PATH}.bad")
    with open(QUEUE_PATH, "wb") as f:
        f.writelines(remaining)
    sent = len(lines) - len(bad) - len(remaining)
    if sent:
        print(f"flushed {sent} queued tap(s), {len(remaining)} still pending")


def open_serial():
    """Block until a board is open. Re-resolves each attempt, so replugging the
    board under a different name recovers without editing .env."""
    warned = False
    while True:
        port = ports.pick_port(PORT)
        if port is None:
            if not warned:
                print("no serial port found — waiting for a board "
                      "(run 'make ports' to see what's connected)")
                warned = True
            time.sleep(RECONNECT_DELAY)
            continue
        try:
            ser = serial.Serial(port, BAUD, timeout=1)
            print(f"listening on {port} @ {BAUD}")
            return ser
        except serial.SerialException as e:
            print(f"could not open {port}: {e} — retrying in {RECONNECT_DELAY}s")
            warned = False
            time.sleep(RECONNECT_DELAY)


def main():
    ser = open_serial()
    while True:
        try:
            line = ser.readline().decode(errors="ignore").strip()
        except serial.SerialException as e:
            print(f"serial read failed: {e} — reconnecting")
            ser.close()
            ser = open_serial()
            continue

        if not line.startswith("UID:"):
            continue
        uid = line[len("UID:"):].strip()
        if not uid:
            continue

        print(f"tap uid={uid}")
        flush_queue()
        if not post_tap(uid):
            queue_failed_tap(uid)


if __name__ == "__main__":
    main()
