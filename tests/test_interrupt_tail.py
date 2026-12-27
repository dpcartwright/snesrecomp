"""Subroutine fallback inside an interrupt must preserve the return owner."""
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]

# runner/src/sha256.c is a two-line delegation to the shared mod core (the
# real rmod_sha256_bytes lives in that core's runtime.cpp), so this build
# needs the core's headers and sources to compile and link at all -- exactly
# the three files tests/run_c_tests.sh passes for the mod-runtime cases. The
# core is linked, not stubbed, because the fixtures exercise the tier-2
# capture path, whose manifest embeds a real digest of the running image.
MOD_CORE = [
    '-I', 'external/shared-cores/recomp-mod-core/include',
    'external/shared-cores/recomp-mod-core/src/runtime.cpp',
    'external/shared-cores/recomp-mod-core/src/rmod_crc32.c',
    'external/shared-cores/recomp-mod-core/src/rmod_sha256.c',
    '-lstdc++',
]


@pytest.mark.parametrize('fixture', ['interrupt_tail_test.c', 'bridge_test.c'])
def test_interrupt_tail_ownership(tmp_path, fixture):
    cc = shutil.which('gcc') or shutil.which('cc')
    if cc is None:
        pytest.skip('C11 compiler unavailable')
    exe = tmp_path / 'bridge.exe'
    subprocess.run([
        cc, '-std=c11', '-D_POSIX_C_SOURCE=200809L', '-O1',
        '-DSNESRECOMP_TIER2_TEST=1', '-Irunner/src', '-Irunner/src/snes',
        f'tests/interp816/{fixture}', 'runner/src/snes/interp816.c',
        'runner/src/snes/interp_watch.c',
        'runner/src/snes/interp_bridge.c', 'runner/src/snes/tier2_capture.c',
        'runner/src/sha256.c', 'runner/src/snes/cx4.c', *MOD_CORE, '-lm', '-o', str(exe),
    ], cwd=ROOT, check=True, capture_output=True, text=True)
    run = subprocess.run([str(exe)], cwd=tmp_path, capture_output=True,
                         text=True)
    assert run.returncode == 0, run.stdout + run.stderr
