# Local CLI, resource limits and response-loss evidence

Updated 2026-11-26. AWS deployment/testing remains **NOT_RUN** and is the final
MVP step. This extends [local acceptance](local-acceptance-2026-11-26.md).

## CLI journeys

`tests/integration/test_cli_journeys.py` invokes `scripts/spotctl.py` in real
subprocesses against local Moto HTTP services. It covers admission, pending
status, unavailable results, successful completion, failure, cancellation
before provisioning and after launch, terminal status, verified stdout
download, tampered-result rejection preserving the existing destination, and
idempotent cancellation after termination. The production lifecycle controller
and result publisher perform transitions, upload and owned-worker retirement.
Worker provisioning/receipts and cloud effects are emulated. This is not an
end-to-end qualified AMI or operator-recovery journey.

## Real CRIU response loss

The Linux lab now accepts `--lose-response dump|restore|transfer`. It runs the real SSH
command successfully, then drops the returned response before the controller
receives it. Production status probes must recover the operation from its
dump marker, root-owned restore journal, or committed artifact receipt. The lab asserts exactly one effect
call, target containment, source fencing, final epoch-1 completion and exact
result equivalence.

All three drills passed. Evidence is retained in:

- `lab-results/response-loss-dump-20261126/linux-evidence.json`
- `lab-results/response-loss-restore-fixed-20261126/linux-evidence.json`
- `lab-results/response-loss-transfer-20261126/linux-evidence.json`

The first restore-loss trial found a defect: the handler returned an `UNKNOWN`
result rather than raising a transport exception, bypassing receipt probing.
The coordinator now resolves explicit `UNKNOWN` results through its bounded
status-probe path. It does not reissue the effect. An unavailable or invalid
receipt still cannot establish success. Regression coverage checks that a
returned `UNKNOWN` is probed with one effect invocation.

## Implemented resource limits

The reviewed Linux workload profile has fixed soft and hard `RLIMIT_FSIZE`
limits of **64 MiB per file**, including stdout, and **256 open descriptors**.
Children inherit these kernel limits; an unprivileged workload cannot raise
the hard ceiling. The runner applies them before executing workload code.
Output exhaustion cannot suppress the small completion receipt: failed stdout
publication is recorded as `FAILED`, and further console output is redirected
to the null device. The profile is unsuitable for workloads requiring larger
individual files until a separately qualified profile is introduced.

Launch requires **1 GiB free disk**. Before freezing a source, checkpointing
requires **twice its resident memory plus 1 GiB free**; missing memory/space
evidence fails closed. This is a conservative admission estimate, not a space
reservation or a bound on all checkpoint image contents.

Linux tests passed **12 cases**, including attempted hard-limit escalation as
an unprivileged UID, a real oversized write, stdout exhaustion with a failure
receipt, low-space rejection, and checkpoint-file preservation/ownership.
The CLI plus initial limit/outcome suite passed **10 tests, 1 platform skip**.
The full final regression suite passed **455 tests, 13 platform skips** in
244.03s; report: `lab-results/local-gates-20261126.xml`. Changed Python files
pass Ruff's undefined/unused-name checks and repository whitespace checks.

**Aggregate disk quotas remain open.** Per-file limits and free-space checks
cannot prevent a workload creating many small files or another process filling
the volume after admission. A qualified image needs enforced filesystem/project
quotas (or an equivalently bounded writable filesystem), a reserved control
area, inode exhaustion tests, and sustained retention/soak evidence. Do not
advertise these admission checks as hard per-job disk isolation.

## Commands and remaining gates

```text
python -m pytest tests/integration/test_cli_journeys.py -q
# Linux root with the qualified CRIU runtime:
python -m pytest tests/test_resource_limits.py tests/test_checkpoint_permissions.py -q
python scripts/linux_lab.py --lose-response dump --output lab-results/new-dump-loss
python scripts/linux_lab.py --lose-response restore --output lab-results/new-restore-loss
python scripts/linux_lab.py --lose-response transfer --output lab-results/new-transfer-loss
```

Native-image qualification, aggregate disk quotas, complete operator recovery,
other real-runtime response-loss boundaries, representative load and soak,
independent runbook testing, and release freeze remain open. Live AWS acceptance
follows those gates; no AWS resources were created by this work.
