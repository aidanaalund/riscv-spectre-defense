#include <stdint.h>
#include <stdio.h>
#include <gem5/m5ops.h>
#include "../riscv_asm.h"

#define OPERATIONS 4096

static volatile uint32_t exponent = 0xa5a5f00du;

static __attribute__((noinline)) uint32_t
modpow(uint32_t base, uint32_t exp)
{
    const uint64_t modulus = 4294967291ull;
    uint64_t result = 1;
    for (int bit = 31; bit >= 0; bit--) {
        result = result * result % modulus;
        if ((exp >> bit) & 1) {
            SPEC_BARRIER();
            result = result * base % modulus;
        } else {
            SPEC_BARRIER();
        }
    }
    return (uint32_t)result;
}

int main(void)
{
    uint64_t sum = 0;
    for (unsigned i = 0; i < 256; i++)
        sum += modpow(i + 2, exponent);
    _no_opt(sum);

    sum = 0;
    m5_reset_stats(0, 0);
    for (unsigned i = 0; i < OPERATIONS; i++)
        sum += modpow(i % 256 + 2, exponent);
    _no_opt(sum);
    m5_dump_stats(0, 0);

    printf("operations %u\nresult %llu\n", OPERATIONS,
           (unsigned long long)sum);
    if (sum != 8951739858624ull) {
        puts("FAIL");
        return 1;
    }
    puts("PASS");
    return 0;
}
