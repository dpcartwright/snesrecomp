#!/usr/bin/env python3
"""
snes_cosim.py -- coordinator for the SNES differential co-simulation
(docs/COSIM.md). Drives two deterministic instances (A = code under test,
B = reference) in frame-keyed checkpoint lockstep on the guest master clock,
compares full-state chain hashes, and reports the FIRST divergence with a
per-subsystem sub-hash diff + CPU/device field diff + a window of both rings.

DEV/DIAGNOSTICS ONLY. Talks to the `#ifdef SNES_COSIM` TCP server in cosim.c.

Two ways to supply each side:
  --a-cmd "<shell>"   launch A (env SNES_COSIM_PORT/STRIDE injected); else
  --a-port N          attach to an already-launched A (default 4500)
  (likewise --b-cmd / --b-port, default 4501)

Gate runs (see docs/COSIM.md "Validation gates"):
  Gate 1  A-vs-A: point both at the SAME build (recomp).  MUST be 0 divergence.
  Gate 2  B-vs-B: both the ref build.                      MUST be 0 divergence.
  Gate 3  --inject ram:ADDR:VAL (or reg:NAME:VAL) --inject-at CP
          fault one side after CP; tool MUST halt ~CP and name the subsystem.
  Gate 4  --audit N (env SNES_COSIM_AUDIT=N): periodic hash-vs-byte self-check.
Only after 1-4 pass do you trust an A-vs-B result.
"""
import argparse, socket, subprocess, sys, time, os, shlex

SUBS = ["cpu", "ram", "apu", "ppu", "dma", "cart", "sio", "dsp", "spc", "pace"]
COMPARED = ["cpu", "ram", "apu", "ppu", "dma", "cart", "sio"]  # in `combined`


class Side:
    def __init__(self, name, port, cmd, stride, audit, extra_env=None, load_state=None):
        self.name = name
        self.port = port
        self.proc = None
        if cmd:
            env = dict(os.environ)
            env["SNES_COSIM_PORT"] = str(port)
            env["SNES_COSIM_STRIDE"] = str(stride)
            if audit:
                env["SNES_COSIM_AUDIT"] = str(audit)
            for kv_ in (extra_env or []):
                k, _, v = kv_.partition("=")
                env[k] = v
            # headless + deterministic: no host audio sink / worker threads.
            env.setdefault("SNESRECOMP_HEADLESS", "1")
            env.setdefault("SNESRECOMP_NO_AUDIO", "1")
            # Mid-movie entry: hand the host its --load-state flag so it boots
            # into the entry state. The command is the side's own command line
            # (e.g. built from a --a-cmd with a --load-state already absent);
            # appending keeps it a single source of truth.
            argv = shlex.split(cmd)
            if load_state:
                argv += ["--load-state", load_state]
            # shell=False + shlex so a forward-slash Windows exe path (F:/...) is
            # handed straight to CreateProcess (cmd.exe mangles forward slashes).
            self.proc = subprocess.Popen(argv, env=env)
        self.sock = None

    def connect(self, timeout=60.0):
        # One `step 1` command advances a whole checkpoint, i.e. `--stride` GUEST
        # frames on both sides, and it is bounded by this single recv timeout. The
        # hardcoded 5 s killed a full-playthrough run at --stride 300 (measured
        # 2026-12-05): ~300 guest frames of the all-LLE reference exceeds 5 s with
        # nothing hung, so the tool reported a TimeoutError instead of a result.
        # Env-tunable so a genuinely hung side is still bounded (default 60 s).
        sock_timeout = float(os.environ.get("SNESRECOMP_COSIM_SOCK_TIMEOUT", "60"))
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                s = socket.create_connection(("127.0.0.1", self.port), timeout=sock_timeout)
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.sock = s
                self.buf = b""
                return
            except OSError:
                if self.proc and self.proc.poll() is not None:
                    die(f"{self.name}: process exited (code {self.proc.returncode}) before connect")
                time.sleep(0.3)
        die(f"{self.name}: could not connect to port {self.port} within {timeout}s")

    def _line(self):
        while b"\n" not in self.buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                die(f"{self.name}: connection closed unexpectedly")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return line.decode(errors="replace").strip()

    def cmd(self, line):
        self.sock.sendall((line + "\n").encode())
        return self._line()

    def cmd_multi(self, line, end):
        self.sock.sendall((line + "\n").encode())
        out = []
        while True:
            l = self._line()
            if l == end:
                break
            out.append(l)
        return out

    def close(self):
        try:
            if self.sock:
                self.sock.close()
        except OSError:
            pass
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


def die(msg):
    print(f"FATAL: {msg}", file=sys.stderr)
    sys.exit(2)


def kv(line):
    """Parse 'k=v k=v ...' into a dict. Tolerates a leading bare word."""
    d = {}
    for tok in line.split():
        if "=" in tok:
            k, v = tok.split("=", 1)
            d[k] = v
    return d


def step_chain(side):
    """Advance one checkpoint; return (cp:int, chain:str, mcyc:int). Fatal if
    unparseable (the PSX lesson: a None==None compare makes the tool silently
    blind). mcyc is the guest master_cycles (the ruler): the side's own `cp`
    counter restarts in a resumed process, but master_cycles does NOT — it is
    carried in the snapshot and continues from the entry frame. So `cp` can
    misalign a resumed side against a continuous one; the ruler never does."""
    r = side.cmd("step 1")
    d = kv(r)
    if "chain" not in d or "cp" not in d:
        die(f"{side.name}: unparseable step reply {r!r} (tool would be BLIND)")
    try:
        mcyc = int(d.get("mcyc", "0"))
    except ValueError:
        die(f"{side.name}: non-numeric ruler in step reply {r!r}")
    return int(d["cp"]), d["chain"], mcyc


def step_subset(side, keys):
    """Advance one checkpoint; return (cp, signature, mcyc). Lets a
    variable-under-test experiment ignore subsystems KNOWN to differ (e.g. the
    APU when comparing synthetic-vs-accurate pacing) and halt only when the
    difference reaches the compared subsystems (e.g. cpu/ram = game behaviour).
    Returns the ruler (master_cycles) alongside, for the same reason as above."""
    r = side.cmd("step 1")
    d = kv(r)
    if "cp" not in d:
        die(f"{side.name}: unparseable step reply {r!r}")
    try:
        mcyc = int(d.get("mcyc", "0"))
    except ValueError:
        die(f"{side.name}: non-numeric ruler in step reply {r!r}")
    s = kv(side.cmd("sub"))
    sig = "|".join(s.get(k, "?") for k in keys)
    if "?" in sig.split("|"):
        die(f"{side.name}: sub missing a compared key {keys}: {s}")
    return int(d["cp"]), sig, mcyc


def _host_path(p):
    """MSYS python cwd is POSIX (/f/...); the guest exe's fopen needs F:/..."""
    p = os.path.abspath(p).replace("\\", "/")
    parts = p.split("/")
    if p.startswith("/") and len(parts) > 2 and len(parts[1]) == 1:
        return parts[1].upper() + ":/" + "/".join(parts[2:])
    return p


def parse_ram_mask(spec):
    """'0x02FF,0x1F00-0x1F0F' -> (offsets: set[int], ranges: list[tuple[int,int]]).

    ranges preserves the operator's order; a single byte token becomes (x, x).
    offsets keeps its historical meaning (membership only); ranges feeds the
    absorption ledger so range identity cannot drift from what is applied."""
    offsets, ranges = set(), []
    for tok in spec.split(","):
        tok = tok.strip()
        if not tok:
            continue
        if "-" in tok:
            lo, hi = tok.split("-", 1)
            lo, hi = int(lo, 0), int(hi, 0)
        else:
            lo = hi = int(tok, 0)
        offsets.update(range(lo, hi + 1))
        ranges.append((lo, hi))
    return offsets, ranges


class MaskLedger:
    """Pure accounting over diffs the mask has ALREADY byte-verified. No host
    I/O, no extra dumpram, no control-flow effect: ran with --ram-mask it can
    only add `mask-absorbed:` lines to the log. Each masked range is a row;
    a diff offset increments the first row containing it (operator order)."""

    def __init__(self, ranges, stride, from_boot=True):
        self.stride = stride
        # cp x stride only names an absolute guest frame when cp 0 IS frame 0.
        # A --a-load-state run enters mid-movie, so its cp-relative frame would
        # be a confident wrong number; there the ruler is the only frame datum.
        self.from_boot = from_boot
        self.rows = [dict(lo=lo, hi=hi, compared=hi - lo + 1, absorbed=0,
                          first_cp=None, first_ruler=None) for lo, hi in ranges]

    def record(self, cp, ruler, diffs):
        """Count byte-occurrences of an already-masked divergence. `cp` is the
        checkpoint index, `ruler` the guest master_cycles; both are exactly the
        values the mask path already had in hand. First absorption wins: first_*
        are set only once, so they name the EARLIEST absorbing checkpoint."""
        for o in diffs:
            for r in self.rows:
                if r["lo"] <= o <= r["hi"]:
                    r["absorbed"] += 1
                    if r["first_cp"] is None:
                        r["first_cp"], r["first_ruler"] = cp, ruler
                    break

    def total(self):
        return sum(r["absorbed"] for r in self.rows)

    def report(self, masked_checkpoints=0, out=sys.stdout):
        """One line per range plus a TOTAL line (run end and every halt).
        `masked_checkpoints` is len(masked_cps), so TOTAL and the existing
        summary cross-check each other. first-frame = first_cp * stride, which
        is an absolute guest frame ONLY for a from-boot run; on a resumed one it
        prints n/a and the ruler carries the position."""
        for r in self.rows:
            lo_s = f"0x{r['lo']:04X}"
            range_s = lo_s if r["lo"] == r["hi"] else f"{lo_s}-0x{r['hi']:04X}"
            if r["first_cp"] is None:
                first = "first-frame=- (first-cp=- ruler=-)"
            else:
                ff = (str(r["first_cp"] * self.stride) if self.from_boot
                      else "n/a(resumed; see ruler)")
                first = (f"first-frame={ff} "
                         f"(first-cp={r['first_cp']} ruler={r['first_ruler']})")
            print(f"mask-absorbed: {range_s} compared={r['compared']} "
                  f"absorbed={r['absorbed']} {first}", file=out)
        print(f"mask-absorbed: TOTAL absorbed={self.total()} "
              f"over {masked_checkpoints} masked checkpoint(s)", file=out)


def _build_mask_ledger(ram_mask, mask_ranges, stride, from_boot=True):
    """The ledger exists only when a mask is in force (None mask -> None ->
    no `mask-absorbed:` lines ever, log byte-identical to pre-ledger runs).
    SNES_COSIM_MASK_LEDGER=0 is the counter-off switch for verification."""
    if not ram_mask:
        return None
    if os.environ.get("SNES_COSIM_MASK_LEDGER", "1") == "0":
        return None
    return MaskLedger(mask_ranges, stride, from_boot)


def ram_divergence_masked(a, b, keys, siga, sigb, mask):
    """True iff the divergence is confined to `ram` AND a byte-level dumpram
    diff shows every differing WRAM offset inside `mask`. Never a blind
    waiver: the byte diff is re-verified on every occurrence. Returns
    (masked: bool, diff_offsets: list)."""
    split = [k for k, va, vb in zip(keys, siga.split("|"), sigb.split("|"))
             if va != vb]
    if split != ["ram"]:
        return False, []
    pa = _host_path("cosim_maskchk_A.bin")
    pb = _host_path("cosim_maskchk_B.bin")
    ra = a.cmd(f"dumpram {pa}")
    rb = b.cmd(f"dumpram {pb}")
    if not (ra.startswith("ok") and rb.startswith("ok")):
        return False, []
    da = open("cosim_maskchk_A.bin", "rb").read()
    db = open("cosim_maskchk_B.bin", "rb").read()
    diffs = [i for i in range(min(len(da), len(db))) if da[i] != db[i]]
    return (len(diffs) > 0 and all(i in mask for i in diffs)), diffs


def capture_first_mismatch(a, b, cp, mcyc, out):
    """Capture the per-subsystem hash table at the FIRST mismatch of an
    episode — before any grace stepping — so the subsystem identity is not read
    200 checkpoints late (the decision checkpoint's table describes the
    divergence only by luck of reconvergence). The one `sub` query pair is
    cheap; no cpu/dev/window dump. Returns (split, first_table) where split is
    the compared subsystems that differ and first_table is the raw dict pair,
    persisted for the run. `out` is the optional file handle (None to skip).
    `cp` is the checkpoint index (the episode key); `mcyc` is the guest ruler
    (master_cycles). They are distinct — `cp` restarts on resume and the ruler
    does not — so each is named for what it is and neither field carries the
    other's value. `ruler` is never a parameter: it was the same number as
    `cp`, a mislabel that the whole change exists to forbid."""
    sa, sb = kv(a.cmd("sub")), kv(b.cmd("sub"))
    split = [s for s in SUBS if sa.get(s, "?") != sb.get(s, "?")]
    if out is not None:
        out.write(f"episode cp={cp} mcyc={mcyc} first-mismatch "
                  f"split={','.join(split) if split else '(none)'}\n")
        for s in SUBS:
            out.write(f"  {s:6} A={sa.get(s,'?')} B={sb.get(s,'?')}\n")
        out.flush()
    return split, (sa, sb)


def split_of(sa, sb, keys):
    """The compared subsystems whose per-subsystem hashes differ (full-chain
    mode passes SUBS)."""
    pool = keys if keys else SUBS
    return [k for k in pool if sa.get(k, "?") != sb.get(k, "?")]


def _print_table(a, b, cp, sa, sb, tag):
    """Print one sub-hash table with the compared subsystems that split, named
    for the checkpoint it belongs to. `cp` is the divergence checkpoint the
    table describes (never printed without it)."""
    split = [s for s in SUBS if sa.get(s, "?") != sb.get(s, "?")]
    compared = [s for s in split if s in COMPARED]
    print(f"  {tag} table (cp {cp}): compared split = {compared or '(none)'}")
    for s in SUBS:
        va, vb = sa.get(s, "?"), sb.get(s, "?")
        mark = "  " if va == vb else "<-"
        print(f"    {s:6} {va:24} {vb:24} {mark}")


def report_divergence(a, b, cp, first=None):
    # first: (first_cp, first_split, first_table) captured at the first
    # mismatch of the episode, or None when no grace stepping ran (the first
    # mismatch IS the decision checkpoint). The first-mismatch table is the
    # decisive one; the decision-checkpoint table (if it differs) is printed
    # only as persistence evidence, labelled with its own cp.
    print(f"\n=== FIRST DIVERGENCE at checkpoint {cp} ===")
    if first is not None:
        first_cp, first_split, first_table = first
        first_sa, first_sb = first_table
        print(f"  first-mismatch table at cp {first_cp} (decision cp {cp} is "
              f"{cp - first_cp} later — that table is NOT the first divergence state)")
        _print_table(a, b, first_cp, first_sa, first_sb, "first-mismatch")
        sa, sb = kv(a.cmd("sub")), kv(b.cmd("sub"))
        if (sa, sb) != (first_sa, first_sb):
            _print_table(a, b, cp, sa, sb, "decision")
    else:
        sa, sb = kv(a.cmd("sub")), kv(b.cmd("sub"))
        _print_table(a, b, cp, sa, sb, "first-mismatch")
    split = [s for s in COMPARED if sa.get(s, "?") != sb.get(s, "?")]
    print(f"  compared subsystems that split at decision cp {cp}: "
          f"{split or '(none — check ruler/pc currency)'}")
    print(f"\n  clk/label:  A cyc={sa.get('cyc')} mcyc={sa.get('mcyc')} pc={sa.get('pc')}"
          f"   B cyc={sb.get('cyc')} mcyc={sb.get('mcyc')} pc={sb.get('pc')}")
    if "cpu" in split:
        print("\n  CPU field diff:")
        print(f"    A: {a.cmd('cpu')}")
        print(f"    B: {b.cmd('cpu')}")
    if split and split != ["cpu"] and any(s in split for s in ("apu", "ppu", "dma", "sio")):
        print("\n  DEV field diff:")
        print(f"    A: {a.cmd('dev')}")
        print(f"    B: {b.cmd('dev')}")
    print("\n  window (last checkpoints, A then B):")
    for l in a.cmd_multi("window 12", "win-end"):
        print(f"    A {l}")
    for l in b.cmd_multi("window 12", "win-end"):
        print(f"    B {l}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--a-cmd"); ap.add_argument("--b-cmd")
    ap.add_argument("--divergence-report",
                    help="write every episode's first-mismatch subsystem table "
                    "to this file (one block per episode). Without it the "
                    "transient subsystem names go to stderr only, which is "
                    "lost on a long run; the table is also what a later rerun "
                    "of the same flags reproduces, so persist it.")
    ap.add_argument("--a-port", type=int, default=4500)
    ap.add_argument("--b-port", type=int, default=4501)
    ap.add_argument("--stride", type=int, default=1, help="checkpoint every N frames")
    ap.add_argument("--max", type=int, default=100000, help="max checkpoints")
    ap.add_argument("--audit", type=int, default=0, help="hash-vs-byte audit period (gate 4)")
    ap.add_argument("--inject", help="ram:ADDR:VAL or reg:NAME:VAL (gate 3), applied to B")
    ap.add_argument("--inject-at", type=int, default=0, help="inject after this checkpoint")
    ap.add_argument("--a-env", action="append", default=[], help="extra env KEY=VAL for A (repeatable)")
    ap.add_argument("--b-env", action="append", default=[], help="extra env KEY=VAL for B (repeatable)")
    ap.add_argument("--compare", help="comma list of subsystems to compare (default: full chain). "
                    "e.g. --compare cpu,ram,ppu,dma,cart ignores apu/dsp/spc/sio "
                    "(the known variable-under-test) and halts when it reaches game state")
    ap.add_argument("--transient-grace", type=int, default=0,
                    help="on a divergence, step up to K more checkpoints; if the "
                    "per-checkpoint hashes match again, log it as TRANSIENT and "
                    "continue instead of halting. For cross-execution-model gates "
                    "(bounced vs interpreted) where cycle-model skew can shift a "
                    "boot poll by one frame and leave dead-state residue (stack "
                    "bytes above S) that reconverges. Only meaningful with "
                    "--compare (per-checkpoint subset hashes; the full chain "
                    "accumulates history and never reconverges). Localize any "
                    "reported transient once with the dumpram command before "
                    "trusting it. 0 = halt on first divergence (default).")
    ap.add_argument("--ram-mask",
                    help="comma list of WRAM offsets/ranges (hex ok: 0x02FF, "
                    "0x1F00-0x1F0F) asserted DEAD (e.g. interrupt-push residue "
                    "above a returned stack pointer, whose PB byte differs "
                    "between execution models with coarse PB currency). When a "
                    "divergence's split is EXACTLY {ram}, both sides are "
                    "dumpram'd and byte-diffed; only if EVERY differing offset "
                    "is inside the mask is it logged MASKED and the run "
                    "continues — verified per occurrence, never a blind "
                    "waiver. Requires --compare (needs per-key sigs).")
    ap.add_argument("--a-load-state",
                    help="on launch, load this save state on A before its first "
                    "frame, so the comparison starts partway through the movie. "
                    "The entry snapshot is produced by the host's own "
                    "--save-state-at/--save-state-path (typed in the host command "
                    "line, not a coordinator flag); the coordinator only passes "
                    "--load-state to each side. The resumed side's own `cp` "
                    "counter restarts at 0; the comparison keys on the guest "
                    "ruler (master_cycles) which the snapshot carries, so a "
                    "resumed side stays aligned with a continuous one. The two "
                    "sides' entry rulers are asserted equal at first step (see "
                    "--allow-ruler-skew), so a wrong snapshot path cannot pass "
                    "as a guest bug.")
    ap.add_argument("--b-load-state",
                    help="as --a-load-state, for B.")
    ap.add_argument("--allow-ruler-skew", action="store_true",
                    help="allow the two sides to start at different guest "
                    "master-cycles (entry ruler). Off by default: the pair "
                    "MUST be at the same guest frame or the comparison "
                    "compares different frames forever, and a certain cp-1 "
                    "mismatch that reads exactly like a guest bug is the "
                    "result. Only set this when you mean to measure the "
                    "skew itself (e.g. a side intentionally not yet resumed).")
    args = ap.parse_args()
    keys = args.compare.split(",") if args.compare else None

    a = Side("A", args.a_port, args.a_cmd, args.stride, args.audit, args.a_env,
             load_state=args.a_load_state)
    b = Side("B", args.b_port, args.b_cmd, args.stride, args.audit, args.b_env,
             load_state=args.b_load_state)
    a.connect(); b.connect()
    print(f"connected: A:{args.a_port} B:{args.b_port}  stride={args.stride} frames")

    if keys:
        print(f"comparing ONLY subsystems: {keys}")
    injected = args.inject is None
    transients = []
    masked_cps = []
    ram_mask, mask_ranges = parse_ram_mask(args.ram_mask) if args.ram_mask else (None, [])
    if ram_mask and not keys:
        die("--ram-mask requires --compare (per-key signatures)")
    ledger = _build_mask_ledger(ram_mask, mask_ranges, args.stride,
                                from_boot=not (args.a_load_state or args.b_load_state))
    # Divergence episode report: every episode's first-mismatch table,
    # persisted so a long run leaves a record that stderr does not.
    div_report = None
    if args.divergence_report:
        div_report = open(args.divergence_report, "w")
    t0 = time.time()
    i = 0
    # The ruler is the comparison key. A resumed side's `cp` restarts at 0
    # (it counts checkpoints in the process), so keying the match on `cp`
    # would misalign a mid-movie pair against a continuous one. master_cycles
    # lives in the snapshot and continues from the entry frame, so the two
    # sides' rulers stay on the same clock — the key never drifts.
    ruler_a = ruler_b = None
    while i < args.max:
        i += 1
        if keys:
            cpa, cha, ma = step_subset(a, keys); cpb, chb, mb = step_subset(b, keys)
        else:
            cpa, cha, ma = step_chain(a); cpb, chb, mb = step_chain(b)
        if ruler_a is None:
            ruler_a, ruler_b = ma, mb
            if args.a_load_state or args.b_load_state:
                print(f"mid-movie entry: A entry ruler={ruler_a} B entry ruler={ruler_b}"
                      + (" (A resumed)" if args.a_load_state else "")
                      + (" (B resumed)" if args.b_load_state else ""))
            if ruler_a != ruler_b and not args.allow_ruler_skew:
                die(f"entry ruler mismatch: A={ruler_a} ({args.a_load_state}) "
                    f"vs B={ruler_b} ({args.b_load_state}). The two sides are not "
                    f"at the same guest frame — the comparison would compare "
                    f"different frames forever. This is almost always a wrong "
                    f"snapshot path, a snapshot for the wrong frame, or a "
                    f"load that silently failed. If you really want to measure "
                    f"the skew, pass --allow-ruler-skew.")
            print(f"stitching on ruler: A entry mcyc={ruler_a} B entry mcyc={ruler_b}"
                  + ("  (entry rulers equal)")
                  + (" (A's cp restarts at 0 on resume; the ruler does not)"
                     if (args.a_load_state or args.b_load_state) else ""))
        # Ruler drift means the two sides are not at the same guest frame —
        # a real divergence, not a harness artifact. The chain hash already
        # folds the ruler, so the match check below catches it too.
        if cpa != cpb:
            print(f"cp index skew: A={cpa} B={cpb} (harness bug — should never happen)")
        if not injected and cpa >= args.inject_at:
            kind, addr, val = args.inject.split(":")
            r = b.cmd(f"inject {kind} {addr} {val}")
            print(f"injected {args.inject} into B at cp {cpa}: {r}")
            injected = True
        if cha != chb:
            if ram_mask:
                ok_mask, offs = ram_divergence_masked(a, b, keys, cha, chb, ram_mask)
                if ok_mask:
                    masked_cps.append(cpa)
                    if ledger is not None:
                        ledger.record(cpa, ma, offs)
                    if len(masked_cps) <= 8 or len(masked_cps) % 500 == 0:
                        print(f"  MASKED ram divergence at cp {cpa} "
                              f"(bytes: {['0x%04X' % o for o in offs]}, "
                              f"occurrence #{len(masked_cps)})")
                    continue
            first_cp, first_mcyc = cpa, ma
            first_split, first_table = capture_first_mismatch(
                a, b, first_cp, first_mcyc, div_report)
            first = (first_cp, first_split, first_table)
            reconverged = False
            for g in range(1, args.transient_grace + 1):
                if i >= args.max:
                    break
                i += 1
                if keys:
                    cpa, cha, ma = step_subset(a, keys); cpb, chb, mb = step_subset(b, keys)
                else:
                    cpa, cha, ma = step_chain(a); cpb, chb, mb = step_chain(b)
                masked_now = False
                if cha != chb and ram_mask:
                    masked_now, offs = ram_divergence_masked(a, b, keys, cha, chb, ram_mask)
                if masked_now and ledger is not None:
                    ledger.record(cpa, ma, offs)
                if cha == chb or masked_now:
                    # `transients` now carries the first-mismatch split, so the
                    # summary names which subsystems flickered (the question
                    # ordering — did the compared split precede the APU-family
                    # blip — is now answerable from the log alone).
                    transients.append((first_cp, g, first_split))
                    print(f"  TRANSIENT divergence at cp {first_cp} (ruler {first_mcyc}) — "
                          f"split {first_split or '(ruler-only)'} — "
                          f"reconverged after {g} checkpoint(s)")
                    reconverged = True
                    break
            if not reconverged:
                report_divergence(a, b, cpa, first=first)
                if ledger is not None:
                    ledger.report(len(masked_cps))
                print(f"\nhalted at cp {cpa} ruler {mb} after {time.time()-t0:.1f}s"
                      + (f" (first divergence at cp {first_cp}, no reconvergence "
                         f"within grace {args.transient_grace})"
                         if args.transient_grace else ""))
                a.close(); b.close()
                if div_report is not None:
                    div_report.close()
                return 1
        if i % 200 == 0:
            print(f"  cp {cpa} ruler {ma} chain match ({time.time()-t0:.0f}s)")
    notes = []
    if transients:
        # Group by the first-mismatch split so the ordering question is visible
        # in the summary line: which subsystems flickered, and how often.
        by_split = {}
        for cp, g, split in transients:
            by_split.setdefault(",".join(split) or "(ruler-only)", []).append((cp, g))
        notes.append(f"{len(transients)} transient(s) grouped by first-mismatch split: "
                     + "; ".join(f"[{name}] x{len(v)} cps {[c for c, _ in v]}"
                                 for name, v in by_split.items()))
    if masked_cps:
        note = (f"{len(masked_cps)} MASKED ram divergence(s) "
                f"(byte-verified within --ram-mask each time)")
        if ledger is not None:
            note += f", {ledger.total()} byte-occurrence(s) absorbed"
        notes.append(note)
    if ledger is not None:
        ledger.report(len(masked_cps))
    if notes:
        print(f"no UNMASKED PERSISTENT divergence in {args.max} checkpoints "
              f"({time.time()-t0:.0f}s); " + "; ".join(notes) + " — GATE PASS")
    else:
        print(f"no divergence in {args.max} checkpoints ({time.time()-t0:.0f}s) — GATE PASS")
    a.close(); b.close()
    if div_report is not None:
        div_report.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
