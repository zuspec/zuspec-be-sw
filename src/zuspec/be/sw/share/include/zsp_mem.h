/**
 * @file zsp_mem.h
 * @brief A memory that knows who is using which bytes.
 *
 * Copy channels, detailed memories and the software side share one object; each names itself with a number `who`. Header only, needs
 * no other file of the runtime. The rules, for byte ranges [base, base + size):
 *
 *   claim(who, base, size, mode)   ZSP_MEM_SHARE: I read these bytes; ZSP_MEM_EXCLUSIVE: nobody else may touch them. Two claims of
 *                                  different parties that overlap are a conflict unless both are SHARE. The claims of one party are its
 *                                  jobs in order: there only a SHARE claim over an earlier EXCLUSIVE one is a conflict (a job that reads
 *                                  what the job before it has yet to write). Claim the destination first, then the source.
 *   release(who, base, size)       gives back a claim, named by the same base and size.
 *   copy(who, dst, src, size)      moves the bytes. `who` must have claimed all of src, and all of dst EXCLUSIVE.
 *   read, write                    one bus word of 1 to 8 bytes. No claim is needed, but a read must not hit an EXCLUSIVE claim of another
 *                                  party, nor a write any claim of another or a SHARE claim of its own. Only bytes with a strobe count.
 *
 * A conflict is reported, one line for each claim that is hit, and ends the program with status 1. With `stop` 0 it goes on: the call has its
 * effect, and `n_reports`, `r_what`, `r_with`, `r_at` tell what the last call found.
 *
 * All calls act at once: there is no time in here.
 */
#ifndef INCLUDED_ZSP_MEM_H
#define INCLUDED_ZSP_MEM_H

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "zsp_mem.h: a bus word is copied as it is, for little-endian machines only"
#endif

#ifndef ZSP_MEM_PARTIES
#define ZSP_MEM_PARTIES 32          /* at most 64: r_with has a bit for each */
#endif
#ifndef ZSP_MEM_CLAIMS
#define ZSP_MEM_CLAIMS 64           /* held at once, by all parties together */
#endif
#define ZSP_MEM_NAME 80

typedef enum { ZSP_MEM_SHARE, ZSP_MEM_EXCLUSIVE } zsp_mem_mode_t;
typedef enum {
    ZSP_MEM_OK, ZSP_MEM_CLAIM, ZSP_MEM_READ, ZSP_MEM_WRITE, ZSP_MEM_UNCLAIMED, ZSP_MEM_NOT_HELD, ZSP_MEM_OUTSIDE
} zsp_mem_what_t;

typedef struct {
    uint64_t base, stop;            /* stop: first address after it */
    int32_t  who;
    uint8_t  used, mode;
} zsp_mem_claim_t;

typedef struct {
    uint8_t        *bytes;          /* the caller's, size of them */
    uint64_t        size;
    uint32_t        n_held;
    uint32_t        top;            /* no claim at this index or above */
    zsp_mem_claim_t held[ZSP_MEM_CLAIMS];
    char            names[ZSP_MEM_PARTIES][ZSP_MEM_NAME];
    int             n_entered;
    int             stop;
    void          (*on_report)(void *arg, const char *text);    /* NULL: a line on stderr */
    void           *arg;
    uint32_t        n_reports;      /* all calls so far */
    zsp_mem_what_t  r_what;         /* the last call */
    uint64_t        r_with;         /* the other parties */
    uint32_t        r_at;           /* lowest byte in question */
} zsp_mem_t;

#define ZSP_MEM_COLD static __attribute__((noinline, cold, unused))

static inline void zsp_mem_init(zsp_mem_t *m, uint8_t *bytes, uint64_t size) {
    memset(m, 0, sizeof(*m));
    m->bytes = bytes;
    m->size = size;
    m->stop = 1;
}

ZSP_MEM_COLD void zsp_mem_fatal(const char *why, int n) {
    fflush(stdout);
    fprintf(stderr, "zsp_mem: %s %d\n", why, n);
    exit(1);
}

ZSP_MEM_COLD void zsp_mem_set_name(zsp_mem_t *m, int who, const char *text) {
    if (who < 0 || who >= ZSP_MEM_PARTIES) zsp_mem_fatal("no such party:", who);
    snprintf(m->names[who], ZSP_MEM_NAME, "%s", text);
}

/* A number for a party that has none of its own, from the highest one down. */
ZSP_MEM_COLD int zsp_mem_enter(zsp_mem_t *m, const char *text) {
    if (m->n_entered == ZSP_MEM_PARTIES) zsp_mem_fatal("more parties than", ZSP_MEM_PARTIES);
    m->n_entered++;
    zsp_mem_set_name(m, ZSP_MEM_PARTIES - m->n_entered, text);
    return ZSP_MEM_PARTIES - m->n_entered;
}

ZSP_MEM_COLD const char *zsp_mem_name(const zsp_mem_t *m, int who, char buf[ZSP_MEM_NAME]) {
    if (who < 0 || who >= ZSP_MEM_PARTIES) snprintf(buf, ZSP_MEM_NAME, "unknown party %d", who);
    else if (!m->names[who][0]) snprintf(buf, ZSP_MEM_NAME, "party %d", who);
    else return m->names[who];
    return buf;
}

/* "<who><does><base>..<last><rest>" */
ZSP_MEM_COLD void zsp_mem_report(zsp_mem_t *m, zsp_mem_what_t what, uint64_t at, int who, const char *does, uint64_t base, uint64_t stop,
                                 const char *rest) {
    char buf[ZSP_MEM_NAME], text[4 * ZSP_MEM_NAME];
    if (m->r_what == ZSP_MEM_OK || at < m->r_at) m->r_at = (uint32_t)at;
    m->r_what = what;
    m->n_reports++;
    snprintf(text, sizeof(text), "CONFLICT: %s%s%08x..%08x%s", zsp_mem_name(m, who, buf), does, (uint32_t)base, (uint32_t)(stop - 1), rest);
    if (m->on_report) m->on_report(m->arg, text);
    else {
        fflush(stdout);
        fprintf(stderr, "%s\n", text);
    }
}

/* After the last line about one call. */
ZSP_MEM_COLD void zsp_mem_stop(const zsp_mem_t *m) {
    if (!m->stop) return;
    fflush(stdout);
    fprintf(stderr, "zsp_mem: the memory is used in a way that hardware would not survive\n");
    exit(1);
}

static inline void zsp_mem_start(zsp_mem_t *m) {
    m->r_what = ZSP_MEM_OK;
    m->r_with = 0;
    m->r_at = 0;
}

ZSP_MEM_COLD void zsp_mem_outside(zsp_mem_t *m, int who, uint32_t base, uint64_t size) {
    zsp_mem_report(m, ZSP_MEM_OUTSIDE, base, who, " uses ", base, base + size, ", which is not all in the memory");
    zsp_mem_stop(m);
}

static inline int zsp_mem_inside(zsp_mem_t *m, int who, uint32_t base, uint64_t size) {
    if (__builtin_expect(size <= m->size && base <= m->size - size, 1)) return 1;
    zsp_mem_outside(m, who, base, size);
    return 0;
}

ZSP_MEM_COLD void zsp_mem_hit(zsp_mem_t *m, zsp_mem_what_t what, int who, uint64_t base, uint64_t stop, zsp_mem_mode_t mode,
                              const zsp_mem_claim_t *h) {
    static const char *const modes[] = {" shared", " exclusive"};
    char buf[ZSP_MEM_NAME], rest[2 * ZSP_MEM_NAME];
    m->r_with |= (uint64_t)1 << h->who;
    snprintf(rest, sizeof(rest), "%s, but %s holds %08x..%08x%s", what == ZSP_MEM_CLAIM ? modes[mode] : "", zsp_mem_name(m, h->who, buf),
             (uint32_t)h->base, (uint32_t)(h->stop - 1), modes[h->mode]);
    zsp_mem_report(m, what, base > h->base ? base : h->base, who,
                   what == ZSP_MEM_CLAIM ? " claims " : what == ZSP_MEM_READ ? " reads " : " writes ", base, stop, rest);
}

/* Report every claim that `who` hits by doing `what` with these bytes. */
static inline void zsp_mem_check(zsp_mem_t *m, zsp_mem_what_t what, int who, uint32_t base, uint64_t size, zsp_mem_mode_t mode) {
    const uint64_t stop = base + size;
    if (m->n_held == 0 || size == 0) return;
    for (uint32_t i = 0; i < m->top; i++) {
        const zsp_mem_claim_t *h = &m->held[i];
        if (h->used && base < h->stop && h->base < stop
            && (mode == ZSP_MEM_EXCLUSIVE || h->mode == ZSP_MEM_EXCLUSIVE)
            && (h->who != who || (what == ZSP_MEM_CLAIM && mode == ZSP_MEM_SHARE) || (what == ZSP_MEM_WRITE && h->mode == ZSP_MEM_SHARE)))
            zsp_mem_hit(m, what, who, base, stop, mode, h);
    }
    if (m->r_what != ZSP_MEM_OK) zsp_mem_stop(m);
}

static inline void zsp_mem_claim(zsp_mem_t *m, int who, uint32_t base, uint64_t size, zsp_mem_mode_t mode) {
    uint32_t i = 0;
    zsp_mem_start(m);
    if (who < 0 || who >= ZSP_MEM_PARTIES) zsp_mem_fatal("claim by party", who);
    if (size == 0 || !zsp_mem_inside(m, who, base, size)) return;
    zsp_mem_check(m, ZSP_MEM_CLAIM, who, base, size, mode);
    while (i < m->top && m->held[i].used) i++;
    if (i == ZSP_MEM_CLAIMS) zsp_mem_fatal("more claims at once than", ZSP_MEM_CLAIMS);
    m->held[i] = (zsp_mem_claim_t){.base = base, .stop = base + size, .who = who, .used = 1, .mode = mode};
    if (i == m->top) m->top = i + 1;
    m->n_held++;
}

static inline void zsp_mem_release(zsp_mem_t *m, int who, uint32_t base, uint64_t size) {
    zsp_mem_start(m);
    if (size == 0) return;
    for (uint32_t i = 0; i < m->top; i++) {
        zsp_mem_claim_t *h = &m->held[i];
        if (h->used && h->who == who && h->base == base && h->stop == base + size) {
            h->used = 0;
            m->n_held--;
            while (m->top && !m->held[m->top - 1].used) m->top--;
            return;
        }
    }
    zsp_mem_report(m, ZSP_MEM_NOT_HELD, base, who, " releases ", base, base + size, ", which it has not claimed");
    zsp_mem_stop(m);
}

/* Every byte must be in a claim of `who`, one or several. */
static inline void zsp_mem_covered(zsp_mem_t *m, int who, uint32_t base, uint64_t size, zsp_mem_mode_t mode) {
    uint64_t at = base;
    const uint64_t stop = base + size;
    while (at < stop) {
        uint32_t i = 0;
        for (; i < m->top; i++) {
            const zsp_mem_claim_t *h = &m->held[i];
            if (h->used && h->who == who && (mode == ZSP_MEM_SHARE || h->mode == ZSP_MEM_EXCLUSIVE) && h->base <= at && at < h->stop) break;
        }
        if (i == m->top) {
            char rest[ZSP_MEM_NAME];
            snprintf(rest, sizeof(rest), ", but has not claimed byte %08x%s", (uint32_t)at, mode == ZSP_MEM_SHARE ? "" : " exclusive");
            zsp_mem_report(m, ZSP_MEM_UNCLAIMED, at, who, mode == ZSP_MEM_SHARE ? " copies from " : " copies to ", base, stop, rest);
            zsp_mem_stop(m);
            return;
        }
        at = m->held[i].stop;
    }
}

static inline void zsp_mem_copy(zsp_mem_t *m, int who, uint32_t dst, uint32_t src, uint64_t size) {
    zsp_mem_start(m);
    const int ok_s = zsp_mem_inside(m, who, src, size), ok_d = zsp_mem_inside(m, who, dst, size);
    if (!ok_s || !ok_d) return;
    zsp_mem_covered(m, who, src, size, ZSP_MEM_SHARE);
    zsp_mem_covered(m, who, dst, size, ZSP_MEM_EXCLUSIVE);
    if (src + size <= dst || dst + size <= src) memcpy(m->bytes + dst, m->bytes + src, size);
    else                                                        /* from the lowest byte up, as in the hardware description */
        for (uint64_t i = 0; i < size; i++) m->bytes[dst + i] = m->bytes[src + i];
}

/* The word of `n` bytes (1 to 8) at `addr`; 0 if it is outside. */
static inline uint64_t zsp_mem_read(zsp_mem_t *m, int who, uint32_t addr, unsigned n) {
    uint64_t v = 0;
    zsp_mem_start(m);
    if (!zsp_mem_inside(m, who, addr, n)) return 0;
    zsp_mem_check(m, ZSP_MEM_READ, who, addr, n, ZSP_MEM_SHARE);
    memcpy(&v, m->bytes + addr, n);
    return v;
}

/* Stores the bytes i of the word for which bit i of `strb` is set. */
static inline void zsp_mem_write(zsp_mem_t *m, int who, uint32_t addr, uint64_t data, uint64_t strb, unsigned n) {
    const uint64_t all = ((uint64_t)1 << n) - 1;
    zsp_mem_start(m);
    if (!zsp_mem_inside(m, who, addr, n)) return;
    if ((strb & all) == all) {
        memcpy(m->bytes + addr, &data, n);
        zsp_mem_check(m, ZSP_MEM_WRITE, who, addr, n, ZSP_MEM_EXCLUSIVE);
        return;
    }
    for (unsigned i = 0, first = 0; i < n; i++) {               /* each stretch of stored bytes */
        if (!(strb >> i & 1)) first = i + 1;
        else {
            m->bytes[addr + i] = (uint8_t)(data >> 8 * i);
            if (i == n - 1 || !(strb >> (i + 1) & 1)) zsp_mem_check(m, ZSP_MEM_WRITE, who, addr + first, i + 1 - first, ZSP_MEM_EXCLUSIVE);
        }
    }
}

#endif /* INCLUDED_ZSP_MEM_H */
