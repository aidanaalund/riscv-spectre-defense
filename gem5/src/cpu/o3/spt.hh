/*
 * spectre-defense project: Speculative Privacy Tracking (SPT) for the O3 CPU.
 *
 * A RISC-V / gem5-25.1 re-implementation of the defense from
 *   R. Choudhary, J. Yu, C. Fletcher, A. Morrison, "Speculative Privacy
 *   Tracking (SPT): Leaking Information From Speculative Execution Without
 *   Compromising Privacy", MICRO 2021.
 * ported from the authors' gem5 fork (github.com/FPSG-UIUC/SPT, itself built
 * on STT/InvisiSpec). See docs/spectre-defense-port-plan.md for what was kept,
 * what was dropped, and why.
 *
 * Model (matches the original code):
 *  - Every physical register written by an instruction is TAINTED (secret) at
 *    rename. Initial architectural state is public.
 *  - An instruction is UNSQUASHABLE (has reached the visibility point, VP)
 *    once every older control instruction has resolved (Spectre threat
 *    model) or every older instruction has completed (Futuristic model).
 *  - Loads, stores and AMOs are transmitters. A transmitter whose address
 *    operand is tainted is held back (not sent to the TLB/cache) until it
 *    reaches the VP. At the VP its address operand is DECLASSIFIED: the
 *    address is about to be leaked non-speculatively anyway.
 *  - Untaint propagation: forward (an ALU result computed only from public
 *    operands is public) and backward (for invertible ops, a public result
 *    and all-but-one public operands make the last operand public). Load
 *    results are never untainted by forward propagation.
 *  - Shadow L1 (sptShadow=l1, the paper's full SPT, Sections 6.8 and 7.5):
 *    byte-granular taint for the data in this core's L1D, kept in the core
 *    and driven by the L1D's own fill/eviction decisions through
 *    SpecShadowObserver. A filled line is all secret. A committed store
 *    overwrites its bytes with its data operand's taint; a load whose
 *    destination is already public makes the bytes it reads public. A load
 *    that reads only public bytes gets a public destination, once the
 *    store-to-load implicit branch is public too (STLPublic, Section 6.7).
 *    sptShadow=mem is the idealized "ShadowMem": evictions keep the taint.
 *  - Implicit flow ("Lazy"): a mispredicted branch with tainted operands that
 *    is not yet unsquashable defers its squash until it is.
 *
 * RISC-V notes: x0 (decoded as an invalid RegId) and CSR/misc registers are
 * always public. The address of every RISC-V memory op is source operand 0.
 */

#ifndef __CPU_O3_SPT_HH__
#define __CPU_O3_SPT_HH__

#include <cstdint>
#include <list>
#include <random>
#include <string>
#include <unordered_map>
#include <vector>

#include "base/statistics.hh"
#include "cpu/o3/dyn_inst_ptr.hh"
#include "cpu/o3/limits.hh"
#include "cpu/reg_class.hh"
#include "mem/cache/spec_shadow.hh"
#include "params/BaseO3CPU.hh"

namespace gem5
{

class BaseCache;

namespace o3
{

class CPU;

class SPT : public SpecShadowObserver
{
  public:
    /**
     * None  - no defense.
     * Fence - delay EVERY transmitter until it reaches the VP. Models an
     *         lfence after every branch without recompiling the workload,
     *         which is how both SPT (--scheme=SpectreSafeFence) and the
     *         delay-on-miss paper ("eager delay") get a software-fence
     *         baseline on unmodified binaries. Equivalent to SPT with
     *         everything permanently tainted, so it delays the same
     *         instruction set as Spt and only the condition differs.
     * Spt   - delay only transmitters whose address is secret.
     */
    enum class Mode { None, Naive, Fence, Spt, Dom };
    enum class Vp { None, Oracle, LastValue };
    enum class Untaint { None, Fwd, Bwd, Ideal };
    /** Taint tracking of memory data: none, shadow L1, shadow memory. */
    enum class Shadow { None, L1, Mem };

    SPT(CPU *_cpu, const BaseO3CPUParams &p, unsigned num_phys_regs);

    /** Is any delay-based defense active on this core? */
    bool enabled() const { return mode != Mode::None; }
    /** Is taint tracking live (SPT proper)? */
    bool tracking() const { return mode == Mode::Spt; }
    bool dom() const { return mode == Mode::Dom; }
    bool domShadowed(const DynInstPtr &inst) const;

    void noteDomSent(const DynInstPtr &inst);
    void noteDomHit(const DynInstPtr &inst);
    void noteVpHit(const DynInstPtr &inst);
    void noteDomHold(const DynInstPtr &inst, bool after_miss);
    bool vpPredict(const DynInstPtr &inst, uint8_t *data, unsigned size);
    void vpChecked(const DynInstPtr &inst, bool match);
    void vpCheckMissed(const DynInstPtr &inst);
    void vpTrain(const DynInstPtr &inst);

    /** Taint queries. Untracked registers (x0, CSRs) are public. */
    bool isTainted(PhysRegIdPtr reg) const;
    bool srcTainted(const DynInstPtr &inst, int idx) const;
    bool argsTainted(const DynInstPtr &inst) const;
    bool addrTainted(const DynInstPtr &inst) const;

    /** Rename hook: a freshly allocated destination register is secret. */
    void taintRenamedDest(PhysRegIdPtr reg);

    /**
     * Commit hook: record whether a store's data is public, for the shadow
     * L1. Must run at commit, while the store's source registers are still
     * mapped (a freed register can be reallocated and untainted).
     */
    void noteCommit(const DynInstPtr &inst);

    /** Shadow L1 (SpecShadowObserver), called by the L1D. */
    void shadowRead(PacketPtr pkt) override;
    void shadowWrite(PacketPtr pkt) override;
    void shadowReset(Addr blk_addr) override;

    /** IEW hook: must this transmitter be held back right now? */
    bool gateBlocks(const DynInstPtr &inst) const;
    /** IEW hook: bookkeeping when a transmitter is held / released. */
    void noteDelayed(const DynInstPtr &inst);
    void noteReleased(const DynInstPtr &inst);

    /**
     * IEW hook for a detected misprediction: returns true (and records the
     * instruction) if its squash must be deferred (Lazy implicit flow).
     */
    bool deferSquash(const DynInstPtr &inst);
    /** IEW hook: deferred squashes that may now be sent to commit. */
    std::vector<DynInstPtr> takeRaisableSquashes(ThreadID tid);

    /**
     * End-of-cycle update (called from CPU::tick after commit): recompute
     * the visibility point, declassify transmitters at the VP, then
     * propagate untaint.
     */
    void tick();

  private:
    void setTaint(PhysRegIdPtr reg, bool taint);
    bool tracked(PhysRegIdPtr reg) const;
    void updateVisibility(ThreadID tid);
    void propagateUntaint(ThreadID tid);
    bool backwardInvertible(const DynInstPtr &inst) const;
    bool storeDataTainted(const DynInstPtr &inst) const;
    /** Public-byte mask of [addr, addr+size) within addr's line. */
    uint64_t lineMask(Addr addr, unsigned size) const;
    void domRelease(const DynInstPtr &inst);
    bool domReadReady(const DynInstPtr &inst) const;
    void vpIssueCheck(ThreadID tid);
    bool vpOracle(const DynInstPtr &inst, uint8_t *data, unsigned size);
    bool vpLastValue(const DynInstPtr &inst, uint8_t *data, unsigned size);

    CPU *cpu;
    const Mode mode;
    const bool futuristic;
    const Untaint untaintMode;
    const unsigned untaintWidth;
    const bool lazyImplicitFlow;
    const bool paperShadows;
    const bool mShadows;
    BaseCache *const l1d;
    const Shadow shadow;

    const Vp vp;
    const double vpCoverage;
    const double vpErrorRate;
    const unsigned vpConfidence;
    const unsigned vpIssueWidth;
    std::mt19937_64 vpRng;
    std::uniform_real_distribution<double> vpUniform;

    struct VpEntry
    {
        Addr pc = 0;
        uint64_t value = 0;
        unsigned size = 0;
        unsigned confidence = 0;
    };
    std::vector<VpEntry> vpTable;

    /** One taint bit per renameable physical register (by flat index). */
    std::vector<uint8_t> taint;
    const unsigned numPhysRegs;

    /**
     * Shadow L1: line address -> one bit per byte, set = PUBLIC. A line
     * with no entry is all secret, which is the state of every freshly
     * filled line, so an eviction or fill just erases the entry.
     */
    std::unordered_map<Addr, uint64_t> shadowLines;
    unsigned blkSize = 0;

    /** Mispredicted tainted branches whose squash is deferred. */
    std::list<DynInstPtr> pending[MaxThreads];

    struct SPTStats : public statistics::Group
    {
        SPTStats(CPU *cpu);

        statistics::Scalar taintedAtRename;
        statistics::Scalar vpUntaints;
        statistics::Scalar fwdUntaints;
        statistics::Scalar bwdUntaints;
        statistics::Scalar delayedTransmitters;
        statistics::Scalar delayedCycles;
        statistics::Scalar deferredSquashes;
        statistics::Scalar raisedSquashes;
        statistics::Scalar untaintQueueFull;
        statistics::Scalar shadowReads;
        statistics::Scalar shadowPublicReads;
        statistics::Scalar shadowUntaints;
        statistics::Scalar shadowLoadDeclassify;
        statistics::Scalar shadowPublicStores;
        statistics::Scalar shadowSecretStores;
        statistics::Scalar shadowEvictions;
        statistics::Scalar domHitOnlyLoads;
        statistics::Scalar domSpecHits;
        statistics::Scalar domSpecMisses;
        statistics::Scalar domHeld;
        statistics::Scalar domReleases;
        statistics::Scalar vpQueries;
        statistics::Scalar vpPredictions;
        statistics::Scalar vpInjectedErrors;
        statistics::Scalar vpChecks;
        statistics::Scalar vpCheckMisses;
        statistics::Scalar vpSpecHits;
        statistics::Scalar vpCorrect;
        statistics::Scalar vpWrong;
    } stats;
};

} // namespace o3
} // namespace gem5

#endif // __CPU_O3_SPT_HH__
