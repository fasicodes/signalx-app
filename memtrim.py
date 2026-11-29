"""Keeps the web process's memory (and so the Railway memory bill) low.

The site runs every background job (signal scanner, 15m/1h candle history, strategy library, news, bots) inside one
gunicorn worker with many threads. Two things made its resident memory grow far beyond what it really holds:

* glibc gives each thread that allocates its own malloc "arena" (up to 8 x CPU count of them). pandas work spread
  over many threads leaves freed memory scattered across those arenas, where it stays counted as used.
* freed memory at the top of a heap is not handed back to the OS until something asks for it.

setup() caps the arenas at 2 and stops numpy's math libraries from starting one thread per host CPU (Railway hosts
show many CPUs). It must run before pandas / numpy are imported and before any thread starts (top of main.py).
start() then calls malloc_trim(0) every MEMORY_TRIM_SEC seconds (default 60, "off" to stop), which returns the
freed pages to the OS. Neither changes any result: only where freed memory goes.

On a system without glibc (macOS, Windows, Alpine/musl) everything here does nothing.
"""

import ctypes
import ctypes.util
import os
import threading

M_ARENA_MAX = -8          # mallopt() parameter number in glibc's malloc.h
_libc = None
_started = False


def _glibc():
    global _libc
    if _libc is None:
        try:
            lib = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6")
            lib.mallopt  # noqa: B018 - only glibc has both of these
            lib.malloc_trim
            _libc = lib
        except (OSError, AttributeError, TypeError):
            _libc = False
    return _libc or None


def _arena_max():
    try:
        return max(1, int(os.environ.get("MALLOC_ARENA_MAX") or 2))
    except ValueError:
        return 2


def setup():
    """Caps malloc arenas and math-library threads. Call once, as early as possible."""
    for name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ.setdefault(name, "1")
    lib = _glibc()
    if lib is not None:
        try:
            lib.mallopt(M_ARENA_MAX, _arena_max())
        except Exception:
            pass


def trim():
    """Returns freed heap memory to the OS. -> True when malloc_trim ran."""
    lib = _glibc()
    if lib is None:
        return False
    try:
        lib.malloc_trim(0)
        return True
    except Exception:
        return False


def interval():
    raw = (os.environ.get("MEMORY_TRIM_SEC") or "60").strip().lower()
    if raw in ("0", "off", "false", "no"):
        return 0
    try:
        return max(10, int(float(raw)))
    except ValueError:
        return 60


def start():
    """Starts the background thread that trims every MEMORY_TRIM_SEC seconds (once per process)."""
    global _started
    sec = interval()
    if _started or not sec or _glibc() is None:
        return False
    _started = True
    stop = threading.Event()

    def loop():
        while not stop.wait(sec):
            trim()

    threading.Thread(target=loop, name="memtrim", daemon=True).start()
    return True


def rss_mb():
    """Resident memory of this process in MB (Linux), or None."""
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None
