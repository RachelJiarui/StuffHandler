"""Wants: photos of items tried on but not bought yet, labeled the same
way as closet items (plus a price). No processing pipeline by default —
photos are saved and labeled in one step, and one want can hold several
photos — but any saved photo can optionally be run through the same
background-removal/AI clean-up pipeline as the closet Add Items flow.

That reprocessing reuses the app's single shared UploadProcessor/`uploads`
collection rather than standing up a second one: the rembg model alone
pushes the VM close to its RAM ceiling (see DEPLOY.md), so a second
in-memory session per feature isn't an option. A "process this want
photo" job is a completely ordinary `uploads` doc (tagged with
want_id/want_photo_id so this module can find it again and the closet
Queue page can filter it out) — once it finishes, the result is copied
into the want's own photo storage and the temporary doc is cleaned up.
"""

import re
import shutil
import uuid
from pathlib import Path

from flask import (
    Blueprint,
    abort,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from PIL import Image, ImageOps

from . import db
from .processing import now_iso
from .routes import parse_item_fields
from .uploads import MAX_MESSAGE_LEN, originals_dir, processed_dir

try:
    # iPhone photos default to HEIC; registering the opener makes
    # PIL.Image.open handle them like any other format.
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    pass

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


def wants_dir() -> Path:
    return current_app.config["UPLOADS_DIR"] / "wants"


def want_dir(want_id: str) -> Path:
    return wants_dir() / want_id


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


def save_photo(file_storage, dest_dir: Path, photo_id: str) -> None:
    """Same normalization as the closet upload pipeline (EXIF orientation,
    HEIC conversion), named by a random id rather than upload order so
    photos can be added over multiple visits without colliding."""
    img = Image.open(file_storage.stream)
    img = ImageOps.exif_transpose(img)
    if "A" in img.getbands():
        img.save(dest_dir / f"{photo_id}.orig.png", "PNG")
    else:
        img.convert("RGB").save(dest_dir / f"{photo_id}.orig.jpg", "JPEG", quality=92)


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


# ---------------------------------------------------------------------------
# Photo reprocessing: bridges a want's own photo storage to the shared
# `uploads` collection/UploadProcessor for the duration of one pipeline run.
# ---------------------------------------------------------------------------

def active_jobs(want_id: str) -> dict[str, dict]:
    """want_photo_id -> job doc, for any not-yet-absorbed pipeline run
    tagged with this want. Full-collection scan, same tradeoff staged_docs()
    in uploads.py makes — this is a personal-scale collection."""
    out = {}
    for snap in uploads_coll().stream():
        doc = snap.to_dict()
        if doc.get("want_id") != want_id:
            continue
        doc["_id"] = snap.id
        out[doc["want_photo_id"]] = doc
    return out


def dismiss_job(job_id: str) -> None:
    snap = uploads_coll().document(job_id).get()
    if snap.exists:
        doc = snap.to_dict()
        (originals_dir() / doc["original_file"]).unlink(missing_ok=True)
        (processed_dir() / f"{job_id}.png").unlink(missing_ok=True)
    uploads_coll().document(job_id).delete()


def absorb_finished(want_id: str) -> None:
    """Copy any completed job's result into the want's own photo storage
    and clean up the temporary uploads doc — the shared collection is
    swap space for the pipeline's async plumbing, not a place results
    live long-term. Failed jobs are left in place (surfaced in the photo
    grid with a Dismiss action) so the error isn't lost the moment it
    happens."""
    dest = want_dir(want_id)
    for snap in uploads_coll().stream():
        doc = snap.to_dict()
        if doc.get("want_id") != want_id or doc.get("status") != "done":
            continue
        src = processed_dir() / f"{snap.id}.png"
        if src.exists():
            shutil.copyfile(src, dest / f"{doc['want_photo_id']}.processed.png")
        (originals_dir() / doc["original_file"]).unlink(missing_ok=True)
        src.unlink(missing_ok=True)
        snap.reference.delete()


def want_photos_payload(want_id: str) -> dict:
    absorb_finished(want_id)
    doc = doc_or_404(want_id)
    jobs = active_jobs(want_id)
    d = want_dir(want_id)
    primary = doc.get("primary_photo")

    photos = []
    for pid in doc.get("photos") or []:
        job = jobs.get(pid)
        photos.append({
            "id": pid,
            "has_processed": (d / f"{pid}.processed.png").exists(),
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
    items = items_coll()
    return render_template(
        "wants_new.html",
        category_vocab=db.category_vocab(items),
        brand_vocab=db.distinct_values(items, "brand"),
        colors_pattern_vocab=db.colors_pattern_vocab(items),
        size_vocab=db.distinct_values(items, "size"),
        occasions=db.OCCASIONS,
    )


@bp.post("/new")
def create():
    files = [f for f in request.files.getlist("photos") if f and f.filename]
    fields = parse_want_fields(request.form)
    is_fetch = request.headers.get("X-Requested-With") == "fetch"

    if not files or not fields["name"]:
        error = "Add at least one photo." if not files else "A name is required."
        if is_fetch:
            return jsonify({"error": error}), 400
        abort(400, error)

    want_id = uuid.uuid4().hex
    dest = want_dir(want_id)
    dest.mkdir(parents=True, exist_ok=True)

    photos = []
    for f in files:
        pid = uuid.uuid4().hex
        try:
            save_photo(f, dest, pid)
        except Exception:
            continue  # unreadable file — skip it, keep the rest
        photos.append(pid)

    if not photos:
        dest.rmdir()
        error = "Couldn't read any of the selected photos."
        if is_fetch:
            return jsonify({"error": error}), 400
        abort(400, error)

    now = now_iso()
    coll().document(want_id).set({
        **fields,
        "photos": photos,
        "primary_photo": photos[0],
        "created_at": now,
        "updated_at": now,
    })

    if is_fetch:
        return jsonify({"redirect": url_for("wants.index")})
    return redirect(url_for("wants.index"), code=303)


@bp.get("/<want_id>")
def view(want_id: str):
    doc = doc_or_404(want_id)
    want = normalize_want(doc)
    items = items_coll()
    payload = want_photos_payload(want_id)
    return render_template(
        "wants_edit.html",
        want_id=want_id,
        want=want,
        name=want["name"] or "Untitled want",
        photos_html=payload["photos_html"],
        processing=payload["processing"],
        category_vocab=db.category_vocab(items),
        brand_vocab=db.distinct_values(items, "brand"),
        colors_pattern_vocab=db.colors_pattern_vocab(items),
        size_vocab=db.distinct_values(items, "size"),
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
    doc_or_404(want_id)
    if not ID_RE.fullmatch(photo_id):
        abort(400)
    d = want_dir(want_id)
    processed = d / f"{photo_id}.processed.png"
    if request.args.get("v") != "original" and processed.exists():
        path = processed
    else:
        path = next(d.glob(f"{photo_id}.orig.*"), None)
        if not path:
            abort(404)
    response = send_file(path)
    response.headers["Cache-Control"] = "no-cache"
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

    dest = want_dir(want_id)
    dest.mkdir(parents=True, exist_ok=True)

    new_ids = []
    for f in files:
        pid = uuid.uuid4().hex
        try:
            save_photo(f, dest, pid)
        except Exception:
            continue
        new_ids.append(pid)

    if not new_ids:
        error = "Couldn't read any of the selected photos."
        if is_fetch:
            return jsonify({"error": error}), 400
        abort(400, error)

    photos = list(doc.get("photos") or []) + new_ids
    update = {"photos": photos, "updated_at": now_iso()}
    if not doc.get("primary_photo"):
        update["primary_photo"] = photos[0]
    coll().document(want_id).set(update, merge=True)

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
        jobs = active_jobs(want_id)
        d = want_dir(want_id)
        orig_dir = originals_dir()
        orig_dir.mkdir(parents=True, exist_ok=True)

        for photo_id in photo_ids:
            existing = jobs.get(photo_id)
            if existing and existing.get("status") == "processing":
                continue  # already running
            if existing:
                dismiss_job(existing["_id"])  # stale failed job — clear before restarting

            processed = d / f"{photo_id}.processed.png"
            src = processed if processed.exists() else next(d.glob(f"{photo_id}.orig.*"), None)
            if src is None:
                continue

            fresh_id = uuid.uuid4().hex
            dest_name = f"{fresh_id}{src.suffix}"
            shutil.copyfile(src, orig_dir / dest_name)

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
    (want_dir(want_id) / f"{photo_id}.processed.png").unlink(missing_ok=True)
    return jsonify(want_photos_payload(want_id))


@bp.post("/<want_id>/photo/<photo_id>/dismiss")
def dismiss(want_id: str, photo_id: str):
    doc_or_404(want_id)
    job = active_jobs(want_id).get(photo_id)
    if job and job.get("status") != "processing":
        dismiss_job(job["_id"])
    return jsonify(want_photos_payload(want_id))


@bp.get("/<want_id>/photos/status")
def photos_status(want_id: str):
    doc_or_404(want_id)
    return jsonify(want_photos_payload(want_id))
