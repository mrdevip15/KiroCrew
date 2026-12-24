"""``max_memory_mb`` on Windows counts COMMITTED memory, not resident.

On Linux the key is the cgroup ``MemoryMax``, which charges pages a tree has
touched. On Windows ``apply_job_limits`` sets the Job object
``JobMemoryLimit``, which counts commit charge: an untouched commit past the
limit is refused with ``ERROR_COMMITMENT_LIMIT`` while the working set stays
small, and a reserve-only allocation is not charged at all. The help text is
what an operator sizes the key from, so it must say so.

The help-text test is not Windows-gated, so every runner checks the wording.
The enforcement tests are real: a child under the real ``apply_job_limits``
calls ``VirtualAlloc`` itself, the same probe the bug report used.
"""

from __future__ import annotations

import dataclasses
import json
import subprocess
import sys
import textwrap

import pytest

from kiro_crew import platform_compat
from kiro_crew.config.sections_limits import ResourceLimitsConfig

_WINDOWS_ONLY = pytest.mark.skipif(
    not platform_compat.IS_WINDOWS, reason="Job objects are Windows-only"
)

_LIMIT_MB = 200
_ALLOC_MB = 300
_ERROR_COMMITMENT_LIMIT = 1455
_CHILD_WAIT_SECS = 60

# Waits for a go-signal (so the job is applied first), then makes one
# untouched VirtualAlloc of _ALLOC_MB and reports the result and working set.
_CHILD_SRC = textwrap.dedent("""
    import ctypes, json, sys
    from ctypes import wintypes
    sys.stdin.readline()
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.VirtualAlloc.restype = ctypes.c_void_p
    k.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD, wintypes.DWORD]
    k.GetCurrentProcess.restype = wintypes.HANDLE
    k.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    class PMC(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
            (n, ctypes.c_size_t)
            for n in ("PeakWorkingSetSize", "WorkingSetSize", "a", "b", "c", "d", "e", "f")
        ]
    flags = {"commit": 0x3000, "reserve": 0x2000}[sys.argv[1]]
    p = k.VirtualAlloc(None, int(sys.argv[2]) << 20, flags, 4)
    err = 0 if p else ctypes.get_last_error()
    m = PMC()
    m.cb = ctypes.sizeof(m)
    k.K32GetProcessMemoryInfo(k.GetCurrentProcess(), ctypes.addressof(m), m.cb)
    print(json.dumps({"ok": bool(p), "error": err, "working_set_mb": m.WorkingSetSize >> 20}))
    """)


def _max_memory_help() -> str:
    for f in dataclasses.fields(ResourceLimitsConfig):
        if f.name == "max_memory_mb":
            return f.metadata["help"]
    raise AssertionError("max_memory_mb field is missing")


def test_help_text_says_windows_counts_committed_memory() -> None:
    text = _max_memory_help()
    assert "RESIDENT memory ceiling" not in text
    windows = text[text.index("On Windows") :]
    assert "JobMemoryLimit" in windows
    assert "COMMITTED" in windows


def _alloc_under_job(mode: str, limit_mb: int) -> dict:
    child = subprocess.Popen(
        [sys.executable, "-c", _CHILD_SRC, mode, str(_ALLOC_MB)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        creationflags=platform_compat._SUBPROCESS_NO_WINDOW,
    )
    try:
        if limit_mb:
            assert platform_compat.apply_job_limits(
                child.pid, max_procs=4, max_memory_bytes=limit_mb << 20
            )
        out, _ = child.communicate("go\n", timeout=_CHILD_WAIT_SECS)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=_CHILD_WAIT_SECS)
    return json.loads(out)


@_WINDOWS_ONLY
class TestJobMemoryLimitCountsCommit:
    def test_untouched_commit_past_the_limit_is_refused(self) -> None:
        r = _alloc_under_job("commit", _LIMIT_MB)
        assert r["ok"] is False
        assert r["error"] == _ERROR_COMMITMENT_LIMIT
        # Refused while the process holds far less than the limit in RAM.
        assert r["working_set_mb"] < _LIMIT_MB

    def test_reserve_only_is_not_charged(self) -> None:
        r = _alloc_under_job("reserve", _LIMIT_MB)
        assert r["ok"] is True
        assert r["error"] == 0

    def test_the_same_commit_succeeds_without_a_job(self) -> None:
        r = _alloc_under_job("commit", 0)
        assert r["ok"] is True
