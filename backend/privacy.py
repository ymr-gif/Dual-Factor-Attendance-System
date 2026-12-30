"""Privacy & compliance policy (Step 20).

Children's biometrics are sensitive. This module holds the *policy* — the consent
gate and the data-retention windows — while db.py holds the SQL. Everything is
env-driven and fail-open-compatible: gating skips face work, it never blocks a tap
from logging NFC-only.

  - Consent gate: FACE_CONSENT_REQUIRED. When on, enrollment and face matching
    require students.face_consent = TRUE. When off (default, for dev/back-compat),
    no gating. Flip it on in production before enrolling real children.
  - Retention: ATTENDANCE_RETENTION_DAYS deletes whole logs; SCORE_RETENTION_DAYS
    nulls just the raw biometric scores (keeps the row + status for counts). 0/unset
    = keep forever. Run via `make purge` (or a cron).
  - Erasure (PC-044): `erase_student` removes a student from the database and from
    the serial reader's queue of taps it could not post (FAILED_TAPS_QUEUE). Not
    reached from here: backups (`make backup` files) and a queue file kept on
    another machine.
"""

import json
import os
from datetime import datetime, timedelta, timezone

from . import db


def _bool(name: str, default: str) -> bool:
    return os.environ.get(name, default).lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


FACE_CONSENT_REQUIRED = _bool("FACE_CONSENT_REQUIRED", "false")
ATTENDANCE_RETENTION_DAYS = _int("ATTENDANCE_RETENTION_DAYS", 0)  # 0 = keep forever
SCORE_RETENTION_DAYS = _int("SCORE_RETENTION_DAYS", 0)  # 0 = keep forever
# The same file backend/serial_reader.py appends to, read from the same variable.
FAILED_TAPS_QUEUE = os.environ.get(
    "FAILED_TAPS_QUEUE", os.path.join(os.path.dirname(__file__), "failed_taps.jsonl")
)


def declined(student) -> bool:
    """True when the family was asked and said no. Never asked is not declined. The
    card alone then counts, and no face check is run for this student."""
    return bool(
        student and not student.get("face_consent") and student.get("face_consent_at")
    )


def consent_ok(student) -> bool:
    """True if face work is permitted for this student. When the policy is off, always
    true (back-compat). When on, requires an explicit face_consent = TRUE."""
    if not FACE_CONSENT_REQUIRED:
        return True
    return bool(student and student.get("face_consent"))


def enroll_allowed(student) -> bool:
    """Enrollment consent gate (same policy as matching)."""
    return consent_ok(student)


def scrub_failed_taps(uid: str | None, path: str | None = None) -> int:
    """Drop one card's lines from the queue of taps the serial reader could not post.
    Returns how many were dropped. The file is rewritten beside itself and swapped in,
    so a crash leaves the old file or the new one, never half of one."""
    path = path or FAILED_TAPS_QUEUE
    uid = (uid or "").strip().upper()
    if not uid or not os.path.exists(path):
        return 0
    kept, dropped = [], 0
    # surrogateescape + newline="": damaged bytes are read and written back unchanged.
    with open(path, errors="surrogateescape", newline="") as f:
        for line in f:
            try:
                queued = str(json.loads(line).get("uid", "")).strip().upper()
                hit = queued == uid
            except (ValueError, AttributeError):
                hit = uid in line.upper()  # a line that cannot be read is not trusted
            if hit:
                dropped += 1
            else:
                kept.append(line)
    if dropped:
        tmp = path + ".tmp"
        with open(tmp, "w", errors="surrogateescape", newline="") as f:
            f.writelines(kept)
        os.replace(tmp, path)
    return dropped


def erase_student(student_id: str, actor: str | None = None) -> dict:
    """Right-to-erasure (PC-044): the database rows and the audit row that records the
    erase, then the failed-tap queue. Returns counts only; nothing in them identifies
    the student. `queued_taps` is None when the queue file could not be cleaned, which
    the operator has to see."""
    counts = db.delete_student(student_id, actor)
    uid = counts.pop("uid", None)
    old_uids = counts.pop("old_uids", [])
    try:
        # ".bad" is where the reader keeps the lines it could not read.
        counts["queued_taps"] = sum(
            scrub_failed_taps(u, p)
            for p in (FAILED_TAPS_QUEUE, FAILED_TAPS_QUEUE + ".bad")
            for u in [uid, *old_uids])
    except OSError as e:
        print(f"erase: failed-tap queue not cleaned: {type(e).__name__}")
        counts["queued_taps"] = None
    return counts


def purge(now=None) -> dict:
    """Apply the retention windows. Returns counts of what changed. Never touches the
    roster. Idempotent — safe to run repeatedly (cron / `make purge`)."""
    now = now or datetime.now(timezone.utc)
    result = {"logs_deleted": 0, "scores_nulled": 0}
    if ATTENDANCE_RETENTION_DAYS > 0:
        cutoff = now - timedelta(days=ATTENDANCE_RETENTION_DAYS)
        result["logs_deleted"] = db.purge_old_logs(cutoff)
    if SCORE_RETENTION_DAYS > 0:
        cutoff = now - timedelta(days=SCORE_RETENTION_DAYS)
        result["scores_nulled"] = db.null_old_scores(cutoff)
    return result


def main():
    r = purge()
    print(
        f"purge: deleted {r['logs_deleted']} log(s) older than "
        f"{ATTENDANCE_RETENTION_DAYS}d; nulled scores on {r['scores_nulled']} log(s) older than "
        f"{SCORE_RETENTION_DAYS}d "
        f"({'no-op — retention unset' if not (ATTENDANCE_RETENTION_DAYS or SCORE_RETENTION_DAYS) else 'ok'})"
    )


if __name__ == "__main__":
    main()
