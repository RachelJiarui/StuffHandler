# Deployment (Google Cloud)

The live site: **https://stuff-handler-web-621888320606.us-central1.run.app**

Everything runs in the GCP project `stuff-handler-app` (on the shared
personal billing account), region `us-central1`, and scales to zero when
nobody is using it:

| Piece | What it is |
|---|---|
| `stuff-handler-web` | Cloud Run service: the website (public, password-gated by the app) |
| `stuff-handler-worker` | Cloud Run service: background removal + AI clean-up (private) |
| `photo-processing` | Cloud Tasks queue: one task per photo job, delivered to the worker |
| `gs://stuff-handler-app-media` | Cloud Storage bucket: every photo (library, staged uploads, wants) |
| Firestore `(default)` | `items`, `uploads`, `wants` collections (native mode) |
| Secret Manager | `openai-api-key`, `site-password`, `secret-key` |
| Artifact Registry `stuff-handler` | the container image (only the 2 newest versions are kept) |
| `stuff-handler-run@…` | service account both services run as |
| `budget-cap` function | stops spending at the $20/mo budget — see `infra/budget-cap/` |

Both services run the same image (`Dockerfile`); `APP_MODULE` picks the
app. Until December 2026 the site ran on a Compute Engine VM with photos
on its disk; the previous version of this file in git describes that setup.

## How a photo flows

1. The browser uploads each photo in its own request (Cloud Run caps a
   request body at 32MB) to the web service, which normalizes it
   (EXIF rotation, HEIC → JPEG), stores it in the bucket, writes the
   `uploads` doc and enqueues a Cloud Task.
2. Cloud Tasks calls the worker's `/tasks/process` with an OIDC token for
   `stuff-handler-run` (the worker refuses anything else — it's deployed
   with `--no-allow-unauthenticated`). The worker runs the pipeline and
   writes the result back to the bucket and the doc.
3. The queue page polls Firestore for status. Photos are served by
   redirecting the browser to a signed bucket URL, so image bytes never
   pass through Cloud Run.

The queue allows 2 jobs at once (the worker handles one per instance, max
2 instances), 15 minutes per attempt, 2 attempts. A job still
"processing" after 45 minutes is marked failed when the queue is next
viewed (`processing.expire_stale`).

## Deploying a code change

```bash
cd /path/to/stuff-handler
TAG=$(date +%Y%m%d-%H%M)
IMAGE=us-central1-docker.pkg.dev/stuff-handler-app/stuff-handler/app:$TAG
gcloud builds submit --project stuff-handler-app --region us-central1 --tag $IMAGE .
gcloud run deploy stuff-handler-worker --project stuff-handler-app --region us-central1 --image $IMAGE
gcloud run deploy stuff-handler-web    --project stuff-handler-app --region us-central1 --image $IMAGE
```

`.gcloudignore` keeps the build upload small and, importantly, keeps
`.env` out of it. Settings (memory, env vars, secrets) carry over between
deploys; the full original commands are below.

## Adding photos processed locally

`process.py` writes to `done_output/` on your machine. To put a finished
photo on the live site, copy it into the library:

```bash
gcloud storage cp "done_output/<file>.png" gs://stuff-handler-app-media/photos/ \
  --cache-control="private, max-age=604800"
```

It appears on the grid within ~20 seconds (the web service caches the
library listing briefly).

## Secrets

Stored in Secret Manager and mounted as env vars (`OPENAI_API_KEY` on the
worker, `SITE_PASSWORD`/`SECRET_KEY` on the web service). To change one,
add a new version and redeploy so new instances pick it up:

```bash
printf '%s' 'new-password' | gcloud secrets versions add site-password --project stuff-handler-app --data-file=-
gcloud run services update stuff-handler-web --project stuff-handler-app --region us-central1 \
  --update-secrets SITE_PASSWORD=site-password:latest
```

## Logs

```bash
gcloud run services logs read stuff-handler-web    --project stuff-handler-app --region us-central1 --limit 50
gcloud run services logs read stuff-handler-worker --project stuff-handler-app --region us-central1 --limit 50
```

## Costs

Expected: well under $1/month. Everything here sits inside GCP's free
tiers at personal-use volume (Cloud Run: 180k vCPU-seconds, 360k
GiB-seconds and 2M requests a month; Cloud Storage: 5GB in us-central1;
Firestore: 50k reads/day; Cloud Tasks: 1M operations). The one small
recurring charge is image storage in Artifact Registry above its free
0.5GB (the image is ~1.5GB with the rembg model, so roughly $0.10/month).
OpenAI calls for AI clean-up are billed by OpenAI, not GCP.

Things that would cost more: setting `--min-instances` above 0 on either
service (keeps an instance running 24/7), or a much higher
`--max-instances`.

Cold starts are the trade-off for scaling to zero: the first page load
after a quiet spell takes a few seconds, and the first photo job after a
quiet spell spends ~10–20s loading the model before it starts.

## Original setup (for reference / rebuilding)

```bash
P=stuff-handler-app; R=us-central1; SA=stuff-handler-run@$P.iam.gserviceaccount.com
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  cloudtasks.googleapis.com secretmanager.googleapis.com storage.googleapis.com iamcredentials.googleapis.com --project $P
gcloud storage buckets create gs://stuff-handler-app-media --project $P --location $R \
  --uniform-bucket-level-access --public-access-prevention
gcloud iam service-accounts create stuff-handler-run --project $P
gcloud projects add-iam-policy-binding $P --member serviceAccount:$SA --role roles/datastore.user
gcloud projects add-iam-policy-binding $P --member serviceAccount:$SA --role roles/cloudtasks.enqueuer
gcloud storage buckets add-iam-policy-binding gs://stuff-handler-app-media --member serviceAccount:$SA --role roles/storage.objectAdmin
# signBlob (signed photo URLs) + actAs itself (OIDC tokens on its own tasks)
gcloud iam service-accounts add-iam-policy-binding $SA --project $P --member serviceAccount:$SA --role roles/iam.serviceAccountTokenCreator
gcloud iam service-accounts add-iam-policy-binding $SA --project $P --member serviceAccount:$SA --role roles/iam.serviceAccountUser
# secrets: create openai-api-key, site-password, secret-key; grant $SA roles/secretmanager.secretAccessor on each
gcloud tasks queues create photo-processing --location $R --project $P --max-concurrent-dispatches 2 \
  --max-dispatches-per-second 1 --max-attempts 2 --min-backoff 10s --max-backoff 60s
gcloud artifacts repositories create stuff-handler --repository-format docker --location $R --project $P

gcloud run deploy stuff-handler-worker --project $P --region $R --image $IMAGE \
  --service-account $SA --no-allow-unauthenticated \
  --memory 2Gi --cpu 2 --concurrency 1 --max-instances 2 --timeout 900 --cpu-boost \
  --set-env-vars "^@^APP_MODULE=gallery.worker:create_worker_app()@GUNICORN_THREADS=1@GCP_PROJECT=$P@GCS_BUCKET=stuff-handler-app-media" \
  --set-secrets OPENAI_API_KEY=openai-api-key:latest
gcloud run services add-iam-policy-binding stuff-handler-worker --project $P --region $R \
  --member serviceAccount:$SA --role roles/run.invoker

gcloud run deploy stuff-handler-web --project $P --region $R --image $IMAGE \
  --service-account $SA --allow-unauthenticated --labels budget-cap=disable \
  --memory 1Gi --cpu 1 --concurrency 16 --max-instances 3 --timeout 300 --cpu-boost \
  --set-env-vars "GCP_PROJECT=$P,GCS_BUCKET=stuff-handler-app-media,TASKS_QUEUE=projects/$P/locations/$R/queues/photo-processing,WORKER_URL=https://stuff-handler-worker-621888320606.us-central1.run.app,TASKS_SA_EMAIL=$SA" \
  --set-secrets SITE_PASSWORD=site-password:latest,SECRET_KEY=secret-key:latest
```
