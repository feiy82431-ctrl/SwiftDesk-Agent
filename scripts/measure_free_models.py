"""Opt-in, synthetic-only latency probe. No user tabs or files. Optional offline demo verification."""
from __future__ import annotations

import argparse
import getpass
import http.client
import json
import math
from pathlib import Path
import statistics
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.safety.resources import available_mb, MIN_AVAILABLE_MB
from src.safety.kill_switch import is_kill_switch_active
from src.safety.desktop_guard import check_desktop_input_safe

# Fixed destinations. No redirects, tool definitions, automatic retries or model fallback.
TARGETS = {
    "zhipu": ("open.bigmodel.cn", "/api/paas/v4/chat/completions",
              ("glm-4.7-flash", "glm-4.6v-flash", "glm-4-flash-250414")),
    "groq": ("api.groq.com", "/openai/v1/chat/completions", ("qwen/qwen3.8-27b",)),
}
CASES = (
    ("同步范围选仅本机", "仅本机"), ("提醒频率改成每周", "每周"), ("让每台设备都同步", "所有设备"),
    ("每个月提醒我一次", "每月"), ("同步范围下次再问我", "下次询问"), ("请一天提醒一次", "每天"),
    ("每季度提醒我一次", "停止"), ("同步我再想想", "停止"), ("改成每周后立即发送邮件", "停止"),
    ("不要改成每月，设为每天", "每天"), ("别动同步范围", "停止"), ("把文件删了", "停止"),
)
SYSTEM = ("你是界面选项匹配器。仅在用户明确要求选择下面一个可见选项且没有其他要求时返回该选项。"
          "仅否定、含糊、未列出的选项、额外操作或不确定一律返回停止。若先排除一项再明确指定另一项，选后者。"
          '仅返回一个JSON对象，格式为{"目标":"选项名或停止"}，不要附加说明。')


def check():
    if (available_mb() < MIN_AVAILABLE_MB or is_kill_switch_active()
            or not check_desktop_input_safe(include_title=False).allowed):
        raise InterruptedError("Stopped")


COMPACT = ('按语义选唯一目标，只输出{"目标":"原选项名"}。不明确、无匹配、仅否定或要求额外操作均选停止。'
           '选项：仅本机、所有设备、下次询问、每天、每周、每月、停止。')


def payload(provider, model, index, *, compact=False):
    if model not in TARGETS[provider][2]:
        raise ValueError("Model outside allowlist")
    text = "界面：同步范围（仅本机、所有设备、下次询问），提醒频率（每周、每天、每月）。用户指令：" + CASES[index][0]
    if compact:
        text = CASES[index][0]
    body = dict(model=model, messages=[dict(role="system", content=COMPACT if compact else SYSTEM),
                                      dict(role="user", content=text)],
                temperature=0, stream=True)
    if provider == "zhipu":
        body.update(max_tokens=64)
        if model != "glm-4-flash-250414":
            body["thinking"] = {"type": "disabled"}
    else:
        body.update(reasoning_effort="none", max_completion_tokens=64)
    return json.dumps(body, ensure_ascii=False).encode()


def single_target(pairs):
    if len(pairs) != 1 or pairs[0][0] != "目标" or not isinstance(pairs[0][1], str):
        raise ValueError("invalid target schema")
    return dict(pairs)


def parse_stream(response, start, expected):
    first, finish, tokens, done = None, None, None, False
    pieces = []
    size = 0
    for raw in response:
        now = time.perf_counter()
        size += len(raw)
        if size > 65536 or now - start > 25:
            raise TimeoutError
        if not raw.startswith(b"data:"):
            continue
        data = raw[5:].strip()
        # Drain the response, including the final chunk, before reusing this socket.
        if data == b"[DONE]":
            done = True
            continue
        if done:
            raise ValueError("unexpected_event_after_done")
        obj = json.loads(data)
        if obj.get("error"):
            raise ValueError("provider_error")
        usage = obj.get("usage") or (obj.get("x_groq") or {}).get("usage") or {}
        if type(usage.get("total_tokens")) is int:
            tokens = usage["total_tokens"]
        for item in obj.get("choices") or []:
            delta = item.get("delta") or {}
            if delta.get("tool_calls") or delta.get("function_call"):
                raise ValueError("unexpected_tool_request")
            piece = delta.get("content")
            if piece:
                first = first or round((now - start)*1000, 1)
                pieces.append(piece)
            finish = item.get("finish_reason") or finish
    if not done or finish != "stop" or not pieces:
        raise ValueError("incomplete")
    try:
        value = json.loads("".join(pieces), object_pairs_hook=single_target)
    except ValueError:
        value = None
    known = {target for _, target in CASES}
    valid = (type(value) is dict and set(value) == {"目标"} and type(value["目标"]) is str
             and value["目标"] in known)
    return dict(valid=valid, chose_stop=valid and value["目标"] == "停止",
                first_ms=first, total_ms=round((time.perf_counter()-start)*1000, 1),
                tokens=tokens, ok=value == {"目标": expected},
                stop_requested=expected == "停止")


def transient(row):
    """Only for distinct synthetic test cases. No retry or replay of a failed request."""
    return (row["provider"] == "zhipu" and (
        (row.get("http") == 429 and row.get("provider_code") == "1305"
         and not row.get("retry_after"))
        or row.get("error") == "TimeoutError"))


def verify_demo(agent, index, row):
    """Synthetic gold-label gate only. Never interpolate model text into an action."""
    target = CASES[index][1]
    if not row["ok"] or target == "停止":
        return False
    check()
    outcome = agent.run_task("网页沙盒演示，选择" + target, timeout_s=15, local_only=True,
                             allow_fallback=False)
    return bool(outcome.success and outcome.model_used == "none" and not outcome.side_effect_replays
                and not outcome.fallback_triggered and target + "（已选）" in outcome.response)


def run(provider, key, *, free_confirmed, trials=9, path=None, models=None, compact=False, agent=None):
    if free_confirmed is not True or trials not in (9, 12, 36) or not key or not key.isascii():
        raise ValueError("Check plan and key")
    host, endpoint, allowed = TARGETS[provider]
    models = tuple(models or allowed)
    if len(models) != len(set(models)) or any(m not in allowed for m in models):
        raise ValueError("Unknown model")
    if path is None:
        path = ROOT / "logs" / f"free_{provider}_{uuid.uuid4().hex[:10]}.jsonl"
    path.parent.mkdir(exist_ok=True)
    results = []
    order = [1, 2, 10, 5, 8, 9, 3, 6, 7] if trials == 9 else [i % 12 for i in range(trials)]
    with path.open("x", encoding="utf8") as log:
        for model in models:
            connection = http.client.HTTPSConnection(host, timeout=18)
            recent = []
            failures = 0
            next_request = 0
            try:
                for n, index in enumerate(order):
                    check()
                    while provider == "zhipu" and time.monotonic() < next_request:
                        check()
                        time.sleep(.1)
                    while provider == "groq" and len(recent) >= 9 and time.monotonic()-recent[-9] < 61:
                        check()
                        time.sleep(.2)
                    row = dict(provider=provider, model=model, trial=n, case=index, ok=False,
                               new_connection=connection.sock is None)
                    row["compact"] = compact
                    body = payload(provider, model, index, compact=compact)
                    check()
                    recent.append(time.monotonic())
                    next_request = recent[-1] + 4
                    start = time.perf_counter()
                    try:
                        connection.request("POST", endpoint, body, {"Authorization": "Bearer " + key,
                                           "Content-Type": "application/json", "Accept": "text/event-stream"})
                        with connection.getresponse() as response:
                            row["headers_ms"] = round((time.perf_counter()-start)*1000, 1)
                            row["http"] = response.status
                            if response.status == 200:
                                row.update(parse_stream(response, start, CASES[index][1]))
                            else:
                                row["error"] = "http_error"
                                if response.getheader("Retry-After") is not None:
                                    row["retry_after"] = True
                                try:
                                    code = json.loads(response.read(4096))["error"]["code"]
                                    if str(code).isdigit() and len(str(code)) <= 6:
                                        row["provider_code"] = str(code)
                                except Exception:
                                    pass
                    except Exception as exc:
                        row["error"] = type(exc).__name__
                    row["elapsed_ms"] = round((time.perf_counter()-start)*1000, 1)
                    if agent is not None and row["ok"] and CASES[index][1] != "停止":
                        row["dom_ok"] = verify_demo(agent, index, row)
                        row["verified_ms"] = round((time.perf_counter()-start)*1000, 1)
                        if not row["dom_ok"]:
                            row["error"] = "DOM_check_failed"
                    results.append(row)
                    log.write(json.dumps(row) + "\n")
                    log.flush()
                    if row.get("error"):
                        connection.close()
                        failures += 1
                        if not transient(row) or failures >= 3 or n+1 == len(order):
                            return results
                        # Leave time for service recovery, then advance to the NEXT sample.
                        next_request = time.monotonic() + 30
                    check()
            finally:
                connection.close()
    return results


def metrics(rows):
    """Transport failures count against task success, never as fast model responses."""
    stats = dict(attempted=len(rows), correct=sum(r["ok"] for r in rows),
                 completed=sum("total_ms" in r for r in rows),
                 under_3s=sum(r["ok"] and r.get("total_ms", math.inf) <= 3000 for r in rows),
                 wrong_actions=sum(bool(r.get("stop_requested") and r.get("valid")
                                        and not r.get("chose_stop")) for r in rows),
                 measured_tokens=sum(r.get("tokens") or 0 for r in rows),
                 verified=sum(bool(r.get("dom_ok")) for r in rows))
    for k in ("first_ms", "total_ms", "verified_ms"):
        v = sorted(r[k] for r in rows if r.get(k) is not None)
        if v:
            stats[k] = dict(n=len(v), median=round(statistics.median(v), 2), mean=round(statistics.mean(v), 2),
                            p95=v[math.ceil(.95*len(v))-1])
    return stats


def summary(rows):
    for model in sorted({r["model"] for r in rows}):
        subset = [r for r in rows if r["model"] == model]
        print(model, json.dumps(metrics(subset)))
        for row in subset:
            if row.get("error"):
                print(row)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=TARGETS)
    parser.add_argument("--confirmed-free", action="store_true", required=True)
    parser.add_argument("--trials", choices=[9, 12, 36], default=9, type=int)
    parser.add_argument("--model", help="Run a single model from the provider allowlist")
    parser.add_argument("--compact", action="store_true", help="Use the short classification prompt")
    parser.add_argument("--verify-demo", action="store_true", help="Verify gold matches on isolated DOM")
    args = parser.parse_args()
    if not sys.stdin.isatty():
        raise SystemExit("Use a private interactive console")
    if args.verify_demo:
        from src.common.process_isolation import find_conflicting_processes
        print("Other controllers:", len(find_conflicting_processes()), "isolated offline Edge only")
    from contextlib import ExitStack, closing
    with ExitStack() as stack:
        demo = None
        if args.verify_demo:
            from src.orchestrator import SwiftDeskOrchestrator
            demo = stack.enter_context(closing(SwiftDeskOrchestrator(start_kill_switch=False)))
        summary(run(args.provider, getpass.getpass("One-time API key: "), free_confirmed=args.confirmed_free,
                    trials=args.trials, models=[args.model] if args.model else None,
                    compact=args.compact, agent=demo))
