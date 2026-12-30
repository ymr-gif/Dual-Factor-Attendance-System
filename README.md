# S.A.F.E. Dual-Factor Attendance System

[![CI](https://github.com/ymr-gif/Dual-Factor-Attendance-System/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/ymr-gif/Dual-Factor-Attendance-System/actions/workflows/tests.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

**A school entrance that checks the card, the face and whether the person is really there.**

![A card tap, then a face match with a liveness check, then one logged verdict](docs/assets/live-authentication.svg)

An NFC card alone proves only that someone has the card. It can be lent to a friend or cloned.
S.A.F.E. treats the tap as a claim of identity, then uses a camera to check that the student's own
face is there, and scores whether it is a live face or a photo or screen. The student does nothing
extra: no blinking, no turning, no second device.

This is a working research prototype, built end to end: Arduino firmware, a FastAPI backend,
computer vision models, Postgres and a React operator console.

| | |
|---|---|
| **AI and vision** | InsightFace `buffalo_l` face recognition, MiniFASNet passive liveness, ONNX Runtime, OpenCV |
| **Backend** | Python, FastAPI, WebSockets, Postgres 16 with pgvector |
| **Frontend** | React, TypeScript, Vite |
| **Hardware** | Arduino Uno, RC522 NFC reader, USB webcam, Acer Nitro 5 laptop |
| **Delivery** | Docker Compose, systemd and launchd services, GitHub Actions |

**Jump to:** [My role](#my-role) ·
[Live authentication](#live-authentication) ·
[Passive AI](#passive-ai-integration) · [Operator console](#operator-console) ·
[Architecture](#architecture) · [Status and limits](#status-and-limits) · [Run it](#run-it)

## Live authentication

The camera pipeline runs all the time, so a face is usually recognized before the card is tapped.
For each tap, the matcher collects the faces seen within 4 seconds of it. It then pairs taps and
faces as a group (Hungarian assignment), so two students arriving together are not matched in the
order they happened to appear.

| What happened at the entrance | Verdict | Counts as present |
|---|---|---|
| Card and face belong to the same student | `accepted` | Yes |
| The face does not match the card | `mismatch` | No, goes to review |
| The face matches, but liveness scores below the cutoff | `spoof` | No, goes to review |
| The face matches, the liveness check fails, and no cutoff is set | `flagged` | Yes, and goes to review |
| The face matches, but the liveness check could not run | `flagged` | Yes, and goes to review |
| No saved face to compare with | `unverified` | No, goes to review |
| Family declined face checks | `accepted`, by the card alone | Yes |
| Card tapped, no face shown | `no_face` | No, goes to review |
| Face seen, no card tapped | `tailgating` | No, goes to review |
| Camera was down during the tap | `unverified` | No, goes to review |
| Card was reported lost | `revoked` | No, goes to review |
| Card is not on the roster | `unregistered` | No student to count |

The `spoof` verdict needs a liveness cutoff to be set; see the next section. An operator can
override a reviewed tap, and changes made in the console are written to an audit log.

The backend can also run without the continuous pipeline, checking a few frames per tap. That
mode adds the status `rejected`, explained in
[`backend/decision.py`](backend/decision.py).

## My role

We were a research group of four.

- **Me:** I wired the RC522 card reader to the Arduino and the laptop, wrote the Arduino code that
  reads a card's number so it can be matched to a student, and led security, tuning and testing.
- **Claude, an AI coding tool:** wrote most of the application code, including the interface, the
  database and the face matching. I double-checked what it built. The face and liveness models are
  pretrained; we did not train them.
- **Teammates:** the 3D-printed laptop shell and the look of the setup, marketing, presenting,
  finding pilot testers, and talking with staff, teachers, parents and students. One teammate also
  wrote code here: camera and reader detection, matching and setup fixes.

**Hardest problem:** tuning the live-person check so real students pass while photos and phone
screens do not. Before the pilot, most of 102 logged scores sat between 0.9 and 1.0, with a second
group below 0.1, so I set the cutoff at 0.35. Those scores were unlabeled, so this is not a
calibration and there is no measured catch rate yet. A face with no card tap is logged as
`tailgating` and goes to review.

## Passive AI integration

A photo of an enrolled student can pass a face match, because it *is* their face. Passive liveness
is the check aimed at that gap. It is called passive because it works from an ordinary camera
frame and asks nothing of the person.

![One frame becomes two crops, two models and one averaged score, compared with an adjustable cutoff](docs/assets/passive-liveness.svg)

**How the score is made**

1. **Detection.** InsightFace finds each face, and a tracker follows it from frame to frame.
2. **Two views.** The face is cropped at 2.7 and 4.0 times its box. The wider crop lets the model
   see the surroundings, where the edge of a phone or a sheet of paper would show.
3. **Two models.** Each crop goes to its own MiniFASNet network, a small anti-spoofing model that
   runs on a CPU.
4. **One number.** The two outputs are averaged into a live score from 0 (spoof) to 1 (live).

Recognition and liveness are the expensive steps, so they run once per tracked face and again only
if the track was interrupted. Detection runs on every frame.

**How it is tuned**

The score is separate from the decision, so the strictness can change without touching code:

- **Set the cutoff** on the Settings page or with `LIVENESS_THRESHOLD`. A higher cutoff is
  stricter with photos and also more likely to turn away a real student. A saved change takes
  effect within seconds.
- **Look before choosing.** The Calibration panel shows how the logged scores are spread, and
  `python -m backend.calibrate` prints the same data in a terminal.
- **Start safely.** With no cutoff set, which is the default, scores are recorded but never block
  anyone. A failed check still counts, and goes to review.

![The Settings page: a histogram of liveness scores above the cutoff control](docs/assets/screenshot-tuning.png)

*Demo data. These scores are made up to show the screen and are not test results.*

**What is not proven yet.** The cutoff is tunable, not calibrated. This repository makes no claim
about how many spoof attempts it catches; that needs labeled trials with real faces, printed
photos and screens on the actual camera.

## Operator console

The dashboard shows the camera with tracked faces, each step of the current scan, the day's
history and the live backend log.

![The dashboard: camera view, scan steps, today's counts, history and live feed](docs/assets/screenshot-dashboard.png)

*Demo data. The people are invented and the camera view is a drawing.*

Other pages cover enrollment with guided capture, the review queue, the roster and lost cards,
daily summaries, check-in and check-out sessions, a kiosk screen and the audit log.

## Architecture

```mermaid
flowchart LR
  card([NFC card]) --> uno[RC522 + Arduino Uno]
  uno -- USB serial --> reader[Serial reader]
  reader -- POST /tap --> api[FastAPI backend]
  cam([Webcam]) --> per[Perception loop<br/>detect, track, recognize, liveness]
  api --> match[Tap-to-face matcher]
  per --> match
  match --> db[(Postgres + pgvector)]
  match -- WebSocket --> ui[React console]
  match --> mail[Guardian message queue]
```

Some decisions behind it:

- **Failures are named, not hidden.** A dead camera is not the same as a student who showed no
  face, so the matcher counts the frames that arrived during each tap before choosing a verdict.
- **Taps survive an outage.** If the backend is down, the serial reader saves taps to disk and
  sends them again later.
- **Messages do not slow the entrance.** Guardian email goes out in the background with a 60-second
  deadline. The queue survives a restart, and a message already claimed is not sent again.
- **Faces are stored as numbers.** The database holds a 512-number embedding, not a photo. One
  debug switch, off by default, saves snapshots for testing.
- **Privacy controls are in the code.** There is a consent gate, retention limits and an erase
  function that also cleans the logs.

The suite in [`tests/`](tests) has about 500 tests. It runs without a database, camera or model
files, and GitHub Actions runs it with the frontend build on every push to `main`.

### Where things are

```text
arduino/    Card reader firmware
backend/    API, perception loop, matcher, face match, liveness, notifications
frontend/   React operator console
tests/      Test suite
deploy/     Installer, services, backup and restore
docs/       Design notes, runbooks and privacy
```

Good places to start reading: [`matcher.py`](backend/matcher.py),
[`liveness.py`](backend/liveness.py), [`perception.py`](backend/perception.py) and
[`decision.py`](backend/decision.py).

## Status and limits

A research prototype, not a finished product. It was built for a senior high school research study;
the [proposal defense slides](https://github.com/ymr-gif/dual-factor-attendance-defense) are in a
separate repository.

**Checked on real hardware**

- The full path from card tap to logged verdict.
- A pilot at our school on 19 November 2026, with guardian messages by email. 30 people answered
  the pilot questionnaire.
- Face match with one enrolled student: 0.86 for the right person, 0.018 for someone else, against
  a cutoff of 0.5 ([record](docs/face-verification.md#verification-record)). That shows it works;
  it is not an accuracy study.
- Guardian email, sent through a real provider and received in three test inboxes.

**Not done or not proven**

- Liveness is not calibrated against labeled spoof attempts.
- If liveness cannot run at all, for example because a model file is missing, a matching face
  still counts. It is flagged for review.
- `/tap`, which the card reader calls, has no authentication. Anyone who can reach the backend can
  send a card number, and a card's number can be copied. The face check is the second factor, and
  families who declined face checks do not have it.
- Speed on a GPU, and the design target of 3 to 5 students per second, have not been measured.
- SMS is built but switched off, and has only been tested against a mock.
- Face embeddings are not encrypted at rest.
- The operator console uses one shared token, with no per-person roles. With no token set, it is
  open to anyone who can reach it.
- Real use with children's biometric data would need a data protection impact assessment, guardian
  consent and an accuracy study first.
- The `buffalo_l` face model is licensed for non-commercial research only ([`NOTICE`](NOTICE)).

## Run it

<details>
<summary><b>Install and development setup</b></summary>

Needs Debian, Ubuntu or macOS with git, Docker, Node.js and Python 3.10 to 3.12.

```bash
git clone https://github.com/ymr-gif/Dual-Factor-Attendance-System.git
cd Dual-Factor-Attendance-System
make setup                           # virtualenv, dependencies, liveness models, .env
docker compose up -d db              # Postgres on localhost:5433
make dev                             # backend on :8001
make web-install && make web-dev     # console at http://localhost:5173/app/
```

`make appliance` installs it as auto-start services instead. `make` alone lists every command.
See [`deploy/README.md`](deploy/README.md) and [`docs/operations.md`](docs/operations.md).

Run the tests:

```bash
.venv/bin/pip install -r requirements-dev.txt
make test
```

</details>

<details>
<summary><b>Try a tap without hardware</b></summary>

`/tap` is what the card reader calls, so `curl` can stand in for a card.

```bash
curl -X POST localhost:8001/api/students -H 'Content-Type: application/json' \
  -d '{"student_id":"S001","uid":"CCF98E02","name":"Test Student"}'
curl -X POST localhost:8001/tap -H 'Content-Type: application/json' -d '{"uid":"CCF98E02"}'
curl 'localhost:8001/api/attendance?limit=5'
```

With no camera and no enrolled face, the tap is logged as `unverified`.

</details>

<details>
<summary><b>Wiring and main settings</b></summary>

| RC522 | Arduino Uno |
|---|---|
| SDA | 10 |
| SCK | 13 |
| MOSI | 11 |
| MISO | 12 |
| RST | 9 |
| GND | GND |
| 3.3V | 3.3V |

[`.env.example`](.env.example) lists every setting. The main ones:

| Variable | Default | Effect |
|---|---|---|
| `PERCEPTION_ENABLED` | `false` in code, `true` in `.env.example` | Continuous camera pipeline and matcher, instead of a few frames per tap |
| `FACE_THRESHOLD` | `0.5` | How similar a face must be to match |
| `LIVENESS_ENABLED` | `true` | Run the liveness models |
| `LIVENESS_THRESHOLD` | unset | Liveness cutoff. Unset, a failed check still counts but goes to review |
| `ENFORCE_2FA` | `false` | Reject a failed factor instead of flagging it. Used only with the pipeline off |
| `FACE_CONSENT_REQUIRED` | `false` | No enrollment or face check without recorded consent |
| `NOTIFY_EMAIL_ENABLED` | `false` | Email guardians. Needs the `SMTP_*` settings |
| `OPERATOR_TOKEN` | empty | Protects the console, its API and the camera stream |
| `USE_GPU` | `false` | Run the models on CUDA, falling back to CPU |

</details>

More detail is in the [documentation index](docs/README.md).

## License

Apache-2.0, see [`LICENSE`](LICENSE). Model credits and the InsightFace non-commercial note are in
[`NOTICE`](NOTICE).
