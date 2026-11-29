"""memtrim.py: the malloc arena cap, the math-library thread cap, the trim thread and its switch, and that main.py
calls setup() before pandas / numpy are imported. Run from the project root:  python tests/test_memtrim.py
"""
import os
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import memtrim  # noqa: E402

FAILS = []


def check(cond, name):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILS.append(name)


# ---- interval / switch
for raw, want in ((None, 60), ("", 60), ("off", 0), ("0", 0), ("no", 0), ("5", 10), ("120", 120), ("abc", 60)):
    if raw is None:
        os.environ.pop("MEMORY_TRIM_SEC", None)
    else:
        os.environ["MEMORY_TRIM_SEC"] = raw
    check(memtrim.interval() == want, f"MEMORY_TRIM_SEC={raw!r} -> {want}")
os.environ.pop("MEMORY_TRIM_SEC", None)

for raw, want in ((None, 2), ("4", 4), ("0", 1), ("x", 2)):
    if raw is None:
        os.environ.pop("MALLOC_ARENA_MAX", None)
    else:
        os.environ["MALLOC_ARENA_MAX"] = raw
    check(memtrim._arena_max() == want, f"MALLOC_ARENA_MAX={raw!r} -> {want}")
os.environ.pop("MALLOC_ARENA_MAX", None)

# ---- setup(): thread caps are defaults only (a value set in Railway Variables wins)
os.environ.pop("OPENBLAS_NUM_THREADS", None)
os.environ["OMP_NUM_THREADS"] = "3"
memtrim.setup()
check(os.environ.get("OPENBLAS_NUM_THREADS") == "1", "setup() caps OpenBLAS threads at 1")
check(os.environ.get("OMP_NUM_THREADS") == "3", "setup() keeps a thread count that was already set")

# ---- trim() and start() on glibc (Linux); no-ops elsewhere
glibc = memtrim._glibc() is not None
check(memtrim.trim() == glibc, "trim() runs exactly when glibc is there")
if glibc:
    blobs = [bytearray(200_000) for _ in range(500)]     # ~100 MB, then freed
    del blobs
    before = memtrim.rss_mb()
    memtrim.trim()
    after = memtrim.rss_mb()
    check(after is not None and before is not None and after <= before, f"trim() does not grow memory ({before} -> {after} MB)")

os.environ["MEMORY_TRIM_SEC"] = "off"
check(memtrim.start() is False, "MEMORY_TRIM_SEC=off starts no thread")
os.environ["MEMORY_TRIM_SEC"] = "30"
started = memtrim.start()
check(started == glibc, "start() starts the trim thread on glibc")
check(memtrim.start() is False, "start() starts it only once")
check(any(t.name == "memtrim" for t in threading.enumerate()) == glibc, "the trim thread is running")
check(all(t.daemon for t in threading.enumerate() if t.name == "memtrim"), "the trim thread does not block exit")
os.environ.pop("MEMORY_TRIM_SEC", None)

# ---- main.py: setup() before pandas / numpy / any thread, start() at the end
src = open(os.path.join(ROOT, "main.py"), encoding="utf-8").read()
i_setup = src.find("memtrim.setup()")
check(i_setup > 0, "main.py calls memtrim.setup()")
check(i_setup < src.find("import pandas") and i_setup < src.find("import numpy") and i_setup < src.find("import threading"),
      "main.py calls memtrim.setup() before pandas, numpy and threading are imported")
check(src.find("memtrim.start()") > src.find("init_strategies(app"), "main.py starts the trim thread")

print()
print(f"{len(FAILS)} failed" if FAILS else "ALL PASSED")
sys.exit(1 if FAILS else 0)
