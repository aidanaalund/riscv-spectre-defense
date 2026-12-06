#!/usr/bin/env python3
"""Rerun both VP variants on exactly the regions in a saved baseline."""

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
from pathlib import Path

import run_experiment as experiment
import spec_results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference-results", default="results.json")
    parser.add_argument("--output", default="results/dom-vp-revised")
    parser.add_argument("--jobs", type=int, default=6)
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")

    with open(args.reference_results) as source:
        reference = json.load(source)
    cores = ("boom", "p870")
    defenses = ("dom_lvp", "dom_vp100")
    baselines = [r for r in reference["runs"]
                 if r.get("suite") == "spec" and r.get("size") == "test"
                 and r.get("core") in cores and r.get("defense") == "baseline"]
    if not baselines or any(not r.get("region_ok") or
                            not r["stats"].get("ipc") for r in baselines):
        parser.error("reference must contain successful test baselines")

    regions = {(r["bench"], r["region"]): r
               for r in experiment.spec_regions("test")}
    seen = set()
    jobs = []
    for baseline in baselines:
        key = (baseline["core"], baseline["bench"], baseline["region"])
        if key in seen:
            parser.error(f"duplicate baseline: {key}")
        seen.add(key)
        if baseline.get("prefetch", "default") != "default":
            parser.error(f"non-default prefetch in reference: {key}")
        region = regions.get(key[1:])
        if region is None:
            parser.error(f"missing checkpoint region: {key}")
        # The checkpoint's warmup determines the measurement start. Never
        # silently override it or regenerate SimPoints for a rerun.
        for field in ("k", "start", "warmup", "measure", "weight"):
            if region[field] != baseline[field]:
                parser.error(f"{key}: {field} differs from saved baseline")
        if not os.path.isdir(region["restore"]):
            parser.error(f"missing checkpoint: {region['restore']}")
        if not os.path.isfile(region["binary"]):
            parser.error(f"missing binary: {region['binary']}")
        for defense in defenses:
            jobs.append(dict(kind="spec", core=key[0], defense=defense,
                             name=baseline["workload"], num_cpus=1,
                             is_poc=False, max_insts=0, timeout=None,
                             prefetch=None, **region))

    aggregate = spec_results.aggregate(baselines, "test")
    benches = {r["bench"] for r in baselines}
    if len(benches) != 6 or any(
        not aggregate.get((core, "baseline", bench), {}).get("complete")
        for core in cores for bench in benches
    ):
        parser.error("expected complete baselines for six benchmarks, both cores")
    if not os.path.isfile(experiment.GEM5):
        parser.error(f"build gem5 first: {experiment.GEM5}")

    output = Path(args.output).resolve()
    reference_path = Path(args.reference_results).resolve()
    if output == reference_path.parent or reference_path.is_relative_to(output):
        parser.error("choose an output directory separate from the reference")
    if (output / "results.json").exists():
        parser.error("output already contains results; choose a new --output")

    # Include all edited validation sources and the experiment configuration
    # in a fingerprint, rather than inheriting the old build's identifier.
    digest = hashlib.sha256()
    root = Path(experiment.ROOT)
    sources = [root / "gem5/src/cpu/o3" / name for name in
               ("dyn_inst.hh", "spt.hh", "spt.cc", "lsq.cc", "lsq_unit.cc")]
    sources += sorted((root / "configs").rglob("*.py"))
    for path in sources:
        digest.update(str(path.relative_to(root)).encode())
        digest.update(path.read_bytes())
    fingerprint = digest.hexdigest()

    experiment.RESULTS = str(output)
    output.mkdir(parents=True, exist_ok=True)
    print(f"Reusing {len(baselines)} baseline regions; running {len(jobs)} VP jobs.",
          flush=True)
    with cf.ThreadPoolExecutor(max_workers=args.jobs) as executor:
        new = list(executor.map(experiment.work, jobs))
    for run in new:
        run["validation_model"] = "tc2020-hit-only-validation"
        run["source_sha256"] = fingerprint
    result = dict(gem5=experiment.GEM5, reference_results=str(reference_path),
                  runs=baselines + new)
    with (output / "results.json").open("w") as destination:
        json.dump(result, destination, indent=2)
    print(spec_results.table(spec_results.aggregate(result["runs"], "test"),
                             ["baseline", *defenses]))
    print(f"Wrote {output / 'results.json'}")
    if any(not run.get("region_ok") or not run["stats"].get("ipc")
           for run in new):
        raise SystemExit("Incomplete runs saved; inspect sim.out before comparing.")


if __name__ == "__main__":
    main()
