/*
 * interp_watch — interpreter-side WRAM write watchpoints (dev diagnostic).
 *
 * Answers a question the AOT tier cannot answer on its own: which guest
 * instruction STORED to this WRAM byte. The interpreter is the only tier whose
 * per-instruction program counter is known, and the all-LLE reference build
 * interprets everything, so a PC captured on the interpreted side names the
 * writer for both models — the guest code is common to them.
 *
 * The hook sits in the interpreter core's single byte-store function
 * (interp816_write in interp816.c). Every store the interpreter executes
 * routes through it — STA/STX/STY/STZ in every addressing mode, the RMW
 * write-backs, both halves of a 16-bit store, and the MVN/MVP block stores —
 * so there is exactly one place to cover. The one class of store this
 * watchpoint cannot see is a store by recompiled AOT code, which stores into
 * the host's g_ram directly and has no per-instruction PC to attribute; that
 * is why the all-LLE reference build is the tool, and why the hit line is
 * silent about the AOT side.
 *
 * Hot-path contract, stated here because it is the whole design:
 *
 *   - NOTHING ARMED: the store helper's body is one load of a global plus a
 *     predicted-not-taken branch, so the guard is a single register compare
 *     and branch; no call, no lock, no allocation. Because the helper now
 *     contains a branch to a call, gcc stops inlining it into its 21 call
 *     sites; that is the fixed cost of the hook, and it is measured (three
 *     runs of a short interpreted workload: absent / unarmed / armed), not
 *     argued. The alternative — patching every one of the 21 store sites —
 *     would spread the hook across the one file whose contract is "one byte
 *     store function", so the single-site hook is kept and its cost is
 *     measured and reported.
 *   - ARMED: one load, one branch, and — only on a hit — a scan of at most
 *     INTERP_WATCH_MAX (8) 32-bit slots, a print and a flush. Nothing is
 *     allocated and no lock is taken; the I/O is the point of the device and
 *     is its cost.
 *
 *   - The read of the OLD value is never speculative: it is performed only
 *     after a match has confirmed the store's address is watched WRAM. On the
 *     host bus a read is never free — WMDATA ($2180) and the PPU latches move
 *     on one, and the APU port path takes a lock — so a read spent on a
 *     non-matching store would corrupt the very thing being watched.
 *     interp_watch_matches / interp_watch_band_hit are the pre-read gate for
 *     that reason.
 *
 * The band entry (interp_watch_band_set) extends the same device to a
 * contiguous range: a band, not a slot. It is not part of the armed count, so
 * the exact table's cap and its documented per-scan guarantee are unchanged.
 * Like the exact slots, the band is WRAM-scoped: an MMIO address whose low
 * bits fall inside the window is NOT a match.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "interp_watch.h"

/* Armed count, doubling as the armed flag: 0 = disarmed, N = N active
 * slots. Read directly by the store helper in interp816.c so the guard is a
 * load, not a call. */
unsigned g_interp_watch_count = 0;

/* Band window: 0/0 when disarmed (static-init zero). */
uint32_t g_interp_watch_band_base = 0;
uint32_t g_interp_watch_band_size = 0;

/* PC (24-bit) and DB of the executing opcode, published by the interpreter
 * core next to its own per-opcode PC. The frame stamp is a setter, not an
 * extern, so the module exposes no external frame symbol: the host publishes
 * its counter into the stamp (interp_watch_set_frame), which keeps the
 * interpreter-only test harnesses from having to link a frame counter they do
 * not own. All three are zero before the first opcode and while recompiled
 * code runs, so a hit line is only meaningful as part of a store record. */
uint32_t g_interp_watch_pc24 = 0;
uint8_t  g_interp_watch_db = 0;
static int g_interp_watch_frame = 0;
void interp_watch_set_frame(int frame) { g_interp_watch_frame = frame; }

bool interp_watch_wram_off(uint32_t adr24, uint32_t *off)
{
    const uint32_t bank = (adr24 >> 16) & 0xFFu;
    const uint32_t low  = adr24 & 0xFFFFu;
    if (bank == 0x7Eu || bank == 0x7Fu) {
        if (off) *off = adr24 & 0x1FFFFu;
        return true;
    }
    if ((bank <= 0x3Fu || (bank >= 0x80u && bank <= 0xBFu)) && low < 0x2000u) {
        if (off) *off = adr24 & 0x1FFFu;
        return true;
    }
    return false;
}

typedef struct {
    uint32_t off;    /* WRAM offset watched (0..0x1FFFF) */
    int      width;  /* store width to report, informational */
} InterpWatchSlot;

static InterpWatchSlot s_watch[INTERP_WATCH_MAX];

bool interp_watch_matches(uint32_t adr24)
{
    uint32_t off;
    if (!interp_watch_wram_off(adr24, &off)) return false;
    for (unsigned i = 0; i < g_interp_watch_count; i++)
        if (s_watch[i].off == off) return true;
    return false;
}

/* Band hit test, WRAM-scoped: an MMIO address whose low bits fall inside
 * the window is NOT a match. It is a pre-read gate (like interp_watch_
 * matches), which is why the store helper reads the old value only after it
 * returns true. */
bool interp_watch_band_hit(uint32_t adr24)
{
    if (!g_interp_watch_band_size) return false;
    uint32_t off;
    if (!interp_watch_wram_off(adr24, &off)) return false;
    return off >= g_interp_watch_band_base &&
           off < g_interp_watch_band_base + g_interp_watch_band_size;
}

static unsigned s_hits;
static unsigned s_max_hits = 64;
static bool s_capped_logged;
static char s_log_path[256];
static bool s_log_path_set;
static FILE *s_log;

static void watch_print(uint32_t off, uint8_t old_val, uint8_t new_val,
                         unsigned width) {
    FILE *f = interp_watch_log();
    if (!f) return;
    fprintf(f, "watch f=%d pc=%06X db=%02X w=%u off=%05X %02X->%02X\n",
            g_interp_watch_frame, (unsigned)g_interp_watch_pc24 & 0xFFFFFFu,
            g_interp_watch_db, width, off, old_val, new_val);
    fflush(f);
}

bool interp_watch_any_armed(void) { return g_interp_watch_count != 0; }
unsigned interp_watch_slot_count(void) { return g_interp_watch_count; }
bool interp_watch_band_armed(void) { return g_interp_watch_band_size != 0; }

void interp_watch_band_set(uint32_t base, uint32_t size) {
    /* Atomic: a window that crosses the WRAM cap is rejected and the
     * previously armed window is kept. */
    if (size > INTERP_WATCH_RAM_MAX || base + size > INTERP_WATCH_RAM_MAX) {
        fprintf(stderr, "watch: band $%05X+$%05X is not WRAM\n",
                (unsigned)base, (unsigned)size);
        return;
    }
    g_interp_watch_band_base = base;
    g_interp_watch_band_size = size;
}

void interp_watch_band_clear(void) {
    g_interp_watch_band_base = 0;
    g_interp_watch_band_size = 0;
}

bool interp_watch_arm(uint32_t off, int width) {
    if (off >= INTERP_WATCH_RAM_MAX) return false;
    for (unsigned i = 0; i < g_interp_watch_count; i++)
        if (s_watch[i].off == off) return true;   /* idempotent */
    if (g_interp_watch_count >= INTERP_WATCH_MAX) return false;
    s_watch[g_interp_watch_count].off = off;
    s_watch[g_interp_watch_count].width = width;
    g_interp_watch_count++;
    return true;
}

void interp_watch_disarm(uint32_t off) {
    if (off >= INTERP_WATCH_RAM_MAX) {
        g_interp_watch_count = 0;
        return;
    }
    for (unsigned i = 0; i < g_interp_watch_count; i++) {
        if (s_watch[i].off != off) continue;
        s_watch[i] = s_watch[g_interp_watch_count - 1];
        g_interp_watch_count--;
        return;
    }
}

void interp_watch_reset(void) {
    g_interp_watch_count = 0;
    g_interp_watch_band_base = 0;
    g_interp_watch_band_size = 0;
    s_hits = 0;
    s_capped_logged = false;
    s_max_hits = 64;
    s_log_path_set = false;
    s_log_path[0] = 0;
    if (s_log) { fclose(s_log); s_log = NULL; }
}

void interp_watch_set_log(const char *path) {
    if (!path || !*path) return;
    if (s_log) { fclose(s_log); s_log = NULL; }
    snprintf(s_log_path, sizeof s_log_path, "%s", path);
    s_log_path_set = true;
    s_log = fopen(s_log_path, "w");
    if (s_log) setvbuf(s_log, NULL, _IOFBF, 1u << 16);
}

FILE *interp_watch_log(void) {
    if (s_log) return s_log;
    if (!s_log_path_set) {
        const char *e = getenv("SNESRECOMP_WATCH_LOG");
        const char *d = (e && *e) ? e : "interp-watch.log";
        snprintf(s_log_path, sizeof s_log_path, "%s", d);
        s_log_path_set = true;
    }
    s_log = fopen(s_log_path, "w");
    if (s_log) setvbuf(s_log, NULL, _IOFBF, 1u << 16);
    return s_log;
}

unsigned interp_watch_hits(void) { return s_hits; }

void interp_watch_record(uint32_t adr24, uint8_t old_val, uint8_t new_val) {
    if (s_hits >= s_max_hits) {
        if (!s_capped_logged) {
            s_capped_logged = true;
            FILE *f = interp_watch_log();
            if (f) {
                fprintf(f, "watch: capped at %u hits\n", s_max_hits);
                fflush(f);
            }
        }
        return;
    }
    uint32_t off;
    if (!interp_watch_wram_off(adr24, &off)) return;
    if (interp_watch_band_hit(adr24)) {
        s_hits++;
        watch_print(off, old_val, new_val, 1u);
        return;
    }
    for (unsigned i = 0; i < g_interp_watch_count; i++) {
        if (s_watch[i].off != off) continue;
        s_hits++;
        watch_print(off, old_val, new_val, (unsigned)s_watch[i].width);
        return;
    }
}

bool interp_watch_arm_from_env(void) {
    const char *m = getenv("SNESRECOMP_WATCH_MAX");
    if (m && *m) {
        char *end = NULL;
        long v = strtol(m, &end, 0);
        if (end == m || v < 0) {
            fprintf(stderr, "watch: bad SNESRECOMP_WATCH_MAX '%s'\n", m);
            return false;
        }
        s_max_hits = (unsigned)v;
    }
    const char *b = getenv("SNESRECOMP_WATCH_BAND");
    if (b && *b) {
        uint32_t lo = 0, hi = 0;
        if (sscanf(b, "%x-%x", &lo, &hi) != 2) {
            fprintf(stderr, "watch: bad SNESRECOMP_WATCH_BAND '%s' (want <lo>-<hi>)\n", b);
            return false;
        }
        if (lo >= INTERP_WATCH_RAM_MAX || hi >= INTERP_WATCH_RAM_MAX || hi < lo) {
            fprintf(stderr, "watch: band $%05X-$%05X is not WRAM (must be < %05X, lo<=hi)\n",
                    (unsigned)lo, (unsigned)hi, INTERP_WATCH_RAM_MAX);
            return false;
        }
        interp_watch_band_set(lo, hi - lo + 1u);
    }
    const char *e = getenv("SNESRECOMP_WATCH");
    if (!e || !*e) return true;
    const char *p = e;
    while (*p) {
        while (*p == ' ' || *p == ',' || *p == ';') p++;
        if (!*p) break;
        char *end = NULL;
        long v = strtol(p, &end, 0);
        if (end == p) {
            fprintf(stderr, "watch: bad SNESRECOMP_WATCH entry '%s'\n", p);
            return false;
        }
        if (v < 0 || v >= (long)INTERP_WATCH_RAM_MAX) {
            fprintf(stderr, "watch: $%05lX is not a WRAM offset (must be < %05X)\n",
                    (unsigned long)v, INTERP_WATCH_RAM_MAX);
            return false;
        }
        if (!interp_watch_arm((uint32_t)v, 1)) {
            fprintf(stderr, "watch: table full (%d slots)\n", INTERP_WATCH_MAX);
            return false;
        }
        p = end;
    }
    return true;
}
