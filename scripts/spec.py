#!/usr/bin/env python3
import argparse
import collections
import concurrent.futures as cf
import glob
import gzip
import json
import os
import re
import shlex
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "benchmarks", "spec2017")
MANIFEST = os.path.join(SRC, "MANIFEST.json")
BIN = os.path.join(ROOT, "benchmarks", "bin", "spec")
WORK = os.path.join(ROOT, "work", "spec")
GEM5 = os.environ.get("GEM5", os.path.join(ROOT, "gem5", "build", "RISCV", "gem5.opt"))
ATOMIC = os.path.join(ROOT, "configs", "riscv", "atomic.py")
# Simulated memory for invocations that don't set "mem". Checkpoints store the
# memory image, so taking and restoring must agree on the size; it is pinned
# here (and used by run_experiment.py) instead of following a core config's
# MEM_SIZE. In SE mode the size does not affect performance.
CKPT_DEFAULT_MEM = "512MiB"
SIMPOINT = os.environ.get("SIMPOINT", os.path.join(ROOT, "work", "simpoint", "simpoint"))

CC = os.environ.get("CC", "riscv64-linux-gnu-gcc")
CXX = os.environ.get("CXX", "riscv64-linux-gnu-g++")
COMMON = ["-O2", "-march=rv64gc", "-mabi=lp64d", "-static", "-fno-strict-aliasing",
          "-DSPEC", "-DSPEC_CPU", "-DSPEC_LP64", "-DNDEBUG"]
CFLAGS = ["-fcommon"]
CXXFLAGS = ["-std=gnu++14"]
C_EXT = (".c",)
CXX_EXT = (".cc", ".cpp", ".cxx", ".C")

PERL_PROBE = r'''
our ($benchlang, $bench_flags, $bench_cflags, $bench_cxxflags, @sources);
do "./Spec/object.pm"; die $@ if $@;
print join("\x1f", $benchlang // "", $bench_flags // "", $bench_cflags // "",
           $bench_cxxflags // "", join(" ", @sources)), "\n";
'''


def manifest():
    with open(MANIFEST) as f:
        return {k: v for k, v in json.load(f).items() if not k.startswith("_")}


def selected(names):
    m = manifest()
    if not names:
        return m
    missing = [n for n in names if n not in m]
    if missing:
        sys.exit(f"not in MANIFEST.json: {', '.join(missing)}")
    return {n: m[n] for n in names}


def rel(path):
    return os.path.relpath(path, ROOT)


def bench_work(size, bench):
    return os.path.join(WORK, size, bench)


def object_pm(bench):
    out = subprocess.run(["perl", "-e", PERL_PROBE], cwd=os.path.join(SRC, bench),
                         capture_output=True, text=True, check=True).stdout.rstrip("\n")
    lang, flags, cflags, cxxflags, sources = out.split("\x1f")
    return {"lang": lang, "flags": shlex.split(flags), "cflags": shlex.split(cflags),
            "cxxflags": shlex.split(cxxflags), "sources": sources.split()}


def compile_one(src_dir, obj_dir, source, flags):
    is_cxx = source.endswith(CXX_EXT)
    tool = CXX if is_cxx else CC
    lang_flags = CXXFLAGS if is_cxx else CFLAGS
    obj = os.path.join(obj_dir, re.sub(r"[/.]", "_", source) + ".o")
    cmd = [tool, *COMMON, *lang_flags, *flags, "-c", source, "-o", obj]
    p = subprocess.run(cmd, cwd=src_dir, capture_output=True, text=True)
    return obj, is_cxx, p.returncode, p.stderr


def build(args):
    os.makedirs(BIN, exist_ok=True)
    failed = []
    for bench, entry in selected(args.bench).items():
        src_dir = os.path.join(SRC, bench, "src")
        if not os.path.isdir(src_dir):
            print(f"skip {bench}: no {rel(src_dir)}")
            continue
        pm = object_pm(bench)
        obj_dir = os.path.join(WORK, "build", bench)
        os.makedirs(obj_dir, exist_ok=True)
        extra = entry.get("cflags", [])
        per_file = {"C": pm["cflags"], "CXX": pm["cxxflags"]}
        jobs = []
        with cf.ThreadPoolExecutor(max_workers=args.jobs) as ex:
            for s in pm["sources"]:
                lang_flags = per_file["CXX"] if s.endswith(CXX_EXT) else per_file["C"]
                jobs.append(ex.submit(compile_one, src_dir, obj_dir, s,
                                      pm["flags"] + lang_flags + extra))
            results = [j.result() for j in jobs]
        errors = [(o, e) for o, _, rc, e in results if rc != 0]
        log = os.path.join(obj_dir, "build.log")
        with open(log, "w") as f:
            for _, _, _, e in results:
                f.write(e)
        if errors:
            print(f"FAIL {bench}: {len(errors)}/{len(results)} sources failed (see {rel(log)})")
            print("\n".join("    " + ln for ln in errors[0][1].strip().splitlines()[-6:]))
            failed.append(bench)
            continue
        linker = CXX if any(c for _, c, _, _ in results) else CC
        exe = os.path.join(BIN, bench)
        p = subprocess.run([linker, *COMMON, *(o for o, _, _, _ in results), "-lm", "-o", exe],
                           capture_output=True, text=True)
        if p.returncode != 0:
            with open(log, "a") as f:
                f.write(p.stderr)
            print(f"FAIL {bench}: link (see {rel(log)})")
            print("\n".join("    " + ln for ln in p.stderr.strip().splitlines()[-6:]))
            failed.append(bench)
            continue
        print(f"built {rel(exe)} ({len(results)} sources, {pm['lang']})")
    if failed:
        sys.exit(f"{len(failed)} benchmark(s) failed to build: {', '.join(failed)}")


def read_lines(path):
    with open(path) as f:
        return [ln.rstrip("\n") for ln in f]


def inv_mcf(run, size_inputs):
    out = []
    for line in read_lines(os.path.join(run, "control")):
        line = line.strip()
        if not line:
            continue
        m = re.match(r"(.*)\.in$", line)
        name = m.group(1) if m else line
        num = re.match(r".*\.(\d)", name)
        out.append([line] + ([num.group(1)] if num else []))
    return out


def inv_argfile(name):
    def inv(run, size_inputs):
        return [shlex.split(read_lines(os.path.join(run, f"{name}.in"))[0])]
    return inv


def inv_suffix(ext):
    def inv(run, size_inputs):
        return [[f] for f in sorted(size_inputs) if f.endswith(ext)]
    return inv


def inv_xz(run, size_inputs):
    out = []
    for line in read_lines(os.path.join(run, "control")):
        if re.match(r"^\s*(#|$)", line):
            continue
        fields = line.split()
        name, fsize, csum, lo, hi, *levels = fields + [""] * max(0, 5 - len(fields))
        levels = [lv for lv in levels if re.match(r"^\de?", lv)]
        if not fsize or int(fsize) <= 0 or not csum or not levels:
            continue
        out.append([f"{name}.xz", fsize, csum, lo, hi, *levels])
    return out


INVOKE = {
    "505.mcf_r": inv_mcf,
    "508.namd_r": inv_argfile("namd"),
    "519.lbm_r": inv_argfile("lbm"),
    "531.deepsjeng_r": inv_suffix(".txt"),
    "541.leela_r": inv_suffix(".sgf"),
    "557.xz_r": inv_xz,
}


def setup(args):
    for bench, entry in selected(args.bench).items():
        data = os.path.join(SRC, bench, "data")
        size_dir = os.path.join(data, args.size, "input")
        if not os.path.isdir(size_dir):
            print(f"skip {bench}: no {rel(size_dir)}")
            continue
        if bench not in INVOKE:
            print(f"skip {bench}: no invocation rule in scripts/spec.py")
            continue
        work = bench_work(args.size, bench)
        run = os.path.join(work, "run")
        os.makedirs(run, exist_ok=True)
        for src in (os.path.join(data, "all", "input"), size_dir):
            if os.path.isdir(src):
                shutil.copytree(src, run, dirs_exist_ok=True)
        invs = INVOKE[bench](run, os.listdir(size_dir))
        doc = {"bench": bench, "size": args.size, "binary": rel(os.path.join(BIN, bench)),
               "run": rel(run), "mem": entry.get("mem"),
               "invocations": [{"k": k, "args": a} for k, a in enumerate(invs)]}
        with open(os.path.join(work, "invocations.json"), "w") as f:
            json.dump(doc, f, indent=2)
        print(f"{bench} ({args.size}): {len(invs)} invocation(s) in {rel(run)}")
        for k, a in enumerate(invs):
            print(f"    [{k}] {' '.join(a)}")


def invocations(size, benches):
    out = []
    for bench in selected(benches):
        path = os.path.join(bench_work(size, bench), "invocations.json")
        if not os.path.exists(path):
            continue
        with open(path) as f:
            doc = json.load(f)
        for inv in doc["invocations"]:
            if os.path.exists(os.path.join(ROOT, doc["binary"])):
                out.append((doc, inv))
    return out


def atomic_cmd(doc, inv, outdir, extra):
    cmd = [GEM5, "-d", outdir, ATOMIC, "--cmd", os.path.join(ROOT, doc["binary"]),
           "--options", shlex.join(inv["args"]), "--cwd", os.path.join(ROOT, doc["run"])]
    cmd += ["--mem-size", doc.get("mem") or CKPT_DEFAULT_MEM]
    return cmd + extra


def inv_dir(doc, inv):
    return os.path.join(bench_work(doc["size"], doc["bench"]), f"inv{inv['k']}")


def run_logged(cmd, outdir, timeout):
    log = os.path.join(outdir, "sim.out")
    with open(log, "w") as f:
        try:
            subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT, cwd=ROOT, timeout=timeout)
        except subprocess.TimeoutExpired:
            f.write("\nTIMEOUT\n")
    with open(log, errors="replace") as f:
        return f.read()


def parse_atomic(stdout):
    insts = re.search(r"^INSTS (\d+)", stdout, re.M)
    cause = re.search(r"^EXIT (.*)", stdout, re.M)
    if cause:
        cause = cause.group(1).strip()
    else:
        err = re.search(r"(fatal|panic): (.*)", stdout)
        cause = f"{err.group(1)}: {err.group(2).strip()}" if err else (
            "timeout" if "\nTIMEOUT\n" in stdout else "crash")
    return (int(insts.group(1)) if insts else None, cause)


def host_seconds(outdir):
    try:
        with open(os.path.join(outdir, "stats.txt")) as f:
            m = re.search(r"^hostSeconds\s+([\d.]+)", f.read(), re.M)
        return float(m.group(1)) if m else None
    except OSError:
        return None


def taken_ckpts(stdout):
    return {int(m.group(1)): rel(m.group(2).strip())
            for m in re.finditer(r"^CKPT (\d+) (.*)", stdout, re.M)}


def count_one(doc, inv, interval, every, timeout):
    d = inv_dir(doc, inv)
    outdir = os.path.join(d, "count")
    periodic = os.path.join(d, "periodic")
    shutil.rmtree(periodic, ignore_errors=True)
    os.makedirs(outdir, exist_ok=True)
    extra = ["--bbv-interval", str(interval)] if interval else []
    if every:
        os.makedirs(periodic)
        extra += ["--checkpoint-every", str(every), "--checkpoint-dir", periodic]
    stdout = run_logged(atomic_cmd(doc, inv, outdir, extra), outdir, timeout)
    insts, cause = parse_atomic(stdout)
    ok = cause == "exiting with last active thread context"
    res = {"insts": insts, "exit": cause, "ok": ok,
           "host_seconds": host_seconds(outdir), "bbv_interval": interval,
           "bbv": rel(os.path.join(outdir, "simpoint.bb.gz")) if interval else None,
           "periodic": {str(k): v for k, v in sorted(taken_ckpts(stdout).items())}}
    with open(os.path.join(d, "count.json"), "w") as f:
        json.dump(res, f, indent=2)
    return doc, inv, res


def count(args):
    work = invocations(args.size, args.bench)
    if not work:
        sys.exit("nothing to count: run `spec.py build` and `spec.py setup` first")
    with cf.ThreadPoolExecutor(max_workers=args.jobs) as ex:
        futs = [ex.submit(count_one, d, i, args.bbv_interval, args.periodic, args.timeout)
                for d, i in work]
        for fut in cf.as_completed(futs):
            try:
                doc, inv, res = fut.result()
            except Exception as e:
                print(f"count job failed: {e!r}", flush=True)
                continue
            insts = f"{res['insts'] / 1e9:.3f}B" if res["insts"] else "?"
            secs = f"{res['host_seconds']:.0f}s" if res["host_seconds"] else "?"
            flag = "" if res["ok"] else f"  !! {res['exit']}"
            print(f"{doc['bench']}.{inv['k']} ({doc['size']}): {insts} insts, {secs}{flag}",
                  flush=True)


def load_json(path):
    with open(path) as f:
        return json.load(f)


def place_regions(lengths, n, skip, warmup, measure):
    usable = [(k, t) for k, t in lengths if t and t > warmup + measure + 1]
    span = sum(t for _, t in usable)
    if not usable or n <= 0:
        return [], 0.0
    regions = []
    for j in range(n):
        pos = int((j + 0.5) * span / n)
        for k, t in usable:
            if pos < t:
                break
            pos -= t
        lo, hi = warmup + 1, t - measure - 1
        start = min(max(pos, lo, min(skip, hi)), hi)
        regions.append({"k": k, "start": start, "ckpt_inst": start - warmup,
                        "weight": 1.0 / n})
    total = sum(t for _, t in lengths if t)
    return regions, span / total if total else 0.0


def merge_bbv(src, factor, dst):
    n = 0
    acc = collections.Counter()
    held = 0
    with gzip.open(src, "rt") as fin, open(dst, "w") as fout:
        for line in fin:
            if not line.startswith("T"):
                continue
            for tok in line[1:].split():
                _, bb, c = tok.split(":")
                acc[int(bb)] += int(c)
            held += 1
            if held == factor:
                fout.write("T" + " ".join(f":{b}:{c}" for b, c in sorted(acc.items())) + "\n")
                n += 1
                acc.clear()
                held = 0
    return n


def read_pairs(path, conv):
    out = {}
    for line in read_lines(path):
        if line.strip():
            v, cluster = line.split()
            out[int(cluster)] = conv(v)
    return out


def simpoint_inv(doc, inv, count, measure, max_k):
    d = os.path.join(inv_dir(doc, inv), "simpoint", f"m{measure}")
    os.makedirs(d, exist_ok=True)
    bb = os.path.join(d, "intervals.bb")
    n = merge_bbv(os.path.join(ROOT, count["bbv"]), measure // count["bbv_interval"], bb)
    if n == 0:
        return inv, n, [], None
    if n == 1:
        return inv, n, [(0, 1.0)], None
    pts, wts, log = (os.path.join(d, f) for f in ("simpoints", "weights", "simpoint.log"))
    cmd = [SIMPOINT, "-loadFVFile", bb, "-maxK", str(min(max_k, n)),
           "-saveSimpoints", pts, "-saveSimpointWeights", wts]
    with open(log, "w") as f:
        p = subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT)
    if p.returncode != 0:
        return inv, n, None, rel(log)
    idx, w = read_pairs(pts, int), read_pairs(wts, float)
    return inv, n, sorted((idx[c], w[c]) for c in idx), None


def plan_simpoints(doc, invs, measure, max_k, jobs):
    bad = [(inv["k"], c["bbv_interval"]) for inv, c in invs
           if not c.get("bbv") or measure % c["bbv_interval"]]
    if bad:
        return None, f"measure {measure} is not a multiple of the BBV interval {bad[0][1]}"
    total = sum(c["insts"] for _, c in invs)
    with cf.ThreadPoolExecutor(max_workers=jobs) as ex:
        futs = [ex.submit(simpoint_inv, doc, inv, c, measure,
                          max(1, round(max_k * c["insts"] / total))) for inv, c in invs]
        results = [f.result() for f in futs]
    failed = [log for _, _, pts, log in results if pts is None]
    if failed:
        return None, f"SimPoint failed (see {failed[0]})"
    covered = sum(n * measure for _, n, _, _ in results)
    span = sum(c["insts"] for (inv, c), (_, n, _, _) in zip(invs, results) if n)
    regions = []
    for (inv, c), (_, n, pts, _) in zip(invs, results):
        for idx, w in pts:
            regions.append({"k": inv["k"], "interval": idx, "start": idx * measure,
                            "weight": w * c["insts"] / span})
    doc_out = {"size": doc["size"], "measure": measure, "max_k": max_k,
               "coverage": covered / total, "regions": regions,
               "invocations": [{"k": inv["k"], "insts": c["insts"], "intervals": n,
                                "simpoints": len(pts)}
                               for (inv, c), (_, n, pts, _) in zip(invs, results)]}
    with open(os.path.join(bench_work(doc["size"], doc["bench"]), "simpoints.json"), "w") as f:
        json.dump(doc_out, f, indent=2)
    return doc_out, None


def counted(size, benches):
    plans = {}
    for doc, inv in invocations(size, benches):
        cpath = os.path.join(inv_dir(doc, inv), "count.json")
        c = load_json(cpath) if os.path.exists(cpath) else {}
        if not c.get("ok"):
            why = c.get("exit", "run `spec.py count` first")
            print(f"skip {doc['bench']}.{inv['k']}: no clean count ({why})")
            continue
        plans.setdefault(doc["bench"], (doc, []))[1].append((inv, c))
    return plans


def need_simpoint():
    if not os.access(SIMPOINT, os.X_OK):
        sys.exit(f"no SimPoint binary at {rel(SIMPOINT)}: run `make simpoint`")


def simpoint(args):
    need_simpoint()
    for bench, (doc, invs) in counted(args.size, args.bench).items():
        sp, err = plan_simpoints(doc, invs, args.measure, args.max_k, args.jobs)
        if err:
            print(f"skip {bench}: {err}")
            continue
        print(f"{bench}: {len(sp['regions'])} simpoints, {sp['coverage']:.0%} of insts in "
              f"{args.measure / 1e6:.0f}M intervals", flush=True)
        for r in sorted(sp["regions"], key=lambda r: -r["weight"]):
            print(f"    inv{r['k']} interval {r['interval']:5d}  weight {r['weight']:.3f}")


def simpoint_regions(doc, invs, args):
    sp, err = plan_simpoints(doc, invs, args.measure, args.max_k, args.jobs)
    if err:
        return None, None, err
    regions = []
    for r in sp["regions"]:
        start = max(r["start"], 1)
        ck = max(1, start - args.warmup)
        regions.append({"k": r["k"], "start": start, "ckpt_inst": ck,
                        "warmup": start - ck, "weight": r["weight"]})
    return regions, sp["coverage"], None


def checkpoint_inv(doc, inv, base, targets, timeout):
    d = inv_dir(doc, inv)
    ck = os.path.join(d, "ckpt")
    outdir = os.path.join(d, "ckpt-run", f"from{base[0]}")
    os.makedirs(outdir, exist_ok=True)
    extra = ["--checkpoint-dir", ck, "--checkpoint-at", *map(str, targets)]
    if base[1]:
        extra += ["--restore", os.path.join(ROOT, base[1]), "--restore-inst", str(base[0])]
    stdout = run_logged(atomic_cmd(doc, inv, outdir, extra), outdir, timeout)
    return doc, inv, taken_ckpts(stdout)


def by_base(count, targets):
    bases = sorted((int(k), v) for k, v in (count.get("periodic") or {}).items())
    exact = dict(bases)
    groups = {}
    for t in targets:
        if t in exact:
            continue
        b = max((x for x in bases if x[0] < t), default=(0, None))
        groups.setdefault(b, []).append(t)
    return groups, {t: exact[t] for t in targets if t in exact}


def checkpoint(args):
    if args.method == "simpoint":
        need_simpoint()
    jobs = []
    layout = {}
    taken = {}
    for bench, (doc, invs) in counted(args.size, args.bench).items():
        if args.method == "simpoint":
            regions, coverage, err = simpoint_regions(doc, invs, args)
        else:
            regions, coverage = place_regions([(inv["k"], c["insts"]) for inv, c in invs],
                                              args.regions, args.skip, args.warmup,
                                              args.measure)
            err = None if regions else "no invocation is longer than warmup + measure"
        if err:
            print(f"skip {bench}: {err}")
            continue
        layout[bench] = (doc, regions, coverage)
        by_k = {}
        for r in regions:
            by_k.setdefault(r["k"], set()).add(r["ckpt_inst"])
        for inv, c in invs:
            if inv["k"] in by_k:
                ck = os.path.join(inv_dir(doc, inv), "ckpt")
                shutil.rmtree(ck, ignore_errors=True)
                shutil.rmtree(os.path.join(inv_dir(doc, inv), "ckpt-run"), ignore_errors=True)
                os.makedirs(ck)
                groups, exact = by_base(c, sorted(by_k[inv["k"]]))
                taken.setdefault((doc["bench"], inv["k"]), {}).update(exact)
                for base, ts in groups.items():
                    jobs.append((doc, inv, base, ts))

    with cf.ThreadPoolExecutor(max_workers=args.jobs) as ex:
        futs = [ex.submit(checkpoint_inv, d, i, b, t, args.timeout) for d, i, b, t in jobs]
        for fut in cf.as_completed(futs):
            doc, inv, got = fut.result()
            taken.setdefault((doc["bench"], inv["k"]), {}).update(got)

    for bench, (doc, regions, coverage) in layout.items():
        merged = {}
        for r in regions:
            ck = taken.get((bench, r["k"]), {}).get(r["ckpt_inst"])
            if ck:
                key = (r["k"], r["start"])
                merged.setdefault(key, {"k": r["k"], "start": r["start"], "ckpt": ck,
                                        "warmup": r.get("warmup", args.warmup), "weight": 0.0})
                merged[key]["weight"] += r["weight"]
        got = sum(m["weight"] for m in merged.values())
        out = [{"id": i, **m} for i, m in enumerate(merged.values())]
        doc_out = {"method": args.method, "size": doc["size"], "warmup": args.warmup,
                   "measure": args.measure, "coverage": coverage, "captured": got,
                   "regions": out}
        with open(os.path.join(bench_work(doc["size"], bench), "regions.json"), "w") as f:
            json.dump(doc_out, f, indent=2)
        where = ", ".join(f"inv{r['k']}@{r['start'] / 1e6:.0f}M" for r in out)
        print(f"{bench}: {len(out)} regions ({got:.0%} of weight checkpointed), "
              f"{coverage:.0%} of insts eligible ({where})", flush=True)


def rewarm(args):
    """Checkpoints for EXISTING regions with a longer warmup, in a new size
    directory (work/spec/<into>/), for a warmup-sensitivity check. The
    regions, their ids and weights are copied from <size>; only the
    checkpoint moves earlier. Never touches <size>'s own checkpoints (unlike
    `checkpoint`, which deletes and retakes them)."""
    jobs, plan = [], {}
    for bench, (doc, invs) in counted(args.size, args.bench).items():
        src = load_json(os.path.join(bench_work(args.size, bench), "regions.json"))
        regs = src["regions"]
        if not args.all_regions:
            regs = [max(regs, key=lambda r: r["weight"])]
        new_doc = dict(doc, size=args.into)
        keep = []
        for r in regs:
            ck_inst = r["start"] - args.warmup
            if ck_inst < 1:
                print(f"skip {bench}.r{r['id']}: starts at {r['start']}, "
                      f"before {args.warmup} warmup insts")
                continue
            keep.append(dict(r, ckpt_inst=ck_inst, warmup=args.warmup))
        plan[bench] = (new_doc, src, keep)
        by_k = {}
        for r in keep:
            by_k.setdefault(r["k"], set()).add(r["ckpt_inst"])
        for inv, c in invs:
            if inv["k"] not in by_k:
                continue
            os.makedirs(os.path.join(inv_dir(new_doc, inv), "ckpt"), exist_ok=True)
            groups, exact = by_base(c, sorted(by_k[inv["k"]]))
            for t, path in exact.items():
                for r in keep:
                    if r["k"] == inv["k"] and r["ckpt_inst"] == t:
                        r["ckpt"] = path
            for base, ts in groups.items():
                jobs.append((new_doc, inv, base, ts))

    with cf.ThreadPoolExecutor(max_workers=args.jobs) as ex:
        futs = [ex.submit(checkpoint_inv, d, i, b, t, args.timeout) for d, i, b, t in jobs]
        for fut in cf.as_completed(futs):
            doc, inv, got = fut.result()
            for r in plan[doc["bench"]][2]:
                if r["k"] == inv["k"] and r["ckpt_inst"] in got:
                    r["ckpt"] = got[r["ckpt_inst"]]

    for bench, (new_doc, src, keep) in plan.items():
        d = bench_work(args.into, bench)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "invocations.json"), "w") as f:
            json.dump(new_doc, f, indent=2)
        out = [{k: r[k] for k in ("id", "k", "start", "ckpt", "warmup", "weight")}
               for r in keep if r.get("ckpt")]
        for r in keep:
            if not r.get("ckpt"):
                print(f"FAILED {bench}.r{r['id']}: no checkpoint at {r['ckpt_inst']}")
        with open(os.path.join(d, "regions.json"), "w") as f:
            json.dump({"method": src.get("method"), "size": args.into, "from": args.size,
                       "warmup": args.warmup, "measure": src["measure"],
                       "regions": out}, f, indent=2)
        print(f"{bench}: {len(out)} region(s) with {args.warmup / 1e6:.0f}M warmup "
              f"({', '.join('r' + str(r['id']) for r in out)})", flush=True)


def progress(log, cpath):
    if not os.path.exists(log) or (os.path.exists(cpath) and
                                   os.path.getmtime(cpath) >= os.path.getmtime(log)):
        return None
    with open(log, errors="replace") as f:
        text = f.read()
    if re.search(r"^(EXIT|INSTS) |^TIMEOUT$", text, re.M):
        return None
    done = [int(m.group(1)) for m in re.finditer(r"^CKPT (\d+) ", text, re.M)]
    return max(done, default=0)


def status(args):
    rows = []
    for doc, inv in invocations(args.size, args.bench):
        d = inv_dir(doc, inv)
        cpath = os.path.join(d, "count.json")
        c = load_json(cpath) if os.path.exists(cpath) else {}
        rpath = os.path.join(bench_work(doc["size"], doc["bench"]), "regions.json")
        regions = load_json(rpath)["regions"] if os.path.exists(rpath) else None
        mine = "-" if regions is None else str(sum(r["k"] == inv["k"] for r in regions))
        state = "ok" if c.get("ok") else (c.get("exit") or "-")
        insts = f"{c['insts'] / 1e9:.2f}B" if c.get("insts") else "-"
        live = progress(os.path.join(d, "count", "sim.out"), cpath)
        if live is not None:
            state, insts = "running", f">{live / 1e9:.0f}B"
        rows.append((f"{doc['bench']}.{inv['k']}", insts, state, mine))
    if not rows:
        print(f"no {args.size} invocations set up; run `spec.py setup --size {args.size}`")
        return
    print(f"{'workload':22s} {'insts':>9s}  {'count':22s} {'regions':>7s}")
    for row in rows:
        print(f"{row[0]:22s} {row[1]:>9s}  {row[2][:22]:22s} {row[3]:>7s}")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, size=True):
        p.add_argument("--bench", nargs="*", default=None, help="default: all in MANIFEST.json")
        if size:
            p.add_argument("--size", default="test", choices=["test", "train", "refrate"])
        p.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) // 2))
        p.add_argument("--timeout", type=int, default=None, help="per-run limit (seconds)")

    common(sub.add_parser("build", help="cross-compile from each Spec/object.pm"), size=False)
    common(sub.add_parser("setup", help="create run dirs and SPEC invocations"))
    p = sub.add_parser("count", help="atomic run to completion: inst count + SimPoint BBVs")
    common(p)
    p.add_argument("--bbv-interval", type=int, default=10_000_000)
    p.add_argument("--periodic", type=int, default=1_000_000_000,
                   help="also checkpoint every N insts so `checkpoint` fast-forwards from "
                        "the nearest one instead of from the start (0=off)")
    p = sub.add_parser("simpoint", help="cluster the count BBVs into SimPoints (no gem5 runs)")
    common(p)
    p.add_argument("--measure", type=int, default=100_000_000,
                   help="SimPoint interval; a multiple of the count's --bbv-interval")
    p.add_argument("--max-k", type=int, default=15,
                   help="SimPoint budget per benchmark, split over invocations by length")
    p = sub.add_parser("checkpoint", help="take atomic checkpoints at the measurement regions")
    common(p)
    p.add_argument("--method", default="simpoint", choices=["simpoint", "systematic"])
    p.add_argument("--max-k", type=int, default=15)
    p.add_argument("--regions", type=int, default=4,
                   help="systematic: regions per benchmark, spread over all its invocations")
    p.add_argument("--skip", type=int, default=0,
                   help="systematic: minimum region start within an invocation")
    p.add_argument("--warmup", type=int, default=20_000_000)
    p.add_argument("--measure", type=int, default=100_000_000)
    common(sub.add_parser("status", help="count/checkpoint state per invocation"))
    p = sub.add_parser("rewarm", help="re-checkpoint existing regions with a longer warmup, "
                                      "into a new size directory (warmup sensitivity)")
    common(p)
    p.add_argument("--into", required=True, help="new size name, e.g. test_w50")
    p.add_argument("--warmup", type=int, required=True)
    p.add_argument("--all-regions", action="store_true",
                   help="every region (default: the heaviest-weight region per benchmark)")
    args = ap.parse_args()
    {"build": build, "setup": setup, "count": count, "simpoint": simpoint,
     "checkpoint": checkpoint, "status": status, "rewarm": rewarm}[args.cmd](args)


if __name__ == "__main__":
    main()
