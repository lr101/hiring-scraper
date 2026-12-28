from __future__ import annotations

import re
import sys
from html.parser import HTMLParser


_VOID = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"})

_HIDDEN = frozenset({"script", "style", "svg", "noscript", "template"})

_HIDDEN_CLASSES = frozenset({"d-none", "hidden", "invisible"})

_WHITESPACE = re.compile(r"\s+")

_COLLAPSE_WS = re.compile(r"[^\S ]+| {2,}")

_INVISIBLE_CHARS = re.compile(r"[\u00ad\u200b-\u200f\u2060\ufeff]")

_DISPLAY_NONE = re.compile(r"(?:^|;)display:none(?:!important)?(?:;|$)")

_VISIBILITY_HIDDEN = re.compile(r"(?:^|;)visibility:hidden(?:!important)?(?:;|$)")

_DISPLAY_BLOCK = re.compile(r"(?:^|;)display:block(?:!important)?(?:;|$)")

_EMPTY_ATTRS: dict[str, str] = {}
_EMPTY_CHILDREN: tuple = ()


class _TreeLimitReached(Exception):
    pass


def _element_hidden(tag: str, attrs: dict[str, str]) -> bool:
    if tag in _HIDDEN:
        return True
    if not attrs:
        return False
    if "hidden" in attrs:
        return True
    aria_hidden = attrs.get("aria-hidden")
    if aria_hidden and aria_hidden.casefold() == "true":
        return True
    raw_style = attrs.get("style")
    style = ""
    if raw_style:
        lower_style = raw_style.casefold()
        if "display" in lower_style or "visibility" in lower_style:
            style = _WHITESPACE.sub("", lower_style)
            if _DISPLAY_NONE.search(style) or _VISIBILITY_HIDDEN.search(style):
                return True
    raw_class = attrs.get("class")
    if raw_class:
        classes = raw_class.casefold().split()
        if any(cls in _HIDDEN_CLASSES for cls in classes):
            return True
        if ("modal" in classes and "show" not in classes
                and (not aria_hidden or aria_hidden.casefold() != "false")
                and attrs.get("aria-modal", "").casefold() != "true"
                and not (style and _DISPLAY_BLOCK.search(style))):
            return True
    return False


class _Element:
    __slots__ = ("tag", "attrs", "parent", "hidden", "children")

    def __init__(self, tag: str, attrs: dict[str, str], parent: _Element | None = None):
        self.tag = tag
        self.attrs = attrs if attrs else _EMPTY_ATTRS
        self.parent = parent
        self.hidden = True if (parent is not None and parent.hidden) else _element_hidden(tag, self.attrs)
        self.children: list[_Element | str] | tuple = _EMPTY_CHILDREN if tag in _VOID else []

    def walk(self):
        stack = [self]
        while stack:
            node = stack.pop()
            yield node
            children = node.children
            if children:
                for child in reversed(children):
                    if isinstance(child, _Element):
                        stack.append(child)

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
        self.root = _Element("document", _EMPTY_ATTRS)
        self.stack = [self.root]
        self.overflow: list[str] = []
        self.nodes = 0
        self.truncated = False

    def feed(self, data: str) -> None:
        if self.truncated:
            return
        try:
            super().feed(data)
        except _TreeLimitReached:
            self.rawdata = ""

    def close(self) -> None:
        if self.truncated:
            return
        try:
            super().close()
        except _TreeLimitReached:
            self.rawdata = ""

    def handle_starttag(self, tag, attrs):
        if self.truncated:
            return
        if self.nodes >= MAX_NODES:
            self.truncated = True
            raise _TreeLimitReached()
        if not tag.isascii():
            tag = tag.casefold()
        tag = sys.intern(tag)
        if attrs:
            attr_dict = {
                (key if key.isascii() else key.casefold()): (value or "")
                for key, value in attrs
            }
        else:
            attr_dict = _EMPTY_ATTRS
        parent = self.stack[-1]
        node = _Element(tag, attr_dict, parent)
        self.nodes += 1
        parent.children.append(node)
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
        if not tag.isascii():
            tag = tag.casefold()
        tag = sys.intern(tag)
        if self.overflow and tag in self.overflow:
            del self.overflow[len(self.overflow) - 1 - self.overflow[::-1].index(tag):]
            return
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                if self.overflow:
                    self.overflow.clear()
                return

    def handle_data(self, data):
        if self.truncated or not data:
            return
        parent = self.stack[-1]
        if parent.tag == "script":
            parent.children.append(data)
        elif not parent.hidden and not data.isspace():
            parent.children.append(data)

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
            if item.children:
                pending.extend(reversed(item.children))
    text = _clean_text(" ".join(values))
    return text if limit is None else text[:limit]

def _clean_text(value: str) -> str:
    if not value:
        return ""
    if not value.isascii():
        if "\u00a0" in value:
            value = value.replace("\u00a0", " ")
        value = _INVISIBLE_CHARS.sub("", value)
    if len(value) >= 1024:
        return _COLLAPSE_WS.sub(" ", value).strip()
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
