"""Tap ↔ face correlation (Step 31, Flow track).

A tap identifies a student (NFC) and carries their enrolled reference embedding.
The perception service (Step 30) publishes recognized-face embeddings. This matcher
correlates the two within `ASSOC_WINDOW_SEC`, under strict card-required rules, and
emits one outcome (an attendance status) per resolved tap or unclaimed face:

  tap + matching face ≥ threshold        -> accepted (present, verified)
  tap + face below threshold             -> mismatch  (review)
  tap + no face in window                -> no_face   (review)
  tap + no face, camera delivered no frame -> unverified (card-only, not counted, review)
  matched face, liveness not-live        -> spoof     (review)
  recognized face, no tap claims it      -> tailgating (unnamed; the guard identifies
                                            it, PC-031; 1:N lookup only when injected)

Design (design-notes §2/§3): single backend worker, in-process buffers, one shared
host clock for tap + face timestamps. Assignment is optimal (Hungarian) so a burst
of taps and faces is matched globally, not greedily. Buffers are bounded (drop
oldest faces) so backpressure never grows memory unbounded.

Decoupled from I/O for testing: `outcome_sink` (writes the log / notify / broadcast),
`face_search` (cardless 1:N) and `clock` are all injected. `resolve(now)` is pure
w.r.t. the clock so tests drive time explicitly.

`camera_heartbeat` keeps the no_face verdict honest. no_face means "the camera was
watching and nobody showed their face", and it does not count as present. With the
heartbeat on, perception reports every frame through note_frame() and each tap counts
the frames that fell inside its own association window. A tap that saw none was never
watched, so it cannot be called no_face: it is logged `unverified` (card-only) and
sent to the review queue, the camera-dead rule in docs/design-notes.md. The camera is
judged over the tap's own window, never by its state at the moment of resolving, so
unplugging it after the fact changes nothing.
"""

import os
from collections import OrderedDict, deque

import numpy as np
from scipy.optimize import linear_sum_assignment

from . import decision, enrollment, face, liveness


def _env_f(name: str, default: float) -> float:
    return float(os.environ.get(name, str(default)))


ASSOC_WINDOW_SEC = _env_f("ASSOC_WINDOW_SEC", 4.0)
TAP_COOLDOWN_SEC = _env_f("TAP_COOLDOWN_SEC", 2.0)
# Reuse the same cosine cutoff the 1:1 flow uses; overridable for the matcher.
MATCH_THRESHOLD = _env_f("MATCH_THRESHOLD", face.FACE_THRESHOLD)
# Similarity a cardless tailgater lookup must clear to be *named* (else "unknown").
TAILGATE_NAME_THRESHOLD = _env_f("TAILGATE_NAME_THRESHOLD", face.FACE_THRESHOLD)
RESOLVE_INTERVAL_SEC = _env_f("RESOLVE_INTERVAL_SEC", 0.5)
MAX_FACE_BUFFER = int(os.environ.get("MAX_FACE_BUFFER", "256"))
MAX_TAILGATED_TRACKS = int(os.environ.get("MAX_TAILGATED_TRACKS", "512"))
# Seconds a settled face is remembered after it was last seen (PC-046). A face with no
# tap that matches one of them is the same person still at the reader, even when the
# tracker lost them and gave a new track id (frames stalling on a slow machine), so it
# is not flagged again. 0 turns the memory off.
DWELL_GAP_SEC = _env_f("DWELL_GAP_SEC", 60.0)
# Similarity a face needs to a remembered one to count as the same person. Stricter
# than the 1:1 match threshold, since a wrong merge hides a person with no tap.
DWELL_THRESHOLD = _env_f("DWELL_THRESHOLD", max(MATCH_THRESHOLD, 0.6))

# Review reason for a tap the camera gave no frame for: the student was let in on the
# card alone and the face could not be checked (PC-033). Logged `unverified`, not counted.
CAMERA_DOWN_REASON = "student scans and enters, camera down -- cannot verify face"

SAVE_RETRY_SEC = 5.0  # wait between tries to save a verdict the database refused


class OutcomeNotSaved(Exception):
    """Raised by outcome_sink when nothing was written, so it is safe to try again."""


_BIG = 10.0  # cost sentinel for time-invalid tap/face pairs


def _cosine(a, b) -> float:
    """Cosine similarity for the dwell memory; kept apart from face.cosine, which the
    tap-to-face verdict uses."""
    a = np.asarray(a, dtype=np.float32)
    b = np.asarray(b, dtype=np.float32)
    if a.shape != b.shape:
        return 0.0  # embeddings from different models cannot be the same person
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(np.dot(a, b) / denom) if denom else 0.0


class PendingTap:
    __slots__ = ("id", "uid", "student_id", "student", "embedding", "ts", "frames")

    def __init__(self, tid, uid, student_id, student, embedding, ts, frames=0):
        self.id = tid
        self.uid = uid
        self.student_id = student_id
        self.student = student
        self.embedding = np.asarray(embedding, dtype=np.float32)
        self.ts = ts
        self.frames = frames  # camera frames seen inside this tap's window


class PendingFace:
    __slots__ = ("track_id", "embedding", "live_score", "is_live", "bbox", "ts", "consumed", "emitted")

    def __init__(self, track_id, embedding, live_score, is_live, bbox, ts):
        self.track_id = track_id
        self.embedding = np.asarray(embedding, dtype=np.float32)
        self.live_score = live_score
        self.is_live = is_live
        self.bbox = bbox
        self.ts = ts
        self.consumed = False
        self.emitted = False


class Matcher:
    def __init__(
        self,
        window=ASSOC_WINDOW_SEC,
        cooldown=TAP_COOLDOWN_SEC,
        threshold=MATCH_THRESHOLD,
        tailgate_threshold=TAILGATE_NAME_THRESHOLD,
        outcome_sink=None,
        face_search=None,
        clock=None,
        max_face_buffer=MAX_FACE_BUFFER,
        max_tailgated_tracks=MAX_TAILGATED_TRACKS,
        camera_heartbeat=False,
        dwell_gap=DWELL_GAP_SEC,
        dwell_threshold=DWELL_THRESHOLD,
    ):
        import time as _time

        self.window = window
        self.cooldown = cooldown
        self.threshold = threshold
        self.tailgate_threshold = tailgate_threshold
        self.resolve_interval = RESOLVE_INTERVAL_SEC
        self.outcome_sink = outcome_sink
        self.face_search = face_search
        # True when the caller feeds note_frame() for every camera frame. False (tests,
        # offline runs) means nobody reports frames, so a missing frame proves nothing.
        self.camera_heartbeat = camera_heartbeat
        self.clock = clock or _time.time
        self.max_face_buffer = max_face_buffer
        self.max_tailgated_tracks = max_tailgated_tracks
        # Tracks whose presence already has a verdict: a tap claimed one of the
        # track's faces, or the track was reported as tailgating once. A later
        # PendingFace for such a track is the same continuous dwell
        # (perception.py's FACE_REFRESH_SEC re-emits it every few seconds), not a
        # new cardless person, so it produces no tailgating outcome. It stays
        # claimable by a later tap. Bounded/drop-oldest so a long-running kiosk
        # process never grows this unbounded.
        self._settled_tracks: OrderedDict = OrderedDict()
        # The same presences remembered by face, not track id (PC-046): [embedding,
        # last_seen] per person, most recently seen last, bounded like the tracks and
        # dropped DWELL_GAP_SEC after last seen. The embedding is the first face seen
        # and is never replaced, so a chain of look-alikes cannot drift it to someone
        # else. Held in memory only.
        self.dwell_gap = dwell_gap
        self.dwell_threshold = dwell_threshold
        self._dwells: list = []
        # Students just accepted, by their enrolled face: [reference embedding,
        # last_seen]. A face with no tap that the 1:1 check would accept as one of them
        # (>= the match threshold) within DWELL_GAP_SEC is that student still in view,
        # not a tailgater (18 Nov: a student who tapped and stayed made a row a minute,
        # the live faces too far from the first one seen for DWELL_THRESHOLD).
        self._accepted: list = []
        self._taps: list[PendingTap] = []
        self._faces: list[PendingFace] = []
        self._last_tap: dict[str, float] = {}
        self._last_frame_ts: float | None = None
        self._next_id = 1
        # Verdicts not saved yet, oldest first. Held in memory: a restart drops them.
        self._unsaved: deque = deque()
        self._retry_at = 0.0

    # --- ingest ---

    def add_tap(self, uid, student_id, embedding, student=None, ts=None):
        """Buffer a tap. Returns its id, or None if debounced (held/duplicate card
        within TAP_COOLDOWN_SEC)."""
        now = self.clock() if ts is None else ts
        last = self._last_tap.get(uid)
        if last is not None and now - last < self.cooldown:
            return None
        # The window reaches back as well as forward (face-then-tap), so a frame that
        # arrived just before the tap already shows the camera was watching it.
        last = self._last_frame_ts
        watched = last is not None and 0 <= now - last <= self.window
        # Construct before recording the debounce timestamp: if this raises, the
        # tap never entered the buffer, and the caller (the /tap 500) should see
        # the same failure on retry rather than a misleading 'debounced' success.
        t = PendingTap(self._next_id, uid, student_id, student, embedding, now, frames=int(watched))
        self._next_id += 1
        self._last_tap[uid] = now
        self._taps.append(t)
        return t.id

    def is_repeat(self, uid, ts=None):
        """True for a held or double-read card. For taps that are never queued."""
        now = self.clock() if ts is None else ts
        last = self._last_tap.get(uid)
        return last is not None and now - last < self.cooldown

    def note_tap(self, uid, ts=None):
        """Start the cooldown for a tap that was saved without being queued."""
        self._last_tap[uid] = self.clock() if ts is None else ts

    def note_frame(self, ts=None):
        """The camera delivered a frame (register via perception.on_frame). Credits it
        to every pending tap whose association window it falls in."""
        now = self.clock() if ts is None else ts
        self._last_frame_ts = now
        for t in self._taps:
            if abs(now - t.ts) <= self.window:
                t.frames += 1

    def on_face(self, ev):
        """Sink for perception face events (register via perception.on_face)."""
        f = PendingFace(
            track_id=ev.get("track_id"),
            embedding=ev["embedding"],
            live_score=ev.get("live_score"),
            is_live=ev.get("is_live"),
            bbox=ev.get("bbox"),
            ts=ev.get("ts") if ev.get("ts") is not None else self.clock(),
        )
        self._faces.append(f)
        if len(self._faces) > self.max_face_buffer:
            # Bounded buffer: drop oldest un-emitted faces (design-notes backpressure).
            self._faces = self._faces[-self.max_face_buffer :]

    # --- resolve ---

    def resolve(self, now=None):
        """Resolve every tap whose window has closed and every unclaimed ripe face.
        Emits each outcome through outcome_sink and returns the list of outcomes."""
        if now is None:
            now = self.clock()
        outcomes = []

        ripe_taps = [t for t in self._taps if now - t.ts >= self.window]
        if ripe_taps:
            faces = [f for f in self._faces if not f.consumed]
            assignment = self._assign(ripe_taps, faces)
            for i, t in enumerate(ripe_taps):
                j = assignment.get(i)
                seen = sum(1 for f in faces if abs(f.ts - t.ts) <= self.window)
                print(f"[matcher] tap uid={t.uid}: window closed, {seen} face event(s) in it, "
                      f"{t.frames} camera frame(s)"
                      + ("" if j is None else f", paired with track {faces[j].track_id}"))
                if j is None:
                    # No time-valid face left for this tap (none, or all taken).
                    if self.camera_heartbeat and t.frames == 0:
                        outcomes.append(self._unwatched(t))
                    else:
                        outcomes.append(self._no_face(t))
                    continue
                # An assigned face is time-valid; it is accounted for by this tap's
                # verdict (accepted / spoof / mismatch), so consume it either way —
                # only genuinely unassigned faces go on to be tailgating.
                f = faces[j]
                f.consumed = True
                self._settle(f)
                sim = face.cosine(t.embedding, f.embedding)
                if sim < self.threshold:
                    outcomes.append(self._mismatch(t, f, sim))
                elif f.is_live is False and liveness.calibrated():
                    # Only a *calibrated* liveness verdict may reject a genuine card+face
                    # match as spoof. Uncalibrated (LIVENESS_THRESHOLD unset) -> advisory:
                    # accept the match, still log the score for later calibration.
                    outcomes.append(self._spoof(t, f, sim))
                else:
                    outcomes.append(self._present(t, f, sim))
                    if self.dwell_gap > 0 and t.embedding is not None:
                        self._accepted.append([t.embedding, f.ts])
                        while len(self._accepted) > max(self.max_tailgated_tracks, 0):
                            self._accepted.pop(0)
            self._taps = [t for t in self._taps if now - t.ts < self.window]

        # Tailgating: a ripe face with no consumed match and no pending tap that could
        # still claim it (a pending tap within the window defers the verdict).
        for f in self._faces:
            if f.consumed or f.emitted:
                continue
            if now - f.ts >= self.window and not any(
                abs(t.ts - f.ts) <= self.window for t in self._taps
            ):
                f.emitted = True
                if f.track_id is not None and f.track_id in self._settled_tracks:
                    # This track's presence already has its verdict (a tap claimed
                    # it, or it was flagged once); this is a later refresh of the
                    # same continuous dwell, not a new tailgater. Still evicted
                    # normally (f.emitted above), just no repeat outcome.
                    self._settled_tracks.move_to_end(f.track_id)
                    self._remember(f)
                    continue
                if self._dwell_index(f) is not None:
                    # A new track for a face already settled within DWELL_GAP_SEC: the
                    # tracker lost the person, they did not leave (PC-046).
                    self._settle(f)
                    continue
                if self._accepted_index(f) is not None:
                    # A student accepted moments ago, still in view on a new track.
                    print(f"[matcher] face with no tap, track {f.track_id}: matches a "
                          f"student accepted in the last {self.dwell_gap:.0f} s, not flagged")
                    self._settle(f)
                    continue
                if enrollment.active():
                    # The operator is enrolling at this camera (Register page open).
                    print(f"[matcher] face with no tap, track {f.track_id}: enrollment "
                          "in progress, not flagged")
                    self._settle(f)
                    continue
                near = self._dwell_nearest(f)
                if near is not None:
                    # Logged so DWELL_THRESHOLD can be tuned on the real camera.
                    print(f"[matcher] face with no tap, track {f.track_id}: nearest remembered "
                          f"face {near[0]:.3f} seen {near[1]:.0f} s ago "
                          f"(same person at >= {self.dwell_threshold:.2f})")
                self._settle(f)
                outcomes.append(self._tailgating(f))

        if self.dwell_gap > 0:
            self._dwells = [d for d in self._dwells if now - d[1] <= self.dwell_gap]
            self._accepted = [a for a in self._accepted if now - a[1] <= self.dwell_gap]

        # Evict resolved / stale faces; keep live (within-window, unclaimed) ones.
        self._faces = [
            f
            for f in self._faces
            if not f.consumed and not f.emitted and now - f.ts < self.window + 1.0
        ]

        self._retry_unsaved(now)
        for o in outcomes:
            if not self._emit(o):
                self._unsaved.append(o)
                self._retry_at = now + SAVE_RETRY_SEC
        return outcomes

    def _retry_unsaved(self, now):
        """Try the unsaved verdicts again. A failure goes to the back of the line and
        ends this round, so one that can never be saved does not block the rest."""
        while self._unsaved and now >= self._retry_at:
            o = self._unsaved.popleft()
            if not self._emit(o):
                self._unsaved.append(o)
                self._retry_at = now + SAVE_RETRY_SEC

    def _settle(self, f):
        """Remember that this face's presence has had its verdict: by track id, and by
        the face itself for DWELL_GAP_SEC (PC-046)."""
        self._remember(f)
        track_id = f.track_id
        if track_id is None:
            return
        self._settled_tracks[track_id] = None
        self._settled_tracks.move_to_end(track_id)
        # max(..., 0): a zero or negative setting remembers nothing; it must not raise.
        while len(self._settled_tracks) > max(self.max_tailgated_tracks, 0):
            self._settled_tracks.popitem(last=False)

    def _dwell_index(self, f):
        """Index of the remembered presence this face belongs to, or None."""
        best_i, best = None, self.dwell_threshold
        for i, (emb, seen) in enumerate(self._dwells):
            if abs(f.ts - seen) > self.dwell_gap:
                continue
            sim = _cosine(emb, f.embedding)
            if sim >= best:
                best_i, best = i, sim
        return best_i

    def _accepted_index(self, f):
        """Index of the just-accepted student this face would pass the 1:1 check as,
        refreshing when they were last seen; or None."""
        for i, a in enumerate(self._accepted):
            if abs(f.ts - a[1]) <= self.dwell_gap and _cosine(a[0], f.embedding) >= self.threshold:
                a[1] = max(a[1], f.ts)
                return i
        return None

    def _dwell_nearest(self, f):
        """(similarity, seconds since seen) of the closest remembered face, or None."""
        best = None
        for emb, seen in self._dwells:
            sim = _cosine(emb, f.embedding)
            if best is None or sim > best[0]:
                best = (sim, f.ts - seen)
        return best

    def _remember(self, f):
        """Record or refresh this face's presence in the dwell memory (PC-046)."""
        if self.dwell_gap <= 0:
            return
        i = self._dwell_index(f)
        if i is None:
            self._dwells.append([f.embedding, f.ts])
        else:
            emb, seen = self._dwells.pop(i)
            self._dwells.append([emb, max(seen, f.ts)])
        while len(self._dwells) > max(self.max_tailgated_tracks, 0):
            self._dwells.pop(0)

    def _assign(self, taps, faces):
        """Optimal (Hungarian) tap->face assignment. Only time-valid pairs (within
        the window) are eligible; returns {tap_idx: face_idx}."""
        if not faces:
            return {}
        cost = np.full((len(taps), len(faces)), _BIG, dtype=np.float64)
        for i, t in enumerate(taps):
            for j, f in enumerate(faces):
                if abs(f.ts - t.ts) <= self.window:
                    cost[i, j] = 1.0 - face.cosine(t.embedding, f.embedding)
        rows, cols = linear_sum_assignment(cost)
        return {int(i): int(j) for i, j in zip(rows, cols) if cost[i, j] < _BIG}

    # --- outcome builders ---

    def _base(self, uid, student_id, student, status, method="nfc"):
        return {
            "status": status,
            "uid": uid,
            "student_id": student_id,
            "student": student,
            "method": method,
            "face_score": None,
            "face_match": None,
            "liveness_score": None,
            "liveness_pass": None,
            "track_id": None,
            "reason": None,
            "camera_down": False,
        }

    def _present(self, t, f, sim):
        # The live-person check gave no answer, or said "not live" with no cutoff set to
        # judge by (a calibrated fail is a spoof, never here): the tap still counts, but
        # it is flagged so it goes to review.
        reason = "verified"
        if liveness.enabled() and f.is_live is None:
            reason = liveness.NOT_RUN_REASON
        elif f.is_live is False:
            reason = liveness.UNCALIBRATED_REASON
        status = decision.ACCEPTED if reason == "verified" else decision.FLAGGED
        o = self._base(t.uid, t.student_id, t.student, status, method="nfc+face")
        o.update(
            face_score=sim, face_match=True, liveness_score=f.live_score,
            liveness_pass=f.is_live, track_id=f.track_id,
            reason=reason,
        )
        return o

    def _spoof(self, t, f, sim):
        o = self._base(t.uid, t.student_id, t.student, decision.SPOOF, method="nfc+face")
        o.update(
            face_score=sim, face_match=True, liveness_score=f.live_score,
            liveness_pass=f.is_live, track_id=f.track_id, reason="liveness fail on matched face",
        )
        return o

    def _mismatch(self, t, f, sim):
        o = self._base(t.uid, t.student_id, t.student, decision.MISMATCH, method="nfc+face")
        o.update(
            face_score=sim, face_match=False, liveness_score=f.live_score,
            liveness_pass=f.is_live, track_id=f.track_id,
            reason="face in window below match threshold",
        )
        return o

    def _no_face(self, t):
        o = self._base(t.uid, t.student_id, t.student, decision.NO_FACE)
        o.update(reason="no face in association window")
        return o

    def _unwatched(self, t):
        o = self._base(t.uid, t.student_id, t.student, decision.UNVERIFIED)
        o.update(reason=CAMERA_DOWN_REASON, camera_down=True)
        return o

    def _tailgating(self, f):
        ident, sim = None, None
        if self.face_search is not None:
            try:
                res = self.face_search(f.embedding, 1)
                if res:
                    r = res[0]
                    sim = r.get("similarity")
                    if sim is not None and sim >= self.tailgate_threshold:
                        ident = r
            except Exception as e:
                print(f"[matcher] tailgater lookup failed: {e}")
        o = self._base(
            "", (ident or {}).get("student_id"), ident, decision.TAILGATING, method="face"
        )
        if self.face_search is None:
            # PC-031: no search of the enrolled faces; the system names nobody and the
            # guard picks the student from the roster, or dismisses, on the Review page.
            reason = "face with no tap"
        else:
            reason = f"tailgating; nearest={ident['student_id'] if ident else 'unknown'}"
        o.update(
            face_score=sim, liveness_score=f.live_score, liveness_pass=f.is_live,
            track_id=f.track_id, reason=reason,
        )
        return o

    def _emit(self, outcome):
        """Hand one verdict to the sink. False: it was not saved, try it again."""
        if self.outcome_sink is None:
            return True
        try:
            self.outcome_sink(outcome)
        except OutcomeNotSaved as e:
            print(f"[matcher] verdict for uid={outcome['uid']} not saved, will retry: {e}")
            return False
        except Exception as e:  # an outcome-writer error must not stall the matcher
            print(f"[matcher] outcome sink error: {e}")
        return True
