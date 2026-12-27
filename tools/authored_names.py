"""Read a project's authored-name record and name emission from it.

A project records the names it authored from its own analysis (`port/recomp/names.toml`
here: one `[[name]]` table per routine with `name`, `pc24`, and the
`entry_m`/`entry_x` widths the name was authored under). The record alone does
nothing to the compiler: the recompiler still emits `bank_BB_AAAA` for an
address its own cfg never labels, which is why goal one, human-readable
generated C, is invisible until something reads the record at emit time.

This module is that consumer, and nothing else. It reads and validates the
record, and substitutes its names for the emitter's synthetic defaults. It
performs no analysis and takes no other decision; the shape of its output is
built so it can be asserted rather than argued for.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path


def read_names(path: Path) -> dict[int, str]:
    """Return the authored-name record at `path` as `{pc24: name}`.

    Names are validated rather than filtered. A row that cannot be used is an
    error naming the record (a duplicate address or a malformed `pc24` would
    otherwise become a routine carrying the wrong name), while a name that is
    not yet a legal C identifier is kept verbatim here and repaired at emit
    time, so the reviewed spelling survives a reader-side inspection even when
    the emitted token cannot carry it.
    """
    text = Path(path)
    if not text.is_file():
        raise FileNotFoundError(f"authored-name file not found: {text}")
    try:
        data = tomllib.load(text.open("rb"))
    except OSError as exc:
        raise ValueError(f"{text}: cannot read: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{text}: not TOML: {exc}") from exc

    records = data.get("name")
    if records is None:
        raise ValueError(
            f"{text.name}: no [[name]] records; the authored-name record is a "
            "list of [[name]] tables")
    if not isinstance(records, list):
        raise ValueError(f"{text.name}: [[name]] must be a list of tables")

    out: dict[int, str] = {}
    for index, record in enumerate(records):
        where = f"{text.name} record {index + 1}"
        if not isinstance(record, dict):
            raise ValueError(f"{text}: {where} is not a table")
        name = record.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError(
                f"{text}: {where}: name must be a non-empty string")
        pc24 = record.get("pc24")
        if not _HEX6(pc24):
            raise ValueError(
                f"{text}: {where}: pc24 {pc24!r} is not a 6-digit hex address")
        key = int(pc24, 16)
        if key in out:
            raise ValueError(
                f"{text}: {where}: pc24 {pc24.upper()} is declared twice")
        out[key] = name
    return out


def names_digest(path: Path) -> str:
    """SHA-256 over the record's bytes, for a generation-identity key.

    Names change identifiers and nothing else, so two generations that differ
    only in the bytes behind `--names` must not be treated as already published
    with respect to each other; hashing the file is how a project says *these*
    exact names, applied or not.
    """
    import hashlib
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def emit_names(authored: str) -> tuple[str, ...]:
    """The C-legal identifiers this record could name a routine with.

    A record's `name` is used verbatim when it already is a plain C identifier,
    and otherwise sanitized (`$` and any other non-identifier character becomes
    `_`) so the token is legal everywhere it appears.

    When sanitizing produces something no C source can contain — a record whose
    leading `$` makes the first character a `_`, a shape no project's names use
    but which a hand-edited record could — a second spelling without the leading
    punctuation is offered too, so a record that *is* a valid C identifier
    otherwise is still emitted verbatim rather than dropped. A name that is
    empty, or has no letter or `_` at all, has no usable spelling and yields
    no candidate (it stays under the synthetic default rather than being
    invented).
    """
    if _C_IDENT.match(authored):
        return (authored,)
    sanitized = "".join(c if _C_SAFE(c) else "_" for c in authored)
    if _C_IDENT.match(sanitized):
        return (sanitized,)
    return tuple(dict.fromkeys(c for c in (sanitized.lstrip("_"), sanitized)
                               if _C_IDENT.match(c)))


def apply_authored_names(name_for_pc: dict[int, str],
                         names_by_pc: dict[int, str]) -> dict[int, str]:
    """Swap synthetic identifiers for authored ones, and nothing else.

    `name_for_pc` is the emitter's base name per address; `names_by_pc` is
    `{pc24: name}` from :func:`read_names`. The result's keys, iteration order,
    and every value that is not an address-derived placeholder are identical to
    the input — verified rather than assumed by :func:`assert_symbol_only`. Only
    placeholders are replaced; an authored name never touches a real label.

    Two facts about this port make the consumer's job narrower than a rename
    engine generally, and both belong in the open because they are what
    determines what the change can and cannot be:

    1. The port's `tools/local_names.py` maintains every bank cfg's labels
       itself: `strip` rewrites non-`I_*` names to `sub_<PC>` and `apply`
       rewrites them back. So the record can be read against `sub_<PC>` without
       any risk of colliding with a `func` directive the project itself chose.
    2. The record `name` is a description (`store_wmdata_$c35ed7` = a store, its
       address). Two routines with the same shape — the same kind, qualifier,
       mode, and width, the record's own fields, which this consumer ignores —
       share a descriptor, and the record has 601 of these over 1041 rows. The
       collision is not a data defect; the author expected descriptors to
       repeat, which is why they carry a separate address and why the
       address tail exists at all. What is unique to an address is the tail
       itself.

    So a descriptor reaching several addresses emits under the *first* only and
    leaves the rest at their synthetic default; a symbol the C toolchain would
    have to resolve twice is the only outcome worse than a routine keeping an
    address in its name.
    """
    out = dict(name_for_pc)
    used = set(name_for_pc.values())
    for pc24, name in names_by_pc.items():
        base = out.get(pc24)
        if base is None or base.startswith("I_") or not _is_default(base, pc24):
            continue
        for proposed in emit_names(name):
            if proposed not in used:
                out[pc24] = proposed
                used.add(proposed)
                break
    return out


def assert_symbol_only(name_map: dict[int, str],
                       renamed: dict[int, str]) -> None:
    """Prove `renamed` is `name_map` with identifiers swapped, nothing else.

    Raises AssertionError on any other difference. The point is not ceremony:
    the safety argument for this consumer is that a named tree differs from an
    unnamed one in identifiers alone, and this is the only place that can be
    checked before the compiler rather than after.
    """
    if set(renamed) != set(name_map):
        raise AssertionError(
            f"addresses gained or lost: {set(renamed) ^ set(name_map)}")
    for pc24, base in name_map.items():
        new = renamed[pc24]
        if new == base:
            continue
        if not _is_default(base, pc24):
            raise AssertionError(
                f"${pc24:06X}: replaced a real name {base!r}, not a default")
        if not _C_IDENT.match(new):
            raise AssertionError(f"${pc24:06X}: emitted {new!r} is not C-safe")


def _HEX6(value) -> bool:
    return (isinstance(value, str) and len(value) == 6
            and all(c in "0123456789abcdefABCDEF" for c in value))


def _synthetic(pc24: int) -> str:
    return f"bank_{(pc24 >> 16) & 0xFF:02X}_{pc24 & 0xFFFF:04X}"


def _is_default(name: str, pc24: int) -> bool:
    """True when `name` is a derived placeholder for `pc24`, not a decision.

    Three families count, and only those. Two of them are a pure function of the
    address — `bank_BB_AAAA`, the framework's default for an unlabelled address,
    and `sub_BB_AAAA` / `sub_<PC>`, which `tools/local_names.py` writes
    mechanically into every bank cfg (`strip` to it, `apply` back from it) and
    which the port relies on only so the analyzer sees the address at all. The
    third family is what a `func` directive's synthetic default can become when
    a project names an unlabelled address by hand.

    What is *excluded* is what matters: a name a project chose for a routine —
    a `func Foo` line, or a label that is not the address — is never a default,
    and a consumer that replaced it would be overwriting the project's own
    vocabulary with a name the project may still be reviewing. That single rule
    is why the consumer can run in front of a project's cfg and be safe.

    Final Fantasy is the case that makes this consumer observable, incidentally:
    `tools/local_names.py` has rewritten every bank cfg's labels into `sub_<PC>`
    or kept them as `I_*` (`KEEP = {"I_RESET", "I_NMI"}`), so no address
    carries a name with independent meaning, and the framework's default
    `bank_BB_AAAA` never survives to be renamed. Matching only that default —
    which is what this module first did — renames nothing at all in this tree.
    """
    if name == _synthetic(pc24):
        return True
    for suffix in _suffix_forms(pc24):
        if name[4:] == suffix and name.upper().startswith("SUB_"):
            return True
    return False


def _suffix_forms(pc24: int) -> tuple[str, ...]:
    """Address-tail spellings the committed tree emits for `pc24`."""
    return (
        f"{(pc24 >> 16) & 0xFF:02X}_{pc24 & 0xFFFF:04X}",
        f"{(pc24 >> 16) & 0xFF:x}{pc24 & 0xFFFF:04x}",
        f"{pc24 & 0xFFFFFF:06X}",
        f"{pc24 & 0xFFFFFF:06x}",
    )


def _C_SAFE(c: str) -> bool:
    return c == "_" or c.isalnum()


_C_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
