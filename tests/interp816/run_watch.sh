#!/usr/bin/env bash
# Interpreter-side WRAM write watchpoint (interp_watch).
# Proves the device reports the instruction that stores each watched WRAM byte,
# and that an unarmed / unwatched run is byte-for-byte unchanged.
set -e
cd "$(dirname "$0")/../.."
mkdir -p build
cc -std=c11 -D_POSIX_C_SOURCE=200809L -Wall -Wextra -Werror -O1 \
   -I runner/src/snes \
   tests/interp816/watch_test.c \
   runner/src/snes/interp816.c runner/src/snes/interp_watch.c \
   -o build/watch_test
./build/watch_test
