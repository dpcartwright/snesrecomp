/*
 * interp_watch — interpreter-side WRAM write watchpoints (dev diagnostic).
 *
 * Answers a question the engine could not answer from the AOT side: which guest
 * instruction STORED to this WRAM byte. The interpreter is the only tier whose
 * per-instruction program counter is known, and the all-LLE reference build
 * interprets everything, so a PC captured on the interpreted side names the
 * writer for both models: the guest code is common to them.
 *
 * The hook sits in the interpreter core's single byte-store function
 * (interp816_write in interp816.c), so it covers every store the interpreter
 * executes regardless of addressing mode, plus the core's two block-opcode
 * sites (MVN/MVP, which do not route through the store helper). It cannot see
 * stores issued by recompiled AOT code: those store into the host's g_ram
 * directly and have no per-instruction PC to attribute. That is why this lives
 * on the interpreter side and why the all-LLE reference build is the tool.
 *
 * Default cost with nothing armed: one load of a global + one branch per store.
 * See the comment at interp816_write for the reasoning.
 */
#ifndef INTERP_WATCH_H
#define INTERP_WATCH_H

#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>

/* Full WRAM window: $7E:0000-$7F:FFFF, aliased by the low-bank mirrors, is
 * 0x20000 bytes. Watch addresses are offsets into it, the same 20-bit space
 * the host script verbs (until/dump/poke) and the dump path use. */
#define INTERP_WATCH_RAM_MAX 0x20000u

/* Fixed table: the investigations watch several bytes at once (a flag, a
 * pointer, a counter) and correlate them by frame. */
#define INTERP_WATCH_MAX 8

/* Band watch: one contiguous range of WRAM offsets watched as a set. The
 * 8-slot table cannot cover a masked range (e.g. $15D0-$15FC, 45 bytes). The
 * band is its own single entry (base+size), not a slot — the exact table's
 * cap and its per-scan guarantee are unchanged — and it is NOT part of the
 * armed count. One band maximum. */
void interp_watch_band_set(uint32_t base, uint32_t size);
void interp_watch_band_clear(void);
bool interp_watch_band_armed(void);

/* The band window, 0/0 when disarmed. The store helper reads these. */
extern uint32_t g_interp_watch_band_base;
extern uint32_t g_interp_watch_band_size;

/* Armed count: 0 = disarmed, N = N active slots. Declared here, not in the
 * header's surface list, because the store helper reads it directly to keep
 * its cost to one load; callers should use interp_watch_any_armed(). */
extern unsigned g_interp_watch_count;

/* PC (24-bit) and DB of the executing opcode, published by the interpreter
 * core next to its own per-opcode PC. The frame stamp is a setter, not an
 * extern, so the module exposes no external frame symbol: the host publishes
 * its counter into the stamp (interp_watch_set_frame), which keeps the
 * interpreter-only test harnesses from having to link a frame counter they do
 * not own. All three are zero before the first opcode and while recompiled
 * code runs, so a hit line is only meaningful as part of a store record. */
extern uint32_t g_interp_watch_pc24;
extern uint8_t  g_interp_watch_db;

/* True when an address is a WRAM store and its WRAM offset is returned in
 * *off.  The aliasing rule is the host's own (main memory + the WRAM mirrors):
 *   bank $7E or $7F                 -> full 20-bit offset (adr & 0x1FFFF)
 *   bank <= $3F, or $80..$BF        -> only the low 0x2000 is WRAM
 * Anything else (ROM $40-$7D, SRAM $60-$7F window, save state, the controller
 * ports, or the $2100-$21FF register space) is not a WRAM store and must not
 * even be read by the watch.  `bank == 0` with an offset >= 0x2000 is ROM. */
bool interp_watch_wram_off(uint32_t adr24, uint32_t *off);

/* Whether a store to `adr24` addresses a watched WRAM byte (exact slot),
 * computed WITHOUT touching the memory bus.  This must be the first thing the
 * store helper does while armed, because the read of the old value has side
 * effects on the host bus (WMDATA $2180, the APU port and the PPU latches all
 * move on a read) and so can never be spent speculatively. */
bool interp_watch_matches(uint32_t adr24);

/* Whether a store to `adr24` is inside the armed band window, again WRAM-
 * scoped and without a bus read. The band extends the match condition, not
 * the guard, so this is paired with interp_watch_matches in the helper. */
bool interp_watch_band_hit(uint32_t adr24);

/* True when anything is armed (exact slots). A band alone does not flip
 * this — see the store helper's combined guard. */
bool interp_watch_any_armed(void);

void interp_watch_set_frame(int frame);

/* Arm a watch on WRAM offset `off`. The hit line is emitted per byte, so a
 * 16-bit store over a watched byte contributes one record per watched byte
 * it touches; `width` is informational (always 1 for now) and reaches the
 * log's w= field. Returns false when the offset is outside WRAM or the table
 * is full (an arm is never silently dropped). */
bool interp_watch_arm(uint32_t off, int width);

/* Disarm one offset, or every slot when `off` is INTERP_WATCH_RAM_MAX. */
void interp_watch_disarm(uint32_t off);

/* Test isolation: drop every slot, the band, the hit tally and the log. */
void interp_watch_reset(void);

unsigned interp_watch_slot_count(void);
unsigned interp_watch_hits(void);

/* Open the hit log (creating it if needed); NULL when the path is unusable.
 * Callers other than the record path: tests and the host's launch report. */
FILE *interp_watch_log(void);

/* Hot-path probe. Called once per interpreted byte store with the 24-bit
 * address; the record is written when the address matches a slot or falls
 * inside the band. The old value is only read after a match — the bus read
 * has side effects — so this is a "record now" call, not a probe. */
void interp_watch_record(uint32_t adr24, uint8_t old_val, uint8_t new_val);

/* Redirect the hit log (default: the file named by SNESRECOMP_WATCH_LOG, else
 * "interp-watch.log", opened on the first hit). */
void interp_watch_set_log(const char *path);

/* Host launch-time arming from SNESRECOMP_WATCH / SNESRECOMP_WATCH_MAX /
 * SNESRECOMP_WATCH_BAND. Returns false (and says why) on a malformed value. */
bool interp_watch_arm_from_env(void);

#endif /* INTERP_WATCH_H */
