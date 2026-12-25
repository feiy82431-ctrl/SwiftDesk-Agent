"""Disposable Edge context, offline unless given a public navigation gate."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import os
import re
import tempfile
import time

from src.common.paths import CACHE_DIR, get_isolated_env


@contextmanager
def _temporary_profile():
    profile = tempfile.TemporaryDirectory(dir=CACHE_DIR / "tmp", prefix="edge-")
    try:
        yield profile.name
    finally:
        # Edge may briefly hold its cache journal after context.close() on Windows.
        for delay in (0, .05, .1, .2, .4, .8, 1.6):
            if delay:
                time.sleep(delay)
            try:
                profile.cleanup()
                break
            except OSError as exc:
                if delay == 1.6 or getattr(exc, "winerror", None) not in (5, 32, 145):
                    raise


@contextmanager
def isolated_edge(checkpoint, *, public_route=None):
    """Offline by default. Optional public documents require an explicit request gate."""
    from playwright.sync_api import sync_playwright

    edge = next((Path(os.environ[k]) / "Microsoft/Edge/Application/msedge.exe"
                 for k in ("ProgramFiles(x86)", "ProgramFiles") if k in os.environ
                 and (Path(os.environ[k]) / "Microsoft/Edge/Application/msedge.exe").is_file()), None)
    if not edge:
        raise RuntimeError("未发现系统 Edge")
    checkpoint()
    env = get_isolated_env()
    with _temporary_profile() as profile:
        home = Path(profile) / "home"
        local, roaming = home / "AppData" / "Local", home / "AppData" / "Roaming"
        local.mkdir(parents=True)
        roaming.mkdir()
        env.update(LOCALAPPDATA=str(local), APPDATA=str(roaming), USERPROFILE=str(home), HOME=str(home))
        with sync_playwright() as api:
            context = api.chromium.launch_persistent_context(
                user_data_dir=Path(profile) / "browser-data", channel="msedge", executable_path=edge, headless=True, env=env,
                offline=public_route is None, java_script_enabled=False, accept_downloads=False,
                service_workers="block", timeout=15000, chromium_sandbox=True,
                args=["--disable-background-networking", "--no-first-run", "--disable-sync", "--disable-features=msEdgeFirstRunExperience,msEdgeImportOnLaunch"])
            try:
                context.route("**/*", public_route or (lambda route: route.abort()))
                context.set_default_timeout(1800)
                yield context
            finally:
                context.close()


def compare(pages, checkpoint):
    if not 2 <= len(pages) <= 6 or any(len(s) > 262144 for s in pages):
        raise ValueError("需要 2 至 6 个小型 HTML 文件")
    output = []
    with isolated_edge(checkpoint) as context:
        page = context.pages[0]
        for body in pages:
            checkpoint()
            if re.search(r"<\s*(?:script|iframe|object|embed|meta\b[^>]*http-equiv)", body, re.I):
                raise ValueError("仅支持静态 HTML")
            page.set_content(
                """<meta http-equiv="Content-Security-Policy" content="default-src 'none'">"""
                + body, wait_until="domcontentloaded")
            main = page.get_by_role("main")
            main.wait_for(state="visible")
            heading = main.get_by_role("heading", level=1).inner_text().strip()
            detail = main.locator("p").first.inner_text().strip()
            if not heading or not detail or page.url != "about:blank" or len(context.pages) != 1:
                raise ValueError("网页范围或信息不完整")
            output.append(f"{heading[:48]} · {detail[:120]}")
    return "；".join(output)
