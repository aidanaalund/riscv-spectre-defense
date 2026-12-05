# What needs to get done?

- Verify that our reproduced lfence, SPT, and DoM + VP work
  - Can be done with our PoCs
- Finish PoCs (not doing multicore)
- Simulation
  - Use test sized inputs
  - Look at papers or typical values to determine amount of RAM to give a simulated core (don't let it bottleneck too much)
  - Try all core configs and defenses except prefetcher 
- Make figures
  - Some figures are outlined

More Notes

1. Paper motivation

Current abstract:
Hardware Spectre defenses designed and evaluated on x86 transfer to RISC-V with modest engineering effort and no loss of security. Their cost depends on the speculation window of the core, which is growing quickly in commercial RISC-V. RISC-V's openness, both the reserved custom opcode space and the open-source out-of-order cores, gives these defenses a path to silicon that x86 does not.
Research questions and required evidence:
Portability: do the defenses still work?
Evidence: the PoC security matrix on both cores, covering spec.fence, fence, SPT and DoM+VP.
Cost: what does each defense cost on RISC-V, and is that comparable to the papers?
Evidence: normalized IPC on SPEC, plus a "paper configuration" run that shows our gem5 models land near the papers' published relative overheads (section 3).
Scale: does a big commercial-class window change the answer? BOOM (96-entry ROB) and P870 (up to 1120 in flight) differ by roughly 10x in window size.
Hypothesis: delay-based defenses cost more on P870, because more younger loads pile up behind an unresolved branch, and SPT/DoM recover a larger share of that cost than fence does. This is the result that is specific to our project.
Adoption: does RISC-V's openness give these defenses a realistic path? We would need to argue the following:
We added spec.fence in the custom-0 opcode space with no ISA change and no vendor involvement. On x86, the equivalent instruction (lfence) is the vendor's choice.
As far as we know, RISC-V has no ratified speculation barrier, which is a gap a custom extension can fill first. RVI has ratified related timing work such as Zkt (data-independent latency). Check the current RVI status.
Open out-of-order cores (BOOM, XiangShan) let academic defenses be built in real RTL. Prior work on open RISC-V cores, such as the fence.t temporal fence on CVA6 (Wistoff et al., DATE'21), shows this has already happened for timing channels. Verify the citation.
Counterpoint we must address: application-class commercial cores such as P870 are licensed, closed IP. An open ISA does not mean an open microarchitecture, so the realistic path is standardization through RVI, and a standardization proposal needs cost numbers like ours.
Decision needed: is this scope acceptable? What are fallbacks? (for example RQ1 and RQ3 only, if DoM slips).

2. Paper-faithful configurations (SPT, DoM) — OUT OF SCOPE (2026-12-04)

Decision: run BOOM and P870 only. The papers are x86 and the P870 is semi-closed, so exact matching is not the goal; the two cores show the results hold across configurations. Kept below for reference.


Add two core models, so the reproduction check compares like with like:
Model
Source
Key parameters
spt_paper
SPT artifact run_spt.py and 2018 gem5 defaults (O3CPU.py, Options.py)
8-wide, ROB 192, IQ 64, LQ/SQ 32, 256 int/256 FP phys regs, 2 GHz, L1D 64 KiB 8-way, L1I 32 KiB 4-way, L2 2 MiB 16-way, 64 B lines, LTAGE
dom_paper
Sakalis et al. ISCA'19, Table 1
8-issue, 3.4 GHz, L1 32 KiB 8-way 2-cycle, L2 1 MiB 16-way 20-cycle shared, no L3, 64 B lines. ROB not stated: use the gem5 default (192), tagged ASSUMED
Known unavoidable differences, to state in the report:
x86 → RISC-V.
SPEC2006 (DoM) → SPEC2017.
Ruby MESI → classic caches.
SPT's needsTSO=1 → RVWMO.
The check is on relative overheads and their ordering, not absolute IPC.
Paper numbers to compare against:
DoM (Fig. 8, SPEC2006 geomean IPC loss vs. baseline): naive −74%, eager −50%, DoM −19%, DoM+VTAGE −11%. With an Oracle predictor, Oracle-50% is +2 points over VTAGE and Oracle-100% is +9 points.
SPT: to extract from the paper's evaluation figures (SecureBaseline, Fwd, Bwd, ShadowL1 and ShadowMem vs. the insecure baseline). Do not quote from memory.

3. Benchmarks and PoCs

SPEC CPU2017 (sources present):
505.mcf, 519.lbm, 531.deepsjeng, 541.leela, 508.namd, 557.xz. The rationale for each is in MANIFEST.json; together they span pointer-chasing and streaming memory behavior and very predictable to very unpredictable branches.
Use the test inputs. On RISC-V they are already long: lbm 6.5B instructions; mcf >15B, namd >19B, deepsjeng and leela >26B (counts still running); xz is 12 invocations of 3–5B. At ~2.4 MIPS atomic, a count takes 1–4+ hours per benchmark, so train (larger again) is out of budget and refrate (~10^12) is far out of reach.
PoC (what we will definitely do):
PoC
State
Needed for
Spectre v1, periodic
8/8 → 0/8
RQ1 (P0)
Spectre v1, randomized (LTAGE-robust)
8/8 → 0/8
RQ1 (P0)

4. Checkpoints and SimPoints

All steps run in the container. Checkpoints store absolute paths, so the binary and run directory must sit at the same /work/repo/... path when taking and restoring.
Step
CPU
Output
make spec-count
Atomic + SimPoint BBV probe, one pass
instructions per invocation and simpoint.bb.gz at 10M-instruction intervals
make spec-simpoints
SimPoint 3.2 (simpoint/, built by make simpoint)
10M vectors summed into MEASURE-sized intervals; at most MAXK SimPoints per benchmark, split over invocations by length; simpoints.json
make spec-checkpoints
Atomic, no caches
one checkpoint per SimPoint, WARMUP instructions before it; regions.json
make perf
O3 (core × defense)
restore → warmup → reset stats → MEASURE instructions
Periodic checkpoints. count also checkpoints every 1B instructions (--periodic), so checkpoint restores the nearest one and fast-forwards under 1B instead of replaying from the start. A restore advances one extra instruction (memory image identical; verified on lbm), which is negligible.
Checkpoints are core- and defense-independent. They are taken on an atomic CPU with no caches and the same memory size, so one set serves BOOM, P870, every defense and the paper configurations.
Multiple invocations (xz has 12 on test) are clustered separately, because gem5 numbers basic blocks in first-seen order, so BBVs from different inputs are not comparable. A region's weight is its SimPoint weight times its invocation's share of the benchmark's instructions.
Aggregation: weighted CPI across SimPoint regions, reported as IPC. Normalize per benchmark to the baseline on the same core, and report the geometric mean across benchmarks.
SPT caveat: restored registers start out "public". The warmup must be long enough to replace that state; note this in the methodology.
Budget: fill in after measuring KIPS. As a guide: 7 invocations × 2 cores × ~8 defense configurations × R regions × (W + I) instructions.

5. Figures and tables for the report

T1
- Core parameters: BOOM, P870, spt_paper, dom_paper (sourced vs. assumed)
configs/common/
T2
- Security matrix: PoC × defense × core, bytes recovered
T3
- Benchmark characterization: baseline IPC, L1D/L2 MPKI, branch MPKI, per core
F1
- IPC per benchmark per defense, BOOM and P870, plus geomean
F2
- Geomean overhead, BOOM vs. P870, per defense
F3
- Mechanism: SPT delayed loads/kI and untaint breakdown; DoM shadowed loads %, shadowed L1 misses, VP coverage
- why F1 looks the way it does
- spt.* / DoM stats
F4
-L1D miss rate or MPKI per benchmark × defense
-explains DoM's per-benchmark cost
F5 — OUT OF SCOPE (see section 2)
- Reproduction: our relative overheads on the paper configurations next to the papers' published numbers
F6
- Speculation-window sweep, BOOM vs. P870 (exists)