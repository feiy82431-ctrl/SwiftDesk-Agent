"""Bounded, create-only office workflows on explicit sandbox cases."""
from __future__ import annotations

from decimal import Decimal
import hashlib
import io
from pathlib import Path
import re
import tempfile
import time
import zipfile

from src.common.paths import SANDBOX_DIR
from src.safety.desktop_guard import check_desktop_input_safe
from src.safety.kill_switch import is_kill_switch_active
from src.safety.resources import available_mb, MIN_AVAILABLE_MB

ACTIONS = {
    "列出文件": "inventory", "分类归档并编号副本": "archive",
    "汇总Excel到Word": "report", "核对PDF页数": "pdf",
    "用Edge对比网页": "compare", "汇总Excel金额": "sales",
    "统计文件": "count", "查找重复文件": "duplicates", "整理办公资料": "bundle",
}
INTENT = re.compile(r"(?:请)?(?:在)?办公沙盒(?:「([\w-]{1,48})」| *([\w-]{1,48}?))[，, ]*"
                    r"((?:" + "|".join(ACTIONS) + r"|查找文件|创建文件夹).*)")
READ_ONLY = {"inventory", "pdf", "sales", "count", "duplicates", "find"}
SEPARATOR = re.compile(r" *(?:[，,] *)?(?:然后|接着|再|并且|并) *")
OPERATION = re.compile(r"(?:(查找文件|创建文件夹)「([\w .-]{1,48})」|(" + "|".join(ACTIONS) + r"))")


def parse(prompt):
    if len(prompt) > 512:
        return None
    match = INTENT.fullmatch(prompt.strip().removesuffix("。"))
    if not match:
        return None
    quoted, bare, body = match.groups()
    plan = []
    query = ""
    while True:
        operation = OPERATION.match(body)
        if not operation or len(plan) == 4:
            return None
        verb, arg, simple = operation.groups()
        if verb:
            if not arg.strip() or arg != arg.strip():
                return None
            query = arg
            plan.append("find" if verb == "查找文件" else "mkdir")
        else:
            plan.append(ACTIONS[simple])
        if operation.end() == len(body):
            break
        sep = SEPARATOR.match(body, operation.end())
        if not sep:
            return None
        body = body[sep.end():]
    if len(plan) > 1 and (len(plan) != len(set(plan)) or not set(plan) <= READ_ONLY):
        return None
    return quoted or bare, tuple(plan), query


TYPES = {".txt", ".csv", ".docx", ".xlsx", ".pdf", ".html"}
LIMIT = 4 * 1024 * 1024


def checked(path: Path, directory=False):
    if (not path.is_relative_to(SANDBOX_DIR) or path.is_reserved() or
            path.resolve() != path.absolute() or path.is_symlink() or path.is_junction() or
            any(":" in part or part.endswith((" ", ".")) or part == ".." for part in path.parts[1:])):
        raise ValueError("沙盒路径不明确")
    if directory:
        if not path.is_dir():
            raise ValueError("缺少办公案例目录")
    elif (not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_size > LIMIT):
        raise ValueError("仅处理 4 MiB 以内的普通文件")
    return path


def _read(path):
    with checked(path).open("rb") as source:
        data = source.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("文件超过上限")
    return data


def _commit(output, data, checkpoint):
    """Verified content is a checkpoint. Never replace a conflicting destination."""
    if len(data) > LIMIT:
        raise ValueError("输出超过上限")
    if output.exists():
        if _read(output) == data:
            return False
        raise FileExistsError("已保留不一致的目标文件")
    checkpoint()
    parent = checked(output.parent, directory=True)
    with tempfile.TemporaryDirectory(dir=parent, prefix=".swift-") as temp:
        pending = Path(temp) / "new"
        pending.write_bytes(data)
        if _read(pending) != data:
            raise OSError("暂存校验失败")
        checkpoint()
        checked(parent, directory=True)
        pending.rename(output)  # Windows fails if another writer created output
    if _read(output) != data:
        raise OSError("发布后校验失败")
    return True


def _office_zip(data):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        if len(z.infolist()) > 256 or sum(i.file_size for i in z.infolist()) > 16 * 1024**2:
            raise ValueError("Office 包过大")
        if any(i.filename.endswith(("vbaProject.bin", ".exe")) for i in z.infolist()):
            raise ValueError("不支持嵌入程序")
    return io.BytesIO(data)


def _sales(data, checkpoint):
    import openpyxl
    book = openpyxl.load_workbook(_office_zip(data), read_only=True, keep_links=False)
    try:
        if len(book.worksheets) != 1:
            raise ValueError("需要一张明细表")
        sheet = book.worksheets[0]
        sheet.reset_dimensions()
        entries = sheet.iter_rows(values_only=True)
        if next(entries, None) != ("项目", "金额"):
            raise ValueError("列名应为项目、金额")
        total = Decimal(0)
        n = 0
        for n, row in enumerate(entries, 1):
            if n % 32 == 0:
                checkpoint()
            if (n > 2000 or len(row) != 2 or not isinstance(row[0], str)
                    or not row[0].strip() or row[0].startswith("=")
                    or type(row[1]) not in (int, float) or abs(row[1]) > 10**10):
                raise ValueError("明细行无效或超过 2000 行")
            amount = Decimal(str(row[1]))
            if not amount.is_finite() or amount != amount.quantize(Decimal("0.01")):
                raise ValueError("金额应精确到分")
            total += amount
        if not n:
            raise ValueError("无明细")
        return f"共 {n} 项，合计 {total:.2f} 元"
    finally:
        book.close()


def _report(data, root, checkpoint):
    from docx import Document
    summary = _sales(data, checkpoint)
    output = root / "汇总.docx"
    expected = ["金额汇总", summary]
    if not output.exists():
        doc = Document()
        doc.add_heading(expected[0], 0)
        doc.add_paragraph(summary)
        stream = io.BytesIO()
        doc.save(stream)
        if [p.text for p in Document(_office_zip(stream.getvalue())).paragraphs] != expected:
            raise OSError("暂存报告校验失败")
        _commit(output, stream.getvalue(), checkpoint)
    result = Document(_office_zip(_read(output)))
    if [p.text for p in result.paragraphs] != expected or result.tables:
        raise FileExistsError("已有报告不一致")
    return summary


def _pages(data):
    from pypdf import PdfReader
    pdf = PdfReader(io.BytesIO(data), strict=True)
    if pdf.is_encrypted or not 0 < len(pdf.pages) <= 200:
        raise ValueError("仅支持未加密的 1 至 200 页 PDF")
    return len(pdf.pages)


def run_case(case, action, checkpoint, step, *, query=""):
    plan = action if isinstance(action, tuple) else (action,)
    if (not plan or len(plan) > 4 or len(plan) != len(set(plan))
            or (len(plan) > 1 and not set(plan) <= READ_ONLY)
            or not set(plan) <= set(ACTIONS.values()) | {"find", "mkdir"} or ("find" in plan and not query)):
        raise ValueError("未支持的办公操作")
    action = plan[0]
    full = action in ("archive", "bundle") or "duplicates" in plan
    needed = set()
    if "pdf" in plan:
        needed.add(".pdf")
    if "sales" in plan or "report" in plan:
        needed.add(".xlsx")
    if action == "compare":
        needed.add(".html")
    if not re.fullmatch(r"[\w-]{1,48}", case):
        raise ValueError("无效案例名")
    root = checked(SANDBOX_DIR / "office" / case, True)
    checkpoint()
    if action == "mkdir":
        if (not re.fullmatch(r"[\w-]{1,48}", query) or query == "归档"
                or (root / query).is_reserved()):
            raise ValueError("目录名仅限中英文、数字、下划线和短横线，不能使用保留名")
        step("mkdir")
        folder = root / query
        checked(root, True)
        checkpoint()
        try:
            folder.mkdir()
        except FileExistsError:
            checked(folder, True)
            return f"目录已存在，保留原内容：{query}"
        checked(folder, True)
        return f"已创建目录：{query}"
    step("inventory")
    sources = {}
    sizes = {}
    size = 0
    for n, path in enumerate(root.iterdir(), 1):
        if n > 100:
            raise ValueError("目录项目超过 100 个")
        ext = path.suffix.lower()
        if path.name in ("归档", "汇总.docx") or ext not in TYPES:
            continue
        checkpoint()
        if full or ext in needed:
            sources[path] = _read(path)
            sizes[path] = len(sources[path])
        else:
            sizes[path] = checked(path).stat().st_size
        size += sizes[path]
        if size > 16 * 1024**2:
            raise ValueError("输入合计超过 16 MiB")
    if not sizes:
        raise ValueError("没有支持的文件")
    files = sorted(sizes, key=lambda p: p.name.casefold())
    notes = []
    for item in plan:
        if item in ("archive", "report", "compare"):
            continue
        if item == "inventory":
            notes.append("、".join(p.name for p in files))
            continue
        if item == "bundle":
            item = "pdf"
        step(item)
        if item == "pdf":
            pdfs = [p for p in files if p.suffix.lower() == ".pdf"]
            if not pdfs:
                raise ValueError("缺少 PDF")
            pages = 0
            for p in pdfs:
                checkpoint()
                pages += _pages(sources[p])
            notes.append(f"{len(pdfs)} 份 PDF，共 {pages} 页")
        elif item == "sales":
            sheets = [p for p in files if p.suffix.lower() == ".xlsx"]
            if len(sheets) != 1:
                raise ValueError("需要恰好一本 Excel 工作簿")
            notes.append(_sales(sources[sheets[0]], checkpoint))
        elif item == "find":
            hits = [p.name for p in files if query.casefold() in p.name.casefold()]
            notes.append(f"找到 {len(hits)} 份" + ("，" + "、".join(hits) if hits else ""))
        elif item == "count":
            from collections import Counter
            counts = Counter(p.suffix[1:].lower() for p in files)
            notes.append(f"共 {len(files)} 份，{size} 字节，" +
                         "、".join(f"{k} {counts[k]}" for k in sorted(counts)))
        elif item == "duplicates":
            groups = {}
            for p in files:
                checkpoint()
                groups.setdefault(sources[p], []).append(p.name)
            dup = ["、".join(names) for names in groups.values() if len(names) > 1]
            notes.append(f"重复 {len(dup)} 组" + ("，" + " / ".join(dup) if dup else ""))
    if action == "compare":
        step("edge")
        from src.skills.edge_reader import compare
        pages = [sources[p].decode("utf-8-sig") for p in files if p.suffix.lower() == ".html"]
        return compare(pages, checkpoint)
    if action in ("report", "bundle"):
        step("report")
        sheets = [p for p in files if p.suffix.lower() == ".xlsx"]
        if len(sheets) != 1:
            raise ValueError("需要恰好一本 Excel 工作簿")
        checkpoint()
        notes.append(_report(sources[sheets[0]], root, checkpoint))
    if action in ("archive", "bundle"):
        step("archive")
        archive = root / "归档"
        checkpoint()
        archive.mkdir(exist_ok=True)
        checked(archive, True)
        # A changed input set must not silently renumber and duplicate earlier copies.
        manifest = hashlib.sha256()
        for path in files:
            manifest.update(path.name.encode("utf-8") + b"\0" + hashlib.sha256(sources[path]).digest())
        _commit(archive / ".swiftdesk-v1", manifest.digest(), checkpoint)
        created = 0
        for i, p in enumerate(files, 1):
            checkpoint()
            if _read(p) != sources[p]:
                raise ValueError("归档前源文件已变更")
            checked(archive, True)
            folder = archive / p.suffix[1:].lower()
            folder.mkdir(exist_ok=True)
            checked(folder, True)
            dest = folder / f"{i:03d}_{p.name}"
            created += _commit(dest, sources[p], checkpoint)
        notes.append(f"已核对 {len(files)} 份归档副本，本次新建 {created} 份")
    if not sources:
        return "。".join(notes)
    step("verify")
    for path in sources:
        checkpoint()
        if _read(path) != sources[path]:
            raise ValueError("源文件已变更，请重新核对")
    return "。".join(notes)


def execute(prompt, engine):
    from src.skills.skill_engine import SkillExecutionResult
    start = time.perf_counter()
    parsed = parse(prompt)
    if not parsed:
        return SkillExecutionResult(True, "office", False, aborted=True, failure_reason="办公沙盒指令格式不符")
    case, plan, query = parsed
    action = "_".join(plan)
    from src.skills.experience import revision
    result = SkillExecutionResult(True, "office_" + action, False,
                                  skill_revision=revision(action, b"office-v2"))
    previous = start

    def checkpoint():
        if (is_kill_switch_active() or (engine.checkpoint and not engine.checkpoint())
                or available_mb() < MIN_AVAILABLE_MB or not check_desktop_input_safe(require_foreground=False).allowed):
            raise InterruptedError("已停止，重新提交同一指令可核对已有成果")

    def step(name):
        nonlocal previous
        checkpoint()
        now = time.perf_counter()
        if result.step_logs:
            result.step_logs[-1].update(ms=round((now-previous)*1000, 2), ok=True)
        previous = now
        i = len(result.step_logs) + 1
        result.step_logs.append(dict(step=i, action=name, ms=0, ok=False))
        if engine.on_step:
            engine.on_step(i, name)
        if name in ("report", "archive", "mkdir"):
            result.attempted_effects.append(dict(step=i, action=name))

    try:
        result.extracted_result = run_case(case, plan, checkpoint, step, query=query)
        checkpoint()
        result.step_logs[-1].update(ms=round((time.perf_counter()-previous)*1000, 2), ok=True)
        result.success = True
    except Exception as exc:
        result.aborted = True
        result.failed_step = len(result.step_logs)
        result.failure_reason = (str(exc) if type(exc) in (ValueError, InterruptedError) else
                                 f"办公任务未通过核验（{type(exc).__name__}），已保留现有文件")
    result.exec_ms = round((time.perf_counter()-start)*1000, 2)
    return result
