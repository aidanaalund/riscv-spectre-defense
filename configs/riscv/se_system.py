import os
import shlex
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from m5.objects import (
    AddrRange, BiModeBP, BOPPrefetcher, BranchPredictor, Cache, IQUnit, L2XBar, LTAGE,
    Process, RiscvAtomicSimpleCPU, RiscvO3CPU, SEWorkload, SimpleMemory, SrcClockDomain,
    StridePrefetcher, System, SystemXBar, TaggedPrefetcher, TournamentBP, VoltageDomain,
)

from common import default as BOOM
from common import p870 as P870

CORES = {"boom": BOOM, "p870": P870}

BPS = {"LTAGE": LTAGE, "Tournament": TournamentBP, "BiMode": BiModeBP}


def nextline():
    return TaggedPrefetcher(degree=1, prefetch_on_access=True)


def stride():
    return StridePrefetcher(degree=4, prefetch_on_access=True)


def bop():
    return BOPPrefetcher()


PREFETCH = {
    "none": {},
    "nextline": {"l1d": nextline},
    "stride": {"l1d": stride},
    "stride-bop": {"l1d": stride, "l2": bop},
}


class L1ICache(Cache):
    pass


class L1DCache(Cache):
    honor_spec_hit_only = True


class L2Cache(Cache):
    pass


def add_workload_args(ap):
    ap.add_argument("--cmd", required=True, help="static RV64 ELF to run")
    ap.add_argument("--options", default="", help="arguments to the binary (shell-quoted)")
    ap.add_argument("--input", default=None, help="file connected to the program's stdin")
    ap.add_argument("--cwd", default=None,
                    help="working directory of the simulated process; must match between "
                         "taking and restoring a checkpoint")
    ap.add_argument("--mem-size", default=None,
                    help="simulated memory size; must match between taking and restoring a "
                         "checkpoint (default: the core's MEM_SIZE)")


def mem_size(args, core):
    return args.mem_size or core.MEM_SIZE


def base_system(clock, size, mem_mode):
    system = System()
    system.clk_domain = SrcClockDomain(clock=clock, voltage_domain=VoltageDomain())
    system.mem_mode = mem_mode
    system.mem_ranges = [AddrRange(size)]
    return system


# DRAM: a fixed latency (the core's MEM_LATENCY, 50 ns: SPT's Table 1 uses
# "50 ns after L2") and a bandwidth cap. ASSUMED 25.6 GB/s, a DDR5-class
# channel. At the earlier 12.8 GB/s (one DDR3-1600 channel) lbm and deepsjeng
# already peaked near 8.4 GB/s, so the cap could have hidden part of a
# defense's cost; at 25.6 GB/s it stays out of the way.
DRAM_BANDWIDTH = "25.6GB/s"


def attach_memory(system, latency):
    system.mem_ctrl = SimpleMemory(latency=latency, bandwidth=DRAM_BANDWIDTH,
                                   range=system.mem_ranges[0])
    system.mem_ctrl.port = system.membus.mem_side_ports
    system.system_port = system.membus.cpu_side_ports


def make_o3_cpu(core, args, cpu_id):
    core_params = dict(core.CORE)
    for kv in args.set:
        k, v = kv.split("=", 1)
        core_params[k] = int(v) if v.lstrip("-").isdigit() else v
    num_iq = core_params.pop("numIQEntries", None)
    cpu = RiscvO3CPU(cpu_id=cpu_id, **core_params)
    if num_iq is not None:
        cpu.instQueues = [IQUnit(numEntries=num_iq)]
    cond_pred = BPS[args.bp or core.BRANCH_PRED]()
    cpu.branchPred = BranchPredictor(instShiftAmt=1, conditionalBranchPred=cond_pred)
    if hasattr(core, "RAS_SIZE"):
        cpu.branchPred.ras.numEntries = core.RAS_SIZE
    return cpu


def prefetch_preset(args, core):
    return getattr(args, "prefetch", None) or getattr(core, "PREFETCH", "none")


def build_o3(args):
    core = CORES[args.core]
    pf = PREFETCH[prefetch_preset(args, core)]
    system = base_system(core.CLOCK, mem_size(args, core), "timing")
    cpus = [make_o3_cpu(core, args, i) for i in range(args.num_cpus)]
    system.cpu = cpus

    system.l2bus = L2XBar()
    for cpu in cpus:
        cpu.icache = L1ICache(**core.CACHE["l1i"])
        cpu.dcache = L1DCache(**core.CACHE["l1d"])
        if "l1d" in pf:
            cpu.dcache.prefetcher = pf["l1d"]()
        cpu.icache.cpu_side = cpu.icache_port
        cpu.dcache.cpu_side = cpu.dcache_port
        cpu.icache.mem_side = system.l2bus.cpu_side_ports
        cpu.dcache.mem_side = system.l2bus.cpu_side_ports
    system.l2cache = L2Cache(**core.CACHE["l2"])
    if "l2" in pf:
        system.l2cache.prefetcher = pf["l2"]()
    system.l2cache.cpu_side = system.l2bus.mem_side_ports

    system.membus = SystemXBar()
    system.l2cache.mem_side = system.membus.cpu_side_ports
    attach_memory(system, core.MEM_LATENCY)

    for cpu in cpus:
        cpu.createInterruptController()
    return system, cpus


def build_atomic(args):
    core = CORES[args.core]
    system = base_system(core.CLOCK, mem_size(args, core), "atomic")
    cpu = RiscvAtomicSimpleCPU(cpu_id=0)
    system.cpu = [cpu]
    system.membus = SystemXBar()
    cpu.icache_port = system.membus.cpu_side_ports
    cpu.dcache_port = system.membus.cpu_side_ports
    attach_memory(system, core.MEM_LATENCY)
    cpu.createInterruptController()
    return system, [cpu]


def attach_process(system, cpus, args):
    system.workload = SEWorkload.init_compatible(args.cmd)
    process = Process(cmd=[args.cmd] + shlex.split(args.options))
    if args.cwd:
        process.cwd = os.path.abspath(args.cwd)
    if args.input:
        process.input = args.input
    for cpu in cpus:
        cpu.workload = process
        cpu.createThreads()
    return process
