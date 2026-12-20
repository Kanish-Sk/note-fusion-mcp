"""Markdown <-> HTML for note bodies.

The editor (TipTap) stores HTML. Claude reads and writes Markdown more reliably, so the
tools speak Markdown and convert here, keeping headings, lists, task lists, tables,
code blocks, links and images. Tools also accept format="html" for exact round-trips.
"""
from __future__ import annotations

import html
import re

from markdown_it import MarkdownIt
from markdownify import MarkdownConverter

_md = MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False}).enable(
    ["table", "strikethrough"]
)

# "- [ ] text" / "- [x] text" list items, after markdown-it rendering
_TASK_LI = re.compile(r"<li>(?:<p>)?\[( |x|X)\]\s?(.*?)(?:</p>)?</li>", re.S)


def _task_lists(rendered: str) -> str:
    def ul(match: re.Match) -> str:
        body = match.group(1)
        if not _TASK_LI.search(body):
            return match.group(0)
        items = []
        for li in re.findall(r"<li>.*?</li>", body, re.S):
            m = _TASK_LI.fullmatch(li)
            if not m:
                items.append(li)
                continue
            checked = "true" if m.group(1).lower() == "x" else "false"
            items.append(
                f'<li data-type="taskItem" data-checked="{checked}"><label><input type="checkbox"'
                f'{" checked" if checked == "true" else ""}><span></span></label><div><p>{m.group(2).strip()}</p></div></li>'
            )
        return '<ul data-type="taskList">' + "".join(items) + "</ul>"

    return re.sub(r"<ul>(.*?)</ul>", ul, rendered, flags=re.S)


def markdown_to_html(text: str) -> str:
    if not text.strip():
        return ""
    return _task_lists(_md.render(text)).strip()


class _Converter(MarkdownConverter):
    def convert_li(self, el, text, parent_tags=None, **kwargs):
        if el.get("data-type") == "taskItem":
            box = "[x]" if el.get("data-checked") == "true" else "[ ]"
            return f"- {box} {text.strip()}\n"
        return super().convert_li(el, text, parent_tags=parent_tags, **kwargs)

    def convert_label(self, el, text, parent_tags=None, **kwargs):
        return "" if el.find("input") is not None else text


def _code_language(el) -> str | None:
    code = el.find("code") if el.name == "pre" else None
    for cls in (code or el).get("class") or []:
        if cls.startswith("language-"):
            return cls[len("language-"):]
    return None


def html_to_markdown(content: str) -> str:
    if not content or not content.strip():
        return ""
    out = _Converter(
        heading_style="ATX", bullets="-", strip=["span"], code_language_callback=_code_language
    ).convert(content)
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def to_html(content: str, fmt: str) -> str:
    return content if fmt == "html" else markdown_to_html(content)


def escape(text: str) -> str:
    return html.escape(text, quote=False)
