# CP1–CP3 local acceptance — 2026-12-01

Final evidence review: 2026-12-02. Recorded acceptance results are unchanged.

This record covers the bounded, operator-managed CPU batch MVP. Live AWS is
**NOT_RUN** and remains CP6, after performance/endurance and release freeze.
The earlier WSL evidence remains historical; this qualification uses a native
Ubuntu guest under local KVM. Source changes are uncommitted.

**CP1, CP2 and CP3 passed. MVP acceptance is 80%; 20% remains.** CP4
performance/endurance and CP5 release freeze precede the final CP6 AWS tests.
The [machine-readable summary](acceptance/cp1-cp3-2026-12-01.json) records exact
evidence hashes, binary hashes, dependency versions and all eight fault outcomes.

## Implementation

- **CP1:** the fixed workload UID 62000 has a kernel ext4 user quota of **1 GiB
  and 8,192 inodes**, across the root filesystem, including `/tmp` and `/var/tmp`.
  The workspace must use the same quota-enabled device. Launch, restore and
  readiness fail closed if limits or filesystem requirements are absent.
  Admission reserves **1 GiB and 1,024 free inodes beyond the workload's remaining
  quota**. The 64 MiB hard per-file and 256-open-file limits remain in force.
- Root-owned control journals are outside the workload UID quota. The launcher
  preallocates a **64 KiB root-owned completion file** and passes its descriptor
  to the unprivileged runner. Exhausted workload bytes/inodes therefore do not
  prevent a failure receipt. CRIU appstate now carries that file and its original
  ownership. Startup failures also use the reserved descriptor.
- `/dev/shm`, `/dev/mqueue` and `/run/lock` deny the workload UID, preventing
  those separate filesystems from bypassing the disk quota. IPv4/IPv6 egress
  rules and the existing root-owned control tree remain mandatory.
- **CP2:** a lost source-termination response proceeds only after an explicit
  process-identity-bound death proof; it never resends the terminate command.
  A lost activation response is resolved by a fresh matching heartbeat or
  terminal receipt. Unproven outcomes remain gated.
- CLI recovery uncovered a plan-integrity bug: Dynamo persistence converts
  integral floats to integers. Plan hashes now normalize numbers through the
  same encoding before hashing. Changes to actual plan values still fail
  integrity checks. **Bake a new candidate; do not hot-update a controller with
  active plans created using the previous hash representation.**

## Qualification scope

The CLI subprocess journey suite covers admission, pending status, unavailable
results, successful completion, failure, cancellation before provisioning and
after launch, terminal status, verified stdout download, tampered-result
rejection without replacing the destination, and idempotent cancellation after
termination. Stores and cloud effects use local HTTP emulators; the production
lifecycle/results code is exercised, but this is not deployed AWS evidence.

One workload/runtime pair is declared for the initial MVP qualification:

| Component | Pinned profile |
|---|---|
| Workload | `examples/mvp-cpu-fixture.py`; deterministic CPU fixture, 500 ticks |
| Expected result | tick 500; accumulator 703365528; interrupted false |
| Workload SHA-256 | `f6855b3f989ab77497045af78e6bfc400fa9c95ab5e46e1ec7d76bc8d2a1b0a1` |
| Architecture/kernel | x86-64; native `5.15.0-203-generic` |
| Python | 3.10.12 |
| libc | Ubuntu glibc 2.35-0ubuntu3.15 |
| CRIU | 4.2; SHA-256 `4fa118db7dc6b794786cac9a96c644fd460cf6ceadb2761097c51260840db6bb` |
| Base cloud image | Ubuntu Jammy amd64; SHA-256 `77d19e53656f87c95f1f6c6be59c789083b3f77fa08f9d88011ee04085c61f87` |
| Dependencies | `requirements-dev-linux.lock`, installed into a fresh native environment |
| Control + workload policy | `sha256:375390c64102b26a5b189d97d176b4c9cb8c95e4ae378478892dbb8926256283` |

The bytes/inodes exhaustion variants have their own workload and control-policy
digests in their evidence. They are fault fixtures, not additional supported
customer workload profiles. Arbitrary open files, network sockets, GPU jobs,
external side effects, larger resource budgets and other runtime pairs require
separate qualification. The fixture proves correctness, not representative
customer economics or the CP4 performance target.

The CLI is a real subprocess; job, plan, operation, checkpoint and audit stores
use loopback HTTP emulators. The production migration/recovery/lifecycle code
controls real processes through pinned SSH in separate PID/mount namespaces.
UID, quota, control-file denial, temporary-filesystem denial and actual loopback
connection denial are checked on source and restored target. Worker retirement
here verifies local process death; it is not EC2 termination evidence. Metadata,
IAM/KMS, actual cloud leases and instance cleanup remain in final AWS acceptance.

## Evidence and exit gates

Evidence is retained under `lab-results/native-cp1-cp3/` (ignored by Git).
Every run includes the kernel/runtime/control/workload hashes, worker receipts,
CRIU logs, ownership checks and CLI output. Report files must be read together
with the run evidence; an interrupted or empty file is not a pass.

| Gate | Recorded evidence | Status |
|---|---|---|
| CP1 byte/inode exhaustion and cleanup | `cp1-storage/quota.json`: real EDQUOT, reserved receipt, reclaimed allocation; real checkpoint ENOSPC rejected before dump | PASS |
| CP1 limits after CRIU restore | `cp1-storage/restore-bytes/` and `restore-inodes/`: target epoch 1 FAILED receipt after actual quota exhaustion | PASS |
| CP2 operator recovery | `cp2-recovery/`: resume-source, finalize-target, fail; stale request rejection; post-fence rollback refusal; no datastore hand edits | PASS |
| CP2 response-loss matrix | `cp2-faults-final/` plus corrected `cp2-cleanup-complete/` and bounded-probe `cp2-fence-bounded-final/`: 8/8 boundaries, one effect invocation per injected loss | PASS |
| CP3 repeated native qualification | `cp3-runtime-final/ten-runs/`: 10/10 migrations with final result, lifecycle completion and ownership checks; one control/workload digest pair | PASS |
| Native regression checks | `cp1-native-regressions.xml`: 28 passed | PASS |
| Full regression suite | `lab-results/cp1-cp3-final-suite.xml`: 465 passed, 13 platform skips; includes 18/18 coordinator crash cases | PASS |
| Final bounded fence probe | `lab-results/cp2-final-proof-regressions.log`: 43 affected regressions; native fence-loss drill rerun | PASS |
| Quota persistence across boot | `quota-after-reboot.json`: hard byte/inode limits unchanged, usage reclaimed to zero, without reapplying configuration | PASS |

The first cleanup runs exposed missing `StateIndex` and completion bookkeeping
in the test harness. The corrected harness uses the production plan-outcome
helper and maintenance code; the final cleanup run proves receipt-based retry.
Earlier failed or interrupted directories are retained for diagnostics and are
excluded from the passing evidence manifest. No production authorization or
quota condition was weakened to make a test pass. New-module lint and diff
checks pass; repository-wide lint still has pre-existing findings.

## Reproduce locally

Use a disposable native Linux VM, never an active worker or the host root disk.
The local harness requires root, KVM, QEMU, cloud-localds, SSH, quota tools and
the pinned CRIU binary. `scripts/native_vm.py` verifies the supplied base-image
checksum and creates an overlay; `--resume` reopens that overlay. The guest has
only localhost-forwarded key-based SSH; no host directories or credentials are
mounted. Stop it cleanly after collecting evidence.

`scripts/native_guest.py push` copies an explicit source allowlist, verifies and
copies the pinned CRIU binary, sets up persistent guest quotas, and installs the
Linux lock into a fresh environment. Use `push --code-only` only for an already
prepared guest. `scripts/prepare_native_guest.sh` refuses non-KVM environments;
it is a disposable guest provisioning helper, not worker boot-time remediation.

Inside the guest, from `/root/project`:

```sh
.venv-native/bin/python scripts/qualify_mvp_checkpoints.py --phase storage --output lab-results/new-storage
.venv-native/bin/python scripts/qualify_mvp_checkpoints.py --phase recovery --output lab-results/new-recovery
.venv-native/bin/python scripts/qualify_mvp_checkpoints.py --phase faults --output lab-results/new-faults
.venv-native/bin/python scripts/qualify_mvp_checkpoints.py --phase runtime --output lab-results/new-runtime
```

Each output directory must be new. The matrix is sequential because source and
target intentionally share one fixed workload UID and guest quota. It flushes
evidence after every case. Copy results back with `scripts/native_guest.py pull`.
On a new worker image, enable user quotas persistently during image baking and
include the matching kernel quota module. Worker bootstrap applies the fixed UID
limits and fails if the baked filesystem cannot enforce them; it never changes
live filesystem features to hide an incompatible image.
