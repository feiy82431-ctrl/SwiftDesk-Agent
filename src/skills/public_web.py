"""Bounded navigation on two public sites. Never accepts a URL or script from input."""
from __future__ import annotations

import re
import time

from src.host.zhipu_flash import question_allowed
from src.skills.browser_dom import Denied, operate

FORM = "https://www.selenium.dev/selenium/web/web-form.html"
BASE = "https://docs.python.org/zh-cn/3/tutorial/"
INDEX = BASE + "index.html"
CHAPTERS = {
    "控制流": ("controlflow", "控制流"), "数据结构": ("datastructures", "数据结构"),
    "模块": ("modules", "模块"), "输入与输出": ("inputoutput", "输入与输出"),
    "错误和异常": ("errors", "错误和异常"), "类": ("classes", "类"),
    "标准库": ("stdlib", "标准库"),
}
URLS = {FORM, INDEX, *(BASE + slug + ".html" for slug, _ in CHAPTERS.values())}
CSP = "default-src 'none'; base-uri 'none'; form-action 'none'; frame-src 'none'; object-src 'none'"
PREFIX = "网页助手"
FORM_ACTIONS = {
    "勾选默认复选框": ("勾选", "Default checkbox", None),
    "取消勾选默认复选框": ("取消勾选", "Default checkbox", None),
    "选中默认单选框": ("选择", "Default radio", None),
    "选中第一个单选框": ("选择", "Checked radio", None),
    **{"下拉选" + n: ("下拉", "Dropdown (select)", val)
       for n, val in zip("一二三", ("One", "Two", "Three"))},
}
TOPIC = re.compile(r"(?:请)?(?:打开|查看|阅读|查阅|浏览|查找|查)?\s*Python\s*(?:中文)?(?:教程|文档)?[，, 的里中]*(.+)", re.I)


def parse(text):
    """Return a direct request or a read-only topic question, with no cloud side effects."""
    if len(text) > 128 or not text.strip().startswith(PREFIX):
        raise Denied("请以网页助手开头")
    body = text.strip()[len(PREFIX):].strip("，, ").removesuffix("。")
    if body.startswith("测试表单"):
        task = body[len("测试表单"):].lstrip("，, ")
        if task in ("查看选项", "核对已选"):
            return "form", (task, [])
        parts = re.split(r"\s*[，,]\s*(?:再|然后)?", task)
        if not 1 <= len(parts) <= 3 or any(s not in FORM_ACTIONS for s in parts):
            raise Denied("仅支持公开测试页的复选、单选和下拉选项，禁止提交")
        steps = [FORM_ACTIONS[s] for s in parts]
        if len({s[1] for s in steps}) != len(steps):
            raise Denied("同一控件只允许指定一次")
        return "form", ("执行", steps)
    match = TOPIC.fullmatch(body)
    if not match:
        raise Denied("示例：网页助手，打开 Python 教程的数据结构")
    topic = match[1].strip().rstrip("？?")
    if topic in CHAPTERS:
        return "docs", topic
    if topic == "目录":
        return "index", None
    if not question_allowed(topic):
        raise Denied("仅允许查询单个公开 Python 教程主题")
    return "question", topic


def allowed_request(request, page, expected):
    return (expected in URLS and request.url == expected and request.method == "GET"
            and request.resource_type == "document" and request.is_navigation_request()
            and request.frame == page.main_frame and request.redirected_from is None)


class PublicGate:
    """One-shot, exact main-frame GET. Serve no third-party resources or redirect targets."""
    def __init__(self):
        self.expected = self.page = self.check = None
        self.cache = {}
        self.network = 0
        self.loaded = 0.0

    def __call__(self, route):
        req = route.request
        if self.expected is None or not allowed_request(req, self.page, self.expected):
            return route.abort()
        url, self.expected = self.expected, None
        try:
            self.check()
            when, body = self.cache.get(url, (0, None))
            if body is None or time.monotonic() - when >= 30:
                response = route.fetch(max_redirects=0, max_retries=0, timeout=6500)
                try:
                    mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                    if response.status != 200 or response.url != url or mime != "text/html":
                        raise Denied("网页返回异常或发生重定向")
                    body = response.body()
                    if not 1 <= len(body) <= 1_500_000:
                        raise Denied("网页大小超限")
                    self.network += 1
                finally:
                    response.dispose()
                when = time.monotonic()
                if url != FORM:
                    self.cache[url] = when, body
            self.check()
            self.loaded = when
            route.fulfill(status=200, body=body, headers={"Content-Type": "text/html; charset=utf-8",
                          "Content-Security-Policy": CSP, "Referrer-Policy": "no-referrer",
                          "Cache-Control": "no-store"})
        except Exception:
            route.abort()

    def navigate(self, page, url, check, report, locator=None):
        check()
        if url not in URLS or len(page.context.pages) != 1:
            raise Denied("页面超出许可范围")
        self.page, self.expected, self.check = page, url, check
        try:
            report("web_link" if locator else "web_load")
            check()
            if locator is None:
                page.goto(url, wait_until="domcontentloaded", timeout=8000)
            else:
                locator.click(timeout=8000)
                page.wait_for_url(url, wait_until="domcontentloaded", timeout=8000)
            check()
            if self.expected is not None or page.url != url or len(page.context.pages) != 1:
                raise Denied("导航结果未通过核对")
        finally:
            self.expected = self.page = self.check = None

    def perform(self, page, check, report, command, args):
        check()
        if command == "form":
            if page.url != FORM:
                self.navigate(page, FORM, check, report)
            if page.locator("h1").inner_text().strip() != "Web form":
                raise Denied("未识别官方表单")
            report("dom_observe")
            return operate(page, check, report, *args, expected_url=FORM) + " · selenium.dev"
        if command not in ("docs", "index") or (command == "docs" and args not in CHAPTERS):
            raise Denied("未识别的章节")
        dest = INDEX if command == "index" else BASE + CHAPTERS[args][0] + ".html"
        if page.url != dest or time.monotonic() - self.loaded >= 30:
            if page.url != INDEX or time.monotonic() - self.loaded >= 30:
                self.navigate(page, INDEX, check, report)
            if "Python 教程" not in page.locator("h1").inner_text():
                raise Denied("教程目录未通过核对")
            if dest != INDEX:
                slug, label = CHAPTERS[args]
                link = page.locator(f'li.toctree-l1 > a[href="{slug}.html"]')
                if link.count() != 1 or label not in link.inner_text() or link.evaluate("e => e.href") != dest:
                    raise Denied("目录项缺失或目标不唯一")
                self.navigate(page, dest, check, report, link)
        report("web_read")
        check()
        title = page.locator("h1").inner_text().strip("¶ \n")
        if command == "index":
            if "Python 教程" not in title:
                raise Denied("目录标题异常")
            listed = page.locator("li.toctree-l1 > a").all_inner_texts()
            detail = "、".join(name for name, (_, label) in CHAPTERS.items() if any(label in t for t in listed))
        else:
            if CHAPTERS[args][1] not in title:
                raise Denied("网页标题与所选章节不符")
            detail = page.locator("section p").first.inner_text().strip()
        if not detail or page.url != dest or len(page.context.pages) != 1:
            raise Denied("网页内容核对失败")
        check()
        return f"{title} · {detail[:148]}\n{dest}"
