"""Upload & staging flow: add photos, run them through the processing
pipeline in the background, then label the results into the closet.

Staged files live in the store under uploads/originals/ and
uploads/processed/ (see storage.py); a photo only moves into photos/ — and
appears on the main grid, searchable — once it's been labeled with a name.
Originals are kept after labeling.

Each upload request carries one photo (upload.js sends them one at a
time): Cloud Run caps a request body at 32MB, and per-photo requests let
the page take the next batch while earlier ones are still uploading.
"""

import re
import uuid
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

from flask import (
    Blueprint,
    abort,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter
from PIL import Image, ImageOps

from . import db
from .processing import expire_stale, now_iso
from .routes import parse_item_fields

try:
    # iPhone photos default to HEIC; registering the opener makes
    # PIL.Image.open handle them like any other format.
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    pass

bp = Blueprint("uploads", __name__, url_prefix="/upload")

ID_RE = re.compile(r"^[0-9a-f]{32}$")
MAX_MESSAGE_LEN = 500


def coll():
    return current_app.extensions["gallery_uploads"]


def firestore_client():
    return current_app.extensions["gallery_firestore"]


def processor():
    return current_app.extensions["gallery_processor"]


def store():
    return current_app.extensions["gallery_store"]


def original_key(doc: dict) -> str:
    return f"uploads/originals/{doc['original_file']}"


def processed_key(upload_id: str) -> str:
    return f"uploads/processed/{upload_id}.png"


def _to_dict(snap) -> dict:
    d = snap.to_dict()
    d["_id"] = snap.id
    return d


def doc_or_404(upload_id: str) -> dict:
    if not ID_RE.fullmatch(upload_id):
        abort(400)
    snap = coll().document(upload_id).get()
    if not snap.exists:
        abort(404)
    return _to_dict(snap)


def normalize_image(file_storage) -> tuple[bytes, str]:
    """Turn an upload into a browser- and pipeline-friendly file: EXIF
    orientation applied, HEIC converted. Returns (bytes, extension)."""
    img = Image.open(file_storage.stream)
    img = ImageOps.exif_transpose(img)
    buf = BytesIO()
    if "A" in img.getbands():
        img.save(buf, "PNG")
        return buf.getvalue(), "png"
    img.convert("RGB").save(buf, "JPEG", quality=92)
    return buf.getvalue(), "jpg"


def save_original(file_storage) -> tuple[str, str]:
    """Store a normalized upload. Returns (id, stored filename)."""
    data, ext = normalize_image(file_storage)
    upload_id = uuid.uuid4().hex
    name = f"{upload_id}.{ext}"
    store().write(f"uploads/originals/{name}", data)
    return upload_id, name


def run_summary(doc: dict) -> str:
    steps = []
    if doc["enhance"]:
        steps.append("AI clean-up")
    if doc["remove_bg"]:
        steps.append("background removal")
    text = " + ".join(steps) or "no processing (kept as-is)"
    if doc["source"] == "processed":
        text += " · rerun from processed result"
    if doc.get("message"):
        text += f" · note: “{doc['message']}”"
    return text


def staged_docs() -> list[dict]:
    # Only the non-finalized docs: finalized ones pile up forever, and this
    # runs on every queue poll. Sorted in Python — an `in` filter plus
    # order_by on another field would need a composite index.
    query = coll().where(filter=FieldFilter("status", "in", ["processing", "done", "failed"]))
    docs = [_to_dict(snap) for snap in query.stream()]
    # want_id-tagged docs are want-photo reprocessing jobs (see wants.py) —
    # they belong to a want's own page, not the closet Add Items queue.
    docs = [d for d in docs if not d.get("want_id")]
    expire_stale(firestore_client(), coll(), docs)
    docs.sort(key=lambda d: d.get("created_at", ""), reverse=True)
    for d in docs:
        d["id"] = d["_id"]
        d["has_processed"] = bool(d.get("has_processed"))
        d["run_summary"] = run_summary(d)
    return docs


def queue_payload() -> dict:
    docs = staged_docs()
    return {
        "queue_html": render_template("_queue.html", uploads=docs),
        "processing": sum(1 for d in docs if d["status"] == "processing"),
    }


def safe_stem(filename: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(filename).stem).strip("._-")
    return stem or "item"


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@bp.get("")
def page():
    return render_template("upload.html")


@bp.get("/queue")
def queue():
    docs = staged_docs()
    return render_template(
        "queue.html",
        uploads=docs,
        processing=sum(1 for d in docs if d["status"] == "processing"),
    )


@bp.post("")
def upload():
    # Normally one photo per request (upload.js), but a no-JS form post
    # still sends the whole batch at once.
    files = [f for f in request.files.getlist("photos") if f and f.filename]
    if not files:
        return jsonify({"error": "No photos selected."}), 400

    enhance = request.form.get("enhance") == "on"
    remove_bg = request.form.get("remove_bg") == "on"
    message = request.form.get("message", "").strip()[:MAX_MESSAGE_LEN] if enhance else ""

    created, errors = [], []
    for f in files:
        try:
            upload_id, disk_name = save_original(f)
        except Exception as e:
            errors.append({"filename": f.filename, "error": f"couldn't read image ({e})"})
            continue
        coll().document(upload_id).set({
            "original_filename": f.filename,
            "original_file": disk_name,
            "status": "processing",
            "error": None,
            "enhance": enhance,
            "remove_bg": remove_bg,
            "message": message,
            "source": "original",
            "run_token": uuid.uuid4().hex,
            "created_at": now_iso(),
            "updated_at": now_iso(),
        })
        processor().enqueue(upload_id)
        created.append(upload_id)

    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify({"created": created, "errors": errors})
    return redirect(url_for("uploads.queue"), code=303)


@bp.get("/status")
def status():
    return jsonify(queue_payload())


@bp.get("/photo/<upload_id>")
def photo(upload_id: str):
    doc = doc_or_404(upload_id)
    if request.args.get("v") == "processed":
        key = processed_key(upload_id)
    else:
        key = original_key(doc)
    # Pages version these URLs with ?t=<updated_at>, which changes whenever
    # the processed file does — so the redirect itself is cacheable then.
    response = store().response(key, cache_seconds=3600 if request.args.get("t") else 0)
    if response is None:
        abort(404)
    return response


@bp.post("/redo")
def redo():
    data = request.get_json(silent=True) or {}
    ids = data.get("ids") or []
    source = "processed" if data.get("source") == "processed" else "original"
    enhance = bool(data.get("enhance"))
    remove_bg = bool(data.get("remove_bg"))
    message = str(data.get("message") or "").strip()[:MAX_MESSAGE_LEN] if enhance else ""

    errors = []
    for upload_id in ids:
        upload_id = str(upload_id)
        if not ID_RE.fullmatch(upload_id):
            continue
        snap = coll().document(upload_id).get()
        if not snap.exists:
            continue
        doc = snap.to_dict()
        if doc.get("status") in ("finalized", "processing"):
            continue
        if source == "processed" and not doc.get("has_processed"):
            errors.append({"id": upload_id, "error": "no processed version to redo from"})
            continue
        coll().document(upload_id).set(
            {
                "status": "processing",
                "error": None,
                "enhance": enhance,
                "remove_bg": remove_bg,
                "message": message,
                "source": source,
                "run_token": uuid.uuid4().hex,
                # Snapshot of the pre-run state so Stop can revert to it.
                "prev": {
                    "status": doc.get("status"),
                    "error": doc.get("error"),
                    "enhance": doc.get("enhance"),
                    "remove_bg": doc.get("remove_bg"),
                    "message": doc.get("message", ""),
                    "source": doc.get("source", "original"),
                },
                "updated_at": now_iso(),
            },
            merge=True,
        )
        processor().enqueue(upload_id)

    return jsonify({"errors": errors, **queue_payload()})


@bp.post("/stop")
def stop():
    """Stop an in-flight run: revert the doc to its pre-run state (first
    runs, which have nothing to revert to, become failed). The worker
    thread can't abort a pipeline call mid-flight, but the run token no
    longer matches so its result is discarded when it finishes.

    Checked and written atomically in one transaction, guarding against
    the run finishing on its own in the moment between our status read
    and this write."""
    data = request.get_json(silent=True) or {}
    client = firestore_client()
    for upload_id in data.get("ids") or []:
        upload_id = str(upload_id)
        if not ID_RE.fullmatch(upload_id):
            continue
        doc_ref = coll().document(upload_id)

        @firestore.transactional
        def _txn(transaction, doc_ref=doc_ref):
            snap = doc_ref.get(transaction=transaction)
            if not snap.exists:
                return
            doc = snap.to_dict()
            if doc.get("status") != "processing":
                return
            restored = doc.get("prev") or {
                "status": "failed",
                "error": "Stopped — redo to retry.",
            }
            transaction.set(
                doc_ref,
                {
                    **restored,
                    "updated_at": now_iso(),
                    "prev": firestore.DELETE_FIELD,
                    "run_token": firestore.DELETE_FIELD,
                },
                merge=True,
            )

        _txn(client.transaction())
    return jsonify(queue_payload())


@bp.post("/delete")
def delete():
    data = request.get_json(silent=True) or {}
    for upload_id in data.get("ids") or []:
        upload_id = str(upload_id)
        if not ID_RE.fullmatch(upload_id):
            continue
        snap = coll().document(upload_id).get()
        if not snap.exists:
            continue
        doc = snap.to_dict()
        # Processing photos are untouchable — they must be stopped first.
        if doc.get("status") in ("finalized", "processing"):
            continue
        coll().document(upload_id).delete()
        store().delete(original_key(doc))
        store().delete(processed_key(upload_id))
    return jsonify(queue_payload())


@bp.get("/label/<upload_id>")
def label(upload_id: str):
    doc = doc_or_404(upload_id)
    if doc["status"] != "done":
        return redirect(url_for("uploads.queue"), code=303)
    raw_items = db.load_items(current_app.extensions["gallery_items"])
    return render_template(
        "label.html",
        upload=doc,
        upload_id=upload_id,
        **db.form_vocab(list(raw_items.values())),
        occasions=db.OCCASIONS,
        conditions=db.CONDITIONS,
    )


@bp.post("/label/<upload_id>")
def label_save(upload_id: str):
    doc = doc_or_404(upload_id)
    processed = processed_key(upload_id)
    if doc["status"] != "done" or not store().exists(processed):
        abort(409)

    fields = parse_item_fields(request.form)
    if not fields["name"]:
        abort(400, "A name is required.")

    stem = safe_stem(doc["original_filename"])
    final_name = f"{stem}.png"
    n = 2
    while store().exists(f"photos/{final_name}"):
        final_name = f"{stem}-{n}.png"
        n += 1
    store().move(processed, f"photos/{final_name}")

    db.upsert_item(
        current_app.extensions["gallery_items"], final_name, fields,
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    coll().document(upload_id).set(
        {"status": "finalized", "final_name": final_name, "updated_at": now_iso()},
        merge=True,
    )
    return redirect(url_for("uploads.queue"), code=303)
