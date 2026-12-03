"""
Runs inside the sandbox: time one function on a fixed input.

    python timing_probe.py <module> <function> "<args tuple expression>" <repeat>

Prints one line, BENCH_TIMING {"seconds": <best of repeat>}.
"""
import importlib
import json
import sys
import time

module, function, args_src, repeat = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
fn = getattr(importlib.import_module(module), function)
args = eval(args_src)  # from bench/manifest.yaml, not from the agent
best = None
for _ in range(repeat):
    start = time.perf_counter()
    fn(*args)
    elapsed = time.perf_counter() - start
    best = elapsed if best is None else min(best, elapsed)
print("BENCH_TIMING " + json.dumps({"seconds": best}))
