#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define NODES (1u << 17)
#define ROUNDS 6
#define TABLE (1u << 14)

struct node {
    uint32_t next;
    int32_t val;
    int16_t half;
    int8_t byte;
    uint8_t flag;
    uint32_t pad;
};

static struct node nodes[NODES];
static int8_t i8[NODES];
static int16_t i16[NODES];
static int32_t i32[NODES];
static int64_t i64[NODES];
static uint32_t keys[TABLE];
static uint32_t slots[TABLE * 2];

static uint64_t rng = 0x9e3779b97f4a7c15ull;

static uint64_t next_rand(void)
{
    rng ^= rng << 13;
    rng ^= rng >> 7;
    rng ^= rng << 17;
    return rng;
}

static uint64_t fnv(uint64_t h, uint64_t v)
{
    for (int i = 0; i < 8; i++) {
        h ^= (v >> (8 * i)) & 0xff;
        h *= 0x100000001b3ull;
    }
    return h;
}

static void build(void)
{
    uint32_t *perm = malloc(NODES * sizeof(uint32_t));
    for (uint32_t i = 0; i < NODES; i++)
        perm[i] = i;
    for (uint32_t i = NODES - 1; i > 0; i--) {
        uint32_t j = next_rand() % (i + 1);
        uint32_t t = perm[i];
        perm[i] = perm[j];
        perm[j] = t;
    }
    for (uint32_t i = 0; i < NODES; i++) {
        struct node *n = &nodes[perm[i]];
        n->next = perm[(i + 1) % NODES];
        uint64_t r = next_rand();
        n->val = (r & 7) ? 42 : (int32_t)(r >> 16);
        n->half = (int16_t)((r & 3) ? -3 : (int16_t)(r >> 24));
        n->byte = (int8_t)((r & 1) ? -1 : (int8_t)(r >> 40));
        n->flag = (uint8_t)(r >> 56);
        i8[i] = (int8_t)(r >> 3);
        i16[i] = (int16_t)(r >> 11);
        i32[i] = (int32_t)(r >> 19);
        i64[i] = (int64_t)(r ^ (r << 7));
    }
    free(perm);
}

static uint64_t chase(void)
{
    uint64_t h = 0xcbf29ce484222325ull;
    uint32_t p = 0;
    int64_t acc = 0;
    for (int r = 0; r < ROUNDS; r++) {
        for (uint32_t k = 0; k < NODES / 4; k++) {
            struct node *n = &nodes[p];
            if (n->flag & 1)
                acc += n->val;
            else
                acc -= n->half;
            if (n->byte < 0)
                acc ^= (int64_t)n->byte << 3;
            p = n->next;
        }
        h = fnv(h, (uint64_t)acc);
        h = fnv(h, p);
    }
    return h;
}

static uint64_t widths(void)
{
    uint64_t h = 0xcbf29ce484222325ull;
    int64_t s8 = 0, s16 = 0, s32 = 0, s64 = 0;
    for (uint32_t i = 0; i < NODES; i++) {
        uint32_t j = (i * 2654435761u) & (NODES - 1);
        s8 += i8[j];
        s16 += i16[j];
        s32 += i32[j];
        if (i32[j] < 0)
            s64 += i64[j] >> 5;
        else
            s64 -= (uint8_t)i8[j];
    }
    h = fnv(h, (uint64_t)s8);
    h = fnv(h, (uint64_t)s16);
    h = fnv(h, (uint64_t)s32);
    return fnv(h, (uint64_t)s64);
}

static uint64_t hashing(void)
{
    uint64_t h = 0xcbf29ce484222325ull;
    memset(slots, 0, sizeof(slots));
    for (uint32_t i = 0; i < TABLE; i++)
        keys[i] = (uint32_t)next_rand() | 1;
    uint32_t inserted = 0, probes = 0;
    for (uint32_t i = 0; i < TABLE; i++) {
        uint32_t k = keys[i];
        uint32_t s = (k * 2246822519u) & (TABLE * 2 - 1);
        while (slots[s] && slots[s] != k) {
            s = (s + 1) & (TABLE * 2 - 1);
            probes++;
        }
        if (!slots[s]) {
            slots[s] = k;
            inserted++;
        }
    }
    uint32_t found = 0;
    for (uint32_t i = 0; i < TABLE; i++) {
        uint32_t k = keys[(i * 7) & (TABLE - 1)] ^ ((i & 3) == 0);
        uint32_t s = (k * 2246822519u) & (TABLE * 2 - 1);
        while (slots[s]) {
            if (slots[s] == k) {
                found++;
                break;
            }
            s = (s + 1) & (TABLE * 2 - 1);
        }
    }
    h = fnv(h, inserted);
    h = fnv(h, probes);
    return fnv(h, found);
}

static int cmp(const void *a, const void *b)
{
    int32_t x = *(const int32_t *)a, y = *(const int32_t *)b;
    return (x > y) - (x < y);
}

static uint64_t sorting(void)
{
    uint64_t h = 0xcbf29ce484222325ull;
    int32_t *v = malloc(TABLE * sizeof(int32_t));
    memcpy(v, i32, TABLE * sizeof(int32_t));
    qsort(v, TABLE, sizeof(int32_t), cmp);
    for (uint32_t i = 0; i < TABLE; i += 97)
        h = fnv(h, (uint64_t)(int64_t)v[i]);
    for (uint32_t i = 1; i < TABLE; i++) {
        if (v[i - 1] > v[i]) {
            h = fnv(h, 0xbad);
            break;
        }
    }
    free(v);
    return h;
}

int main(void)
{
    build();
    printf("chase   %016llx\n", (unsigned long long)chase());
    printf("widths  %016llx\n", (unsigned long long)widths());
    printf("hashing %016llx\n", (unsigned long long)hashing());
    printf("sorting %016llx\n", (unsigned long long)sorting());
    return 0;
}
