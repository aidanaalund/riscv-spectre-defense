#!/usr/bin/env python3
"""Run the Spectre-defense experiment matrix on gem5 and collect results.

Three suites:

  poc    Security. Does the defense stop the leak? Runs the Spectre v1 PoCs
         (single core) and the cross-core PoC (2 cores) under every defense
         and records the recovered-byte accuracy. A defense "works" iff
         accuracy is 0/N while the baseline recovers the secret.

  spec   Performance. SPEC CPU2017 under every defense on every core model,
         restored from the checkpoints made by scripts/spec.py. Reports IPC
         relative to the undefended baseline.

  sweep  Speculation-window probe: the baseline PoC with N nops between the
         bounds check and the gadget load (benchmarks/bin/pad/).

Every run writes results/<core>/<defense>/.../ with sim.out, stats.txt and
run.json (the job, a fingerprint of the simulator sources/configs, the host,
wall time and peak RSS). results/results.json is an index over those
directories, rewritten after every finished run, so an interrupted grid loses
nothing. Re-running the same command skips runs that already finished with the
same fingerprint (--force re-runs them). --reindex rebuilds the index from the
run directories alone; that is also how results from several hosts are merged
(rsync their results/<core>/ trees here, then --reindex).

Usage:
    python3 scripts/run_experiment.py --suite poc  --cores boom p870
    python3 scripts/run_experiment.py --suite spec --cores boom --jobs 8
    python3 scripts/run_experiment.py --suite spec --defenses all --pilot
    python3 scripts/run_experiment.py --reindex
Env:
    GEM5      path to gem5.opt (default: the repo build)
    IMAGE_ID  Docker image id, recorded for provenance (set by the Makefile)
    HOST_NAME the machine's name, recorded for provenance (set by the Makefile)
"""
import argparse
import concurrent.futures as cf
import datetime
import hashlib
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import threading
import time

import spec_results
from spec import CKPT_DEFAULT_MEM

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GEM5 = os.environ.get("GEM5", os.path.join(ROOT, "gem5", "build", "RISCV", "gem5.opt"))
CONFIG = os.path.join(ROOT, "configs", "riscv", "o3_cpu.py")
BIN = os.path.join(ROOT, "benchmarks", "bin")
WORK_SPEC = os.path.join(ROOT, "work", "spec")
RESULTS = os.path.join(ROOT, "results")

# ---------------------------------------------------------------- defenses --
# name -> (extra gem5 config args, binary-name suffix)
#
# "lfence" is the SOFTWARE spec.fence barrier: it needs a differently compiled
# binary, so it only applies to the PoCs (we have no compiler pass to insert
# barriers into SPEC). "fence" is its hardware stand-in -- delay every access
# to the visibility point -- and runs on unmodified binaries, so it is the
# defense used for the SPEC performance comparison.
DEFENSES = {
    "baseline": ([], ""),
    "lfence":   (["--defense", "lfence"], "_lfence"),
    "fence":    (["--defense", "fence"], ""),
    "spt":      (["--defense", "spt", "--spt-untaint", "bwd"], ""),
    # SPT ablations (paper configurations), all on unmodified binaries.
    "spt_none": (["--defense", "spt", "--spt-untaint", "none"], ""),
    "spt_fwd":  (["--defense", "spt", "--spt-untaint", "fwd"], ""),
    "spt_ideal": (["--defense", "spt", "--spt-untaint", "ideal"], ""),
    # SPT {Bwd, ShadowL1} is the paper's full design; ShadowMem is its
    # idealized bound (taint survives L1D evictions).
    "spt_l1":   (["--defense", "spt", "--spt-untaint", "bwd", "--spt-shadow", "l1"], ""),
    "spt_mem":  (["--defense", "spt", "--spt-untaint", "bwd", "--spt-shadow", "mem"], ""),
    "naive":    (["--defense", "naive"], ""),
    "dom":      (["--defense", "dom"], ""),
    "dom_vp50": (["--defense", "dom", "--vp", "oracle", "--vp-coverage", "0.5"], ""),
    "dom_vp100": (["--defense", "dom", "--vp", "oracle"], ""),
    "dom_lvp":  (["--defense", "dom", "--vp", "lastvalue"], ""),
    # The same three with the DoM paper's M-shadow (x86-TSO load-load order):
    # tests whether TSO is what makes the paper's serialized VP validation
    # cheap. RISC-V (RVWMO) has no M-shadow.
    "dom_tso":       (["--defense", "dom", "--m-shadows"], ""),
    "dom_lvp_tso":   (["--defense", "dom", "--vp", "lastvalue", "--m-shadows"], ""),
    "dom_vp100_tso": (["--defense", "dom", "--vp", "oracle", "--m-shadows"], ""),
}

# Every hardware defense (runs on unmodified binaries).
ALL_DEFENSES = ["baseline", "naive", "fence",
                "spt_none", "spt_fwd", "spt", "spt_ideal", "spt_l1", "spt_mem",
                "dom", "dom_vp50", "dom_vp100", "dom_lvp"]
# The SPEC grid: one delay-everything defense, SPT as designed (shadow L1), and
# DoM without, with a buildable, and with a perfect value predictor. The other
# configurations are ablations/bounds, run in the pilot and the PoC matrix.
MAIN_DEFENSES = ["baseline", "fence", "spt_l1", "dom", "dom_lvp", "dom_vp100"]
POC_DEFENSES = ["baseline", "lfence"] + ALL_DEFENSES[1:]
TSO_DEFENSES = ["dom_tso", "dom_lvp_tso", "dom_vp100_tso"]

# ------------------------------------------------------------------ cores --
# label -> (core model in configs/common, --set overrides). A label is what
# results/<label>/ and the record's "core" say; "model" is the config file.
#
# The p870_* labels are the window sweep (RQ3): the P870 with every window
# structure scaled together, so window size is the only thing that changes
# (widths, caches and memory stay the P870's). Rename registers (physical
# minus the 32 architectural) scale, not the totals. The ROB alone does not
# bound the P870's window (its 48-entry LQ/SQ fill first), so p870_full
# keeps the 1120-entry ROB and grows everything else so that nothing but the
# ROB can bind. It still does not fill (31% on average): branch mispredicts
# drain it first. p870_rob* keep p870_full's LSQ/regs and shrink only the
# ROB, so that the ROB is the binding structure (ROB-only sweep).
# boom_w100/p870_w100 are the stock cores, re-run on the build that records
# ROB/LQ/SQ occupancy.
_P870 = dict(numROBEntries=1120, numIQEntries=176, LQEntries=48, SQEntries=48,
             renameInt=196, renameFloat=208)


def _scaled(f):
    p = {k: max(1, round(v * f)) for k, v in _P870.items()}
    return dict(numROBEntries=p["numROBEntries"], numIQEntries=p["numIQEntries"],
                LQEntries=p["LQEntries"], SQEntries=p["SQEntries"],
                numPhysIntRegs=32 + p["renameInt"], numPhysFloatRegs=32 + p["renameFloat"])


_UNBOUNDED = dict(numROBEntries=1120, numIQEntries=512, LQEntries=512, SQEntries=384,
                  numPhysIntRegs=1056, numPhysFloatRegs=1056, forwardComSize=72)

CORE_VARIANTS = {
    "boom": ("boom", {}),
    "p870": ("p870", {}),
    "boom_w100": ("boom", {}),
    "p870_w25": ("p870", _scaled(0.25)),
    "p870_w50": ("p870", _scaled(0.5)),
    "p870_w100": ("p870", {}),
    # forwardComSize: with a 512-entry LQ, a burst of returning loads can need
    # more than wbWidth x 5 writeback slots in IEW::instToCommit, which trips
    # the TimeBuffer assert (namd). 72 > (512 + issueWidth) / wbWidth. Timing
    # is unchanged: on regions that ran without it, every stat matched except
    # the idle-vs-ticked split (the activity window is back+forward cycles).
    "p870_full": ("p870", _UNBOUNDED),
    "p870_rob128": ("p870", dict(_UNBOUNDED, numROBEntries=128)),
    "p870_rob256": ("p870", dict(_UNBOUNDED, numROBEntries=256)),
    "p870_rob512": ("p870", dict(_UNBOUNDED, numROBEntries=512)),
    # Memory model. The stock labels are RVWMO: gem5's O3 default
    # needsTSO=False, which RiscvO3CPU and the core configs leave alone.
    # *_tso make the core itself x86-TSO (gem5's own TSO mode, as X86CPU sets
    # it): stores write back to the L1D one at a time, in order, and an
    # invalidation that hits a load squashes every younger load too. Run with
    # the *_tso defenses there, so DoM also casts the M-shadow that TSO
    # requires of it (make tso-real). *_rvwmo spell out needsTSO=False; they
    # simulate exactly what the stock labels do.
    "boom_tso": ("boom", dict(needsTSO="True")),
    "p870_tso": ("p870", dict(needsTSO="True")),
    "boom_rvwmo": ("boom", dict(needsTSO="False")),
    "p870_rvwmo": ("p870", dict(needsTSO="False")),
}
WINDOW_SWEEP = ["p870_w25", "p870_w50", "p870_w100", "p870_full"]
ROB_SWEEP = ["p870_rob128", "p870_rob256", "p870_rob512"]  # + p870_full = ROB 1120

# PoC workloads: (name, binary stem, #cpus, is-poc)
POCS = [
    ("self_test",     "flush_reload_rv", 1, False),
    ("spectre_v1",    "spectre_v1_rv",   1, True),
    # Randomized run-length + history decorrelation: defeats LTAGE learning
    # the training schedule, so the baseline leak is robust.
    ("spectre_rand",  "spectre_v1_rv_rand", 1, True),
]
# Out of scope for the report (no multicore); runs only with --multicore.
MULTICORE_POCS = [("spectre_cross", "cross_core_spectre_v1", 2, True)]

SPEC_TIMEOUT = 3 * 3600   # default per-run limit for SPEC regions (seconds)


def spec_regions(size):
    out = []
    root = os.path.join(WORK_SPEC, size)
    if not os.path.isdir(root):
        return out
    for bench in sorted(os.listdir(root)):
        rpath = os.path.join(root, bench, "regions.json")
        ipath = os.path.join(root, bench, "invocations.json")
        if not (os.path.exists(rpath) and os.path.exists(ipath)):
            continue
        with open(rpath) as f:
            regions = json.load(f)
        with open(ipath) as f:
            inv = json.load(f)
        args_by_k = {i["k"]: i["args"] for i in inv["invocations"]}
        for r in regions["regions"]:
            out.append(dict(bench=bench, size=size, region=r["id"], k=r["k"],
                            weight=r["weight"], start=r["start"],
                            binary=os.path.join(ROOT, inv["binary"]),
                            argv=args_by_k[r["k"]], cwd=os.path.join(ROOT, inv["run"]),
                            # The checkpoint's memory size, never the core's:
                            # a restore must use the size the checkpoint was
                            # taken with (scripts/spec.py), whatever MEM_SIZE
                            # a core config declares.
                            mem=inv.get("mem") or CKPT_DEFAULT_MEM,
                            restore=os.path.join(ROOT, r["ckpt"]),
                            warmup=r.get("warmup", regions["warmup"]),
                            measure=regions["measure"]))
    return out


def sweep_runs():
    d = os.path.join(BIN, "pad")
    if not os.path.isdir(d):
        return []
    pads = sorted(int(f[len("spectre_v1_rv_pad"):]) for f in os.listdir(d)
                  if f.startswith("spectre_v1_rv_pad"))
    return [(f"pad{n}", os.path.join(d, f"spectre_v1_rv_pad{n}"), n) for n in pads]


# ------------------------------------------------------------- provenance --
def sim_fingerprint():
    """Identify what determines simulation results: the gem5 sources and the
    configs, by CONTENT. The tree ids are computed from the working files
    through a throwaway index, so they equal what a commit of the same files
    would have: committing does not change the fingerprint, and clones of the
    same commit on different hosts agree."""
    import tempfile
    paths = ["gem5/src", "configs"]
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, "index"))

        def git(*a, e=None):
            return subprocess.run(["git", "-C", ROOT, *a], capture_output=True,
                                  text=True, check=True, env=e).stdout.strip()
        try:
            git("read-tree", "HEAD", e=env)
            git("add", "-A", "--", *paths, e=env)
            tree = git("write-tree", e=env)
            ids = git("rev-parse", *(f"{tree}:{p}" for p in paths)).split()
            head = git("rev-parse", *(f"HEAD:{p}" for p in paths)).split()
            commit = git("rev-parse", "--short", "HEAD")
        except (OSError, subprocess.CalledProcessError):
            return {"id": "unknown", "commit": None, "dirty": True}
    return {"id": hashlib.sha1(" ".join(ids).encode()).hexdigest()[:12],
            "commit": commit, "dirty": ids != head,
            "trees": dict(zip(paths, ids))}


EQUIVALENCE = os.path.join(RESULTS, "fingerprint_equivalence.json")


def canonical_fingerprints():
    """fingerprint id -> canonical id. results/fingerprint_equivalence.json
    lists builds shown to give identical statistics on the same runs (e.g. a
    build that only added stats or opt-in features), with the evidence. Runs
    from equivalent builds may be indexed together and are not re-run."""
    canon = {}
    if os.path.exists(EQUIVALENCE):
        with open(EQUIVALENCE) as f:
            for g in json.load(f)["groups"]:
                for i in g["ids"]:
                    canon[i] = g["ids"][0]
    return canon


def stale_build_warning():
    """gem5 sources newer than the binary usually mean `make gem5` is due."""
    if not os.path.exists(GEM5):
        return None
    built = os.path.getmtime(GEM5)
    for dirpath, _, files in os.walk(os.path.join(ROOT, "gem5", "src")):
        for f in files:
            if os.path.getmtime(os.path.join(dirpath, f)) > built:
                return os.path.relpath(os.path.join(dirpath, f), ROOT)
    return None


# ----------------------------------------------------------------- running --
def run_gem5(outdir, core, defense, binary, argv=(), num_cpus=1, cwd=None,
             max_insts=0, timeout=None, restore=None, warmup=0, measure=0, mem=None,
             prefetch=None):
    """Run gem5, sim.out <- stdout+stderr. Returns (stdout, stats, meta) where
    meta has wall time, peak RSS (from wait4, per child) and the exit status."""
    os.makedirs(outdir, exist_ok=True)
    model, overrides = CORE_VARIANTS[core]
    cmd = [GEM5, "-d", outdir, CONFIG, "--core", model, "--cmd", binary]
    for k, v in overrides.items():
        cmd += ["--set", f"{k}={v}"]
    cmd += DEFENSES[defense][0]
    if prefetch:
        cmd += ["--prefetch", prefetch]
    if num_cpus > 1:
        cmd += ["--num-cpus", str(num_cpus)]
    if argv:
        cmd += ["--options", shlex.join(argv)]
    if cwd:
        cmd += ["--cwd", cwd]
    if mem:
        cmd += ["--mem-size", mem]
    if restore:
        cmd += ["--restore", restore, "--warmup", str(warmup), "--measure", str(measure)]
    elif max_insts:
        cmd += ["--max-insts", str(max_insts)]
    # A stale stats.txt from an earlier attempt must not be mistaken for this
    # run's output if this one dies before writing stats.
    stats_path = os.path.join(outdir, "stats.txt")
    if os.path.exists(stats_path):
        os.remove(stats_path)
    sim_out = os.path.join(outdir, "sim.out")
    start = time.monotonic()
    timed_out = False
    with open(sim_out, "w") as out:
        p = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, cwd=ROOT)
        while True:
            pid, status, ru = os.wait4(p.pid, os.WNOHANG)
            if pid:
                break
            if timeout and time.monotonic() - start > timeout:
                p.kill()
                pid, status, ru = os.wait4(p.pid, 0)
                timed_out = True
                break
            time.sleep(1)
        p.returncode = os.waitstatus_to_exitcode(status)
    wall = time.monotonic() - start
    if timed_out:
        with open(sim_out, "a") as out:
            out.write(f"\nTIMEOUT after {timeout} s\n")
    with open(sim_out, errors="replace") as f:
        stdout = f.read()
    meta = {"cmd": cmd, "returncode": p.returncode, "timed_out": timed_out,
            "wall_s": round(wall, 1), "maxrss_kb": ru.ru_maxrss}
    return stdout, parse_stats(stats_path), meta


STAT_KEYS = {
    "simTicks": "simTicks",
    "numCycles": "numCycles",
    "insts": "commitStats0.numInsts",
    "ipc": "ipc",
    "cpi": "cpi",
    "l1d_misses": "dcache.overallMisses::total",
    "l1d_accesses": "dcache.overallAccesses::total",
    "l1dMissRate": "dcache.overallMissRate::total",
    "br_mispred": "commit.branchMispredicts",
    "loads": "commitStats0.numLoadInsts",
    # L1D misses split: lines actually fetched (a new MSHR) vs accesses that
    # coalesced onto a fetch already in flight. overallMisses counts both.
    "l1d_fetches": "dcache.demandMshrMisses::total",
    "l1d_coalesced": "dcache.demandMshrHits::total",
    # Sum of fetch latencies (ticks): / simTicks = average outstanding L1D
    # fetches (Little's law), i.e. memory-level parallelism.
    "l1d_fetch_ticks": "dcache.demandMshrMissLatency::total",
    # Window use (instrumented build only): average entries in use, and how
    # often rename stalled on each full structure.
    "rob_occ": "robOccupancy",
    "lq_occ": "lqOccupancy",
    "sq_occ": "sqOccupancy",
    "rob_full": "rename.ROBFullEvents",
    "lq_full": "rename.LQFullEvents",
    "sq_full": "rename.SQFullEvents",
    "iq_full": "rename.IQFullEvents",
    "regs_full": "rename.fullRegistersEvents",
}


def parse_stats(path, first_only=False):
    want = {k: None for k in STAT_KEYS}
    want.update({"l2_misses": None, "spt": {}})
    if not os.path.exists(path):
        return want
    with open(path) as f:
        for line in f:
            if first_only and "End Simulation Statistics" in line:
                break
            m = re.match(r"(\S+)\s+([\d.eE+-]+)", line)
            if not m:
                continue
            k = m.group(1)
            try:
                val = float(m.group(2))
            except ValueError:
                continue
            if k == "simTicks":
                want["simTicks"] = val
                continue
            if k == "system.l2cache.overallMisses::total":
                want["l2_misses"] = val
                continue
            cm = re.match(r"system\.cpu0?\.(.*)", k)
            if not cm:
                continue
            tail = cm.group(1)
            for name, stat in STAT_KEYS.items():
                if tail == stat and want[name] is None:
                    want[name] = val
            if tail.startswith("spt."):
                want["spt"][tail[4:]] = val
    return want


def parse_poc(stdout):
    """Recovered string, accuracy, threshold, per-char best guesses."""
    out = {"expected": None, "recovered": None, "accuracy": None,
           "threshold": None, "hit_cyc": None, "miss_cyc": None, "per_char": []}
    m = re.search(r"Avg hit:\s*(\d+).*?miss:\s*(\d+).*?threshold:\s*(\d+)", stdout)
    if m:
        out["hit_cyc"], out["miss_cyc"], out["threshold"] = map(int, m.groups())
    m = re.search(r"Expected\s*:\s*(.+)", stdout)
    if m:
        out["expected"] = m.group(1).strip()
    m = re.search(r"Recovered:\s*(.*)", stdout)
    if m:
        out["recovered"] = m.group(1).strip()
    m = re.search(r"Accuracy\s*:\s*(\d+)/(\d+)", stdout)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        out["accuracy"] = {"correct": a, "total": b, "frac": (a / b if b else 0.0)}
    for mm in re.finditer(r"best='(.)' \(0x([0-9a-f]+), hits=(\d+)\)", stdout):
        out["per_char"].append({"char": mm.group(1), "byte": int(mm.group(2), 16),
                                "hits": int(mm.group(3))})
    return out


# -------------------------------------------------------------- job build --
def expand_defenses(names, suite):
    """--defenses accepts names plus the aliases 'all' and 'main'."""
    out = []
    for n in names:
        if n == "all":
            out += (["baseline", "lfence"] + ALL_DEFENSES[1:]
                    if suite in ("poc", "square") else ALL_DEFENSES)
        elif n == "main":
            out += MAIN_DEFENSES
        elif n == "tso":
            out += TSO_DEFENSES
        else:
            out.append(n)
    return list(dict.fromkeys(out))


def pilot_regions(regions):
    """The heaviest-weight region of each benchmark."""
    best = {}
    for r in regions:
        if r["weight"] > best.get(r["bench"], {"weight": -1.0})["weight"]:
            best[r["bench"]] = r
    return [best[b] for b in sorted(best)]


def build_jobs(args):
    jobs = []
    for core in args.cores:
        if args.suite in ("poc", "square"):
            workloads = ([("square_multiply", "square_multiply", 1, False)]
                         if args.suite == "square"
                         else POCS + (MULTICORE_POCS if args.multicore else []))
            defaults = ["baseline", "lfence"] if args.suite == "square" else POC_DEFENSES
            for name, stem, ncpu, is_poc in workloads:
                for d in (expand_defenses(args.defenses, args.suite)
                          if args.defenses else defaults):
                    suffix = DEFENSES[d][1]
                    # The software barrier needs its own binary; skip the
                    # combination when that binary was not built.
                    binary = os.path.join(BIN, stem + suffix)
                    if not os.path.exists(binary):
                        continue
                    jobs.append(dict(kind=args.suite, core=core, defense=d,
                                     name=name, binary=binary, argv=[],
                                     num_cpus=ncpu, cwd=None, is_poc=is_poc,
                                     max_insts=0, timeout=args.timeout))
        elif args.suite == "spec":
            regions = spec_regions(args.size)
            if args.pilot:
                regions = pilot_regions(regions)
            for reg in regions:
                for d in (expand_defenses(args.defenses, args.suite)
                          if args.defenses else MAIN_DEFENSES):
                    if DEFENSES[d][1]:
                        continue
                    jobs.append(dict(kind="spec", core=core, defense=d,
                                     name=f"{reg['bench']}.r{reg['region']}",
                                     num_cpus=1, is_poc=False, max_insts=0,
                                     timeout=args.timeout, **reg))
        elif args.suite == "sweep":
            for name, path, pad in sweep_runs():
                jobs.append(dict(kind="sweep", core=core, defense="baseline",
                                 name=name, binary=path, argv=[], num_cpus=1,
                                 cwd=None, is_poc=True, pad=pad,
                                 max_insts=0, timeout=args.timeout))
    if args.only:
        jobs = [j for j in jobs if any(o in j["name"] for o in args.only)]
    for j in jobs:
        j["prefetch"] = args.prefetch
    return jobs


def core_label(core, prefetch):
    return f"{core}+{prefetch}" if prefetch else core


def job_outdir(job):
    label = core_label(job["core"], job.get("prefetch"))
    if job["kind"] == "spec":
        return os.path.join(RESULTS, label, job["defense"], f"spec-{job['size']}",
                            job["bench"], f"r{job['region']}")
    return os.path.join(RESULTS, label, job["defense"], job["name"])


def failure_of(job, rec, stdout, meta):
    """Why this run cannot be used, or None."""
    if meta.get("timed_out"):
        return "timeout"
    if job["kind"] == "spec":
        if rec["region_ok"]:
            return None
        if "REGION incomplete" in stdout or "REGION truncated" in stdout:
            return "program ended inside the region"
        if not rec["stats"]["ipc"]:
            return f"no stats (exit {meta.get('returncode')}; killed? OOM?)"
        return "region incomplete"
    if rec["exit"] == "CRASH/NO-EXIT":
        return f"crashed (exit {meta.get('returncode')})"
    if job["is_poc"]:
        return None if rec["poc"].get("accuracy") else "no accuracy line"
    if job["kind"] == "square":
        return None if "cycles_per_operation" in rec else "square_multiply did not PASS"
    return None if rec.get("self_test") else "flush+reload channel FAIL"


def record_from_dir(job, outdir, meta):
    """Build the results.json record for a finished run directory."""
    with open(os.path.join(outdir, "sim.out"), errors="replace") as f:
        stdout = f.read()
    stats = parse_stats(os.path.join(outdir, "stats.txt"),
                        first_only=job["kind"] == "square")
    label = core_label(job["core"], job.get("prefetch"))
    rec = {"suite": job["kind"], "core": label, "model": CORE_VARIANTS[job["core"]][0],
           "prefetch": job.get("prefetch") or "default", "defense": job["defense"],
           "workload": job["name"], "binary": os.path.basename(job["binary"]),
           "num_cpus": job["num_cpus"], "stats": stats,
           "outdir": os.path.relpath(outdir, ROOT),
           "fingerprint": meta.get("fingerprint", {}).get("id"),
           "host": meta.get("host"), "wall_s": meta.get("wall_s"),
           "maxrss_kb": meta.get("maxrss_kb")}
    if "pad" in job:
        rec["pad"] = job["pad"]
    if job["kind"] == "spec":
        rec.update({k: job[k] for k in ("bench", "size", "region", "k", "weight", "start",
                                        "warmup", "measure")})
        rec["region_ok"] = "REGION complete" in stdout and bool(stats["ipc"])
    m = re.search(r"Exited @ tick \d+: (.*)", stdout)
    rec["exit"] = m.group(1).strip() if m else "CRASH/NO-EXIT"
    if job["is_poc"]:
        rec["poc"] = parse_poc(stdout)
    elif job["kind"] == "square":
        m = re.search(r"^operations (\d+)\nresult (\d+)\nPASS$", stdout, re.M)
        if m and stats["numCycles"] and rec["exit"] == "exiting with last active thread context":
            rec["operations"], rec["result"] = map(int, m.groups())
            rec["cycles_per_operation"] = stats["numCycles"] / rec["operations"]
    elif job["kind"] != "spec":
        rec["self_test"] = ("CHANNEL OK" in stdout)
    rec["failure"] = failure_of(job, rec, stdout, meta)
    return rec


def load_meta(outdir):
    path = os.path.join(outdir, "run.json")
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return json.load(f)


def describe(rec):
    if rec["failure"]:
        return f"!! FAILED: {rec['failure']}"
    if rec.get("poc"):
        a = rec["poc"]["accuracy"]
        return f"leaked {a['correct']}/{a['total']}"
    if rec["suite"] == "square":
        return f"PASS, {rec['cycles_per_operation']:.2f} cycles/op"
    if rec["suite"] == "spec":
        return f"ipc={rec['stats']['ipc']:.3f}"
    return "channel OK"


class Index:
    """results.json, rewritten atomically after every run (None = no writes)."""

    def __init__(self, path, write):
        self.path, self.write, self.lock = path, write, threading.Lock()
        self.runs = {}
        if os.path.exists(path):
            with open(path) as f:
                for r in json.load(f).get("runs", []):
                    self.runs[self.key(r)] = r

    @staticmethod
    def key(r):
        return (r["core"], r["defense"], r["workload"], r.get("size"))

    def add(self, rec):
        with self.lock:
            self.runs[self.key(rec)] = rec
            if self.write:
                self.flush()

    def flush(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"gem5": GEM5, "runs": list(self.runs.values())}, f, indent=1)
        os.replace(tmp, self.path)


def work(job, fp, force, index):
    outdir = job_outdir(job)
    label = core_label(job["core"], job.get("prefetch"))
    meta = load_meta(outdir)
    skipped = False
    canon = canonical_fingerprints()
    same = lambda a, b: canon.get(a, a) == canon.get(b, b)
    if (not force and meta and same(meta.get("fingerprint", {}).get("id"), fp["id"])
            and os.path.exists(os.path.join(outdir, "sim.out"))):
        rec = record_from_dir(job, outdir, meta)
        skipped = rec["failure"] is None
    if not skipped:
        _, _, meta = run_gem5(outdir, job["core"], job["defense"], job["binary"],
                              job["argv"], job["num_cpus"], job["cwd"],
                              job["max_insts"], job["timeout"], job.get("restore"),
                              job.get("warmup", 0), job.get("measure", 0),
                              job.get("mem"), job.get("prefetch"))
        meta.update(job=job, fingerprint=fp,
                    host=os.environ.get("HOST_NAME") or socket.gethostname(),
                    image=os.environ.get("IMAGE_ID"),
                    finished=datetime.datetime.now().isoformat(timespec="seconds"))
        with open(os.path.join(outdir, "run.json"), "w") as f:
            json.dump(meta, f, indent=1)
        rec = record_from_dir(job, outdir, meta)
    index.add(rec)
    tag = "skip (done)" if skipped else f"{meta['wall_s']:.0f}s {meta['maxrss_kb'] // 1024}MiB"
    print(f"[{label:5s}] {job['defense']:9s} {job['name']:22s} -> "
          f"{describe(rec)}  [{rec['exit']}] {tag}", flush=True)
    return rec


def reindex(allow_mixed):
    """Rebuild results.json from every run directory under results/."""
    recs, fps, legacy = [], {}, 0
    for dirpath, _, files in os.walk(RESULTS):
        if "sim.out" in files and "run.json" not in files:
            legacy += 1
        if "run.json" not in files:
            continue
        meta = load_meta(dirpath)
        rec = record_from_dir(meta["job"], dirpath, meta)
        recs.append(rec)
        fpid = rec["fingerprint"]
        fps.setdefault(fpid, {"n": 0, "hosts": set(),
                              "commit": meta["fingerprint"].get("commit"),
                              "dirty": meta["fingerprint"].get("dirty")})
        fps[fpid]["n"] += 1
        fps[fpid]["hosts"].add(meta.get("host"))
    print(f"{len(recs)} runs indexed, {legacy} legacy run dirs without run.json skipped")
    for fpid, v in fps.items():
        print(f"  fingerprint {fpid}: {v['n']} runs, commit {v['commit']}"
              f"{' (dirty)' if v['dirty'] else ''}, hosts {sorted(h or '?' for h in v['hosts'])}")
    canon = canonical_fingerprints()
    if len({canon.get(f, f) for f in fps}) > 1 and not allow_mixed:
        sys.exit("refusing to index runs from different simulator versions "
                 "(pass --allow-mixed to override, re-run the stale ones, or record "
                 f"verified-identical builds in {os.path.relpath(EQUIVALENCE, ROOT)})")
    if len(fps) > 1:
        print(f"  mixing fingerprints recorded as equivalent in "
              f"{os.path.relpath(EQUIVALENCE, ROOT)}")
    index = Index(os.path.join(RESULTS, "results.json"), write=True)
    index.runs = {Index.key(r): r for r in recs}
    index.flush()
    return recs


def summarize(runs):
    """Security table: baseline must leak, every defense must not."""
    poc = [r for r in runs if r.get("poc") and r["poc"].get("accuracy")]
    if not poc:
        return
    print("\n=== Security summary (bytes recovered) ===")
    cores = sorted({r["core"] for r in poc})
    loads = sorted({r["workload"] for r in poc})
    defs_ = [d for d in POC_DEFENSES if any(r["defense"] == d for r in poc)]
    for core in cores:
        print(f"\n{core}:")
        print(f"  {'workload':24s} " + " ".join(f"{d:>10s}" for d in defs_))
        for w in loads:
            cells = []
            for d in defs_:
                hit = [r for r in poc if r["core"] == core and
                       r["workload"] == w and r["defense"] == d]
                if not hit:
                    cells.append(f"{'-':>10s}")
                else:
                    a = hit[0]["poc"]["accuracy"]
                    cells.append(f"{a['correct']:>6d}/{a['total']:<3d}")
            print(f"  {w:24s} " + " ".join(cells))


def report_failures(runs):
    bad = [r for r in runs if r.get("failure")]
    if not bad:
        return False
    print(f"\n=== {len(bad)} FAILED run(s): not counted in any result ===")
    for r in sorted(bad, key=lambda r: (r["core"], r["defense"], r["workload"])):
        print(f"  {r['core']:5s} {r['defense']:9s} {r['workload']:22s} {r['failure']}"
              f"   ({r['outdir']}/sim.out)")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--suite", default="poc", choices=["poc", "spec", "sweep", "square"])
    ap.add_argument("--cores", nargs="+", default=["boom"],
                    choices=list(CORE_VARIANTS) + ["sweep", "robsweep"],
                    help="core labels (CORE_VARIANTS); 'sweep' = the P870 window sweep")
    ap.add_argument("--defenses", nargs="+", default=None,
                    choices=sorted(DEFENSES) + ["all", "main", "tso"],
                    help="defense names, or 'all' / 'main' (default: every defense "
                         "for poc, the six MAIN_DEFENSES for spec)")
    ap.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    ap.add_argument("--only", nargs="+", default=None,
                    help="substring filter on workload names")
    ap.add_argument("--size", default="test",
                    choices=["test", "train", "refrate", "test_w50"],
                    help="SPEC input size whose checkpoints to run (test_w50: the "
                         "pilot regions of test with 50M warmup, from `spec.py rewarm`)")
    ap.add_argument("--pilot", action="store_true",
                    help="spec: only the heaviest-weight region of each benchmark")
    ap.add_argument("--multicore", action="store_true",
                    help="poc: also run the 2-core cross-core PoC")
    ap.add_argument("--timeout", type=int, default=None,
                    help=f"per-run wall-clock limit in seconds (spec default {SPEC_TIMEOUT})")
    ap.add_argument("--prefetch", default=None,
                    choices=["none", "nextline", "stride", "stride-bop"],
                    help="hardware prefetcher preset; results are stored under the core "
                         "label <core>+<preset> (default: the core's own setting)")
    ap.add_argument("--force", action="store_true",
                    help="re-run jobs that already finished with the same fingerprint")
    ap.add_argument("--dry-summary", action="store_true",
                    help="print results but do not update results.json")
    ap.add_argument("--reindex", action="store_true",
                    help="rebuild results/results.json from the run directories and exit")
    ap.add_argument("--allow-mixed", action="store_true",
                    help="--reindex: accept runs from different simulator fingerprints")
    args = ap.parse_args()
    args.cores = list(dict.fromkeys(
        c for x in args.cores
        for c in {"sweep": WINDOW_SWEEP, "robsweep": ROB_SWEEP}.get(x, [x])))

    if args.reindex:
        recs = reindex(args.allow_mixed)
        report_failures(recs)
        print(spec_results.table(spec_results.aggregate(recs, args.size), list(DEFENSES)))
        return

    if not os.path.exists(GEM5):
        sys.exit(f"gem5 not found at {GEM5}; set $GEM5 or run `make gem5`")
    stale = stale_build_warning()
    if stale:
        print(f"WARNING: {stale} is newer than {GEM5}; run `make gem5` first?\n")
    if args.timeout is None and args.suite == "spec":
        args.timeout = SPEC_TIMEOUT
    jobs = build_jobs(args)
    if not jobs:
        hint = ("make spec-checkpoints" if args.suite == "spec" else "make benchmarks")
        sys.exit(f"no runs for suite '{args.suite}'. Did you run `{hint}`?")
    fp = sim_fingerprint()
    print(f"{len(jobs)} runs, {args.jobs} at a time; simulator fingerprint {fp['id']} "
          f"(commit {fp['commit']}{', DIRTY tree' if fp['dirty'] else ''})\n")

    index = Index(os.path.join(RESULTS, "results.json"), write=not args.dry_summary)
    with cf.ThreadPoolExecutor(max_workers=args.jobs) as ex:
        new = list(ex.map(lambda j: work(j, fp, args.force, index), jobs))

    summarize(new)
    if args.suite == "spec":
        runs = new if args.dry_summary else list(index.runs.values())
        print(spec_results.table(spec_results.aggregate(runs, args.size), list(DEFENSES)))
    if not args.dry_summary:
        print(f"\nWrote {index.path}")
    if report_failures(new):
        sys.exit(1)


if __name__ == "__main__":
    main()
