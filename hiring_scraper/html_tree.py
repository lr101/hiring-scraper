from __future__ import annotations

import re
from html.parser import HTMLParser


_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

_HIDDEN = {"script", "style", "svg", "noscript", "template"}

_DISPLAY_NONE = re.compile(r"(?:^|;)display:none(?:!important)?(?:;|$)")

_VISIBILITY_HIDDEN = re.compile(r"(?:^|;)visibility:hidden(?:!important)?(?:;|$)")

_DISPLAY_BLOCK = re.compile(r"(?:^|;)display:block(?:!important)?(?:;|$)")

def _element_hidden(tag: str, attrs: dict[str, str]) -> bool:
    style = re.sub(r"\s+", "", attrs.get("style", "")).casefold()
    classes = set(attrs.get("class", "").casefold().split())
    modal_hidden = ("modal" in classes and "show" not in classes and
                    attrs.get("aria-hidden", "").casefold() != "false" and
                    attrs.get("aria-modal", "").casefold() != "true" and
                    not _DISPLAY_BLOCK.search(style))
    return bool(
        tag in _HIDDEN or "hidden" in attrs or attrs.get("aria-hidden", "").casefold() == "true" or
        classes.intersection({"d-none", "hidden", "invisible"}) or modal_hidden or
        _DISPLAY_NONE.search(style) or _VISIBILITY_HIDDEN.search(style)
    )

class _Element:
    def __init__(self, tag: str, attrs: dict[str, str], parent: _Element | None = None):
        self.tag, self.attrs, self.parent = tag, attrs, parent
        self.hidden = bool((parent and parent.hidden) or _element_hidden(tag, attrs))
        self.children: list[_Element | str] = []

    def walk(self):
        yield self
        for child in self.children:
            if isinstance(child, _Element):
                yield from child.walk()

    def text(self, limit: int | None = None) -> str:
        return _gather_text(self, limit)

# Browsers stop nesting at a fixed depth (Chromium: 512) and attach deeper
# elements as siblings. Unclosed tags in broken markup would otherwise nest
# without bound, and every reader that keeps per-element text grows with depth.
MAX_DEPTH = 512
MAX_NODES = 60_000

class _TreeParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Element("document", {})
        self.stack = [self.root]
        self.overflow: list[str] = []
        self.nodes = 0
        self.truncated = False

    def handle_starttag(self, tag, attrs):
        if self.truncated:
            return
        if self.nodes >= MAX_NODES:
            self.truncated = True
            return
        tag = tag.casefold()
        node = _Element(tag, {key.casefold(): value or "" for key, value in attrs}, self.stack[-1])
        self.nodes += 1
        self.stack[-1].children.append(node)
        if tag in _VOID:
            return
        if len(self.stack) < MAX_DEPTH:
            self.stack.append(node)
        else:
            self.overflow.append(tag)

    def handle_startendtag(self, tag, attrs):
        depth, overflow = len(self.stack), len(self.overflow)
        self.handle_starttag(tag, attrs)
        del self.stack[depth:]
        del self.overflow[overflow:]

    def handle_endtag(self, tag):
        if self.truncated:
            return
        tag = tag.casefold()
        if tag in self.overflow:
            del self.overflow[len(self.overflow) - 1 - self.overflow[::-1].index(tag):]
            return
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                self.overflow.clear()
                return

    def handle_data(self, data):
        if not self.truncated:
            self.stack[-1].children.append(data)

def _gather_text(node: _Element, limit: int | None = None, skip=None) -> str:
    values: list[str] = []
    size = 0
    pending: list[_Element | str] = [node]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if item.strip():
                values.append(item)
                size += len(item)
                if limit is not None and size > limit:
                    cleaned = _clean_text(" ".join(values))
                    if len(cleaned) >= limit:
                        return cleaned[:limit]
                    values, size = [cleaned], len(cleaned)
        elif not item.hidden and not (skip and skip(item)):
            pending.extend(reversed(item.children))
    text = _clean_text(" ".join(values))
    return text if limit is None else text[:limit]

def _clean_text(value: str) -> str:
    value = value.replace("\u00a0", " ")
    value = re.sub(r"[\u00ad\u200b-\u200f\u2060\ufeff]", "", value)
    return " ".join(value.split())

_FORM_CONTROLS = frozenset({"select", "option", "optgroup", "textarea"})

_BLOCK_TAGS = frozenset({
    "address", "article", "aside", "blockquote", "br", "button", "dd", "div", "dl", "dt", "footer", "form",
    "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "label", "li", "main", "nav", "ol", "p", "section",
    "table", "td", "th", "tr", "ul",
})

def _lines(node: _Element, *, after: _Element | None = None) -> list[str]:
    lines: list[list[str]] = [[]]
    active = after is None

    def visit(item):
        nonlocal active
        if isinstance(item, str):
            if active and item.strip():
                lines[-1].append(item.strip())
            return
        if item is after:
            active = True
            lines.append([])
            return
        if item.hidden or item.tag in _FORM_CONTROLS or _SCREEN_READER_ONLY.search(item.attrs.get("class", "")):
            return
        block = item.tag in _BLOCK_TAGS
        if block:
            lines.append([])
        for child in item.children:
            visit(child)
        if block:
            lines.append([])

    visit(node)
    return [_clean_text(" ".join(parts)) for parts in lines if parts and _clean_text(" ".join(parts))]

_SCREEN_READER_ONLY = re.compile(r"(?:^|\s)(?:sr-only|screen-reader-text|visually-hidden|[\w-]*-visually-hidden|visuallyhidden)(?:\s|$)")

def _visible_text(node: _Element, limit: int | None = None) -> str:
    return _gather_text(node, limit, skip=lambda element: bool(
        _SCREEN_READER_ONLY.search(element.attrs.get("class", ""))))

def _ancestors(node: _Element):
    current = node.parent
    while current is not None:
        yield current
        current = current.parent
