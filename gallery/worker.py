"""The processing worker: a private Cloud Run service that Cloud Tasks
calls once per photo job (see processing.CloudTasksRunner).

Deliberately tiny and separate from the website: it holds the rembg
model (needs ~2GB and one job at a time), while the web service stays
small and quick to start. Cloud Run's IAM check (--no-allow-unauthenticated)
is what keeps it private — only the task queue's service account can call
it.

    gunicorn "gallery.worker:create_worker_app()"
"""

import os
import re

from dotenv import load_dotenv
from flask import Flask, request
from google.cloud import firestore

from . import PROJECT_ROOT
from .processing import UploadProcessor
from .storage import make_store

ID_RE = re.compile(r"^[0-9a-f]{32}$")


def create_worker_app() -> Flask:
    load_dotenv(PROJECT_ROOT / ".env")

    app = Flask(__name__)
    app.config.update(
        GCS_BUCKET=os.environ.get("GCS_BUCKET", ""),
        GCP_PROJECT=os.environ.get("GCP_PROJECT", ""),
        PHOTOS_DIR=os.environ.get("PHOTOS_DIR", PROJECT_ROOT / "done_output"),
        UPLOADS_DIR=os.environ.get("UPLOADS_DIR", PROJECT_ROOT / "uploads"),
    )
    db = firestore.Client(project=app.config["GCP_PROJECT"] or None)
    processor = UploadProcessor(db, db.collection("uploads"), make_store(app.config))

    @app.post("/tasks/process")
    def process_task():
        data = request.get_json(silent=True) or {}
        upload_id = str(data.get("upload_id") or "")
        if not ID_RE.fullmatch(upload_id):
            # Any non-2xx makes Cloud Tasks retry — a malformed task never
            # gets better, so acknowledge it and move on.
            app.logger.warning("ignoring task with bad upload_id %r", upload_id)
            return "", 204
        processor.run(upload_id)
        return "", 204

    return app
