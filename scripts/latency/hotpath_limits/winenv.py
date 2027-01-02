"""Windows process setup for the hot-path limit measurements (no installs, no system settings).

Pins the process (or the calling thread) to one logical processor, sets the
process priority class, finds which logical processors are P cores, and says
whether a foreground game is running (measurements taken then do not count).
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import subprocess

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.GetCurrentProcess.restype = wt.HANDLE
_k32.GetCurrentThread.restype = wt.HANDLE
_k32.SetProcessAffinityMask.argtypes = [wt.HANDLE, ctypes.c_size_t]
_k32.SetThreadAffinityMask.argtypes = [wt.HANDLE, ctypes.c_size_t]
_k32.SetThreadAffinityMask.restype = ctypes.c_size_t
_k32.SetPriorityClass.argtypes = [wt.HANDLE, wt.DWORD]
_k32.GetLogicalProcessorInformationEx.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(wt.DWORD)]

BELOW_NORMAL = 0x4000
NORMAL = 0x20
GAMES = ("RDR2.exe",)


def set_priority(cls: int) -> None:
    if not _k32.SetPriorityClass(_k32.GetCurrentProcess(), cls):
        raise OSError(ctypes.get_last_error(), "SetPriorityClass")


def pin_process(cpu: int) -> None:
    if not _k32.SetProcessAffinityMask(_k32.GetCurrentProcess(), 1 << cpu):
        raise OSError(ctypes.get_last_error(), "SetProcessAffinityMask")


def pin_thread(cpu: int) -> None:
    if not _k32.SetThreadAffinityMask(_k32.GetCurrentThread(), 1 << cpu):
        raise OSError(ctypes.get_last_error(), "SetThreadAffinityMask")


def cores() -> list[tuple[int, list[int]]]:
    """(efficiency class, logical processors) per physical core; the higher class is the P core."""
    need = wt.DWORD(0)
    _k32.GetLogicalProcessorInformationEx(0, None, ctypes.byref(need))
    buf = ctypes.create_string_buffer(need.value)
    if not _k32.GetLogicalProcessorInformationEx(0, buf, ctypes.byref(need)):
        raise OSError(ctypes.get_last_error(), "GetLogicalProcessorInformationEx")
    out = []
    off = 0
    raw = buf.raw
    while off < need.value:
        size = int.from_bytes(raw[off + 4 : off + 8], "little")
        eff = raw[off + 9]
        group_count = int.from_bytes(raw[off + 30 : off + 32], "little")
        cpus = []
        for g in range(group_count):
            base = off + 32 + g * 16
            mask = int.from_bytes(raw[base : base + 8], "little")
            cpus += [i for i in range(64) if mask >> i & 1]
        out.append((eff, cpus))
        off += size
    return out


def p_cores() -> list[list[int]]:
    cs = cores()
    top = max(e for e, _ in cs)
    return [c for e, c in cs if e == top]


def e_cores() -> list[list[int]]:
    cs = cores()
    top = max(e for e, _ in cs)
    return [c for e, c in cs if e != top]


def running_games() -> list[str]:
    out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, errors="replace").stdout
    names = {line.split(",")[0].strip('"').lower() for line in out.splitlines() if line}
    return [g for g in GAMES if g.lower() in names]


def setup(cpu: int | None = None) -> dict:
    """Pin to cpu (default: the second thread-free P core) and pick the priority the brief allows."""
    games = running_games()
    set_priority(BELOW_NORMAL if games else NORMAL)
    if cpu is None:
        cpu = p_cores()[2][0]
    pin_process(cpu)
    return {"cpu": cpu, "games": games, "priority": "below_normal" if games else "normal", "pid": os.getpid()}


if __name__ == "__main__":
    print("P cores:", p_cores())
    print("E cores:", e_cores())
    print("games:", running_games())


class _PMC(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD),
        ("PageFaultCount", wt.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def peak_mib() -> dict:
    pmc = _PMC()
    pmc.cb = ctypes.sizeof(pmc)
    psapi = ctypes.WinDLL("psapi")
    psapi.GetProcessMemoryInfo.argtypes = [wt.HANDLE, ctypes.POINTER(_PMC), wt.DWORD]
    psapi.GetProcessMemoryInfo(_k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
    return {"peak_ws_mib": pmc.PeakWorkingSetSize >> 20, "peak_commit_mib": pmc.PeakPagefileUsage >> 20}
