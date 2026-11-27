import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import m5
from m5.objects import Root, SimPoint

import se_system as sysbuild


def stops(targets, every, base):
    for t in sorted(set(targets)):
        if t > base:
            yield t
    if every:
        t = (base // every + 1) * every
        while True:
            yield t
            t += every


def main():
    ap = argparse.ArgumentParser()
    sysbuild.add_workload_args(ap)
    ap.add_argument("--core", default="boom", choices=sorted(sysbuild.CORES),
                    help="only selects the default memory size and clock")
    ap.add_argument("--bbv-interval", type=int, default=0,
                    help="write SimPoint basic-block vectors every N insts (0=off)")
    when = ap.add_mutually_exclusive_group()
    when.add_argument("--checkpoint-at", type=int, nargs="*", default=[],
                      help="checkpoint when the instruction count reaches each N, then stop")
    when.add_argument("--checkpoint-every", type=int, default=0,
                      help="checkpoint every N instructions and run to the end")
    ap.add_argument("--checkpoint-dir", default=None,
                    help="directory receiving cpt.<N>/ checkpoints")
    ap.add_argument("--restore", default=None, help="start from this checkpoint")
    ap.add_argument("--restore-inst", type=int, default=0,
                    help="instruction count at which --restore was taken")
    args = ap.parse_args()
    if (args.checkpoint_at or args.checkpoint_every) and not args.checkpoint_dir:
        ap.error("--checkpoint-dir is required to take checkpoints")

    system, cpus = sysbuild.build_atomic(args)
    cpu = cpus[0]
    if args.bbv_interval:
        cpu.simpoint = SimPoint(interval=args.bbv_interval,
                                profile_file="simpoint.bb.gz")
    sysbuild.attach_process(system, cpus, args)

    root = Root(full_system=False, system=system)
    m5.instantiate(args.restore)
    base = args.restore_inst

    def insts():
        return base + cpu.getCurrentInstCount(0)

    print(f"START {insts()}", flush=True)
    for target in stops(args.checkpoint_at, args.checkpoint_every, insts()):
        cpu.scheduleInstStop(0, target - insts(), "checkpoint")
        ev = m5.simulate()
        if ev.getCause() != "checkpoint":
            print(f"EXIT {ev.getCause()}")
            print(f"INSTS {insts()}")
            return
        path = os.path.join(args.checkpoint_dir, f"cpt.{target}")
        m5.checkpoint(path)
        print(f"CKPT {target} {path}", flush=True)

    if args.checkpoint_at:
        return

    ev = m5.simulate()
    print(f"EXIT {ev.getCause()}")
    print(f"INSTS {insts()}")


main()
