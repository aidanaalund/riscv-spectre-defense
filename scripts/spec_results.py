import math

COMPLETE = 0.999


def _per_kilo(stats, key):
    n, insts = stats.get(key), stats.get("insts")
    return 1000.0 * n / insts if n is not None and insts else None


def aggregate(runs, size=None):
    groups = {}
    for r in runs:
        if r.get("suite") != "spec" or not r.get("region_ok"):
            continue
        if size and r.get("size") != size:
            continue
        ipc = r["stats"].get("ipc")
        if not ipc:
            continue
        groups.setdefault((r["core"], r["defense"], r["bench"]), []).append(r)

    out = {}
    for key, rs in groups.items():
        wsum = sum(r["weight"] for r in rs)
        cpi = sum(r["weight"] / r["stats"]["ipc"] for r in rs) / wsum
        row = {"ipc": 1.0 / cpi, "regions": len(rs), "coverage": wsum,
               "complete": wsum >= COMPLETE}
        for name, stat in (("l1d_mpki", "l1d_misses"), ("l2_mpki", "l2_misses"),
                           ("br_mpki", "br_mispred")):
            vals = [(r["weight"], _per_kilo(r["stats"], stat)) for r in rs]
            if all(v is not None for _, v in vals):
                row[name] = sum(w * v for w, v in vals) / wsum
        out[key] = row
    return out


def normalize(agg):
    norm = {}
    for (core, defense, bench), row in agg.items():
        base = agg.get((core, "baseline", bench))
        if not base or not (row["complete"] and base["complete"]):
            continue
        norm[(core, defense, bench)] = row["ipc"] / base["ipc"]
    return norm


def gmean(xs):
    xs = [x for x in xs if x and x > 0]
    return math.exp(sum(math.log(x) for x in xs) / len(xs)) if xs else None


def table(agg, defenses):
    norm = normalize(agg)
    lines = []
    for core in sorted({k[0] for k in agg}):
        benches = sorted({k[2] for k in agg if k[0] == core})
        defs_ = [d for d in defenses if any(k[0] == core and k[1] == d for k in agg)]
        lines.append(f"\n=== {core}: baseline IPC and IPC normalized to baseline ===")
        lines.append(f"  {'benchmark':18s} {'base IPC':>9s} " +
                     " ".join(f"{d:>10s}" for d in defs_ if d != "baseline"))
        partial = []
        for b in benches:
            base = agg.get((core, "baseline", b))
            if not base:
                cells = [f"{'-':>9s}"]
            elif base["complete"]:
                cells = [f"{base['ipc']:>9.3f}"]
            else:
                # Missing regions: this is NOT the benchmark's IPC.
                cells = [f"{base['ipc']:>8.3f}*"]
                partial.append(f"{b} baseline (coverage {base['coverage']:.2f}, "
                               f"{base['regions']} regions)")
            for d in defs_:
                if d == "baseline":
                    continue
                v = norm.get((core, d, b))
                row = agg.get((core, d, b))
                cell = f"{v:.3f}" if v else ("partial" if row else "-")
                cells.append(f"{cell:>10s}")
            lines.append(f"  {b:18s} " + " ".join(cells))
        gm = [gmean([norm.get((core, d, b)) for b in benches]) for d in defs_ if d != "baseline"]
        lines.append(f"  {'GEOMEAN':18s} {'':>9s} " +
                     " ".join(f"{g:>10.3f}" if g else f"{'-':>10s}" for g in gm))
        for d in defs_:
            for b in benches:
                row = agg.get((core, d, b))
                if d != "baseline" and row and not row["complete"]:
                    partial.append(f"{b} {d} (coverage {row['coverage']:.2f}, "
                                   f"{row['regions']} regions)")
        if partial:
            lines.append("  * / partial: regions missing (failed or not run); "
                         "excluded from normalization and GEOMEAN:")
            lines += [f"      {p}" for p in partial]
    return "\n".join(lines)
