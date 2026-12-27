"""Masked-range absorption ledger for the co-sim coordinator.

Covers docs/research/47: the `mask-absorbed:` counter must (a) count only
differences the --ram-mask path actually absorbed, per masked range, (b) name
the EARLIEST absorbing checkpoint, (c) never touch the mask verdict or issue
any host I/O, and (d) stay silent in full when no --ram-mask is given. No
guest, no compile: fabricated 128 KiB RAM blobs drive `ram_divergence_masked`
through stub sides whose `cmd` only fulfills the exact dumpram pair the
coordinator already issues today.
"""
import importlib.util
import io
import os
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
spec = importlib.util.spec_from_file_location("snes_cosim", TOOLS / "snes_cosim.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

RAM_SIZE = 0x20000  # 128 KiB; the ram sub-hash always covers this (cosim_state.c:120)

KEY_A = "c1|r1|a1"  # cpu,ram,apu signatures -> ram-only split
KEY_B = "c1|r2|a1"


class _StubSide:
    """A Side whose cmd() only serves the dumpram pair (writes the fabricated
    blob to the path the coordinator hands it) and records every command it
    was sent. Anything else fails loudly so a new host command in the mask
    path trips a test instead of being silently tolerated."""

    def __init__(self, blob):
        self.blob = blob
        self.calls = []

    def cmd(self, line):
        self.calls.append(line)
        if line.startswith("dumpram "):
            path = line.split(" ", 1)[1]
            Path(path).write_bytes(self.blob)
            return "ok " + path
        raise AssertionError(f"unexpected host command on the mask path: {line!r}")


def _blobs(diff_offsets):
    """Two 128 KiB blobs differing exactly at diff_offsets (B flips each)."""
    a = bytearray(RAM_SIZE)
    b = bytearray(RAM_SIZE)
    for o in diff_offsets:
        b[o] = 0xFF
    return bytes(a), bytes(b)


def _ledger(spec, stride=1):
    return module.MaskLedger(module.parse_ram_mask(spec)[1], stride)


def _report_lines(ledger, masked_checkpoints=0):
    buf = io.StringIO()
    ledger.report(masked_checkpoints, out=buf)
    return buf.getvalue().splitlines()


def test_parse_ram_mask_keeps_ranges_alongside_offsets():
    offsets, ranges = module.parse_ram_mask("0x02FF,0x1F00-0x1F0F")
    assert offsets == set([0x02FF] + list(range(0x1F00, 0x1F10)))
    assert ranges == [(0x02FF, 0x02FF), (0x1F00, 0x1F0F)]  # operator order, single byte -> (x, x)
    # ranges and offsets describe the same bytes: range identity cannot drift.
    assert set().union(*(range(lo, hi + 1) for lo, hi in ranges)) == offsets


def test_diff_inside_mask_is_absorbed_and_verdict_unchanged(tmp_path, monkeypatch):
    """A difference inside a masked range: the mask verdict stays True (the run
    continues) and the ledger counts it. The verdict is ram_divergence_masked's
    return value, which the ledger cannot influence — it only records."""
    monkeypatch.chdir(tmp_path)
    keys = ["cpu", "ram", "apu"]
    a_stub = _StubSide(_blobs([0x0630, 0x0631])[0])
    b_stub = _StubSide(_blobs([0x0630, 0x0631])[1])
    offsets = module.parse_ram_mask("0x0630-0x0632")[0]
    ok_mask, diffs = module.ram_divergence_masked(a_stub, b_stub, keys, KEY_A, KEY_B, offsets)
    assert ok_mask is True and sorted(diffs) == [0x0630, 0x0631]
    assert len(a_stub.calls) == len(b_stub.calls) == 1  # exactly the pre-existing dumpram pair

    ledger = _ledger("0x0630-0x0632")
    ledger.record(5, 500, diffs)
    assert ledger.rows[0]["absorbed"] == 2
    assert ledger.total() == 2


def test_diff_outside_every_range_leaves_absorbed_zero(tmp_path, monkeypatch):
    """Anti-vacuity: an out-of-mask byte is NOT absorbed. The mask path returns
    False (so the coordinator halts and never records), and even a stray record
    call matches no row — a counter that counted everything would fail here."""
    monkeypatch.chdir(tmp_path)
    keys = ["cpu", "ram", "apu"]
    a_stub = _StubSide(_blobs([0x6000])[0])
    b_stub = _StubSide(_blobs([0x6000])[1])
    offsets = module.parse_ram_mask("0x0630-0x0632,0xF230-0xF232")[0]
    ok_mask, diffs = module.ram_divergence_masked(a_stub, b_stub, keys, KEY_A, KEY_B, offsets)
    assert ok_mask is False and diffs == [0x6000]

    ledger = _ledger("0x0630-0x0632,0xF230-0xF232")
    ledger.record(7, 700, diffs)  # what a buggy caller would feed it
    assert ledger.total() == 0
    for row in ledger.rows:
        assert row["absorbed"] == 0 and row["first_cp"] is None


def test_first_frame_is_earliest_absorbing_checkpoint_not_last():
    ledger = _ledger("0x0630-0x0632", stride=200)
    ledger.record(5, 5000, [0x0630])     # earlier absorption
    ledger.record(20, 20000, [0x0631])   # later absorption must not overwrite
    row = ledger.rows[0]
    assert row["absorbed"] == 2
    assert row["first_cp"] == 5 and row["first_ruler"] == 5000
    lines = _report_lines(ledger, masked_checkpoints=2)
    assert "first-frame=1000 (first-cp=5 ruler=5000)" in lines[0]  # 5*200, not 20*200


def test_two_masked_ranges_tallied_independently():
    """A single flat counter would pass the first tests; a per-range ledger must
    keep the two ranges separate, including when a checkpoint hits both."""
    ledger = _ledger("0x0630-0x0632,0xF230-0xF232")
    ledger.record(1, 100, [0x0630, 0x0631])            # only range 0
    assert [r["absorbed"] for r in ledger.rows] == [2, 0]
    ledger.record(2, 200, [0x0630, 0xF230, 0xF231])    # both ranges
    assert [r["absorbed"] for r in ledger.rows] == [3, 2]
    assert ledger.total() == 5
    lines = _report_lines(ledger, masked_checkpoints=2)
    assert lines[0].startswith("mask-absorbed: 0x0630-0x0632 compared=3 absorbed=3 ")
    assert lines[1].startswith("mask-absorbed: 0xF230-0xF232 compared=3 absorbed=2 ")
    assert lines[2] == "mask-absorbed: TOTAL absorbed=5 over 2 masked checkpoint(s)"


def test_report_format_matches_proposal_example():
    """The exact line shape from docs/research/47 (absorbed=0 shows '-', an
    absorbed range prints first-frame plus the load-state-proof ruler)."""
    ledger = _ledger("0x15D0-0x15FC,0x0630-0x0632,0xF230-0xF232", stride=1)
    lines = _report_lines(ledger, masked_checkpoints=0)
    assert lines[0] == ("mask-absorbed: 0x15D0-0x15FC compared=45 absorbed=0 "
                        "first-frame=- (first-cp=- ruler=-)")
    assert lines[1] == ("mask-absorbed: 0x0630-0x0632 compared=3 absorbed=0 "
                        "first-frame=- (first-cp=- ruler=-)")
    assert lines[2] == ("mask-absorbed: 0xF230-0xF232 compared=3 absorbed=0 "
                        "first-frame=- (first-cp=- ruler=-)")
    assert lines[3] == "mask-absorbed: TOTAL absorbed=0 over 0 masked checkpoint(s)"
    ledger.record(5191, 1856126738, [0x0630] * 100 + [0x0631] * 12 + [0x0632] * 12)
    lines = _report_lines(ledger, masked_checkpoints=252)
    assert lines[1] == ("mask-absorbed: 0x0630-0x0632 compared=3 absorbed=124 "
                        "first-frame=5191 (first-cp=5191 ruler=1856126738)")
    assert lines[3] == "mask-absorbed: TOTAL absorbed=124 over 252 masked checkpoint(s)"


def test_no_mask_emits_no_ledger_lines():
    """No --ram-mask -> ram_mask is None -> no ledger object exists -> nothing
    can print a `mask-absorbed:` line (the run log is byte-identical to a
    pre-ledger run). SNES_COSIM_MASK_LEDGER=0 is the counter-off switch."""
    assert module._build_mask_ledger(None, [], 200) is None
    assert module._build_mask_ledger(set(), [], 200) is None  # empty parse -> falsy set
    offsets, ranges = module.parse_ram_mask("0x0630-0x0632")
    ledger = module._build_mask_ledger(offsets, ranges, 200)
    assert ledger is not None
    assert ledger.stride == 200
    os.environ["SNES_COSIM_MASK_LEDGER"] = "0"
    try:
        assert module._build_mask_ledger(offsets, ranges, 200) is None
    finally:
        del os.environ["SNES_COSIM_MASK_LEDGER"]


def test_non_ram_split_issues_no_host_io_at_all():
    """A split that is not exactly {ram} returns False before any dumpram: the
    pre-existing no-I/O short-circuit, which the ledger must not disturb."""
    keys = ["cpu", "ram", "apu"]
    a_stub = _StubSide(_blobs([0x0630])[0])
    b_stub = _StubSide(_blobs([0x0630])[1])
    offsets = module.parse_ram_mask("0x0630-0x0632")[0]
    ok_mask, diffs = module.ram_divergence_masked(
        a_stub, b_stub, keys, "c1|r1|a1", "c2|r1|a1", offsets)  # cpu diverges
    assert ok_mask is False and diffs == []
    assert a_stub.calls == [] and b_stub.calls == []


def test_identical_blobs_are_not_masked(tmp_path, monkeypatch):
    """No differing byte -> no absorption candidate at all (len(diffs) > 0 is
    part of the masked verdict today; keep it)."""
    monkeypatch.chdir(tmp_path)
    keys = ["cpu", "ram", "apu"]
    blob = _blobs([])[0]
    ok_mask, diffs = module.ram_divergence_masked(
        _StubSide(blob), _StubSide(blob), keys, KEY_A, KEY_B,
        module.parse_ram_mask("0x0630-0x0632")[0])
    assert ok_mask is False and diffs == []


def test_resumed_run_does_not_print_a_bogus_absolute_frame():
    """cp x stride names an absolute guest frame only when cp 0 IS frame 0. A
    --a-load-state run enters mid-movie, so printing cp*stride there would be a
    confident wrong number - exactly the class of artifact this project has been
    burned by. The ruler is the position datum; frame prints n/a."""
    offsets, ranges = module.parse_ram_mask("0x0630-0x0632")
    resumed = module.MaskLedger(ranges, stride=200, from_boot=False)
    resumed.record(3, 240154819218, [0x0630])
    line = _report_lines(resumed, masked_checkpoints=1)[0]
    assert "first-frame=n/a(resumed; see ruler)" in line
    assert "first-cp=3" in line and "ruler=240154819218" in line
    assert "first-frame=600" not in line          # 3 x 200 is the lie
    from_boot = module.MaskLedger(ranges, stride=200)
    from_boot.record(3, 240154819218, [0x0630])
    assert "first-frame=600" in _report_lines(from_boot, masked_checkpoints=1)[0]
    # the builder threads the flag, so main() cannot forget it
    assert module._build_mask_ledger(offsets, ranges, 200, from_boot=False).from_boot is False
    assert module._build_mask_ledger(offsets, ranges, 200).from_boot is True
