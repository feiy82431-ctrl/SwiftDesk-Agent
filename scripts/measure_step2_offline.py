"""Measure routing, COM job lifetime and cross-process waits without desktop input."""
from __future__ import annotations

import gc
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

import psutil

ROOT = Path(__file__).resolve().parents[1]


def main():
    sys.path.insert(0, str(ROOT))
    os.environ["SWIFTDESK_EVENT_NAMESPACE"] = "measure" + uuid4().hex
    from benchmarks.run_suite import compute_code_hash, percentile_linear
    from src.common.paths import get_isolated_env
    from src.mcp.swiftdesk_core_mcp import _InterruptibleUIAExecutor
    from src.safety import kill_switch as ks
    from src.safety.resources import available_mb, MIN_AVAILABLE_MB
    from src.skills.skill_engine import L0SkillEngine

    samples = []
    process = psutil.Process()
    code = compute_code_hash()
    executor = _InterruptibleUIAExecutor(pool_size=1)
    skills = L0SkillEngine()
    routing = []
    waits = []

    def sample(n):
        info = process.memory_info()
        free = available_mb()
        if free < MIN_AVAILABLE_MB:
            raise RuntimeError("RAM cutoff")
        samples.append(dict(jobs=n, handles=process.num_handles(), threads=process.num_threads(),
                            rss_mb=round(info.rss / 1048576, 2), private_mb=round(info.private / 1048576, 2),
                            available_mb=round(free, 1)))

    try:
        executor.warmup()
        for i in range(40):
            if executor.run(lambda auto: i) != ("ok", i):
                raise RuntimeError("COM warmup failed")
        gc.collect()
        sample(0)
        for i in range(1, 1001):
            t0 = time.perf_counter_ns()
            match = skills.match("打开 Windows 计算器，计算 125 * 8 + 45 - 15")
            routing.append((time.perf_counter_ns() - t0) / 1000)
            if not match or match.skill_id != "calc_expression" or executor.run(lambda auto: i) != ("ok", i):
                raise RuntimeError("routing or worker dispatch failed")
            if i % 100 == 0:
                sample(i)
    finally:
        if not executor.close():
            raise RuntimeError("COM worker not drained")

    # Empty named event only. No desktop hook, modifier release or SendInput.
    peer = """import sys,time
from src.safety.kill_switch import wait_kill_switch_ms
for line in sys.stdin:
    print("waiting",flush=True)
    if not wait_kill_switch_ms(2000):
        raise SystemExit(1)
    print(time.perf_counter_ns(),flush=True)
"""
    with subprocess.Popen([sys.executable, "-B", "-u", "-c", peer], cwd=ROOT, env=get_isolated_env(),
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
        try:
            for _ in range(100):
                if available_mb() < MIN_AVAILABLE_MB:
                    raise RuntimeError("RAM cutoff")
                ks.reset_global_kill_switch()
                child.stdin.write("wait\n")
                child.stdin.flush()
                if child.stdout.readline().strip() != "waiting":
                    raise RuntimeError("worker not ready")
                time.sleep(0.002)
                t0 = time.perf_counter_ns()
                ks.set_global_kill_switch()
                waits.append((int(child.stdout.readline()) - t0) / 1000)
        finally:
            ks.reset_global_kill_switch()
            child.stdin.close()
            if child.wait(timeout=4):
                raise RuntimeError("worker failed")
    if code != compute_code_hash():
        raise RuntimeError("Version changed")

    def summary(values):
        return dict(n=len(values), median_us=percentile_linear(values,50),
                    p95_us=percentile_linear(values,95), max_us=round(max(values), 1))

    print(json.dumps(dict(code_hash=code, scope="no_desktop_no_watchdog_no_cloud",
                          routing_only=summary(routing), named_event_only=summary(waits),
                          com_noop_samples=samples)))


if __name__ == "__main__":
    main()
