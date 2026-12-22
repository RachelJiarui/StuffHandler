"""Background processing for uploaded photos.

UploadProcessor.run(upload_id) does one job: reads the `uploads` doc, runs
the pipeline on the stored photo, and writes the result back. What calls
it depends on where the app runs:

- Production (TASKS_QUEUE set): CloudTasksRunner turns each job into a
  Cloud Tasks task, which calls the private worker service
  (gallery/worker.py). Cloud Run only gives a container CPU while it's
  answering a request, so work can't happen in background threads there.
- Local dev: ThreadRunner, a queue plus a few daemon threads in-process.

Job state lives in Firestore either way, so status polling works from any
web instance. A job whose runner dies mid-flight (OOM, restart, retries
exhausted) would otherwise sit at "processing" forever; expire_stale()
marks those failed once they're clearly dead.

Heavy resources are created once, on first use: the rembg session (slow
import + model load) and the OpenAI client.
"""

import json
import os
import queue
import threading
from datetime import datetime, timedelta, timezone
from io import BytesIO

from google.cloud import firestore
from PIL import Image

STALE_AFTER = timedelta(minutes=45)
STALE_ERROR = "Timed out — redo to retry."
# Cloud Tasks gives a job this long per attempt (max 2 attempts, see
# DEPLOY.md) — comfortably inside STALE_AFTER.
TASK_DEADLINE_SECONDS = 900


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def expire_stale(client, uploads, docs: list[dict]) -> None:
    """Mark long-"processing" jobs failed, in place in `docs` (each needs
    its "_id"). Checked in a transaction against the same run token, so a
    job that finishes at the last moment isn't clobbered."""
    cutoff = (datetime.now(timezone.utc) - STALE_AFTER).isoformat()
    for d in docs:
        if d.get("status") != "processing" or d.get("updated_at", "") >= cutoff:
            continue
        doc_ref = uploads.document(d["_id"])
        token = d.get("run_token")

        @firestore.transactional
        def _txn(transaction, doc_ref=doc_ref, token=token) -> bool:
            snap = doc_ref.get(transaction=transaction)
            if not snap.exists:
                return False
            cur = snap.to_dict()
            if cur.get("status") != "processing" or cur.get("run_token") != token:
                return False
            transaction.set(
                doc_ref,
                {
                    "status": "failed",
                    "error": STALE_ERROR,
                    "updated_at": now_iso(),
                    "prev": firestore.DELETE_FIELD,
                    "run_token": firestore.DELETE_FIELD,
                },
                merge=True,
            )
            return True

        if _txn(client.transaction()):
            d.update(status="failed", error=STALE_ERROR)


class UploadProcessor:
    def __init__(self, client, uploads, store):
        self.client = client
        self.uploads = uploads
        self.store = store
        self._rembg_lock = threading.Lock()
        self._rembg_session = None
        self._openai_lock = threading.Lock()
        self._openai_client = None

    # -- lazy heavy resources ----------------------------------------------

    def _rembg(self):
        with self._rembg_lock:
            if self._rembg_session is None:
                from rembg import new_session
                self._rembg_session = new_session("isnet-general-use")
            return self._rembg_session

    def _openai(self):
        with self._openai_lock:
            if self._openai_client is None:
                api_key = os.getenv("OPENAI_API_KEY")
                if not api_key:
                    raise RuntimeError(
                        "OPENAI_API_KEY is not set — add it to .env to use AI clean-up"
                    )
                from openai import OpenAI
                self._openai_client = OpenAI(api_key=api_key)
            return self._openai_client

    # -- one job ---------------------------------------------------------------

    def run(self, upload_id: str) -> None:
        """Pipeline failures are recorded on the doc, not raised; anything
        that does raise (e.g. Firestore unreachable) is worth a retry."""
        snap = self.uploads.document(upload_id).get()
        if not snap.exists:
            return  # deleted while queued
        doc = snap.to_dict()
        if doc.get("status") != "processing":
            return  # stopped while queued
        # The run token ties this job to the doc state that enqueued it: if
        # the run is stopped (or superseded) while we work, the token no
        # longer matches and the result is discarded instead of clobbering
        # the reverted doc / previous processed file.
        token = doc.get("run_token")
        try:
            png = self._process(doc, upload_id)
        except Exception as e:
            self._finish(upload_id, token, error=str(e) or type(e).__name__)
            return
        final = f"uploads/processed/{upload_id}.png"
        tmp = f"uploads/processed/{upload_id}.{token}.tmp"
        self.store.write(tmp, png)
        if self._finish(upload_id, token, error=None):
            self.store.move(tmp, final)
        else:
            self.store.delete(tmp)

    def _finish(self, upload_id: str, token, error: str | None) -> bool:
        """Complete the run — but only if it wasn't stopped/superseded
        meanwhile (checked and written atomically in one transaction).
        Returns whether this run still owned the doc."""
        doc_ref = self.uploads.document(upload_id)

        @firestore.transactional
        def _txn(transaction) -> bool:
            snap = doc_ref.get(transaction=transaction)
            if not snap.exists:
                return False
            doc = snap.to_dict()
            if doc.get("status") != "processing" or doc.get("run_token") != token:
                return False
            update = {
                "status": "failed" if error else "done",
                "error": error,
                "updated_at": now_iso(),
                "prev": firestore.DELETE_FIELD,
                "run_token": firestore.DELETE_FIELD,
            }
            if not error:
                update["has_processed"] = True
            transaction.set(doc_ref, update, merge=True)
            return True

        return _txn(self.client.transaction())

    def _process(self, doc: dict, upload_id: str) -> bytes:
        if doc["source"] == "processed":
            src = f"uploads/processed/{upload_id}.png"
        else:
            src = f"uploads/originals/{doc['original_file']}"
        img = Image.open(BytesIO(self.store.read(src)))

        if doc["enhance"]:
            from pipeline.enhance import DEFAULT_PROMPT, enhance_image
            prompt = DEFAULT_PROMPT
            message = (doc.get("message") or "").strip()
            if message:
                prompt += " Additional guidance from the owner: " + message
            img = enhance_image(self._openai(), img, prompt)

        if doc["remove_bg"]:
            from pipeline.remove_bg import remove_background
            img = remove_background(img, self._rembg())

        buf = BytesIO()
        img.save(buf, "PNG")
        return buf.getvalue()


class ThreadRunner:
    """Local dev: run jobs in a few daemon threads in this process."""

    def __init__(self, processor: UploadProcessor, workers: int = 3):
        # Each concurrent job can hold its own onnxruntime session in
        # memory at once — keep this low on a memory-constrained machine.
        self.processor = processor
        self.workers = max(1, workers)
        self._queue: queue.Queue = queue.Queue()
        self._start_lock = threading.Lock()
        self._started = False

    def enqueue(self, upload_id: str) -> None:
        with self._start_lock:
            if not self._started:
                for _ in range(self.workers):
                    threading.Thread(target=self._worker, daemon=True).start()
                self._started = True
        self._queue.put(upload_id)

    def _worker(self) -> None:
        while True:
            upload_id = self._queue.get()
            try:
                self.processor.run(upload_id)
            except Exception:  # never let a bad photo kill the worker
                pass


class CloudTasksRunner:
    """Production: one Cloud Tasks task per job, delivered to the worker
    service with an OIDC token for `service_account` (the worker only
    accepts authenticated calls)."""

    def __init__(self, queue_path: str, worker_url: str, service_account: str):
        from google.cloud import tasks_v2

        self._tasks_v2 = tasks_v2
        self.client = tasks_v2.CloudTasksClient()
        self.queue_path = queue_path
        self.worker_url = worker_url.rstrip("/")
        self.service_account = service_account

    def enqueue(self, upload_id: str) -> None:
        from google.protobuf import duration_pb2

        tasks_v2 = self._tasks_v2
        task = tasks_v2.Task(
            http_request=tasks_v2.HttpRequest(
                http_method=tasks_v2.HttpMethod.POST,
                url=self.worker_url + "/tasks/process",
                headers={"Content-Type": "application/json"},
                body=json.dumps({"upload_id": upload_id}).encode(),
                oidc_token=tasks_v2.OidcToken(
                    service_account_email=self.service_account,
                    audience=self.worker_url,
                ),
            ),
            dispatch_deadline=duration_pb2.Duration(seconds=TASK_DEADLINE_SECONDS),
        )
        self.client.create_task(parent=self.queue_path, task=task)


def make_runner(config, processor: UploadProcessor):
    if config.get("TASKS_QUEUE"):
        return CloudTasksRunner(
            config["TASKS_QUEUE"], config["WORKER_URL"], config["TASKS_SA_EMAIL"]
        )
    return ThreadRunner(processor, workers=config.get("UPLOAD_WORKERS", 3))
