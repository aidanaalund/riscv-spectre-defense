"""Speculative Privacy Tracking (Choudhary et al., MICRO'21), in hardware.

Implemented in gem5/src/cpu/o3/spt.{hh,cc}; see docs/spectre-defense-port-plan.md.
The flags below mirror the original artifact's run_spt.py so configurations map
onto the paper's:

  paper config          flags
  SecureBaseline        --spt-untaint none
  Fwd, NoShadowL1       --spt-untaint fwd
  Bwd, NoShadowL1       --spt-untaint bwd        (default)
  Bwd, ShadowL1 (SPT)   --spt-untaint bwd --spt-shadow l1
  Bwd, ShadowMem        --spt-untaint bwd --spt-shadow mem
  Ideal, ShadowMem      --spt-untaint ideal --spt-shadow mem
"""


def add_args(ap):
    g = ap.add_argument_group("SPT (--defense spt)")
    g.add_argument("--spt-threat-model", default="spectre",
                   choices=["spectre", "futuristic"])
    g.add_argument("--spt-untaint", default="bwd",
                   choices=["none", "fwd", "bwd", "ideal"])
    g.add_argument("--spt-untaint-width", type=int, default=3,
                   help="untaint broadcasts per cycle (original artifact: 3)")
    g.add_argument("--spt-no-implicit", action="store_true",
                   help="disable Lazy deferral of tainted branch squashes")
    g.add_argument("--spt-shadow", default="none", choices=["none", "l1", "mem"],
                   help="taint tracking of memory data: l1 = shadow L1 "
                        "(the paper's full SPT), mem = bottomless shadow memory")


def apply(system, cpus, args):
    for cpu in cpus:
        cpu.specDefense = "spt"
        cpu.sptThreatModel = args.spt_threat_model
        cpu.sptUntaint = args.spt_untaint
        cpu.sptUntaintWidth = args.spt_untaint_width
        cpu.sptLazyImplicitFlow = not args.spt_no_implicit
        cpu.sptShadow = args.spt_shadow
        if args.spt_shadow != "none":
            cpu.specL1D = cpu.dcache
