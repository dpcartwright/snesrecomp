"""A PLP is followed by a live-width check against the widths the next
instruction was compiled for.

The decoder knows what a PLP restores only when the variant pushed that P
byte itself (PHP/PLP tracking, test_decoder_php_plp_tracking.py). A PLP
whose P byte someone else pushed keeps the widths the path had, which is
right only when they agree with the pulled byte. Final Fantasy III,
2026-12-04: ValidateSpellList ($C2:568D) does `PHX; PHP; REP #$10`, then a
`JMP ($575D,X)` into handlers that loop back to `PLP; PLX; RTS`. Each handler
is its own variant, entered with m1x0, so its PLX was compiled 16-bit. When
ValidateSpellList was entered with x=1 the PLP restored x=1, the compiled PLX
popped two bytes, and the RTS returned to a garbage address (S wrapped, BRK
at $00:0007). The check hands the instruction after the PLP to the
interpreter when the live widths differ.
"""
from _helpers import make_lorom_bank0  # noqa: E402

from v2.emit_function import emit_function  # noqa: E402

GUARD = "PLP restored widths this path was not compiled for"


def test_unpaired_plp_checks_live_widths_before_the_next_instruction():
    # $8000: PLP   (pulls a P byte this variant never pushed)
    # $8001: PLX   (compiled for the entry widths: x=0, two bytes)
    # $8002: RTS
    rom = make_lorom_bank0({0x8000: bytes([0x28, 0xFA, 0x60])})
    src = emit_function(rom, bank=0, start=0x8000, entry_m=1, entry_x=0)
    assert GUARD in src
    # m1x0 = index 2; on a mismatch the PLX at $8001 goes to the interpreter.
    assert ("if ((((cpu->m_flag & 1) << 1) | (cpu->x_flag & 1)) != 2) "
            "{ RecompStackPop(); return cpu_width_guard_continue(cpu, ") in src
    assert "0x008001u, _entry_s, _hrv); }" in src
    # The check sits between the PLP and the PLX.
    plp = src.index("CPU_STACK_OP_PLP")
    plx = src.index("CPU_STACK_OP_PLX")
    assert plp < src.index(GUARD) < plx


def test_paired_plp_checks_the_restored_widths():
    # PHP; SEP #$30; PLP; RTS entered m0x0: the PLP restores m0x0, the RTS is
    # compiled for m0x0, and the check compares against that (index 0).
    rom = make_lorom_bank0({0x8000: bytes([0x08, 0xE2, 0x30, 0x28, 0x60])})
    src = emit_function(rom, bank=0, start=0x8000, entry_m=0, entry_x=0)
    assert src.count(GUARD) == 1
    assert "!= 0) { RecompStackPop(); return cpu_width_guard_continue(cpu, " in src
    assert "0x008004u, _entry_s, _hrv); }" in src


def test_no_plp_no_check():
    rom = make_lorom_bank0({0x8000: bytes([0xA9, 0x05, 0x85, 0x00, 0x60])})
    src = emit_function(rom, bank=0, start=0x8000, entry_m=1, entry_x=1)
    assert GUARD not in src
