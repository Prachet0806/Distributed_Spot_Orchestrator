# Terraform Infrastructure for Spot Arbitrage Cluster

This directory contains the V2 Terraform configuration for worker IAM roles, DynamoDB control-plane state, checkpoint storage, and Spot notice delivery. Static guards live in `tests/test_infra_tf.py`.

> **Status: never applied.** Do not treat outputs below as provisioned. Live deployment belongs to the final acceptance gate in the [MVP roadmap](../../docs/mvp-and-product-roadmap.md).

## Prerequisites

1. **AWS CLI configured** with appropriate credentials
2. **Terraform installed** (>= 1.11, for state locking in S3)
3. **EC2 Key Pair** created in every candidate region (one key name shared across regions)
4. **A worker security group** in every candidate region that allows SSH (port 22) only from the controller. Terraform does not create it

## Quick Start (for the final live acceptance gate; see `docs/mvp-and-product-roadmap.md`)

1. **Copy the example variables file:**
   ```bash
   cp terraform.tfvars.example terraform.tfvars
   ```

2. **Edit `terraform.tfvars` with your values:**
   ```hcl
   target_region = "us-east-1"
   environment   = "dev"                    # dev | staging | prod
   # kms_key_arn filled from outputs after first apply
   ```

3. **Set up [remote state](#remote-state), then initialize, review, apply (dev account first):**
   ```bash
   terraform init -backend-config=backend.hcl
   terraform validate
   terraform plan
   terraform apply
   ```

4. **Wire the outputs back into the control plane** after confirming the requirements in `docs/mvp-and-product-roadmap.md`:
   - `checkpoint_kms_key_arn` → `kms_key_arn` (scope the worker IAM policy)
   - `dynamodb_registry_table` → registry table (managed here — do not hand-create)
   - Baked AMI IDs + security group IDs per region → `config/runtime.yaml`

5. **Validate the guards:**
   ```bash
   python -m pytest tests/test_infra_tf.py -v
   ```

## Remote state

State is kept in a private, versioned S3 bucket, separate from everything
Terraform manages here. Terraform cannot create the bucket that holds its own
state, so create it once per account:

```bash
BUCKET=<globally-unique-name>
aws s3api create-bucket --bucket "$BUCKET" --region us-east-1
aws s3api put-public-access-block --bucket "$BUCKET" --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-versioning --bucket "$BUCKET" --versioning-configuration Status=Enabled
aws s3api put-bucket-policy --bucket "$BUCKET" --policy '{"Version":"2012-10-17","Statement":[{"Sid":"DenyInsecureTransport","Effect":"Deny","Principal":"*","Action":"s3:*","Resource":["arn:aws:s3:::'"$BUCKET"'","arn:aws:s3:::'"$BUCKET"'/*"],"Condition":{"Bool":{"aws:SecureTransport":"false"}}}]}'
cp backend.hcl.example backend.hcl   # then set the bucket name
```

Outside `us-east-1`, add
`--create-bucket-configuration LocationConstraint=<region>` to the first
command. State can contain sensitive values, so give access only to the people
who run Terraform.

A lock file in the bucket stops two people applying at once. If a crashed run
leaves it behind, confirm nobody is applying, then use
`terraform force-unlock <LOCK_ID>`. For checks that need no account, use
`terraform init -backend=false`.

These steps were tried against local Moto, including a refused second lock.
They have not been run against AWS.

## Undoing a change

1. Revert the commit and run `terraform plan`. Do not edit state by hand.
2. **Stop if the plan destroys or replaces a DynamoDB table, a bucket or a KMS
   key.** Nothing in this configuration blocks that, and those hold the job
   state and checkpoints. Without its KMS key, the data cannot be read.
3. Apply only the reviewed plan.
4. If the state itself is damaged, restore an earlier version of the state
   object from the bucket, then run `terraform plan` before anything else.

## Files

- `main.tf` - State backend and S3 checkpoint bucket (hardened)
- `backend.hcl.example` - Example state backend settings; copy to `backend.hcl`, which is not committed
- `iam.tf` - Worker/instance roles (checkpoint bucket + KMS decrypt scope)
- `dynamodb.tf` - 11 V2 state tables with point-in-time recovery, including the event ledger for dispatcher deduplication and pending Spot notices
- `kms.tf` - Separate customer-managed keys for S3 checkpoints and DynamoDB state
- `access_logs.tf` - Private, TLS-only S3 access log destination with a 90-day current-object lifecycle
- `variables.tf` - Input variable definitions
- `outputs.tf` - Output values (see below)
- `terraform.tfvars.example` - Example variables file

## Variables

### Required (guarded by `tests/test_infra_tf.py`)

- `target_region` - AWS region (e.g., "us-east-1")
- `dynamodb_table_name` - Job registry table name (default: "spot_arbitrage_registry")
- `kms_key_arn` - Checkpoint KMS key ARN; empty until first apply, then back-filled
- `environment` - dev | staging | prod (default: "prod")

### Optional

- `checkpoint_bucket_name` - S3 checkpoint bucket name override (lowercase alphanumeric + hyphens)

## Outputs

After `terraform apply`, you'll get (see `outputs.tf`):

- `iam_role_arn` - Worker instance role
- `checkpoint_kms_key_arn` - KMS key ARN (→ `kms_key_arn`)
- `dynamodb_registry_table` - Registry table name

## Finding AMI IDs

For Ubuntu 22.04 LTS AMIs by region:
- Visit: https://cloud-images.ubuntu.com/locator/ec2/
- Filter by: Ubuntu 22.04 LTS, amd64, hvm-ssd
- Use the AMI ID for your target region

Bake the qualified worker image with pinned CRIU, kernel and Python runtime. During baking,
run `sudo python3 scripts/install_worker_control.py --allow-script <reviewed.py>`
from a reviewed checkout. Repeat `--allow-script` for each approved workload.
It prints the immutable control digest and refuses to overwrite an existing
installation. The controller and CRIU wrapper live under
`/opt/spot-worker-control`; `/opt/job_workspace` is writable data and must
never contain code executed with `sudo`. Copy the image to each candidate
region and record the AMI IDs and control digest. Gate: the control
`--self-check` and CRIU preflight pass on each image. The AMI must include
`iptables`, `ip6tables`, `systemd`, the `ubuntu` SSH account, and the pinned
Python/CRIU runtime. Boot creates fixed UID/GID 62000 for the workload,
blocks its network egress, and starts the privileged interruption monitor;
verify those controls on the baked image before admitting a job.

## Security Notes

- Your worker security group must allow SSH only from the controller
- IAM roles scope workers to checkpoint-bucket + KMS-decrypt; verify the deployed policy against the current least-privilege design before use
- S3 checkpoint bucket: versioning + SSE-KMS (`checkpoint_key`) + incomplete-multipart abort + public-access block
- DynamoDB state tables use a dedicated customer-managed key. Verify key permissions and point-in-time recovery during live qualification.
- Checkpoint access logs use SSE-S3 as required for reliable S3 server access log delivery. The log destination has no recursive access logging. [AWS server access logging guidance](https://docs.aws.amazon.com/AmazonS3/latest/userguide/enable-server-access-logging.html)
- The checkpoint and log buckets remain in the home region under [ADR-020](../../docs/adr/ADR-020-cpr-ha.md). Checkpoint verification is driven by the orchestrator, and neither bucket has an S3 notification subscriber.
- Spot instances can be terminated by AWS at any time
- `EMU_TRUST_MODE` must be unset on the AWS path; CI asserts the default
- Always use `terraform destroy` when done to avoid charges

## Troubleshooting

### "Invalid AMI ID"
- Ensure AMI ID matches the target region
- AMI IDs are region-specific
- Prefer the qualified baked AMI over a stock Ubuntu image

### "Key pair not found"
- Create key pair in AWS Console: EC2 → Key Pairs → Create
- Use the exact name in `ssh_key_name` in `config/runtime.yaml`
- Key pair must exist in every candidate region

### "Cannot connect via SSH"
- Check that the pool's security group allows the controller's IP
- Verify instance is running: `aws ec2 describe-instances --instance-ids <id>`
- Read the boot log: `/var/log/cloud-init-output.log`
- "Host key verification failed" means the worker's key is not pinned; see [operating the pilot](../../docs/operating-the-pilot.md#worker-ssh-host-keys)

### "Permission denied (publickey)"
- Ensure SSH key path is correct
- Use `ssh -i ~/.ssh/keyname.pem ubuntu@<ip>` format
- Check key permissions: `chmod 400 ~/.ssh/keyname.pem`

### "Variables guard fails in CI"
- Every `var.*` referenced across `*.tf` must be declared in `variables.tf` (`test_all_referenced_vars_declared`)
- New V2 vars needed: `dynamodb_table_name`, `kms_key_arn`, `environment`

## Userdata notes (identity + bootstrap only)

- `orchestrator/worker_bootstrap.py` generates the boot script. It installs the
  worker's SSH host key, checks the baked control digest, dependencies and CRIU, then
  establishes the workload security boundary and binds the worker identity
  from IMDSv2. It fails closed if the AMI is missing any requirement. It does
  not install or fetch code during launch.

## Using baked AMIs
- You can create an AMI from a prepped instance (code + deps + CRIU installed) and publish it with `spotctl runtime publish --ami REGION=AMI`.
- If launching in multiple regions, copy the AMI to each region and publish each region's AMI.
- Record AMI IDs and the installed control digest in the pool definition.
