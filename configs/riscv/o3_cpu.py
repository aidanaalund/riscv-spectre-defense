import argparse
import importlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import m5
from m5.objects import Root

import se_system as sysbuild

DEFENSES = {"baseline": "no_defense", "lfence": "lfence", "naive": "naive",
            "fence": "fence", "spt": "spt", "dom": "dom"}


def run_until(cpu, insts, cause):
    cpu.scheduleInstStop(0, insts, cause)
    ev = m5.simulate()
    return ev.getCause() == cause, ev.getCause()


def main():
    ap = argparse.ArgumentParser()
    sysbuild.add_workload_args(ap)
    ap.add_argument("--defense", default="baseline", choices=sorted(DEFENSES))
    ap.add_argument("--core", default="boom", choices=sorted(sysbuild.CORES))
    ap.add_argument("--prefetch", default=None, choices=sorted(sysbuild.PREFETCH),
                    help="hardware prefetcher preset (default: the core's PREFETCH, else none)")
    ap.add_argument("--num-cpus", type=int, default=1,
                    help="cores (threads of the one process spread across them)")
    ap.add_argument("--bp", default=None, choices=sorted(sysbuild.BPS),
                    help="default: core's predictor")
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VAL",
                    help="override a core parameter (repeatable)")
    ap.add_argument("--max-insts", type=int, default=0,
                    help="stop after N committed insts (0=run to exit); ignored with --restore")
    ap.add_argument("--restore", default=None, metavar="CKPT_DIR",
                    help="restore an atomic-CPU checkpoint taken by configs/riscv/atomic.py")
    ap.add_argument("--warmup", type=int, default=0,
                    help="with --restore: detailed warmup insts before stats are reset")
    ap.add_argument("--measure", type=int, default=0,
                    help="with --restore: measured insts after warmup (0=run to exit)")
    mods = {name: importlib.import_module("defenses." + m) for name, m in DEFENSES.items()}
    for m in mods.values():
        if hasattr(m, "add_args"):
            m.add_args(ap)
    args = ap.parse_args()

    system, cpus = sysbuild.build_o3(args)
    mods[args.defense].apply(system, cpus, args)
    sysbuild.attach_process(system, cpus, args)
    if args.max_insts and not args.restore:
        for cpu in cpus:
            cpu.max_insts_any_thread = args.max_insts

    root = Root(full_system=False, system=system)
    m5.instantiate(args.restore)
    print(f"Running {args.cmd} on RV64GC O3 ({args.core} x{args.num_cpus}, "
          f"{args.defense}, bp={args.bp}, prefetch={sysbuild.prefetch_preset(args, sysbuild.CORES[args.core])})")

    if not args.restore:
        ev = m5.simulate()
        print(f"Exited @ tick {m5.curTick()}: {ev.getCause()}")
        return

    print(f"Restored {args.restore} @ tick {m5.curTick()}")
    if args.warmup:
        ok, cause = run_until(cpus[0], args.warmup, "warmup done")
        if not ok:
            print(f"Exited @ tick {m5.curTick()}: {cause}")
            print("REGION incomplete: program ended during warmup")
            return
    m5.stats.reset()
    if args.measure:
        ok, cause = run_until(cpus[0], args.measure, "measure done")
    else:
        cause = m5.simulate().getCause()
        ok = True
    print(f"Exited @ tick {m5.curTick()}: {cause}")
    print(f"REGION {'complete' if ok else 'truncated: program ended during measurement'}")


main()
