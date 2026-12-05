#!/usr/bin/env python3
"""Plot the Spectre/lfence experiment results for the paper.

Reads results/results.json (from run_experiment.py) and emits, per core:
  - figN_hist_<core>.png : for the FIRST secret byte, the hit count of the
    correct symbol, baseline vs lfence (the headline "leak vs no-leak" figure)
  - a printed summary table of recovered strings + accuracy + cycle overhead.

Matplotlib only; no seaborn. Falls back to a text summary if matplotlib is
unavailable so the script is still useful on a bare sim box.
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESULTS = os.path.join(ROOT, "results")


def load():
    with open(os.path.join(RESULTS, "results.json")) as f:
        return json.load(f)


def summary(data):
    print(f"{'core':6} {'workload':15} {'defense':9} "
          f"{'recovered':12} {'acc':8} {'numCycles':>12}")
    for r in data["runs"]:
        poc = r.get("poc", {})
        acc = poc.get("accuracy")
        acc_s = f"{acc['correct']}/{acc['total']}" if acc else "-"
        rec = (poc.get("recovered") or "-")[:12]
        cyc = r["stats"].get("numCycles")
        print(f"{r['core']:6} {r['workload']:15} {r['defense']:9} "
              f"{rec:12} {acc_s:8} {str(cyc):>12}")


def plot(data):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as e:
        print(f"(matplotlib unavailable: {e}; text summary only)")
        return

    cores = sorted({r["core"] for r in data["runs"]})
    for core in cores:
        def pick(defense):
            cands = [r for r in data["runs"] if r["core"] == core
                     and r["defense"] == defense and r.get("poc")
                     and "pad" not in r]
            return (cands or [None])[0]
        base = pick("baseline")
        lf = pick("lfence")
        if not (base and lf and base.get("poc") and lf.get("poc")):
            continue
        bc = base["poc"]["per_char"]
        lc = lf["poc"]["per_char"]
        if not bc or not lc:
            continue
        n = min(len(bc), len(lc))
        import numpy as np
        x = np.arange(n)
        bvals = [bc[i]["hits"] for i in range(n)]
        lvals = [lc[i]["hits"] for i in range(n)]
        chars = [bc[i]["char"] for i in range(n)]
        w = 0.4
        xb = x - w/2   # centers of "No defense" bars
        xl = x + w/2   # centers of "spec.fence" bars

        fig, ax = plt.subplots(figsize=(6, 3.2))
        ax.bar(xb, bvals, w, label="No defense", color="#2980b9")
        ax.bar(xl, lvals, w, label="spec.fence", color="#c0392b")

        # Mark zero-valued bars with an X, lifted slightly off the axis line
        ymax = max(bvals + lvals) or 1
        y0 = 0.03 * ymax
        for xs, vals, color in ((xb, bvals, "#2980b9"), (xl, lvals, "#c0392b")):
            zx = [xi for xi, v in zip(xs, vals) if v == 0]
            if zx:
                ax.scatter(zx, [y0] * len(zx), marker="x", s=40,
                           color=color, linewidths=1.5, zorder=3, clip_on=False)
        if ymax == 1 and not any(bvals + lvals):
            ax.set_ylim(0, 1)  # keep markers visible if everything is zero

        # Major ticks: a tick mark centered under each bar (no labels)
        ax.set_xticks(np.concatenate([xb, xl]))
        ax.tick_params(axis="x", which="major", labelbottom=False)
        # Minor ticks: labels centered under each pair (no tick mark)
        ax.set_xticks(x, minor=True)
        ax.set_xticklabels([f"{i}\n'{c}'" for i, c in enumerate(chars)], minor=True)
        ax.tick_params(axis="x", which="minor", length=0)

        ax.set_xlabel("Recovered byte position")
        ax.set_ylabel("Hits on best symbol / REP")
        ax.set_title(f"Leaked Bytes (Spectre v1 PoC) — {core}")
        ax.legend()
        fig.tight_layout()
        out = os.path.join(RESULTS, f"fig_hist_{core}.png")
        fig.savefig(out, dpi=150)
        print(f"wrote {out}")


def plot_byte0_histogram(data):
    """Canonical Flush+Reload figure: byte-0 hit count per candidate symbol
    (0..255), baseline (sharp peak at the secret) vs spec.fence (flat)."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:
        return

    def load_hist(run):
        p = os.path.join(RESULTS, run["core"], run["workload"], "sim.out")
        h = [0] * 256
        if not os.path.exists(p):
            return None
        for line in open(p):
            if line.startswith("HIST "):
                _, sym, hits = line.split()
                h[int(sym)] = int(hits)
        return h

    def by_name(core, name):
        for r in data["runs"]:
            if r["core"] == core and r["workload"] == name and r.get("poc"):
                return r
        return None

    # One row per training schedule (both under LTAGE); columns baseline |
    # spec.fence. Both schedules leak byte 0; spec.fence flattens every row.
    rows = [("LTAGE, periodic training",        "spectre_base_ltage",  "spectre_lfence_ltage"),
            ("LTAGE, randomized + decorrelate", "spectre_rand_ltage",  "spectre_rand_lfence_ltage")]
    BASE_C, FENCE_C = "#eb6834", "#2a78d6"    # categorical slots 2 / 1
    INK, MUTED = "#0b0b0b", "#52514e"

    cores = sorted({r["core"] for r in data["runs"]})
    for core in cores:
        avail = [(lbl, by_name(core, b), by_name(core, f)) for lbl, b, f in rows]
        avail = [(lbl, b, f) for lbl, b, f in avail if b and f]
        hists = [(lbl, b, f, load_hist(b), load_hist(f)) for lbl, b, f in avail]
        hists = [h for h in hists if h[3] and h[4] and any(h[3])]
        if not hists:
            continue
        ymax = max(max(hb + hl) for _, _, _, hb, hl in hists) * 1.25
        fig, axes = plt.subplots(len(hists), 2, figsize=(8.5, 2.3 * len(hists) + 0.6),
                                 sharex=True, sharey=True, squeeze=False)
        secret0 = None
        for k, (lbl, b, f, hb, hl) in enumerate(hists):
            secret0 = secret0 or (b["poc"].get("expected") or " ")[0]
            for j, (h, run, col, tag) in enumerate(
                    [(hb, b, BASE_C, "baseline"), (hl, f, FENCE_C, "spec.fence")]):
                ax = axes[k][j]
                ax.bar(range(256), h, color=col, width=1.0)
                ax.set_ylim(0, ymax)
                ax.set_xlim(-2, 258)
                for s in ("top", "right"):
                    ax.spines[s].set_visible(False)
                ax.tick_params(colors=MUTED, labelsize=8)
                peak = h.index(max(h))
                if max(h) > 0 and run["defense"] == "baseline":
                    ax.annotate(f"'{chr(peak)}' (0x{peak:02x}) = {max(h)}/16",
                                xy=(peak, max(h)), xytext=(peak + 25, max(h) * 0.95),
                                fontsize=8, color=INK,
                                arrowprops=dict(arrowstyle="->", color=MUTED))
                else:
                    ax.text(128, ymax * 0.55, "no leak (flat)", ha="center",
                            fontsize=8, color=MUTED)
                acc = (run["poc"].get("accuracy") or {})
                ax.set_title(f"{tag} — {lbl}  [{acc.get('correct','?')}/"
                             f"{acc.get('total','?')} bytes]", fontsize=9, color=INK)
                if j == 0:
                    ax.set_ylabel("hits / REP", fontsize=8, color=MUTED)
                if k == len(hists) - 1:
                    ax.set_xlabel("candidate symbol (byte value)", fontsize=8, color=MUTED)
        fig.suptitle(f"Flush+Reload of secret byte 0 ('{secret0}') — {core}", color=INK)
        fig.tight_layout()
        out = os.path.join(RESULTS, f"fig_byte0_{core}.png")
        fig.savefig(out, dpi=150)
        plt.close(fig)
        print(f"wrote {out}")


def plot_ltage(data):
    """The predictor-resistance figure: under the core's own default LTAGE,
    naive periodic mistraining leaks only byte 0, but randomized run-length +
    history-decorrelation mistraining recovers the whole secret -- and the
    spec.fence defense still blocks it. Grouped bars of best-symbol hits per
    byte position for the three LTAGE runs."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import numpy as np
    except Exception:
        return

    def by_name(name, core):
        for r in data["runs"]:
            if r["core"] == core and r["workload"] == name and r.get("poc"):
                return r
        return None

    series = [("spectre_base_ltage",        "periodic (naive)",        "#c0392b"),
              ("spectre_rand_ltage",         "randomized + decorrelate", "#e67e22"),
              ("spectre_rand_lfence_ltage",  "randomized + spec.fence",  "#2980b9")]
    for core in sorted({r["core"] for r in data["runs"]}):
        runs = [(by_name(n, core), lbl, col) for n, lbl, col in series]
        if not all(r for r, _, _ in runs):
            continue
        n = min(len(r["poc"]["per_char"]) for r, _, _ in runs)
        if n == 0:
            continue
        x = np.arange(n)
        w = 0.26
        fig, ax = plt.subplots(figsize=(7, 3.2))
        for k, (r, lbl, col) in enumerate(runs):
            pc = r["poc"]["per_char"]
            vals = [pc[i]["hits"] for i in range(n)]
            acc = r["poc"].get("accuracy") or {}
            tag = f"{acc.get('correct','?')}/{acc.get('total','?')}"
            ax.bar(x + (k - 1) * w, vals, w, label=f"{lbl}  [{tag}]", color=col)
        # expected secret chars from whichever run recovered them
        secret = next((r["poc"]["expected"] for r, _, _ in runs
                       if r["poc"].get("expected")), "")
        ax.set_xticks(x)
        ax.set_xticklabels([f"{i}\n'{secret[i]}'" if i < len(secret) else str(i)
                            for i in range(n)])
        ax.set_xlabel("secret byte position")
        ax.set_ylabel("hits on best symbol / REP")
        ax.set_title(f"Mistraining vs Defense")
        ax.legend(fontsize=8)
        fig.tight_layout()
        out = os.path.join(RESULTS, f"fig_ltage_{core}.png")
        fig.savefig(out, dpi=150)
        print(f"wrote {out}")


def plot_window(data):
    """BOOM vs P870 speculation window: bytes recovered by the baseline PoC as
    N independent nops are inserted between the bounds check and the gadget
    load (LTAGE). The leak survives exactly while the padded gadget still fits
    in the core's ROB, so the cutoff lands just under each core's ROB size."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:
        return
    sys.path.insert(0, os.path.join(ROOT, "configs"))
    try:
        from common import default as boom_cfg, p870 as p870_cfg
        rob = {"boom": boom_cfg.CORE["numROBEntries"],
               "p870": p870_cfg.CORE["numROBEntries"]}
    except Exception:
        rob = {"boom": 96, "p870": 1120}

    INK, MUTED, GRID = "#0b0b0b", "#52514e", "#e4e3de"
    style = {"boom": ("BOOM (LargeBoom-like)", "#2a78d6", "o"),
             "p870": ("SiFive P870-like",      "#eb6834", "s")}
    series = {}
    for r in data["runs"]:
        if "pad" in r and r.get("poc") and r["poc"].get("accuracy"):
            series.setdefault(r["core"], []).append(
                (r["pad"], r["poc"]["accuracy"]["correct"]))
    if not series:
        return

    cores = [c for c in ("boom", "p870") if c in series]
    fig, axes = plt.subplots(len(cores), 1, figsize=(7.5, 1.9 * len(cores) + 0.8),
                             sharex=True, squeeze=False)
    ticks = [0, 16, 32, 64, 128, 256, 512, 1024]
    for ax, core in zip(axes[:, 0], cores):
        pts = sorted(series[core])
        xs, ys = [p for p, _ in pts], [a for _, a in pts]
        lbl, col, mk = style[core]
        ax.step(xs, ys, where="post", color=col, lw=2, zorder=3)
        ax.plot(xs, ys, mk, color=col, ms=5, mec="white", mew=1, zorder=4)
        last_leak = max((p for p, a in pts if a > 0), default=None)
        first_block = min((p for p, a in pts if a == 0 and
                           (last_leak is None or p > last_leak)), default=None)
        ax.axvline(rob[core], color=MUTED, lw=1, ls="--", zorder=2)
        ax.text(rob[core] * 1.03, 4, f"ROB = {rob[core]}", fontsize=8,
                color=MUTED, va="center")
        if last_leak is not None and first_block is not None:
            ax.text(0.01, 0.5, f"leaks with ≤ {last_leak} nops\n"
                    f"blocked at ≥ {first_block} nops", transform=ax.transAxes,
                    fontsize=8, color=INK, va="center")
        ax.set_title(f"{lbl} (ROB {rob[core]})", fontsize=9, color=INK, loc="left")
        ax.set_xscale("symlog", base=2, linthresh=16)
        ax.set_xticks(ticks)
        ax.set_xticklabels([str(t) for t in ticks])
        ax.set_xlim(-1, 1500)
        ax.set_ylim(-0.6, 9)
        ax.set_yticks([0, 4, 8])
        ax.set_ylabel("bytes leaked\n(of 8)", fontsize=8, color=MUTED)
        ax.grid(axis="y", color=GRID, lw=0.8, zorder=0)
        for sp in ("top", "right"):
            ax.spines[sp].set_visible(False)
        ax.tick_params(colors=MUTED, labelsize=8)
    axes[-1, 0].set_xlabel("independent nops between bounds check and gadget load",
                           fontsize=9, color=MUTED)
    fig.suptitle("Spectre v1 speculation window: BOOM vs P870 (LTAGE, no defense)",
                 fontsize=10, color=INK)
    fig.tight_layout()
    out = os.path.join(RESULTS, "fig_window_boom_vs_p870.png")
    fig.savefig(out, dpi=150)
    plt.close(fig)
    print(f"wrote {out}")




# --------------------------------------------------------------- perf ----
# Figures for the SPEC grid (F1-F4) and the report tables (T1-T3), from
# results/results.json. Per benchmark, every number is a SimPoint-weighted
# aggregate over regions; a benchmark/defense whose regions are not all present
# is left out (never plotted as if it were whole).

SURFACE, INK, INK2, GRIDC = "#fcfcfb", "#0b0b0b", "#52514e", "#d8d7d2"
# Baseline is the reference, drawn in a neutral ink, not a categorical slot.
BASELINE_COLOR = "#8a8984"
# Categorical slots by defense identity, never re-assigned when a filter drops
# a series. Validated with the dataviz skill's validate_palette.js in this
# plotting order (light, surface #fcfcfb): worst adjacent CVD dE 12.6,
# normal-vision 23.0. Orange, aqua and magenta are under 3:1 contrast on the
# surface, so every figure has a table view in results/tables.md.
DEFENSE_COLOR = {
    "fence":     "#b3d4ff",
    "spt_l1":    "#ff7f0e",
    "dom":       "#578e9b",
    "dom_lvp":   "#e60049",
    "dom_vp100": "#87bc45",
}
GRID_DEFENSES = list(DEFENSE_COLOR)          # plotting order (F1, F2, F4)
DEFENSE_LABEL = {
    "baseline":  "Baseline (no defense)",
    "lfence":    "spec.fence (software)",
    "naive":     "Naive delay (ROB head)",
    "fence":     "Fence",
    "spt_none":  "SPT, no untaint",
    "spt_fwd":   "SPT, forward untaint",
    "spt":       "SPT, no shadow L1",
    "spt_ideal": "SPT, ideal untaint",
    "spt_l1":    "SPT (shadow L1)",
    "spt_mem":   "SPT, shadow memory",
    "dom":       "Delay-on-Miss",
    "dom_vp50":  "DoM + oracle VP 50%",
    "dom_vp100": "DoM + oracle VP",
    "dom_lvp":   "DoM + last-value VP",
}
# Every defense, in table order (tables show pilot-only defenses too).
DEFENSE_ORDER = ["baseline", "lfence", "naive", "fence", "spt_none", "spt_fwd",
                 "spt", "spt_ideal", "spt_l1", "spt_mem", "dom", "dom_vp50",
                 "dom_lvp", "dom_vp100"]
CORE_LABEL = {"boom": "BOOM", "p870": "P870"}


def _gmean(xs):
    xs = [x for x in xs if x]
    if not xs:
        return None
    prod = 1.0
    for x in xs:
        prod *= x
    return prod ** (1.0 / len(xs))


def _mpl():
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import numpy as np
        return plt, np
    except Exception as e:
        print(f"(matplotlib unavailable: {e}; tables only)")
        return None, None


def _style(ax, ylabel):
    ax.set_facecolor(SURFACE)
    ax.set_ylabel(ylabel, fontsize=8.5, color=INK)
    ax.tick_params(axis="y", labelsize=8, colors=INK2, length=0)
    ax.tick_params(axis="x", length=0, labelsize=8, colors=INK2)
    ax.grid(axis="y", color=GRIDC, lw=0.6, zorder=0)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(GRIDC)


def _save(fig, name):
    out = os.path.join(RESULTS, name)
    fig.savefig(out, dpi=200, bbox_inches="tight", facecolor=SURFACE)
    import matplotlib.pyplot as plt
    plt.close(fig)
    print(f"wrote {out}")


def _sizes(data):
    return sorted({r.get("size") for r in data["runs"] if r.get("suite") == "spec"} - {None})


def _short(bench):
    return bench.split(".", 1)[-1].replace("_r", "")


def spec_view(data, size):
    """(agg, norm, cores, benches) for one input size."""
    import spec_results
    agg = spec_results.aggregate(data["runs"], size)
    norm = spec_results.normalize(agg)
    cores = sorted({k[0] for k in agg})
    benches = sorted({k[2] for k in agg})
    return agg, norm, cores, benches


def region_rate(data, size, core, defense, bench, value):
    """SimPoint-weighted mean over a benchmark's regions of value(rec), or
    None unless that (core, defense, bench) is complete."""
    import spec_results
    runs = [r for r in data["runs"] if r.get("suite") == "spec" and r.get("size") == size
            and r["core"] == core and r["defense"] == defense and r.get("bench") == bench
            and r.get("region_ok")]
    if sum(r["weight"] for r in runs) < spec_results.COMPLETE:
        return None
    vals = [(r["weight"], value(r)) for r in runs]
    if any(v is None for _, v in vals):
        return None
    return sum(w * v for w, v in vals) / sum(w for w, _ in vals)


def _per_ki(stat):
    def f(r):
        n, insts = r["stats"].get(stat), r["stats"].get("insts")
        return 1000.0 * n / insts if n is not None and insts else None
    return f


def _spt(stat):
    def f(r):
        n, insts = r["stats"]["spt"].get(stat), r["stats"].get("insts")
        return 1000.0 * n / insts if n is not None and insts else None
    return f


# ---- F1: normalized IPC per benchmark, per core -------------------------------
def plot_perf(data):
    plt, np = _mpl()
    if not plt:
        return
    for size in _sizes(data):
        agg, norm, cores, benches = spec_view(data, size)
        for core in cores:
            defs_ = [d for d in GRID_DEFENSES
                     if any((core, d, b) in norm for b in benches)]
            loads = [b for b in benches if (core, "baseline", b) in norm]
            if not defs_ or not loads:
                continue
            cats = [_short(b) for b in loads] + ["GeoMean"]
            x = np.arange(len(cats))
            group_w = 0.8
            slot = group_w / len(defs_)
            fig, ax = plt.subplots(figsize=(1.6 + 1.05 * len(cats), 3.4))
            fig.patch.set_facecolor(SURFACE)
            top = 1.0
            for k, d in enumerate(defs_):
                vals = [norm.get((core, d, b), float("nan")) for b in loads]
                gm = _gmean([norm.get((core, d, b)) for b in loads])
                vals.append(gm if gm else float("nan"))
                top = max(top, max((v for v in vals if v == v), default=1.0))
                bars = ax.bar(x - group_w / 2 + slot * (k + 0.5), vals, slot * 0.86,
                              color=DEFENSE_COLOR[d], label=DEFENSE_LABEL[d],
                              linewidth=0, zorder=2)
                if gm:   # selective direct labels: the GeoMean group only, rotated
                    # so five adjacent labels never collide.
                    ax.annotate(f"{gm:.2f}", (bars[-1].get_x() + bars[-1].get_width() / 2, gm),
                                ha="center", va="bottom", fontsize=6.5, color=INK2,
                                rotation=90, xytext=(0, 2), textcoords="offset points")
            ax.axhline(1.0, color=INK2, lw=1, ls=(0, (4, 3)), zorder=1)
            ax.annotate("baseline = 1.0", (x[0] - 0.45, 1.0), ha="left", va="bottom",
                        fontsize=7, color=INK2, xytext=(0, 2), textcoords="offset points")
            _style(ax, "IPC, normalized to baseline")
            ax.set_xticks(x)
            ax.set_xticklabels(cats)
            ax.set_ylim(0, top * 1.12)
            ax.set_title(f"Cost of each defense on {CORE_LABEL.get(core, core)} "
                         f"(SPEC CPU2017, {size} inputs)", fontsize=10, color=INK, pad=8)
            ax.legend(fontsize=7.5, frameon=False, ncol=min(len(defs_), 3),
                      loc="upper center", bbox_to_anchor=(0.5, -0.12), labelcolor=INK2)
            _save(fig, f"fig1_perf_{core}_{size}.png")


# ---- F2: geomean overhead, BOOM vs P870 ----------------------------------------
def _spread(vals, gap):
    """Label positions for points at `vals`: at least `gap` apart, in the same
    order, and each run of crowded labels centred on its points' mean."""
    order = sorted(range(len(vals)), key=lambda i: vals[i])

    def extent(c):
        start = sum(vals[j] for j in c) / len(c) - gap * (len(c) - 1) / 2
        return start, start + gap * (len(c) - 1)

    clusters = []
    for i in order:
        clusters.append([i])
        while len(clusters) > 1 and extent(clusters[-2])[1] + gap > extent(clusters[-1])[0]:
            clusters[-2:] = [clusters[-2] + clusters[-1]]
    out = [0.0] * len(vals)
    for c in clusters:
        start = extent(c)[0]
        for k, j in enumerate(c):
            out[j] = start + k * gap
    return out


def plot_scaling(data):
    """Slope chart: each defense's geomean slowdown on BOOM and on P870. A line
    that rises means the defense costs more on the bigger window (RQ3)."""
    plt, np = _mpl()
    if not plt:
        return
    for size in _sizes(data):
        agg, norm, cores, benches = spec_view(data, size)
        cores = [c for c in ("boom", "p870") if c in cores]
        if len(cores) < 2:
            continue
        pts = {}
        for d in GRID_DEFENSES:
            ys = []
            for c in cores:
                # Same benchmark set on both cores, or the comparison is unfair.
                common = [b for b in benches if all((cc, d, b) in norm for cc in cores)]
                gm = _gmean([norm[(c, d, b)] for b in common])
                ys.append(100.0 * (1.0 - gm) if gm else None)
            if all(y is not None for y in ys):
                pts[d] = ys
        if not pts:
            continue
        fig, ax = plt.subplots(figsize=(4, 6.5))
        fig.patch.set_facecolor(SURFACE)
        for d, ys in pts.items():
            ax.plot([0, 1], ys, color=DEFENSE_COLOR[d], lw=2, zorder=2,
                    marker="o", ms=7, mec=SURFACE, mew=2, label=DEFENSE_LABEL[d])
        # Direct labels, spread apart so they never collide. Leaders start at
        # the label's inner edge (relpos), so one never cuts through another label.
        span = max(max(v) for v in pts.values()) - min(min(v) for v in pts.values()) or 1
        gap = 0.8 * span
        names = list(pts)
        right = _spread([pts[d][1] for d in names], gap)
        for d, y in zip(names, right):
            ax.annotate(f"{DEFENSE_LABEL[d]}  {pts[d][1]:.1f}%", (1, pts[d][1]),
                        xytext=(1.06, y), textcoords="data", ha="left", va="center",
                        fontsize=7.5, color=INK2,
                        arrowprops=dict(arrowstyle="-", color=GRIDC, lw=0.6,
                                        relpos=(0, 0.5), shrinkA=1, shrinkB=4))
        # Left: values only (the right side names them); equal values share a label.
        uniq = {}
        for d in names:
            uniq.setdefault(f"{pts[d][0]:.1f}%", pts[d][0])
        left = _spread(list(uniq.values()), gap)
        for (txt, v), y in zip(uniq.items(), left):
            ax.annotate(txt, (0, v), xytext=(-0.06, y), textcoords="data",
                        ha="right", va="center", fontsize=7, color=INK2,
                        arrowprops=dict(arrowstyle="-", color=GRIDC, lw=0.6,
                                        relpos=(1, 0.5), shrinkA=1, shrinkB=4))
        _style(ax, "Geomean slowdown vs. baseline (%)")
        ax.set_xticks([0, 1])
        ax.set_xticklabels([f"{CORE_LABEL[c]}\n" + ("96-entry ROB" if c == "boom"
                                                    else "1120 in flight") for c in cores])
        ax.set_xlim(-0.2, 1.1)
        all_y = [v for vs in pts.values() for v in vs] + list(right) + list(left)
        lo = min(0, min(all_y))
        hi = max(all_y)
        pad = 0.01 * ((hi - lo) or 1)
        ax.set_ylim(lo - (pad if lo < 0 else 0), hi + pad)
        _save(fig, f"fig2_scaling_{size}.png")


# ---- F3: mechanism -------------------------------------------------------------
MECHANISM = [
    # (panel title, defense, value per region, y label)
    ("SPT: transmitters delayed", "spt_l1", _spt("delayedTransmitters"),
     "per 1k instructions"),
    ("SPT: untaints from the shadow L1", "spt_l1",
     lambda r: (100.0 * r["stats"]["spt"].get("shadowUntaints", 0) /
                max(1.0, sum(r["stats"]["spt"].get(k, 0) for k in
                             ("vpUntaints", "fwdUntaints", "bwdUntaints", "shadowUntaints")))),
     "% of all untaints"),
    ("DoM: shadowed loads that missed L1", "dom",
     lambda r: (100.0 * r["stats"]["spt"].get("domSpecMisses", 0) / r["stats"]["loads"]
                if r["stats"].get("loads") else None),
     "% of committed loads"),
    ("DoM + last-value VP: misses predicted", "dom_lvp",
     lambda r: (100.0 * r["stats"]["spt"].get("vpPredictions", 0) /
                r["stats"]["spt"]["vpQueries"]
                if r["stats"]["spt"].get("vpQueries") else None),
     "% of shadowed misses"),
]


def mechanism_values(data, size):
    _, _, cores, benches = spec_view(data, size)
    out = {}
    for title, d, f, _ in MECHANISM:
        for c in cores:
            for b in benches:
                v = region_rate(data, size, c, d, b, f)
                if v is not None:
                    out[(title, c, b)] = v
    return out, cores, benches


def plot_mechanism(data):
    """2x2 small multiples, one measure each, colored by the defense measured.
    Solid bars = BOOM, hatched = P870 (texture, so core never relies on color)."""
    plt, np = _mpl()
    if not plt:
        return
    for size in _sizes(data):
        vals, cores, benches = mechanism_values(data, size)
        if not vals:
            continue
        fig, axes = plt.subplots(2, 2, figsize=(9.5, 5.6))
        fig.patch.set_facecolor(SURFACE)
        x = np.arange(len(benches))
        w = 0.38
        for ax, (title, d, _, ylab) in zip(axes.flat, MECHANISM):
            for k, c in enumerate(cores):
                ys = [vals.get((title, c, b), float("nan")) for b in benches]
                ax.bar(x + (k - (len(cores) - 1) / 2) * w, ys, w * 0.9,
                       color=DEFENSE_COLOR[d], hatch="////" if c == "p870" else None,
                       edgecolor=SURFACE if c == "p870" else None, linewidth=0, zorder=2,
                       label=CORE_LABEL.get(c, c))
            _style(ax, ylab)
            ax.set_title(title, fontsize=9, color=INK, loc="left")
            ax.set_xticks(x)
            ax.set_xticklabels([_short(b) for b in benches])
        axes.flat[0].legend(fontsize=7.5, frameon=False, labelcolor=INK2,
                            loc="upper right")
        fig.suptitle(f"Defense-specific metrics (SPEC CPU2017, {size} inputs)",
                     fontsize=10, color=INK)
        fig.tight_layout()
        _save(fig, f"fig3_mechanism_{size}.png")


# ---- F4: L1D MPKI per benchmark x defense --------------------------------------
def plot_l1d(data):
    plt, np = _mpl()
    if not plt:
        return
    for size in _sizes(data):
        agg, _, cores, benches = spec_view(data, size)
        for core in cores:
            defs_ = ["baseline"] + [d for d in GRID_DEFENSES
                                    if any((core, d, b) in agg for b in benches)]
            loads = [b for b in benches if agg.get((core, "baseline", b), {}).get("complete")]
            if len(defs_) < 2 or not loads:
                continue
            x = np.arange(len(loads))
            group_w = 0.8
            slot = group_w / len(defs_)
            fig, ax = plt.subplots(figsize=(1.6 + 1.05 * len(loads), 3.4))
            fig.patch.set_facecolor(SURFACE)
            for k, d in enumerate(defs_):
                ys = [agg[(core, d, b)].get("l1d_mpki", float("nan"))
                      if agg.get((core, d, b), {}).get("complete") else float("nan")
                      for b in loads]
                ax.bar(x - group_w / 2 + slot * (k + 0.5), ys, slot * 0.86,
                       color=BASELINE_COLOR if d == "baseline" else DEFENSE_COLOR[d],
                       label=DEFENSE_LABEL[d], linewidth=0, zorder=2)
            _style(ax, "L1D misses per 1k instructions")
            ax.set_xticks(x)
            ax.set_xticklabels([_short(b) for b in loads])
            ax.set_title(f"L1D misses by defense on {CORE_LABEL.get(core, core)} "
                         f"({size} inputs)", fontsize=10, color=INK, pad=8)
            ax.legend(fontsize=7.5, frameon=False, ncol=3, loc="upper center",
                      bbox_to_anchor=(0.5, -0.12), labelcolor=INK2)
            _save(fig, f"fig4_l1d_{core}_{size}.png")


# ---- T1-T3 and the figures' table views ----------------------------------------
def _md(headers, rows):
    out = ["| " + " | ".join(headers) + " |",
           "|" + "|".join("---" for _ in headers) + "|"]
    out += ["| " + " | ".join(str(c) for c in row) + " |" for row in rows]
    return "\n".join(out)


def table_cores():
    """T1, straight from configs/common/*.py, with each line's own comment
    (where the value is tagged sourced or ASSUMED)."""
    import importlib.util
    import re as _re
    cfg = os.path.join(ROOT, "configs", "common")
    # se_system.py needs gem5's m5 package, so read the constant as text.
    m = _re.search(r'^DRAM_BANDWIDTH\s*=\s*"([^"]+)"',
                   open(os.path.join(ROOT, "configs", "riscv", "se_system.py")).read(), _re.M)
    DRAM_BANDWIDTH = m.group(1) if m else "?"
    mods, srcs = {}, {}
    for core, fname in (("boom", "default.py"), ("p870", "p870.py")):
        path = os.path.join(cfg, fname)
        spec = importlib.util.spec_from_file_location(f"core_{core}", path)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        mods[core] = m
        srcs[core] = open(path).read().splitlines()

    def note(core, key):
        for line in srcs[core]:
            if _re.match(rf"\s*{_re.escape(key)}\s*=", line) and "#" in line:
                # First comment only: a trailing "# TODO ..." is a note to
                # ourselves, not a source.
                return line.split("#")[1].strip()
        return ""

    def cache(m, lvl):
        # gem5 looks up tags and data in parallel by default, so report the
        # configured latencies rather than a derived total.
        c = m.CACHE[lvl]
        return (f"{c['size']} {c['assoc']}-way, tag/data/resp "
                f"{c['tag_latency']}/{c['data_latency']}/{c['response_latency']} cyc, "
                f"{c['mshrs']} MSHRs")

    rows = []
    for key, get in [
        ("Clock", lambda m: m.CLOCK),
        ("fetchWidth", lambda m: m.CORE["fetchWidth"]),
        ("decodeWidth", lambda m: m.CORE["decodeWidth"]),
        ("issueWidth", lambda m: m.CORE["issueWidth"]),
        ("commitWidth", lambda m: m.CORE["commitWidth"]),
        ("numROBEntries", lambda m: m.CORE["numROBEntries"]),
        ("numIQEntries", lambda m: m.CORE["numIQEntries"]),
        ("LQEntries", lambda m: m.CORE["LQEntries"]),
        ("SQEntries", lambda m: m.CORE["SQEntries"]),
        ("numPhysIntRegs", lambda m: m.CORE["numPhysIntRegs"]),
        ("numPhysFloatRegs", lambda m: m.CORE["numPhysFloatRegs"]),
        ("l1i", lambda m: cache(m, "l1i")),
        ("l1d", lambda m: cache(m, "l1d")),
        ("l2", lambda m: cache(m, "l2")),
        ("MEM_LATENCY", lambda m: m.MEM_LATENCY),
        ("BRANCH_PRED", lambda m: m.BRANCH_PRED),
    ]:
        k = "CLOCK" if key == "Clock" else key
        rows.append([key] + [f"{get(mods[c])}" + (f" ({note(c, k)})" if note(c, k) else "")
                             for c in ("boom", "p870")])
    rows.append(["DRAM bandwidth", DRAM_BANDWIDTH + " (ASSUMED)", DRAM_BANDWIDTH + " (ASSUMED)"])
    return _md(["Parameter", "BOOM", "P870"], rows)


def table_security(data):
    """T2: bytes recovered, PoC x defense, per core."""
    poc = [r for r in data["runs"] if r.get("suite") == "poc" and r.get("poc")]
    out = []
    for core in sorted({r["core"] for r in poc}):
        loads = sorted({r["workload"] for r in poc if r["core"] == core})
        defs_ = [d for d in DEFENSE_ORDER if any(r["core"] == core and r["defense"] == d
                                                 for r in poc)]
        rows = []
        for w in loads:
            row = [w]
            for d in defs_:
                hit = [r for r in poc if r["core"] == core and r["workload"] == w
                       and r["defense"] == d]
                a = hit[0]["poc"].get("accuracy") if hit else None
                row.append("FAILED" if hit and hit[0].get("failure")
                           else f"{a['correct']}/{a['total']}" if a else "-")
            rows.append(row)
        out.append(f"**{CORE_LABEL.get(core, core)}**\n\n" + _md(["PoC"] + defs_, rows))
    return "\n\n".join(out)


def table_characterization(data, size):
    """T3: baseline behaviour per benchmark and core."""
    agg, _, cores, benches = spec_view(data, size)
    rows = []
    for b in benches:
        for c in cores:
            a = agg.get((c, "baseline", b))
            if not a:
                continue
            f = lambda k: f"{a[k]:.1f}" if a.get(k) is not None else "-"
            flag = "" if a["complete"] else f" (partial, cov {a['coverage']:.2f})"
            rows.append([_short(b), CORE_LABEL.get(c, c), f"{a['ipc']:.3f}{flag}",
                         f("l1d_mpki"), f("l2_mpki"), f("br_mpki")])
    return _md(["Benchmark", "Core", "Baseline IPC", "L1D MPKI", "L2 MPKI",
                "Branch MPKI"], rows)


def table_norm(data, size):
    """Table view of F1/F2: normalized IPC, every defense present."""
    agg, norm, cores, benches = spec_view(data, size)
    out = []
    for c in cores:
        defs_ = [d for d in DEFENSE_ORDER if d != "baseline"
                 and any((c, d, b) in norm for b in benches)]
        if not defs_:
            continue
        rows = [[_short(b)] + [f"{norm[(c, d, b)]:.3f}" if (c, d, b) in norm else "-"
                               for d in defs_] for b in benches]
        rows.append(["GeoMean"] + [f"{g:.3f}" if (g := _gmean([norm.get((c, d, b))
                                                            for b in benches])) else "-"
                                 for d in defs_])
        out.append(f"**{CORE_LABEL.get(c, c)}**: IPC / baseline IPC\n\n"
                   + _md(["Benchmark"] + defs_, rows))
    return "\n\n".join(out)


def table_mechanism(data, size):
    vals, cores, benches = mechanism_values(data, size)
    rows = []
    for title, d, _, unit in MECHANISM:
        for c in cores:
            rows.append([title, CORE_LABEL.get(c, c)] +
                        [f"{vals[(title, c, b)]:.2f}" if (title, c, b) in vals else "-"
                         for b in benches])
    return _md(["Measure", "Core"] + [_short(b) for b in benches], rows)


def write_tables(data):
    parts = ["# Report tables (generated by scripts/plot_results.py)",
             "## T1: core parameters\n\n" + table_cores(),
             "## T2: security matrix (secret bytes recovered)\n\n" + table_security(data)]
    for size in _sizes(data):
        parts += [f"## T3: benchmark characterization ({size} inputs)\n\n"
                  + table_characterization(data, size),
                  f"## F1/F2 data: normalized IPC ({size} inputs)\n\n" + table_norm(data, size),
                  f"## F3 data: mechanism ({size} inputs)\n\n" + table_mechanism(data, size)]
    out = os.path.join(RESULTS, "tables.md")
    with open(out, "w") as f:
        f.write("\n\n".join(parts) + "\n")
    print(f"wrote {out}")


if __name__ == "__main__":
    if not os.path.exists(os.path.join(RESULTS, "results.json")):
        sys.exit("results/results.json not found; run scripts/run_experiment.py")
    d = load()
    summary(d)
    plot(d)
    plot_byte0_histogram(d)
    plot_ltage(d)
    plot_window(d)
    plot_perf(d)
    plot_scaling(d)
    plot_mechanism(d)
    plot_l1d(d)
    write_tables(d)
