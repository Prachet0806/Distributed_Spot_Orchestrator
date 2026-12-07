# Local CRIU qualification — 2026-11-25

Historical WSL record. [CP1–CP3 native qualification, 2026-12-01](cp1-cp3-local-acceptance.md)
now adds ten hardened native migrations for the pinned fixture, aggregate
quotas and actual UID/filesystem/network checks. AWS acceptance remains unrun.

The original F07 crash was reproduced using CRIU 3.16.1 on Ubuntu 22.04,
glibc 2.35 and WSL2 kernel `6.6.87.2-microsoft-standard-WSL2`. Dump/transfer
passed, restore died with SIGSEGV, and the original source resumed safely.

Disabling glibc restartable sequences for the CRIU executable experimentally
removed that crash. This agrees with the upstream diagnosis for
[CRIU 3.16 and restartable sequences](https://github.com/containerd/containerd/issues/9018).
The shipped fix uses CRIU **4.2**, without the diagnostic environment override.
The wrapper, boot scripts and readiness probe reject other versions. A version
match is necessary but does not replace image/control digest qualification.

Repeated real migrations exposed a second defect: checkpointing during an
atomic progress write left an open `.progress-*.tmp` file absent on the target.
The wrapper now captures the recognized progress, heartbeat, READY and
completion temporary files while the source is stopped, then restores their
original ownership/modes before CRIU restore. Arbitrary workload files remain
outside this bounded filesystem contract and require separate qualification.

The lab also compared a raw tick count with normalized progress. It now uses
the production snapshot units. A fast completion is accepted only after
checking the completion identity and exact deterministic result.

## Runtime and repeatable commands

Observed runtime: Python 3.10.12, CRIU 4.2, glibc 2.35-0ubuntu3.15,
x86-64 WSL2 kernel above. CRIU binary SHA-256:
`4fa118db7dc6b794786cac9a96c644fd460cf6ceadb2761097c51260840db6bb`.
The build omits optional nftables/GnuTLS/GPU support. No network-connected or
GPU workload is qualified by this result.

`scripts/build_criu.sh NEW_DIRECTORY` downloads the pinned upstream archive,
verifies its SHA-256 and builds without replacing a system executable. Build
dependencies are listed in the script. Install the reviewed binary when baking
a fresh worker image; never replace a live worker's control/runtime tree.

From a Linux-root project environment:

```text
python scripts/qualify_linux.py --runs 10 --output lab-results/new-qualification
python -m pytest tests/test_checkpoint_permissions.py tests/test_workload_launcher.py -q
python scripts/run_local_lab.py --mode services --output lab-results/new-services
python scripts/release_manifest.py
```

The repeat harness fails on any nonzero lab exit or missing final-equivalence
proof and refuses to overwrite prior run evidence. Each run records runtime
and control hashes, containment checks, source death, target epoch, exact
result, completion receipt and full CRIU dump/restore logs. The fixture's
expected result is tick 500, accumulator 703365528, interrupted false.

## Evidence boundaries

**Final result: 11/11 real migrations passed on the same final control digest**
`sha256:a78674fc158032c74bd89f65f1587a5dc9236bd336fc548e2205b89d2e620914`.
These are fixed-batch runs 02–10 plus both final-extra runs. Fixed-batch run 01
also passed but used the preceding control digest and is excluded from 11/11.
Each final run completed with the expected result, target epoch 1 and source
process dead. Service integration: 13 passed. After the final changes, focused
application checks: 56 passed, 8 platform skips; Linux-root checks: 15 passed.

These are real CRIU processes in isolated PID/mount namespaces using pinned
SSH keys. Storage uses a filesystem adapter; provisioning is local; the lab
uses the explicit local worker identity. This does **not** prove EC2 boot,
production UID/egress isolation end to end, deployed IAM/KMS, source-instance
retirement, cross-region operation, economics or native AMI compatibility.
The short fixture is a correctness test, not a representative overhead test.

The full application suite passed 433 tests (3 platform skips) in 118.97s.
Linux-root focused tests passed 15 tests, including incompatible-version
rejection, atomic-file capture and ownership restoration. Service integration
evidence is under `lab-results/services-20261125`.

Raw baseline/diagnostic evidence remains under `lab-results/criu-baseline-20261125`,
`criu-rseq-diagnostic-20261125`, `criu42-20261125` and
`criu42-qualification-20261125`. These include intentionally retained failures;
do not report those earlier batches as passed. Final fixed-run batches are
`criu42-fixed-20261125` and `criu42-final-extra-20261125`.

See the [MVP roadmap](mvp-and-product-roadmap.md) for remaining acceptance work.
**Live AWS testing is CP6/M5, the final MVP step, and remains NOT_RUN.**
