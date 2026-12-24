"""Strict, whole-command Mandarin arithmetic for the existing verified Calculator skill."""
from __future__ import annotations

import re

_DIGITS = "零一二三四五六七八九"
_OPERATORS = {"加": "+", "加上": "+", "减": "-", "减去": "-", "乘": "*", "乘以": "*", "除以": "/"}
_PREFIX = re.compile(
    r"(?:请\s*)?(?:帮我\s*)?(?:(?:打开|用|使用)?\s*(?:Windows\s*)?计算器[，,\s]*并?"
    r"(?:计算|算一下|算|运算)?|计算|算一下|算算)\s*[:：]?\s*", re.I)
_PART = re.compile(r"([0-9]+(?:\.[0-9]+)?|[零〇一二两三四五六七八九十百千]+)"
                   r"\s*(加上?|减去?|乘以?|除以|[+\-*/×÷])?\s*")


def _integer(s: str) -> str:
    if s[0].isascii():
        return s
    s = s.replace("〇", "零").replace("两", "二")
    if all(c in _DIGITS for c in s):
        return "".join(str(_DIGITS.index(c)) for c in s)
    if s.startswith("十"):
        s = "一" + s
    value, previous, offset = 0, 10000, 0
    for token in re.finditer(r"(零?)([一二三四五六七八九])([千百十]?)", s):
        if token.start() != offset:
            raise ValueError
        unit = {"千": 1000, "百": 100, "十": 10, "": 1}[token[3]]
        if unit >= previous or bool(token[1]) != bool(value and previous > unit * 10):
            raise ValueError
        value += _DIGITS.index(token[2]) * unit
        previous, offset = unit, token.end()
    if not value or offset != len(s):
        raise ValueError
    return str(value)


def calculator_prompt(text: str) -> str:
    if len(text) > 240 or (prefix := _PREFIX.match(text)) is None:
        return text
    body = text[prefix.end():].removesuffix("。").strip()
    parts = []
    offset = 0
    while offset < len(body):
        m = _PART.match(body, offset)
        if not m or (not m[2] and m.end() != len(body)):
            return text
        try:
            parts.append(_integer(m[1]))
        except ValueError:
            return text
        if m[2]:
            parts.append(_OPERATORS.get(m[2], m[2]))
        offset = m.end()
    if len(parts) < 3 or len(parts) % 2 == 0:
        return text
    return "计算器计算 " + "".join(parts)
