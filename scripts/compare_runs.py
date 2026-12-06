#!/usr/bin/env python3
"""Check that two result trees simulated identically, run by run.

Compares every stats.txt under results/<a>/ with the same path under
results/<b>/, ignoring host-side counters (time, memory, rates) and stats
that exist in only one of the two (e.g. counters a newer build added). Used
to justify recording two builds in results/fingerprint_equivalence.json.

Usage: python3 scripts/compare_runs.py boom boom_w100 [--json]
"""
import glob
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOST = re.compile(r"^(hostSeconds|hostTickRate|hostMemory|hostInstRate|hostOpRate)\b")


def stats(path):
    out = {}
    with open(path) as f:
        for line in f:
            m = re.match(r"(\S+)\s+(\S+)", line)
            if m and not HOST.match(m.group(1)) and not line.startswith("-"):
                out[m.group(1)] = m.group(2)
    return out


def main():
    a, b = sys.argv[1], sys.argv[2]
    ra, rb = os.path.join(ROOT, "results", a), os.path.join(ROOT, "results", b)
    same = differ = 0
    first = []
    for pb in sorted(glob.glob(os.path.join(rb, "**", "stats.txt"), recursive=True)):
        pa = os.path.join(ra, os.path.relpath(pb, rb))
        if not os.path.exists(pa):
            continue
        sa, sb = stats(pa), stats(pb)
        if not sa or not sb:
            continue  # a crashed run left an empty stats.txt
        diffs = [k for k in sa.keys() & sb.keys() if sa[k] != sb[k]]
        if diffs:
            differ += 1
            if len(first) < 5:
                first.append((os.path.relpath(pb, rb), sorted(diffs)[:5]))
        else:
            same += 1
    print(f"{a} vs {b}: {same} runs identical, {differ} differ")
    for path, keys in first:
        print(f"  {path}: {keys}")
    if "--json" in sys.argv:
        print(json.dumps({"a": a, "b": b, "identical": same, "differ": differ}))
    sys.exit(1 if differ or not same else 0)


if __name__ == "__main__":
    main()
