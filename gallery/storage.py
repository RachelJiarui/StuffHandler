"""Where photo files live: local folders in development, a Cloud Storage
bucket in production (set GCS_BUCKET to switch).

Everything addresses files by a slash-separated key:

    photos/<name>                              the closet library
    uploads/originals/<upload_id>.<ext>        staged upload originals
    uploads/processed/<upload_id>.png          staged processed results
    wants/<want_id>/<photo_id>.orig.<ext>      a want's photos
    wants/<want_id>/<photo_id>.processed.png   ...and their processed versions

LocalStore maps those onto PHOTOS_DIR and UPLOADS_DIR exactly as the app
laid them out before the bucket existed, so local dev keeps working on
plain folders.

Serving: GCSStore redirects the browser to a signed URL, so image bytes go
straight from the bucket to the browser instead of through Cloud Run. The
URLs use V2 signing, which is deterministic for a given expiry, and every
URL signed on the same UTC day shares one expiry — so the same photo gets
the same URL all day, on any server instance, and the browser's cache
actually gets reused.
"""

import mimetypes
import os
import shutil
import threading
import time
from io import BytesIO
from pathlib import Path

from flask import redirect, send_file

# Objects whose content can change under the same key: browsers must
# revalidate them (cheap 304 against the ETag) rather than trust a cache.
MUTABLE_SUFFIXES = (".processed.png",)
MUTABLE_PREFIXES = ("uploads/processed/",)

IMMUTABLE_CACHE = "private, max-age=604800"
MUTABLE_CACHE = "private, no-cache"

LIST_CACHE_SECONDS = 20


def object_cache_control(key: str) -> str:
    if key.startswith(MUTABLE_PREFIXES) or key.endswith(MUTABLE_SUFFIXES):
        return MUTABLE_CACHE
    return IMMUTABLE_CACHE


def content_type_for(key: str) -> str:
    return mimetypes.guess_type(key)[0] or "application/octet-stream"


class LocalStore:
    def __init__(self, photos_dir: Path, uploads_dir: Path):
        self.photos_dir = Path(photos_dir)
        self.uploads_dir = Path(uploads_dir)

    def _path(self, key: str) -> Path:
        top, _, rest = key.partition("/")
        if not rest or ".." in key.split("/"):
            raise ValueError(f"bad storage key: {key!r}")
        if top == "photos":
            return self.photos_dir / rest
        if top == "uploads":
            return self.uploads_dir / rest
        if top == "wants":
            return self.uploads_dir / "wants" / rest
        raise ValueError(f"bad storage key: {key!r}")

    def read(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def write(self, key: str, data: bytes) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def copy(self, src: str, dst: str) -> None:
        dst_path = self._path(dst)
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self._path(src), dst_path)

    def move(self, src: str, dst: str) -> None:
        dst_path = self._path(dst)
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(self._path(src), dst_path)

    def list(self, prefix: str) -> list[str]:
        """Keys directly under a "folder" prefix (ending in /)."""
        directory = self._path(prefix + "x").parent
        if not directory.is_dir():
            return []
        return sorted(prefix + p.name for p in directory.iterdir() if p.is_file())

    def response(self, key: str, cache_seconds: int = 0):
        path = self._path(key)
        if not path.is_file():
            return None
        response = send_file(path)
        response.headers["Cache-Control"] = "no-cache"
        return response


class GCSStore:
    def __init__(self, bucket_name: str, project: str | None = None):
        from google.cloud import storage

        self.client = storage.Client(project=project)
        self.bucket = self.client.bucket(bucket_name)
        self._lock = threading.Lock()
        self._signed: dict[tuple[str, int], str] = {}
        self._listings: dict[str, tuple[float, list[str]]] = {}
        self._creds = None

    # -- files ---------------------------------------------------------------

    def read(self, key: str) -> bytes:
        return self.bucket.blob(key).download_as_bytes()

    def write(self, key: str, data: bytes) -> None:
        blob = self.bucket.blob(key)
        blob.cache_control = object_cache_control(key)
        blob.upload_from_string(data, content_type=content_type_for(key))
        self._forget_listing(key)

    def exists(self, key: str) -> bool:
        return self.bucket.blob(key).exists()

    def delete(self, key: str) -> None:
        from google.api_core.exceptions import NotFound

        try:
            self.bucket.blob(key).delete()
        except NotFound:
            pass
        self._forget_listing(key)

    def copy(self, src: str, dst: str) -> None:
        self.bucket.copy_blob(self.bucket.blob(src), self.bucket, dst)
        # copy_blob carries the source's metadata over, but the copy can
        # differ in both caching rules (processed -> photos/) and type (the
        # worker writes results under a .tmp name first).
        blob = self.bucket.blob(dst)
        blob.cache_control = object_cache_control(dst)
        blob.content_type = content_type_for(dst)
        blob.patch()
        self._forget_listing(dst)

    def move(self, src: str, dst: str) -> None:
        self.copy(src, dst)
        self.delete(src)

    def list(self, prefix: str) -> list[str]:
        """Keys directly under a "folder" prefix (ending in /). Cached
        briefly per server instance: listing is a billed Class A operation
        and the home page lists photos/ on every load."""
        now = time.monotonic()
        with self._lock:
            hit = self._listings.get(prefix)
            if hit and now - hit[0] < LIST_CACHE_SECONDS:
                return hit[1]
        keys = sorted(
            b.name for b in self.client.list_blobs(self.bucket, prefix=prefix, delimiter="/")
        )
        with self._lock:
            self._listings[prefix] = (now, keys)
        return keys

    def _forget_listing(self, key: str) -> None:
        folder = key.rsplit("/", 1)[0] + "/"
        with self._lock:
            self._listings.pop(folder, None)

    # -- serving -------------------------------------------------------------

    def _signing_identity(self):
        """(service_account_email, access_token) of the runtime service
        account, or None when running on user credentials (local dev),
        which can't sign URLs."""
        import google.auth
        import google.auth.transport.requests

        with self._lock:
            if self._creds is None:
                # Not the storage client's own credentials: those are
                # scoped to Cloud Storage only, and signing calls the IAM
                # Credentials API (signBlob), which needs cloud-platform.
                self._creds, _ = google.auth.default(
                    scopes=["https://www.googleapis.com/auth/cloud-platform"]
                )
            creds = self._creds
            if not creds.valid:
                creds.refresh(google.auth.transport.requests.Request())
            self._creds = creds
            email = getattr(creds, "service_account_email", None)
            if not email or email == "default":
                return None
            return email, creds.token

    def signed_url(self, key: str) -> str | None:
        day = int(time.time() // 86400)
        expires = (day + 2) * 86400  # end of tomorrow, UTC
        with self._lock:
            url = self._signed.get((key, expires))
        if url:
            return url
        identity = self._signing_identity()
        if identity is None:
            return None
        email, token = identity
        url = self.bucket.blob(key).generate_signed_url(
            version="v2", expiration=expires, method="GET",
            service_account_email=email, access_token=token,
        )
        with self._lock:
            if len(self._signed) > 5000:
                self._signed = {k: v for k, v in self._signed.items() if k[1] >= expires}
            self._signed[(key, expires)] = url
        return url

    def response(self, key: str, cache_seconds: int = 0):
        """Redirect to the object. cache_seconds lets the browser cache the
        redirect itself — only safe when the page URL changes whenever
        the object does (e.g. a ?t=<updated_at> version parameter)."""
        url = self.signed_url(key)
        if url is None:
            # Local dev on user credentials: stream the bytes instead.
            from google.api_core.exceptions import NotFound

            try:
                data = self.read(key)
            except NotFound:
                return None
            response = send_file(BytesIO(data), mimetype=content_type_for(key))
            response.headers["Cache-Control"] = "no-cache"
            return response
        response = redirect(url, code=302)
        response.headers["Cache-Control"] = (
            f"private, max-age={cache_seconds}" if cache_seconds else "no-cache"
        )
        return response


def make_store(config) -> "LocalStore | GCSStore":
    if config.get("GCS_BUCKET"):
        return GCSStore(config["GCS_BUCKET"], project=config.get("GCP_PROJECT") or None)
    return LocalStore(config["PHOTOS_DIR"], config["UPLOADS_DIR"])
