"""The engine-owned command line (runner/src/host_args.c).

Compiles tests/host/host_args_test.c against the unit and runs it. Missing
toolchain resolves to SKIPPED rather than absent, as for the host clock.
"""
import os
import pathlib
import shutil
import subprocess
import tempfile

REPO = pathlib.Path(__file__).resolve().parents[2]
SRC = REPO / 'runner' / 'src'
TEST = REPO / 'tests' / 'host' / 'host_args_test.c'

# The unit pulls in tier2_capture.c, which reaches the digest through
# runner/src/sha256.c -- a two-line delegation to the shared mod core, whose
# rmod_sha256_bytes lives in that core's runtime.cpp. So the core's headers
# and its three sources are needed to compile and link this build at all;
# that is the same set tests/run_c_tests.sh hands to the mod-runtime cases.
# The core is linked, never stubbed -- the capture unit is the thing that
# actually computes the digest, so this build must exercise the real one.
CORE_INCLUDE = REPO / 'external/shared-cores/recomp-mod-core/include'
CORE_SRC = REPO / 'external/shared-cores/recomp-mod-core/src'
MOD_CORE = [CORE_SRC / 'runtime.cpp', CORE_SRC / 'rmod_crc32.c', CORE_SRC / 'rmod_sha256.c']


def _skip(reason: str) -> None:
    print(f"    SKIPPED: {reason}")


def test_host_args_contract():
    """Compile and run the C test; a non-zero exit is this test failing.

    gnu11, not c11: host_paths.c uses readlink(), which strict ISO C hides.

    Two front-ends: the mod core's runtime.cpp must be compiled as C++, while
    every C unit here -- including this test file, whose `char *argv[]`
    top-level signature cc1plus rejects -- must stay under gcc with the
    -Werror flags the harness asserts. So each source becomes an object with
    the front-end that accepts it, and the C++ driver links them all. The
    object list, not one mixed invocation, is what keeps -std=gnu11 and
    -std=gnu++17 from ever reaching the wrong front-end.
    """
    assert TEST.is_file(), f"missing test: {TEST}"
    cc = shutil.which('gcc') or shutil.which('cc') or shutil.which('clang')
    cxx = shutil.which('g++') or shutil.which('clang++')
    if cc is None or cxx is None or os.name == 'nt':
        _skip("no C/C++ compiler pair on PATH")
        return
    with tempfile.TemporaryDirectory() as tmp:
        exe = pathlib.Path(tmp) / 'host_args_test'
        units = [TEST, SRC / 'host_args.c', SRC / 'host_paths.c',
                 SRC / 'snes' / 'tier2_capture.c', SRC / 'sha256.c',
                 CORE_SRC / 'rmod_crc32.c', CORE_SRC / 'rmod_sha256.c']
        objects = []
        for index, source in enumerate(units):
            obj = pathlib.Path(tmp) / f'host_args_{index}.o'
            build = subprocess.run(
                [cc, '-std=gnu11', '-O1', '-UNDEBUG', '-Wall', '-Wextra', '-Werror',
                 '-I', str(SRC), '-I', str(CORE_INCLUDE), '-c', str(source), '-o', str(obj)],
                capture_output=True, text=True, timeout=300)
            if build.returncode != 0:
                raise AssertionError(
                    f"host_args_test failed to build {source.name}:\n{build.stderr[-2000:]}")
            objects.append(obj)
        core_obj = pathlib.Path(tmp) / 'host_args_core.o'
        build = subprocess.run(
            [cxx, '-std=gnu++17', '-O1', '-UNDEBUG', '-I', str(CORE_INCLUDE),
             '-c', str(CORE_SRC / 'runtime.cpp'), '-o', str(core_obj)],
            capture_output=True, text=True, timeout=300)
        if build.returncode != 0:
            raise AssertionError(
                f"host_args_test failed to build runtime.cpp:\n{build.stderr[-2000:]}")
        link = subprocess.run(
            [cxx, *map(str, objects), str(core_obj), '-o', str(exe), '-lstdc++', '-lm'],
            capture_output=True, text=True, timeout=300)
        if link.returncode != 0:
            raise AssertionError(
                f"host_args_test failed to link:\n{link.stdout + link.stderr}")
        run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=300)
        if run.returncode != 0:
            raise AssertionError(
                f"host_args_test exited {run.returncode}\n{run.stdout[-2000:]}\n{run.stderr[-2000:]}")
