"""Private, local Windows IPC descriptors and single desktop-client ownership."""
from __future__ import annotations

import ctypes
from ctypes import wintypes as w
from contextlib import contextmanager
import json
import msvcrt
import os
from pathlib import Path
import uuid

import psutil

from src.common.paths import ROOT_DIR


class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", w.DWORD), ("descriptor", w.LPVOID), ("inherit", w.BOOL)]


_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_security = ctypes.WinDLL("advapi32", use_last_error=True)
_convert = _security.ConvertStringSecurityDescriptorToSecurityDescriptorW
_convert.argtypes = [w.LPCWSTR, w.DWORD, ctypes.POINTER(w.LPVOID), w.LPVOID]
_convert.restype = w.BOOL
_kernel.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.POINTER(SECURITY_ATTRIBUTES),
                                w.DWORD, w.DWORD, w.HANDLE]
_kernel.CreateFileW.restype = w.HANDLE
_kernel.CreateMutexW.argtypes = [w.LPVOID, w.BOOL, w.LPCWSTR]
_kernel.CreateMutexW.restype = w.HANDLE
_kernel.LocalFree.argtypes = [w.LPVOID]
_kernel.LocalFree.restype = w.LPVOID
_kernel.CloseHandle.argtypes = [w.HANDLE]


def private_json(path: Path, data: dict):
    if not path.resolve().is_relative_to(ROOT_DIR) or path.is_symlink():
        raise ValueError("IPC 描述文件必须位于项目内")
    path.parent.mkdir(exist_ok=True, parents=True)
    tmp = path.with_name("." + uuid.uuid4().hex + ".tmp")
    descriptor = w.LPVOID()
    # Protected DACL, file owner and LocalSystem only. Never create a public temp file.
    if not _convert("D:P(A;;FA;;;OW)(A;;FA;;;SY)", 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        sa = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), descriptor, False)
        handle = _kernel.CreateFileW(str(tmp), 0x40000000, 0, ctypes.byref(sa), 1, 0x80, None)
        if handle == w.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            try:
                fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
            except Exception:
                _kernel.CloseHandle(handle)
                raise
            with os.fdopen(fd, "wb") as fp:
                fp.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    finally:
        _kernel.LocalFree(descriptor)


@contextmanager
def single_client(runtime: Path):
    ctypes.set_last_error(0)
    handle = _kernel.CreateMutexW(None, False, r"Local\SwiftDeskDesktopClient")
    error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(error)
    try:
        if error == 183:
            raise RuntimeError("SwiftDesk 已有运行实例")
        if not runtime.resolve().is_relative_to(ROOT_DIR):
            raise ValueError("运行文件路径超出项目目录")
        if runtime.exists():
            pid = int(json.loads(runtime.read_text(encoding="utf-8-sig"))["pid"])
            if psutil.pid_exists(pid):
                raise RuntimeError("旧版客户端仍在运行，保留其配置")
        yield
    finally:
        _kernel.CloseHandle(handle)
