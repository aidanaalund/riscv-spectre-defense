/*
 * spectre-defense project: observer of the data held in an L1 data cache.
 *
 * SPT's shadow L1 (cpu/o3/spt.hh) implements this interface and attaches
 * itself to its core's L1D with BaseCache::setSpecShadow(). The cache calls
 * it synchronously at the moment its data is read or changes, so the
 * observer sees the cache's own tag-check and replacement decisions, as the
 * SPT paper's shadow L1 does (Choudhary et al., MICRO'21, Section 7.5). The
 * cache only reports events; the taint policy lives in the observer.
 */

#ifndef __MEM_CACHE_SPEC_SHADOW_HH__
#define __MEM_CACHE_SPEC_SHADOW_HH__

#include "base/types.hh"
#include "mem/packet.hh"

namespace gem5
{

class SpecShadowObserver
{
  public:
    virtual ~SpecShadowObserver() = default;

    /** A CPU-side read is being served from the block's data. */
    virtual void shadowRead(PacketPtr pkt) = 0;

    /**
     * pkt has just written the block's data: a store, SC, AMO, functional
     * write, or a writeback from a cache above. pkt's range may extend
     * past the block (functional writes); tainting extra bytes is safe.
     */
    virtual void shadowWrite(PacketPtr pkt) = 0;

    /**
     * The block at blk_addr was filled or invalidated: whatever the
     * observer knew about its previous data no longer applies.
     */
    virtual void shadowReset(Addr blk_addr) = 0;
};

} // namespace gem5

#endif // __MEM_CACHE_SPEC_SHADOW_HH__
