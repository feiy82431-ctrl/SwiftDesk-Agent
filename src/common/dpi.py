"""Per-Monitor DPI Awareness v2 and physical monitor coordinate helpers."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass

DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
MDT_EFFECTIVE_DPI = 0
MONITOR_DEFAULTTONEAREST = 2

_dpi_initialized = False


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


@dataclass(frozen=True)
class DisplayMetrics:
    width_px: int
    height_px: int
    dpi_x: int
    dpi_y: int
    scale_percent: int
    dpi_aware_v2: bool


def is_per_monitor_v2(hwnd: int | None = None) -> bool:
    """Read back the actual thread or HWND context, including manifest settings."""
    u = ctypes.WinDLL("user32", use_last_error=True)
    get = u.GetWindowDpiAwarenessContext if hwnd is not None else u.GetThreadDpiAwarenessContext
    get.argtypes = [wintypes.HWND] if hwnd is not None else []
    get.restype = ctypes.c_void_p
    eq = u.AreDpiAwarenessContextsEqual
    eq.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    eq.restype = wintypes.BOOL
    ctx = get(hwnd) if hwnd is not None else get()
    return bool(ctx and eq(ctx, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))


def enable_per_monitor_dpi_aware_v2() -> bool:
    global _dpi_initialized
    try:
        if not _dpi_initialized and not is_per_monitor_v2():
            setter = ctypes.windll.user32.SetProcessDpiAwarenessContext
            setter.argtypes = [ctypes.c_void_p]
            setter.restype = wintypes.BOOL
            setter(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
        _dpi_initialized = is_per_monitor_v2()
        return _dpi_initialized
    except (AttributeError, OSError):
        return False


def get_primary_display_metrics() -> DisplayMetrics:
    """Return physical primary display resolution and effective DPI."""
    aware = enable_per_monitor_dpi_aware_v2()
    user32 = ctypes.windll.user32
    shcore = ctypes.windll.shcore

    width = int(user32.GetSystemMetrics(0))   # SM_CXSCREEN (physical when DPI-aware)
    height = int(user32.GetSystemMetrics(1))  # SM_CYSCREEN

    pt = _POINT(1, 1)
    user32.MonitorFromPoint.argtypes = [_POINT, wintypes.DWORD]
    user32.MonitorFromPoint.restype = wintypes.HMONITOR
    hmon = user32.MonitorFromPoint(pt, MONITOR_DEFAULTTONEAREST)

    dpi_x = ctypes.c_uint(96)
    dpi_y = ctypes.c_uint(96)
    try:
        shcore.GetDpiForMonitor.argtypes = [
            wintypes.HMONITOR,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint),
        ]
        shcore.GetDpiForMonitor.restype = ctypes.c_long
        shcore.GetDpiForMonitor(hmon, MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
    except Exception:
        pass

    scale = round((dpi_x.value / 96.0) * 100)
    return DisplayMetrics(
        width_px=width,
        height_px=height,
        dpi_x=dpi_x.value,
        dpi_y=dpi_y.value,
        scale_percent=scale,
        dpi_aware_v2=aware,
    )


def get_window_physical_rect(hwnd: int) -> tuple[int, int, int, int]:
    """Return (left, top, right, bottom) in physical screen pixels."""
    enable_per_monitor_dpi_aware_v2()
    rect = _RECT()
    # Prefer DwmGetWindowAttribute(DWMWA_EXTENDED_FRAME_BOUNDS=9) to exclude invisible drop shadow
    try:
        dwmapi = ctypes.windll.dwmapi
        hr = dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            wintypes.DWORD(9),
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if hr == 0 and (rect.right > rect.left) and (rect.bottom > rect.top):
            return (rect.left, rect.top, rect.right, rect.bottom)
    except Exception:
        pass
    ctypes.windll.user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect))
    return (rect.left, rect.top, rect.right, rect.bottom)
