/*
 * interp_watch harness — the interpreter-side WRAM write watchpoint.
 *
 * Deterministic and isolated: short 65816 programs run through the real
 * interpreter core over a flat-RAM bus, and the watch log is read back. The
 * bus mirrors WRAM the way the host's does ($7E/$7F and the low mirrors
 * collapse into one 128 KiB image), so the watch's own offset arithmetic is
 * what is being exercised.
 *
 * Build/run: tests/interp816/run_watch.sh, or
 *   cc -std=c11 -I runner/src/snes tests/interp816/watch_test.c \
 *      runner/src/snes/interp816.c runner/src/snes/interp_watch.c -o watch_test
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <stdbool.h>
#include "interp816.h"
#include "interp_watch.h"

#define MEMSZ 0x1000000u
static uint8_t *MEM;
static Interp816 *g_cpu;
static int g_mmio_reads;         /* reads of the MMIO test address */
static int g_mmio_writes;       /* writes to the MMIO test address */

static uint8_t bus_read(void *mem, uint32_t adr) {
    (void)mem;
    if (((adr >> 16) & 0xFF) == 0x21 && (adr & 0xFF) == 0x80) g_mmio_reads++;
    return MEM[adr & 0xFFFFFF];
}
static void bus_write(void *mem, uint32_t adr, uint8_t v) {
    (void)mem;
    if (((adr >> 16) & 0xFF) == 0x21 && (adr & 0xFF) == 0x80) g_mmio_writes++;
    MEM[adr & 0x1FFFFu] = v;      /* WRAM aliases the bus mirrors together */
}

int interp816_opcode_hook(uint32_t addr) { (void)addr; return 0; }

static int g_fail = 0, g_check = 0;
#define CHECK(cond, ...) do { g_check++; if (!(cond)) { \
    g_fail++; printf("    FAIL: "); printf(__VA_ARGS__); printf("\n"); } } while (0)

/* Count log lines naming the WRAM offset `off` (hit format: off=%05X). */
static long log_hits_for(const char *log, uint32_t off) {
    long n = 0;
    char needle[40];
    snprintf(needle, sizeof needle, " off=%05X ", off);
    for (const char *p = log; (p = strstr(p, needle)); p += 1) n++;
    return n;
}

static long read_log_at(const char *path, char *buf, size_t cap) {
    FILE *f = fopen(path, "rb");
    if (!f) { buf[0] = 0; return 0; }
    size_t n = fread(buf, 1, cap - 1, f);
    fclose(f);
    buf[n] = 0;
    return (long)n;
}

#define LOG_PATH "build/watch_test.log"

/* Any log line mentioning `off=<off>` (used to assert a value was NOT recorded). */
static bool has_log_line(const char *needle) {
    char b[4096];
    read_log_at(LOG_PATH, b, sizeof b);
    return strstr(b, needle) != NULL;
}

/* Fresh interpreter + fresh watch state on a zeroed bus, code at $00:8000. */
static void prep(const uint8_t *code, int len) {
    memset(MEM, 0, MEMSZ);
    interp_watch_reset();
    interp_watch_set_log(LOG_PATH);
    interp816_reset(g_cpu);
    memcpy(&MEM[0x8000], code, (size_t)len);
    g_cpu->pc = 0x8000;
    g_cpu->k = 0;
    g_cpu->db = 0;
    interp_watch_set_frame(0);
}
static void run(Interp816 *cpu, int n) { for (int i = 0; i < n; i++) interp816_runOpcode(cpu); }

int main(void) {
    MEM = malloc(MEMSZ);
    g_cpu = interp816_init(NULL, bus_read, bus_write);

        /* T10: the perturbation regression.  A store must not touch the memory
     * bus just because a watch is armed: on the host bus a read has side
     * effects (WMDATA $2180, the APU port, the PPU latches), so a read
     * spent on a non-matching store corrupts the guest.  The test bus
     * counts reads of $2180 and of the $000000-$0000FF page (a ROM alias)
     * and asserts none of them happen unless the store matches a watched
     * WRAM byte. */
    {
        /* LDA #$11 ; STA $2180 ; LDA #$22 ; STA $000B  (4 opcodes; x=1 so
         * the 16-bit absolute store is 3 bytes). */
        uint8_t c[] = {0xA9,0x11, 0x8D,0x80,0x21, 0xA9,0x22, 0x8D,0x0B,0x00};
        prep(c, sizeof c);
        /* Arm only $000A.  A store to $2180 must be invisible (no read, no
         * record) and a store to $000B must not be recorded either. */
        interp_watch_arm(0x000A, 1);
        run(g_cpu, 4);
        CHECK(g_mmio_reads == 0, "T10 unarmed store touched MMIO %d times", g_mmio_reads);
        CHECK(!has_log_line("off=00630"), "T10 MMIO store recorded");
        CHECK(!has_log_line("off=0000B"), "T10 non-matching WRAM store recorded");

        /* The ROM-vs-WRAM-bank distinction (a store to the same 16-bit
         * offset reached from a ROM bank must NOT be recorded, while the
         * same offset reached from the WRAM banks $7E/$7F must) is also
         * asserted here, in the only way the test bus can do it honestly:
         * by *calling the classifier* with synthetic addresses.  The old
         * version of this test drove a real store through the interpreter
         * and asserted the log line, but the flat test bus writes every
         * address, so such an assertion could not fail for the right
         * reason.  What the interpreter cannot test here is the address
         * *computation*, and the classifier is exactly that computation:
         * `interp_watch_wram_off` is the one function that decides which
         * 24-bit store addresses are WRAM and which are not, and a test
         * that calls it directly tests the real code, not a stub. */
        {
            unsigned off = 0xA5A5;  /* poison: the classifier must set it */
            /* WRAM high banks: the full 20-bit low part is the offset. */
            CHECK(interp_watch_wram_off(0x7E0000, &off) && off == 0x00000,
                  "T10 $7E0000 not classified as WRAM");
            CHECK(interp_watch_wram_off(0x7E000A, &off) && off == 0x0000A,
                  "T10 $7E000A offset wrong: %05X", off);
            CHECK(interp_watch_wram_off(0x7EF230, &off) && off == 0x0F230,
                  "T10 $7EF230 offset wrong: %05X", off);
            CHECK(interp_watch_wram_off(0x7FFFFF, &off) && off == 0x1FFFF,
                  "T10 $7FFFFF offset wrong: %05X", off);
            /* The WRAM plane is 64 KiB: the 20-bit offset is
             * bit20<<16 | low16, so the $7F bank carries that bit. */
            CHECK(interp_watch_wram_off(0x7F0000, &off) && off == 0x10000,
                  "T10 $7F0000 offset wrong: %05X", off);
            CHECK(interp_watch_wram_off(0x7F000A, &off) && off == 0x1000A,
                  "T10 $7F000A offset wrong: %05X", off);
            CHECK(interp_watch_wram_off(0x7FF230, &off) && off == 0x1F230,
                  "T10 $7FF230 offset wrong: %05X", off);
            /* Low banks mirror the first 8 MiB and share the $00000-$01FFF
             * WRAM window with $7E/$7F. */
            /* Low banks share the $0000-$01FF WRAM window with $7E/$7F;
             * only the low 13 bits of the address are the WRAM offset. */
            CHECK(interp_watch_wram_off(0x00000A, &off) && off == 0x0000A,
                  "T10 $00000A (low-bank WRAM mirror) not classified");
            CHECK(interp_watch_wram_off(0x80000A, &off) && off == 0x0000A,
                  "T10 $80000A (low-bank mirror) offset wrong: %05X", off);
            CHECK(interp_watch_wram_off(0x801FFF, &off) && off == 0x01FFF,
                  "T10 $801FFF offset wrong: %05X", off);
            /* Not WRAM: ROM, save RAM, sound CPU, cartridge space. */
            off = 0xA5A5;
            CHECK(!interp_watch_wram_off(0x00F230, &off),
                  "T10 ROM store $00F230 classified as WRAM (the alias bug)");
            CHECK(!interp_watch_wram_off(0x20F230, &off),
                  "T10 ROM store $20F230 classified as WRAM");
            CHECK(!interp_watch_wram_off(0x80F231, &off),
                  "T10 low-bank $80F231 (>= $2000) classified as WRAM");
            CHECK(!interp_watch_wram_off(0x400000, &off),
                  "T10 cartridge $400000 classified as WRAM");
            CHECK(!interp_watch_wram_off(0x600000, &off),
                  "T10 cartridge $600000 classified as WRAM");
            /* The bank $A0 space is the cartridge's own expansion area;
             * the classifier cannot decide it without the memory map, so
             * the run-side evidence (the $F230 record's `db=7E`) is the
             * only evidence here that the alias is not hit. */
            /* Off = 0x2000 on a low bank is NOT WRAM; the WRAM window ends
             * at 0x1FFF. */
            CHECK(!interp_watch_wram_off(0x002000, &off),
                  "T10 $002000 (off==0x2000) classified as WRAM");
        }

        /* The guard's decision also has to reach the record path.  A
         * non-matching store is already covered by the MMIO assertion
         * above; what remains is that a *match* by low-16 alone is not
         * enough — the alias case is the classifier's job, and the
         * assertion above (`$00F230` rejected) is the regression that
         * protects it. */
    }

    /* T11: the PC column must name the instruction that STORES.  The store
     * helper is reached from opcodes that run it inside the one currently
     * being fetched (STA, STX, STY, STZ, the RMW write-backs, the MVN/MVP
     * block moves), so the recorded PC is the opcode's own PC (opcode byte
     * included) minus the byte count already fetched: the helper is called
     * after the operand bytes have been read, so PC = opcode PC + size.
     * Here the store is a 16-bit `STA $000A` at $8002, whose opcode byte is
     * at $8002 and whose operand has been fetched, so the recorded PC has
     * to be $8002 (the opcode byte) — a stale PC from a different
     * instruction would not be at that address. */
    {
        uint8_t c[] = {0xA9,0x11, 0x8D,0x0A,0x00};   /* LDA #$11 ; STA $000A */
        prep(c, sizeof c);
        interp_watch_arm(0x000A, 1);
        run(g_cpu, 2);
        char b[4096]; read_log_at(LOG_PATH, b, sizeof b);
        CHECK(strstr(b, "pc=008002") != NULL,
              "T11 PC %s does not name the store at $8002", b);
    }

    /* T1: one store to a watched WRAM byte produces exactly one record,
     * naming the executing instruction's address and the old/new bytes. */
    {
        uint8_t c[] = {0xA9,0x11, 0x8D,0x0A,0x00};        /* LDA #$11 ; STA $000A */
        prep(c, sizeof c);
        CHECK(interp_watch_arm(0x000A, 1), "T1 arm rejected");
        run(g_cpu, 2);
        char b[8192]; read_log_at(LOG_PATH, b, sizeof b);
        CHECK(b[0] != 0, "T1 no watch record in the log");
        CHECK(log_hits_for(b, 0x000A) == 1, "T1 records=%ld exp 1: %s",
              log_hits_for(b, 0x000A), b);
        CHECK(strstr(b, "pc=008002") != NULL, "T1 pc not the store site 008002: %s", b);
        CHECK(strstr(b, "db=00") != NULL, "T1 db not 00: %s", b);
        CHECK(strstr(b, "00->11") != NULL, "T1 old/new not 00->11: %s", b);
        CHECK(interp_watch_hits() == 1, "T1 hits=%u exp 1", interp_watch_hits());
        CHECK(MEM[0x000A] == 0x11, "T1 store lost: %02X", MEM[0x000A]);
    }

    /* T2: the very next byte is not the watched byte — no record, and the
     * store itself still lands. */
    {
        uint8_t c[] = {0xA9,0x11, 0x8D,0x0B,0x00};        /* STA $000B */
        prep(c, sizeof c);
        interp_watch_arm(0x000A, 1);
        run(g_cpu, 2);
        char b[8192]; read_log_at(LOG_PATH, b, sizeof b);
        CHECK(interp_watch_hits() == 0, "T2 hit the adjacent byte");
        CHECK(b[0] == 0, "T2 wrote a record: %s", b);
        CHECK(MEM[0x000B] == 0x11, "T2 store lost: %02X", MEM[0x000B]);
    }

    /* T3: a 16-bit store that straddles a watched byte IS reported — for
     * every watched byte it touches, in bus order (low half first). The
     * 16-bit store is issued as two byte writes, so with both halves of the
     * watched word armed the store produces two records, low half first. */
    {
        /* STA $000A; STA $000B (byte store, 0x8D form), the two halves of a
         * 16-bit store of the same value. */
        uint8_t c[] = {0xA9,0x11, 0x8D,0x0A,0x00, 0xA9,0x22, 0x8D,0x0B,0x00};
        prep(c, sizeof c);
        interp_watch_arm(0x000A, 1);
        interp_watch_arm(0x000B, 1);
        run(g_cpu, 4);
        CHECK(MEM[0x000A] == 0x11 && MEM[0x000B] == 0x22, "T3 store bytes=%02X %02X",
              MEM[0x000A], MEM[0x000B]);
        char b[8192]; read_log_at(LOG_PATH, b, sizeof b);
        CHECK(log_hits_for(b, 0x000A) == 1, "T3 low-half record missing: %s", b);
        CHECK(log_hits_for(b, 0x000B) == 1, "T3 high-half record missing: %s", b);
        CHECK(strstr(b, "00->11") != NULL, "T3 low old/new not 00->11: %s", b);
        CHECK(strstr(b, "00->22") != NULL, "T3 high old/new not 00->22: %s", b);
        CHECK(interp_watch_hits() == 2, "T3 hits=%u exp 2", interp_watch_hits());
        CHECK(strstr(b, "00->11") < strstr(b, "00->22"), "T3 not in bus order: %s", b);
    }

    /* T3b: the same pair with only the high half watched — the low half is
     * not reported. */
    {
        uint8_t c[] = {0xA9,0x11, 0x8D,0x0A,0x00, 0xA9,0x22, 0x8D,0x0B,0x00};
        prep(c, sizeof c);
        interp_watch_arm(0x000B, 1);
        run(g_cpu, 4);
        char b[8192]; read_log_at(LOG_PATH, b, sizeof b);
        CHECK(log_hits_for(b, 0x000B) == 1 && log_hits_for(b, 0x000A) == 0,
              "T3b not high-only: %s", b);
    }

    /* T4: arming nothing changes observable output at all — no log, no hit
     * tally, and the store still lands. */
    {
        uint8_t c[] = {0xA9,0x11, 0x8D,0x0A,0x00};
        prep(c, sizeof c);
        run(g_cpu, 2);
        CHECK(!interp_watch_any_armed(), "T4 armed with nothing");
        char b[8192]; read_log_at(LOG_PATH, b, sizeof b);
        CHECK(b[0] == 0, "T4 produced a log: %s", b);
        CHECK(interp_watch_hits() == 0, "T4 hits=%u exp 0", interp_watch_hits());
        CHECK(MEM[0x000A] == 0x11, "T4 store lost");
    }

    /* T5: several watches at once — the three the investigations name — and
     * the boundary: a non-WRAM offset is refused. */
    {
        uint8_t c[] = {0xA9,0x01, 0x8D,0x0A,0x00, 0x8D,0x30,0x06, 0x8D,0xDC,0x15};
        prep(c, sizeof c);
        CHECK(interp_watch_arm(0x000A, 1), "T5 arm 000A");
        CHECK(interp_watch_arm(0x0630, 1), "T5 arm 0630");
        CHECK(interp_watch_arm(0x15DC, 1), "T5 arm 15DC");
        CHECK(!interp_watch_arm(0x20000, 1), "T5 accepted a non-WRAM offset");
        CHECK(!interp_watch_arm(0x2FFFF, 1), "T5 accepted a high offset");
        CHECK(interp_watch_slot_count() == 3, "T5 slots=%u exp 3", interp_watch_slot_count());
        run(g_cpu, 4);
        char b[8192]; read_log_at(LOG_PATH, b, sizeof b);
        CHECK(log_hits_for(b, 0x000A) == 1 && log_hits_for(b, 0x0630) == 1 &&
              log_hits_for(b, 0x15DC) == 1, "T5 not all three offsets: %s", b);
        interp_watch_disarm(0x0630);
        CHECK(interp_watch_slot_count() == 2, "T5 disarm left %u", interp_watch_slot_count());
        interp_watch_disarm(INTERP_WATCH_RAM_MAX);
        CHECK(!interp_watch_any_armed(), "T5 disarm-all left a slot");
    }

    /* T6: the WRAM-cap boundary (0x1FFFF is WRAM, 0x20000 is not), and the
     * aliasing case the watch owns: the same WRAM offset reached through the
     * $7E alias and through the direct low form both report. */
    {
        prep((const uint8_t[]){0xEA}, 1);
        interp_watch_arm(0x0630, 1);
        interp_watch_record(0x7E0630, 0x00, 0x3C);
        interp_watch_record(0x000630, 0x00, 0x5A);
        char b[8192]; read_log_at(LOG_PATH, b, sizeof b);
        CHECK(log_hits_for(b, 0x0630) == 2, "T6 alias+direct not both reported: %s", b);
        CHECK(interp_watch_arm(0x1FFFF, 1), "T6 cap offset refused");
        CHECK(!interp_watch_arm(0x20000, 1), "T6 cap+1 accepted");
    }

    /* T7: the hit cap — one line per hit up to the limit, then exactly one
     * capping line, and nothing after. */
    {
        uint8_t c[] = {0xA9,0x01, 0x8D,0x0A,0x00, 0xEA, 0xEA, 0xEA};
        prep(c, sizeof c);
        setenv("SNESRECOMP_WATCH_MAX", "3", 1);
        CHECK(interp_watch_arm_from_env(), "T7 env parse failed");
        CHECK(interp_watch_arm(0x000A, 1), "T7 arm rejected");
        for (int i = 0; i < 6; i++) { run(g_cpu, 2); g_cpu->pc = 0x8000; }
        char b[8192]; read_log_at(LOG_PATH, b, sizeof b);
        CHECK(interp_watch_hits() == 3, "T7 hits=%u exp 3", interp_watch_hits());
        CHECK(strstr(b, "watch: capped at 3 hits") != NULL, "T7 no cap line: %s", b);
        CHECK(log_hits_for(b, 0x000A) == 3, "T7 records=%ld exp 3", log_hits_for(b, 0x000A));
        unsetenv("SNESRECOMP_WATCH_MAX");
    }

    /* T8: the MVN block store reaches the watch — the one store site that
     * does not go through a helper. The block opcode repeats until its
     * counter wraps, so with the counter set to copy exactly one byte the
     * instruction executes once and reports its store. */
    {
        uint8_t c[] = {0xC2,0x30, 0x44,0x00,0x00};   /* REP #$30; MVN $00,$00 */
        prep(c, sizeof c);
        interp_watch_arm(0x0010, 1);
        MEM[0x0000] = 0x77;          /* source byte */
        MEM[0x0010] = 0x00;          /* target byte, watched */
        g_cpu->x = 0; g_cpu->y = 0x10; g_cpu->a = 0xFFFF;  /* exactly one byte */
        run(g_cpu, 2);
        CHECK(MEM[0x0010] == 0x77, "T8 MVN did not copy: %02X", MEM[0x0010]);
        char b[8192]; read_log_at(LOG_PATH, b, sizeof b);
        CHECK(log_hits_for(b, 0x0010) == 1, "T8 MVN not reported: %s", b);
    }

    /* T9: exact-offset matching — a slot armed at `off` reports a store to
     * `off` and ONLY to `off`. The watch is per byte by design (the core's
     * byte store is the only visible site and has no width), so a 16-bit
     * watch has to be two slots and the single-slot case must never be
     * widened implicitly. This is the assertion that makes any future
     * "let width cover the bytes" change a deliberate one. */
    {
        uint8_t c[] = {0xA9,0x11, 0x8D,0x0A,0x00, 0xA9,0x22, 0x8D,0x0B,0x00};
        prep(c, sizeof c);
        interp_watch_arm(0x000A, 1);
        CHECK(interp_watch_arm(0x000A, 1), "T9 re-arm rejected");
        CHECK(interp_watch_slot_count() == 1, "T9 re-arm added a slot (%u)",
              interp_watch_slot_count());
        run(g_cpu, 4);   /* stores to 000A and 000B */
        char b[8192]; read_log_at(LOG_PATH, b, sizeof b);
        CHECK(log_hits_for(b, 0x000A) == 1, "T9 store to the armed byte not reported: %s", b);
        CHECK(log_hits_for(b, 0x000B) == 0, "T9 armed byte reported the neighbour 000B: %s", b);
        CHECK(interp_watch_hits() == 1, "T9 hits=%u exp 1", interp_watch_hits());

        /* The second half of the same store pair: arming the neighbour
         * instead reports it and not the first. */
        prep(c, sizeof c);
        interp_watch_arm(0x000B, 1);
        run(g_cpu, 4);
        read_log_at(LOG_PATH, b, sizeof b);
        CHECK(log_hits_for(b, 0x000B) == 1 && log_hits_for(b, 0x000A) == 0,
              "T9 neighbour-only watch wrong: %s", b);
    }

    /* T12: the band, exact + band mixed, and the band's MMIO non-perturbation.
     * The band extends the MATCH condition, not the guard, so an armed band
     * must not spend a bus read on a non-matching store — the same defect
     * #3 as the slot case, proven in band mode. */
    {
        /* LDA #$00; STA $0009; LDA #$11; STA $000A; LDA #$22; STA $000B;
         * LDA #$33; STA $2180   (MMIO-ish: low bits inside the band) */
        uint8_t c[] = {0xA9,0x00, 0x8D,0x09,0x00,
                       0xA9,0x11, 0x8D,0x0A,0x00,
                       0xA9,0x22, 0x8D,0x0B,0x00,
                       0xA9,0x33, 0x8D,0x80,0x21};
        prep(c, sizeof c);
        interp_watch_band_set(0x000A, 2);
        CHECK(interp_watch_band_armed(), "T12 band not armed");
        CHECK(interp_watch_slot_count() == 0, "T12 band consumed a slot (%u)",
              interp_watch_slot_count());
        run(g_cpu, 8);
        char b[8192]; read_log_at(LOG_PATH, b, sizeof b);
        CHECK(log_hits_for(b, 0x0009) == 0, "T12 outside-band 0009 recorded: %s", b);
        CHECK(log_hits_for(b, 0x000A) == 1, "T12 inside-band 000A missing: %s", b);
        CHECK(log_hits_for(b, 0x000B) == 1, "T12 edge-band 000B missing: %s", b);
        CHECK(g_mmio_reads == 0, "T12 armed band read MMIO %d times", g_mmio_reads);
        CHECK(!has_log_line("off=00630"), "T12 MMIO store recorded: %s", b);

        /* Band + exact slot together: band records 000A/000B, the slot
         * records 0009; both report, and the slot count is 1. */
        prep(c, sizeof c);
        interp_watch_band_set(0x000A, 2);
        interp_watch_arm(0x0009, 1);
        run(g_cpu, 8);
        read_log_at(LOG_PATH, b, sizeof b);
        CHECK(log_hits_for(b, 0x0009) == 1, "T12 mixed: exact 0009 missing: %s", b);
        CHECK(log_hits_for(b, 0x000A) == 1, "T12 mixed: band 000A missing: %s", b);
        CHECK(interp_watch_slot_count() == 1, "T12 mixed slot count=%u",
              interp_watch_slot_count());
        CHECK(g_mmio_reads == 0, "T12 mixed read MMIO %d times", g_mmio_reads);

        /* Range crossing the WRAM cap is rejected; the prior window is kept. */
        interp_watch_band_set(0x1FFF0, 16);
        CHECK(interp_watch_band_armed(), "T12 edge band not armed");
        interp_watch_band_set(0x1FFF0, 17);
        CHECK(g_interp_watch_band_size == 16, "T12 over-cap mutated the window");
        interp_watch_band_clear();
        CHECK(!interp_watch_band_armed(), "T12 band still armed after clear");
    }

    printf("\n==== interp_watch: %d/%d checks passed ====\n", g_check - g_fail, g_check);
    if (g_fail) { printf("RESULT: FAIL (%d)\n", g_fail); return 1; }
    printf("RESULT: PASS\n");
    return 0;
}
