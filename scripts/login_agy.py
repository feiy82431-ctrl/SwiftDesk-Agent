"""Interactive sign-in for the D-drive CLI home. Only the official CLI reads the code."""
from pathlib import Path
import argparse
import ctypes
import json
import re
import time
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.common.paths import AGY_BIN, CACHE_DIR, CONFIG_DIR, LOGS_DIR, VENV_PYTHON, get_agy_env, get_isolated_env
from src.safety.resources import MIN_AVAILABLE_MB, available_mb
from src.safety.desktop_guard import probe_desktop_state


def signed_in(env):
    return subprocess.run([AGY_BIN, "login", "--status"], cwd=CONFIG_DIR / "desktop_runtime",
                          env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, timeout=12).returncode == 0


def resume_gates(run_id):
    if not run_id:
        return 0
    if not re.fullmatch(r"step2_[0-9]{8}_[0-9]{6}_[0-9a-f]{8}", run_id):
        raise ValueError("无效的验收批次")
    from scripts.run_phase3_iter2_gates import hashes
    manifest = json.loads((LOGS_DIR / (run_id + "_manifest.json")).read_text("utf-8"))
    if manifest.get("signature") != hashes() or manifest.get("halt_reason") != "AGY_LOGIN_REQUIRED":
        raise RuntimeError("版本或断点已变更，保留原有证据")
    if available_mb() < MIN_AVAILABLE_MB or probe_desktop_state()["locked"]:
        return 4
    print("已登录。请关闭登录专用窗口。5 秒后继续实机测试，期间请勿切换应用。", flush=True)
    time.sleep(5)
    return subprocess.run([VENV_PYTHON, "-B", str(ROOT / "scripts/run_phase3_iter2_gates.py"),
                           "--live", "--isolate-idle-codex", "--resume", run_id],
                          cwd=ROOT, env=get_isolated_env()).returncode


def main():
    parser = argparse.ArgumentParser()
    opts = parser.add_mutually_exclusive_group()
    opts.add_argument("--status", action="store_true")
    opts.add_argument("--resume")
    args = parser.parse_args()
    env = get_agy_env()
    if available_mb() < MIN_AVAILABLE_MB:
        return 4
    if signed_in(env):
        print("D 盘独立配置已登录。")
        return resume_gates(args.resume)
    if args.status:
        print("D 盘独立配置未登录。")
        return 1
    if not sys.stdin.isatty() or not sys.stdout.isatty() or probe_desktop_state()["locked"]:
        raise RuntimeError("需要本人在已解锁桌面的交互式终端中登录。")
    from src.mcp.swiftdesk_core_mcp import _EDGE_EXE, _EDGE_LIGHT_FLAGS
    profile = CACHE_DIR / "agy-login-edge"
    if profile.resolve() != profile.absolute() or not Path(_EDGE_EXE).is_absolute():
        raise RuntimeError("无法确认登录浏览器与缓存路径。")
    profile.mkdir(exist_ok=True)
    ctypes.windll.kernel32.SetConsoleTitleW("SwiftDesk | 官方 agy 登录（D 盘独立配置）")
    if args.resume:
        print("SwiftDesk 已完成本机验证。Google 登录后将自动续跑剩余的云端门禁。")
        print("按回车获取新链接并打开独立 Edge 窗口，避免链接在准备期间过期。", flush=True)
        import msvcrt
        while msvcrt.getwch() != "\r":
            pass
        if available_mb() < MIN_AVAILABLE_MB or probe_desktop_state()["locked"]:
            return 4
    print("请将下方官方 CLI 的登录链接复制到刚打开的 Edge InPrivate 窗口。")
    print("登录后，若网页提供授权码，仅粘贴回下方官方 agy 提示处并按回车。")
    print("请勿在聊天中发送链接、授权码或密码。完成后请关闭登录浏览器。", flush=True)
    flags = [flag for flag in _EDGE_LIGHT_FLAGS if flag != "--force-renderer-accessibility"]
    subprocess.Popen([_EDGE_EXE, f"--user-data-dir={profile}", f"--disk-cache-dir={profile / 'cache'}",
                      *flags, "--inprivate", "--new-window", "https://antigravity.google/docs/install/?tab=cli"],
                     env=get_isolated_env(), cwd=ROOT, creationflags=subprocess.DETACHED_PROCESS,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # Direct console inheritance. No capture, parsing, files or clipboard access.
    result = subprocess.run([AGY_BIN, "login", "--no-browser"], env=env, cwd=CONFIG_DIR / "desktop_runtime")
    if result.returncode or not signed_in(env):
        return 1
    return resume_gates(args.resume)


if __name__ == "__main__":
    raise SystemExit(main())
