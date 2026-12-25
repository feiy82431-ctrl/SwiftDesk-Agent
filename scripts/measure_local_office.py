"""Real local task timings and source reads on a 12 MiB synthetic case."""
import json
import os
from pathlib import Path
import statistics
import sys
import time
from unittest.mock import patch
from uuid import uuid4


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ["SWIFTDESK_EVENT_NAMESPACE"] = "office" + uuid4().hex
    from scripts.measure_office import fixture, check_result
    from src.skills import office
    from src.orchestrator import SwiftDeskOrchestrator
    from src.common.paths import LOGS_DIR
    from src.safety.resources import available_mb, MIN_AVAILABLE_MB
    from benchmarks.run_suite import compute_code_hash
    from src.common.process_isolation import monitor_test_desktop

    case = "io_" + uuid4().hex
    signature = compute_code_hash()
    path = LOGS_DIR / (case + ".jsonl")
    print(path.name, signature, flush=True)
    if available_mb() < MIN_AVAILABLE_MB:
        raise RuntimeError("Low memory")
    root = fixture(case)
    for i in range(12):
        (root / f"sample{i:02}.txt").write_bytes(bytes([65+i]) * 1048576)
    agent = SwiftDeskOrchestrator()
    read = office._read
    sizes = []

    def counted(p):
        data = read(p)
        if p.parent == root and p.name != "汇总.docx":
            sizes.append(len(data))
        return data

    try:
        with monitor_test_desktop() as check, path.open("x") as log, patch.object(office, "_read", counted):
            cases = {"列出文件": "inventory", "核对PDF页数": "pdf", "汇总Excel到Word": "report"}
            rows = []
            for i in range(21):
                for verb, action in cases.items():
                    check()
                    sizes.clear()
                    start = time.perf_counter()
                    r = agent.run_task(f"办公沙盒「{case}」{verb}", local_only=True, timeout_s=30)
                    ms = round((time.perf_counter() - start)*1000, 3)
                    if not (r.success and r.mode == "l0_hot" and r.model_used == "none"
                            and not r.side_effect_replays and check_result(action, r.response, root)
                            and (action != "inventory" or all(f"sample{j:02}.txt" in r.response for j in range(12)))):
                        raise RuntimeError("Local task verification failed: " + action)
                    row = dict(code=signature, action=action, iteration=i, ms=ms, reads=len(sizes), size=sum(sizes))
                    log.write(json.dumps(row) + "\n")
                    if i:
                        rows.append(row)
            for action in cases.values():
                samples = [r for r in rows if r["action"] == action]
                times = sorted(r["ms"] for r in samples)
                print(action, "median", statistics.median(times), "p95", times[18],
                      "reads,bytes", sorted({(r["reads"], r["size"]) for r in samples}))
            if hasattr(office, "READ_ONLY"):
                parts = ["统计文件", "核对PDF页数", "汇总Excel金额"]
                plans = {"single": parts, "batch": ["，然后".join(parts)]}
                elapsed = {key: [] for key in plans}
                for i in range(21):
                    check()
                    for key in (["single", "batch"] if i % 2 else ["batch", "single"]):
                        start = time.perf_counter()
                        results = [agent.run_task(f"办公沙盒「{case}」{part}", local_only=True, timeout_s=30)
                                   for part in plans[key]]
                        ms = round((time.perf_counter() - start)*1000, 3)
                        if not all(r.success and r.mode == "l0_hot" and r.model_used == "none"
                                   and not r.side_effect_replays for r in results):
                            raise RuntimeError("Unexpected routing")
                        response = "。".join(r.response for r in results)
                        if not all(s in response for s in ("共 17 份", "共 3 页", "合计 19.55 元")):
                            raise RuntimeError("Unexpected result")
                        log.write(json.dumps(dict(code=signature, action=key, iteration=i, ms=ms)) + "\n")
                        if i:
                            elapsed[key].append(ms)
                for key, samples in elapsed.items():
                    print(key, "median", statistics.median(samples), "p95", sorted(samples)[18])
            if compute_code_hash() != signature:
                raise RuntimeError("Source changed")
    finally:
        agent.close()


if __name__ == "__main__":
    main()
