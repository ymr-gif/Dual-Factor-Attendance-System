import asyncio
import os
import secrets
import time

from collections import OrderedDict

from datetime import datetime, timedelta, timezone

from fastapi import (
    Depends,
    FastAPI,
    File,
    Header,
    HTTPException,
    Query,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import (
    cameras, contacts, db, decision, enrollment, events, face, livelog, liveness, matcher as matcher_mod,
    notify as notify_mod, notify_report, perception, ports, privacy,
)
from .notify import contact_test, notify

# --- MJPEG live camera stream (perception.on_frame → browser) ---

# Per-client fan-out: each connected /stream.mjpeg viewer gets its own bounded queue.
# The frame sink broadcasts to all of them, so viewers no longer steal frames from
# each other (Dashboard + Viewer + Register can watch simultaneously).
_mjpeg_subscribers: set[asyncio.Queue] = set()
_mjpeg_loop: asyncio.AbstractEventLoop | None = None

# Live camera-quality snapshot for the register guided flow (Register.tsx polls
# GET /api/perception/state). Computed every frame from perception's own detections —
# no extra camera open, no image stored.
_perception_state: dict = {}
_REG_BRIGHT_LOW = float(os.environ.get("REGISTER_BRIGHT_LOW", "55"))
_REG_BRIGHT_HIGH = float(os.environ.get("REGISTER_BRIGHT_HIGH", "215"))
_REG_CENTER_MAX = float(os.environ.get("REGISTER_CENTER_MAX", "0.45"))


def _broadcast_frame(data: bytes) -> None:
    """Runs on the event-loop thread (via call_soon_threadsafe). Fan one JPEG out to
    every connected client; for a slow client, drop its oldest frame rather than block."""
    for q in _mjpeg_subscribers:
        if q.full():
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            q.put_nowait(data)
        except asyncio.QueueFull:
            pass


def _note_frame(frame, ev):
    """Perception frame sink: tell the matcher the camera delivered a frame, so it can
    tell a tap nobody showed their face for from a tap the camera never watched."""
    matcher.note_frame(ev.get("ts"))


# Debug-only (DEBUG_SAVE_SNAPSHOTS): the project otherwise never writes a face photo to
# disk (README) — this exists for calibrating LIVENESS_THRESHOLD against real spoof
# attempts by eye, for test/dev sessions only. Never enable it for a real pilot with
# real students. track_id -> (frame, bbox) for whatever's currently in view; consumed by
# _save_snapshot when a tap resolves against that track.
_track_frames: "OrderedDict[int, tuple]" = OrderedDict()
_MAX_TRACK_FRAMES = 64


def _snapshot_frame_sink(frame, ev):
    for track in ev.get("tracks", []):
        tid = track["track_id"]
        _track_frames[tid] = (frame.copy(), track["bbox"])
        _track_frames.move_to_end(tid)
    while len(_track_frames) > _MAX_TRACK_FRAMES:
        _track_frames.popitem(last=False)


def _save_snapshot(log, o):
    """One annotated JPEG per present/spoof/tailgating outcome (the only ones with a
    track_id — nothing to show for a mismatch/no-face/unwatched tap), named so it can be
    matched back to its attendance_logs row by eye: {id}_{status}_{liveness}_{uid}.jpg"""
    track_id = o.get("track_id")
    entry = _track_frames.get(track_id) if track_id is not None else None
    if entry is None:
        return
    try:
        import cv2
        frame, bbox = entry
        annotated = frame.copy()
        x1, y1, x2, y2 = bbox
        status = log.get("status") or "unknown"
        color = (0, 180, 0) if status == decision.ACCEPTED else (0, 0, 220)
        cv2.rectangle(annotated, (x1, y1), (x2, y2), color, 2)
        live = o.get("liveness_score")
        label = f"{status} live={live:.2f}" if live is not None else status
        cv2.putText(annotated, label, (x1, max(0, y1 - 8)), cv2.FONT_HERSHEY_SIMPLEX,
                    0.5, color, 1, cv2.LINE_AA)
        live_pass = o.get("liveness_pass")
        live_tag = "na" if live is None else f"{'live' if live_pass else 'spoof'}{live:.2f}"
        name = f"{log['id']}_{status}_{live_tag}_{o.get('uid') or 'notap'}.jpg"
        cv2.imwrite(os.path.join(SNAPSHOT_DIR, name), annotated)
    except Exception as e:
        print(f"[debug] snapshot save failed: {e}")


def _on_frame_event(frame, ev):
    """Perception frame sink (called from camera thread). Draw boxes, encode JPEG,
    hand off to the async MJPEG endpoint via the event loop."""
    import cv2
    import numpy as np

    # Camera-quality snapshot (register guided flow). Cheap: reuses perception's
    # detections + the raw frame; brightness from the largest face region.
    tracks = ev.get("tracks", [])
    n_faces = len(tracks)
    face_px = 0
    brightness = None
    center_off = None
    h, w = frame.shape[:2]
    if n_faces:
        best = max(
            tracks,
            key=lambda t: min(t["bbox"][2] - t["bbox"][0], t["bbox"][3] - t["bbox"][1]),
        )
        x1, y1, x2, y2 = best["bbox"]
        face_px = int(min(x2 - x1, y2 - y1))
        region = frame[max(0, y1):min(h, y2), max(0, x1):min(w, x2)]
        if region.size:
            brightness = round(float(region.mean()), 1)
        center_off = round(abs((x1 + x2) / 2 - w / 2) / (w / 2), 3) if w else None
    else:
        brightness = round(float(frame.mean()), 1)
    global _perception_state
    _perception_state = {
        "ts": ev.get("ts") or time.time(),
        "n_faces": n_faces,
        "face_px": face_px,
        "brightness": brightness,
        "center_off": center_off,
    }

    loop = _mjpeg_loop
    if loop is None or not _mjpeg_subscribers:
        return  # no viewers connected: skip drawing and encoding (a JPEG a frame is not free on a slow laptop)

    # Draw bounding boxes on the frame
    annotated = frame.copy()
    for track in ev.get("tracks", []):
        x1, y1, x2, y2 = track["bbox"]
        color = (0, 180, 0) if track.get("recognized") else (0, 165, 255)  # green / amber BGR
        cv2.rectangle(annotated, (x1, y1), (x2, y2), color, 2)
        label = f"{'OK' if track.get('recognized') else '?'} #{track['track_id']}"
        cv2.putText(annotated, label, (x1, y1 - 6), cv2.FONT_HERSHEY_SIMPLEX, 0.45, color, 1, cv2.LINE_AA)

    ok, jpeg = cv2.imencode(".jpg", annotated, [cv2.IMWRITE_JPEG_QUALITY, 80])
    if not ok:
        return
    try:
        loop.call_soon_threadsafe(_broadcast_frame, jpeg.tobytes())
    except RuntimeError:
        pass  # loop closed


app = FastAPI()


# What a tap response and a live tap event never carry: the face template, and the
# guardian's contacts. Both go to the guard's screen and the card reader, and the
# contacts belong on the operator's roster only.
_NOT_FOR_THE_GUARD = ("face_embedding", "guardian_email", "guardian_mobile")


def _public_student(student):
    if not student:
        return None
    return {k: v for k, v in student.items() if k not in _NOT_FOR_THE_GUARD}


def _queue_review(log, reason=None, force=False):
    """Put a tap that failed a check in front of an operator (Step 34). `force` queues
    a tap whose status alone would not, i.e. one the camera never watched. Best-effort:
    a failed insert is printed and the tap carries on to notify + broadcast."""
    status = log.get("status")
    if not (force or decision.needs_review(status)):
        return
    try:
        db.insert_review(log["id"], log.get("student_id"), status, reason)
    except Exception as e:
        print(f"review queue insert failed: {e}")


def _write_outcome(o):
    """Matcher outcome writer (Step 31): log -> review queue -> notify -> broadcast.
    Fail-open, except the log row itself: if it cannot be written, the matcher is told
    to try again, and the row keeps the time of the first try."""
    try:
        log = db.insert_log(
            uid=o["uid"],
            student_id=o.get("student_id"),
            method=o.get("method", "nfc"),
            face_score=o.get("face_score"),
            face_match=o.get("face_match"),
            liveness_score=o.get("liveness_score"),
            liveness_pass=o.get("liveness_pass"),
            status=o["status"],
            ts=o.get("ts"),
        )
    except Exception as e:
        # SQLSTATE class 22 (bad data) or 23 (constraint): the database refuses this row
        # for good, for example after the student was erased. Do not keep it for a retry.
        # The database message names the student, so only the type and code go on.
        code = str(getattr(e, "pgcode", None) or "")
        if code[:2] in ("22", "23"):
            raise RuntimeError(
                f"verdict refused by the database: {type(e).__name__} ({code})"
            ) from None
        o.setdefault("ts", datetime.now(timezone.utc))
        raise matcher_mod.OutcomeNotSaved(type(e).__name__) from e
    camera_down = bool(o.get("camera_down"))
    if camera_down:
        # design-notes: the degraded mode must be visible, never a silent fallback.
        print(
            f"[ALERT] camera delivered no frame for tap uid={o['uid']}: "
            "logged card-only, queued for review"
        )
    if DEBUG_SAVE_SNAPSHOTS:
        _save_snapshot(log, o)
    _queue_review(log, o.get("reason"), force=camera_down)
    student = o.get("student")
    try:
        notify(student, log)
    except Exception as e:
        print(f"matcher notify failed: {e}")
    _trace_result(log, student)
    try:
        events.publish(
            jsonable_encoder(
                {"type": "tap", "student": _public_student(student), "log": log, "reason": o.get("reason")}
            )
        )
    except Exception as e:
        print(f"matcher event publish failed: {e}")


# Review reason for a tap by a card its owner reported lost (PC-024).
LOST_CARD_REASON = "card reported lost"


def _revoked_tap(uid, method):
    """A tap by a card reported lost (PC-024): logged `revoked` under the owner, not
    counted, no guardian message, sent to review, and shown on the live feed with the
    owner's name so the guard can hold the card and check the person. None when the
    card is not a lost one, or the lookup fails (the tap then goes on as unregistered)."""
    try:
        owner = db.find_revoked_card(uid)
    except Exception as e:
        print(f"lost-card lookup failed: {e}")
        return None
    if owner is None:
        return None
    livelog.stage(uid, "student", f"lost card of {owner.get('name') or owner['student_id']}")
    log = db.insert_log(uid=uid, student_id=owner["student_id"], method=method,
                        status=decision.REVOKED)
    _queue_review(log, LOST_CARD_REASON)
    _post_log(owner, log)
    return {"status": "logged", "student": _public_student(owner), "log": log}


def _notify_step(log, student) -> tuple[str, bool]:
    """The guardian step of a scan: (text, done). A message being sent leaves the step
    open; notify reports the result when the mail server or SMS provider answers."""
    if not (decision.counts_as_present(log.get("status")) and log.get("student_id") is not None):
        return "no guardian message", True
    sending, off = [], []
    for channel in notify_mod.CHANNELS:
        name = "email" if channel == "email" else "SMS"
        reason = notify_mod._off_reason(channel, student or {})
        if reason is None:
            sending.append(name)
        elif reason == notify_mod.NO_RECIPIENT:
            off.append(f"no guardian {name} on file")
        else:
            off.append(f"{name} off")
    if sending:
        return f"sending guardian {' and '.join(sending)}", False
    return f"no guardian message ({', '.join(off)})", True


def _trace_result(log, student=None):
    """The last steps of a scan for the dashboard's scan animation: the face and
    liveness scores when there are any, the verdict, and whether a guardian message
    goes out. Faces with no tap (no UID) are not a scan."""
    uid = log.get("uid")
    if not uid:
        return
    if log.get("face_score") is not None:
        livelog.stage(uid, "face", f"face match {log['face_score']:.2f}"
                      f" ({'same person' if log.get('face_match') else 'below the cutoff'})")
    if log.get("liveness_score") is not None:
        livelog.stage(uid, "liveness", f"liveness {log['liveness_score']:.2f}"
                      f" ({'live' if log.get('liveness_pass') else 'not live'})")
    status = log.get("status") or "logged"
    livelog.stage(uid, "verdict", status)
    text, done = _notify_step(log, student)
    livelog.stage(uid, "notify", text, done=done)


def _post_log(student, log):
    """notify + broadcast for a synchronously-written log (fail-open on both)."""
    try:
        notify(student, log)
    except Exception as e:
        print(f"notify failed: {e}")
    _trace_result(log, student)
    try:
        events.publish(
            jsonable_encoder({"type": "tap", "student": _public_student(student), "log": log})
        )
    except Exception as e:
        print(f"tap event publish failed: {e}")


# One-to-many face search (cardless lookup). Off for the study (PC-031): verification
# is 1:1 against the tapped card, a face with no tap is left unnamed for the guard, and
# /api/search-face answers 403.
FACE_SEARCH_ENABLED = os.environ.get("FACE_SEARCH_ENABLED", "false").lower() in (
    "1", "true", "yes", "on",
)

# The single in-process matcher (design-notes §3: one worker, shared buffers).
matcher = matcher_mod.Matcher(
    outcome_sink=_write_outcome,
    face_search=db.search_face if FACE_SEARCH_ENABLED else None,
    camera_heartbeat=True,
)

# Single shared operator token (Step 11). Unset -> /api/* is open (dev default);
# set it to lock down reads + writes. WS passes it as ?token=; the camera stream uses
# a short-lived ticket instead (see require_stream_access). CORS/hardening is Step 16.
OPERATOR_TOKEN = os.environ.get("OPERATOR_TOKEN", "")

# Debug-only, off by default — see _save_snapshot.
DEBUG_SAVE_SNAPSHOTS = os.environ.get("DEBUG_SAVE_SNAPSHOTS", "false").strip().lower() in ("true", "1", "yes")
SNAPSHOT_DIR = os.path.join(os.path.dirname(__file__), "debug_snapshots")


class TapRequest(BaseModel):
    uid: str
    method: str = "nfc"


class StudentCreate(BaseModel):
    student_id: str
    uid: str
    name: str | None = None
    guardian_email: str | None = None
    guardian_mobile: str | None = None


class StudentUpdate(BaseModel):
    uid: str | None = None
    name: str | None = None
    guardian_email: str | None = None
    guardian_mobile: str | None = None


class NewCard(BaseModel):
    uid: str


class ResolveReview(BaseModel):
    resolution: str  # 'confirmed' | 'override' | 'dismiss' | 'identified'
    student_id: str | None = None  # 'identified' only: the guard's pick from the roster


class SettingsUpdate(BaseModel):
    key: str
    value: str


def require_operator(
    authorization: str | None = Header(default=None),
    x_operator_token: str | None = Header(default=None),
):
    """Guard /api/* endpoints. Accepts `Authorization: Bearer <t>` or
    `X-Operator-Token: <t>`. When OPERATOR_TOKEN is unset, auth is disabled."""
    if not OPERATOR_TOKEN:
        return
    supplied = None
    if authorization and authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()
    elif x_operator_token:
        supplied = x_operator_token.strip()
    if supplied != OPERATOR_TOKEN:
        raise HTTPException(status_code=401, detail="invalid or missing operator token")


# Stream tickets. /stream.mjpeg is loaded by an <img> tag, which cannot send a header,
# so its credential has to ride in the URL, and URLs end up in access logs and browser
# history. The operator token therefore never goes there: an authenticated call to
# POST /api/stream-ticket trades it for a random ticket that opens the stream only,
# once, within STREAM_TICKET_TTL seconds. A ticket read back out of a log or a history
# entry has already been spent. Single worker, so a dict is enough.
STREAM_TICKET_TTL = 30.0
_STREAM_TICKET_LIMIT = 256
_stream_tickets: dict[str, float] = {}  # ticket -> expiry on time.monotonic()


def _issue_stream_ticket() -> str:
    now = time.monotonic()
    for ticket, expires in list(_stream_tickets.items()):
        if expires <= now:
            _stream_tickets.pop(ticket, None)
    while len(_stream_tickets) >= _STREAM_TICKET_LIMIT:
        _stream_tickets.pop(next(iter(_stream_tickets)))  # oldest first
    ticket = secrets.token_urlsafe(32)
    _stream_tickets[ticket] = now + STREAM_TICKET_TTL
    return ticket


def require_stream_access(
    ticket: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
    x_operator_token: str | None = Header(default=None),
):
    """Guard /stream.mjpeg. The stream is the live camera image, so it is locked
    whenever /api/* is: by an unused, unexpired ticket in `?ticket=`, or by the operator
    token in a header for a client that can send one. A ticket opens one stream and is
    spent by doing so. The token itself is never accepted from the URL."""
    if not OPERATOR_TOKEN:
        return
    if ticket is not None:
        expires = _stream_tickets.pop(ticket, None)  # single use, whatever the outcome
        if expires is None or expires <= time.monotonic():
            raise HTTPException(status_code=401, detail="unknown, used or expired stream ticket")
        return
    require_operator(authorization, x_operator_token)


@app.on_event("startup")
def on_startup():
    livelog.install()  # every printed line also goes to the dashboard's live log
    for attempt in range(1, 11):
        try:
            db.init_db()
            break
        except Exception as e:
            print(f"db init attempt {attempt}/10 failed: {e} — retrying in 3s")
            time.sleep(3)
    else:
        raise RuntimeError("could not reach Postgres after 10 attempts")
    # Guardian messages go out from a background thread (PC-021); it first takes up
    # the ones the last run left unsent.
    notify_mod.start_sender()
    if not OPERATOR_TOKEN:
        print("WARNING: OPERATOR_TOKEN unset — /api/* is unauthenticated (dev mode)")


@app.on_event("startup")
async def _capture_loop():
    # Give events.publish() (called from the sync /tap threadpool) a handle on the
    # running loop so it can hand tap events to WebSocket subscribers safely.
    events.set_loop(asyncio.get_running_loop())


@app.on_event("startup")
async def _start_perception():
    # Continuous-flow wiring (Step 30/31). Only when perception owns the camera.
    if not perception.enabled():
        return
    perception.on_face(matcher.on_face)  # in-process face events -> matcher
    perception.on_frame(_note_frame)  # camera heartbeat -> matcher
    perception.on_frame(_on_frame_event)  # annotated frames -> MJPEG stream
    if DEBUG_SAVE_SNAPSHOTS:
        os.makedirs(SNAPSHOT_DIR, exist_ok=True)
        perception.on_frame(_snapshot_frame_sink)
        print(f"[debug] DEBUG_SAVE_SNAPSHOTS on — saving to {SNAPSHOT_DIR}")

    async def _resolve_loop():
        while True:
            await asyncio.sleep(matcher.resolve_interval)
            try:
                await asyncio.to_thread(matcher.resolve)
            except Exception as e:
                print(f"matcher resolve loop error: {e}")

    asyncio.create_task(_resolve_loop())

    # Camera-owner thread. Fail-open: with no camera the backend still boots (taps then
    # log card-only unverified), and the camera is reopened every CAMERA_RETRY_SEC, so
    # one unplugged and plugged back works again without a restart.
    import threading

    threading.Thread(target=perception.run_forever, daemon=True).start()
    print("[main] perception + matcher + MJPEG stream started")


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    # Browsers auto-request /favicon.ico at the site root; we ship none, so answer
    # 204 (no content) instead of a noisy 404. The SPA sets its own tab title.
    from fastapi import Response

    return Response(status_code=204)


@app.get("/health")
def health():
    # Liveness/readiness probe for docker-compose. Reports DB reachability without
    # raising, so the endpoint answers even while Postgres is still coming up.
    try:
        with db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        db_ok = True
    except Exception as e:
        db_ok = False
        print(f"health: db unreachable: {e}")
    return {"status": "ok" if db_ok else "degraded", "db": db_ok}


@app.get("/api/setup/status")
def setup_status():
    """First-run wizard probe (Step 42). Intentionally open (no operator token) so
    the browser wizard works before a token is set. Reports what the wizard needs to
    guide a non-technical operator: DB, camera/perception, roster, token state."""
    try:
        with db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        db_ok = True
    except Exception:
        db_ok = False

    total = enrolled = 0
    if db_ok:
        try:
            roster = db.get_students()
            total = len(roster)
            enrolled = sum(1 for s in roster if s.get("enrolled"))
        except Exception:
            pass

    cam_fresh = False
    if perception.enabled() and _perception_state:
        cam_fresh = (time.time() - _perception_state["ts"]) < 3.0

    return {
        "db": db_ok,
        "token_required": bool(OPERATOR_TOKEN),
        "perception": {"enabled": perception.enabled(), "camera_fresh": cam_fresh},
        "students": {"total": total, "enrolled": enrolled},
        # "Ready to run" = DB up and at least one enrolled student.
        "ready": db_ok and enrolled > 0,
    }


@app.get("/metrics")
def metrics():
    from prometheus_client import CollectorRegistry, Counter, Gauge, generate_latest, Histogram

    reg = CollectorRegistry()
    c = Counter("nfc_taps_total", "Total taps processed", ["status"], registry=reg)
    g_taps = Gauge("nfc_taps_last_minute", "Taps in the last 60 s", registry=reg)
    g_camera = Gauge("nfc_camera_fps", "Camera preview FPS", registry=reg)

    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COALESCE(status,'unknown'), COUNT(*) FROM attendance_logs GROUP BY status")
            for status, count in cur.fetchall():
                c.labels(status=status).inc(count)

            cur.execute(
                "SELECT COUNT(*) FROM attendance_logs WHERE ts > now() - interval '60 seconds'"
            )
            g_taps.set(cur.fetchone()[0])

    from fastapi.responses import PlainTextResponse, Response

    return Response(content=generate_latest(reg), media_type="text/plain; charset=utf-8")


@app.get("/api/attendance", dependencies=[Depends(require_operator)])
def api_attendance(
    date: str | None = None,
    status: str | None = None,
    student_id: str | None = None,
    limit: int = Query(default=100, ge=1, le=1000),
):
    return {"logs": db.get_attendance(date=date, status=status, student_id=student_id, limit=limit)}


@app.get("/api/students", dependencies=[Depends(require_operator)])
def api_students():
    return {"students": db.get_students()}


@app.get("/api/attendance/summary", dependencies=[Depends(require_operator)])
def api_attendance_summary(date: str | None = None):
    return db.get_summary(date)


@app.get("/api/attendance/sessions", dependencies=[Depends(require_operator)])
def api_attendance_sessions(
    student_id: str | None = None,
    date: str | None = None,
):
    return {"sessions": db.get_sessions(student_id=student_id, date=date)}


def _csv_text(value):
    """A spreadsheet runs a cell that starts like a formula. The leading quote makes it
    plain text. Text only: a negative score is a number and stays one."""
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


@app.get("/api/attendance.csv", dependencies=[Depends(require_operator)])
def api_attendance_csv(
    date: str | None = None,
    status: str | None = None,
    student_id: str | None = None,
    limit: int = 5000,
):
    import csv
    import io

    from fastapi.responses import StreamingResponse

    rows = db.get_attendance_csv(date=date, status=status, student_id=student_id, limit=limit)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "uid", "student_id", "student_name", "ts", "method", "status",
                 "face_score", "face_match", "liveness_score", "liveness_pass"])
    for r in rows:
        w.writerow([_csv_text(r.get(c)) for c in
                     ["id", "uid", "student_id", "student_name", "ts", "method", "status",
                      "face_score", "face_match", "liveness_score", "liveness_pass"]])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=attendance.csv"},
    )


@app.get("/api/notifications/summary", dependencies=[Depends(require_operator)])
def api_notifications_summary(date_from: str | None = None, date_to: str | None = None):
    """Delivery rate and latency per channel (PC-020). Dates are YYYY-MM-DD, inclusive."""
    rows = db.get_notifications(date_from=date_from, date_to=date_to)
    return notify_report.summarize(rows, zone=notify_mod.SCHOOL_ZONE)


@app.get("/api/notifications.csv", dependencies=[Depends(require_operator)])
def api_notifications_csv(date_from: str | None = None, date_to: str | None = None):
    import csv
    import io

    rows = db.get_notifications(date_from=date_from, date_to=date_to)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(notify_report.CSV_COLUMNS)
    w.writerows(notify_report.csv_rows(rows, zone=notify_mod.SCHOOL_ZONE))
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=notifications.csv"},
    )


@app.get("/api/stats/today", dependencies=[Depends(require_operator)])
def api_stats_today():
    return db.get_stats_today()


@app.get("/api/config", dependencies=[Depends(require_operator)])
def api_config():
    # Read-only view of the active thresholds/flags the tap pipeline uses.
    return {
        "face": {
            "enabled": face.enabled(),
            "threshold": face.FACE_THRESHOLD,
            "det_size": face.FACE_DET_SIZE,
            "min_face_px": face.MIN_FACE_PX,
            "use_gpu": face.USE_GPU,
        },
        "liveness": {
            "enabled": liveness.enabled(),
            "threshold": liveness.threshold(),  # None = model argmax
        },
        "decision": {
            "enforce_2fa": decision.enforcing(),
        },
        "perception": {
            "enabled": perception.enabled(),
            "iou_thresh": perception.TRACK_IOU_THRESH,
            "max_misses": perception.TRACK_MAX_MISSES,
            "fps": perception.PERCEPTION_FPS,
        },
        "privacy": {
            "consent_required": privacy.FACE_CONSENT_REQUIRED,
            "attendance_retention_days": privacy.ATTENDANCE_RETENTION_DAYS,
            "score_retention_days": privacy.SCORE_RETENTION_DAYS,
        },
    }


def _actor(x_operator_actor: str | None = Header(default=None)) -> str:
    # Best-effort operator identity for the audit log (shared-token auth has no real
    # user; an optional X-Operator-Actor header names the person for accountability).
    return (x_operator_actor or "operator").strip()


@app.get("/api/settings", dependencies=[Depends(require_operator)])
def api_get_settings():
    from . import settings as s
    return {"settings": s.all_settings(), "tunable_keys": sorted(s.TUNABLE_KEYS)}


@app.put("/api/settings", dependencies=[Depends(require_operator)])
def api_set_settings(body: SettingsUpdate, actor: str = Depends(_actor)):
    from . import settings as s
    try:
        s.set(body.key, body.value)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    # A switch such as enforce_2fa changes what counts as present, so who changed it and
    # when is kept.
    db.insert_audit(actor, "setting", body.key, detail=body.value)
    return {"key": body.key, "value": body.value}


@app.get("/api/calibrate", dependencies=[Depends(require_operator)])
def api_calibrate(metric: str = "liveness", days: int | None = None):
    """Read-only score distribution for the Settings page's calibration panel —
    the web-UI counterpart to `python -m backend.calibrate`."""
    from . import calibrate, face, liveness

    metrics = {
        "face": ("face_score", "face_match", face.FACE_THRESHOLD, ("match", "mismatch")),
        "liveness": ("liveness_score", "liveness_pass", liveness.threshold(), ("live", "spoof")),
    }
    if metric not in metrics:
        raise HTTPException(status_code=422, detail=f"metric must be one of {sorted(metrics)}")
    score_col, verdict_col, threshold, labels = metrics[metric]
    rows = calibrate._fetch(*calibrate.query(score_col, verdict_col, days=days))
    if not rows:
        return {"metric": metric, "count": 0, "threshold": threshold}
    return {"metric": metric, **calibrate.summarize(rows, threshold, labels)}


class ConsentRequest(BaseModel):
    granted: bool


@app.get("/api/logs", dependencies=[Depends(require_operator)])
def api_logs(limit: int = 200):
    """The latest backend log lines, redacted (backend/livelog.py); new ones arrive on
    /ws/taps as {"type": "log"}."""
    return {"lines": livelog.recent(min(max(limit, 0), livelog.MAX_LINES))}


@app.get("/api/audit", dependencies=[Depends(require_operator)])
def api_audit(limit: int = Query(default=100, ge=1, le=1000)):
    return {"audit": db.get_audit(limit)}


# --- Phase 3: Review queue ---


@app.get("/api/review", dependencies=[Depends(require_operator)])
def api_review(limit: int = Query(default=100, ge=1, le=1000)):
    return {"queue": db.get_review_queue(limit)}


@app.post("/api/review/{review_id}/resolve", dependencies=[Depends(require_operator)])
def api_resolve_review(review_id: int, body: ResolveReview, actor: str = Depends(_actor)):
    if body.resolution not in ("confirmed", "override", "dismiss", "identified"):
        raise HTTPException(
            status_code=422, detail="resolution must be confirmed/override/dismiss/identified"
        )
    student_id = (body.student_id or "").strip().upper() or None
    try:
        r = db.resolve_review(review_id, resolution=body.resolution, resolved_by=actor,
                              identified_as=student_id)
    except LookupError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    # The pick is kept on the review row, where an erase reaches it; the audit row holds
    # the resolution word only.
    db.insert_audit(actor, "review_resolve", f"review#{review_id}", detail=body.resolution)
    return r


@app.post("/api/search-face", dependencies=[Depends(require_operator)])
async def api_search_face(image: UploadFile = File(...), k: int = Query(default=5, ge=1, le=25)):
    # Cardless 1:N manual lookup (Step 33): operator uploads a face image -> encode ->
    # nearest enrolled students. No image is stored. Off unless FACE_SEARCH_ENABLED.
    if not FACE_SEARCH_ENABLED:
        raise HTTPException(
            status_code=403, detail="face lookup is off for the study (FACE_SEARCH_ENABLED)"
        )
    import cv2
    import numpy as np

    data = await image.read()
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise HTTPException(status_code=400, detail="cannot decode image")
    emb = face.encode_image(img)
    if emb is None:
        raise HTTPException(status_code=422, detail=f"no usable face (need >= {face.MIN_FACE_PX}px)")
    return {"matches": db.search_face(emb, k)}


@app.get("/api/reenroll-due", dependencies=[Depends(require_operator)])
def api_reenroll_due():
    # Re-enrollment reminders (Step 33): stale-by-age or made by an older model.
    from .enroll import REENROLL_AFTER_DAYS

    cutoff = None
    if REENROLL_AFTER_DAYS > 0:
        cutoff = datetime.now(timezone.utc) - timedelta(days=REENROLL_AFTER_DAYS)
    return {
        "reenroll_after_days": REENROLL_AFTER_DAYS,
        "current_model": face.MODEL_NAME,
        "due": db.stale_enrollments(cutoff=cutoff, current_model=face.MODEL_NAME),
    }


@app.post("/api/students/{student_id}/consent", dependencies=[Depends(require_operator)])
def api_set_consent(student_id: str, body: ConsentRequest, actor: str = Depends(_actor)):
    try:
        db.set_consent(student_id, body.granted)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    db.insert_audit(actor, "consent", student_id, detail="granted" if body.granted else "revoked")
    return {"student_id": student_id, "face_consent": body.granted}


def _guardian_contacts(body):
    """The guardian email and mobile from a roster request, in their stored form
    (PC-019). A contact that cannot be right is refused with 422 before anything is
    saved; a blank one is None."""
    try:
        return (
            contacts.normalize_email(body.guardian_email),
            contacts.normalize_mobile(body.guardian_mobile),
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


def _test_contacts(actor, student, email, sms):
    """Send the test message for each contact this request saved and record the
    outcome (PC-019). The audit row holds the outcome only, never the contact."""
    if not (email or sms):
        return {}
    result = contact_test(student, email=email, sms=sms)
    try:
        db.insert_audit(
            actor, "contact_test", student["student_id"], detail="; ".join(result.values())
        )
    except Exception as e:
        print(f"contact test audit failed: {e}")
    return result


@app.post("/api/students", dependencies=[Depends(require_operator)])
def api_create_student(body: StudentCreate, actor: str = Depends(_actor)):
    guardian_email, guardian_mobile = _guardian_contacts(body)
    try:
        s = db.insert_student(
            student_id=body.student_id.strip().upper(),
            uid=body.uid.strip().upper(),
            name=body.name,
            guardian_email=guardian_email,
            guardian_mobile=guardian_mobile,
        )
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    db.insert_audit(actor, "create", s["student_id"])  # no card UID in the audit log
    tested = _test_contacts(actor, s, email=bool(guardian_email), sms=bool(guardian_mobile))
    return {**s, "contact_test": tested}


@app.patch("/api/students/{student_id}", dependencies=[Depends(require_operator)])
def api_update_student(student_id: str, body: StudentUpdate, actor: str = Depends(_actor)):
    try:
        uid = body.uid.strip().upper() if body.uid else None
    except AttributeError:
        uid = None
    guardian_email, guardian_mobile = _guardian_contacts(body)
    try:
        s = db.update_student(
            student_id=student_id,
            uid=uid,
            name=body.name,
            guardian_email=guardian_email,
            guardian_mobile=guardian_mobile,
        )
    except db.CardConflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    db.insert_audit(actor, "update", student_id)
    # Only a contact this request sent is tested, not one that was already on file.
    tested = _test_contacts(actor, s, email=bool(guardian_email), sms=bool(guardian_mobile))
    return {**s, "contact_test": tested}


# PC-024: lost cards. The audit rows name the student, never the card UID (PC-044).


class CardCapture(BaseModel):
    seconds: float = 20.0


@app.post("/api/enroll/card", dependencies=[Depends(require_operator)])
def api_enroll_card(req: CardCapture):
    """The next card read goes to the enrolling page, not to attendance."""
    until = enrollment.arm_card(req.seconds)
    return {"armed_until": until}


@app.delete("/api/enroll/card", dependencies=[Depends(require_operator)])
def api_enroll_card_cancel():
    enrollment.disarm_card()
    return {"armed_until": None}


def _audit(actor, action, detail=None):
    try:
        db.insert_audit(actor, action, None, detail)
    except Exception as e:
        print(f"audit failed: {e}")


@app.post("/api/enroll/active", dependencies=[Depends(require_operator)])
def api_enroll_active(actor: str = Depends(_actor)):
    """Register page heartbeat: someone is enrolling at the camera. Ends by itself
    ENROLLING_SEC after the last call, and after ENROLLING_MAX_SEC in any case."""
    was = enrollment.active()
    on = enrollment.keep_enrolling()
    if on and not was:
        print("[enroll] enrollment started at the camera: faces with no tap are not flagged")
        _audit(actor, "enroll_mode_on")
    elif was and not on:
        print(f"[enroll] enrollment reached {enrollment.ENROLLING_MAX_SEC / 60:.0f} min: faces "
              "with no tap are flagged again until the Register page is reopened")
        _audit(actor, "enroll_mode_off", "time limit")
    return {"active": on, "seconds": enrollment.ENROLLING_SEC,
            "max_seconds": enrollment.ENROLLING_MAX_SEC}


@app.delete("/api/enroll/active", dependencies=[Depends(require_operator)])
def api_enroll_inactive(actor: str = Depends(_actor)):
    if enrollment.active():
        print("[enroll] enrollment ended: faces with no tap are flagged again")
        _audit(actor, "enroll_mode_off")
    enrollment.stop_enrolling()
    return {"active": False}


@app.post("/api/students/{student_id}/card/lost", dependencies=[Depends(require_operator)])
def api_card_lost(student_id: str, actor: str = Depends(_actor)):
    try:
        s = db.mark_card_lost(student_id, actor)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    db.insert_audit(actor, "card_lost", student_id)
    return s


@app.post("/api/students/{student_id}/card", dependencies=[Depends(require_operator)])
def api_card_new(student_id: str, body: NewCard, actor: str = Depends(_actor)):
    uid = body.uid.strip().upper()
    if not uid:
        raise HTTPException(status_code=422, detail="card UID is empty")
    try:
        s = db.link_card(student_id, uid, actor)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    db.insert_audit(actor, "card_new", student_id,
                    detail="old card reported lost" if s["revoked_old"] else None)
    return s


@app.post("/api/students/{student_id}/card/found", dependencies=[Depends(require_operator)])
def api_card_found(student_id: str, actor: str = Depends(_actor)):
    try:
        s = db.mark_card_found(student_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    db.insert_audit(actor, "card_found", student_id)
    return s


@app.post("/api/students/{student_id}/enroll", dependencies=[Depends(require_operator)])
async def api_enroll_student(student_id: str, images: list[UploadFile] = File(...),
                             actor: str = Depends(_actor)):
    import cv2
    import numpy as np

    from .enroll import embeddings_from_frames, enroll_student

    student = db.get_student(student_id)
    if not student:
        raise HTTPException(status_code=404, detail=f"no such student {student_id}")

    frames = []
    feedback = []
    for img in images:
        data = await img.read()
        frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            feedback.append({"file": img.filename, "status": "rejected", "reason": "cannot decode"})
            continue
        frames.append(frame)
        feedback.append({"file": img.filename, "status": "accepted", "reason": None})

    embs = embeddings_from_frames(frames)
    if not embs:
        raise HTTPException(status_code=422, detail="no usable face in any uploaded frame")

    try:
        result = enroll_student(student_id, embs, actor=actor)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return {"student_id": student_id, "frames": feedback, "used": result["used"], "duplicate": result.get("duplicate")}


@app.delete("/api/students/{student_id}", dependencies=[Depends(require_operator)])
def api_delete_student(student_id: str, actor: str = Depends(_actor)):
    # Right-to-erasure (Step 20, PC-044): the roster row with its face template, the
    # logs, and the student ID and card UID wherever else they were written. The audit
    # entry that records the erase holds counts only, so it names nobody; it is written
    # in the same transaction as the erase.
    counts = privacy.erase_student(student_id, actor)
    if not (counts["students"] or counts["logs"] or counts["audit_rows"]):
        raise HTTPException(status_code=404, detail=f"no such student {student_id}")
    return {"erased": student_id, **counts}


@app.post("/api/stream-ticket", dependencies=[Depends(require_operator)])
def api_stream_ticket():
    """Trade the operator token (sent in a header) for a single-use stream ticket."""
    return {"ticket": _issue_stream_ticket(), "expires_in": int(STREAM_TICKET_TTL)}


@app.websocket("/ws/taps")
async def ws_taps(websocket: WebSocket):
    # Auth via query param (?token=) — matches OPERATOR_TOKEN when it is set.
    if OPERATOR_TOKEN and websocket.query_params.get("token") != OPERATOR_TOKEN:
        await websocket.close(code=1008)  # policy violation
        return
    await websocket.accept()
    q = await events.subscribe()
    try:
        while True:
            event = await q.get()
            await websocket.send_json(event)
    except WebSocketDisconnect:
        pass
    finally:
        events.unsubscribe(q)


@app.get("/stream.mjpeg", dependencies=[Depends(require_stream_access)])
async def stream_mjpeg():
    """Live camera feed as MJPEG stream. perception.on_frame broadcasts annotated
    JPEG frames to every connected client; this endpoint yields one client's frames
    as multipart/x-mixed-replace."""
    global _mjpeg_loop
    _mjpeg_loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue(maxsize=2)
    _mjpeg_subscribers.add(q)

    async def generate():
        try:
            while True:
                frame_bytes = await q.get()
                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n\r\n"
                    + frame_bytes
                    + b"\r\n"
                )
        except asyncio.CancelledError:
            pass
        finally:
            _mjpeg_subscribers.discard(q)

    return StreamingResponse(generate(), media_type="multipart/x-mixed-replace; boundary=frame")


@app.get("/api/cameras", dependencies=[Depends(require_operator)])
def camera_list():
    """Cameras the OS reports, plus which one the backend resolves to. Read-only:
    nothing is opened here — perception is the single camera owner, and probing a
    device would take it away mid-shift. Changing camera needs a backend restart."""
    return {
        "cameras": cameras.list_cameras(),
        "configured": cameras.configured_index(),
        "auto_select": cameras.auto_enabled(),
        "prefer_external": cameras.prefer_external(),
        "in_use": face.camera_index(),
    }


@app.get("/api/serial/ports", dependencies=[Depends(require_operator)])
def serial_ports():
    """Serial ports currently connected, best reader candidate first, plus how the
    reader would resolve one. Lets the UI show what is plugged in instead of making
    an operator guess a device path. Read-only: nothing is opened here — the reader
    owns the port, and opening it from the API would steal it mid-shift."""
    return {
        "ports": ports.list_ports_detailed(),
        "configured": ports.configured_port(),
        "auto_detect": ports.auto_enabled(),
        "would_open": ports.pick_port(),
    }


@app.get("/api/perception/state", dependencies=[Depends(require_operator)])
def perception_state():
    """Live camera-quality gate for the register guided flow. Derived from
    perception's own per-frame detections (no extra camera open, no image stored).
    Returns `ready` + a human `reason` so the frontend can gate the capture button."""
    if not perception.enabled():
        return {"enabled": False, "ready": False,
                "reason": "Perception off — live camera gate unavailable"}
    st = _perception_state
    if not st:
        return {"enabled": True, "ready": False, "reason": "Waiting for camera…"}
    age = round(time.time() - st["ts"], 2)
    base = {
        "enabled": True,
        "n_faces": st["n_faces"],
        "face_px": st["face_px"],
        "brightness": st["brightness"],
        "min_face_px": face.MIN_FACE_PX,
        "age": age,
    }
    n, b = st["n_faces"], st["brightness"]
    if age > 2.0:
        return {**base, "ready": False, "reason": "Camera feed stale"}
    if n == 0:
        return {**base, "ready": False, "reason": "No face detected — step in front of the camera"}
    if n > 1:
        return {**base, "ready": False, "reason": f"{n} people in frame — only one at a time"}
    if st["face_px"] < face.MIN_FACE_PX:
        return {**base, "ready": False, "reason": "Move closer to the camera"}
    if b is not None and b < _REG_BRIGHT_LOW:
        return {**base, "ready": False, "reason": "Not enough light on your face"}
    if b is not None and b > _REG_BRIGHT_HIGH:
        return {**base, "ready": False, "reason": "Too bright / backlit — reduce the light"}
    if st["center_off"] is not None and st["center_off"] > _REG_CENTER_MAX:
        return {**base, "ready": False, "reason": "Center yourself in the frame"}
    return {**base, "ready": True, "reason": "Ready — looking good"}


@app.post("/tap")
def tap(req: TapRequest):
    uid = req.uid.strip().upper()
    # A lost card is never taken for enrollment: it cannot be linked anyway, and its
    # tap must still be logged `revoked` and reviewed (PC-024).
    if enrollment.armed() and db.find_revoked_card(uid) is None and enrollment.take_card():
        # Register or Roster is waiting for a card: hand it over, log no attendance.
        known = db.find_student_by_uid(uid)
        print(f"[enroll] card {uid} read for enrollment"
              + (f" (already on {known['student_id']})" if known else "")
              + ": not logged as attendance")
        try:  # audited without the UID (PC-044)
            db.insert_audit("reader", "card_capture", known["student_id"] if known else None,
                            "card read for enrollment, not logged as attendance")
        except Exception as e:
            print(f"audit failed: {e}")
        events.publish({"type": "card_capture", "uid": uid,
                        "student_id": known["student_id"] if known else None})
        return {"status": "captured", "uid": uid}
    livelog.stage(uid, "card", "card read")
    student = db.find_student_by_uid(uid)
    if student is not None:
        livelog.stage(uid, "student", f"{student.get('name') or student['student_id']}"
                      f" ({student['student_id']})")
    if student is None:
        lost = _revoked_tap(uid, req.method)
        if lost is not None:
            return lost
    student_id = student["student_id"] if student else None
    student_out = _public_student(student)

    # The family said no to face checks: the card alone counts, and nothing waits for
    # or asks the camera about this student.
    if privacy.declined(student):
        # One held card is one tap, and one guardian message.
        if matcher.is_repeat(uid):
            return {"status": "debounced", "uid": uid, "student": student_out}
        log = db.insert_log(
            uid=uid, student_id=student_id, method=req.method, status=decision.ACCEPTED
        )
        matcher.note_tap(uid)  # after the save, so a failed one can be retried
        _post_log(student, log)
        return {"status": "logged", "student": student_out, "log": log}

    # Continuous flow (Step 31): perception owns the camera, so /tap enqueues the tap
    # and acks immediately; the matcher writes the verdict when the association window
    # closes. Unknown card / un-enrolled student are resolved synchronously (no face
    # to wait for).
    if perception.enabled():
        if student is None:
            livelog.stage(uid, "student", "not on the roster")
            log = db.insert_log(uid=uid, student_id=None, method=req.method, status=decision.UNREGISTERED)
            _post_log(student, log)
            return {"status": "logged", "student": None, "log": log}
        ref = student.get("face_embedding")
        # No reference, or consent not granted (Step 20) -> card-only log. Not counted
        # and reviewed (PC-027): the face was never checked.
        if ref is None or not privacy.consent_ok(student):
            log = db.insert_log(uid=uid, student_id=student_id, method=req.method, status=decision.UNVERIFIED)
            _queue_review(log, "no face reference" if ref is None else "no face consent")
            _post_log(student, log)
            return {"status": "logged", "student": student_out, "log": log}
        tap_id = matcher.add_tap(uid, student_id, ref, student=student)
        if tap_id:
            livelog.stage(uid, "window", f"looking for the face ({matcher.window:g} s window)")
        else:
            livelog.stage(uid, "verdict", "same card again within the cooldown: ignored",
                          done=True)
        return {"status": "queued" if tap_id else "debounced", "uid": uid, "student": student_out}

    # One webcam capture, reused for face match (1:1) and liveness. Fail-open: any
    # failure leaves the scores None and attendance is still logged; notify surfaces
    # the flags.
    face_score = face_match = None
    liveness_score = liveness_pass = None
    # Consent gate (Step 20): skip face/liveness when the student hasn't consented and
    # the policy is on; the tap still logs NFC-only (unverified).
    if student is not None and privacy.consent_ok(student) and (face.enabled() or liveness.enabled()):
        probe = face.capture_probe()  # Probe(frame, bbox, embedding) or None
        if probe is not None:
            if face.enabled() and student.get("face_embedding") is not None:
                face_score = face.cosine(probe.embedding, student["face_embedding"])
                face_match = face_score >= face.FACE_THRESHOLD
            if liveness.enabled():
                liveness_score, liveness_pass = liveness.assess(probe.frame, probe.bbox)

    # Collapse the factors into one attendance verdict (Step 9). ENFORCE_2FA off ->
    # a failed factor is 'flagged' but still logged as present; on -> 'rejected'.
    # As in the matcher, a liveness fail can reject only once a cutoff is set. Without
    # one, a matched face still counts, but is flagged and reviewed.
    counted_liveness = liveness_pass
    if liveness_pass is False and not liveness.calibrated():
        counted_liveness = None
    # On, but no verdict to go by (no answer, or a fail with no cutoff set).
    unsure = face_match is True and liveness.enabled() and counted_liveness is None
    status = decision.decide(student, face_match, counted_liveness, liveness_unsure=unsure)

    log = db.insert_log(
        uid=uid,
        student_id=student_id,
        method=req.method,
        face_score=face_score,
        face_match=face_match,
        liveness_score=liveness_score,
        liveness_pass=liveness_pass,
        status=status,
    )
    failed = []
    if face_match is False:
        failed.append("face below match threshold")
    if counted_liveness is False:
        failed.append("liveness fail")
    if unsure:
        failed.append(
            liveness.NOT_RUN_REASON if liveness_pass is None else liveness.UNCALIBRATED_REASON
        )
    if status == decision.UNVERIFIED:
        failed.append("face not checked")
    _queue_review(log, "; ".join(failed) or None)
    _post_log(student, log)
    return {"student": student_out, "log": log}


# --- SPA serving (Step 12). Mount the built frontend at /app *only if it exists*,
# so the backend still boots before the frontend is built. Client-side routes
# (e.g. /app/kiosk) fall back to index.html. ---
_DIST = os.path.join(os.path.dirname(os.path.dirname(__file__)), "frontend", "dist")
_DIST_REAL = os.path.realpath(_DIST)
if os.path.isdir(_DIST):
    app.mount("/app/assets", StaticFiles(directory=os.path.join(_DIST, "assets")), name="assets")

    @app.get("/app")
    @app.get("/app/{path:path}")
    def spa(path: str = ""):
        if path:
            # Resolve against the dist root and refuse anything that escapes it
            # (path traversal via ../). On a miss, fall through to index.html.
            candidate = os.path.realpath(os.path.join(_DIST_REAL, path))
            if (
                (candidate == _DIST_REAL or candidate.startswith(_DIST_REAL + os.sep))
                and os.path.isfile(candidate)
            ):
                return FileResponse(candidate)  # favicon, etc.
        return FileResponse(os.path.join(_DIST_REAL, "index.html"))  # SPA fallback
else:
    print(f"SPA not mounted: {_DIST} missing (run `make web-build`)")
