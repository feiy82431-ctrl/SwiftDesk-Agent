"""Real Office file round-trips, isolated local Edge pages, and bounded soak."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time
from uuid import uuid4

import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if __name__ == "__main__":
    os.environ["SWIFTDESK_EVENT_NAMESPACE"] = "office" + uuid4().hex
from src.common.paths import LOGS_DIR, SANDBOX_DIR
from src.safety.resources import available_mb, MIN_AVAILABLE_MB


def fixture(case):
    from openpyxl import Workbook
    from pypdf import PdfWriter

    root = SANDBOX_DIR / "office" / case
    if root.resolve() != root:
        raise ValueError("Redirected workspace")
    root.mkdir(parents=True)
    book = Workbook()
    book.active.append(["项目", "金额"])
    book.active.append(["印刷", 10.75])
    book.active.append(["装订", 3.80])
    book.active.append(["配送", 5])
    book.save(root / "明细.xlsx")
    book.close()
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(width=612, height=792)
    with (root / "附件.pdf").open("xb") as fp:
        writer.write(fp)
    for name, price in (("甲", 120), ("乙", 88)):
        (root / (name + ".html")).write_text(
            f'<!doctype html><title>{name}</title><main><h1>供应商{name}</h1><p>报价 {price} 元</p></main>',
            encoding="utf-8")
    (root / "说明.txt").write_text("办公回归样本", encoding="utf-8")
    return root


def check_result(action, text, root):
    if action == "inventory":
        return all(n in text for n in ("明细.xlsx", "说明.txt", "附件.pdf", "甲.html", "乙.html"))
    if action == "sales":
        return text == "共 3 项，合计 19.55 元" and not (root / "汇总.docx").exists()
    if action == "count":
        size = sum(p.stat().st_size for p in root.iterdir())
        return text == f"共 5 份，{size} 字节，html 2、pdf 1、txt 1、xlsx 1"
    if action == "duplicates":
        return text == "重复 0 组"
    if action == "compare":
        return all(n in text for n in ("供应商甲", "120", "供应商乙", "88"))
    if action in ("pdf", "bundle") and "共 3 页" not in text:
        return False
    if action in ("report", "bundle"):
        import zipfile
        from defusedxml import ElementTree
        with zipfile.ZipFile(root / "汇总.docx") as doc:
            xml = ElementTree.fromstring(doc.read("word/document.xml"))
        if "共 3 项，合计 19.55 元" not in "".join(xml.itertext()):
            return False
    if action in ("archive", "bundle"):
        copies = list((root / "归档").glob("*/*"))
        if len(copies) != 5 or any(c.read_bytes() != (root / c.name[4:]).read_bytes() for c in copies):
            return False
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--soak-seconds", type=int, default=0)
    parser.add_argument("--edge", action="store_true")
    args = parser.parse_args()
    from src.skills.office import ACTIONS
    from src.orchestrator import SwiftDeskOrchestrator
    from benchmarks.run_suite import compute_code_hash
    from src.common.process_isolation import monitor_test_desktop
    from contextlib import nullcontext

    if not 1 <= args.rounds <= 50 or not 0 <= args.soak_seconds <= 86400 or available_mb() < 500:
        raise RuntimeError("Invalid budget")
    signature = compute_code_hash()
    run_id = time.strftime("office_local_%Y%m%d_%H%M%S_") + uuid4().hex[:8]
    dest = LOGS_DIR / (run_id + ".jsonl")
    cpu = psutil.Process()
    print(dest, flush=True)
    agent = SwiftDeskOrchestrator()
    try:
        with (monitor_test_desktop() if args.edge else nullcontext()) as verify, dest.open("x") as log:
            def run(case, root, verb, action, kind):
                if available_mb() < MIN_AVAILABLE_MB:
                    raise RuntimeError("Low RAM")
                if verify:
                    verify()
                start = time.perf_counter()
                outcome = agent.run_task(f"办公沙盒「{case}」{verb}", local_only=True, timeout_s=30)
                ms = round((time.perf_counter() - start) * 1000, 2)
                ok = (outcome.success and outcome.mode == "l0_hot" and outcome.model_used == "none"
                      and not outcome.side_effect_replays and check_result(action, outcome.response, root))
                row = dict(phase=kind, code=signature, action=action, ok=ok, ms=ms,
                           rss=round(cpu.memory_info().rss / 1048576, 1), handles=cpu.num_handles(),
                           threads=cpu.num_threads(), available_mb=round(available_mb()))
                log.write(json.dumps(row) + "\n")
                if kind != "soak":
                    print(row, flush=True)
                if not ok:
                    raise RuntimeError(outcome.response[:80])

            for i in range(args.rounds):
                for verb, action in ACTIONS.items():
                    if action == "compare" and not args.edge:
                        continue
                    case = f"case_{uuid4().hex[:20]}_{i}_{action}"
                    root = fixture(case)
                    run(case, root, verb, action, "fresh")
                    if action in ("archive", "bundle", "report"):
                        run(case, root, verb, action, "resume")
            until = time.monotonic() + args.soak_seconds
            while time.monotonic() < until:
                run(case, root, "整理办公资料", "bundle", "soak")
                time.sleep(.12)
            if compute_code_hash() != signature:
                raise RuntimeError("Source changed during run")
    finally:
        agent.close()


if __name__ == "__main__":
    main()
