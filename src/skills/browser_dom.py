"""Local forms and allowlisted public pages. A single owner thread keeps Playwright objects thread-affine."""
from __future__ import annotations

from concurrent.futures import Future
from contextlib import ExitStack
import hashlib
from queue import Queue, Empty
import re
import threading
import time
from pathlib import Path

import psutil

from src.safety.desktop_guard import check_desktop_input_safe
from src.safety.kill_switch import is_kill_switch_active
from src.safety.resources import available_mb, MIN_AVAILABLE_MB
from src.skills import office
from src.skills.edge_reader import isolated_edge
from src.skills.experience import revision

PREFIX = "网页沙盒"
DEMO = """<main><h1>本地提醒演示</h1>
<fieldset><legend>同步范围</legend><label><input type=radio name=scope>仅本机</label>
<label><input type=radio name=scope>所有设备</label>
<label><input type=radio name=scope>下次询问</label></fieldset>
<fieldset><legend>提醒频率</legend><label><input type=radio name=period>每周</label>
<label><input type=radio name=period>每天</label><label><input type=radio name=period>每月</label></fieldset>
<label><input type=checkbox>桌面提醒</label>
<label>排序<select><option>按名称</option><option>按日期</option></select></label></main>"""
HEADER = """<!doctype html><meta charset=utf-8>
<meta http-equiv="Content-Security-Policy" content="default-src 'none';base-uri 'none';form-action 'none';frame-src 'none'">"""
_REQUEST = re.compile(r"(?:请)?网页沙盒(?:「([\w-]{1,48})」|([\w-]{1,48}?) +)[，, ]*(.+)")
_STEP = re.compile(r"(选择|勾选|取消勾选|下拉)[ ]*「([\w .-]{1,48})」(?:选「([\w .-]{1,48})」)?")
# Dictation often omits quotation marks. Never infer the target from substrings.
_VOICE = re.compile(r"(?:请)?网页沙盒[ ]*([\w-]{1,48}?)[，, ]+(.+)")
_PLAIN = re.compile(r"(选择|勾选|取消勾选)[ ]*([\w.-]{1,48})")
_DROP = re.compile(r"(下拉)[ ]*([\w.-]{1,48}?)[ ]*选[ ]*([\w.-]{1,48})")
_FIELD = re.compile(r"(?:请)?(?:把|将)?([\w.-]{1,40}?)(?:改成|改为|设成|设为|设置为|选择|选)([\w.-]{1,48})")
_FORBIDDEN = re.compile(r"(?:提交|支付|购买|发送|转账|密码|验证码|删除|授权|登录|同意|订阅|下单|付款|"
                        r"password|token|purchase|submit|consent|delete|send|payment)", re.I)


class Denied(ValueError):
    pass


class BeforeInput(Denied):
    """Rejected without dispatch. Keep the last verified selection intact."""


def parse(text):
    match = _REQUEST.fullmatch(text.strip().removesuffix("。")) if len(text) <= 512 else None
    if not match and len(text) <= 512:
        if spoken := _VOICE.fullmatch(text.strip().removesuffix("。")):
            match = _REQUEST.fullmatch(f"网页沙盒「{spoken[1]}」{spoken[2]}")
    if not match:
        raise Denied("示例：网页沙盒「演示」选择「每周」")
    case = match[1] or match[2]
    body = match[3]
    if body in ("查看选项", "核对已选"):
        return case, body, []
    steps = []
    for part in re.split(r"[，,] *(?:然后|再)?|然后|并且", body):
        part = part.strip()
        m = _STEP.fullmatch(part)
        if not m and not re.search(r"不要|别|不选|不用|或者|还是|并|再|然后|接着|但是|[和或]", part):
            if plain := _PLAIN.fullmatch(part):
                m = _STEP.fullmatch(f"{plain[1]}「{plain[2]}」")
            elif drop := _DROP.fullmatch(part):
                m = _STEP.fullmatch(f"下拉「{drop[2]}」选「{drop[3]}」")
            elif (field := _FIELD.fullmatch(part)) and not re.search(r"不|勿|禁止|取消|没有|无须|无需|能否|如果|是否", part):
                if _FORBIDDEN.search(part) or len(steps) >= 6 or field[1] in {s[1] for s in steps}:
                    raise Denied("目标重复、风险操作或超过六步")
                steps.append(("设置", field[1], field[2]))
                continue
        if not m or (m[1] == "下拉") != bool(m[3]) or _FORBIDDEN.search(part):
            raise Denied("只允许明确指定单选、勾选、取消勾选或下拉项，不可提交")
        if len(steps) >= 6 or not m[2].strip() or m[2] in {s[1] for s in steps}:
            raise Denied("目标重复、为空或超过六步")
        steps.append(m.groups())
    return case, "执行", steps


def source(case):
    if not re.fullmatch(r"[\w-]{1,48}", case):
        raise Denied("无效的案例名")
    if case == "演示":
        return DEMO
    file = office.SANDBOX_DIR / "dom" / (case + ".html")
    if not file.is_file():
        raise Denied("缺少 sandbox_test/dom 下对应的 HTML 文件")
    if office.checked(file).stat().st_size > 262144:
        raise Denied("仅支持 256 KiB 以内的本地表单")
    data = office._read(file)
    if len(data) > 262144:
        raise Denied("文件变更，请重新检查")
    text = data.decode("utf-8-sig")
    if re.search(r"<\s*(?:script|iframe|frame|object|embed|base|link|svg|meta\b[^>]*http-equiv)|\son\w+\s*=", text, re.I):
        raise Denied("仅限静态 HTML，拒绝脚本、嵌入和跳转")
    return text


def safe():
    return (not is_kill_switch_active() and available_mb() >= MIN_AVAILABLE_MB
            and check_desktop_input_safe(include_title=False).allowed)


def snapshot(page):
    """Collect controls, accessible labels and current states with one bounded DOM read."""
    return page.locator('input[type=radio],input[type=checkbox],select').evaluate_all(r"""nodes => {
      if (nodes.length > 80) return [];
      return nodes.map((n, id) => {
        const name = (n.getAttribute("aria-label") || Array.from(n.labels || []).map(l =>
          Array.from(l.childNodes).filter(c => c !== n && c.nodeName !== 'SELECT')
              .map(c => c.textContent).join('')).join(' ')).trim().replace(/\s+/g,' ');
        const legend = n.closest('fieldset')?.querySelector(':scope > legend');
        return {id, name, type:n.type, group:n.name, disabled:n.matches(':disabled'),
          field: (legend?.innerText || '').trim().replace(/\s+/g, ' '),
          options:n.options ? Array.from(n.options).map(o => o.label.trim()) : [],
          state:n.options ? n.selectedIndex : n.checked};
      });
    }""")


def resolve(rows, steps):
    if not rows or len(rows) > 80:
        raise BeforeInput("未找到可用表单或选项过多")
    output, groups = [], set()
    for verb, label, option in steps:
        if verb == "设置":
            # The spoken field name must match the actual legend or a native select.
            radios = [r for r in rows if r["type"] == "radio" and r.get("field") == label]
            selects = [r for r in rows if r["type"] == "select-one" and r["name"] == label]
            if bool(radios) + len(selects) != 1 or len({r["group"] for r in radios}) > 1:
                raise BeforeInput("未找到唯一的选项组或下拉框")
            if radios:
                verb, label, option = "选择", option, None
            else:
                verb = "下拉"
            scope = radios or selects
        else:
            scope = rows
        expected = {"选择": "radio", "勾选": "checkbox", "取消勾选": "checkbox", "下拉": "select-one"}[verb]
        candidates = [r for r in scope if r["name"] == label and r["type"] == expected]
        if len(candidates) != 1 or candidates[0]["disabled"]:
            raise BeforeInput("未找到唯一可用的目标，已停止")
        row = candidates[0]
        if row.get("field") and _FORBIDDEN.search(row["field"]):
            raise BeforeInput("拒绝高风险选项组")
        if expected == "radio":
            if not row["group"] or row["group"] in groups:
                raise BeforeInput("单选分组不明确或同组有多个目标")
            if any(r["type"] == "radio" and r["group"] == row["group"]
                   and r.get("field") != row.get("field") for r in rows):
                raise BeforeInput("单选组跨越不同字段")
            groups.add(row["group"])
        if option is not None and row["options"].count(option) != 1:
            raise BeforeInput("下拉选项不唯一或不存在")
        goal = row["options"].index(option) if option is not None else verb != "取消勾选"
        if any(existing is row for existing, _ in output):
            raise BeforeInput("同一控件被重复指定")
        output.append((row, goal))
    return output


def operate(page, check, report, command, steps, *, expected_url="about:blank"):
    def bound():
        check()
        if page.is_closed() or page.url != expected_url or len(page.context.pages) != 1:
            raise Denied("页面状态已改变")

    bound()
    before = snapshot(page)
    targets = resolve(before, steps)
    if command != "执行":
        names = []
        for r in before:
            name = r["name"]
            if not name or _FORBIDDEN.search(name) or r["disabled"]:
                continue
            if r["type"] == "select-one":
                labels = r["options"]
                if command == "核对已选":
                    labels = labels[r["state"]:r["state"]+1] if r["state"] >= 0 else []
                names.append(name + "（" + "、".join(x for x in labels if not _FORBIDDEN.search(x)) + "）")
            elif command == "查看选项" or r["state"]:
                names.append(name)
        bound()
        return command + " · " + ("、".join(names)[:280] or "无")
    expected = [dict(r) for r in before]
    controls = page.locator("input[type=radio],input[type=checkbox],select")
    for row, goal in targets:
        bound()
        ctrl = controls.nth(row["id"])
        if not ctrl.is_visible() or not ctrl.is_enabled():
            raise BeforeInput("目标不可操作")
        if row["type"] == "select-one" and ctrl.locator("option").nth(goal).is_disabled():
            raise BeforeInput("该选项已禁用")
    changed = 0
    for row, goal in targets:
        bound()
        if row["state"] == goal:
            continue
        report("dom_select", effect=True)
        ctrl = controls.nth(row["id"])
        bound()
        if row["type"] == "select-one":
            ctrl.select_option(index=goal, timeout=900)
        else:
            ctrl.set_checked(goal, timeout=900)
        if row["type"] == "radio":
            for r in expected:
                if r["type"] == "radio" and r["group"] == row["group"]:
                    r["state"] = False
        expected[row["id"]]["state"] = goal
        changed += 1
    report("dom_verify")
    bound()
    after = snapshot(page)
    if after != expected:
        raise Denied("结果或其他控件发生意外变化，未重试")
    bound()
    observed = []
    for row, _ in targets:
        final = after[row["id"]]
        value = (final["options"][final["state"]] if final["type"] == "select-one"
                 else "已选" if final["state"] else "未选")
        observed.append(f"{final['name']}（{value}）")
    return f"已核验 {len(targets)} 项，实际更改 {changed} 项 · " + "、".join(observed) + " · 仅限临时页面"


class DomSession:
    """One private Edge context per engine. Never share an existing user profile."""
    def __init__(self, idle=30):
        self.idle = idle
        self.rss_mb = 0.0
        self._sampled = 0.0
        self.queue = Queue()
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.live = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True, name="SwiftDesk-DOM")
        self.thread.start()

    def _sample_browser(self):
        """Sample our Playwright child tree off the UI thread, without reading arguments."""
        if time.monotonic() - self._sampled < 2:
            return
        self._sampled = time.monotonic()
        total = 0
        try:
            import playwright
            driver = Path(playwright.__file__).parent / "driver" / "node.exe"
            for proc in psutil.Process().children():
                try:
                    if proc.name().lower() == "node.exe" and Path(proc.exe()) == driver:
                        total += proc.memory_info().rss
                        for child in proc.children(recursive=True):
                            try:
                                total += child.memory_info().rss
                            except psutil.Error:
                                pass
                except psutil.Error:
                    pass
        except (psutil.Error, OSError, ImportError, TypeError):
            return
        self.rss_mb = round(total / 1048576, 1)

    def _released(self):
        self.live.clear()
        self._sampled = self.rss_mb = 0.0

    def _serve(self):
        with ExitStack() as stack:
            page = stamp = None
            last = 0
            while not self.closed.is_set():
                if page is not None:
                    self._sample_browser()
                try:
                    job = self.queue.get(timeout=.5)
                except Empty:
                    if page is not None and (time.monotonic() - last > self.idle or not safe()):
                        page = stamp = None
                        stack.close()
                    continue
                if job is None:
                    return
                future, case, command, steps, check, report = job
                try:
                    check()
                    online = case is None
                    body = "" if online else source(case)
                    current = (case, hashlib.sha256(body.encode()).digest())
                    if page is not None and (stamp != current or time.monotonic() - last > self.idle):
                        stack.close()
                        page = stamp = None
                    if page is None:
                        if available_mb() < MIN_AVAILABLE_MB + 650:
                            raise Denied("内存不足以启动独立 Edge，请稍后再试")
                        stack.callback(self._released)
                        gate = None
                        if online:
                            from src.skills.public_web import PublicGate
                            gate = PublicGate()
                        context = stack.enter_context(isolated_edge(check, public_route=gate))
                        page = context.pages[0]
                        check()
                        if not online:
                            page.set_content(HEADER + body, wait_until="domcontentloaded")
                            if page.locator("script,iframe,object,embed,base,meta[http-equiv=refresh],input[type=password],input[type=file]").count():
                                raise Denied("不允许的页面内容")
                        stamp = current
                        self.live.set()
                    if online and command == "prepare":
                        # Launch only. No navigation until the client accepts a known chapter.
                        result = None
                    elif online:
                        result = gate.perform(page, check, report, command, steps)
                    else:
                        report("dom_observe")
                        result = operate(page, check, report, command, steps)
                        if source(case) != body:
                            raise Denied("源文件已变化")
                    check()
                    last = time.monotonic()
                    future.set_result(result)
                except BeforeInput as exc:
                    future.set_exception(exc)
                except Exception as exc:
                    page = stamp = None
                    try:
                        stack.close()
                    finally:
                        future.set_exception(exc)
                finally:
                    job = check = report = body = future = steps = result = None

    def submit(self, request, check, report):
        with self.lock:
            if self.closed.is_set() or not self.thread.is_alive():
                raise Denied("浏览器会话已结束")
            future = Future()
            self.queue.put((future, *request, check, report))
            return future

    def execute(self, request, check, report):
        return self.wait(self.submit(request, check, report))

    def wait(self, future):
        while not future.done():
            if not self.thread.is_alive():
                raise Denied("浏览器工作线程已停止")
            try:
                return future.result(.1)
            except TimeoutError:
                if future.done():
                    break
        return future.result()

    def close(self):
        with self.lock:
            self.closed.set()
            self.queue.put(None)
        # Let Playwright release its profile before interpreter finalizers run.
        self.thread.join(12)


def execute(prompt, engine, *, public_task=None):
    from src.skills.skill_engine import SkillExecutionResult
    result = SkillExecutionResult(True, "browser_dom", False, skill_revision=revision("browser_dom", b"v2"))
    if public_task is not None:
        result.skill_id = "public_web"
        result.skill_revision = revision("public_web", b"v1")
    start = last = time.perf_counter()
    checkpoint = engine.checkpoint
    callback = engine.on_step

    def check():
        if (engine.dom is None or (checkpoint and not checkpoint())
                or engine.dom.closed.is_set() or not safe()):
            raise InterruptedError

    def report(action, effect=False):
        nonlocal last
        check()
        now = time.perf_counter()
        if result.step_logs:
            result.step_logs[-1].update(ok=True, ms=round((now-last)*1000, 2))
        last = now
        n = len(result.step_logs)+1
        result.step_logs.append(dict(step=n, action=action, ok=False, ms=0))
        if callback:
            callback(n, action)
        if effect:
            result.attempted_effects.append(dict(step=n, action=action))

    try:
        request = parse(prompt) if public_task is None else (None, *public_task)
        if not safe() or (checkpoint and not checkpoint()):
            raise InterruptedError
        if engine.dom is None:
            engine.dom = DomSession()
        report("dom_open")
        result.extracted_result = engine.dom.execute(request, check, report)
        check()
        result.step_logs[-1].update(ok=True, ms=round((time.perf_counter()-last)*1000, 2))
        result.success = True
    except Exception as exc:
        result.aborted = True
        result.failed_step = len(result.step_logs)
        result.failure_reason = (str(exc) if isinstance(exc, Denied) else
                                 "已中止，未自动重试" if isinstance(exc, InterruptedError) else
                                 f"网页操作未通过核验（{type(exc).__name__}），未重试")
    result.exec_ms = round((time.perf_counter()-start)*1000, 2)
    return result
