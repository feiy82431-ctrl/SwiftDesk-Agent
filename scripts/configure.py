"""Materialize machine-local paths without bundling any local state."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "templates"


def main():
    parser = argparse.ArgumentParser(description="Initialize an unpacked SwiftDesk source tree")
    parser.add_argument("--refresh", action="store_true", help="Update generated paths after reviewing templates.")
    args = parser.parse_args()
    if sys.platform != "win32":
        raise SystemExit("Windows 11 is required.")
    for folder in (".cache", "logs", "sandbox_test", "bin/hcu"):
        (ROOT / folder).mkdir(parents=True, exist_ok=True)
    native = str(ROOT)
    if any(ch in native for ch in "%!&|^<>"):
        raise SystemExit("Use a directory without shell metacharacters.")

    def template(name):
        return (TEMPLATES / (name + ".in")).read_text("utf-8")

    def local_json(name):
        return json.loads(template(name).replace("@ROOT@", ROOT.as_posix())
                          .replace("@ROOT_NATIVE@", json.dumps(native)[1:-1]))

    def as_json(obj):
        return json.dumps(obj, ensure_ascii=False, indent=2) + "\n"

    hooks = local_json("hooks.json")
    cmd = subprocess.list2cmdline([str(ROOT / ".venv/Scripts/python.exe"), "-S", "-I",
                                   str(ROOT / ".agents/hooks/pre_tool_guard.py")])
    for block in hooks.values():
        for rule in block["PreToolUse"]:
            for item in rule["hooks"]:
                item["command"] = cmd
    hook = template("pre_tool_guard.py")
    values = {"SANDBOX": str(ROOT / "sandbox_test").lower(),
              "SKILLS": str(ROOT / ".agents/skills").lower() + "\\",
              "LOCK": str(ROOT / "config/benchmark_lock.json"),
              "RUNTIME": str(ROOT / "config/ui_ipc_runtime.json"), "ROOT": native}
    for key, val in values.items():
        hook = hook.replace("@" + key + "@", 'r"' + val + '"' if not val.endswith("\\") else repr(val))
    compile(hook, "pre_tool_guard.py", "exec")
    mcp = as_json(local_json("mcp_config.json"))
    generated = {".agents/hooks/pre_tool_guard.py": hook,
                 ".agents/hooks.json": as_json(hooks),
                 ".agents/mcp_config.json": mcp,
                 "config/desktop_runtime/.agents/hooks.json": as_json(hooks),
                 "config/desktop_runtime/.agents/mcp_config.json": mcp,
                 "config/mcp_profile_hcu.json": mcp}
    for name in ["mcp_profile_cua.json", "mcp_profile_cua_t3_shortcut.json"]:
        generated["config/" + name] = as_json(local_json(name))
    for name, content in generated.items():
        target = ROOT / name
        if target.resolve() != target:
            raise SystemExit(f"Refusing linked target {name}")
        if target.exists() and target.read_text("utf-8") != content and not args.refresh:
            raise SystemExit(f"Review local changes to {name} before using --refresh")
    for name, content in generated.items():
        target = ROOT / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
    lock = ROOT / "config/benchmark_lock.json"
    if not lock.exists():
        with lock.open("x", encoding="utf-8") as fp:
            fp.write('{"active":false}\n')
    print("SwiftDesk configuration ready.")


if __name__ == "__main__":
    main()
