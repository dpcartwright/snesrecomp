"""Opt-in instruction timing against interp816's counted-bus model.

Fetch bytes are charged without reading the ROM twice. Architectural data
accesses use the runtime paced helpers; remaining CPU cycles are internal/6.
Unsupported instructions tier to the interpreter before any charge. In
particular, indirect pointers/dispatches are not re-read to estimate timing.
This is instruction-boundary clock parity, not a bus-phase scheduler.
"""
import re

import snes65816 as d

_M = {"LDA", "STA", "ORA", "AND", "EOR", "ADC", "SBC", "CMP", "BIT", "STZ"}
_X = {"LDX", "LDY", "STX", "STY", "CPX", "CPY"}
_RMW = {"ASL", "LSR", "ROL", "ROR", "INC", "DEC", "TSB", "TRB"}
_DIRECT = {d.DP, d.DP_X, d.DP_Y, d.ABS, d.ABS_X, d.ABS_Y, d.LONG, d.LONG_X, d.STK}
_SPECIAL = {"COP", "BRK", "MVN", "MVP", "WAI", "STP", "PEI", "XCE"}
_BUS_CALL = re.compile(r"\bcpu_(?:read|write)(8|16)\(")


def data_bytes(insn):
    """Known architectural data bytes, or None for conservative fallback."""
    name, mode = insn.mnem, insn.mode
    pointer = _dispatch_pointer_bytes(insn)
    if pointer is not None:
        return pointer
    if name in _SPECIAL or getattr(insn, "dispatch_entries", None):
        return None
    if name in {"JSR", "JMP"} and mode not in {d.ABS, d.LONG}:
        return None
    m = 1 if insn.m_flag else 2
    x = 1 if insn.x_flag else 2
    if name in {"PHA", "PLA"}: return m
    if name in {"PHX", "PLX", "PHY", "PLY"}: return x
    if name in {"PHP", "PLP", "PHB", "PLB", "PHK"}: return 1
    if name in {"PHD", "PLD", "PEA", "PER", "JSR", "RTS"}: return 2
    if name in {"JSL", "RTL"}: return 3
    # RTI pulls P, PC and PB: region-paced code is native (its prologue hands emulation mode to
    # the interpreter), so the frame is always the 4-byte native one.
    if name == "RTI": return 4
    if mode in {d.IMP, d.ACC, d.IMM, d.REL, d.REL16}:
        return 0
    if name == "JMP" and mode in {d.ABS, d.LONG}:
        return 0
    if mode not in _DIRECT:
        return None
    if name in _M: return m
    if name in _X: return x
    if name in _RMW: return m * 2
    return None


def _dispatch_pointer_bytes(insn):
    """Data bytes of a resolved indirect dispatch whose pointer fetch cannot reach MMIO, else None.

    The cfg-resolved lowering performs exactly the architectural pointer read
    (and, for JSR, the return-frame push) before switching on the target, so it
    paces like any straight-line access; plan() still checks the emitted count.
      JMP (abs)   6C: pointer at $00:abs. Accepted when it lies in low WRAM.
      JMP (abs,X) 7C / JSR (abs,X) FC: pointer at PB:(abs+X), wrapping in the
        bank. Accepted only for banks with no MMIO anywhere ($40-$7F, $C0-$FF).
    """
    if not getattr(insn, "dispatch_entries", None):
        return None
    name, mode, operand = insn.mnem, insn.mode, insn.operand & 0xFFFF
    if name == "JMP" and mode == d.INDIR:
        return 2 if operand + 1 < 0x2000 else None
    if mode == d.INDIR_X and name in {"JMP", "JSR"}:
        bank = (insn.addr >> 16) & 0xFF
        if 0x40 <= (bank & 0x7F) <= 0x7F:
            return 2 if name == "JMP" else 4
    return None


def plan(insn, lines, cpu_cycles, *, live_operand=False):
    """Return fetch/internal precharge and paced body, or None.

    Checking the emitted byte-access count prevents an optimization or new
    lowering from silently invalidating a previously supported bus recipe.
    The supported bodies have one straight-line data-access sequence; complex
    dispatch/pointer/control helpers deliberately remain authoritative LLE.
    """
    from v2.region_pointers import MODES, plan as pointer_plan
    if insn.mnem in ("MVN", "MVP"):
        return None if live_operand else _block_move_plan(insn, cpu_cycles)
    if insn.mode in MODES and not live_operand:
        return pointer_plan(insn, lines, cpu_cycles)
    count = data_bytes(insn)
    if count is None or live_operand:
        return None
    text = "\n".join(lines)
    actual = sum(int(bits) // 8 for bits in _BUS_CALL.findall(text))
    internal = cpu_cycles - insn.length - count
    if actual != count or internal < 0:
        return None
    # Opcode/operand fetch wraps within the live program bank. Do not call a
    # read accessor: materialized immediate bytes already supplied their value.
    pc = insn.addr & 0xFFFF
    costs = [f"cpu_region_speed(((uint32)cpu->PB << 16) | 0x{(pc + n) & 0xFFFF:04X}u)"
             for n in range(insn.length)]
    paced = re.sub(r"\bcpu_(read|write)(8|16)\(", r"cpu_\1\2_paced(", text)
    # Dynamic DP/page/branch additions are native instruction time too. Credit
    # at its origin, never infer elapsed time around nested mixed-tier calls.
    # They and the static internal cycles are I/O cycles, not bus transfers:
    # charged apart so a hardware access can find its own offset into the
    # instruction, as the interpreter publishes it (cpu_add_aot_internal_cycles).
    paced = re.sub(r"cpu->master_cycles\s*\+=\s*([^;]+);",
                   r"cpu_add_aot_internal_cycles(cpu, \1);", paced).split("\n")
    if internal:
        paced.insert(0, f"cpu_add_aot_internal_cycles(cpu, {internal * 6});")
    return " + ".join(costs), paced, []


_PLAIN_LOADS = {"LDA", "LDX", "LDY", "CMP", "CPX", "CPY", "BIT", "ORA", "AND", "EOR", "ADC", "SBC"}
_PLAIN_STORES = {"STA", "STX", "STY", "STZ"}


def plain_mmio_access(insn):
    """True for a load or store whose one data access goes through a paced helper
    with a direct effective address (paced_mmio="all" compiles it even when it hits MMIO).

    Excluded: RMW (a read and a write of one register in one instruction), stack
    and pointer modes, block moves, and anything plan() does not model.
    """
    if insn.mnem not in _PLAIN_LOADS | _PLAIN_STORES:
        return False
    if insn.mode not in {d.DP, d.DP_X, d.DP_Y, d.ABS, d.ABS_X, d.ABS_Y, d.LONG, d.LONG_X}:
        return False
    return bool(data_bytes(insn))


def apu_port_guard(insn):
    """Like mmio_guard, but true only for the APU ports ($2140-$217F in a system bank).

    paced_mmio="writes" compiles plain MMIO stores, but a store to an APU port is the
    one that schedules work on the SPC700: the interpreter queues it at the bus cycle of
    the write, and the compiled store does not land on the same SPC cycle, so a
    handshake completes a lap early or late. Those stores stay interpreted.
    """
    count = data_bytes(insn)
    if not count or insn.mnem not in ("STA", "STX", "STY", "STZ"):
        return None
    full = mmio_guard(insn)
    if full is None:
        return None
    return full.replace("< 0x40u && (", "< 0x40u && (").replace(">= 0x2000u", ">= 0x2140u").replace("< 0x6000u", "< 0x2180u")


def _block_move_plan(insn, cpu_cycles):
    """MVN / MVP paced one architectural instruction per byte, as interp816 runs them.

    The opcode re-executes (PC stays) until A wraps to $FFFF, so every byte is a
    complete instruction: three fetches (opcode, destination bank, source bank),
    the source read, the destination write and two internal cycles (7 CPU
    cycles). The first byte is the block's own instruction (its fetch/internal
    precharge is emitted by the caller); each further byte reports a new
    instruction boundary, polls the deadline (a yield resumes this same opcode
    with the updated A/X/Y/DB, which is exactly where hardware resumes after an
    interrupt) and charges the next byte. A byte whose source or destination
    could be MMIO ($2000-$5FFF in a system bank) is handed to the interpreter
    before anything about it is charged.
    """
    if cpu_cycles != 7 or insn.length != 3:
        return None
    dst = insn.operand & 0xFF
    src = (insn.operand >> 8) & 0xFF
    step = "+ 1" if insn.mnem == "MVN" else "- 1"
    pc = insn.addr & 0xFFFF
    fetch = " + ".join(f"cpu_region_speed(((uint32)cpu->PB << 16) | 0x{(pc + n) & 0xFFFF:04X}u)"
                       for n in range(3))
    precharge = f"{fetch} + 12"
    system = lambda bank: (bank & 0x7F) < 0x40
    terms = []
    if system(src):
        terms.append("(cpu->X >= 0x2000u && cpu->X < 0x6000u)")
    if system(dst):
        terms.append("(cpu->Y >= 0x2000u && cpu->Y < 0x6000u)")
    guard = " || ".join(terms)
    et = "CPU_TR_MVN" if insn.mnem == "MVN" else "CPU_TR_MVP"
    body = [
        f"cpu_trace_event(cpu, 0, {et}, 0x{src:02X}u, 0x{dst:02X}u);",
        f"cpu->DB = 0x{dst:02X}u;",
        "for (;;) {",
        f"uint8 _b = cpu_read8_paced(cpu, 0x{src:02X}u, cpu->X);",
        f"cpu_write8_paced(cpu, 0x{dst:02X}u, cpu->Y, _b);",
        f"cpu->X = (uint16)(cpu->X {step});",
        f"cpu->Y = (uint16)(cpu->Y {step});",
        "if (cpu->x_flag) { cpu->X &= 0x00FFu; cpu->Y &= 0x00FFu; }",
        "cpu->A = (uint16)(cpu->A - 1);",
        "if (cpu->A == 0xFFFFu) break;",
        "/* the next byte re-executes this opcode: a new instruction boundary */",
        "cpu_aot_instruction_boundary(cpu);",
        "if (interp_bridge_lle_master_deadline_reached(cpu)) {",
        "return interp_bridge_lle_yield_unwind(cpu, @PC_TARGET@);",
        "}",
    ]
    if guard:
        body += [f"if ({guard}) {{", "return @PC_TAIL@;", "}"]
    body += [
        f"cpu->open_bus = 0x{src:02X}u; /* last operand fetch: the source bank */",
        f"cpu_aot_insn_begin(cpu, 0x{pc:04X}u);",
        "cpu->cycles += 7;",
        f"cpu_add_aot_master_cycles(cpu, {precharge});",
        "}",
    ]
    prefix = [f"if ({guard}) {{ @FALLBACK@ }}"] if guard else []
    return precharge, body, prefix


def mmio_guard(insn):
    """Pure address predicates only; never perform a data/pointer read."""
    count = data_bytes(insn)
    if not count:
        return None
    mode, name, value = insn.mode, insn.mnem, insn.operand
    stack = {"PHA", "PLA", "PHX", "PLX", "PHY", "PLY", "PHP", "PLP", "PHB", "PLB",
             "PHK", "PHD", "PLD", "PEA", "PER", "JSR", "JSL", "RTS", "RTL"}
    if name in stack:
        # Conservative window also covers every preincrement/decrement byte.
        return "cpu->S >= 0x1FFBu && cpu->S < 0x6005u"
    idx = " + cpu->X" if mode in {d.DP_X, d.ABS_X, d.LONG_X} else " + cpu->Y" if mode in {d.DP_Y, d.ABS_Y} else ""
    if mode in {d.DP, d.DP_X, d.DP_Y}:
        ea = f"(uint16)(cpu->D + 0x{value & 0xFF:02X}u{idx})"
    elif mode == d.STK:
        ea = f"(uint16)(cpu->S + 0x{value & 0xFF:02X}u)"
    elif mode in {d.ABS, d.ABS_X, d.ABS_Y}:
        ea = f"((((uint32)cpu->DB << 16) + 0x{value & 0xFFFF:04X}u{idx}) & 0xFFFFFFu)"
    elif mode in {d.LONG, d.LONG_X}:
        ea = f"((0x{value & 0xFFFFFF:06X}u{idx}) & 0xFFFFFFu)"
    else:
        return None
    # RMW count includes both directions, but maximum accessed width is half.
    width = count // 2 if name in _RMW else count
    terms = [f"(({ea}) & 0xFFFFu) == 0xFFFFu"] if width > 1 else []
    for n in range(width):
        adr = f"(({ea}) + {n}u)"
        terms.append(f"((({adr} >> 16) & 0x7Fu) < 0x40u && ({adr} & 0xFFFFu) >= 0x2000u && ({adr} & 0xFFFFu) < 0x6000u)")
    return " || ".join(terms)
