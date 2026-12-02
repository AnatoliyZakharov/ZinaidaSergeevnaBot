"""Bounded smoke load from the same host, within the demo request limit."""
import concurrent.futures
import json
import ssl
import statistics
import time
import urllib.request
from pathlib import Path

STAGING = Path(__file__).resolve().parent
context = ssl.create_default_context(cafile=str(STAGING / "runtime/tls/dev.crt"))


def probe(_):
    start = time.monotonic()
    with urllib.request.urlopen("https://127.0.0.1:8443/api/session", context=context, timeout=5) as response:
        assert response.status == 200 and json.load(response) == {"linked": False}
    return (time.monotonic() - start) * 1000


with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
    latencies = sorted(pool.map(probe, range(96)))
print(f"96/96 requests, concurrency 8; p50={statistics.median(latencies):.1f} ms; "
      f"p95={latencies[91]:.1f} ms; max={latencies[-1]:.1f} ms")
