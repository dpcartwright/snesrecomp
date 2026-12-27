"""Regression: JSR (abs,X) dispatch must read the table pointer every execution."""

from _helpers import make_lorom_bank0  # noqa: E402

from v2.emit_function import emit_function  # noqa: E402


def _build_jsr_indirect_table_rom():
    return make_lorom_bank0({
        0x8000: bytes([
            0xA5, 0x10,        # LDA $10
            0x0A,              # ASL A
            0xAA,              # TAX
            0xFC, 0x00, 0x81,  # JSR ($8100,X)
            0xE6, 0x20,        # INC $20  ; continuation
            0x60,              # RTS
        ]),
        0x8100: bytes([
            0x00, 0x90,        # -> $9000
            0x10, 0x90,        # -> $9010
        ]),
        0x9000: bytes([0x60]),
        0x9010: bytes([0x60]),
    })


def test_jsr_indirect_emits_live_ptr_before_guard():
    """The table-entry read is emitted once, before the bounds guard."""
    rom = _build_jsr_indirect_table_rom()

    src = emit_function(
        rom=rom,
        bank=0,
        start=0x8000,
        entry_m=1,
        entry_x=1,
        func_name='IndirectJsrPtrReadCharged',
        indirect_dispatch={
            0x008004: {
                'count': 2,
                'idx_reg': 'X',
            },
        },
    )

    assert src.count('uint32 _live_ptr = ') == 1
    assert 'cpu_read16(cpu, cpu->PB, (uint16)(0x8100 + (cpu->X & 0xFFFF)))' in src
    assert src.count(
        'cpu_read16(cpu, cpu->PB, (uint16)(0x8100 + (cpu->X & 0xFFFF)))'
    ) == 1
    assert 'interp_tier_run_call_frame(cpu, _live_ptr,' in src
    assert src.index('_live_ptr') < src.index('if (_idx >= _disp_n)')


def test_jmp_indirect_emits_live_ptr_dispatch_tail():
    """JMP (abs,X) tail dispatch also reads the table pointer once via _live_ptr."""
    rom = make_lorom_bank0({
        0x8000: bytes([
            0xA5, 0x10,        # LDA $10
            0x0A,              # ASL A
            0xAA,              # TAX
            0x7C, 0x00, 0x81,  # JMP ($8100,X)
            0x60,              # RTS  (unreachable)
        ]),
        0x8100: bytes([
            0x00, 0x90,        # -> $9000
            0x10, 0x90,        # -> $9010
        ]),
        0x9000: bytes([0x60]),
        0x9010: bytes([0x60]),
    })

    src = emit_function(
        rom=rom,
        bank=0,
        start=0x8000,
        entry_m=1,
        entry_x=1,
        func_name='IndirectJmpPtrReadCharged',
        indirect_dispatch={
            0x008004: {
                'count': 2,
                'idx_reg': 'X',
            },
        },
    )

    assert src.count('uint32 _live_ptr = ') == 1
    assert 'interp_tier_dispatch_tail(cpu, _live_ptr,' in src
