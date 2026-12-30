"""Wall-clock measurements kept outside deterministic receipts."""

from contextlib import contextmanager
from time import perf_counter


@contextmanager
def measure(timings: dict[str, float], stage: str):
    start = perf_counter()
    try:
        yield
    finally:
        timings[stage] = (perf_counter() - start) * 1000
