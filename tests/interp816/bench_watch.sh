#!/usr/bin/env bash
# Cost of the interpreter write-watch, measured with its own floor stated.
#
# Three ways of running the same 2-opcode store loop through the interpreted
# core, N rounds each:
#   absent  - the pristine core (HEAD, no hook compiled in)
#   unarmed - the hook is compiled in, nothing armed (the guard is live)
#   armed   - the hook is compiled in and a WRAM byte is watched
#
# `absent` is built from a detached worktree of HEAD, not from copies, so the
# baseline is the committed tree and nothing is written into the tracked tree.
# That worktree is created here and removed by the trap on exit.
#
# What the numbers mean: run-to-run spread on this box is 6-12% for a
# fixed-work loop, so the honest reading of a difference smaller than that is
# "at or below the measurement floor", not "free". Pin with taskset on an idle
# box to say more than that.
set -u
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
BUILD="$ROOT/build"
WORK="$(mktemp -d)"
CONTROLLER="$WORK/head-ctrl"
mkdir -p "$BUILD"
cleanup() {
  rm -rf "$WORK"
  rm -f "$BUILD"/bench_absent "$BUILD"/bench_unarmed "$BUILD"/bench_armed
  # The detached HEAD worktree lives under $WORK; remove it while $WORK is
  # still there so Git drops its metadata instead of leaving a prunable stub.
  git -C "$ROOT" worktree remove --force "$CONTROLLER" 2>/dev/null || true
}
trap cleanup EXIT

ROUNDS="${ROUNDS:-3}"
CFLAGS="-std=c11 -D_POSIX_C_SOURCE=200809L -O2 -w"
PREFER=""
[ -n "${PIN_CORE:-}" ] && PREFER="taskset -c $PIN_CORE"

# The pristine baseline: a detached worktree at HEAD, which keeps the working
# tree's edits untouched.
git -C "$ROOT" worktree add --detach "$CONTROLLER" HEAD >/dev/null 2>&1 || {
  echo "absent: could not create the HEAD worktree" >&2; exit 1; }

# The loop body is shared by all three builds; only the core and the watch
# module differ.
cat > "$WORK/bench.c" <<'EOF'
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <time.h>
#include <string.h>
#include "interp816.h"
#ifdef ABSENT_WATCH
/* The pristine core has no watch module; its store helper is the plain one,
 * so the benchmark's armed-variant code paths are not compiled in. */
static void bench_watch_noop(void) {}
#define WATCH_PREP() bench_watch_noop()
#define WATCH_ARM() (0)
#else
#include "interp_watch.h"
#define WATCH_PREP() interp_watch_set_log("/tmp/bench_watch.log")
#define WATCH_ARM() interp_watch_arm(0x000A, 1)
#endif
static uint8_t *MEM;
static uint8_t r(void *m, uint32_t a){(void)m;return MEM[a&0xFFFFFF];}
static void w(void *m, uint32_t a, uint8_t v){(void)m;MEM[a&0x1FFFF]=v;}
int interp816_opcode_hook(uint32_t a){(void)a;return 0;}
int main(int argc, char **argv){
  MEM = malloc(0x1000000u);
  Interp816 *c = interp816_init(NULL, r, w);
  interp816_reset(c);
  /* LDA #$11; STA $000A — one store per iteration, the loop repeats. */
  MEM[0x8000]=0xA9; MEM[0x8001]=0x11; MEM[0x8002]=0x8D;
  MEM[0x8003]=0x0A; MEM[0x8004]=0x00;
  c->pc = 0x8000;
  if (argc > 1 && strcmp(argv[1], "armed") == 0) {
    WATCH_PREP();
    if (!WATCH_ARM()) return 2;
  }
  const long N = 20000000;
  struct timespec t0, t1;
  clock_gettime(CLOCK_MONOTONIC, &t0);
  for (long i = 0; i < N; i++) { interp816_runOpcode(c); c->pc = 0x8000; }
  clock_gettime(CLOCK_MONOTONIC, &t1);
  double s = (t1.tv_sec - t0.tv_sec) + (t1.tv_nsec - t0.tv_nsec) / 1e9;
  printf("%.0f\n", (double)N / s);
  return 0;
}
EOF

# The pristine core's own header chain needs runner/src and runner/src/snes.
cc $CFLAGS -DABSENT_WATCH=1 -I "$CONTROLLER/runner/src/snes" -I "$CONTROLLER/runner/src" \
   "$WORK/bench.c" "$CONTROLLER/runner/src/snes/interp816.c" \
   -o "$BUILD/bench_absent" || exit 1

cc $CFLAGS -I "$ROOT/runner/src/snes" -I "$ROOT/runner/src" \
   "$WORK/bench.c" "$ROOT/runner/src/snes/interp816.c" \
   "$ROOT/runner/src/snes/interp_watch.c" -o "$BUILD/bench_unarmed" || exit 1

cp "$BUILD/bench_unarmed" "$BUILD/bench_armed"

for i in $(seq 1 "$ROUNDS"); do
  printf 'absent  %s\n' "$($PREFER "$BUILD/bench_absent")"
  printf 'unarmed %s\n' "$($PREFER "$BUILD/bench_unarmed" unarmed)"
  printf 'armed   %s\n' "$($PREFER "$BUILD/bench_armed" armed)"
done
