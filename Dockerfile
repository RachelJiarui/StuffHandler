# One image, two Cloud Run services (see DEPLOY.md):
#   stuff-handler-web     the website            (APP_MODULE default)
#   stuff-handler-worker  background processing  (APP_MODULE=gallery.worker:create_worker_app())
FROM python:3.12-slim

# NUMBA_*: importing rembg JIT-compiles ~28 numba functions (pymatting),
# which made a cold worker's first job take ~100s. The build step below
# compiles them once into the image's cache; "generic" makes that cache
# valid on whatever CPU Cloud Run gives us, not just the build machine's.
ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    U2NET_HOME=/models \
    NUMBA_CPU_NAME=generic \
    NUMBA_CACHE_DIR=/numba-cache

WORKDIR /app
COPY requirements-web.txt .
RUN pip install -r requirements-web.txt

# Bake the background-removal model (178MB) into the image, so a cold
# worker loads it from local disk instead of downloading it every time,
# and fill the numba cache (see above) with one real run.
RUN python -c "from PIL import Image; from rembg import new_session, remove; \
s = new_session('isnet-general-use'); remove(Image.new('RGB', (64, 64)), session=s)" \
 && ls /numba-cache | head -3

COPY wsgi.py .
COPY pipeline/ pipeline/
COPY gallery/ gallery/

# Cloud Run sets PORT. --timeout 0: Cloud Run enforces request timeouts.
CMD exec gunicorn --bind ":${PORT:-8080}" --workers 1 --threads "${GUNICORN_THREADS:-8}" \
    --timeout 0 "${APP_MODULE:-wsgi:app}"
