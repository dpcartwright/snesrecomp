"""Author-bound names that a generated body is emitted under, even when its
cfg label (or hand-written host header) knows it by something else.

`program_emit` renames every emitted symbol through the project's authored-name
record (`tools/authored_names.py`), but two name lists are built from the
unrenamed cfg / hand-written-header source and therefore keep the default
`sub_<PC>` identifiers. `emit_bank`'s host-ABI alias block is one of them: an
alias wrapper calls its exact-width variant by the variant's authored symbol,
so the wrapper's own name has to be bound to that symbol too.

`bound` is a pure map -- authored name, cfg name, or synthetic -- to the symbol
the body is really emitted under. It is installed once per generation by
`program_emit.emit_program`, before the first bank is emitted.
"""

from typing import Dict

_BOUND: Dict[str, str] = {}


def set_bound_names(mapping: Dict[str, str] | None) -> None:
    """Bind every symbol that has one to its emitted symbol. Pass an empty
    mapping to clear (the committed, no-names tree binds nothing)."""
    global _BOUND
    _BOUND = dict(mapping or {})


def bound_name(name: str) -> str:
    """The symbol `name`'s body is emitted under, or `name` itself."""
    return _BOUND.get(name, name)


def bound_names() -> Dict[str, str]:
    """A copy of the current binding map."""
    return dict(_BOUND)
