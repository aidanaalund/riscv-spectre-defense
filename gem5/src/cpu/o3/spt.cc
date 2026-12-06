/*
 * spectre-defense project: Speculative Privacy Tracking (SPT). See spt.hh.
 */

#include "cpu/o3/spt.hh"

#include <algorithm>
#include <cstring>
#include <limits>
#include <unordered_set>

#include "base/logging.hh"
#include "base/trace.hh"
#include "cpu/o3/cpu.hh"
#include "cpu/o3/dyn_inst.hh"
#include "cpu/o3/lsq.hh"
#include "debug/SPT.hh"
#include "mem/cache/base.hh"
#include "mem/packet.hh"
#include "mem/request.hh"
#include "sim/faults.hh"

namespace gem5
{

namespace o3
{

namespace
{

SPT::Untaint
parseUntaint(const std::string &s)
{
    if (s == "none") return SPT::Untaint::None;
    if (s == "fwd") return SPT::Untaint::Fwd;
    if (s == "bwd") return SPT::Untaint::Bwd;
    if (s == "ideal") return SPT::Untaint::Ideal;
    fatal("sptUntaint must be none|fwd|bwd|ideal, got '%s'", s);
}

SPT::Mode
parseMode(const std::string &defense)
{
    if (defense == "none") return SPT::Mode::None;
    if (defense == "naive") return SPT::Mode::Naive;
    if (defense == "fence") return SPT::Mode::Fence;
    if (defense == "spt") return SPT::Mode::Spt;
    if (defense == "dom") return SPT::Mode::Dom;
    fatal("specDefense must be none|naive|fence|spt|dom, got '%s'", defense);
}

bool
parseShadows(const std::string &s)
{
    if (s == "spectre") return false;
    if (s == "paper") return true;
    fatal("specShadows must be spectre|paper, got '%s'", s);
}

SPT::Vp
parseVp(const std::string &s)
{
    if (s == "none") return SPT::Vp::None;
    if (s == "oracle") return SPT::Vp::Oracle;
    if (s == "lastvalue") return SPT::Vp::LastValue;
    fatal("vpPredictor must be none|oracle|lastvalue, got '%s'", s);
}

SPT::Shadow
parseShadow(const std::string &s)
{
    if (s == "none") return SPT::Shadow::None;
    if (s == "l1") return SPT::Shadow::L1;
    if (s == "mem") return SPT::Shadow::Mem;
    fatal("sptShadow must be none|l1|mem, got '%s'", s);
}

bool
parseFuturistic(const std::string &s)
{
    if (s == "spectre") return false;
    if (s == "futuristic") return true;
    fatal("sptThreatModel must be spectre|futuristic, got '%s'", s);
}

/**
 * Ops for which backward untaint is sound on RV64: the result is a bijective
 * function of either operand when the other is known. The 32-bit "*w" forms
 * are deliberately absent: they truncate their inputs to bits [31:0], so the
 * upper 32 bits of a source cannot be recovered from the result.
 */
const std::unordered_set<std::string> invertibleOps = {
    "add", "addi", "sub", "xor", "xori",
    "c_add", "c_addi", "c_sub", "c_xor", "c_mv",
    "c_addi16sp", "c_addi4spn",
};

} // anonymous namespace

SPT::SPT(CPU *_cpu, const BaseO3CPUParams &p, unsigned num_phys_regs)
    : cpu(_cpu),
      mode(parseMode(p.specDefense)),
      futuristic(parseFuturistic(p.sptThreatModel)),
      untaintMode(parseUntaint(p.sptUntaint)),
      untaintWidth(p.sptUntaintWidth),
      lazyImplicitFlow(p.sptLazyImplicitFlow),
      paperShadows(parseShadows(p.specShadows)),
      mShadows(p.specMShadows),
      l1d(p.specL1D),
      shadow(parseShadow(p.sptShadow)),
      vp(parseVp(p.vpPredictor)),
      vpCoverage(p.vpCoverage),
      vpErrorRate(p.vpErrorRate),
      vpConfidence(p.vpConfidence),
      vpIssueWidth(p.issueWidth),
      vpRng(p.vpSeed),
      vpUniform(0.0, 1.0),
      vpTable(p.vpTableEntries),
      taint(num_phys_regs, 0),
      numPhysRegs(num_phys_regs),
      stats(_cpu)
{
    fatal_if(tracking() && untaintMode != Untaint::Ideal && untaintWidth == 0,
             "sptUntaintWidth must be > 0 (use sptUntaint=ideal for an "
             "unbounded untaint bandwidth)");
    fatal_if(vp != Vp::None && !dom(),
             "vpPredictor requires specDefense=dom");
    fatal_if(mShadows && !dom(), "specMShadows requires specDefense=dom");
    fatal_if(vp == Vp::LastValue && vpTable.empty(),
             "vpTableEntries must be > 0");

    if (shadow != Shadow::None) {
        // As in the original artifact, memory taint tracking only makes
        // sense on top of register untainting.
        fatal_if(!tracking() || untaintMode == Untaint::None,
                 "sptShadow=l1|mem requires specDefense=spt with "
                 "sptUntaint != none");
        fatal_if(!l1d, "sptShadow=l1|mem requires specL1D (the L1D)");
        blkSize = l1d->getBlockSize();
        fatal_if(blkSize == 0 || blkSize > 64 || (blkSize & (blkSize - 1)),
                 "shadow L1 supports power-of-two lines up to 64 B, L1D "
                 "has %u", blkSize);
        l1d->setSpecShadow(this);
    }
}

bool
SPT::tracked(PhysRegIdPtr reg) const
{
    return reg && !reg->is(InvalidRegClass) && !reg->is(MiscRegClass) &&
           reg->flatIndex() < numPhysRegs;
}

bool
SPT::isTainted(PhysRegIdPtr reg) const
{
    return tracked(reg) && taint[reg->flatIndex()];
}

void
SPT::setTaint(PhysRegIdPtr reg, bool t)
{
    if (tracked(reg))
        taint[reg->flatIndex()] = t;
}

bool
SPT::srcTainted(const DynInstPtr &inst, int idx) const
{
    return isTainted(inst->renamedSrcIdx(idx));
}

bool
SPT::argsTainted(const DynInstPtr &inst) const
{
    for (int i = 0; i < inst->numSrcRegs(); i++) {
        if (srcTainted(inst, i))
            return true;
    }
    return false;
}

bool
SPT::addrTainted(const DynInstPtr &inst) const
{
    // Every RV64 memory op (scalar, FP, RVC, LR/SC, AMO) carries its base
    // address register in source slot 0; slot 1, if any, is store data.
    return inst->isMemRef() && inst->numSrcRegs() > 0 && srcTainted(inst, 0);
}

void
SPT::taintRenamedDest(PhysRegIdPtr reg)
{
    if (!tracking() || !tracked(reg))
        return;
    taint[reg->flatIndex()] = 1;
    stats.taintedAtRename++;
}

bool
SPT::storeDataTainted(const DynInstPtr &inst) const
{
    // Source 0 is the address; every other source feeds the stored data.
    for (int i = 1; i < inst->numSrcRegs(); i++) {
        if (srcTainted(inst, i))
            return true;
    }
    return false;
}

void
SPT::noteCommit(const DynInstPtr &inst)
{
    if (shadow != Shadow::None && inst->isStore() && !inst->isAtomic())
        inst->sptDataPublic(!storeDataTainted(inst));
}

uint64_t
SPT::lineMask(Addr addr, unsigned size) const
{
    const unsigned off = addr & (blkSize - 1);
    assert(size > 0 && off + size <= blkSize);
    const uint64_t ones = size >= 64 ? ~uint64_t(0)
                                     : (uint64_t(1) << size) - 1;
    return ones << off;
}

void
SPT::shadowRead(PacketPtr pkt)
{
    auto *req = pkt->findNextSenderState<LSQ::LSQRequest>();
    if (!req)
        return;     // not a load from this core's LSQ (e.g. page walker)
    const DynInstPtr &inst = req->instruction();
    // A squashed load's destination register may already be reallocated,
    // so its taint says nothing about this data. Split loads stay secret
    // (conservative; they are rare and need both halves to agree).
    if (!inst || inst->isSquashed() || !inst->isLoad() || inst->isAtomic() ||
        inst->numDestRegs() == 0 || req->isSplit()) {
        return;
    }

    stats.shadowReads++;
    const Addr line = pkt->getAddr() & ~Addr(blkSize - 1);
    const uint64_t mask = lineMask(pkt->getAddr(), pkt->getSize());
    auto it = shadowLines.find(line);
    bool pub = it != shadowLines.end() && (it->second & mask) == mask;

    // Rule 2 (Section 6.8): the load's destination is already public, so
    // the bytes it reads are public too. The shadow L1 is accessed in
    // parallel with the L1D, so this sees exactly the data being read.
    PhysRegIdPtr dest = inst->renamedDestIdx(0);
    if (!pub && tracked(dest) && !isTainted(dest)) {
        shadowLines[line] |= mask;
        stats.shadowLoadDeclassify++;
        DPRINTF(SPT, "[sn:%llu] PC %s public load: bytes %#x+%u now public\n",
                inst->seqNum, inst->pcState(), pkt->getAddr(),
                pkt->getSize());
        return;
    }
    if (pub)
        stats.shadowPublicReads++;
    inst->sptShadowPublic(pub);
}

void
SPT::shadowWrite(PacketPtr pkt)
{
    // Only a plain committed store whose data operand was public writes
    // public bytes. Everything else (AMOs, functional writes, writebacks,
    // stores with secret data) makes the written bytes secret.
    bool pub = false;
    bool from_store = false;
    if (auto *req = pkt->findNextSenderState<LSQ::LSQRequest>()) {
        const DynInstPtr &inst = req->instruction();
        from_store = inst && inst->isStore() && !inst->isAtomic();
        pub = from_store && inst->sptDataPublic();
    }
    if (from_store) {
        if (pub)
            stats.shadowPublicStores++;
        else
            stats.shadowSecretStores++;
    }

    Addr addr = pkt->getAddr();
    const Addr end = addr + pkt->getSize();
    while (addr < end) {
        const Addr line = addr & ~Addr(blkSize - 1);
        const Addr stop = std::min<Addr>(end, line + blkSize);
        const uint64_t mask = lineMask(addr, stop - addr);
        if (pub) {
            shadowLines[line] |= mask;
        } else {
            auto it = shadowLines.find(line);
            if (it != shadowLines.end() && !(it->second &= ~mask))
                shadowLines.erase(it);
        }
        addr = stop;
    }
}

void
SPT::shadowReset(Addr blk_addr)
{
    // ShadowMem keeps taint across evictions (bottomless). Note this also
    // ignores invalidations by other cores' writes, so it is an idealized
    // single-core configuration, as in the original artifact.
    if (shadow == Shadow::Mem)
        return;
    if (shadowLines.erase(blk_addr & ~Addr(blkSize - 1)))
        stats.shadowEvictions++;
}

bool
SPT::gateBlocks(const DynInstPtr &inst) const
{
    switch (mode) {
      case Mode::None:
        return false;
      case Mode::Naive:
      case Mode::Fence:
        return inst->isMemRef() && !inst->specUnsquashable();
      case Mode::Dom:
        return inst->isLoad() && inst->domMissed() &&
               !inst->specUnsquashable() &&
               !(inst->domCacheMiss() && domReadReady(inst));
      case Mode::Spt:
        // Transmitters at the VP were declassified by tick(), so a tainted
        // address here always means "not yet unsquashable".
        return addrTainted(inst);
    }
    return false;
}

void
SPT::noteDelayed(const DynInstPtr &inst)
{
    if (inst->specDelayed())
        return;
    inst->specDelayed(true);
    inst->specDelayStart = uint64_t(cpu->curCycle());
    stats.delayedTransmitters++;
    DPRINTF(SPT, "[sn:%llu] PC %s held: tainted address\n",
            inst->seqNum, inst->pcState());
}

void
SPT::noteReleased(const DynInstPtr &inst)
{
    if (!inst->specDelayed())
        return;
    inst->specDelayed(false);
    stats.delayedCycles += uint64_t(cpu->curCycle()) - inst->specDelayStart;
    DPRINTF(SPT, "[sn:%llu] PC %s released after %llu cycles\n",
            inst->seqNum, inst->pcState(),
            uint64_t(cpu->curCycle()) - inst->specDelayStart);
}

bool
SPT::deferSquash(const DynInstPtr &inst)
{
    // Only SPT needs this: under Fence no load has acted on a secret, so a
    // mispredicting branch leaks nothing by squashing immediately.
    if (!tracking() || !lazyImplicitFlow)
        return false;
    if (inst->specUnsquashable() || !argsTainted(inst))
        return false;

    inst->specPendingSquash(true);
    pending[inst->threadNumber].push_back(inst);
    stats.deferredSquashes++;
    DPRINTF(SPT, "[sn:%llu] PC %s tainted mispredict: squash deferred\n",
            inst->seqNum, inst->pcState());
    return true;
}

std::vector<DynInstPtr>
SPT::takeRaisableSquashes(ThreadID tid)
{
    std::vector<DynInstPtr> out;
    auto &list = pending[tid];
    for (auto it = list.begin(); it != list.end(); ) {
        const DynInstPtr &inst = *it;
        if (inst->isSquashed()) {
            it = list.erase(it);
        } else if (inst->specUnsquashable()) {
            inst->specSquashRaised(true);
            stats.raisedSquashes++;
            DPRINTF(SPT, "[sn:%llu] PC %s reached VP: raising squash\n",
                    inst->seqNum, inst->pcState());
            out.push_back(inst);
            it = list.erase(it);
        } else {
            ++it;
        }
    }
    std::sort(out.begin(), out.end(),
              [](const DynInstPtr &a, const DynInstPtr &b) {
                  return a->seqNum < b->seqNum;
              });
    return out;
}

void
SPT::updateVisibility(ThreadID tid)
{
    // Walk the ROB oldest-first. An instruction is unsquashable once every
    // older control inst has resolved (Spectre) or every older inst has
    // completed (Futuristic). A branch with a deferred squash counts as
    // unresolved: readyToCommit() is false while the squash is pending.
    bool prev_ok = true;
    bool expect_target = false;
    Addr target = 0;
    // Shadow L1: has an older in-flight store a secret address? Such a
    // store might alias a younger load, so making that load's result
    // public would reveal whether it aliases (STLPublic, Section 6.7).
    // Committed stores were declassified at the VP, so the ROB suffices.
    bool secret_store_before = false;
    for (const DynInstPtr &inst : cpu->rob.getInstList(tid)) {
        if (inst->isSquashed())
            continue;

        if (expect_target) {
            expect_target = false;
            if (inst->pcState().instAddr() != target)
                prev_ok = false;
        }

        inst->specUnsquashable(prev_ok);

        const bool complete = inst->readyToCommit() && inst->isExecuted() &&
                              inst->getFault() == NoFault;
        if (mode == Mode::Naive) {
            prev_ok = false;
        } else if (futuristic) {
            if (!complete)
                prev_ok = false;
        } else if (inst->isControl() && !complete) {
            prev_ok = false;
        }
        if (inst->isControl() && inst->isExecuted() && inst->mispredicted()) {
            std::unique_ptr<PCStateBase> next(inst->pcState().clone());
            inst->staticInst->advancePC(*next);
            target = next->instAddr();
            expect_target = true;
        }
        if (paperShadows && mode != Mode::Spt) {
            if (inst->isStore() && !inst->effAddrValid())
                prev_ok = false;
            if (inst->isMemRef() && !inst->translationCompleted())
                prev_ok = false;
        }
        // A failed prediction must continue to shadow younger accesses
        // until commit processes its ReExec fault and squashes them.
        if (inst->vpPending() || inst->vpFailed())
            prev_ok = false;
        // M-shadow (TSO): from rename until its data returns, a load
        // shadows younger instructions, since an invalidation could still
        // force them to replay. LSQUnit::writeback() marks a load executed
        // only when the data arrives; a DoM-held load has not.
        if (mShadows && inst->isLoad() && !inst->isExecuted())
            prev_ok = false;

        if (dom() && inst->specUnsquashable() && inst->domHitPending())
            domRelease(inst);

        // Declassify: a transmitter at the VP is about to leak its address
        // non-speculatively, so its address operand is now public.
        if (tracking() && inst->specUnsquashable() && addrTainted(inst)) {
            setTaint(inst->renamedSrcIdx(0), false);
            stats.vpUntaints++;
            DPRINTF(SPT, "[sn:%llu] PC %s at VP: address declassified\n",
                    inst->seqNum, inst->pcState());
        }

        // Shadow L1: the load read only public bytes from the L1D, and
        // STLPublic holds, so its result is public.
        if (inst->sptShadowPublic() && !secret_store_before &&
            !addrTainted(inst)) {
            inst->sptShadowPublic(false);
            PhysRegIdPtr dest = inst->renamedDestIdx(0);
            if (isTainted(dest)) {
                setTaint(dest, false);
                stats.shadowUntaints++;
                DPRINTF(SPT, "[sn:%llu] PC %s load of public L1D bytes: "
                        "result untainted\n", inst->seqNum, inst->pcState());
            }
        }
        if ((inst->isStore() || inst->isAtomic()) && addrTainted(inst))
            secret_store_before = true;
    }
}

bool
SPT::backwardInvertible(const DynInstPtr &inst) const
{
    return invertibleOps.count(inst->staticInst->getName()) != 0;
}

void
SPT::propagateUntaint(ThreadID tid)
{
    if (untaintMode == Untaint::None)
        return;

    const bool ideal = untaintMode == Untaint::Ideal;
    const bool bwd = untaintMode == Untaint::Bwd || ideal;
    const size_t budget = ideal ? std::numeric_limits<size_t>::max()
                                : untaintWidth;

    struct Item { PhysRegIdPtr reg; bool backward; };
    std::vector<Item> queue;

    auto enqueue = [&](PhysRegIdPtr reg, bool backward) {
        for (const Item &q : queue) {
            if (q.reg == reg)
                return true;
        }
        if (queue.size() >= budget)
            return false;
        queue.push_back({reg, backward});
        return true;
    };

    do {
        queue.clear();
        bool full = false;

        // Oldest instructions first; within an instruction, destinations
        // (forward) before sources (backward), as in the original code.
        for (const DynInstPtr &inst : cpu->rob.getInstList(tid)) {
            if (inst->isSquashed())
                continue;

            // Forward: a non-memory instruction whose operands are all
            // public produces a public result. Load results stay secret.
            if (!inst->isMemRef() && !argsTainted(inst)) {
                for (int i = 0; i < inst->numDestRegs(); i++) {
                    PhysRegIdPtr d = inst->renamedDestIdx(i);
                    if (isTainted(d) && !enqueue(d, false))
                        full = true;
                }
            }

            // Backward: invertible op with a public result and exactly one
            // secret operand -> that operand is public too.
            if (bwd && inst->numDestRegs() == 1 && backwardInvertible(inst)) {
                PhysRegIdPtr d = inst->renamedDestIdx(0);
                if (tracked(d) && !isTainted(d)) {
                    int tainted_src = -1, n_tainted = 0;
                    for (int i = 0; i < inst->numSrcRegs(); i++) {
                        if (srcTainted(inst, i)) {
                            tainted_src = i;
                            n_tainted++;
                        }
                    }
                    if (n_tainted == 1 &&
                        !enqueue(inst->renamedSrcIdx(tainted_src), true)) {
                        full = true;
                    }
                }
            }
        }

        if (full)
            stats.untaintQueueFull++;

        for (const Item &q : queue) {
            if (!isTainted(q.reg))
                continue;
            setTaint(q.reg, false);
            if (q.backward)
                stats.bwdUntaints++;
            else
                stats.fwdUntaints++;
        }
    } while (ideal && !queue.empty());
}

void
SPT::tick()
{
    if (mode == Mode::None)
        return;
    for (ThreadID tid : cpu->activeThreads) {
        updateVisibility(tid);
        if (tracking())
            propagateUntaint(tid);
        if (vp != Vp::None)
            vpIssueCheck(tid);
    }
}

bool
SPT::domShadowed(const DynInstPtr &inst) const
{
    return dom() && !inst->specUnsquashable();
}

void
SPT::noteDomSent(const DynInstPtr &inst)
{
    stats.domHitOnlyLoads++;
    DPRINTF(SPT, "[sn:%llu] PC %s shadowed: hit-only access\n",
            inst->seqNum, inst->pcState());
}

void
SPT::noteDomHit(const DynInstPtr &inst)
{
    stats.domSpecHits++;
    inst->domHitPending(true);
}

void
SPT::noteVpHit(const DynInstPtr &inst)
{
    stats.vpSpecHits++;
    inst->domHitPending(true);
}

void
SPT::noteDomHold(const DynInstPtr &inst, bool after_miss)
{
    if (after_miss)
        stats.domSpecMisses++;
    else
        stats.domHeld++;
    inst->domMissed(true);
    // Split/LLSC/uncacheable/local operations cannot use hit-only reads.
    // Only a real hit-only cache miss can retry early on a safe fill/fetch.
    inst->domCacheMiss(after_miss);
    noteDelayed(inst);
    DPRINTF(SPT, "[sn:%llu] PC %s shadowed %s: held until unshadowed\n",
            inst->seqNum, inst->pcState(),
            after_miss ? "L1 miss" : "access");
}

void
SPT::domRelease(const DynInstPtr &inst)
{
    inst->domHitPending(false);
    if (!l1d)
        return;
    RequestPtr req = std::make_shared<Request>(
        inst->effAddr, std::max(inst->effSize, 1u), 0,
        cpu->dataRequestorId(), inst->pcState().instAddr(),
        inst->contextId());
    req->setPaddr(inst->physEffAddr);
    l1d->specRelease(req);
    stats.domReleases++;
}

bool
SPT::vpOracle(const DynInstPtr &inst, uint8_t *data, unsigned size)
{
    if (vpUniform(vpRng) >= vpCoverage)
        return false;
    RequestPtr req = std::make_shared<Request>(
        inst->physEffAddr, size, 0, cpu->dataRequestorId());
    Packet pkt(req, MemCmd::ReadReq);
    pkt.dataStatic(data);
    cpu->iew.ldstQueue.getDataPort().sendFunctional(&pkt);
    return true;
}

bool
SPT::vpLastValue(const DynInstPtr &inst, uint8_t *data, unsigned size)
{
    const Addr pc = inst->pcState().instAddr();
    const VpEntry &e = vpTable[(pc >> 1) % vpTable.size()];
    if (e.pc != pc || e.size != size || e.confidence < vpConfidence)
        return false;
    std::memcpy(data, &e.value, size);
    return true;
}

bool
SPT::vpPredict(const DynInstPtr &inst, uint8_t *data, unsigned size)
{
    if (vp == Vp::None || size == 0 || size > sizeof(uint64_t))
        return false;
    stats.vpQueries++;
    const bool hit = vp == Vp::Oracle ? vpOracle(inst, data, size)
                                      : vpLastValue(inst, data, size);
    if (!hit)
        return false;
    if (vpErrorRate > 0 && vpUniform(vpRng) < vpErrorRate) {
        data[0] ^= 1;
        stats.vpInjectedErrors++;
    }
    stats.vpPredictions++;
    inst->vpPending(true);
    DPRINTF(SPT, "[sn:%llu] PC %s shadowed L1 miss: value predicted\n",
            inst->seqNum, inst->pcState());
    return true;
}

void
SPT::vpIssueCheck(ThreadID tid)
{
    unsigned issued = 0;
    for (const DynInstPtr &inst : cpu->rob.getInstList(tid)) {
        if (inst->isSquashed() || !inst->vpPending() || inst->vpChecking())
            continue;
        // TC'20 Section 7: validation obeys DoM too. A shadowed
        // validation may hit in L1, but a miss waits until unshadowed.
        // Retry a known miss as soon as its line is resident or a safe
        // fetch is available to join, even if an older shadow remains.
        if (inst->vpCheckMissed() && !inst->specUnsquashable() &&
            !domReadReady(inst)) {
            continue;
        }
        if (!cpu->iew.ldstQueue.sendVpCheck(inst))
            return;
        inst->vpChecking(true);
        stats.vpChecks++;
        // Use configured issue bandwidth and the LSQ's cache-port budget,
        // rather than imposing a separate one-validation-per-cycle cap.
        if (++issued >= vpIssueWidth)
            return;
    }
}

bool
SPT::domReadReady(const DynInstPtr &inst) const
{
    return l1d && l1d->specReadReady(inst->physEffAddr,
                                    inst->memReqFlags & Request::SECURE);
}

void
SPT::vpCheckMissed(const DynInstPtr &inst)
{
    inst->vpChecking(false);
    inst->vpCheckMissed(true);
    stats.vpCheckMisses++;
    cpu->wakeCPU();
}

void
SPT::vpChecked(const DynInstPtr &inst, bool match)
{
    inst->vpChecking(false);
    inst->vpCheckMissed(false);
    inst->vpPending(false);
    if (match) {
        stats.vpCorrect++;
    } else {
        stats.vpWrong++;
        inst->vpFailed(true);
        inst->fault = std::make_shared<ReExec>();
    }
    DPRINTF(SPT, "[sn:%llu] PC %s value prediction %s\n", inst->seqNum,
            inst->pcState(), match ? "validated" : "wrong: re-execute");
    cpu->wakeCPU();
}

void
SPT::vpTrain(const DynInstPtr &inst)
{
    if (vp != Vp::LastValue || !inst->isLoad() || !inst->memData ||
        !inst->effAddrValid() || inst->effSize == 0 ||
        inst->effSize > sizeof(uint64_t)) {
        return;
    }
    const Addr pc = inst->pcState().instAddr();
    uint64_t value = 0;
    std::memcpy(&value, inst->memData, inst->effSize);
    VpEntry &e = vpTable[(pc >> 1) % vpTable.size()];
    if (e.pc == pc && e.size == inst->effSize && e.value == value) {
        e.confidence = std::min(e.confidence + 1, vpConfidence);
    } else {
        e.pc = pc;
        e.size = inst->effSize;
        e.value = value;
        e.confidence = 0;
    }
}

SPT::SPTStats::SPTStats(CPU *cpu)
    : statistics::Group(cpu, "spt"),
      ADD_STAT(taintedAtRename, statistics::units::Count::get(),
               "Destination registers tainted at rename"),
      ADD_STAT(vpUntaints, statistics::units::Count::get(),
               "Transmitter address registers declassified at the VP"),
      ADD_STAT(fwdUntaints, statistics::units::Count::get(),
               "Registers untainted by forward propagation"),
      ADD_STAT(bwdUntaints, statistics::units::Count::get(),
               "Registers untainted by backward propagation"),
      ADD_STAT(delayedTransmitters, statistics::units::Count::get(),
               "Loads/stores held back because of a tainted address"),
      ADD_STAT(delayedCycles, statistics::units::Cycle::get(),
               "Total cycles transmitters were held back"),
      ADD_STAT(deferredSquashes, statistics::units::Count::get(),
               "Tainted branch mispredicts whose squash was deferred"),
      ADD_STAT(raisedSquashes, statistics::units::Count::get(),
               "Deferred squashes raised once the branch reached the VP"),
      ADD_STAT(untaintQueueFull, statistics::units::Count::get(),
               "Cycles in which untaint candidates exceeded the bandwidth"),
      ADD_STAT(shadowReads, statistics::units::Count::get(),
               "Loads served by the L1D that looked up the shadow L1"),
      ADD_STAT(shadowPublicReads, statistics::units::Count::get(),
               "Shadow L1 lookups that found every byte read public"),
      ADD_STAT(shadowUntaints, statistics::units::Count::get(),
               "Load results untainted by the shadow L1 (SL1Untaints)"),
      ADD_STAT(shadowLoadDeclassify, statistics::units::Count::get(),
               "Loads with a public result that made L1D bytes public"),
      ADD_STAT(shadowPublicStores, statistics::units::Count::get(),
               "Stores that wrote public data to the L1D"),
      ADD_STAT(shadowSecretStores, statistics::units::Count::get(),
               "Stores that wrote secret data to the L1D"),
      ADD_STAT(shadowEvictions, statistics::units::Count::get(),
               "L1D fills/invalidations that discarded public bytes"),
      ADD_STAT(domHitOnlyLoads, statistics::units::Count::get(),
               "Shadowed loads sent to the L1 as hit-only"),
      ADD_STAT(domSpecHits, statistics::units::Count::get(),
               "Hit-only loads served by L1 or an existing safe fetch"),
      ADD_STAT(domSpecMisses, statistics::units::Count::get(),
               "Hit-only loads that missed and were held"),
      ADD_STAT(domHeld, statistics::units::Count::get(),
               "Shadowed special/split loads held without a cache access"),
      ADD_STAT(domReleases, statistics::units::Count::get(),
               "Deferred replacement updates sent to the L1"),
      ADD_STAT(vpQueries, statistics::units::Count::get(),
               "Shadowed L1 misses offered to the value predictor"),
      ADD_STAT(vpPredictions, statistics::units::Count::get(),
               "Shadowed L1 misses answered with a predicted value"),
      ADD_STAT(vpInjectedErrors, statistics::units::Count::get(),
               "Predictions deliberately corrupted (vpErrorRate)"),
      ADD_STAT(vpChecks, statistics::units::Count::get(),
               "Validation requests issued, including hit-only probes"),
      ADD_STAT(vpCheckMisses, statistics::units::Count::get(),
               "Hit-only validation misses deferred until unshadowed"),
      ADD_STAT(vpSpecHits, statistics::units::Count::get(),
               "Validations served while speculative by L1 or a safe fetch"),
      ADD_STAT(vpCorrect, statistics::units::Count::get(),
               "Predictions confirmed by validation"),
      ADD_STAT(vpWrong, statistics::units::Count::get(),
               "Predictions refuted by validation (load re-executed)")
{
}

} // namespace o3
} // namespace gem5
