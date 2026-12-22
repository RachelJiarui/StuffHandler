# stuff-handler

Clothes photo pipeline (`done_input/` → `done_output/`) plus a gallery
website (Flask) for browsing/tagging the results — and an in-browser
upload flow (`/upload`) that runs the same pipeline, so new photos can be
added from a phone. The site is an installable PWA (Add to Home Screen).

## Setup (one-time)

```bash
cd /Users/Rachel/Development/RANDOM/stuff-handler
python3 -m venv .venv                          # already exists, skip if present
.venv/bin/pip install -r requirements.txt      # processing pipeline deps
.venv/bin/pip install -r requirements-web.txt  # gallery website deps
cp .env.example .env                           # then fill in OPENAI_API_KEY, GCP_PROJECT
gcloud auth application-default login          # lets the gallery website reach Firestore
```

`.env` holds `OPENAI_API_KEY` (pipeline enhance step) and optional gallery
overrides (`PHOTOS_DIR`, `GCP_PROJECT`, `PORT`).

## Processing pipeline

Turns raw photos in `input/` into background-removed PNGs in `output/`.

```bash
.venv/bin/python3 process.py input output                  # full: OpenAI enhance + bg removal
.venv/bin/python3 process.py input output --skip-enhance   # lite: bg removal only
```

Run `.venv/bin/python3 process.py --help` for brightness/contrast/model flags.

## Gallery website

A Flask app (`gallery/` package) that browses `done_output/` (default) in a
grid and lets you edit each photo's Name/Category/Brand/etc. (saved to
Firestore). Layout:

```
wsgi.py                  entry point (dev server + gunicorn target)
gallery/
  __init__.py            app factory (create_app), config, Firestore client
  routes.py              HTTP routes (index/search, edit, photo serving)
  uploads.py             upload/staging routes (/upload, redo, label)
  processing.py          background job runner for the upload pipeline
  db.py                  Firestore-facing data shaping
  search.py              query parsing, filtering, relevance scoring
  notes.py               notes-markup → HTML filter
  templates/             Jinja2 templates (base, index, edit, upload, label…)
  static/                CSS + JS, PWA manifest/service worker/icons
```

Data lives in Firestore (GCP project `stuff-handler-app`, collections
`items`, `uploads` and `wants`), authenticated via Application Default
Credentials — `gcloud auth application-default login` locally, or the
Cloud Run service account when deployed (see `DEPLOY.md`). No local
database to start. Photos live in local folders by default, or in the
production Cloud Storage bucket if you set `GCS_BUCKET` (see below).

⚠️ Local dev and production share the same Firestore database.

**Run (development)** — debug mode with auto-reload:

```bash
.venv/bin/python3 wsgi.py                      # http://localhost:8000/
PORT=8080 .venv/bin/python3 wsgi.py            # different port
```

**Run (production-style)** — gunicorn, as you would on a server:

```bash
.venv/bin/gunicorn -w 2 -b 127.0.0.1:8000 wsgi:app
```

Configuration is via environment variables / `.env` (no CLI flags):

| Variable | Default | Meaning |
|---|---|---|
| `PHOTOS_DIR` | `done_output/` | folder of images to display |
| `UPLOADS_DIR` | `uploads/` | staging area for the upload flow (originals + processed) |
| `GCP_PROJECT` | ADC's default project | GCP project holding the Firestore database |
| `PORT` | `8000` | dev server port (`wsgi.py` only; gunicorn uses `-b`) |
| `UPLOAD_WORKERS` | `3` | concurrent processing threads, local dev only (see note below) |
| `GCS_BUCKET` | unset (local folders) | keep photos in this Cloud Storage bucket instead — `stuff-handler-app-media` is production's |
| `TASKS_QUEUE` / `WORKER_URL` / `TASKS_SA_EMAIL` | unset (threads) | send processing jobs to the Cloud Run worker via Cloud Tasks (production only) |
| `SITE_PASSWORD` / `SECRET_KEY` | unset (no gate) | shared-password login — see below |
| `COOKIE_SECURE` | `true` | set `false` to test the login flow over plain HTTP |

### Uploading from the browser (`/upload`)

The "＋ Add items" link on the grid opens the upload page:

1. Pick photos (multiple; HEIC from iPhones is converted automatically,
   EXIF rotation applied). Choose the steps: **Remove background**,
   **Clean up with AI** (optionally with a "helpful message" appended to
   the gpt-image prompt), both, or neither.
2. Submit — the page uploads the photos in the background (one request
   per photo) and resets right away, so you can pick the next batch
   while they go up. Each photo is then processed in the background; the
   queue shows a spinner per photo, then ✓ Ready to label (or ⚠ Failed
   with the error; hit Redo to retry). While a photo is processing it's
   untouchable (no select/redo/delete) — its one action is **Stop**, which
   cancels the run and reverts the photo to its pre-run state (a first
   upload becomes failed, a redo goes back to its previous result). The
   underlying API call can't be aborted mid-flight; its result is simply
   discarded, so a stopped AI clean-up still costs the OpenAI call.
3. Select one or more photos → **Redo** to re-run with different options
   (edit the helpful message, start from the original or from the current
   processed result).
4. **Label →** opens the item form; Name is the only required field.
   Saving moves the processed PNG into the photo library and creates the
   Firestore item — from then on it's on the grid and searchable.

Staged files live under `uploads/originals/` and `uploads/processed/`
(local folders, gitignored, or the same paths in the bucket). Originals
are kept after labeling. Job state is in the `uploads` Firestore
collection; a job still "processing" after 45 minutes (its runner died)
is marked failed so you can redo it.

Where processing runs: in production, each job is a Cloud Tasks task
handled by a separate worker service (see `DEPLOY.md`). In local dev it
runs in background threads inside the web process; `UPLOAD_WORKERS`
controls how many photos process at once (default 3), and each holds its
own rembg/onnxruntime session in memory, so drop it to `1` on a
memory-constrained machine.

### Access control

By default the site has no login — fine on localhost or a trusted LAN.
Setting `SITE_PASSWORD` (plus a `SECRET_KEY` to sign the cookie) turns on
a simple shared-password gate: one password for everyone you give it to,
entered once per browser via `/login`, then remembered for a year via a
signed cookie. It's not per-user auth and there's no rate-limiting beyond
what a constant-time comparison buys you — appropriate for low-stakes data
shared with a small trusted group, not for anything sensitive. `/logout`
forces re-entry on that device. See `.env.example` for the exact variables.

**Stop:** `Ctrl+C`, or if backgrounded: `pkill -f "wsgi.py"` / `pkill -f gunicorn`.

## Deploying

Production runs on Google Cloud Run (a web service and a processing
worker, built from the `Dockerfile`), with photos in Cloud Storage and
jobs dispatched by Cloud Tasks — see `DEPLOY.md` for the setup, how to
deploy a change, and costs.

⚠️ By default there is no authentication — anyone who can reach the site
can view and edit everything, and trigger OpenAI-billed uploads. Either
keep it on localhost/a private network, or turn on `SITE_PASSWORD` (see
above) before exposing it publicly.

## Data

- Production photos live in the `stuff-handler-app-media` bucket
  (`photos/` is the closet library). Locally, `done_output/` is the
  library and `done_input/` the raw pipeline input — the committed
  `done_output/` is an older snapshot, not production's library. To add
  photos processed locally with `process.py` to the live site, copy them
  into the bucket (see `DEPLOY.md`).
- Name/Category tags live in Firestore (GCP project `stuff-handler-app`),
  collection `items`, one document per filename (document ID = filename).
  Inspect with:

```bash
.venv/bin/python3 -c "
from google.cloud import firestore
fs = firestore.Client(project='stuff-handler-app')
for doc in fs.collection('items').stream():
    print(doc.id, doc.to_dict())
"
```

## Ports / services in use

| What | Address | Notes |
|---|---|---|
| Gallery website (local dev) | `localhost:8000` (default) | stop with Ctrl+C / `pkill -f gunicorn` |
| Deployed site | `https://stuff-handler-web-621888320606.us-central1.run.app` | see `DEPLOY.md` |
| Firestore | GCP project `stuff-handler-app` | no local service to run |
