"""Keeps the Moshi server from outliving its use.

Moshi holds about 20 GB. On 2026-12-21 a start test booted the web backend, the backend
started Moshi on its own, and Moshi stayed up for four days after the backend was stopped.

``supervise`` gives every Moshi process two limits:

* it ends when the process that started it ends, also after a hard kill;
* it ends after ``KYUTAI_MOSHI_IDLE_MINUTES`` (default 30, 0 = never) without a client.
"""

from __future__ import annotations

import atexit
import logging
import os
import subprocess
import threading
import time
import urllib.parse

import psutil

logger = logging.getLogger(__name__)

DEFAULT_IDLE_MINUTES = 30.0
_CHECK_SECONDS = 30.0

_job_lock = threading.Lock()
_job_handle: int | None = None  # never closed on purpose: Windows closes it when we exit


def idle_minutes() -> float:
    raw = os.environ.get("KYUTAI_MOSHI_IDLE_MINUTES", "").strip()
    try:
        return max(0.0, float(raw)) if raw else DEFAULT_IDLE_MINUTES
    except ValueError:
        logger.warning("KYUTAI_MOSHI_IDLE_MINUTES=%r is not a number, using %s", raw, DEFAULT_IDLE_MINUTES)
        return DEFAULT_IDLE_MINUTES


def stop_process(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()


def _add_to_kill_on_close_job(proc: subprocess.Popen[str]) -> None:
    """Windows ends every process in the job when our handle to it closes."""
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("Basic", BasicLimits),
            ("IoCounters", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]

    global _job_handle
    with _job_lock:
        if _job_handle is None:
            job = kernel32.CreateJobObjectW(None, None)
            if not job:
                raise ctypes.WinError(ctypes.get_last_error())
            limits = ExtendedLimits()
            limits.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                raise ctypes.WinError(ctypes.get_last_error())
            _job_handle = job
        if not kernel32.AssignProcessToJobObject(_job_handle, int(proc._handle)):  # type: ignore[attr-defined]
            raise ctypes.WinError(ctypes.get_last_error())


def has_client(port: int) -> bool:
    """True if a process other than this one is connected to ``port``.

    Our own connections are health probes, not use.
    """
    established = [c for c in psutil.net_connections(kind="tcp") if c.status == psutil.CONN_ESTABLISHED and c.raddr]
    own_ports = {c.laddr.port for c in established if c.pid == os.getpid()}
    return any(c.laddr.port == port and c.raddr.port not in own_ports for c in established)


def _stop_when_idle(proc: subprocess.Popen[str], port: int, minutes: float, check_seconds: float) -> None:
    last_used = time.monotonic()
    while proc.poll() is None:
        time.sleep(check_seconds)
        try:
            in_use = has_client(port)
        except (psutil.Error, OSError):
            logger.exception("Cannot tell whether Moshi is in use, leaving it running")
            in_use = True
        if in_use:
            last_used = time.monotonic()
        elif time.monotonic() - last_used >= minutes * 60:
            logger.warning("Stopping Moshi: no client for %g minutes", minutes)
            stop_process(proc)
            return


def supervise(proc: subprocess.Popen[str], http_url: str, *, check_seconds: float = _CHECK_SECONDS) -> None:
    """Call right after starting Moshi."""
    atexit.register(stop_process, proc)
    if os.name == "nt":
        try:
            _add_to_kill_on_close_job(proc)
        except OSError:
            logger.exception("Moshi will not be stopped if this process is killed")
    minutes = idle_minutes()
    if minutes > 0:
        port = urllib.parse.urlparse(http_url).port or 8998
        threading.Thread(
            target=_stop_when_idle, args=(proc, port, minutes, check_seconds), name="moshi-idle-stop", daemon=True
        ).start()
