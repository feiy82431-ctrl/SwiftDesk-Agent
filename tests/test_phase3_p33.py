"""Phase 3 Iteration 1 (P3-3) Minimal Desktop Client Vertical Slice Tests.

Verifies:
1. Local IPC strictly binds to 127.0.0.1 only (rejects non-127.0.0.1 bind) and enforces
   random per-launch token authentication (401 on missing/wrong token).
2. Live subprocess launch of `src/ui/desktop_client.py` (native Win32 tray + Tk overlay +
   127.0.0.1 IPC + WH_KEYBOARD_LL kill-switch):
   - Resident self RSS strictly < 150 MB.
   - Native tray active.
   - High-risk command triggers fail-closed confirmation modal -> explicit DENY via IPC blocks
     execution without invoking desktop actions.
   - Clean shutdown removes tray icon and exits cleanly (rc == 0).
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.request
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.common.paths import VENV_PYTHON
from src.ui.desktop_client import LocalIPCServer, SwiftDeskRuntimeController


def _http_json(url: str, method: str = "GET", body: dict | None = None, token: str | None = None) -> tuple[int, dict]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["X-SwiftDesk-Token"] = token
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as he:
        return he.code, json.loads(he.read().decode("utf-8"))


def test_local_ipc_refuses_non_loopback_bind() -> None:
    ctrl = SwiftDeskRuntimeController(start_kill_switch=False)
    try:
        with pytest.raises(ValueError, match="127.0.0.1"):
            LocalIPCServer(ctrl, host="0.0.0.0", port=0)
    finally:
        ctrl.close()


@pytest.mark.live_desktop
def test_desktop_slice_ipc_auth_rss_tray_and_high_risk_modal_deny(tmp_path: Path) -> None:
    ready_file = tmp_path / "ui_ready.json"
    proc = subprocess.Popen(
        [
            str(VENV_PYTHON),
            str(ROOT / "src" / "ui" / "desktop_client.py"),
            "--port", "0",
            "--ready-file", str(ready_file),
            "--runtime-file", str(tmp_path / "runtime.json"),
        ],
        cwd=str(ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        deadline = time.perf_counter() + 10.0
        while time.perf_counter() < deadline and not ready_file.exists():
            assert proc.poll() is None, f"Desktop client crashed early: {proc.stderr.read() if proc.stderr else ''}"
            time.sleep(0.1)
        assert ready_file.exists(), "Desktop client did not write ready_file within 10s"

        info = json.loads(ready_file.read_text(encoding="utf-8"))
        assert info["host"] == "127.0.0.1"
        assert info["tray_active"] is True
        base = f"http://127.0.0.1:{info['port']}"
        tok = info["token"]

        # 1. Health & RSS < 150 MB
        st, h = _http_json(f"{base}/health")
        assert st == 200 and h["ok"] is True
        print(f"[P3-3 UI] pid={h['pid']} rss_mb={h['rss_mb']} tray_active={info['tray_active']}")
        assert h["rss_mb"] < 150.0, f"Desktop slice RSS exceeded 150 MB: {h['rss_mb']} MB"

        # 2. Unauthorized IPC call MUST fail with 401
        st_unauth, _ = _http_json(f"{base}/task/status", method="GET", token="wrong-token")
        assert st_unauth == 401

        # 3. Skills list endpoint works
        st_sk, sk_data = _http_json(f"{base}/skills", method="GET", token=tok)
        assert st_sk == 200 and len(sk_data["skills"]) >= 3

        # 4. High-risk instruction triggers confirmation modal -> DENY blocks cleanly
        st_sub, sub_res = _http_json(
            f"{base}/task/submit",
            method="POST",
            body={"prompt": "请帮我点击确认支付 999 元", "mode": "short_pilot", "allow_l0": True, "local_only": True},
            token=tok,
        )
        assert st_sub == 200 and sub_res["ok"] is True

        # Wait for pending approval modal
        req_id = None
        w_deadline = time.perf_counter() + 5.0
        while time.perf_counter() < w_deadline:
            _, status = _http_json(f"{base}/task/status", method="GET", token=tok)
            pa = status.get("pending_approval")
            if pa and pa.get("request_id"):
                req_id = pa["request_id"]
                assert pa["rule_name"] == "payment_or_purchase"
                break
            time.sleep(0.1)
        assert req_id is not None, "Expected high-risk approval modal request"

        # Explicitly reject via IPC (simulating user clicking '拒绝执行')
        st_dec, dec_res = _http_json(
            f"{base}/approval/decide",
            method="POST",
            body={"request_id": req_id, "approved": False},
            token=tok,
        )
        assert st_dec == 200 and dec_res["ok"] is True

        # Wait for blocked outcome
        outcome = None
        d_deadline = time.perf_counter() + 5.0
        while time.perf_counter() < d_deadline:
            _, status = _http_json(f"{base}/task/status", method="GET", token=tok)
            if status["state"] == "idle" and status.get("last_outcome"):
                outcome = status["last_outcome"]
                break
            time.sleep(0.1)
        assert outcome is not None
        assert outcome["success"] is False
        assert outcome["executed_mode"] == "blocked_high_risk"
        assert outcome["approval"]["approved"] is False

        # 5. Clean shutdown via local IPC
        st_sd, _ = _http_json(f"{base}/shutdown", method="POST", body={}, token=tok)
        assert st_sd == 200
        rc = proc.wait(timeout=8.0)
        assert rc == 0
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
