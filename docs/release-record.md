# V2 release record

**Status: draft, not frozen.** This is the CP5 packet: what the release covers,
what it leaves out, and what is still missing. Progress and evidence stay in the
[completion tracker](mvp-completion-checkpoints.md).

## Scope

One controller running CPU batch jobs on the qualified worker profile (x86-64,
one pinned Python, kernel and CRIU, 1 GiB and 8,192 files of workload storage),
as defined in the [product requirements](product-requirements.md).

## Scenario decisions

| Scenario | Decision |
|---|---|
| S16: an emergency replaces a voluntary move before fencing | **Included.** Implemented and covered by local regression tests. Uncertain cases stop for an operator |
| S07: conflicting ownership | Included. The refusal to choose is unit-tested; the live drill is part of CP6 |
| S13: unclear fencing results | Included. The refusal is unit-tested; the step-by-step drill is part of CP6 |
| S24: KMS access denied | **Not proven.** No test shows that a denied key stops a move early. Required in CP6 |
| S25: home-region outage | Accepted limitation ([ADR-020](adr/ADR-020-cpr-ha.md)): no new decisions until the region returns |

## Known exclusions

- **Costs not in the savings estimate:** S3 request and KMS charges, older
  retained checkpoint versions, and a comparison with on-demand prices. Do not
  present estimated savings as billed savings.
- **Prices** come from operator-supplied values with a written source, not a
  versioned price feed.
- **Risk inputs are assumptions.** See the
  [risk assumptions](mvp-completion-checkpoints.md#cp4-risk-input-assumptions-2026-12-30).
- **Nothing has run on AWS.** Permissions, launch times, real interruptions,
  billing and teardown are all CP6.

## Before the freeze

- [ ] 24-hour soak passes on the frozen code.
- [ ] These earlier passes are repeated on the frozen code, or the difference is
  reviewed and accepted here. Each ran on older code:
  - [ ] Light payback profile (11 December, about 1.2 h)
  - [ ] 64 MiB payback profile (21 December, about 3.3 h)
  - [ ] Ten-job dispatch (23 December, about 40 min)
  - [ ] CP1–CP3 native checks (1 December)
- [ ] CPU-heavy payback profile still applies. It ran on `7d5b9b6`; repeat it if
  `orchestrator/`, `storage/`, `worker/` or `checkpoint/` changes after that.
- [ ] CI passes on the frozen commit.
- [ ] The manifest from `python scripts/release_manifest.py` is archived with a
  clean working tree, together with `requirements-dev-linux.lock`,
  `requirements.txt` and `infra/aws/.terraform.lock.hcl`.
- [ ] An independent operator follows [operating the pilot](operating-the-pilot.md),
  including [rollback](operating-the-pilot.md#rollback).

| Frozen release | Value |
|---|---|
| Commit and tag | _to fill in_ |
| Source digest | _to fill in_ |
| Worker control digest | _to fill in_ |
| Independent operator and date | _to fill in_ |

## AWS test settings

Needed before CP6. Keep the account ID out of this public file if you prefer,
and record where it is kept instead.

| Setting | Value |
|---|---|
| Account | _to fill in_ |
| Controller home region | _to fill in_ |
| Two worker regions | _to fill in_ |
| Allowed instance types | _to fill in_ |
| Maximum instances | _to fill in_ |
| Spending limit | _to fill in_ |
| End date | _to fill in_ |
| Teardown owner | _to fill in_ |

The tests to run are in the
[AWS acceptance matrix](mvp-and-product-roadmap.md#m5-live-aws-acceptance-matrix).
