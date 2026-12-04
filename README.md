# RISC-V Spectre Defense Project

## Authors: Aidan Aalund, Logan Bristol, Andres Wearden

## Description

This repository contains source code for our course project for **ECE 382N-Sec: Security at the HW/SW Interface** (taught by Dr. Neil Zhao). The project aims to review defenses to Spectre-class vulnerabilities for common research and commercial RISC-V microprocessors. SonicBOOM (Zhao et al.) and the SiFive P870 (SiFive, Inc.) were selected as representative examples. Within the gem5 microarchitectural simulator, two configurations for `o3cpu` are created to model the processors from publicly available documentation. We implement RISC-V versions of x86-64 Spectre defenses such as the `lfence` instruction, [speculative privacy tracking](https://github.com/FPSG-UIUC/SPT) (SPT) (Choudhary et al.), and [Delay on Miss + Value Prediction](https://dl.acm.org/doi/10.1145/3307650.3322216) (Sakalis et al.). Benchmarks will validate functionality and performance in application-level scenarios.

## How to use

Everything runs inside the project's Docker image (required, see `docker/README.md`). 
`make help` lists every target.

```sh
make docker-build     # once: build the toolchain image
make gem5             # build gem5 into gem5/build (incremental)
make benchmarks       # cross-compile the PoCs and SPEC CPU2017

make poc              # security:    every defense vs. the Spectre PoCs
make spec-count spec-checkpoints   # SPEC checkpoints (once)
make perf             # performance: every defense x core on SPEC CPU2017
make plot             # figures + tables into results/
```

Overrides: `JOBS=4`, `CORES="boom p870"`, `SIZE=train`, `REGIONS=4`,
`DOCKER=0` (run when you are already inside the container).

## Defenses

| `--defense` | Kind | What it does |
| --- | --- | --- |
| `baseline` | — | Undefended core. |
| `lfence` | software | Our custom-0 `spec.fence` barrier placed after the bounds check. Needs a recompiled binary, so it is used for the PoCs only. |
| `fence` | hardware | Delays **every** load/store until no older branch is unresolved. Models "lfence after every branch" on unmodified binaries, so it is the fence data point for SPEC. |
| `spt` | hardware | Speculative Privacy Tracking: delays only accesses whose **address depends on a secret**, and declassifies values as they become safe. |

`spt` accepts the original artifact's knobs: `--spt-untaint
{none,fwd,bwd,ideal}`, `--spt-threat-model {spectre,futuristic}`,
`--spt-untaint-width N`, `--spt-no-implicit`. See
`docs/spectre-defense-port-plan.md` for the port's design and what is still
outstanding (Delay-on-Miss + Value Prediction).

### Benchmarks

The Spectre PoCs live in `benchmarks/spectre_poc/` and are built by
`make benchmarks`:

- `spectre_v1_rv.c` — Spectre v1 (bounds-check bypass): mistrains a
  **conditional** branch. `spectre_rand` is its LTAGE-resistant variant.
- `spectre_v2_rv.c` — Spectre v2 (branch target injection): mistrains an
  **indirect** branch (`jalr` through a poisoned function pointer) so a gadget
  runs as the mispredicted call target. Same Flush+Reload channel and output
  format as v1, so `make poc` scores it the same way. Use the randomized
  `spectre_v2_rand` build — periodic `spectre_v2` does not reliably mispredict
  the indirect target in this model (0/8), while `spectre_v2_rand` leaks 8/8.
  Measured results (`spectre_v2_rand`, BOOM and P870): **baseline 8/8, SPT /
  DoM / DoM+VP 0/8** (the load-gating defenses block it with no new mechanism),
  but **lfence 8/8** — `spec.fence` is a v1 barrier and does *not* stop
  branch-target injection (real v2 software mitigation is retpoline/IBRS, not
  modeled). v2 adds **no** SPEC runs (security suite only).
- `cross_core_spectre_v1.c` — 2-core variant (currently backlogged under SE mode).

SPEC CPU2017 is licensed software and is **not** in this repo. Copy each
benchmark directory from a SPEC install verbatim
(`cp -r $SPEC/benchspec/CPU/505.mcf_r benchmarks/spec2017/`) for the
benchmarks listed in `benchmarks/spec2017/MANIFEST.json`. Sources, compiler
flags and command lines are read from each benchmark's own `Spec/object.pm`.

SPEC runs are too long to simulate in detail end to end, so performance
numbers come from checkpointed regions:

```sh
make spec-build                  # cross-compile (also part of `make benchmarks`)
make spec-count       SIZE=test  # atomic run to completion: inst counts + SimPoint BBVs
make spec-simpoints  SIZE=test  # SimPoint 3.2 clustering (optional preview)
make spec-checkpoints SIZE=test  # one checkpoint per SimPoint
make spec-status      SIZE=test  # what is counted / checkpointed
make perf             SIZE=test  # restore each region on every core x defense
```

Each region restores an atomic-CPU checkpoint into the O3 core, runs
`WARMUP` instructions (default 20M), resets the statistics and measures
`MEASURE` instructions (default 100M). Regions are SimPoints: SimPoint 3.2
(`simpoint/`, built by `make simpoint`) clusters each invocation's basic
block vectors into at most `MAXK` (default 15) representative intervals per
benchmark, weighted by cluster size and invocation length. `METHOD=systematic`
instead spreads `REGIONS` evenly spaced, equally weighted regions. A
benchmark's IPC is the inverse of its weighted mean CPI. Checkpoints are taken once and shared by
both cores and every defense. Intermediate files live in `work/spec/`.

The full matrix takes about 30–35 CPU-hours, so it is meant to run on a large EC2
instance: `make aws-bundle` packs the code, binaries and checkpoints, and
[docs/AWS.md](docs/AWS.md) walks through launching, running and fetching results.
