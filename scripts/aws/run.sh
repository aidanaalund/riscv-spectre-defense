#!/usr/bin/env bash
set -uo pipefail
cd "$(dirname "$0")/../.."

SIZE="${SIZE:-test}"
CORES="${CORES:-boom p870}"
DEFENSES="${DEFENSES:-baseline naive fence spt dom dom_vp50 dom_vp100 dom_lvp}"
PREFETCH_SWEEP="${PREFETCH_SWEEP:-1}"
PREFETCH_BENCHES="${PREFETCH_BENCHES:-505.mcf_r 519.lbm_r 557.xz_r}"
POC="${POC:-1}"
SHUTDOWN="${SHUTDOWN:-0}"
ONLY="${ONLY:-}"
only_arg=${ONLY:+--only $ONLY}

cpus=$(nproc)
mem_gb=$(awk '/MemTotal/{print int($2/1048576)}' /proc/meminfo)
auto=$(( cpus - 1 < mem_gb * 10 / 16 ? cpus - 1 : mem_gb * 10 / 16 ))
JOBS="${JOBS:-$(( auto > 0 ? auto : 1 ))}"

DOCKER=(docker)
docker info >/dev/null 2>&1 || DOCKER=(sudo docker)
mkdir -p work/aws
LOG=work/aws/run.log
SUMMARY=work/aws/summary.txt
: > "$SUMMARY"

in_container() {
    "${DOCKER[@]}" run --rm -v "$PWD":/work/repo -w /work/repo riscv-spectre-dev bash -lc "$1"
}

step() {
    echo "== $(date -u +%FT%TZ) $1" | tee -a "$LOG" "$SUMMARY"
    in_container "$2" 2>&1 | tee -a "$LOG" | sed -n '/=== /,$p' >> "$SUMMARY"
}

echo "jobs=$JOBS cpus=$cpus mem=${mem_gb}GiB size=$SIZE cores='$CORES' defenses='$DEFENSES'" | tee -a "$LOG" "$SUMMARY"
start=$(date +%s)

step "SPEC matrix" "python3 scripts/run_experiment.py --suite spec --size $SIZE \
    --cores $CORES --defenses $DEFENSES --jobs $JOBS $only_arg"

if [ "$PREFETCH_SWEEP" = 1 ]; then
    step "P870 prefetcher sensitivity (stride-bop)" "python3 scripts/run_experiment.py \
        --suite spec --size $SIZE --cores p870 --prefetch stride-bop \
        --defenses $DEFENSES --only ${ONLY:-$PREFETCH_BENCHES} --jobs $JOBS"
fi

if [ "$POC" = 1 ]; then
    poc_defs="baseline lfence $(tr ' ' '\n' <<< "$DEFENSES" | grep -vxE 'baseline|lfence' | xargs)"
    step "PoC security matrix" "python3 scripts/run_experiment.py --suite poc \
        --cores $CORES --defenses $poc_defs --jobs $JOBS"
fi

echo "== done in $(( ($(date +%s) - start) / 60 )) min" | tee -a "$LOG" "$SUMMARY"
find results -name stats.txt -o -name sim.out > work/aws/files.txt
tar -czf "work/aws/results-$SIZE.tar.gz" results/results.json -T work/aws/files.txt \
    "$LOG" "$SUMMARY"
echo "packed work/aws/results-$SIZE.tar.gz" | tee -a "$LOG"

if [ "$SHUTDOWN" = 1 ]; then
    sudo shutdown -h +2 "spectre matrix finished"
fi
