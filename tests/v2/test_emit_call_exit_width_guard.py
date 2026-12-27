"""A call's continuation is followed by a live-width check against the widths
it was compiled for.

The continuation after JSR/JSL is decoded with the callee's exit widths from
an exit fact (exit_mx_at / exit_mx_variant) or the analysis' inference. A fact
that is wrong for some path made the continuation run with the wrong widths:
Final Fantasy III, 2026-12-04, the callee-code prover found 42 survey facts
the callees' own code contradicts (e.g. $C2:3AC5 declared to exit with 16-bit
X, while every path leaves X 8-bit). With the check, the instruction after the
call goes to the interpreter when the live widths differ, so a wrong fact costs
a hand-back instead of a miscompile; exit facts that cannot be proven from the
callee's code (it recurses, or its walk is unbounded) become safe to declare.
"""
from _helpers import make_lorom_bank0  # noqa: E402

from v2.decoder import addr24  # noqa: E402
from v2.emit_function import emit_function  # noqa: E402

GUARD = "callee returned widths this continuation was not compiled for"


def _rom():
    # $8000: REP #$20; JSR $9000; LDA #$10; STA $90; RTS
    # $9000: SEP #$20; RTS   (exits m=1)
    return make_lorom_bank0({
        0x8000: bytes([0xC2, 0x20, 0x20, 0x00, 0x90, 0xA9, 0x10, 0x85, 0x90, 0x60]),
        0x9000: bytes([0xE2, 0x20, 0x60]),
    })


def test_call_continuation_checks_the_declared_exit_widths():
    src = emit_function(_rom(), bank=0, start=0x8000, entry_m=1, entry_x=1,
                        callee_exit_mx={(addr24(0, 0x9000), 0, 1): (1, 1)})
    assert src.count(GUARD) == 1
    # declared exit m1x1 = index 3; a mismatch hands the LDA at $8005 to the interpreter
    assert ("if ((((cpu->m_flag & 1) << 1) | (cpu->x_flag & 1)) != 3) "
            "{ RecompStackPop(); return cpu_width_guard_continue(cpu, ") in src
    assert "0x008005u, _entry_s, _hrv); }" in src
    # after the call's return handling, before the continuation's first instruction
    call = src.index("bank_00_9000_M0X1(cpu)")
    cont = src.index("L_8005_M1X1:")
    assert call < src.index(GUARD) < cont


def test_no_call_no_check():
    rom = make_lorom_bank0({0x8000: bytes([0xA9, 0x05, 0x85, 0x00, 0x60])})
    src = emit_function(rom, bank=0, start=0x8000, entry_m=1, entry_x=1)
    assert GUARD not in src
