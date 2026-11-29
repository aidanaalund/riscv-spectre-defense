#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."

if ! command -v docker >/dev/null; then
    if [ "$(uname -s)" = Linux ]; then
        sudo apt-get update
        sudo apt-get install -y docker.io
        sudo usermod -aG docker "$USER"
    else
        echo "install Docker Desktop first" >&2
        exit 1
    fi
fi
. scripts/aws/env.sh

"${DOCKER[@]}" build -t riscv-spectre-dev \
    --build-arg UID="$(id -u)" --build-arg GID="$(id -g)" docker/

in_container() {
    "${DOCKER[@]}" run --rm -v "$PWD":/work/repo -w /work/repo riscv-spectre-dev bash -lc "$1"
}

in_container "JOBS=${JOBS:-$CPUS} docker/build-gem5.sh"

in_container 'gem5/build/RISCV/gem5.opt -d work/aws/regression configs/riscv/o3_cpu.py \
    --cmd benchmarks/bin/spectre_v1_rv > work/aws/regression.out 2>&1'
cycles=$(awk '/^system.cpu.numCycles/{print $2}' work/aws/regression/stats.txt)
leak=$(grep -o "Accuracy : [0-9]*/[0-9]*" work/aws/regression.out || true)
if [ "$cycles" = 6043347 ] && [ "$leak" = "Accuracy : 8/8" ]; then
    echo "regression OK: $cycles cycles, $leak bytes"
else
    echo "REGRESSION FAILED: $cycles cycles (want 6043347), '$leak' (want 8/8)" >&2
    exit 1
fi
