# Operating the restricted CPU batch pilot

This documents the implemented operator path. Production readiness still
requires the native Linux and final AWS gates in
[mvp-and-product-roadmap.md](mvp-and-product-roadmap.md).

## Runtime and pool setup

Install the root-owned control tree with its reviewed script allowlist using
`scripts/install_worker_control.py`. Every source and target image must have
the same approved script hashes, matching control artifact digest and qualified
Python/kernel/CRIU versions. Rebuild the control manifest after code changes.
The control digest is not a substitute for pinning Python, kernel and CRIU.

`spotctl runtime publish` writes `config/pools.json`. Supply the runtime digest,
exact `--python`, `--kernel`, `--criu`, region-specific `--ami REGION=AMI`,
`--subnet REGION=SUBNET` and `--readiness-instance REGION=INSTANCE`, plus the
security group, IAM profile, instance type, root `--storage-gb`, and one or more
`--allow-script PATH` values. Use `--help` for the complete syntax. The canary is
an explicitly managed, already-running worker matching that pool; readiness
does not create or retire canaries. Include their cost and cleanup in the pilot.

The canary's root control command runs CRIU preflight and an encrypted S3
write/read/delete-version probe. The controller verifies AMI/type/profile/subnet,
uses EC2 placement scores and launch dry run, and refreshes evidence in the
background. Evidence older than 60 seconds is ineligible. Missing, retired,
changed-runtime or unqualified pools cannot pass the execution gate. A placement
score does not guarantee that a subsequent Spot request will succeed.

On controller startup, pool definitions in the file are published using an
increasing registry version if changed. Existing running jobs keep their pinned
runtime; changing a pool does not silently repin those jobs. The configured
`dynamodb_region` is the lease home region for every worker, including workers
in another region. Configure both SSH private key and known-hosts paths; the
interruption monitor uses that transport too.

### Worker SSH host keys

The controller creates a new SSH host key for each worker it launches, passes
it in the worker's EC2 user data, and pins the public half to the worker's
address in the file at `SSH_KNOWN_HOSTS_PATH`. The public half is also stored
in the instance's `host_key` tag, so a restarted controller can pin it again.
The controller must be able to write that file. Restrict
`ec2:DescribeInstanceAttribute`, which can read user data, and who may change
tags. Canary workers that you start yourself need their own entry in the file.

`storage_gb` is provisioned root-volume capacity. The qualified workload profile
separately enforces **1 GiB and 8,192 inodes** for UID 62000, a 64 MiB per-file
limit, and reserved control/receipt space. Increasing root volume size does not
increase the workload quota. Bake ext4 user quota support and its matching kernel
module into the image; launch and restore fail closed without it. Other resource
budgets require a new qualified profile. See [CP1–CP3 evidence](cp1-cp3-local-acceptance.md).

## Risk evidence

Set `RISK_EVIDENCE_FILE` to an operator-controlled JSON file, defaulting to
`config/risk-evidence.json`. Publish it atomically. Each entry is canonical pool
identity plus an independently justified **one-hour interruption probability**:

```json
{
  "schema": "risk-evidence/v1",
  "pools": {
    "pool-us-east-1-c6i.large": {
      "observed_at": "2026-11-20T00:00:00+00:00",
      "interruption_probability": 0.05,
      "horizon_seconds": 3600,
      "source": "replace-with-your-qualified-model-and-evidence-reference"
    }
  }
}
```

This is a schema example, **not current or calibrated evidence**. Entries expire
after 300 seconds, reject future timestamps beyond clock tolerance and reject
invalid probabilities/horizons. Do not refresh timestamps on unchanged stale
observations to bypass expiry. Price volatility is not converted into a risk
estimate. When the feed is unavailable, the controller skips voluntary
migration if the source pool has no evidence and excludes voluntary candidates
without evidence. Proactive risk thresholds require a known probability.
Arbitrage requires three consecutive observations at or above the configured
savings margin by default, and missing evidence for the source or every target
resets that streak. A confirmed interruption can still recover on a compatible,
ready, feasible target. Placement uses a neutral reliability score for missing
risk, without assigning an interruption probability. CP4 documents offline
risk assumptions and sensitivity. CP6 measures actual interruption outcomes.

## Checkpoint economics evidence

For elective migrations, supply `checkpoint_economics` in `config/runtime.yaml`.
Set `bucket_region` to the deployed checkpoint bucket region and `source` to the
rate-card or billing evidence used. Supply `upload_usd_per_gb` keyed by worker
source region and `download_usd_per_gb` keyed by worker destination region.
Record each explicitly applicable zero rate. Supply
`storage_usd_per_gb_month` and the expected `retention_seconds` under the
deployment's retention and cleanup policy. Review these inputs whenever the
account, regions, bucket, or pricing changes.

The controller requires pricing for both legs, workload checkpoint size and
timing, remaining runtime, and source and target interruption-risk evidence
before recording projected savings. Emergency recovery uses its feasibility and
ownership checks even when pricing is unavailable. Migration history records
the selected candidate's breakdown and pricing evidence when available.

## Job lifecycle

The controller must be able to read the submitted script path. Admission pins
its bytes, and the chosen image must already allow its digest. A submitted
script is executed as a Python entrypoint; a module that only defines functions
will finish immediately unless it calls its workload. Follow
[the telemetry contract](telemetry-contract.md) for progress: publish a finite
fraction between 0 and 1 with fresh `observed_at`, `job_id` and execution epoch.
The supplied fixture and Monte Carlo functions emit normalized progress when
called with a progress path. Missing progress stays unknown; it is not invented.

```text
python scripts/spotctl.py run --name pilot-job --script ./reviewed_job.py --cpu 2 --memory 4GiB --storage-gb 10 --regions us-east-1,us-west-2
python scripts/spotctl.py status --name JOB_ID
python scripts/spotctl.py results --name JOB_ID
python scripts/spotctl.py results --name JOB_ID --output ./pilot-output.log
python scripts/spotctl.py cancel --name JOB_ID
```

A job that cannot start yet shows the reason as `waiting:` in `status`. If AWS
refuses a launch, the controller tries again after five minutes.

Use the returned **job ID** in subsequent commands. `--name` on lookup commands
currently means registry job ID. For reproducible identifiers, pass `--job-id`
on submission. Optional runtime constraints are `--runtime-digest`,
`--python-version`, `--kernel-version` and `--criu-version`; otherwise admission
pins the selected pool's runtime before launching the script.

Completion is accepted only for the current job, instance, epoch, PID and
process-start identity. The controller uploads stdout with SSE-KMS and a SHA-256
digest before marking the job terminal and retiring its worker. A failed upload
keeps the worker available for retry. A failed retirement leaves durable pending
cleanup and degrades health. Download verifies the digest before replacing the
requested output file. Result artifacts currently include the terminal receipt
and stdout/stderr log, not arbitrary files generated by the workload.

Cancellation is a durable request. Only the lease-holding controller terminates
the owned worker. The registry represents cancellation as `FAILED` with
`terminal_reason=CANCELLED`. An active migration must first reach a safe boundary;
cancellation does not undo an already-started fence. Cancellation does not promise
a completion result artifact.

## Quarantine and operator recovery

Inspect job state, the plan and its operation receipts before selecting an
action. Commands request recovery; the controller still verifies the evidence:

```text
python scripts/spotctl.py recover --name JOB_ID --plan PLAN_ID --action resume-source
python scripts/spotctl.py recover --name JOB_ID --plan PLAN_ID --action finalize-target
python scripts/spotctl.py recover --name JOB_ID --plan PLAN_ID --action fail
```

`resume-source` is pre-fence only. It verifies the original process identity,
cleans up the target, and refuses any recorded fence issue or epoch change.
`finalize-target` requires confirmed fencing and the next execution epoch,
re-verifies fencing and target correctness, activates the target, changes
ownership and retires the source. `fail` terminates the known owned resources
and closes the job. For a quarantined job with no active plan, only `fail` may
omit `--plan`; unresolved provisioning or unknown ownership still requires
investigation. Never edit epochs or mark receipts successful to bypass these
checks. Recovery cannot resurrect work for which no valid execution/checkpoint
exists.

Recovery requests and execution context persist across controller restarts.
Maintenance repairs cleanup/bookkeeping after a recovery ownership commit.
The original plan and any original terminal outcome remain immutable; a later
operator resolution is recorded separately. Automatic arbitrary-phase replay
is deliberately not claimed by this workflow.

## Rollback

Roll back the controller, the worker image and Terraform separately, and only
the one that is faulty. **V2 has no earlier release yet.** Until it does, the
fallback is steps 1–3, then cancel or finish the remaining jobs and stop.

These steps come from reading the code. They have not been exercised; CP5
requires an independent operator to do that.

1. **Pause voluntary migrations.** Stop whatever publishes the risk evidence,
   then move the `RISK_EVIDENCE_FILE` file away. The controller rereads it on
   every pass, so no restart is needed. Interruption recovery keeps working.
   Do not restart without `--migrate` as a pause: that mode only observes, so
   jobs lose interruption recovery, completion and cleanup.
2. **Wait for migrations to finish.** This lists jobs still migrating. Repeat
   it for `RECOVERY_REQUIRED` and `RECONCILIATION_REQUIRED`, and settle those
   as described in [operator recovery](#quarantine-and-operator-recovery):

   ```bash
   aws dynamodb query --table-name spot_arbitrage_registry --index-name StateIndex \
     --key-condition-expression '#s = :s' --expression-attribute-names '{"#s":"state"}' \
     --expression-attribute-values '{":s":{"S":"MIGRATING"}}' \
     --query 'Items[].job_id.S' --output text
   ```

3. **Stop the controller with Ctrl+C (SIGINT)** and let it exit. It finishes
   running steps and releases its lease. SIGTERM skips both; the next
   controller then waits for the 45-second lease and its clock allowance to run
   out, and settles what was in flight. Workers keep running, but nobody acts
   on interruption notices meanwhile, so keep this gap short.
4. **Restore the faulty part:**
   - *Controller:* check out the previous release tag, install its
     `requirements.txt`, and restore its `config/runtime.yaml`,
     `config/v2_baseline.yaml` and `config/placement_policy.yaml` together. A
     published baseline or placement version cannot be changed. Startup fails if
     the values differ under the same version.
   - *Worker image:* restore the previous `config/pools.json`. It is published as
     a new, higher pool version. A pool that only the newer file had stays
     active in the registry, so keep it in the file with
     `"lifecycle": "RETIRING"`. Running jobs keep the runtime they started
     with, so keep both images until those jobs end. Never replace
     `/opt/spot-worker-control` on a running worker.
   - *Terraform:* see [undoing a Terraform change](../infra/aws/README.md#undoing-a-change).
5. **Start the controller** with the same options, including `--migrate`. Check
   that `/ready` returns 200, that no job is in the three states above, and that
   the health report shows no `leaked_instances`.
6. **Restore the risk evidence** with fresh observations, not old timestamps.

Do not roll back past a release that changes a stored format (the job contract,
checkpoint manifest or step result). Older code rejects formats it does not
know. Never edit epochs, receipts or the lease table to force a rollback.

## Health, cleanup and limits

`/live` is process liveness. `/health` and `/ready` return 503 until the controller
has a recent successful iteration and valid lease, and while job processing,
recovery or cleanup requires attention. Run with `--multi-job` to process all
operational states; an explicit `--states` filter can exclude recovery/terminal
cleanup, so use it only for diagnosis.

Normal jobs use a bounded execution pool with separate emergency slots.
Jobs that waited longest go first, so more jobs than slots still all run.
Every five minutes the controller also lists the EC2 instances tagged
`managed_by=spot-arbitrage-v2`. One that no job owns, is older than 15 minutes
and is seen twice is logged as a `leaked instance` and counted as
`leaked_instances` in the health report, which then says not ready. The
controller never stops it: check the instance, then terminate it yourself. Run
only one deployment per AWS account and do not give canaries this tag, or they
are reported too.
Reconciliation/retention run in a separate background worker. Same-job execution
is serialized, and emergency preemption is permitted only before fencing.
These are scheduling mechanisms; CP4/CP6 establish supported scale and latency.

Retention keeps the newest three durable checkpoints per lineage and only
retires older unlocked artifacts after the 24-hour age plus 6-hour grace period.
Active/uncertain recovery protects its lineage. Versioned S3 deletion removes
all versions and delete markers for exact checkpoint keys; it does not delete
unrelated similarly named objects. Only component-owned local checkpoint spool
directories are removed. Results, audit/history retention and operational cost
limits require an explicit pilot policy; checkpoint GC does not delete results.

Phase duration defaults are estimates. Qualify and publish measured timing
overrides before making performance or savings promises. Neither this CLI nor
local test output establishes successful native CRIU restore or live AWS savings.
## Spot notices and controller time

Enable regional EventBridge delivery by exporting the Terraform output
`spot_event_queue_urls` as the JSON environment variable
`SPOT_EVENT_QUEUE_URLS`, and `spot_event_account_id` as
`SPOT_EVENT_ACCOUNT_ID` on the controller. Use `terraform output -json
spot_event_queue_urls` and `terraform output -raw spot_event_account_id`.
The controller consumes the queues when running with `--migrate`.
Regional receives use 20-second long polling with a 25-second read timeout.
Each region has an independent outstanding receive, and the controller processes
completed receives during its normal iteration.
Each valid notice is written to the home-region DynamoDB event ledger before
the queue receipt is acknowledged. Pending notices are matched by region and
instance ID, so single-job mode can safely consume a shared regional queue.
An unmatched notice remains available across controller restarts and expires
after 14 days. The same retention window applies to new dispatcher deduplication
records. DynamoDB removes expired items asynchronously.
Monitor `spot_notice_queue_error_total`, `spot_notice_queue_age_seconds`
and the regional dead-letter queues. Review redriven messages against the
original notice timestamp and instance ownership.

Keep controller and worker UTC clocks synchronized to within two seconds of
the time source. Local heartbeat timing uses a monotonic clock. A wall-clock
step beyond the local tolerance fences the controller. Shared lease
takeover waits an additional four seconds to cover opposite clock offsets.
After a clock fault, verify synchronization before restarting the controller.
