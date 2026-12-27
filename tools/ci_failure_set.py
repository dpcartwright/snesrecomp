#!/usr/bin/env python3
"""Publish a test run as a sorted failure-name set, not a count.

A count is not comparable between machines: the same commit reads "1131
passed" with submodules and a C compiler present and "570 passed" without
them, and a C harness that aborts at its first failing command reports a
single number while naming nothing.  The names are the portable quantity, so
this tool reduces a captured log to the set of test/section names that failed
and exits non-zero if any ran and failed or if the log could not be read
cleanly.

Reads stdin (or the file given as argument) and writes the machine-readable
set to --out.  Usage:

    python3 tools/ci_failure_set.py --format pytest --out failure-set.txt < pytest.log
    python3 tools/ci_failure_set.py --format c      --out failure-set.txt < c.log

C format: the log is `tests/run_c_tests.sh` exactly as it is in the tree, and
the only expected-input parameter is the harness source itself, so the gate
cannot drift from the script it is gating.  A section is one `=== name ===`
banner, and the harness -- which runs under `set -euo pipefail` and does no
per-section status check -- tells its own story through two markers:

  * the banner appears, with no `(skipped: ...)` line after it and no
    following banner: that section is where an unguarded command aborted
    the run, so every banner the harness never got to is missing;
  * the banner is followed by `  (skipped: <reason>)` -- the harness's own
    prose for a section it cannot run -- and then by the next banner: the
    section ran, and was skipped.

Because the harness cannot tell you how a section it did start ended, the
only honest verdicts are OK / SKIPPED / ABORTED (missing banners) /
UNREADABLE (the log's own tail is missing, so nothing can be trusted).  A
section that aborted is named by the last banner it reached, which is
precisely what "which section died" means in a script with no per-section
reporting.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

# One failure per line, pytest's own summary line.  Names are kept verbatim;
# parametrisation ids and file paths are part of the identity that has to be
# comparable across machines.  MULTILINE: the log is a whole run, and `^` has
# to mean "start of a line", not "start of the log".
PYTEST_FAILED = re.compile(r"^\s*(FAILED|ERROR)\s+(\S+)", re.M)

# pytest's summary footer, the one line of the run that reports the counts:
# `2 failed, 1128 passed, 1 error, 6 skipped in 214.31s (0:03:18)`.  A
# collection error prints `!2 errors` as a trailer rather than a term, so
# only the `N <state>` terms count; the `!N <state>:` trailer is ignored, and
# `skipped` / `passed` never contribute to a failure either way.
PYTEST_STATE = r"(?:internal errors?|failed|errors?|skipped|passed|xfail(?:ed)?|xpassed)"
PYTERM = re.compile(r"\b(\d+) (" + PYTEST_STATE + r")\b")

# `pytest-subtests` adds a term with a word between the count and the state —
# `5 subtests passed` — and the original grammar required them adjacent, so a
# genuinely green run (`1147 passed, 6 skipped, 5 subtests passed`) matched no
# footer at all and the job reported `UNREADABLE: no pytest summary footer`
# (job 18607268554). The gate failed closed, which is the only reason this was
# visible rather than silently accepted, but a parser that cannot read the
# common case is worse than no parser: it makes every run red and trains
# everyone to distrust the verdict.
#
# The qualifier is allowed in the FOOTER and deliberately not in PYTERM: a
# subtest count never contributes to the failure total, and a failing subtest
# still arrives as its own `FAILED` line, which is what the name set is built
# from. So accepting the term here cannot hide a failure — the failed/error
# count is still reconciled against the named lines a few lines below.
PYTEST_QUAL = r"(?:subtests?\s+)?"

# The footer, rewritten. The previous shape hung: its leading group was
# `(?:STATE\s*\d+,?\s*|\s*)*`, an alternation with an EMPTY-MATCHING branch
# inside a `*`, so on a log with long space-separated lines (pytest's own
# `E   +  where 1 = CompletedProcess(args=['cmake', …` assertion dumps) the
# engine had combinatorially many ways to split the whitespace and never
# returned. Measured on a real 751 KB log: PYTEST_FAILED 0.006 s, PYTERM
# 0.015 s, PYTEST_FOOTER still running at 45 s. Nothing in CI could have
# distinguished this from a slow machine — the job would simply sit there.
#
# The rules that make this linear, and they are load-bearing: no branch may
# match the empty string, every repetition is separated by a literal `,`, and
# the `in …` tail is bounded by a negated class instead of `.*` running into
# the following `=*`. Surrounding `=` boxes are matched explicitly rather than
# skipped by whitespace, because pytest prints the footer boxed.
PYTEST_TERM = r"\d+\s+" + PYTEST_QUAL + PYTEST_STATE

PYTEST_FOOTER = re.compile(
    r"^=*\s*"
    + PYTEST_TERM +
    r"(?:\s*,\s*" + PYTEST_TERM + r")*"
    r"(?:\s*\[[^\]]*\])*"
    r"\s*(?:(?:in|took)\s[^\n=]*)?"
    r"=*\s*$",
    re.M)

# C harness conventions (tests/run_c_tests.sh), read from the harness source.
# A banner is an `echo "=== name ==="` line; a skip is the harness's own
# `  (skipped: reason)` echo.  The leading spaces are significant: they are
# how the harness distinguishes its prose from the banner it describes.
BANNER_RE = re.compile(r'^\s*echo "=== (.*?) ==="')
SKIP_RE = re.compile(r'^\s*echo "  \(skipped: (.*)\)"')

# A banner line as it reaches the log (the harness echoes the banner text,
# without the surrounding quotes).
BANNER_LOG_RE = re.compile(r"^=== (.*?) ===\s*$")

# The harness's own skip line, as it reaches the log.
SKIP_LOG_RE = re.compile(r"^\s*\(skipped: (.*)\)\s*$")


def _report(out_path: Path | None, names: list[str], state: str, detail: str) -> int:
    """Emit the set plus the verdict, and return the process exit code.

    The set is written even when the log is unreadable, because the artefact
    is what the next person reads: an empty file here would itself be the
    misleading artifact, so it says so in the first line.
    """
    print(f"failure-set ({state}): {len(names)}")
    for name in names:
        print(f"  {name}")
    print(detail)

    if out_path is not None:
        lines = [f"# state: {state}", f"# count: {len(names)}"]
        lines += [f"# {line}" for line in detail.splitlines()]
        lines += names
        out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"  wrote {out_path}")

    return 0 if state == "green" else 1


def parse_pytest(text: str, out_path: Path | None) -> int:
    names = [m.group(2) for m in PYTEST_FAILED.finditer(text)]

    footer = next((m.group(0) for m in PYTEST_FOOTER.finditer(text)
                   if " in " in m.group(0) or "no tests ran" in m.group(0)), None)
    if footer is None:
        # The log ended before pytest's footer, so the counts are unknown and
        # the collected names are only the ones the failure lines named.
        return _report(out_path, names, "unreadable",
                       "UNREADABLE: no pytest summary footer; the counts are unknown")

    terms = PYTERM.findall(footer)
    failed_lines = sum(int(count) for count, kind in terms
                       if kind in ("failed", "error", "errors",
                                   "internal error", "internal errors"))

    if failed_lines != len(names):
        return _report(out_path, names, "unreadable",
                       f"UNREADABLE: footer reports {failed_lines} failed/error but the log "
                       f"names {len(names)}; the capture is incomplete or truncated")

    if failed_lines == 0:
        if "no tests ran" in footer:
            return _report(out_path, names, "unreadable",
                           "UNREADABLE: the run collected no tests at all")
        return _report(out_path, names, "green", f"OK: {footer.strip()}")
    return _report(out_path, names, "failed", f"FAIL: {footer.strip()}")


def _expected_banners(harness: Path) -> list[str]:
    """The banner names the harness declares, in order.

    Read from the source, not from a copy of the list in a CI file: the
    whole point is that the gate cannot drift from the script it gates, so
    a section added to the harness is expected by the gate the moment it is
    committed, and one deleted is no longer expected.
    """
    out = []
    for line in harness.read_text(encoding="utf-8", errors="replace").splitlines():
        m = BANNER_RE.match(line)
        if m:
            out.append(m.group(1))
    return out


def _observed(log: list[str]) -> tuple[list[str], dict[str, str]]:
    """Banner names in log order, and the skip reason for each, if any.

    A skip line is attributed to the section it follows -- the harness prints
    `(skipped: ...)` after the `=== name ===` banner and before the next one,
    inside the same conditional.  A section that the harness prints no skip
    for ran; there is no other outcome the harness can express, because it
    never reports success per section.
    """
    seen: list[str] = []
    skips: dict[str, str] = {}
    pending: str | None = None
    for line in log:
        m = BANNER_LOG_RE.match(line)
        if m:
            if pending is not None:
                seen.append(pending)
            pending = m.group(1)
            continue
        m = SKIP_LOG_RE.match(line)
        if m and pending is not None:
            skips[pending] = m.group(1)
    if pending is not None:
        seen.append(pending)
    return seen, skips


def parse_c(log: list[str], harness: Path, out_path: Path | None) -> int:
    """Classify a C harness run against the banners its own source declares.

    Three states, never a fourth:

      green     every declared banner appears and none is a failure; skips
                are reported as named (they are expected, not missing)
      aborted   the harness died partway: the log ends on a banner with no
                skip and no following banner, so the missing banners name
                what it never reached, and the last one is where it died
      unreadable the log's own tail cannot be trusted (empty, or the first
                banner is absent), so no verdict can be drawn from it

    A green run with missing sections is impossible by construction: the
    comparison is declared-minus-observed, so the only way to reach green is
    to see every banner the harness can print.
    """
    expected = _expected_banners(harness)
    seen, skips = _observed(log)

    if not seen:
        return _report(out_path, [], "unreadable",
                       "UNREADABLE: the log has no `=== name ===` banner at all; "
                       "the harness did not run or the log is empty")

    missing = [name for name in expected if name not in seen]
    extra = [name for name in seen if name not in expected]

    names: list[str] = []
    details: list[str] = []

    if extra:
        # A banner in the log that the harness source does not declare means
        # the log and the harness are not the same code -- a stale artifact,
        # a truncated push, or a section name built at runtime.  The gate
        # cannot vouch for any of it, so it is UNREADABLE, not green.
        return _report(out_path, extra, "unreadable",
                       "UNREADABLE: the log has banners the harness does not "
                       f"declare: {', '.join(extra)}")

    for name in expected:
        if name in skips:
            names.append(f"{name} :: skipped ({skips[name]})")
        else:
            names.append(f"{name} :: ok")

    if missing:
        # The harness gives no per-section status, so the gap between what it
        # printed and what it declared is the only evidence.  The last banner
        # in the log is the one that was open when the run died, because
        # under `set -e` the next command's failure is what ended the run.
        last = seen[-1]
        names.append(f"{last} :: ABORTED ({len(missing)} section(s) never ran: "
                     f"{', '.join(missing)})")
        details.append(
            f"ABORTED after {len(seen)}/{len(expected)} banners; "
            f"missing after `{last}`: {', '.join(missing)}")
        return _report(out_path, names, "aborted", "\n".join(details))

    return _report(out_path, names, "green",
                   f"OK: all {len(expected)} banners observed "
                   f"({len(skips)} skipped, named above)")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("log", nargs="?", type=Path,
                    help="captured log file; default: stdin")
    ap.add_argument("--format", required=True, choices=("pytest", "c"),
                    help="pytest = pytest log; c = run_c_tests.sh log")
    ap.add_argument("--harness", type=Path, default=Path("tests/run_c_tests.sh"),
                    help="C harness source whose banners define the expected set")
    ap.add_argument("--out", type=Path,
                    help="also write the failure-name set here, as an artefact")
    args = ap.parse_args(argv)

    if args.format == "pytest":
        text = (sys.stdin.read() if args.log is None
                else args.log.read_text(encoding="utf-8", errors="replace"))
        return parse_pytest(text, args.out)

    if not args.harness.is_file():
        print(f"UNREADABLE: harness source not found: {args.harness}", file=sys.stderr)
        return 2
    log = (sys.stdin.read() if args.log is None
           else args.log.read_text(encoding="utf-8", errors="replace")).splitlines()
    return parse_c(log, args.harness, args.out)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
