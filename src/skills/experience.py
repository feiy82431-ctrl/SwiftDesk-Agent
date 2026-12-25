"""Redacted, version-specific observations. No prompt-derived templates are enabled."""
from __future__ import annotations

from hashlib import sha256
from statistics import median


def revision(skill_id, content):
    return sha256(skill_id.encode() + b"\0" + content).hexdigest()[:16]


def quality(history, version):
    """Newest first. Only completed L0 tasks count. Never score cancelled/blocked work."""
    records = [h for h in history if h.get("skill_revision") == version and h.get("executed_mode") == "l0_hot"]
    wins = [h["wall_ms"] for h in records if h.get("success")]
    return {
        "samples": len(records), "wins": len(wins), "frequent": len(wins) >= 3,
        "median_ms": round(median(wins), 1) if wins else None,
        "needs_review": len(records) >= 2 and all(not h["success"] for h in records[:2]),
    }


# The only strings permitted in stored action traces. User-provided YAML can contain arbitrary keys.
ACTIONS = {
    "confirm_new_document": "核对新建空白文档",
    "open_or_focus": "打开或切换应用", "launch_app": "启动应用", "focus_window": "确认前台窗口", "calc_enter_expression": "执行计算",
    "read_control": "核对控件读数", "send_keys": "执行快捷键", "input_chinese": "输入并验证文本",
    "save_notepad_file": "核对并保存副本", "inventory": "检查文件", "pdf": "核对页数",
    "archive": "分类归档", "report": "生成并回读报告", "verify": "复核源文件",
    "mkdir": "创建并核对目录", "count": "统计文件", "find": "查找文件", "duplicates": "比对重复内容", "sales": "汇总金额",
    "web_load": "加载公开网页", "web_link": "打开目录链接", "web_read": "核对网页正文",
    "dom_open": "连接隔离 Edge", "dom_select": "设置表单选项",
    "dom_observe": "读取网页选项", "dom_verify": "逐项核验网页",
    "edge": "读取独立 Edge 页面", "uia_click": "操作控件", "read_file_expr": "读取算式",
}


def trace(result):
    if not result or not result.success:
        return []
    return [s["action"] for s in result.step_logs[:64] if s.get("ok") and s.get("action") in ACTIONS]
