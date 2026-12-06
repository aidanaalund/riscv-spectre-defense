def add_args(ap):
    g = ap.add_argument_group("delay-on-miss (--defense dom)")
    g.add_argument("--shadows", default="spectre", choices=["spectre", "paper"],
                   help="shadow casters for naive/fence/dom")
    g.add_argument("--m-shadows", action="store_true",
                   help="add the paper's M-shadow (x86-TSO load-load order): a "
                        "load without its data shadows all younger insts")
    g.add_argument("--vp", default="none", choices=["none", "oracle", "lastvalue"])
    g.add_argument("--vp-coverage", type=float, default=1.0,
                   help="oracle: fraction of shadowed misses predicted")
    g.add_argument("--vp-error-rate", type=float, default=0.0,
                   help="fraction of predictions corrupted on purpose (testing)")
    g.add_argument("--vp-seed", type=int, default=1)
    g.add_argument("--vp-confidence", type=int, default=7,
                   help="lastvalue: matching commits before predicting")


def apply(system, cpus, args):
    for cpu in cpus:
        cpu.specDefense = "dom"
        cpu.specShadows = args.shadows
        cpu.specMShadows = args.m_shadows
        cpu.specL1D = cpu.dcache
        cpu.vpPredictor = args.vp
        cpu.vpCoverage = args.vp_coverage
        cpu.vpErrorRate = args.vp_error_rate
        cpu.vpSeed = args.vp_seed
        cpu.vpConfidence = args.vp_confidence
