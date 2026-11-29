#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
SIZE="${SIZE:-test}"
OUT="${OUT:-work/aws/riscv-spectre-$SIZE.tar.gz}"
WITH_PERIODIC="${WITH_PERIODIC:-0}"

[ -f "work/spec/$SIZE/519.lbm_r/regions.json" ] || {
    echo "no checkpoints for SIZE=$SIZE; run make spec-checkpoints first" >&2; exit 1; }

excludes=(--exclude=gem5/build --exclude=gem5/.git --exclude='*/__pycache__'
          --exclude="work/spec/$SIZE/*/inv*/count" --exclude="work/spec/$SIZE/*/inv*/ckpt-run"
          --exclude="work/spec/$SIZE/*/inv*/simpoint")
[ "$WITH_PERIODIC" = 1 ] || excludes+=(--exclude="work/spec/$SIZE/*/inv*/periodic")

paths=(Makefile README.md configs scripts docker docs gem5 benchmarks/bin
       benchmarks/build_benchmarks.sh benchmarks/custom benchmarks/spectre_poc
       benchmarks/riscv_asm.h benchmarks/color.h benchmarks/spec2017/MANIFEST.json
       "work/spec/$SIZE")
[ -f results/results.json ] && paths+=(results/results.json)

mkdir -p "$(dirname "$OUT")"
tar -czf "$OUT" "${excludes[@]}" "${paths[@]}"
shasum -a 256 "$OUT" | tee "$OUT.sha256"
du -h "$OUT"
