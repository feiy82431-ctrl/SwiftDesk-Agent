"""Local stdio policy boundary for the official, unmodified HCU MCP server."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.safety.turn_fence import admit
from src.common.paths import HCU_EXE, get_isolated_env
from src.safety.approval_gate import classify_high_risk
from src.safety.desktop_guard import check_desktop_input_safe
from src.safety.kill_switch import is_kill_switch_active, wait_kill_switch_ms
from src.safety.resources import available_mb, MIN_AVAILABLE_MB


def permitted(message: dict) -> bool:
    """No general keyboard, typing, cross-window activation, or blind GUI edits."""
    if is_kill_switch_active() or available_mb() < MIN_AVAILABLE_MB:
        return False
    method = message.get("method")
    if method in ("initialize", "notifications/initialized", "tools/list", "notifications/cancelled", "ping"):
        return True
    if method != "tools/call":
        return False
    params = message.get("params") or {}
    args = params.get("arguments")
    if not isinstance(args, dict) or classify_high_risk(json.dumps(args, ensure_ascii=False)).is_high_risk:
        return False
    guard = check_desktop_input_safe(require_foreground=True)
    if not guard.allowed:
        return False
    proc = str(guard.probe.get("fg_proc") or "").casefold()
    if proc in {"qq.exe", "wechat.exe", "weixin.exe"}:
        return False
    if os.environ.get("SWIFTDESK_TEST_SCOPE") == "office":
        if params.get("name") != "AX" or args.get("mode") == "apps":
            return False
        app = str(args.get("app", "")).casefold().removesuffix(".exe")
        if args.get("mode") in ("find", "observe") and app not in (
                "calculatorapp", "systemsettings", "notepad"):
            return False
        if "window" in args:
            return False
    actions = args.get("actions") or []
    if not isinstance(actions, list) or len(actions) > 64 or any(not isinstance(a, dict) for a in actions):
        return False
    if params.get("name") == "GUI":
        return bool(actions) and all(a.get("type") in ("screenshot", "zoom") for a in actions)
    if params.get("name") != "AX":
        return False
    if args.get("mode") in ("apps", "find", "observe"):
        return not actions
    if args.get("mode") != "act" or not actions or "window" in args:
        return False
    if proc == "notepad.exe":
        return len(actions) == 1 and actions[0] == {"type":"keypress", "keys":["CTRL","N"]}
    is_calc = proc == "calculatorapp.exe" or (proc == "applicationframehost.exe" and
              guard.probe.get("fg_class") == "ApplicationFrameWindow" and
              str(guard.probe.get("fg_title", "")).casefold() in ("计算器", "calculator"))
    return is_calc and all(a.get("type") == "click" and set(a) == {"type", "ref"}
                           and isinstance(a.get("ref"), str) and a["ref"] for a in actions)


def serve(child, incoming, outgoing):
    lock = threading.Lock()
    finished = threading.Event()

    def emit(raw):
        with lock:
            outgoing.write(raw)
            outgoing.flush()

    def receive():
        for line in child.stdout:
            emit(line)

    def watch():
        while not finished.is_set():
            if wait_kill_switch_ms(12) or available_mb() < MIN_AVAILABLE_MB:
                if child.poll() is None:
                    child.terminate()
                return

    reader = threading.Thread(target=receive, name="HCUReader", daemon=True)
    stopper = threading.Thread(target=watch, name="HCUStop", daemon=True)
    reader.start()
    stopper.start()
    try:
        for raw in incoming:
            if child.poll() is not None:
                break
            request = {}
            try:
                request = json.loads(raw)
                allowed = isinstance(request, dict)
                if allowed and request.get("method") == "tools/call":
                    allowed = admit()  # await resume BEFORE checking the active window
                allowed = allowed and permitted(request)
                if allowed and request.get("method") == "tools/call":
                    actions = request["params"]["arguments"].get("actions") or []
                    if any(a.get("type") == "keypress" for a in actions):
                        allowed = admit("new_tab") and permitted(request)
            except Exception:
                allowed = False
            if allowed and not is_kill_switch_active():
                child.stdin.write(raw)
                child.stdin.flush()
            elif isinstance(request, dict) and "id" in request:
                err = {"jsonrpc":"2.0", "id":request["id"],
                       "error":{"code":-32001, "message":"Action outside the current desktop policy"}}
                emit((json.dumps(err) + "\n").encode())
    finally:
        finished.set()
        if child.poll() is None:
            child.stdin.close()
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=2)
        reader.join(1)
        stopper.join(1)


if __name__ == "__main__":
    if is_kill_switch_active() or available_mb() < MIN_AVAILABLE_MB:
        raise SystemExit(1)
    with subprocess.Popen([str(HCU_EXE), "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          env=get_isolated_env(), cwd=ROOT, creationflags=subprocess.CREATE_NO_WINDOW) as native:
        serve(native, sys.stdin.buffer, sys.stdout.buffer)
