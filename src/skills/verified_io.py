"""Small, deterministic postconditions for the built-in Windows skills."""
from __future__ import annotations

import os
import re
import tempfile
from decimal import Decimal, DecimalException, localcontext
from pathlib import Path
from typing import Callable

from src.common.paths import SANDBOX_DIR


def sandbox_text(path: str | Path, *, new: bool = False) -> Path:
    """Only plain .txt files in existing real sandbox directories."""
    p = Path(path)
    root = SANDBOX_DIR.resolve(strict=True)
    if (root != SANDBOX_DIR.absolute() or not p.is_absolute() or not p.is_relative_to(root)
            or p.resolve() != p or p.suffix.lower() != ".txt" or p.is_reserved()
            or any(":" in part or part.endswith((" ", ".")) or part == ".."
                   for part in p.parts[1:])):
        raise ValueError("只允许沙盒现有目录下的普通文本文件")
    if not p.parent.is_dir() or p.is_symlink() or p.is_junction():
        raise ValueError("无法确认文件归属")
    if new and p.exists():
        raise FileExistsError("目标已存在，已保留原文件")
    if not new and (not p.is_file() or p.stat().st_size > 65536):
        raise ValueError("源文件不存在或超过 64 KiB")
    return p


def publish_new_text(path: str | Path, content: str, stopped: Callable[[], bool]) -> None:
    """Publish a verified same-volume temporary file. Windows rename never replaces."""
    dst = sandbox_text(path, new=True)
    if not content or stopped():
        raise InterruptedError("已取消或缺少可验证的文本")
    payload = content.encode("utf-8")
    stage = None
    try:
        with tempfile.NamedTemporaryFile(dir=dst.parent, prefix=".sd-", suffix=".tmp",
                                         delete=False) as fp:
            stage = Path(fp.name)
            fp.write(payload)
            fp.flush()
            os.fsync(fp.fileno())
        if stage.read_bytes() != payload:
            raise OSError("暂存文件回读不一致")
        sandbox_text(dst, new=True)
        if stopped():
            raise InterruptedError("发布前任务已取消")
        if os.name == "nt":
            stage.rename(dst)
            stage = None
        else:
            os.link(stage, dst)
        if dst.read_bytes() != payload:
            raise OSError("文件已创建，回读不一致，请核实")
    finally:
        if stage is not None:
            stage.unlink(missing_ok=True)


def normalized_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def matches_document(actual: str | None, expected: str) -> bool:
    # Some UIA TextPattern providers expose a final paragraph terminator.
    if actual is None:
        return False
    a, b = normalized_text(actual), normalized_text(expected)
    return a == b or (not b.endswith("\n") and a == b + "\n")


def expression_value(expression: str) -> Decimal:
    """Validate decimal arithmetic without evaluating executable user input."""
    expr = expression.strip().replace("×", "*").replace("÷", "/")
    number = r"[0-9]{1,32}(?:\.[0-9]{1,32})?"
    if len(expr) > 200 or not re.fullmatch(rf"{number}(?:[ \t]*[-+*/][ \t]*{number})+", expr):
        raise ValueError("仅支持完整的十进制四则表达式")
    parts = re.split(r"([-+*/])", expr)
    with localcontext() as context:
        context.prec = 32
        total, term = Decimal(0), Decimal(parts[0])
        for op, literal in zip(parts[1::2], parts[2::2]):
            rhs = Decimal(literal)
            if op == "*":
                term *= rhs
            elif op == "/":
                if rhs == 0:
                    raise ValueError("除数不能是零")
                term /= rhs
            else:
                total += term
                term = rhs if op == "+" else -rhs
        return total + term


def matches_result(display: str, expression: str) -> bool:
    value = display.strip().replace("−", "-")
    if not re.fullmatch(r"-?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?", value):
        return False
    try:
        return Decimal(value.replace(",", "")) == expression_value(expression)
    except (DecimalException, ValueError):
        return False
