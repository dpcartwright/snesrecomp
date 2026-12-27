"""A cross-bank JML into WRAM is RAM code the game installed: run it interpreted, never skip it."""
from _helpers import make_lorom_bank0  # noqa: E402

from v2.emit_function import emit_function  # noqa: E402


def _emit(code):
    return emit_function(make_lorom_bank0({0x8000: bytes.fromhex(code)}), 0, 0x8000, 1, 0,
                         func_name="JmlCase")


def test_jml_to_wram_bank_tail_dispatches_to_the_interpreter():
    src = _emit("5C 00 50 7E")                 # JML $7E5000 (decompressed program in WRAM)
    assert "cpu->PB = 0x7e;  /* JML into WRAM code */" in src
    assert "return interp_tier_dispatch_tail(cpu, 0x7E5000u, 0x008000u, _entry_s, _hrv);" in src
    assert "skipped" not in src


def test_jml_to_low_wram_mirror_tail_dispatches_to_the_interpreter():
    src = _emit("5C 00 15 80")                 # JML $801500: low-WRAM mirror, another bank
    assert "cpu->PB = 0x80;  /* JML into WRAM code */" in src
    assert "return interp_tier_dispatch_tail(cpu, 0x801500u, 0x008000u, _entry_s, _hrv);" in src


def test_jml_to_a_non_code_mmio_address_is_still_skipped():
    src = _emit("5C 00 21 80")                 # JML $802100: registers, never code
    assert "interp_tier_dispatch_tail(cpu, 0x802100u" not in src
    assert "skipped" in src


def test_jml_to_low_addresses_outside_the_system_banks_is_not_treated_as_wram():
    # $40:1000 is not WRAM on a standard mapper (ROM, SRAM or mapper expansion RAM such as
    # SA-1 BW-RAM). The predicate stays narrow on purpose: such targets are never routed to the
    # interpreter as RAM code unless the title declares them by name in its cfg.
    src = _emit("5C 00 10 40")                 # JML $401000
    assert "JML into WRAM code" not in src
    assert "interp_tier_dispatch_tail(cpu, 0x401000u" not in src
