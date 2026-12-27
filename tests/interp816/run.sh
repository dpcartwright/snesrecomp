#!/usr/bin/env bash
# Build + run the interp816 / interp_bridge validation harnesses.
# Run from anywhere (e.g. under WSL): tests/interp816/run.sh
set -e
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
mkdir -p build
# _POSIX_C_SOURCE because -std=c11 is strict ISO: it hides setenv() (phase 1's
# bridge_test) and gmtime_r() (tier2_capture.c), so phase 1 has never compiled
# on Linux. Pre-existing on both main and this branch.
CFLAGS="-std=c11 -D_POSIX_C_SOURCE=200809L -Wall -Wextra -Wno-unused-parameter -O1"
# runner/src/sha256.c is a two-line delegation to the shared mod core's
# rmod_sha256_bytes (the whole digest implementation lives there), so a phase
# that links sha256.c cannot compile without that core's headers, and cannot
# link without its sources. Phase 1 had been passing only because it never
# got past the compile step. Link the real core (the same three sources the
# mod-runtime cases in tests/run_c_tests.sh use) instead of any stub: the
# bridge asserts digests its own capture writes, so a fake hash would make
# the phase green while testing nothing.
MOD_CORE="-I external/shared-cores/recomp-mod-core/include
    external/shared-cores/recomp-mod-core/src/runtime.cpp
    external/shared-cores/recomp-mod-core/src/rmod_crc32.c
    external/shared-cores/recomp-mod-core/src/rmod_sha256.c"

echo "=== Phase 0: interp816 core ==="
gcc $CFLAGS -I runner/src/snes \
    tests/interp816/interp816_test.c runner/src/snes/interp816.c \
    runner/src/snes/interp_watch.c \
    -o build/interp816_test
./build/interp816_test

echo ""
# Phase 1's core link: gcc(1) dispatches per output by extension, so the C++
# core is compiled in this one invocation while -std=c11 still applies to the
# C units; the resulting cc1plus warning that -std=c11 is a C option is
# harmless. Do not use -Werror here: the build would then stop on that
# warning, which is not what this harness asserts.
for fused in 0 1; do
    echo "=== Phase 1: interp_bridge contract (fused ROM reads $fused) ==="
    gcc $CFLAGS -DSNESRECOMP_TIER2_TEST=1 \
        -DSNESRECOMP_INTERP_FUSED_ROM_READ=$fused -I runner/src -I runner/src/snes \
        tests/interp816/bridge_test.c \
        runner/src/snes/interp816.c runner/src/snes/interp_bridge.c \
        runner/src/snes/interp_watch.c \
        runner/src/snes/tier2_capture.c runner/src/sha256.c \
        runner/src/snes/cx4.c \
        $MOD_CORE -lstdc++ -lm -o build/bridge_test_$fused
    ./build/bridge_test_$fused
    ./build/bridge_test_$fused --native-yield-budget
done
