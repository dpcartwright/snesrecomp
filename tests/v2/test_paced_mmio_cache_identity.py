"""paced_mmio must reach the generation cache identity: on changes it, "off" leaves it alone.

The option replaced the SNESRECOMP_PACED_MMIO environment switch, which no cache key could see:
changing it reused stale generated C. These pin both keys the generator consults.
"""
import pathlib
import sys
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "recompiler"))

from tools.v2_emit import _analysis_input_digest  # noqa: E402
from v2.program_emit import _bank_cache_key  # noqa: E402

_ANALYSIS = dict(rom=b"\x00" * 0x8000, generator_digest="g", config_digest="c",
                 additional_roots=(), force_lle=(), cfg_roots=True, analysis_backend="native",
                 enable_hle=True, max_insns=4096, max_nodes=100_000,
                 shard_threshold_bytes=4 << 20, shard_pc_span=0x800,
                 instruction_blocks=True, region_paced=True)

_MANIFEST = SimpleNamespace(nodes={}, exit_modes={}, exit_mode_sets={})


def _bank_key(**extra):
    return _bank_cache_key(0xC0, _MANIFEST, "r", "g", "c", {}, {}, True, {}, 4 << 20, 0x800,
                           None, True, True, False, **extra)


def test_analysis_digest_changes_only_when_paced_mmio_is_on():
    before = _analysis_input_digest(**_ANALYSIS)
    assert _analysis_input_digest(**_ANALYSIS, paced_mmio="off") == before
    assert _analysis_input_digest(**_ANALYSIS, paced_mmio="writes") != before


def test_bank_cache_key_changes_only_when_paced_mmio_is_on():
    before = _bank_key()
    assert _bank_key(paced_mmio="off") == before
    assert _bank_key(paced_mmio="writes") != before
