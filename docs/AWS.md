# Running the experiment matrix on EC2

The SPEC checkpoints are taken once on a laptop (`make spec-checkpoints`). An
EC2 instance then only restores them and runs the core × defense matrix,
which parallelizes perfectly. One full run of the `test` matrix:

| | |
| --- | --- |
| Work | 57 SimPoint regions × 2 cores × 8 defenses, plus a P870 prefetcher sensitivity set (mcf, lbm, xz) and the PoC security matrix |
| CPU time | ~30–35 CPU-hours (measured locally: ~0.6 CPU-h per core × defense for the measured region, about 2× with warmup and restore) |
| Instance | `c7a.16xlarge`: 64 vCPU (64 physical cores), 128 GiB |
| Wall time | ~20 min setup + ~40 min running |
| Cost | ~$4–5 on-demand at about $3.30/h (check current pricing for your region); 50–70% less on Spot |

The $100 credit covers roughly 20 such runs, or a few runs at 100M-instruction
regions (about 6× the work) once we decide on that.

## Running on a Mac instead

An Apple Silicon Mac with Docker Desktop runs the same scripts, natively (the
gem5 base image has an arm64 build). Expect about 3–4 hours on an M4 Pro.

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

## Before the first run (one time)

1. **vCPU quota.** New accounts often cannot start a 64-vCPU instance. In
   *Service Quotas → Amazon EC2*, request at least 64 for **Running On-Demand
   Standard (A, C, D, H, I, M, R, T, Z) instances**, and the same for **All
   Standard Spot Instance Requests** if you want Spot. Approval can take hours
   or days.
2. **Billing alarm.** In *Billing → Budgets*, add a budget with alerts at $25
   and $50. An instance someone forgot to shut off costs about $80 per day.
3. **Credit terms.** In *Billing → Credits*, check the expiry date and which
   services the credit covers.
4. **Key pair.** In *EC2 → Key Pairs*, create one and keep the `.pem` file
   (`chmod 400`).

## Launching

Use the *EC2 → Launch instance* console:

- **AMI:** Ubuntu Server 24.04 LTS, x86_64
- **Instance type:** `c7a.16xlarge`. `c7a.8xlarge` also works: about twice as
  slow, at half the hourly price.
- **Storage:** 60 GiB gp3. That covers the bundle, the gem5 build, the Docker
  image and the results.
- **Security group:** SSH (22) from *My IP* only
- **Purchasing option (optional):** Spot. If it is interrupted, rerun
  `run.sh`; it redoes the matrix from the start.

The login user is `ubuntu`. Note the public IP.

## Running

From your laptop, in the repo:

```sh
make aws-bundle                                    # ~1 min, ~900 MB
make aws-upload AWS_HOST=ubuntu@<ip> AWS_KEY=~/.ssh/<key>.pem
ssh -i ~/.ssh/<key>.pem ubuntu@<ip>
```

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

## Getting results back

From your laptop (the instance must be running, so start it again if
`SHUTDOWN=1` stopped it):

```sh
make aws-fetch AWS_HOST=ubuntu@<ip> AWS_KEY=~/.ssh/<key>.pem
make plot
```

`aws-fetch` copies your current `results/results.json` to
`results/results.local-<date>.json` first. The bundle carried your
`results.json` to the instance and the instance only added to it, so the
fetched file is a superset. The exception is runs you did locally after
`make aws-bundle`; those are only in the backup.

## When you're done: terminate

**Terminate** the instance (*Instance state → Terminate*), don't just stop it.
A stopped instance still bills for its 60 GiB volume. Terminating also deletes
the SPEC data on it.

## SPEC licensing

The bundle contains SPEC CPU2017 inputs and binaries built from licensed
sources. Keep everything on your own private instance. Do not make an AMI or
snapshot public, do not put the bundle in a public S3 bucket, and terminate
the instance afterwards. Check that UT's SPEC license covers use on a cloud
machine.
