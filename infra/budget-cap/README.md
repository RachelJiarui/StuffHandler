# Budget cap

Once the month's spend on the billing account reaches the **"Personal
projects - $20/mo"** budget, this shuts off what costs money in
`stuff-handler-app`:

- Cloud Run services labeled `budget-cap=disable` (the website,
  `stuff-handler-web`) are switched to internal-only ingress: the internet
  can't reach them, so they stop running. Nothing is deleted.
- Any running VM is stopped.

Firestore, Cloud Storage and the (private) worker stay as they are.

How it fits together:

- **Budget** `153109a7-2dac-4c4b-a919-914d3667cbfb` on billing account
  `01399A-25BF28-D2AD92`: emails at 25/50/90/100%, and publishes to the topic.
- **Pub/Sub topic** `budget-cap` (`billing-budget-alert@system.gserviceaccount.com`
  can publish to it).
- **Cloud Function** `budget-cap` (gen2, us-central1), running as
  `budget-cap@stuff-handler-app.iam.gserviceaccount.com`
  (roles: compute.instanceAdmin.v1, run.developer, run.invoker,
  eventarc.eventReceiver, and serviceAccountUser on `stuff-handler-run`,
  which updating a Cloud Run service requires).

Budget messages arrive several times a day. The function acts only when
`costAmount >= budgetAmount`. GCP's cost data runs a few hours behind, so the
real spend can end up slightly over $20 before the cap takes effect.

## After it fires

```bash
gcloud run services update stuff-handler-web --project stuff-handler-app --region us-central1 --ingress all
```

It will fire again on the next budget message if spend is still at or over
the budget that month. To keep the site up anyway, raise the budget first.

## Redeploy

```bash
gcloud functions deploy budget-cap --gen2 --project stuff-handler-app \
  --region us-central1 --runtime python312 --source . --entry-point budget_cap \
  --trigger-topic budget-cap \
  --service-account budget-cap@stuff-handler-app.iam.gserviceaccount.com \
  --trigger-service-account budget-cap@stuff-handler-app.iam.gserviceaccount.com \
  --set-env-vars GCP_PROJECT_ID=stuff-handler-app,RUN_REGION=us-central1 --memory 256Mi --max-instances 1 \
  --no-allow-unauthenticated
```

## Test without stopping anything

```bash
gcloud pubsub topics publish budget-cap --project stuff-handler-app --attribute=dry_run=true \
  --message='{"budgetDisplayName":"TEST","costAmount":21,"budgetAmount":20}'
gcloud functions logs read budget-cap --gen2 --region us-central1 --project stuff-handler-app
```
