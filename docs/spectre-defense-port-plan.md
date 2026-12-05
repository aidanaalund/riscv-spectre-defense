# Porting SPT and Delay-on-Miss + VP to gem5 25.1 (RISC-V O3)

Status: 2026-12-04. **SPT phases S1–S4, the hardware fence baseline, naive
delay, Delay-on-Miss and value prediction (oracle, last-value) are implemented
and verified**; see "Implementation status" below. SPT's shadow L1 and shadow
memory (S5) are implemented and verified on the PoCs and `dom_check`; SPEC
numbers are pending. VTAGE remains.

## Implementation status

| Piece | State | Where |
| --- | --- | --- |
| Per-phys-reg taint (1 bit, flat index) | done | `gem5/src/cpu/o3/spt.{hh,cc}` |
| Taint every dest at rename | done | `rename.cc` |
| Visibility point (spectre + futuristic) | done | `SPT::updateVisibility` |
| Transmitter gate + release | done | `iew.cc`, `inst_queue.cc` |
| Declassify address regs at the VP | done | `SPT::updateVisibility` |
| Forward untaint | done | `SPT::propagateUntaint` |
| Backward untaint (RISC-V opcode set) | done | `SPT::propagateUntaint` |
| Lazy implicit flow (deferred squash) + Mosier fix | done | `iew.cc`, `commit.cc`, `dyn_inst.hh` |
| Hardware fence baseline (`--defense fence`) | done | `SPT::Mode::Fence` |
| Shadow L1 / shadow memory (S5) | done (SPEC pending) | `SPT::shadow*`, `mem/cache/spec_shadow.hh`, `base.cc` |
| "Other transmitters" (div/sqrt) | skipped by design | — |
| Naive delay (`--defense naive`) | done | `SPT::Mode::Naive` |
| Paper shadows C+D+E (`--shadows paper`) | done | `SPT::updateVisibility` |
| Delay-on-Miss (D1–D3) | done | `spt.cc`, `lsq_unit.cc`, `mem/cache/base.cc` |
| Value prediction: oracle, last-value (D4) | done | `spt.cc`, `lsq.cc` |
| VTAGE predictor | **not done** | — |

Verified on BOOM: with `--defense none` the simulator is cycle-identical to the
pre-SPT build (6,043,347 cycles on `spectre_v1_rv`) and every `spt.*` counter
reads zero, so the defense is genuinely off when it is off. With
`--defense spt` the same binary recovers **0/8** secret bytes.

Knobs live on the CPU as `specDefense`, `sptThreatModel`, `sptUntaint`,
`sptUntaintWidth`, `sptLazyImplicitFlow`; `configs/defenses/{fence,spt}.py`
expose them as command-line flags.

### Deviations from the original SPT artifact

- **Taint is per register, not per byte.** RISC-V has no partial-register
  writes, so the original's byte vectors (driven by x86's `IntFoldBit` /
  `getDataSize()`) collapse to one bit.
- **Backward untaint uses an exact-match opcode set**, not the original's
  `strstr` substring test (which also matched unrelated mnemonics). The 32-bit
  `*w` forms are deliberately excluded: they truncate their inputs, so a source
  operand is not recoverable from the result.
- **Mosier's "untaint upper 32 bits" fix is not ported** — it relies on x86
  32-bit writes zero-extending; RISC-V `*W` ops sign-extend.
- **`--defense fence`** is new (not in the artifact as a separate mode): it is
  SPT's gate with the taint check forced true, giving a fence baseline on
  unmodified binaries. The artifact got the same effect through
  `--scheme=SpectreSafeFence`.

### Shadow L1 as built (2026-12-04)

`--defense spt --spt-shadow l1` is the paper's full design, SPT {Bwd, ShadowL1}.
`--spt-shadow mem` is the idealized SPT {Bwd, ShadowMem}. Harness names:
`spt_l1`, `spt_mem`. (`spt` is still {Bwd, NoShadowL1}.)

- **Storage:** `unordered_map<line address, uint64_t>` in the core, with one bit
  per byte, where a set bit means public. A line with no entry is all secret, which
  is the state of every freshly filled line.
- **L1D coupling:** the L1D calls a `SpecShadowObserver` synchronously, in
  `satisfyRequest` (reads, AMOs), `updateBlockData` (stores and SC; fills and
  invalidations reset the line), `cmpAndSwap` and `functionalAccess`
  (functional writes, e.g. SE syscalls). The paper wires the L1D's tag-check and
  eviction outputs into the shadow L1, and this does the same: the shadow sees the real
  replacement decisions, including snoop invalidations from other cores. This
  replaces the plan's `ppEvict` probe idea.
- **Rule 1 (stores):** the data operand's taint is captured **at commit**
  (`DynInst::sptDataPublic`), while its physical register is still mapped. When
  the store writes the L1D, its bytes become public if that data was public and
  secret otherwise. AMOs, functional writes and writebacks always write secret
  bytes.
- **Rule 2 (loads):** the shadow is read at the moment the L1D serves the data (for a
  miss, at fill time). If the load's destination is already public, the bytes
  become public. This catches pointer chasing, where a younger load at the VP
  declassifies an older load's in-flight result.
- **Load untaint:** if every byte read was public, the destination is untainted in
  the VP walk, once STLPublic holds: the load's address is public and no older
  in-flight store has a secret address. This is the artifact's `isSTLPublic`,
  including its delayed path.
- **`mem` mode** ignores fills and invalidations. Like the artifact's
  `bottomlessShadowL1`, it is a single-core idealization: it does not see other
  cores' writes. It also assumes that every store allocates in the L1D, which holds
  because our L1D has no `WriteAllocator`.

**Deviations from the artifact:**
- The artifact read the shadow when the response arrived at the LSQ. We read it at
  the L1D access itself, which closes a race with fills and evictions in between
  and matches the paper's §7.5 "in parallel" description.
- The shadow is tracked per byte, but a register still has a single taint bit
  (see above). A load is public only if *all* the bytes it reads are public. Split
  (line-crossing) loads stay secret.
- **STL-forwarding untaint** (Fig. 8's "STLFwd Untaints") is **not** ported: a
  forwarded load's result stays secret. In our port, a store with a secret address
  never computes its address (the gate runs before `initiateAcc`), so it never
  forwards. Only stores with public addresses forward, and the missing rule only
  costs performance.

**Stats:** `spt.shadowReads`, `shadowPublicReads`, `shadowUntaints` (the
artifact's `SL1Untaints`), `shadowLoadDeclassify`, `shadowPublicStores`,
`shadowSecretStores`, `shadowEvictions`.

**Verification (2026-12-04):**
- **Security:** `spt_l1` and `spt_mem` leak 0/8 on `spectre_v1`, `spectre_rand`
  and `spectre_cross`, on both BOOM and P870. Baseline leaks 8/8 on the
  single-core PoCs. At 3 GHz, baseline gets only 1/8 on `spectre_cross`.
- **Defense off is unchanged:** at the old 1 GHz BOOM clock, `spectre_rand`
  matches the stored 11-29 results to the cycle under `none` (7,252,985) and
  under `spt` without a shadow (7,341,094). The 6,043,347 figure for
  `spectre_v1_rv` above predates the 11-28 rebuild of that binary; it is now
  6,043,214 with or without this change.
- **Functional:** `dom_check` output is byte-identical under baseline, `spt`,
  `spt_l1` and `spt_mem` on both cores.
- **Ordering** (`dom_check` cycles, BOOM): baseline 70.73M, `spt` 72.27M,
  `spt_l1` 72.21M, `spt_mem` 70.92M. On P870: 26.83M, 29.34M, 29.23M,
  27.39M. Under `spt_l1`, 6% of shadow lookups are all-public; under `spt_mem`,
  43% are. So L1 evictions erase most of the taint information here: on 4 MiB
  of pointer chasing, the L1D (32 KiB on BOOM, 64 KiB on P870) keeps little
  public data.
- **Pending:** SPEC regions. `benchmarks/bin/spec/` is missing locally, so the
  checkpoints cannot be restored until the binaries are rebuilt.

### Delay-on-Miss + VP as built (2026-11-27)

- **Shadowed load** (an older shadow-caster is still unresolved) goes to the L1D with
  `Request::SPEC_HIT_ONLY`. The L1D (`honor_spec_hit_only`) serves a hit through
  `findBlock`, with no replacement touch and no `ppHit`. It answers a miss (including
  an MSHR hit) with a `SPEC_MISS` response after the tag latency, with no MSHR, no
  fill and no prefetcher notification.
- **Release:** when a shadowed hit becomes unshadowed, `BaseCache::specRelease`
  applies the deferred replacement touch and `ppHit`, so prefetcher training is
  deferred as the paper specifies.
- **Spec-miss:** the load's request is discarded and the load is parked in the IQ's
  deferred list until unshadowed, then reissued as a normal load. Shadowed split,
  LR and local-access loads are held without any access.
- **Value prediction:** on a spec-miss with a prediction, the predicted bytes go
  through the normal writeback path (so `completeAcc` applies sign/zero extension)
  and the load becomes `vpPending`. It casts a VP-shadow on everything younger and
  cannot commit. Once unshadowed and oldest, one validation access is sent. A
  mismatch sets a `ReExec` fault, so commit squashes and re-executes the load.
- **Predictors:** `oracle` (functional read, `--vp-coverage`) and `lastvalue`
  (PC-indexed, trained at commit, `--vp-confidence`). `--vp-error-rate` corrupts a
  fraction of predictions on purpose, to exercise the replay path.
- **Configs:** `--defense naive|fence|dom`, `--shadows spectre|paper`,
  `--vp none|oracle|lastvalue`. Harness names: `naive`, `dom`, `dom_vp50`,
  `dom_vp100`, `dom_lvp`.

**Verification:**
- `benchmarks/custom/dom_check.c` is a self-checking, load-heavy program
  (pointer chasing over 4 MiB, every load width, hashing, qsort). Run to
  completion, its output is byte-identical to the atomic reference under all
  13 configurations tested, including 20% injected wrong predictions (140k
  replays) and P870.
- Defense-off is still cycle-identical (6,043,347 cycles on `spectre_v1_rv`).

**Bug found during verification:** a `SPEC_MISS` response is a `ReadResp`
without valid data. While queued in the cache, it could satisfy functional
accesses (the oracle and SE syscall reads). `Packet::trySatisfyFunctional`
now ignores such packets.

**Bug found by the PoC matrix (affected SPT, fence and DoM):** the
visibility walk treated a branch as resolved once it had executed. An executed
*mispredicted* branch, though, still has wrong-path instructions behind it until
the squash arrives a few cycles later. During that window those instructions
counted as unshadowed:
- DoM+VP validated wrong-path predictions, which are cache-filling accesses,
  and leaked 8/8 bytes;
- DoM released wrong-path hits, which are replacement updates;
- SPT and fence could release wrong-path transmitters.

The walk now keeps the shadow after an executed mispredicted branch until the
next live instruction is at the branch's real target. After the fix, every
defense is 0/8 on `spectre_v1` and `spectre_rand` on both cores. The
oracle's validation count on `dom_check` dropped by half and DoM's releases
by 17%, which is roughly how much wrong-path activity had been getting through.

**Behaviour that differs from the paper:** on RVWMO there is no M-shadow, so
plain DoM reissues held loads in parallel. The VP-shadow serializes
validations, so on `dom_check` DoM+VP (oracle-100) is slower than DoM
(1.37× vs 1.16× baseline cycles). The paper (§3) notes that this one-at-a-time
limit "can be lifted if the M-Shadow is eliminated and the VP-Shadows are
tracked at a finer granularity". RISC-V removes the M-shadow for free, so a
finer VP-shadow is the natural extension.

## Summary

- **SPT code can be reused, but only as a reference.** It can't be applied as a patch. The
  [SPT repo](https://github.com/FPSG-UIUC/SPT) is a fork of gem5 commit `38a1e23c39`
  (2018-02-15), built for X86 + Ruby `MESI_Two_Level`, with three research projects layered
  on top: **InvisiSpec → STT → SPT**. Its O3 code uses the old `template <class Impl>` /
  `*_impl.hh` structure, the old LSQ request model and the old stats API. Our gem5 25.1 has
  replaced all three. The algorithms port well; the code has to be rewritten against 25.1
  using the SPT diff as the spec.
- **About half of the SPT diff isn't needed.** Under SPT's own run configuration
  (`--scheme=SpectreSafeFence`), all of the InvisiSpec code (Ruby protocol, spec buffer,
  expose/validate packets) is dead. Much of what remains is per-instruction `printf` tracing.
- **Delay-on-Miss + VP has no public code.** The [ISCA'19 paper](https://webs.um.es/aros/papers/pdfs/csakalis-isca19.pdf)
  describes it in enough detail to reimplement (Part C).
- **Both defenses need the same two components:** (1) a per-cycle tracker that says whether a
  load is still speculative, and (2) a way to hold a load in the LSQ and release it later. We
  should build these once, in Phase 0. That phase also gives us the paper's "naive delay" and
  "eager delay" baselines with no extra work.

---

## Part A: What's in the SPT repo

### Provenance

Found by matching file blobs against upstream gem5 history: 2,298 of SPT's 2,373 `src/` files
are byte-identical to upstream `38a1e23c39`. The 75 files that differ add up to about
**4,700 changed lines under `src/cpu`**, plus about 1,260 under `src/mem` (almost all InvisiSpec).
Code markers: `[mengjia]`/`[SafeSpec]` = InvisiSpec, `[Jiyong,DDIFT]` = STT,
`[Rutvik, SPT]` = SPT. SPT's history also includes three later bug fixes by N. Mosier (Dec 2025),
covered below.

SPT's own run script (`run_spt.py`) sets: `--scheme=SpectreSafeFence` (or `FuturisticSafeFence`),
`--applyDDIFT=1`, `--configImpFlow=Lazy`, `--moreTransmitInsts=0`, `--freeParam=3` (the
untaint broadcast width, in registers per cycle), `--untaintTier=0`, `--needsTSO=1`, Ruby
MESI_Two_Level.

### Component inventory

| Component | Where in SPT | Port? | Notes for RISC-V / gem5 25.1 |
| --- | --- | --- | --- |
| Per-phys-reg taint storage | `o3/regfile.hh` | **Port, simplified** | SPT keeps **per-byte** taint because x86 has partial-register writes (`IntFoldBit`, `getDataSize()`). RISC-V has no partial writes, so **1 bit per physical register** is enough (indexed by `PhysRegId::flatIndex()` per class). `x0` decodes to an invalid `RegId` and must always read as untainted. |
| Taint every new dest at rename | `o3/rename_impl.hh` (Mosier fix `06e7308`) | **Port** | One line in `Rename::renameDestRegs`. This is the core of SPT's model: everything is secret until a non-speculative transmitter declassifies it. |
| Visibility point (VP) | `ROB::updateVisibleState` | **Port → shared infra** | Spectre model: unsquashable once all older branches are resolved. Futuristic model: once all older instructions are complete. Same signal DoM needs (Part C). |
| Declassify at VP | `CPU::untaintMemTransmit` | **Port** | When a load or store with a tainted address reaches the VP, its address source registers become public. |
| Delay transmitters | `LSQUnit::updateFenceDelays`, `executeLoad` defer path, `IQ::getDeferredMemInstToExecute` | **Port → shared infra** | Gate = `!unsquashable && addrTainted`. Stores are transmitters too (address/TLB). **RISC-V store operands:** src0 = `rs1` (address), src1 = `rs2` (data), confirmed in the generated `Sd::Sd`. SPT's x86 "skip src index 2" logic becomes "skip src 1 for stores". |
| Forward untaint | `ROB::propagateUntaint` | **Port** | Non-load whose args are all untainted → its dest is untainted. Bandwidth-limited to `freeParam` (3) registers per cycle; `idealUntaint` iterates to a fixed point. |
| Backward untaint | `ROB::propagateUntaint` | **Rewrite table** | Keyed on x86 micro-op *names* (`add, sub, adc, sbb, mov`) with a `strstr` substring match, which is a latent bug. For RISC-V, use an **exact-match set**: `add addi addw addiw sub subw xor xori` and their RVC forms `c_add c_addi c_addw c_addiw c_sub c_subw c_xor c_mv` (names confirmed in the generated decoder). Rule: dest public and exactly one source tainted → that source is public. |
| Implicit flow, "Lazy" | `Commit` squash handling, `ROB::getResolvedPendingSquashInst`, `readyToCommit()` change, Mosier fix `56dd695` in IEW | **Port** | A mispredicted branch (or memory-order violation) whose operands are tainted defers its squash until it becomes unsquashable. **Risk:** interacts with our P870 squash fix (`removeInstsNotInROB` in `commit.cc`). Test on both cores. |
| Shadow L1 / shadow memory + STL rules | `LSQUnit::completeDataAccess`, `propagateUntaint`, `isSTLPublic`, `checkSnoop` | **Port (Phase S5)** | Byte-granular `unordered_map<Addr,bool>` in the CPU. It doesn't depend on Ruby. **Gap:** SPT learns about L1 evictions from Ruby eviction snoops, but our classic `Cache` doesn't notify the CPU on replacement. Start with `bottomlessShadowL1` (= paper's "ShadowMem"). Then add a `ppEvict` probe point in `BaseCache::handleEvictions` (`mem/cache/base.cc`) that the O3 CPU listens to. |
| "Other transmitters" (div/sqrt) | `IQ::wakeUntaintInsts`, `readyToIssue_UT` | Skip | SPT's default is `moreTransmitInsts=0`, and gem5's dividers have fixed latency, so they don't model this channel anyway. |
| `untaintTier` (always-public RBP/RSP…) | `setDestTaint` | Optional | If wanted, map to `sp` (x2) / `s0`/`fp` (x8). |
| Untaint upper 32 bits of 32-bit writes | Mosier fix `4ef13c3` | **Don't port** | x86-specific: 32-bit writes zero-extend there. RISC-V `*W` ops sign-extend from bit 31, so the upper bits depend on the data. |
| Stats (`TotalUntaints`, `VPUntaints`, …) | `cpu.hh/.cc` | Port | Move to a `statistics::Group`. |
| Tracing (`trackInsts`, `printROB`, `printRegRenaming`, `ignoreLoads`) | everywhere | Drop | Replace with a `DPRINTF(SPT, …)` debug flag. |
| InvisiSpec: Ruby `.sm`, `SBE*`, `Sequencer`, packet/request `SPEC`/expose/validate, `cacheValidationPorts`, spec-buffer status bits | `src/mem/**`, LSQ | **Drop** | Dead under `SpectreSafeFence` (`loadInExec=false`, `isInvisibleSpec=false`). |
| x86/ARM ISA edits, `cpu/pred/static.*`, LTAGE default | `src/arch/**`, `cpu/pred` | Drop | Not relevant. We already use LTAGE. |

### API translation cheat-sheet (2018 → 25.1)

| SPT (2018) | gem5 25.1 |
| --- | --- |
| `template <class Impl>`, `foo_impl.hh` | concrete classes in `gem5::o3`, `foo.cc` |
| `BaseDynInst<Impl>` + `BaseO3DynInst` | single `o3::DynInst` (`cpu/o3/dyn_inst.hh`) |
| `DerivO3CPUParams *params` | `const BaseO3CPUParams &params`; new params go in `BaseO3CPU.py` |
| `Stats::Scalar x; x.name(...)` | `statistics::Scalar` inside a `statistics::Group` struct |
| `Request *req, *sreqLow, *sreqHigh` | `LSQ::LSQRequest` (`SingleDataRequest` / `SplitDataRequest`) |
| `RegClass` enum, `classValue()` | `RegClassType`; `PhysRegId::flatIndex()` |
| single IQ | vector of `IQUnit` (`cpu.instQueues`) |

**Size estimate:** about 1,000–1,500 lines of new or changed C++ for SPT, mostly in `rob.cc`,
`lsq_unit.cc`, `commit.cc`, `rename.cc`, `regfile.hh` and `dyn_inst.hh`.

---

## Part B: SPT port plan

Each step builds and passes the Spectre PoC before the next one starts.

- **S1, taint core / "SecureBaseline" (no untaint).** Taint bits in `PhysRegFile`. Taint all
  dests at rename. Clear taint on free-list reuse. Add the VP flag (`isUnsquashable`) from
  Phase 0's tracker. Gate loads and stores on `!unsquashable && addrTainted`. Declassify
  address registers at the VP. *Check:* `spectre_v1_rv` leaks 0/8, benign binaries produce
  correct output, IPC is below baseline.
- **S2, forward untaint** (bandwidth `freeParam=3`, plus an `ideal` mode).
- **S3, Lazy implicit flow:** deferred squash for tainted mispredicts, including Mosier's
  pending-squash fix. *Check on P870 as well as BOOM* (squash-path interaction).
- **S4, backward untaint** with the RISC-V opcode set above.
- **S5, shadow memory:** bottomless first, then the shadow L1 via the `ppEvict` probe. Includes
  the STL-forwarding public/tainted rules.
- **S6, configs and stats:** `--defense spt --spt-untaint {none,fwd,bwd,ideal} --spt-shadow {none,l1,mem} --threat-model {spectre,futuristic}`.
  These mirror `run_spt.py` so our configurations map 1:1 onto the paper's.

---

## Part C: Delay-on-Miss + Value Prediction (from the paper)

### What the paper specifies (Sakalis et al., ISCA'19, Sections 2–5)

- **Shadows** make a load speculative:
  - **E**: instructions that can fault (memory ops until translated, integer div).
  - **C**: branches until resolved.
  - **D**: stores until their address is known.
  - **M**: TSO load-load order.
- **Tracking:** a Shadow Buffer (1 bit per entry, ROB-sized) plus a Release Queue (LQ-sized).
  This is functionally the same as an in-order ROB walk; the SB/RQ is the hardware-cost story.
- **Shadowed L1 hit:** the data is returned, but the replacement-state update and prefetcher
  notification are deferred until the load is unshadowed. A "release" message to the cache
  then performs them.
- **Shadowed L1 miss:** the request is dropped. It is reissued as a normal load once the load
  is unshadowed. TLB misses are handled the same way.
- **VP:** VTAGE, 13 components × 128 entries. Trained on all loads, queried only for
  shadowed L1 misses. A predicted load casts a VP-shadow on all younger instructions until it
  is validated. Validation is issued only once the load is unshadowed, one at a time.
  Misprediction → squash. The paper also reports Oracle-50% and Oracle-100% predictors.
- **Setup and results:** gem5, x86 OoO, 8-wide, 32 KiB/8-way L1 (2 cycles), 1 MiB L2
  (20 cycles), SPEC CPU2006. IPC loss vs. baseline: naive −74%, eager −50%,
  InvisiSpec −46%, **DoM −19%, DoM+VP −11%**. Mean VTAGE hit rate on shadowed misses is
  only 16%.

### RISC-V-specific simplifications

- **No M-shadow.** gem5 O3 defaults to `needsTSO=False` (RVWMO), so loads are never squashed
  for load-load order. Consequence: the paper's VP-shadow was *covered by* the M-shadow under
  TSO, so **we must track the VP-shadow explicitly.**
- **E-shadow is memory-only.** RISC-V integer divide never traps (divide-by-zero returns all
  ones), and FP exceptions only set `fflags`. Only memory ops cast E-shadows.
- **TLB in SE mode** has no observable miss channel to delay, so we document it as out of
  scope.

### Implementation plan

- **D1, shadow tracker** (Phase 0, shared with SPT). Each cycle, walk the ROB in order and set
  `inst->shadowed` for every load that has an older shadow-caster:
  - C: `isControl() && !isExecuted()`
  - D: store `&& !effAddrValid()`
  - E: `isMemRef() && !translationCompleted()`
  - VP: `vpPending`

  Mode `spectre` = C only (matches SPT's VP and the PoC); mode `paper` = C+D+E+VP.
- **D2, naive and eager delay** (Phase 0, no cache changes). In `LSQUnit::executeLoad`: if the
  load is shadowed (eager) or not at the ROB head (naive), `deferMemInst()` it with a
  `specDelayed` flag. Extend `IQ::getDeferredMemInstToExecute` to release it once that
  condition clears. This exercises the hold-and-release path that SPT S1 also uses.
- **D3, Delay-on-Miss** (cache change, `mem/cache`):
  - Add a request flag `SPEC_HIT_ONLY`. Bit `0x08000000` is currently free in
    `mem/request.hh`.
  - The LSQ sets the flag on shadowed loads.
  - Add a `Cache` param `honorSpecHitOnly`, true only for L1D.
  - On a **miss** (including an MSHR hit, since the data isn't present): don't allocate an
    MSHR, don't fire `ppMiss` or the prefetcher; return a "spec-miss" response after the
    lookup latency.
  - On a **hit:** serve the data, but use a non-touching lookup (no replacement update, no
    `ppHit`), and queue the address for release.
  - In the LSQ, treat a spec-miss response like a cache-blocked load: clear the issued, effAddr
    and translation state, then `deferMemInst` until unshadowed and reissue normally.
  - On release of a hit: touch the line's replacement state. Calling the L1 through a pointer
    param on the CPU is an acceptable simulator shortcut, since the paper notes this is off the
    critical path.
  - Loads satisfied by store-to-load forwarding never reach the cache, so they are always
    allowed.
- **D4, value prediction:**
  - **Predictor:** a new `ValuePredictor` SimObject (`predict(pc,size)`, `update(pc,value)` at
    commit), with three implementations:
    - `LastValue`, for bring-up.
    - `VTAGE` 13×128, using commit-time path history (simpler, and never trained on
      speculative data).
    - `Oracle(p)`, which reads the true value functionally and answers with probability p.
  - **Integration on a spec-miss with a confident prediction:**
    - Build a response packet carrying the predicted bytes and run the normal writeback path,
      so `completeAcc` applies RISC-V sign/zero extension and dependents wake up.
    - Mark the load `vpPending`. Commit must refuse to retire it while that flag is set, and
      the tracker treats it as a shadow-caster.
  - **Validation:** once the load is unshadowed and is the oldest `vpPending` load, reissue it
    as a normal load and compare the returned bytes.
    - On a match: clear `vpPending`.
    - On a mismatch: squash using the memory-order-violation path, including the load itself,
      so it re-executes non-speculatively.
- **D5, configs:** `--defense {delay-naive,delay-eager,dom,dom-vp} --vp {lastvalue,vtage,oracle50,oracle100} --shadows {spectre,paper}`.

**Size estimate:** D1+D2 about 300 lines; D3 about 300 (half in `mem/cache`); D4 about 600–800
(predictor plus O3 replay). VP misprediction recovery is the riskiest piece.

---

## Phase order and validation

| Phase | Deliverable | Security check | Performance data point |
| --- | --- | --- | --- |
| 0 | Shadow tracker, LSQ hold/release, `--defense` plumbing | naive and eager: PoC 0/8 | naive, eager |
| 1 | SPT S1–S3 | PoC 0/8 | SPT SecureBaseline, Fwd |
| 2 | DoM (D3) | PoC 0/8 (the transmit load misses → dropped) | DoM |
| 3 | SPT S4–S5 | PoC 0/8 | SPT Bwd, ShadowL1, ShadowMem |
| 4 | DoM+VP (D4) | PoC 0/8; **benign outputs must still match baseline byte-for-byte** (catches replay bugs) | DoM+VP ×{VTAGE, oracle} |
| 5 | Matrix in `run_experiment.py`, plots | — | all × {boom, p870} |

Notes:

- **Security caveat for DoM:** the current PoC's transmitter is a Flush+Reload *miss*, so it
  tests DoM's miss path. Without the deferred replacement update in D3, an LRU-state channel
  would remain. Consider adding an LRU-based PoC variant if time allows.
- **Fair comparison:** the paper's "eager delay" is the natural comparison point for `spec.fence`.
  Both stop speculative loads, but eager delay needs no recompilation.

## Open decisions (recommended choice first)

1. **Threat model:** default to C-shadow / Spectre VP for both SPT and DoM. This matches the
   PoC and `spec.fence`. Use futuristic/paper mode as a sensitivity run.
2. **Shadow L1:** done both ways (`l1` and `mem`), using a direct L1D observer
   instead of `ppEvict`.
3. **VP predictor:** run Oracle-50/100 first (cheap, and isolates O3 replay correctness), then
   VTAGE.
4. **Build tree:** do all of this in the repo's `gem5/` (the Docker build), not
   `~/Applications/gem5`. The `Makefile` and `run_experiment.py` still default `GEM5` to the
   host tree, so set `$GEM5` explicitly.

## Appendix: regenerate the SPT-vs-base diff

```sh
git clone https://github.com/FPSG-UIUC/SPT.git spt
mkdir base && git -C ~/Applications/gem5 archive 38a1e23c39 src configs | tar -x -C base
diff -ruN base/src spt/src > spt_full.diff           # ~10.6k lines
grep -rn "Rutvik, SPT" spt/src | cut -d: -f1 | sort | uniq -c   # SPT-specific hunks
```
