"""Budget cap: once the month's spend reaches the billing budget, shut off
what costs money in this project.

- Cloud Run services labeled budget-cap=disable (the public website):
  ingress set to internal-only, so the internet can't reach them and they
  stop running. Nothing is deleted.
- Any running Compute Engine VM: stopped.

Wiring (see README.md): the "Personal projects - $20/mo" budget publishes
to the `budget-cap` Pub/Sub topic, which triggers this function. Budget
messages arrive several times a day regardless of thresholds, so the
function compares costAmount to budgetAmount itself rather than acting
on every message.

Firestore and Cloud Storage stay up. To undo, see README.md.
"""

import base64
import json
import os

import functions_framework
from google.cloud import compute_v1, run_v2

PROJECT = os.environ.get("GCP_PROJECT_ID", "stuff-handler-app")
REGION = os.environ.get("RUN_REGION", "us-central1")
LABEL = ("budget-cap", "disable")


@functions_framework.cloud_event
def budget_cap(cloud_event):
    message = cloud_event.data["message"]
    data = json.loads(base64.b64decode(message["data"]).decode())
    attrs = message.get("attributes") or {}
    dry_run = attrs.get("dry_run") == "true"

    cost = float(data.get("costAmount", 0))
    budget = float(data.get("budgetAmount", 0))
    print(f"budget-cap: cost={cost:.2f} budget={budget:.2f} "
          f"name={data.get('budgetDisplayName')!r} dry_run={dry_run}")

    if budget <= 0 or cost < budget:
        return

    _close_cloud_run(dry_run)
    _stop_vms(dry_run)


def _close_cloud_run(dry_run: bool) -> None:
    client = run_v2.ServicesClient()
    parent = f"projects/{PROJECT}/locations/{REGION}"
    internal = run_v2.IngressTraffic.INGRESS_TRAFFIC_INTERNAL_ONLY
    for svc in client.list_services(parent=parent):
        name = svc.name.rsplit("/", 1)[-1]
        if svc.labels.get(LABEL[0]) != LABEL[1] or svc.ingress == internal:
            continue
        if dry_run:
            print(f"budget-cap: DRY RUN — would make Cloud Run service {name} internal-only")
            continue
        print(f"budget-cap: making Cloud Run service {name} internal-only")
        svc.ingress = internal
        client.update_service(service=svc).result()


def _stop_vms(dry_run: bool) -> None:
    client = compute_v1.InstancesClient()
    for zone, scoped in client.aggregated_list(project=PROJECT):
        for inst in scoped.instances or []:
            if inst.status != "RUNNING":
                continue
            zone_name = zone.rsplit("/", 1)[-1]
            if dry_run:
                print(f"budget-cap: DRY RUN — would stop VM {inst.name} ({zone_name})")
                continue
            print(f"budget-cap: stopping VM {inst.name} ({zone_name})")
            client.stop(project=PROJECT, zone=zone_name, instance=inst.name)
