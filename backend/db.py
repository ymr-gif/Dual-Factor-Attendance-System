import os
import re
from contextlib import contextmanager
from datetime import datetime, time

import numpy as np
import psycopg2
import psycopg2.extras
from pgvector.psycopg2 import register_vector

from . import decision

# The default DSN is for the LOCAL DEV container only (see README / docker run). It is
# NOT a production credential — set DB_DSN in .env with a real password before deploying.
DB_DSN = os.environ.get(
    "DB_DSN", "dbname=attendance user=attendance password=attendance host=localhost port=5433"
)
# Step 21: HH:MM cutoff for "late" (default 08:00). Set empty to disable.
_LATE_CUTOFF_STR = os.environ.get("LATE_CUTOFF", "08:00")
LATE_CUTOFF = None
if _LATE_CUTOFF_STR:
    try:
        LATE_CUTOFF = time.fromisoformat(_LATE_CUTOFF_STR)
    except ValueError:
        pass


def _local_utc_offset():
    """This machine's current offset from UTC, as a timedelta (None if unknown)."""
    return datetime.now().astimezone().utcoffset()


def _system_timezone() -> str | None:
    """This machine's time zone, in a form Postgres accepts: the IANA name behind
    /etc/localtime when it is a zoneinfo link (Linux, macOS), else the current UTC
    offset as a POSIX zone string."""
    target = os.path.realpath("/etc/localtime")
    marker = "zoneinfo/"
    if marker in target:
        return target.split(marker, 1)[1]
    offset = _local_utc_offset()
    if offset is None:
        return None
    minutes = int(offset.total_seconds() // 60)
    hours, mins = divmod(abs(minutes), 60)
    # POSIX zone strings count the offset westward, so the sign after the name is the
    # opposite of the one in the name: UTC+8 is written <+0800>-08:00.
    name_sign, posix_sign = ("+", "-") if minutes >= 0 else ("-", "+")
    return f"<{name_sign}{hours:02d}{mins:02d}>{posix_sign}{hours:02d}:{mins:02d}"


# The attendance clock. Every "which day" and "what time" question is answered in SQL
# (ts::date, ts::time, CURRENT_DATE), in the session's time zone, and Postgres in Docker
# defaults that to UTC. In a UTC+8 school that files a 07:30 tap under the previous day
# and compares 23:30 against LATE_CUTOFF. Each session is therefore switched to the zone
# the school runs on: ATTENDANCE_TZ when set (an IANA name such as Asia/Manila), else
# this machine's own zone.
SESSION_TZ = os.environ.get("ATTENDANCE_TZ") or _system_timezone()
_tz_warned = False


def _use_attendance_clock(conn) -> None:
    """Switch the session to SESSION_TZ. Best-effort: a zone Postgres does not know is
    reported once and the session keeps the server default."""
    global _tz_warned
    if not SESSION_TZ:
        return
    try:
        with conn.cursor() as cur:
            cur.execute("SET TIME ZONE %s", (SESSION_TZ,))
        conn.commit()
    except Exception as e:
        conn.rollback()
        if not _tz_warned:
            _tz_warned = True
            print(f"db: could not set session time zone {SESSION_TZ!r}: {e}")
            print("db: days and LATE_CUTOFF are counted on the database server's clock")


def embedding_to_numpy(v):
    """Normalize a fetched `vector` column to a numpy float32 array.

    pgvector-python 0.5.0 and 0.5.1 decode `vector` columns into their own
    `Vector` wrapper; 0.4.x hands back a raw ndarray. np.asarray() doesn't know how to unpack a Vector (it isn't
    list-like or buffer-like to numpy), so every downstream np.asarray(embedding)
    call raised TypeError for any row read through this module until callers
    unwrap it here first.
    """
    if v is None:
        return None
    if hasattr(v, "to_numpy"):
        return v.to_numpy()
    return np.asarray(v, dtype=np.float32)


@contextmanager
def get_conn():
    conn = psycopg2.connect(DB_DSN)
    _use_attendance_clock(conn)
    # Enable vector <-> numpy adaptation. Best-effort: the very first connection
    # (from init_db, before CREATE EXTENSION runs) has no `vector` type yet, so
    # skip silently — every later connection registers fine.
    try:
        register_vector(conn)
    except Exception:
        pass
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    schema_path = os.path.join(os.path.dirname(__file__), "schema.sql")
    with open(schema_path) as f:
        schema = f.read()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(schema)


# --- Phase 1: Student CRUD ---


class CardConflict(ValueError):
    """The card UID is on another student, or was reported lost (PC-024)."""


def _refuse_revoked(cur, uid):
    cur.execute("SELECT 1 FROM revoked_cards WHERE uid = %s", (uid,))
    if cur.fetchone() is not None:
        raise CardConflict("this card was reported lost; mark it found first")


def insert_student(student_id: str, uid: str, name: str | None = None,
                   guardian_email: str | None = None, guardian_mobile: str | None = None):
    """Create a new student. Raises ValueError on duplicate student_id or uid."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            _refuse_revoked(cur, uid)
            try:
                cur.execute(
                    """
                    INSERT INTO students (student_id, uid, name, guardian_email, guardian_mobile)
                    VALUES (%s, %s, %s, %s, %s)
                    RETURNING student_id, uid, name, guardian_email, guardian_mobile
                    """,
                    (student_id, uid, name, guardian_email, guardian_mobile),
                )
                return cur.fetchone()
            except psycopg2.errors.UniqueViolation as e:
                raise ValueError(f"duplicate student_id or uid: {e}")


def update_student(student_id: str, uid: str | None = None, name: str | None = None,
                   guardian_email: str | None = None, guardian_mobile: str | None = None):
    """Update student fields (only non-None values). Raises ValueError if not found."""
    sets, params = [], []
    if uid is not None:
        sets.append("uid = %s")
        params.append(uid)
    if name is not None:
        sets.append("name = %s")
        params.append(name)
    if guardian_email is not None:
        sets.append("guardian_email = %s")
        params.append(guardian_email)
    if guardian_mobile is not None:
        sets.append("guardian_mobile = %s")
        params.append(guardian_mobile)
    if not sets:
        return get_student(student_id)
    params.append(student_id)
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            if uid is not None:
                _refuse_revoked(cur, uid)
            try:
                cur.execute(
                    f"""
                    UPDATE students SET {", ".join(sets)}
                    WHERE student_id = %s
                    RETURNING student_id, uid, name, guardian_email, guardian_mobile
                    """,
                    params,
                )
            except psycopg2.errors.UniqueViolation:
                raise CardConflict("this card is on another student")
            row = cur.fetchone()
            if not row:
                raise ValueError(f"no student with student_id={student_id}")
            return row


# --- PC-024: lost cards ---


def find_revoked_card(uid: str):
    """The owner of a card reported lost ({student_id, name}), or None."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT s.student_id, s.name FROM revoked_cards r "
                "JOIN students s USING (student_id) WHERE r.uid = %s",
                (uid,),
            )
            return cur.fetchone()


def _lock_student(cur, student_id):
    cur.execute("SELECT uid FROM students WHERE student_id = %s FOR UPDATE", (student_id,))
    row = cur.fetchone()
    if row is None:
        raise LookupError(f"no such student {student_id}")
    return row["uid"]


def mark_card_lost(student_id: str, actor: str):
    """Move the student's card to revoked_cards and leave the student with no card.
    LookupError: no such student. ValueError: the student has no card."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            uid = _lock_student(cur, student_id)
            if uid is None:
                raise ValueError("this student has no card to report lost")
            cur.execute("UPDATE students SET uid = NULL WHERE student_id = %s", (student_id,))
            cur.execute(
                "INSERT INTO revoked_cards (uid, student_id, revoked_by) VALUES (%s, %s, %s)",
                (uid, student_id, actor),
            )
    return {"student_id": student_id, "uid": None}


def link_card(student_id: str, uid: str, actor: str):
    """Give the student a new card. A card the student still has is revoked first.
    LookupError: no such student. CardConflict: the UID is on the roster or lost."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            current = _lock_student(cur, student_id)
            if current == uid:
                raise CardConflict("this is already the student's card")
            _refuse_revoked(cur, uid)
            cur.execute("SELECT 1 FROM students WHERE uid = %s", (uid,))
            if cur.fetchone() is not None:
                raise CardConflict("this card is on another student")
            if current is not None:
                cur.execute("UPDATE students SET uid = NULL WHERE student_id = %s", (student_id,))
                cur.execute(
                    "INSERT INTO revoked_cards (uid, student_id, revoked_by) VALUES (%s, %s, %s)",
                    (current, student_id, actor),
                )
            try:
                cur.execute("UPDATE students SET uid = %s WHERE student_id = %s", (uid, student_id))
            except psycopg2.errors.UniqueViolation:
                raise CardConflict("this card is on another student")
    return {"student_id": student_id, "uid": uid, "revoked_old": current is not None}


def mark_card_found(student_id: str):
    """Give the student back the card they most recently reported lost.
    LookupError: no such student, or no lost card. ValueError: they have a card now."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            if _lock_student(cur, student_id) is not None:
                raise ValueError("this student already has a card; report it lost first")
            cur.execute(
                "SELECT uid FROM revoked_cards WHERE student_id = %s "
                "ORDER BY revoked_at DESC LIMIT 1",
                (student_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise LookupError("this student has no lost card")
            cur.execute("DELETE FROM revoked_cards WHERE uid = %s", (row["uid"],))
            cur.execute("UPDATE students SET uid = %s WHERE student_id = %s", (row["uid"], student_id))
    return {"student_id": student_id, "uid": row["uid"]}


# --- Phase 3: Review queue ---


def insert_review(log_id: int, student_id: str | None, status: str, reason: str | None = None):
    """Add a tap that failed a check to the review queue (one row per log)."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO review_queue (log_id, student_id, status, reason)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                RETURNING id
                """,
                (log_id, student_id, status, reason),
            )
            return cur.fetchone()


def get_review_queue(limit: int = 100):
    """Unresolved review items, newest first, joined to log data."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT r.id, r.log_id, r.student_id, s.name AS student_name,
                       r.status, r.reason, r.created_at,
                       l.uid, l.ts AS log_ts, l.method, l.face_score,
                       l.face_match, l.liveness_score, l.liveness_pass
                FROM review_queue r
                LEFT JOIN students s ON s.student_id = r.student_id
                LEFT JOIN attendance_logs l ON l.id = r.log_id
                WHERE r.resolved_at IS NULL
                ORDER BY r.created_at DESC
                LIMIT %s
                """,
                (limit,),
            )
            return cur.fetchall()


def resolve_review(review_id: int, resolution: str, resolved_by: str = "operator",
                   identified_as: str | None = None):
    """Resolve a review item. resolution is 'confirmed', 'override', 'dismiss', or
    'identified' (PC-031): a guard picked `identified_as` from the roster for a face
    with no tap. Only a `tailgating` row takes 'identified'. Raises ValueError when the
    row is not open, or LookupError when the student is not on the roster."""
    if resolution != "identified":
        identified_as = None
    elif not identified_as:
        raise LookupError("no student picked")
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            try:
                cur.execute(
                    """
                    UPDATE review_queue
                    SET resolved_at = now(), resolved_by = %s, resolution = %s,
                        identified_as = %s
                    WHERE id = %s AND resolved_at IS NULL
                      AND (%s::text IS NULL OR status = 'tailgating')
                    RETURNING id, log_id, student_id, status, resolved_at, resolved_by,
                              resolution, identified_as
                    """,
                    (resolved_by, resolution, identified_as, review_id, identified_as),
                )
            except psycopg2.errors.ForeignKeyViolation:
                raise LookupError(f"no such student {identified_as}") from None
            row = cur.fetchone()
            if not row:
                raise ValueError(f"review {review_id} not found, already resolved, "
                                 "or not a face with no tap")
            return row


# --- Phase 5: Runtime settings ---


def get_setting(key: str, default: str | None = None) -> str | None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM settings WHERE key = %s", (key,))
            row = cur.fetchone()
            return row[0] if row else default


def set_setting(key: str, value: str):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO settings (key, value) VALUES (%s, %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                """,
                (key, value),
            )


def get_all_settings() -> dict[str, str]:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT key, value FROM settings ORDER BY key")
            return dict(cur.fetchall())


def find_student_by_uid(uid: str):
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM students WHERE uid = %s", (uid,))
            row = cur.fetchone()
    if row is not None:
        row["face_embedding"] = embedding_to_numpy(row["face_embedding"])
    return row


def insert_log(
    uid: str,
    student_id: str | None,
    method: str,
    liveness_score: float | None = None,
    face_score: float | None = None,
    face_match: bool | None = None,
    liveness_pass: bool | None = None,
    status: str | None = None,
    ts=None,  # None: now. Set when a verdict is saved later than it was reached.
):
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO attendance_logs
                    (uid, student_id, method, liveness_score, face_score,
                     face_match, liveness_pass, status, ts)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s, now()))
                RETURNING id, uid, student_id, ts, method,
                          liveness_score, face_score, face_match, liveness_pass, status
                """,
                (uid, student_id, method, liveness_score, face_score,
                 face_match, liveness_pass, status, ts),
            )
            return cur.fetchone()


def get_student(student_id: str):
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM students WHERE student_id = %s", (student_id,))
            row = cur.fetchone()
    if row is not None:
        row["face_embedding"] = embedding_to_numpy(row["face_embedding"])
    return row


def set_face_embedding(student_id: str, embedding, embed_model: str | None = None):
    """Store a student's averaged reference embedding + provenance (Step 33:
    embed_model, enrolled_at). Raises if no such student."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE students
                   SET face_embedding = %s, embed_model = %s, enrolled_at = now()
                 WHERE student_id = %s
                """,
                (embedding, embed_model, student_id),
            )
            if cur.rowcount == 0:
                raise ValueError(f"no student with student_id={student_id}")


# --- Privacy / compliance (Step 20) ---


def set_consent(student_id: str, granted: bool):
    """Record the family's answer on face checks. Raises if no such student.
    face_consent_at is the time of the answer, so a "no" differs from never asked."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE students
                   SET face_consent = %s,
                       face_consent_at = now()
                 WHERE student_id = %s
                """,
                (granted, student_id),
            )
            if cur.rowcount == 0:
                raise ValueError(f"no student with student_id={student_id}")


def insert_audit(actor: str, action: str, target: str | None = None, detail: str | None = None):
    """Append an operator audit entry (Step 20). Best-effort — callers wrap it so an
    audit failure never blocks the underlying action."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO audit_log (actor, action, target, detail)
                VALUES (%s, %s, %s, %s)
                RETURNING id, ts, actor, action, target, detail
                """,
                (actor, action, target, detail),
            )
            return cur.fetchone()


# --- Guardian notification log (PC-020) ---

_NOTIFICATION_COLUMNS = (
    "id, log_id, channel, t0, t1, latency_ms, status, provider_message_id, error, attempts"
)


def insert_notification(log_id: int, channel: str, t0, status: str = "PENDING",
                        error: str | None = None):
    """Open the row for one entry on one channel. Returns it, or None when that entry
    already has a row for the channel, in which case nothing more may be sent."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                f"""
                INSERT INTO notification_log (log_id, channel, t0, status, error)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (log_id, channel) DO NOTHING
                RETURNING {_NOTIFICATION_COLUMNS}
                """,
                (log_id, channel, t0, status, error),
            )
            return cur.fetchone()


def claim_notification(notification_id: int) -> bool:
    """Take a PENDING row for one send attempt. False when it is not PENDING or another
    attempt holds it, so two senders never both send it."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE notification_log
                   SET claimed_at = clock_timestamp(), attempts = attempts + 1
                 WHERE id = %s AND status = 'PENDING' AND claimed_at IS NULL
                """,
                (notification_id,),
            )
            return cur.rowcount == 1


def release_notification(notification_id: int, error: str | None = None) -> None:
    """Give a claimed row back after an attempt that will be tried again."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE notification_log SET claimed_at = NULL, error = %s
                 WHERE id = %s AND status = 'PENDING'
                """,
                (error, notification_id),
            )


def finish_notification(notification_id: int, status: str,
                        provider_message_id: str | None = None, error: str | None = None):
    """Close a PENDING row. DELIVERED stamps t1 and the latency since t0; any other
    status leaves both empty. Returns the row, or None when it was already closed."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                f"""
                WITH c AS (SELECT clock_timestamp() AS at)
                UPDATE notification_log n
                   SET status = %s, provider_message_id = %s, error = %s, claimed_at = NULL,
                       t1 = CASE WHEN %s = 'DELIVERED' THEN c.at END,
                       latency_ms = CASE WHEN %s = 'DELIVERED'
                           THEN ROUND(EXTRACT(EPOCH FROM (c.at - n.t0)) * 1000) END
                  FROM c
                 WHERE n.id = %s AND n.status = 'PENDING'
                RETURNING {_NOTIFICATION_COLUMNS}
                """,
                (status, provider_message_id, error, status, status, notification_id),
            )
            return cur.fetchone()


def pending_notifications():
    """Every message still PENDING, oldest first, with what is needed to send it again:
    the entry time and the guardian's contacts. Read once when the backend starts
    (PC-021); `claimed_at` tells whether a send was under way when it stopped."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT n.id, n.log_id, n.channel, n.t0, n.claimed_at, n.attempts,
                       s.name, s.guardian_email, s.guardian_mobile
                  FROM notification_log n
                  JOIN attendance_logs l ON l.id = n.log_id
                  LEFT JOIN students s ON s.student_id = l.student_id
                 WHERE n.status = 'PENDING'
                 ORDER BY n.t0, n.id
                """
            )
            return cur.fetchall()


def get_notifications(date_from: str | None = None, date_to: str | None = None):
    """The notification log, oldest first, for the report and the export. The dates
    are YYYY-MM-DD, inclusive, on the attendance clock."""
    clauses, params = [], []
    if date_from:
        clauses.append("t0::date >= %s")
        params.append(date_from)
    if date_to:
        clauses.append("t0::date <= %s")
        params.append(date_to)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                f"SELECT {_NOTIFICATION_COLUMNS} FROM notification_log {where} ORDER BY t0, id",
                params,
            )
            return cur.fetchall()


def get_audit(limit: int = 100):
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT id, ts, actor, action, target, detail FROM audit_log ORDER BY ts DESC LIMIT %s",
                (limit,),
            )
            return cur.fetchall()


# Audit rows whose target is a student ID. `review_resolve` rows target "review#<n>".
STUDENT_AUDIT_ACTIONS = ("create", "update", "enroll", "consent", "contact_test", "erase",
                         "card_lost", "card_new", "card_found", "card_capture")


def names_student(text: str | None, student_id: str, uid: str | None = None) -> bool:
    """Whether a line the system wrote names this student. Three forms exist: the
    duplicate-face note on someone else's enrolment (`dup?~<id>@<score>`), a review
    reason (`nearest=<id>`), and the `uid=<card>` an older build put on a create row.
    Only those are looked for. A free search for the ID would let the erase of a
    student called TEST or 3 blank every row that holds the word."""
    if not text or not student_id:
        return False
    sid = re.escape(student_id)
    if re.search(rf"dup\?~{sid}@-?[\d.]+$", text) or re.search(rf"nearest={sid}$", text):
        return True
    return bool(uid) and re.fullmatch(rf"uid={re.escape(uid)}", text, re.IGNORECASE) is not None


def delete_student(student_id: str, actor: str | None = None):
    """Right-to-erasure (Step 20, PC-044). In one transaction:

    - the attendance logs under the student ID, and the taps the card made before it
      was put on the roster; their review and notification rows go with them
    - the roster row, and with it the face template and the guardian contacts
    - the audit rows about the student lose their target and detail; a row about
      someone else, or a review reason, that names the student (`names_student`)
      loses that text
    - with `actor`, the audit row that records the erase: counts only, no target.
      It is written here so that an erase cannot happen without its record.

    An ID that is not on the roster is acted on only when an audit row about a student
    carries it, which is what an erase by an older build left behind. Any other ID
    changes nothing and returns zeros.

    Cards the student reported lost (PC-024) count as theirs too, and their
    revoked_cards rows go with the roster row (ON DELETE CASCADE).

    Returns the counts, and the card UIDs (`uid`, `old_uids`) so the caller can clean
    what is not in the database. They are not for the API response or the audit log."""
    student_id = (student_id or "").strip()
    counts = {"logs": 0, "students": 0, "notifications": 0, "audit_rows": 0, "uid": None,
              "old_uids": []}
    if not student_id:
        return counts
    actions = list(STUDENT_AUDIT_ACTIONS)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT uid FROM students WHERE student_id = %s", (student_id,))
            found = cur.fetchone()
            uid = found[0] if found else None
            if found is None:
                cur.execute(
                    "SELECT 1 FROM audit_log WHERE target = %s AND action = ANY(%s) LIMIT 1",
                    (student_id, actions),
                )
                if cur.fetchone() is None:
                    return counts

            cur.execute("SELECT uid FROM revoked_cards WHERE student_id = %s ORDER BY uid",
                        (student_id,))
            old_uids = [r[0] for r in cur.fetchall()]
            cards = [u for u in [uid, *old_uids] if u]
            own = "student_id = %s OR (student_id IS NULL AND uid = ANY(%s))"
            cur.execute(
                f"""SELECT count(*) FROM notification_log
                     WHERE log_id IN (SELECT id FROM attendance_logs WHERE {own})""",
                (student_id, cards),
            )
            counts["notifications"] = cur.fetchone()[0]
            cur.execute(f"DELETE FROM attendance_logs WHERE {own}", (student_id, cards))
            counts["logs"] = cur.rowcount
            cur.execute("DELETE FROM students WHERE student_id = %s", (student_id,))
            counts["students"] = cur.rowcount

            cur.execute(
                "UPDATE audit_log SET target = NULL, detail = NULL "
                "WHERE target = %s AND action = ANY(%s)",
                (student_id, actions),
            )
            scrubbed = cur.rowcount
            for table, column in (("audit_log", "detail"), ("review_queue", "reason")):
                cur.execute(f"SELECT id, {column} FROM {table} WHERE {column} IS NOT NULL")
                ids = [i for i, text in cur.fetchall()
                       if any(names_student(text, student_id, c) for c in cards or [None])]
                if ids:
                    cur.execute(f"UPDATE {table} SET {column} = NULL WHERE id = ANY(%s)", (ids,))
                scrubbed += len(ids)
            counts["audit_rows"] = scrubbed

            if actor is not None:
                cur.execute(
                    "INSERT INTO audit_log (actor, action, target, detail) "
                    "VALUES (%s, 'erase', NULL, %s)",
                    (actor, erase_detail(counts)),
                )
    counts["uid"] = uid
    counts["old_uids"] = old_uids
    return counts


def erase_detail(counts: dict) -> str:
    """What the erase audit row says: how much went, not whose."""
    return " ".join(
        f"{k}={counts[k]}" for k in ("logs", "students", "notifications", "audit_rows")
    )


def purge_old_logs(cutoff):
    """Delete attendance logs with ts < cutoff (a datetime). Never touches roster.
    Returns rows deleted."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM attendance_logs WHERE ts < %s", (cutoff,))
            return cur.rowcount


def null_old_scores(cutoff):
    """Null the raw biometric scores on logs older than cutoff, keeping the row +
    status for attendance counts (Step 20 score retention). Returns rows updated."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE attendance_logs
                   SET face_score = NULL, liveness_score = NULL,
                       face_match = NULL, liveness_pass = NULL
                 WHERE ts < %s
                   AND (face_score IS NOT NULL OR liveness_score IS NOT NULL
                        OR face_match IS NOT NULL OR liveness_pass IS NOT NULL)
                """,
                (cutoff,),
            )
            return cur.rowcount


# --- Read queries for the operator API (Step 11) ---


def get_attendance(date=None, status=None, student_id=None, limit=100):
    """Attendance logs (newest first) joined to the student name. Never returns
    embeddings. All filters optional; `limit` is clamped by the caller."""
    clauses, params = [], []
    if date:
        clauses.append("l.ts::date = %s")
        params.append(date)
    if status:
        clauses.append("l.status = %s")
        params.append(status)
    if student_id:
        clauses.append("l.student_id = %s")
        params.append(student_id)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(limit)
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                f"""
                SELECT l.id, l.uid, l.student_id, s.name AS student_name, l.ts,
                       l.method, l.status, l.face_score, l.face_match,
                       l.liveness_score, l.liveness_pass
                FROM attendance_logs l
                LEFT JOIN students s ON s.student_id = l.student_id
                {where}
                ORDER BY l.ts DESC
                LIMIT %s
                """,
                params,
            )
            return cur.fetchall()


def get_students():
    """Roster with an `enrolled` flag. Deliberately omits face_embedding (PII)."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT student_id, uid, name, guardian_email, guardian_mobile,
                       (face_embedding IS NOT NULL) AS enrolled,
                       face_consent, face_consent_at, embed_model, enrolled_at,
                       (SELECT count(*) FROM revoked_cards r
                         WHERE r.student_id = students.student_id) AS lost_cards
                FROM students
                ORDER BY student_id
                """
            )
            return cur.fetchall()


def search_face(embedding, k: int = 1):
    """Cardless 1:N nearest-face search (Step 31 tailgater ID). Returns the k nearest
    enrolled students by cosine similarity (`1 - (emb <=> ref)`), most-similar first.
    `embedding` is a numpy float32 512-vector (register_vector adapts it)."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT student_id, name, uid,
                       1 - (face_embedding <=> %s) AS similarity
                FROM students
                WHERE face_embedding IS NOT NULL
                ORDER BY face_embedding <=> %s
                LIMIT %s
                """,
                (embedding, embedding, k),
            )
            return cur.fetchall()


def find_duplicate(embedding, threshold, exclude_student_id=None, k: int = 3):
    """Duplicate-enrollment check (Step 33): 1:N vs the gallery. Returns the nearest
    OTHER enrolled student whose similarity >= threshold, or None."""
    for r in search_face(embedding, k):
        if exclude_student_id and r["student_id"] == exclude_student_id:
            continue
        if r["similarity"] is not None and r["similarity"] >= threshold:
            return r
    return None


def stale_enrollments(cutoff=None, current_model=None):
    """Re-enrollment reminders (Step 33): enrolled students whose reference is older
    than `cutoff` (a datetime) OR was made by a different model than `current_model`.
    Returns [] if neither criterion is given."""
    ors, params = [], []
    if cutoff is not None:
        ors.append("(enrolled_at IS NULL OR enrolled_at < %s)")
        params.append(cutoff)
    if current_model is not None:
        ors.append("(embed_model IS NULL OR embed_model <> %s)")
        params.append(current_model)
    if not ors:
        return []
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                f"""
                SELECT student_id, name, embed_model, enrolled_at
                FROM students
                WHERE face_embedding IS NOT NULL AND ({" OR ".join(ors)})
                ORDER BY enrolled_at NULLS FIRST
                """,
                params,
            )
            return cur.fetchall()


def get_stats_today():
    """Today's tap counts keyed by status (accepted/flagged/rejected/…)."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COALESCE(status, 'unknown') AS status, COUNT(*)
                FROM attendance_logs
                WHERE ts::date = CURRENT_DATE
                GROUP BY status
                """
            )
            counts = {row[0]: row[1] for row in cur.fetchall()}
    return {"date": "today", "total": sum(counts.values()), "by_status": counts}


# --- Step 21: Attendance sessions, summary, CSV ---

# Which attendance_logs rows count toward attendance. Two ways in: the tap's status
# counts (decision.counts_as_present), or an operator overrode the verdict in the
# review queue. `l` is the attendance_logs alias; pass decision.not_counted_statuses()
# as the `not_counted` parameter. The attendance_sessions view (schema.sql) applies
# the same rule.
_COUNTED_SQL = """
    (
        l.status IS NULL
        OR l.status <> ALL(%(not_counted)s)
        OR EXISTS (
            SELECT 1 FROM review_queue r
            WHERE r.log_id = l.id AND r.resolution = 'override'
        )
    )
"""


def get_sessions(student_id: str | None = None, date: str | None = None):
    """Query the attendance_sessions view. Returns newest first."""
    clauses, params = [], []
    if student_id:
        clauses.append("s.student_id = %s")
        params.append(student_id)
    if date:
        clauses.append("s.session_date = %s")
        params.append(date)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                f"""
                SELECT s.student_id, st.name AS student_name, s.session_date,
                       s.check_in, s.check_out, s.duration_minutes
                FROM attendance_sessions s
                LEFT JOIN students st ON st.student_id = s.student_id
                {where}
                ORDER BY s.check_in DESC
                """,
                params if params else None,
            )
            return cur.fetchall()


def get_summary(date: str | None = None):
    """Attendance summary for one day (default: today on the attendance clock):
    expected vs present/absent/late.
    `expected` = all students with a UID (roster members).
    `present`  = students with >=1 tap that counts: a status that
                 decision.counts_as_present() accepts, or a tap an operator
                 overrode in the review queue. A rejected / no_face / mismatch /
                 spoof / tailgating tap on its own does not make a student present.
    `absent`   = expected students with no counted tap on that date.
    `late`     = present students whose first counted tap >= LATE_CUTOFF.
    """
    from datetime import date as date_type

    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

        if date:
            target_date = date_type.fromisoformat(date)
        else:
            # "Today" on the attendance clock (SESSION_TZ), the same one ts::date uses.
            cur.execute("SELECT CURRENT_DATE AS today")
            target_date = cur.fetchone()["today"]
        target_str = target_date.isoformat()

        cur.execute("SELECT student_id, name FROM students ORDER BY student_id")
        all_students = {r["student_id"]: r["name"] for r in cur.fetchall()}

        cur.execute(
            f"""
            SELECT DISTINCT l.student_id
            FROM attendance_logs l
            WHERE l.ts::date = %(day)s
              AND {_COUNTED_SQL}
            """,
            {"day": target_str, "not_counted": decision.not_counted_statuses()},
        )
        present_ids = {r["student_id"] for r in cur.fetchall() if r["student_id"]}

        cur.execute(
            """
            SELECT DISTINCT student_id
            FROM attendance_logs
            WHERE ts::date = %s
              AND status = 'unregistered'
            """,
            (target_str,),
        )
        unreg_ids = {r["student_id"] for r in cur.fetchall() if r["student_id"]}

    present_list = []
    late_count = 0
    for sid in sorted(present_ids):
        name = all_students.get(sid, sid)
        late = _is_late(sid, target_str)
        if late:
            late_count += 1
        present_list.append({"student_id": sid, "name": name, "late": late})

    absent_list = []
    for sid in sorted(all_students):
        if sid not in present_ids:
            absent_list.append({"student_id": sid, "name": all_students[sid]})

    return {
        "date": target_str,
        "expected": len(all_students),
        "present": present_list,
        "absent": absent_list,
        "late_count": late_count,
        "late_cutoff": LATE_CUTOFF.isoformat() if LATE_CUTOFF else None,
    }


def _is_late(student_id: str, date_str: str) -> bool:
    """Check whether a student's first counted tap on date_str was after LATE_CUTOFF."""
    if LATE_CUTOFF is None:
        return False
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT l.ts::time AS t
                FROM attendance_logs l
                WHERE l.student_id = %(student_id)s
                  AND l.ts::date = %(day)s
                  AND {_COUNTED_SQL}
                ORDER BY l.ts
                LIMIT 1
                """,
                {
                    "student_id": student_id,
                    "day": date_str,
                    "not_counted": decision.not_counted_statuses(),
                },
            )
            row = cur.fetchone()
            if row is None:
                return False
            return row[0] >= LATE_CUTOFF


def get_attendance_csv(date: str | None = None, status: str | None = None,
                       student_id: str | None = None, limit: int = 5000):
    """Same filters as get_attendance but returns raw rows for CSV export
    (no embedding columns)."""
    clauses, params = [], []
    if date:
        clauses.append("l.ts::date = %s")
        params.append(date)
    if status:
        clauses.append("l.status = %s")
        params.append(status)
    if student_id:
        clauses.append("l.student_id = %s")
        params.append(student_id)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(limit)
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                f"""
                SELECT l.id, l.uid, l.student_id, s.name AS student_name,
                       l.ts, l.method, l.status,
                       l.face_score, l.face_match, l.liveness_score, l.liveness_pass
                FROM attendance_logs l
                LEFT JOIN students s ON s.student_id = l.student_id
                {where}
                ORDER BY l.ts DESC
                LIMIT %s
                """,
                params,
            )
            return cur.fetchall()
