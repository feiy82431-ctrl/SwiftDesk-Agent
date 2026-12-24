"""Read-only Real UIA Page Evidence Verifier for T4 Browser Search.

Abolishes model-text-echo verification (which caused the Phase 2 seg_02 r5 lockscreen false positive).
Instead, verifies T4 strictly from read-only OS & Edge UIA ground truth:
1. Desktop must be unlocked (`probe_desktop_state()["locked"] == False`).
2. Edge/Chrome target window must be visible, non-minimized, non-cloaked, and unoccluded
   at its content center (`WindowFromPoint` belongs to the browser window/process).
3. Address bar UIA control must hold a real search-results URL (`bing.com/search` with query terms,
   NOT merely the bare homepage `cn.bing.com/`).
4. Window/Document title must contain the query terms (NOT merely `"必应"`).
5. Real UIA result-area controls (`HyperlinkControl` / `Heading` / `TextControl` inside `DocumentControl`,
   excluding navigation/search-input chrome) must contain >= 1 genuine relevant search result title.

Strictly read-only: NEVER clicks, types, focuses, or alters browser state or permissions.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import re
from typing import Any
from urllib.parse import unquote

from src.safety.desktop_guard import _get_window_cloaked, probe_desktop_state

_u32 = ctypes.WinDLL("user32", use_last_error=True)
_u32.WindowFromPoint.argtypes = [wintypes.POINT]
_u32.WindowFromPoint.restype = wintypes.HWND
_u32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
_u32.GetAncestor.restype = wintypes.HWND
_u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_u32.GetWindowThreadProcessId.restype = wintypes.DWORD
_u32.IsIconic.argtypes = [wintypes.HWND]
_u32.IsIconic.restype = wintypes.BOOL
_u32.IsWindowVisible.argtypes = [wintypes.HWND]
_u32.IsWindowVisible.restype = wintypes.BOOL

GA_ROOT = 2

NAV_BLACKLIST = frozenset({
    "全部", "图片", "视频", "资讯", "地图", "购物", "学术", "词典", "翻译", "更多",
    "必应", "microsoft bing", "bing", "登录", "奖励", "搜索", "国内版", "国际版",
    "all", "images", "videos", "news", "maps", "shopping", "sign in", "copilot",
    "清除", "使用键盘搜索", "使用语音搜索", "使用图像搜索", "安全搜索", "日期", "筛选",
    "hybrid computer use microsoft",
})


def _is_window_unoccluded_at_content_center(hwnd: int, rect: list[int], browser_pid: int) -> tuple[bool, dict[str, Any]]:
    """Read-only hit-test at browser content center (and two offsets) to detect full occlusion."""
    l, t, r, b = rect
    w = r - l
    h = b - t
    if w < 120 or h < 120:
        return False, {"reason": "window_too_small", "rect": rect}
    # Sample 3 points inside main content area (below browser chrome/tabs/address bar)
    pts = [
        (l + int(w * 0.35), t + int(h * 0.45)),
        (l + int(w * 0.50), t + int(h * 0.55)),
        (l + int(w * 0.35), t + int(h * 0.65)),
    ]
    hits = 0
    details: list[dict[str, Any]] = []
    for px, py in pts:
        h_pt = int(_u32.WindowFromPoint(wintypes.POINT(px, py)) or 0)
        root_pt = int(_u32.GetAncestor(wintypes.HWND(h_pt), GA_ROOT) or 0) if h_pt else 0
        pt_pid = wintypes.DWORD(0)
        if root_pt:
            _u32.GetWindowThreadProcessId(wintypes.HWND(root_pt), ctypes.byref(pt_pid))
        same = (root_pt == hwnd) or (pt_pid.value == browser_pid and browser_pid > 0)
        if same:
            hits += 1
        details.append({"pt": [px, py], "root_hwnd": hex(root_pt), "root_pid": int(pt_pid.value), "same_browser": same})
    return (hits >= 2), {"hits": hits, "samples": details}


def _collect_edge_uia_page_evidence(hwnd: int, max_nodes: int = 420) -> dict[str, Any]:
    """Read-only UIA inspection of Edge window: address bar URL, document title, and result links."""
    import _ctypes
    import uiautomation as auto

    last_err: str | None = None
    for attempt in range(2):
        try:
            with auto.UIAutomationInitializerInThread():
                win = auto.ControlFromHandle(int(hwnd))
                if not win:
                    return {"ok": False, "error": "ControlFromHandle_none"}

                win_title = str(win.Name or "").strip()
                address_url = ""
                doc_name = ""
                doc_ctrl = None

                # Pass 1A: Locate real web DocumentControl (skip empty Edge WebView placeholders)
                for found_idx in range(1, 7):
                    cand_doc = win.DocumentControl(searchDepth=18, foundIndex=found_idx)
                    if not cand_doc.Exists(0.45, 0.05):
                        break
                    val_url = ""
                    try:
                        vp = cand_doc.GetPattern(auto.PatternId.ValuePattern)
                        if vp and vp.Value:
                            val_url = str(vp.Value).strip()
                    except _ctypes.COMError:
                        raise
                    except Exception:
                        pass
                    dname = str(cand_doc.Name or "").strip()
                    if val_url.startswith("http") or (dname and cand_doc.ClassName != "WebView"):
                        doc_ctrl = cand_doc
                        doc_name = dname
                        if val_url.startswith("http"):
                            address_url = val_url
                        break

                # Pass 1B: Also read Address Bar EditControl directly (prefer explicit address bar URL if present)
                addr_edit = win.EditControl(RegexName=r".*(地址|Address|搜索栏).*", searchDepth=14)
                if addr_edit.Exists(0.4, 0.05):
                    try:
                        vp = addr_edit.GetPattern(auto.PatternId.ValuePattern)
                        if vp and vp.Value:
                            raw_bar = str(vp.Value).strip()
                            if raw_bar:
                                address_url = raw_bar if raw_bar.startswith("http") else (address_url or f"https://{raw_bar}")
                    except _ctypes.COMError:
                        raise
                    except Exception:
                        pass

                # Pass 2 (inside real DocumentControl): extract real search result links/headings
                result_candidates: list[str] = []
                seen_norm: set[str] = set()
                if doc_ctrl is not None:
                    dq: list[tuple[Any, int]] = [(doc_ctrl, 0)]
                    dvis = 0
                    while dq and dvis < max_nodes and len(result_candidates) < 25:
                        node, depth = dq.pop(0)
                        dvis += 1
                        try:
                            ct = node.ControlTypeName or ""
                            name = str(node.Name or "").strip()
                            # Bing organic results appear as HyperlinkControl or TextControl inside results list
                            if ct in ("HyperlinkControl", "TextControl") and len(name) >= 12:
                                norm = re.sub(r"\s+", " ", name).strip().lower()
                                if norm not in seen_norm and norm not in NAV_BLACKLIST:
                                    if not re.fullmatch(r"https?://\S+", norm):
                                        seen_norm.add(norm)
                                        result_candidates.append(name[:180])
                            if depth < 14:
                                for ch in node.GetChildren():
                                    dq.append((ch, depth + 1))
                        except _ctypes.COMError:
                            raise
                        except Exception:
                            continue

                return {
                    "ok": True,
                    "attempt": attempt + 1,
                    "window_title": win_title,
                    "document_name": doc_name,
                    "address_url": address_url,
                    "result_candidates": result_candidates,
                }
        except _ctypes.COMError as ce:
            last_err = f"COMError:{ce}"
        except Exception as exc:
            last_err = f"{type(exc).__name__}:{exc}"
    return {"ok": False, "error": last_err or "uia_read_failed"}


def evaluate_t4_page_evidence(
    desktop_probe: dict[str, Any],
    browser_window: dict[str, Any] | None,
    unoccluded: bool,
    uia_evidence: dict[str, Any],
    required_terms: tuple[str, ...] = ("hybrid", "microsoft"),
    optional_terms: tuple[str, ...] = ("computer", "use", "github", "hcu"),
) -> tuple[bool, str, dict[str, Any]]:
    """Pure evaluation function over read-only evidence (100% unit-testable without model echo!)."""
    if desktop_probe.get("locked"):
        return (
            False,
            f"blocked:desktop_locked({desktop_probe.get('reasons')})",
            {"desktop_locked": True, "reasons": desktop_probe.get("reasons")},
        )

    if not browser_window:
        return False, "no_visible_browser_window", {"desktop_locked": False, "browser_found": False}

    if browser_window.get("is_minimized"):
        return False, "browser_window_minimized", {"desktop_locked": False, "browser_minimized": True}

    if browser_window.get("cloaked", 0) != 0:
        return False, f"browser_window_cloaked({browser_window.get('cloaked')})", {"desktop_locked": False, "browser_cloaked": True}

    if not unoccluded:
        return False, "browser_window_occluded", {"desktop_locked": False, "unoccluded": False}

    if not uia_evidence.get("ok"):
        return False, f"uia_evidence_failed({uia_evidence.get('error')})", {"desktop_locked": False, "uia_ok": False}

    url_raw = str(uia_evidence.get("address_url") or "")
    url_dec = unquote(url_raw).lower()
    win_title = str(uia_evidence.get("window_title") or "")
    doc_name = str(uia_evidence.get("document_name") or "")
    title_combined = f"{win_title} {doc_name}".lower()

    # 1. URL must be a real search results endpoint (NOT bare cn.bing.com homepage!)
    url_is_bing_search = ("bing.com/search" in url_dec) or ("/search?" in url_dec and "q=" in url_dec)
    url_has_query = any(t in url_dec for t in required_terms) and (
        sum(1 for t in (required_terms + optional_terms) if t in url_dec) >= 2
    )
    url_ok = url_is_bing_search and url_has_query

    # 2. Title must carry the query (not just generic "必应")
    title_ok = (
        any(t in title_combined for t in required_terms)
        and sum(1 for t in (required_terms + optional_terms) if t in title_combined) >= 2
    )

    # 3. Real result-area controls must include >= 1 substantive relevant result title
    candidates = [str(c).strip() for c in (uia_evidence.get("result_candidates") or []) if str(c).strip()]
    matched_results: list[str] = []
    for c in candidates:
        cl = c.lower()
        # Exclude raw query verbatim echo in search box if it somehow slipped through
        if cl in ("hybrid computer use microsoft", "hybrid computer use microsoft - 搜索", "hybrid computer use microsoft - bing"):
            continue
        score = sum(1 for t in (required_terms + optional_terms) if t in cl)
        if len(c) >= 12 and score >= 2:
            matched_results.append(c)

    results_ok = len(matched_results) >= 1
    passed = bool(url_ok and title_ok and results_ok)

    detail = (
        f"locked=False unoccluded={unoccluded} url_ok={url_ok} title_ok={title_ok} "
        f"uia_results={len(matched_results)}/{len(candidates)} "
        f"url='{url_raw[:90]}' top_result='{(matched_results[0][:70] if matched_results else '')}'"
    )
    structured = {
        "desktop_locked": False,
        "unoccluded": unoccluded,
        "url_ok": url_ok,
        "title_ok": title_ok,
        "results_ok": results_ok,
        "address_url": url_raw[:240],
        "window_title": win_title[:160],
        "document_name": doc_name[:160],
        "matched_result_count": len(matched_results),
        "total_uia_candidates": len(candidates),
        "top_matched_results": matched_results[:3],
    }
    return passed, detail, structured


def verify_t4_browser_search_readonly(
    baseline_browser_hwnds: set[int] | None = None,
    required_terms: tuple[str, ...] = ("hybrid", "microsoft"),
) -> tuple[bool, str, dict[str, Any]]:
    """Live read-only T4 verifier inspecting desktop lock state + Edge UIA address bar, title & results."""
    from src.mcp.swiftdesk_core_mcp import list_visible_windows

    desktop_probe = probe_desktop_state(include_ram=False)
    if desktop_probe.get("locked"):
        return evaluate_t4_page_evidence(desktop_probe, None, False, {}, required_terms=required_terms)

    wins = list_visible_windows()
    base = baseline_browser_hwnds or set()
    browser_wins = [
        w for w in wins
        if w["process_name"].lower() in ("msedge.exe", "chrome.exe")
    ]
    # Prefer newly spawned test browser windows, then ones matching search terms / Bing
    def _rank(w: dict[str, Any]) -> tuple[int, int, int]:
        is_new = 1 if w["hwnd"] not in base else 0
        t_low = w["title"].lower()
        has_q = 1 if any(k in t_low for k in ("hybrid", "computer", "bing", "必应")) else 0
        is_fg = 1 if w.get("is_foreground") else 0
        return (is_new, has_q, is_fg)

    browser_wins.sort(key=_rank, reverse=True)
    if not browser_wins:
        return evaluate_t4_page_evidence(desktop_probe, None, False, {}, required_terms=required_terms)

    # Evaluate up to top 2 candidate browser windows (preferring newly created one)
    best_fail: tuple[bool, str, dict[str, Any]] | None = None
    for cand in browser_wins[:2]:
        hwnd = int(cand["hwnd"])
        cand_info = dict(cand)
        cand_info["cloaked"] = _get_window_cloaked(hwnd)
        cand_info["is_minimized"] = bool(_u32.IsIconic(wintypes.HWND(hwnd)))
        unoccluded, occ_meta = _is_window_unoccluded_at_content_center(
            hwnd, cand["rect_physical"], int(cand.get("pid") or 0)
        )
        uia_ev = _collect_edge_uia_page_evidence(hwnd) if (not cand_info["is_minimized"] and cand_info["cloaked"] == 0 and unoccluded) else {"ok": False, "error": "skipped_invisible_or_occluded"}
        ok, detail, structured = evaluate_t4_page_evidence(
            desktop_probe=desktop_probe,
            browser_window=cand_info,
            unoccluded=unoccluded,
            uia_evidence=uia_ev,
            required_terms=required_terms,
        )
        structured["hwnd"] = hex(hwnd)
        structured["occlusion_check"] = occ_meta
        if ok:
            return True, detail, structured
        if best_fail is None:
            best_fail = (False, detail, structured)

    assert best_fail is not None
    return best_fail
