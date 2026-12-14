#!/usr/bin/env python3
"""Run independent Python test scripts concurrently with captured output."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import subprocess
import sys
import time


def run_script(script):
    started = time.monotonic()
    completed = subprocess.run(
        [sys.executable, script],
        capture_output=True,
        text=True,
    )
    return script, completed.returncode, time.monotonic() - started, completed.stdout, completed.stderr


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=0, help="Maximum concurrent test scripts")
    parser.add_argument("scripts", nargs="+", help="Python test scripts to run")
    args = parser.parse_args()

    workers = args.jobs if args.jobs > 0 else min(len(args.scripts), max(2, os.cpu_count() or 2))
    started = time.monotonic()
    failures = []

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(run_script, script): script for script in args.scripts}
        for future in as_completed(futures):
            script, returncode, elapsed, stdout, stderr = future.result()
            status = "PASS" if returncode == 0 else f"FAIL (exit={returncode})"
            print(f"[{status}] {script} ({elapsed:.2f}s)", flush=True)
            if returncode != 0:
                failures.append((script, returncode, stdout, stderr))

    total = time.monotonic() - started
    print(f"Completed {len(args.scripts)} scripts in {total:.2f}s ({len(failures)} failed)", flush=True)
    for script, returncode, stdout, stderr in sorted(failures):
        print(f"\n=== FAILURE: {script} (exit={returncode}) ===", file=sys.stderr)
        if stdout:
            print(stdout, file=sys.stderr, end="" if stdout.endswith("\n") else "\n")
        if stderr:
            print(stderr, file=sys.stderr, end="" if stderr.endswith("\n") else "\n")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
