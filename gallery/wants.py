"""Wants: photos of items tried on but not bought yet, labeled the same
way as closet items (plus a price). No processing pipeline by default —
photos are saved and labeled in one step, and one want can hold several
photos — but any saved photo can optionally be run through the same
background-removal/AI clean-up pipeline as the closet Add Items flow.

That reprocessing reuses the app's single shared job runner/`uploads`
collection rather than standing up a second one: a "process this want
photo" job is a completely ordinary `uploads` doc (tagged with
want_id/want_photo_id so this module can find it again and the closet
Queue page can filter it out) — once it finishes, the result is copied
into the want's own photo storage and the temporary doc is cleaned up.

A want's photos live in the store under wants/<want_id>/ (see
storage.py). The want doc records which photos exist (`photos`), each
original's file extension (`orig_ext`) and which have a processed version
(`processed_photos`), so pages never have to probe or list storage.
"""

import re
import uuid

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

from . import db
from .processing import expire_stale, now_iso
from .routes import parse_item_fields
from .uploads import MAX_MESSAGE_LEN, normalize_image, store

bp = Blueprint("wants", __name__, url_prefix="/wants")

ID_RE = re.compile(r"^[0-9a-f]{32}$")


def coll():
    return current_app.extensions["gallery_wants"]


def items_coll():
    return current_app.extensions["gallery_items"]


def uploads_coll():
    return current_app.extensions["gallery_uploads"]


def processor():
    return current_app.extensions["gallery_processor"]


def firestore_client():
    return current_app.extensions["gallery_firestore"]


def _to_dict(snap) -> dict:
    d = snap.to_dict()
    d["_id"] = snap.id
    return d


def doc_or_404(want_id: str) -> dict:
    if not ID_RE.fullmatch(want_id):
        abort(400)
    snap = coll().document(want_id).get()
    if not snap.exists:
        abort(404)
    return _to_dict(snap)


def processed_key(want_id: str, photo_id: str) -> str:
    return f"wants/{want_id}/{photo_id}.processed.png"


def orig_key(want_id: str, photo_id: str, doc: dict) -> str | None:
    ext = (doc.get("orig_ext") or {}).get(photo_id)
    if ext:
        return f"wants/{want_id}/{photo_id}.orig.{ext}"
    # Photos saved before orig_ext was recorded: probe the two formats
    # save_photo can produce.
    for ext in ("jpg", "png"):
        key = f"wants/{want_id}/{photo_id}.orig.{ext}"
        if store().exists(key):
            return key
    return None


def save_photo(file_storage, want_id: str, photo_id: str) -> str:
    """Same normalization as the closet upload pipeline (EXIF orientation,
    HEIC conversion), named by a random id rather than upload order so
    photos can be added over multiple visits without colliding. Returns
    the stored extension."""
    data, ext = normalize_image(file_storage)
    store().write(f"wants/{want_id}/{photo_id}.orig.{ext}", data)
    return ext


def parse_price(raw: str) -> float | None:
    """Silently normalizes bad input to "no price" rather than erroring —
    same philosophy as parse_item_fields' occasion/brand handling — since
    this also backs the autosave endpoint, where a hard error would be
    invisible to the user anyway (fetch doesn't reject on 4xx)."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def parse_want_fields(form) -> dict:
    fields = parse_item_fields(form)
    fields["price"] = parse_price(form.get("price", ""))
    return fields


def normalize_want(doc: dict) -> dict:
    want = db.normalize_item(doc)
    want["price"] = doc.get("price")
    want["photos"] = doc.get("photos") or []
    return want


def save_files(files, want_id: str) -> tuple[list[str], dict[str, str]]:
    """Store each readable upload; skip unreadable ones. Returns the new
    photo ids (in order) and their extensions."""
    ids, exts = [], {}
    for f in files:
        pid = uuid.uuid4().hex
        try:
            exts[pid] = save_photo(f, want_id, pid)
        except Exception:
            continue  # unreadable file — skip it, keep the rest
        ids.append(pid)
    return ids, exts


# ---------------------------------------------------------------------------
# Photo reprocessing: bridges a want's own photo storage to the shared
# `uploads` collection/job runner for the duration of one pipeline run.
# ---------------------------------------------------------------------------

def dismiss_job(job: dict) -> None:
    store().delete(f"uploads/originals/{job['original_file']}")
    store().delete(f"uploads/processed/{job['_id']}.png")
    uploads_coll().document(job["_id"]).delete()


def want_jobs(want_id: str) -> dict[str, dict]:
    """want_photo_id -> job doc for this want's pipeline runs, after
    absorbing any that completed: their result is copied into the want's
    own photo storage and the temporary uploads doc is cleaned up — the
    shared collection is swap space for the pipeline's async plumbing,
    not a place results live long-term. Failed jobs are left in place
    (surfaced in the photo grid with a Dismiss action) so the error isn't
    lost the moment it happens."""
    query = uploads_coll().where(filter=FieldFilter("want_id", "==", want_id))
    docs = [_to_dict(snap) for snap in query.stream()]
    expire_stale(firestore_client(), uploads_coll(), docs)

    jobs, absorbed = {}, []
    for job in docs:
        if job.get("status") != "done":
            jobs[job["want_photo_id"]] = job
            continue
        pid = job["want_photo_id"]
        src = f"uploads/processed/{job['_id']}.png"
        if job.get("has_processed") or store().exists(src):
            store().copy(src, processed_key(want_id, pid))
            absorbed.append(pid)
        dismiss_job(job)
    if absorbed:
        coll().document(want_id).update({
            "processed_photos": firestore.ArrayUnion(absorbed),
            "updated_at": now_iso(),
        })
    return jobs


def want_photos_payload(want_id: str) -> dict:
    jobs = want_jobs(want_id)
    doc = doc_or_404(want_id)
    processed = set(doc.get("processed_photos") or [])
    primary = doc.get("primary_photo")

    photos = []
    for pid in doc.get("photos") or []:
        job = jobs.get(pid)
        photos.append({
            "id": pid,
            "has_processed": pid in processed,
            "is_primary": pid == primary,
            "status": (job or {}).get("status"),
            "error": (job or {}).get("error"),
        })

    return {
        "photos_html": render_template("_want_photos.html", want_id=want_id, photos=photos),
        "processing": sum(1 for p in photos if p["status"] == "processing"),
    }


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@bp.get("")
def index():
    docs = [_to_dict(s) for s in coll().stream()]
    docs.sort(key=lambda d: d.get("created_at", ""), reverse=True)
    wants = []
    for d in docs:
        w = {**normalize_want(d), "id": d["_id"]}
        w["cover_photo"] = d.get("primary_photo") or (w["photos"][0] if w["photos"] else None)
        wants.append(w)
    return render_template("wants_index.html", wants=wants)


@bp.get("/new")
def new():
    raw_items = db.load_items(items_coll())
    return render_template(
        "wants_new.html",
        **db.form_vocab(list(raw_items.values())),
        occasions=db.OCCASIONS,
    )


@bp.post("/new")
def create():
    # wants-new.js sends the fields with the first photo only, then adds
    # the rest one per request via add_photos (Cloud Run's 32MB request
    # cap); a no-JS form post still sends every photo here at once.
    files = [f for f in request.files.getlist("photos") if f and f.filename]
    fields = parse_want_fields(request.form)
    is_fetch = request.headers.get("X-Requested-With") == "fetch"

    if not files or not fields["name"]:
        error = "Add at least one photo." if not files else "A name is required."
        if is_fetch:
            return jsonify({"error": error}), 400
        abort(400, error)

    want_id = uuid.uuid4().hex
    photos, exts = save_files(files, want_id)

    if not photos:
        error = "Couldn't read any of the selected photos."
        if is_fetch:
            return jsonify({"error": error}), 400
        abort(400, error)

    now = now_iso()
    coll().document(want_id).set({
        **fields,
        "photos": photos,
        "orig_ext": exts,
        "processed_photos": [],
        "primary_photo": photos[0],
        "created_at": now,
        "updated_at": now,
    })

    if is_fetch:
        return jsonify({"want_id": want_id, "url": url_for("wants.view", want_id=want_id)})
    return redirect(url_for("wants.index"), code=303)


@bp.get("/<want_id>")
def view(want_id: str):
    payload = want_photos_payload(want_id)
    doc = doc_or_404(want_id)
    want = normalize_want(doc)
    raw_items = db.load_items(items_coll())
    return render_template(
        "wants_edit.html",
        want_id=want_id,
        want=want,
        name=want["name"] or "Untitled want",
        photos_html=payload["photos_html"],
        processing=payload["processing"],
        **db.form_vocab(list(raw_items.values())),
        occasions=db.OCCASIONS,
    )


@bp.post("/<want_id>")
def save(want_id: str):
    doc_or_404(want_id)
    fields = parse_want_fields(request.form)
    coll().document(want_id).set({**fields, "updated_at": now_iso()}, merge=True)
    if request.headers.get("X-Requested-With") == "fetch":
        return "", 204
    return redirect(url_for("wants.view", want_id=want_id), code=303)


@bp.get("/<want_id>/photo/<photo_id>")
def photo(want_id: str, photo_id: str):
    doc = doc_or_404(want_id)
    if not ID_RE.fullmatch(photo_id):
        abort(400)
    key = None
    if request.args.get("v") != "original" and photo_id in (doc.get("processed_photos") or []):
        key = processed_key(want_id, photo_id)
    else:
        key = orig_key(want_id, photo_id, doc)
    response = store().response(key) if key else None
    if response is None:
        abort(404)
    return response


@bp.post("/<want_id>/photos")
def add_photos(want_id: str):
    doc = doc_or_404(want_id)
    files = [f for f in request.files.getlist("photos") if f and f.filename]
    is_fetch = request.headers.get("X-Requested-With") == "fetch"

    if not files:
        error = "Add at least one photo."
        if is_fetch:
            return jsonify({"error": error}), 400
        abort(400, error)

    new_ids, exts = save_files(files, want_id)

    if not new_ids:
        error = "Couldn't read any of the selected photos."
        if is_fetch:
            return jsonify({"error": error}), 400
        abort(400, error)

    # ArrayUnion + per-photo field paths rather than rewriting the lists:
    # photos for one want can arrive in overlapping requests.
    update = {
        "photos": firestore.ArrayUnion(new_ids),
        "updated_at": now_iso(),
        **{f"orig_ext.{pid}": ext for pid, ext in exts.items()},
    }
    if not doc.get("primary_photo"):
        update["primary_photo"] = new_ids[0]
    coll().document(want_id).update(update)

    if is_fetch:
        return jsonify(want_photos_payload(want_id))
    return redirect(url_for("wants.view", want_id=want_id), code=303)


@bp.post("/<want_id>/process")
def process(want_id: str):
    doc = doc_or_404(want_id)
    data = request.get_json(silent=True) or {}
    known = set(doc.get("photos") or [])
    photo_ids = [str(p) for p in (data.get("photo_ids") or []) if str(p) in known]
    remove_bg = bool(data.get("remove_bg"))
    enhance = bool(data.get("enhance"))
    message = str(data.get("message") or "").strip()[:MAX_MESSAGE_LEN] if enhance else ""

    if photo_ids and (remove_bg or enhance):
        jobs = want_jobs(want_id)
        doc = doc_or_404(want_id)  # re-read: want_jobs may have absorbed results
        processed = set(doc.get("processed_photos") or [])

        for photo_id in photo_ids:
            existing = jobs.get(photo_id)
            if existing and existing.get("status") == "processing":
                continue  # already running
            if existing:
                dismiss_job(existing)  # stale failed job — clear before restarting

            if photo_id in processed:
                src = processed_key(want_id, photo_id)
            else:
                src = orig_key(want_id, photo_id, doc)
            if src is None:
                continue

            fresh_id = uuid.uuid4().hex
            dest_name = f"{fresh_id}.{src.rsplit('.', 1)[-1]}"
            store().copy(src, f"uploads/originals/{dest_name}")

            now = now_iso()
            uploads_coll().document(fresh_id).set({
                "original_filename": "want photo",
                "original_file": dest_name,
                "status": "processing",
                "error": None,
                "enhance": enhance,
                "remove_bg": remove_bg,
                "message": message,
                "source": "original",
                "run_token": uuid.uuid4().hex,
                "created_at": now,
                "updated_at": now,
                "want_id": want_id,
                "want_photo_id": photo_id,
            })
            processor().enqueue(fresh_id)

    return jsonify(want_photos_payload(want_id))


@bp.post("/<want_id>/pin")
def pin(want_id: str):
    doc = doc_or_404(want_id)
    data = request.get_json(silent=True) or {}
    photo_id = str(data.get("photo_id") or "")
    if photo_id in (doc.get("photos") or []):
        coll().document(want_id).set({"primary_photo": photo_id, "updated_at": now_iso()}, merge=True)
    return jsonify(want_photos_payload(want_id))


@bp.post("/<want_id>/photo/<photo_id>/revert")
def revert(want_id: str, photo_id: str):
    doc_or_404(want_id)
    if not ID_RE.fullmatch(photo_id):
        abort(400)
    store().delete(processed_key(want_id, photo_id))
    coll().document(want_id).update({
        "processed_photos": firestore.ArrayRemove([photo_id]),
        "updated_at": now_iso(),
    })
    return jsonify(want_photos_payload(want_id))


@bp.post("/<want_id>/photo/<photo_id>/dismiss")
def dismiss(want_id: str, photo_id: str):
    doc_or_404(want_id)
    job = want_jobs(want_id).get(photo_id)
    if job and job.get("status") != "processing":
        dismiss_job(job)
    return jsonify(want_photos_payload(want_id))


@bp.get("/<want_id>/photos/status")
def photos_status(want_id: str):
    doc_or_404(want_id)
    return jsonify(want_photos_payload(want_id))
