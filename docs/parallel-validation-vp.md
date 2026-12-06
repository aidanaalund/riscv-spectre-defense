# Parallel validation for Delay-on-Miss value prediction on RISC-V

Status: design, not implemented. Builds on the DoM+VP port in
`gem5/src/cpu/o3/spt.{hh,cc}` (`--defense dom --vp oracle|lastvalue`).

## 1. Problem

Delay-on-Miss (Sakalis et al., ISCA'19) lets a shadowed load hit in the L1 but
holds back a miss until the load is no longer speculative. With value
prediction (VP), a shadowed miss is answered by the predictor instead, and the
load is later *validated* by a real, visible access once it is unshadowed.

The paper validates **one prediction at a time** (`docs/dom-vp.md`, §3, l.197):

1. a value-predicted load casts a *VP-shadow* over **every** younger
   instruction until its validation returns, and
2. a validation may only issue once the load itself is unshadowed.

So a younger predicted load always waits for every older validation, and each
predicted miss becomes a serialized round trip to memory.

Our port does exactly this:

- [spt.cc:453](../gem5/src/cpu/o3/spt.cc#L453): in the per-cycle ROB walk
  (`SPT::updateVisibility`, spt.cc:405), a load with `vpPending()` sets `prev_ok = false`,
  so every younger instruction is squashable (`specUnsquashable() == false`).
  Younger loads are therefore DoM-shadowed (hit-only), and younger predicted
  loads cannot validate.
- `SPT::vpIssueCheck` (spt.cc:688) keeps one validation in flight per thread
  (`vpInFlight[tid]`) and only issues for an unsquashable load.
- `SPT::vpChecked` (spt.cc:710) clears the pending state on the response; a
  wrong value sets a `ReExec` fault, so commit squashes from that load and
  re-executes it.

### Why this costs nothing on x86 and a lot on RISC-V

Under x86-TSO, loads must appear to perform in order, so DoM also has an
*M-shadow*: a load that has not received its data shadows every younger load.
The paper notes the VP-shadows "are completely covered by the M-Shadows"
(l.197). Plain DoM on x86 already loses this memory-level parallelism, so
adding VP costs nothing and only gains.

RISC-V's RVWMO does not order loads to different addresses, so there is no
M-shadow (the paper: "M-Shadows do not exist under more relaxed memory
models", l.113). Our plain DoM sends a younger load's miss to memory as soon
as the older branches resolve, even while older misses are outstanding. VP
reintroduces a window-wide shadow and serializes validation, so on miss-heavy
code it is a net loss:

| SPEC (test), IPC / DoM's IPC | BOOM mcf | BOOM lbm | P870 lbm | P870 namd |
|---|---|---|---|---|
| DoM + oracle VP | 0.92 | 0.98 | 0.95 | 0.96 |
| DoM + last-value VP | 1.01 | 0.99 | 0.96 | 1.00 |

(from `results/tables.md`, F1/F2 data). On BOOM, oracle VP's geomean cost is
19.4% against DoM's 18.4%.

**Evidence that the memory model is the cause.** `--m-shadows` (gem5 param
`specMShadows`) adds the M-shadow to our DoM, and `make tso` runs DoM, DoM+LVP
and DoM+oracle VP with it. If TSO is what hides the serialization, VP should
help under TSO and not under RVWMO. See §8 for the measured result.

The paper names the fix and leaves it as future work: "This restriction can
be lifted if the M-Shadow is eliminated and the VP-Shadows are tracked at a
finer granularity" (l.197); "by tracking the VP-Shadows at a fine granularity,
we can allow for multiple validations to be issued in parallel, restoring the
MLP and the performance" (l.426). RVWMO removes the M-shadow for free. The
remaining work is the fine-grained VP-shadow, which this document designs.

## 2. Goal and non-goals

Goal: issue several validations at once, and let loads that do not depend on
an unvalidated prediction miss to memory in parallel, without leaking any
more than DoM does.

Non-goals:
- Selective replay. A wrong prediction still squashes from the predicted load
  (the existing `ReExec`). The paper also suggests selective replay; it is a
  separate, larger change and does not affect MLP.
- A better predictor (VTAGE). Orthogonal; the oracle bounds it.

## 3. Key idea: a dependence mask instead of a window-wide shadow

A pending prediction only threatens instructions whose behaviour **depends on
the predicted value**. Track that dependence explicitly:

- Give each in-flight prediction a slot `s` in `0..K-1` (K = validation slots,
  e.g. 8). A shadowed miss that finds no free slot is not predicted; it is
  delayed exactly as in plain DoM.
- Each physical register, and each LQ/SQ entry, carries a **K-bit VP mask**:
  bit `s` set means "this value depends on prediction `s`".
- At rename (hardware) or in the ROB walk (simulator), an instruction's mask
  is the OR of its source masks; a predicted load sets its own slot's bit.
- When prediction `s` validates correctly, clear bit `s` **everywhere** (a
  column clear across the mask arrays) and free the slot.
- When it validates wrongly, squash from the load (unchanged) and free the
  slot; the squash removes every younger instruction anyway.

This is a much smaller relative of SPT's taint tracking: one K-bit vector per
register instead of a taint bit plus untaint propagation, because the only
"untaint" event is a whole-column clear when a slot validates.

## 4. Rules

An instruction is **VP-dependent** if its mask is non-zero. "Shadowed" below
means the existing C-shadow (unresolved older branch), plus D/E shadows when
`--shadows paper` is on.

R1. **Branches.** A control instruction with a non-zero mask casts a shadow
    (counts as unresolved) until its mask clears. It may have resolved using
    a wrong predicted value, so the path after it is not yet known to be
    right. This replaces the window-wide VP-shadow.

R2. **Loads that depend on a prediction stay hit-only.** A load whose
    *address* mask is non-zero is DoM-shadowed (SPEC_HIT_ONLY) even if no
    branch shadows it: its address may be a function of a wrong value.

R3. **Independent loads behave as in plain DoM.** A load that is not shadowed
    and whose address mask is zero issues normally, misses included, even
    while older predictions are pending. This is what recovers MLP.

R4. **Validation issue.** A predicted load may issue its validation when
    (a) it is not shadowed (ignoring other predictions' former window-wide
    shadow), (b) its address mask is zero, (c) no older load to the same
    cache line still has a pending prediction (RVWMO keeps same-address loads
    in order, CoRR), and (d) no older `FENCE r,r`, `FENCE.TSO`, or acquire
    access separates it from an older pending prediction. Up to K validations
    may be in flight.

R5. **Memory dependence.** A load that forwards from a store ORs the store's
    data mask into its result mask. A load younger than an in-flight store
    whose *address* mask is non-zero ORs that mask into its result mask:
    whether they alias depends on the predicted value (the same reason SPT's
    shadow L1 tracks secret-address stores, `secret_store_before`).

R6. **Commit.** Unchanged: a predicted load cannot commit until validated, so
    no store that depends on a prediction ever reaches memory.

## 5. Why it is safe (argument, to be tested)

Claim: every visible memory access the design adds, either a validation or an
independent miss, is one the correct execution performs anyway, to the same
address.

Take such an access by load L. By R1, every older branch that consumed a
pending prediction is still treated as unresolved, and L is not shadowed, so
the path from the oldest pending prediction to L does not depend on any
predicted value. By R2/R5, L's address does not depend on one either. If an
older prediction P turns out wrong, P re-executes, the same path is fetched
again (no branch between P and L depended on P's value), and L recomputes the
same address and performs the same access non-speculatively. The early access
reveals nothing the program does not reveal anyway. This is the same
"would happen regardless" argument SPT uses to declassify a transmitter at the
visibility point.

R4(c)/(d) are memory-model rules, not security rules: they keep the reordering
of validations legal under RVWMO in a multicore system. Single-core SE runs
cannot exercise them, so they need a litmus test when multicore comes back.

Holes to look for in review and testing:
- A dependence path the mask misses: CSRs (e.g. FP `fflags`), AMOs and LR/SC,
  the atomic's address and data, and split (line-crossing) loads.
- Predicted loads that are themselves split or uncacheable (today not
  predicted, `LSQUnit::domSpecMiss`; keep it so).
- Mask slot exhaustion must fall back to plain DoM delay, never to
  "predict without a slot".

## 6. Implementation in our gem5

All in the existing DoM/VP code path. Defaults must reproduce today's runs
cycle-for-cycle (checked as in `scripts/compare_runs.py`).

**Parameters** (`BaseO3CPU.py`, `configs/defenses/dom.py`):
- `vpValidations` (K, default 1) and `vpShadow = full | deps` (default
  `full`, today's behaviour). `--vp-validations`, `--vp-shadow` in `dom.py`.
- New harness defenses, e.g. `dom_vp100_par`, `dom_lvp_par` (K = 8, deps).

**State** (`dyn_inst.hh`, `spt.hh`):
- `DynInst::vpSlot` (−1 if not predicted); `vpMask` for the instruction's
  result and `vpAddrMask` for loads/stores.
- `SPT::vpSlots` (K entries: owner `DynInstPtr`, in flight?) replacing
  `vpInFlight[tid]`.
- A per-physical-register mask array (`std::vector<uint32_t>`, like the SPT
  `taint` vector). In the simulator, recomputing it in the ROB walk each
  cycle is simplest and exact; hardware would set it at rename.

**`SPT::updateVisibility`** (spt.cc:405), deps mode:
1. Walking oldest-first, compute each instruction's mask from its sources
   (`renamedSrcIdx`), plus its own slot bit if `vpPending()`, plus R5. For
   R5, track the OR of the address masks of older in-flight stores, and match
   forwarding by address range (both effective addresses are known after
   execute).
2. Replace `if (inst->vpPending()) prev_ok = false;` with R1:
   `if (inst->isControl() && mask(inst)) prev_ok = false;`.
3. Track "an older prediction is pending" and the lines of pending
   predictions for R4(c)/(d). A `FENCE r,r` or acquire after a pending
   prediction blocks younger validations (not younger hits).

**`SPT::domShadowed`** (spt.cc:593): `!specUnsquashable() ||
(vpShadow == deps && vpAddrMask != 0)` (R2/R3).

**`SPT::vpPredict`** (spt.cc:667): allocate a free slot or return false
(the load is then held, as without VP).

**`SPT::vpIssueCheck`** (spt.cc:688): walk the ROB and issue validations for
every load satisfying R4, up to K in flight, instead of stopping at the first
pending one. `LSQUnit::sendVpCheck` is unchanged; the L1 port arbitration
(`cachePortAvailable`) already limits issue per cycle.

**`SPT::vpChecked`** (spt.cc:710): free the slot and clear its bit (the walk
recomputes masks next cycle). The mismatch path (`ReExec`) is unchanged.

**Stats**: validations in flight (distribution), cycles a validation waited
for R4(c)/(d), predictions refused for lack of a slot, and loads held by R2.

Rough size: 250–350 lines in `spt.{hh,cc}`, a few in `dyn_inst.hh`,
`BaseO3CPU.py`, `dom.py`, `run_experiment.py`.

## 7. Validation plan

1. **Regression:** `K=1, full` must be cycle-identical to today's
   `dom_vp100`/`dom_lvp` on the pilot regions (`scripts/compare_runs.py`).
   `K=1, deps` is a new configuration and should be ≥ `full`.
2. **Security:** the PoC matrix (`make poc`) must stay 0/8 for every new
   defense. Add a value-prediction PoC: train the last-value predictor so a
   shadowed, L1-missing load predicts an attacker-chosen value that indexes
   the probe array. Under R2 the dependent probe load is hit-only, so this
   must recover 0/8; with R2 disabled (a deliberate test switch) it should
   leak. That shows the PoC exercises the rule.
3. **Negative control:** with `--m-shadows` (TSO), `deps` must equal `full`.
   The M-shadow of a pending load still covers everything younger, so K > 1
   cannot help. If it does, the M-shadow and the mask logic disagree.
4. **Performance:** K ∈ {1, 2, 4, 8, 16} × {oracle, last-value} × both cores
   on the pilot regions, then the best K on the full grid. Expected: oracle VP
   at or above plain DoM on every benchmark (mcf, lbm and namd are the cases
   that lose today), approaching baseline as K grows. Report validations in
   flight to show MLP actually recovers.

Cost: about 2 × 2 × 57 = 228 runs per K on the full grid (~1.5 h at JOBS=8),
pilot-region sweeps of K well under an hour.

## 8. Measured evidence (TSO runs)

From `make tso` (all 57 test regions × both cores, 0 failures;
`results/tables.md`, "F6 data" and F1/F2; figure `results/fig6_tso_test.png`).
The TSO runs use the same build, checkpoints and VP configuration as the main
grid. The only difference is `--m-shadows`.

**VP's gain over DoM flips sign when the M-shadow is added.**

| IPC gain over DoM, SPEC test geomean | BOOM, RVWMO | BOOM, TSO | P870, RVWMO | P870, TSO |
|---|---|---|---|---|
| oracle VP | −1.2% | **+6.2%** | −0.4% | **+6.9%** |
| last-value VP | 0.0% | +1.2% | −0.5% | +1.4% |

Per benchmark, oracle VP:

| Core | Model | mcf | namd | lbm | deepsjeng | leela | xz |
|---|---|---|---|---|---|---|---|
| BOOM | RVWMO | −8.1% | −2.8% | −1.6% | +0.5% | +3.8% | +1.6% |
| BOOM | TSO | +5.3% | +11.4% | +9.1% | +0.8% | +6.9% | +3.8% |
| P870 | RVWMO | +2.4% | −4.3% | −4.8% | +1.2% | −0.3% | +3.5% |
| P870 | TSO | +9.8% | +10.6% | +9.6% | +1.4% | +3.2% | +7.0% |

- Under TSO, oracle VP helps on every benchmark and both cores. The losses
  under RVWMO (BOOM mcf, namd, lbm; P870 namd, lbm) all become gains of
  5–11%. The benchmarks with the most outstanding misses are the ones where
  the M-shadow hides VP's serialization.
- Last-value VP gains appreciably only on lbm, where its coverage is high
  (§F3: ~79 predicted misses/kI). It goes from −0.9% / −4.0% under RVWMO to
  +5.5% / +6.4% under TSO.
- deepsjeng barely moves under either model: it has few shadowed misses
  (0.7–0.8/kI), so neither shadow binds.

**The M-shadow is the cost that VP recovers under TSO.** Plain DoM gets
7 points (BOOM) and 6.5 points (P870) more expensive with the M-shadow:

| IPC / baseline, geomean | DoM | DoM + oracle VP | DoM + last-value VP |
|---|---|---|---|
| BOOM, RVWMO | 0.816 | 0.806 | 0.816 |
| BOOM, TSO | 0.746 | 0.793 | 0.755 |
| P870, RVWMO | 0.764 | 0.761 | 0.760 |
| P870, TSO | 0.699 | 0.747 | 0.709 |

Even with a perfect predictor, DoM+VP under TSO (0.793 / 0.747) stays below
plain DoM under RVWMO (0.816 / 0.764). So the paper's x86 result ("VP
recovers DoM's cost") is partly a recovery of TSO's own cost, which RVWMO
does not pay in the first place.

**What this says about parallel validation.**

- The experiment confirms the premise of §1. Serialized validation is
  harmless when the memory model already serializes loads and harmful when it
  does not. The per-benchmark losses under RVWMO line up with the TSO gains,
  so they come from the VP-shadow and not from the predictor.
- It does not measure what parallel validation would gain. Under RVWMO the
  benefit available to VP is narrower than under TSO: DoM already keeps
  younger independent misses in flight, so VP can only add the gain from
  letting a predicted load's *dependents* proceed. A reasonable target for
  the §6 implementation, with the oracle predictor, is
  `dom_vp100 ≥ dom` on every benchmark, with the gain concentrated where
  dependent misses chain (mcf). The TSO gains (+6–7%) are an optimistic
  ceiling, not an expected result.
- §7's first validation step therefore stays: with `vpValidations=1` and
  `vpShadow=full`, the new code must reproduce today's `dom_vp100` numbers
  exactly before any parallel configuration is measured.
