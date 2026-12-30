# Curated acceptance evidence

`lab-results/` is gitignored because full runs hold large archives, guest
images and per-pair workload directories. This folder keeps the small summary
files that the [checkpoint tracker](../../mvp-completion-checkpoints.md) cites,
so its evidence links work on a clean checkout.

Each file is an unmodified copy of `lab-results/<same path>`. The original run
directories remain the raw source; when a run is repeated, copy its new summary
here and update the tracker link rather than editing these files.

| Folder | Run | Contents |
|---|---|---|
| `cp4-20261205/` | First CP4 run on the Ubuntu QEMU guest | Paired benchmark, dispatch, default-margin emergency drill, risk tests |
| `cp4-retest-20261205/` | CP4 retest | One migration pair log |
| `cp4-qualified-20261205/` | CP4 rerun with measured phases and SSH reuse | Paired benchmark, dispatch, emergency drill, risk tests |
| `cp4-s16/` | CP4 native matrix at `f45aec4` | Matrix log and analysis, codec probe, offline Advisor replay, `evidence.json`, and the partial 20-pair 64 MiB rerun (`extended-v2/resident64-short/benchmark.json`) |
| `cp4-current-20261210/` | CP4 payback rule, light profile | 25-pair report (`payback-20261211/light-80s/benchmark.json`) |
| `cp4-long-20261221/` | CP4 payback rule, 64 MiB at 8,000 ticks | Passing 25-pair report and the failed first attempt |
| `cp4-dispatch-20261223/` | CP4 native ten-job dispatch | Passing ten-round report |
| `cp4-cpu-20261230/` | CP4 payback rule, CPU-heavy at 3,000 ticks | Passing 25-pair report |
| `cp4-risk-20261230/` | Risk-assumption sensitivity on the ADR-026 model | Output of `scripts/risk_sensitivity.py`; no `lab-results/` copy |
| `v2-stabilization-20261207/` | V2 stabilization at `f45aec4` | Non-root suite, service lab, Terraform/Checkov and dispatch summary |
| `v2-s16-20261207/` | S16 regression run | Summary |
