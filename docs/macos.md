# Running on a Mac

An Apple Silicon Mac with Docker Desktop runs the same scripts, natively (the
gem5 base image has an arm64 build). Expect about 3–4 hours. The scripts are called aws because of old code.

1. Docker Desktop → *Settings → Resources*: give it all CPUs and about 28 GiB
   of memory on a 36 GiB machine. `run.sh` sizes its parallelism from what
   Docker reports, not from the Mac.
2. Copy `work/aws/riscv-spectre-test.tar.gz` from the machine that made it
   (`scp`, AirDrop or a USB drive) and unpack it:

   ```sh
   mkdir riscv-spectre-defense && tar -xzf riscv-spectre-test.tar.gz -C riscv-spectre-defense
   cd riscv-spectre-defense
   ```

3. Build and check, then run. Keep the Mac awake (`caffeinate -i`) and plugged in:

   ```sh
   scripts/aws/setup.sh
   caffeinate -i scripts/aws/run.sh > run.out 2>&1 &
   tail -f work/aws/run.log
   ```

   The regression check applies here too. If the cycle count differs
   slightly on arm64, stop and tell the others before comparing numbers
   with the Linux runs.
4. Copy `work/aws/results-test.tar.gz` back and unpack it at the root of the
   main repo (`tar -xzf results-test.tar.gz`), after saving your own
   `results/results.json`.

Then on the instance:

```sh
cd riscv-spectre-defense
scripts/aws/setup.sh            # Docker, image, gem5 build, regression check (~20 min)
SHUTDOWN=1 nohup scripts/aws/run.sh > run.out 2>&1 &
tail -f work/aws/run.log        # Ctrl-C stops the tail, not the run
```

`setup.sh` ends with a regression check. The undefended Spectre PoC must take
exactly 6,043,347 cycles and leak 8/8 bytes. If it reports `REGRESSION
FAILED`, stop: the build does not match ours, and its numbers are not
comparable.

`run.sh` takes these environment variables:

| Variable | Default | Meaning |
| --- | --- | --- |
| `CORES` | `boom p870` | core models |
| `DEFENSES` | `baseline naive fence spt dom dom_vp50 dom_vp100 dom_lvp` | defenses (names from `scripts/run_experiment.py`) |
| `PREFETCH_SWEEP` | `1` | also run P870 with the `stride-bop` prefetcher on `PREFETCH_BENCHES` |
| `POC` | `1` | also run the PoC security matrix |
| `ONLY` | empty | restrict to matching regions, e.g. `ONLY=519.lbm_r.r6` for a smoke test |
| `JOBS` | min(cores − 1, 0.625 × GiB) | parallel gem5 runs |
| `SHUTDOWN` | `0` | `1` powers the instance off two minutes after finishing |

It writes the tables to `work/aws/summary.txt`. It packs `results.json` with
every run's `stats.txt` and `sim.out` into `work/aws/results-test.tar.gz`.