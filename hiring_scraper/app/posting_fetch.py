from __future__ import annotations

import logging
import re
import tempfile
import time
from collections import OrderedDict
from html.parser import HTMLParser
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

from hiring_scraper import challenges, pages
from hiring_scraper.app.company_identity import website_domain
from hiring_scraper.description import description_text
from hiring_scraper.html_jobs import extract_html_jobs
from hiring_scraper.html_tree import _Element, _TreeParser, _clean_text, _visible_text
from hiring_scraper.http import Client

logger = logging.getLogger(__name__)

_CACHE_MAX_SIZE = 256
_CACHE_TTL_SECONDS = 6 * 3600
_CACHE: OrderedDict[tuple[str, str], tuple[float, str, str | None]] = OrderedDict()
_CONTACT_CACHE: OrderedDict[tuple[str, str], tuple[float, str]] = OrderedDict()
_CACHE_LOCK = Lock()

_CONTACT_ATTR_RE = re.compile(
    r'(?:^|[-_\s])(?:contact|kontakt|ansprechpartner|recruiter|recruiting|hiring[-_]?manager|bewerbung[-_]?kontakt)(?:$|[-_\s])',
    re.I,
)
_CONTACT_TEXT_CUE_RE = re.compile(
    r'\b(?:ansprechpartner(?:in)?|ansprechperson|kontakt(?:person)?|recruiter(?:in)?|'
    r'recruiting|hiring\s+manager|point\s+of\s+contact|contact\s+person|'
    r'bewerbung(?:en)?\s+(?:an|per\s+e-?mail)|fragen\s+zur\s+stelle|r(?:ü|ue)ckfragen)\b',
    re.I,
)
_MAILTO_HREF_RE = re.compile(r'mailto:([^\s"\'<>?#]+)', re.I)
_EMAIL_IN_TEXT_RE = re.compile(r'[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}', re.I)
_MAX_CONTACT_SUPPLEMENT_CHARS = 1200

MAX_HTML_BYTES = 1_500_000
MAX_POSTING_CHARS = 10_000
_THIN_DESCRIPTION_CHARS = 900
_MIN_ENRICHED_CHARS = 350
_MIN_GAIN_CHARS = 150
_STRUCTURAL_EXEMPT_TAGS = frozenset({'html', 'body', 'main', 'article'})
_VOID_TAGS = frozenset({
    'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta',
    'param', 'source', 'track', 'wbr',
})
_STRIP_BEFORE_CAP_RE = re.compile(
    r'<(script|style|svg|noscript)\b[^>]*>.*?</\1>',
    re.I | re.S,
)

_TRUNCATION_TAIL_RE = re.compile(
    r'(?:\.\.\.|…|'
    r'\b(?:details|read\s+more|mehr\s+erfahren|mehr\s+dazu|mehr\s+infos?|'
    r'weiterlesen|zur\s+stellenanzeige|zur\s+stelle|view\s+job|learn\s+more|see\s+more)\s*[→»›>]*)'
    r'\s*$',
    re.I,
)
_DETAIL_CTA_RE = re.compile(
    r'^(?:details|read\s+more|mehr\s+erfahren|mehr\s+dazu|mehr\s+infos?|mehr|'
    r'weiterlesen|zur\s+stellenanzeige|zur\s+stelle|view\s+job|view\s+role|'
    r'learn\s+more|see\s+more|stellenbeschreibung|job\s+details|full\s+description)$',
    re.I,
)
_BOILERPLATE_TAGS = frozenset({
    'nav', 'header', 'footer', 'aside', 'form', 'script', 'style', 'noscript',
    'svg', 'iframe', 'template', 'dialog', 'button',
})
_BOILERPLATE_CLASS_RE = re.compile(
    r'(?:^|[-_\s])(?:cookie|consent|borlabs|usercentrics|onetrust|cmp|gdpr|'
    r'navbar|nav-bar|main-nav|site-header|site-footer|breadcrumbs?|'
    r'newsletter|social-share|share-buttons?)(?:$|[-_\s])',
    re.I,
)
_TAIL_STOP_HEADING_RE = re.compile(
    r'^##\s+(?:ähnliche\s+stellen|weitere\s+(?:stellen|jobs|offene\s+positionen)|'
    r'jobs\s+aus\s+dem\s+bereich|'
    r'similar\s+(?:jobs|roles|positions)|more\s+(?:jobs|openings)|'
    r'to\s+apply\s+for\s+this\s+position|'
    r'nichts\s+passendes\s+gefunden|datenschutz|impressum|cookie[- ]?einstellungen|'
    r'bewerbungsformular|jetzt\s+online\s+bewerben)\b',
    re.I,
)
_GENDER_TAG_RE = re.compile(r'\s*\((?:m/w/d|w/m/d|d/m/w|m/f/d|f/m/d|all\s+genders?)\)', re.I)
_LOGIN_WALL_RE = re.compile(
    r'\b(?:sign\s+in\s+to\s+view|log\s+in\s+to\s+continue|please\s+log\s+in|'
    r'bitte\s+melden\s+sie\s+sich\s+an|access\s+denied|enable\s+javascript\s+and\s+cookies)\b',
    re.I,
)


def _normalize_fetch_url(raw_url: str | None) -> tuple[str, str]:
    if not raw_url or not isinstance(raw_url, str):
        return '', ''
    text = raw_url.strip()
    if not text:
        return '', ''
    try:
        parts = urlsplit(text)
    except ValueError:
        return '', ''
    if parts.scheme not in {'http', 'https'} or not parts.hostname or parts.username or parts.password:
        return '', ''
    fetch_url = urlunsplit((parts.scheme, parts.netloc, parts.path or '/', parts.query, ''))
    return fetch_url, parts.fragment or ''


def needs_full_posting_fetch(description: str | None, url: str | None) -> bool:
    fetch_url, fragment = _normalize_fetch_url(url)
    if not fetch_url:
        return False
    desc = (description or '').strip()
    if fragment.casefold().startswith('role-'):
        return True
    if len(desc) < _THIN_DESCRIPTION_CHARS:
        return True
    if _TRUNCATION_TAIL_RE.search(desc):
        return True
    return False


def _decode_html(body: bytes) -> str:
    raw = body[:MAX_HTML_BYTES * 2]
    text = ''
    for encoding in ('utf-8', 'latin-1'):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        text = raw.decode('utf-8', errors='replace')
    cleaned = _STRIP_BEFORE_CAP_RE.sub('', text)
    return cleaned[:MAX_HTML_BYTES]


def _norm_title_tokens(title: str) -> set[str]:
    cleaned = _GENDER_TAG_RE.sub('', title or '')
    cleaned = re.sub(r':in\b', '', cleaned, flags=re.I)
    return {
        tok for tok in re.findall(r'[a-zäöüß0-9]{3,}', cleaned.casefold())
        if tok not in {'und', 'and', 'for', 'für', 'the', 'der', 'die', 'das', 'mit', 'with'}
    }


def _title_match_score(candidate: str, target: str) -> float:
    if not candidate or not target:
        return 0.0
    c_clean = _clean_text(_GENDER_TAG_RE.sub('', candidate)).casefold()
    t_clean = _clean_text(_GENDER_TAG_RE.sub('', target)).casefold()
    if not c_clean or not t_clean:
        return 0.0
    if c_clean == t_clean:
        return 1.0
    if t_clean in c_clean:
        return 0.95
    if c_clean in t_clean and len(c_clean) >= max(12, int(len(t_clean) * 0.7)):
        return 0.9
    c_toks = _norm_title_tokens(candidate)
    t_toks = _norm_title_tokens(target)
    if not c_toks or not t_toks:
        return 0.0
    overlap = len(c_toks & t_toks)
    return min(0.89, overlap / max(len(t_toks), 1))


def _in_boilerplate_ancestor(node: _Element) -> bool:
    cur = node.parent
    while cur is not None:
        if cur.tag in _BOILERPLATE_TAGS:
            return True
        if cur.tag not in _STRUCTURAL_EXEMPT_TAGS:
            cls = cur.attrs.get('class') or ''
            el_id = cur.attrs.get('id') or ''
            role = (cur.attrs.get('role') or '').casefold()
            if role in {'navigation', 'banner', 'contentinfo'} or _BOILERPLATE_CLASS_RE.search(f'{cls} {el_id}'):
                return True
        cur = cur.parent
    return False


def _walk_elements(node: _Element):
    yield node
    for child in node.children:
        if isinstance(child, _Element):
            yield from _walk_elements(child)


def _is_ancestor(ancestor: _Element, node: _Element) -> bool:
    cur = node.parent
    while cur is not None:
        if cur is ancestor:
            return True
        cur = cur.parent
    return False


def _card_detail_link(
    heading_node: _Element,
    page_url: str,
    page_clean: str,
    base_host: str,
    job_title: str,
) -> tuple[_Element, str | None]:
    if heading_node.tag == 'a' and heading_node.attrs.get('href'):
        resolved = _resolve_same_site_detail(page_url, page_clean, base_host, heading_node.attrs['href'])
        if resolved:
            return heading_node, resolved

    for descendant in _walk_elements(heading_node):
        if descendant is heading_node or descendant.tag != 'a':
            continue
        href = (descendant.attrs.get('href') or '').strip()
        resolved = _resolve_same_site_detail(page_url, page_clean, base_host, href)
        if resolved:
            return heading_node, resolved

    card = heading_node
    parent = heading_node.parent
    for _ in range(5):
        if parent is None or parent.tag in {'body', 'html', 'main'}:
            break
        sibling_headings = [
            el for el in _walk_elements(parent)
            if el is not heading_node and el.tag == heading_node.tag and len(_visible_text(el)) >= 8
        ]
        if len(sibling_headings) >= 1:
            break
        if len(_visible_text(parent)) > 3000:
            break
        card = parent
        parent = parent.parent

    title_tokens = _norm_title_tokens(job_title)
    best_link: str | None = None
    best_link_score = 0
    for node in _walk_elements(card):
        if node.tag != 'a':
            continue
        href = (node.attrs.get('href') or '').strip()
        resolved = _resolve_same_site_detail(page_url, page_clean, base_host, href)
        if not resolved:
            continue
        label = _visible_text(node)
        score = 0
        if _DETAIL_CTA_RE.match(label):
            score += 5
        elif _title_match_score(label, job_title) >= 0.6:
            score += 4
        path = urlsplit(resolved).path.casefold()
        slug_hits = sum(1 for tok in title_tokens if len(tok) >= 4 and tok in path)
        if slug_hits:
            score += 2 + min(slug_hits, 3)
        if re.search(r'/(?:job|jobs|stellenangebote?|karriere|careers?|position|vacanc)', path):
            score += 1
        if score > best_link_score:
            best_link_score = score
            best_link = resolved
    return card, best_link if best_link_score >= 3 else None


def _find_card_detail_url(html_text: str, page_url: str, job_title: str) -> str | None:
    if not job_title.strip():
        return None
    parser = _TreeParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        return None
    root = parser.root
    base_host = website_domain(page_url)
    page_clean, _ = _normalize_fetch_url(page_url)

    heading_tags = {'h1', 'h2', 'h3', 'h4', 'h5', 'strong', 'a'}
    raw_matches: list[tuple[_Element, float]] = []
    for node in _walk_elements(root):
        if node.tag not in heading_tags or _in_boilerplate_ancestor(node):
            continue
        text = _visible_text(node)
        if not text or len(text) > 180:
            continue
        score = _title_match_score(text, job_title)
        if score >= 0.65:
            raw_matches.append((node, score))

    if not raw_matches:
        return None

    deduped: list[tuple[_Element, float]] = []
    for node, score in raw_matches:
        replaced = False
        skip = False
        for idx, (existing, existing_score) in enumerate(deduped):
            if _is_ancestor(existing, node) or _is_ancestor(node, existing):
                if score > existing_score or (score == existing_score and node.tag == 'a' and existing.tag != 'a'):
                    deduped[idx] = (node, score)
                replaced = True
                skip = True
                break
        if not skip and not replaced:
            deduped.append((node, score))

    best_score = max(score for _, score in deduped)
    if best_score == 1.0:
        contenders = [node for node, score in deduped if score == 1.0]
    else:
        floor = max(0.65, best_score - 0.1)
        contenders = [node for node, score in deduped if score >= floor]

    resolved_pairs = [
        _card_detail_link(node, page_url, page_clean, base_host, job_title)
        for node in contenders
    ]
    distinct_urls = {url for _, url in resolved_pairs if url}
    if len(distinct_urls) != 1:
        return None
    resolved_cards = {id(card) for card, url in resolved_pairs if url}
    if any(url is None and id(card) not in resolved_cards for card, url in resolved_pairs):
        return None
    return next(iter(distinct_urls))


def _resolve_same_site_detail(page_url: str, page_clean: str, base_host: str, href: str) -> str | None:
    if not href or href.startswith(('#', 'mailto:', 'tel:', 'javascript:')):
        return None
    resolved = urljoin(page_url, href)
    clean_resolved, _ = _normalize_fetch_url(resolved)
    if not clean_resolved or clean_resolved == page_clean:
        return None
    if base_host and website_domain(clean_resolved) != base_host:
        return None
    path = urlsplit(clean_resolved).path.casefold()
    if path.endswith(('.pdf', '.doc', '.docx', '.png', '.jpg', '.jpeg', '.svg', '.zip')):
        return None
    if pages.NON_CAREER_PATH.search(path):
        return None
    return clean_resolved


class _CleanContentFilter(HTMLParser):
    """Strip navigation, header, footer, cookie banners, forms, and scripts before description extraction."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.chunks: list[str] = []
        self._skip_stack: list[str] = []

    def _is_boilerplate(self, tag: str, attrs: list[tuple[str, str | None]]) -> bool:
        if tag in _BOILERPLATE_TAGS:
            return True
        if tag in _STRUCTURAL_EXEMPT_TAGS:
            return False
        for name, val in attrs:
            key = name.lower()
            if key in {'id', 'class', 'role', 'aria-label'} and val:
                if key == 'role' and val.casefold() in {'navigation', 'banner', 'contentinfo', 'dialog', 'complementary'}:
                    return True
                if _BOILERPLATE_CLASS_RE.search(val):
                    return True
        return False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if self._skip_stack:
            if tag_l not in _VOID_TAGS:
                self._skip_stack.append(tag_l)
            return
        if self._is_boilerplate(tag_l, attrs):
            if tag_l not in _VOID_TAGS:
                self._skip_stack.append(tag_l)
            return
        self.chunks.append(self.get_starttag_text() or f'<{tag_l}>')

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._skip_stack:
            return
        if self._is_boilerplate(tag.lower(), attrs):
            return
        self.chunks.append(self.get_starttag_text() or f'<{tag.lower()}/>')

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if self._skip_stack:
            if self._skip_stack[-1] == tag_l:
                self._skip_stack.pop()
            elif tag_l in self._skip_stack:
                while self._skip_stack and self._skip_stack[-1] != tag_l:
                    self._skip_stack.pop()
                if self._skip_stack:
                    self._skip_stack.pop()
            return
        self.chunks.append(f'</{tag_l}>')

    def handle_data(self, data: str) -> None:
        if not self._skip_stack:
            self.chunks.append(data)

    def handle_entityref(self, name: str) -> None:
        if not self._skip_stack:
            self.chunks.append(f'&{name};')

    def handle_charref(self, name: str) -> None:
        if not self._skip_stack:
            self.chunks.append(f'&#{name};')


def _strip_boilerplate_html(html_text: str) -> str:
    filt = _CleanContentFilter()
    try:
        filt.feed(html_text)
        filt.close()
    except Exception:
        return html_text
    return ''.join(filt.chunks)


_LEADING_EMOJI_RE = re.compile(r'^[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+\s*')


_SIBLING_ROLE_HEADING_RE = re.compile(
    r'^##\s+(?:senior\s+|junior\s+|lead\s+)?'
    r'(?:software\s+engineer|product\s+manager|project\s+manager|projektmanager|'
    r'account\s+executive|customer\s+success|sales\s+development|softwareentwickler|'
    r'it-(?:support|administrator)|data\s+(?:engineer|scientist|analyst)|'
    r'business\s+analyst|ux/?ui\s+designer|frontend|backend|full[- ]?stack|'
    r'devops|marketing\s+manager|hr\s+manager|recruiter)\b',
    re.I,
)


def _trim_around_posting(text: str, job_title: str) -> str:
    if not text:
        return ''
    lines = text.splitlines()
    start_idx = 0
    if job_title.strip():
        for idx, line in enumerate(lines):
            stripped = line.lstrip('# ').strip()
            if stripped and len(stripped) <= 180 and _title_match_score(stripped, job_title) >= 0.75:
                start_idx = idx
                break
    trimmed: list[str] = []
    char_count = 0
    for offset, line in enumerate(lines[start_idx:]):
        cleaned_line = _LEADING_EMOJI_RE.sub('', line)
        if cleaned_line != line and 3 <= len(cleaned_line.strip()) <= 65 and not cleaned_line.strip().endswith('.'):
            cleaned_line = f'## {cleaned_line.strip()}'
        stripped_line = cleaned_line.strip()
        if char_count >= 500 and _TAIL_STOP_HEADING_RE.match(stripped_line):
            break
        if (
            offset > 0
            and char_count >= 250
            and _SIBLING_ROLE_HEADING_RE.match(stripped_line)
            and _title_match_score(stripped_line.lstrip('# ').strip(), job_title) < 0.5
        ):
            break
        trimmed.append(cleaned_line)
        char_count += len(cleaned_line) + 1
        if char_count >= MAX_POSTING_CHARS:
            break
    while trimmed and not trimmed[-1].strip():
        trimmed.pop()
    while len(trimmed) >= 2 and trimmed[-1].strip() and len(trimmed[-1].strip()) <= 16 and not trimmed[-1].strip().endswith(('.', '!', '?')) and not trimmed[-2].strip():
        trimmed.pop()
        while trimmed and not trimmed[-1].strip():
            trimmed.pop()
    result = '\n'.join(trimmed).strip()
    if len(result) > MAX_POSTING_CHARS:
        result = result[: MAX_POSTING_CHARS - 1].rsplit('\n', 1)[0].rstrip()
    return result


_BLOCK_LINE_TAGS = frozenset({
    'p', 'div', 'li', 'tr', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'dt', 'dd',
    'section', 'article', 'aside', 'header', 'footer', 'address', 'br',
})


def _element_lines(node: _Element) -> list[str]:
    parts: list[str] = []

    def walk(cur: _Element) -> None:
        if cur.hidden:
            return
        is_block = cur.tag in _BLOCK_LINE_TAGS
        if is_block:
            parts.append('\n')
        for child in cur.children:
            if isinstance(child, str):
                parts.append(child)
            elif isinstance(child, _Element):
                walk(child)
        if is_block:
            parts.append('\n')

    walk(node)
    text = ''.join(parts)
    return [' '.join(line.split()).strip() for line in text.splitlines() if line.strip()]


def _extract_contact_supplement(html_text: str) -> str:
    """Extract contact cards (including <aside>/sidebars) and mailto: addresses before boilerplate stripping."""
    parser = _TreeParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        return ''
    root = parser.root

    blocks: list[str] = []
    seen_blocks: set[str] = set()
    mailto_emails: list[str] = []
    seen_emails: set[str] = set()

    for node in _walk_elements(root):
        if node.tag == 'a':
            href = (node.attrs.get('href') or '').strip()
            match = _MAILTO_HREF_RE.match(href)
            if match:
                addr = unquote(match.group(1)).strip()
                if addr and '@' in addr and addr.casefold() not in seen_emails:
                    seen_emails.add(addr.casefold())
                    mailto_emails.append(addr)
        if node.tag in {'aside', 'section', 'div', 'article', 'footer'}:
            cls = node.attrs.get('class') or ''
            el_id = node.attrs.get('id') or ''
            role = (node.attrs.get('role') or '').casefold()
            is_contact_container = bool(
                node.tag == 'aside'
                or role == 'complementary'
                or _CONTACT_ATTR_RE.search(f'{cls} {el_id}')
            )
            if not is_contact_container and node.tag != 'footer':
                continue
            raw_text = _visible_text(node, limit=1400)
            if not raw_text or len(raw_text) < 12 or len(raw_text) > 1200:
                continue
            if not (_CONTACT_TEXT_CUE_RE.search(raw_text) or _EMAIL_IN_TEXT_RE.search(raw_text)):
                continue
            lines = _element_lines(node)
            block = '\n'.join(lines) if lines else raw_text
            key = block.casefold()
            if key in seen_blocks or any(key in existing for existing in seen_blocks):
                continue
            seen_blocks = {existing for existing in seen_blocks if existing not in key}
            seen_blocks.add(key)
            blocks.append(block)

    combined = '\n\n'.join(blocks[:4])
    missing_mailto = [addr for addr in mailto_emails if addr.casefold() not in combined.casefold()]
    if missing_mailto:
        extra = 'Kontakt E-Mail: ' + ', '.join(missing_mailto[:4])
        combined = f'{combined}\n{extra}' if combined else extra
    return combined[:_MAX_CONTACT_SUPPLEMENT_CHARS].strip()


def _append_contact_supplement(base_text: str, html_text: str) -> str:
    supplement = _extract_contact_supplement(html_text)
    if not supplement:
        return base_text
    base_fold = base_text.casefold()
    new_lines: list[str] = []
    for line in supplement.splitlines():
        clean = line.strip()
        if not clean:
            continue
        if clean.casefold() in base_fold:
            continue
        new_lines.append(clean)
    if not new_lines:
        return base_text
    addition = '\n'.join(new_lines)
    if len(base_text) + len(addition) + 2 <= MAX_POSTING_CHARS:
        return f'{base_text}\n\n{addition}'
    room = MAX_POSTING_CHARS - len(addition) - 2
    if room >= _MIN_ENRICHED_CHARS:
        trimmed_base = base_text[:room].rsplit('\n', 1)[0].rstrip()
        return f'{trimmed_base}\n\n{addition}'
    return base_text


def extract_full_posting_text(
    body: bytes,
    page_url: str,
    job_title: str = '',
) -> str:
    html_text = _decode_html(body)
    if challenges.is_bot_challenge(html_text):
        return ''

    candidates: list[str] = []

    try:
        extracted = extract_html_jobs(body[:MAX_HTML_BYTES], page_url)
    except Exception:
        extracted = {}
    jobs_found = extracted.get('jobs') or []
    best_structured = ''
    best_structured_score = 0.0
    for item in jobs_found:
        desc = str(item.get('description') or '').strip()
        if not desc:
            continue
        score = _title_match_score(str(item.get('title') or ''), job_title) if job_title else 0.8
        if len(jobs_found) == 1 and score == 0.0:
            score = 0.7
        if score >= 0.6 and (score > best_structured_score or (score == best_structured_score and len(desc) > len(best_structured))):
            best_structured = desc
            best_structured_score = score
    if best_structured and not _TRUNCATION_TAIL_RE.search(best_structured):
        candidates.append(_trim_around_posting(best_structured, job_title))

    cleaned_html = _strip_boilerplate_html(html_text)
    cleaned_text = description_text(cleaned_html) or ''
    if cleaned_text:
        focused = _trim_around_posting(cleaned_text, job_title)
        if focused:
            candidates.append(focused)

    title_tokens = _norm_title_tokens(job_title)
    valid = []
    for cand in candidates:
        if len(cand) < _MIN_ENRICHED_CHARS or _LOGIN_WALL_RE.search(cand[:800]):
            continue
        if title_tokens:
            cand_fold = cand.casefold()
            if not any(tok in cand_fold for tok in title_tokens):
                continue
        valid.append(cand)
    if not valid:
        return ''
    best = max(valid, key=len)
    return _append_contact_supplement(best, html_text)


def extract_posting_contact_text(
    body: bytes,
    page_url: str,
    job_title: str = '',
) -> str:
    """Extract contact cards, mailto links, and main posting text for contact discovery."""
    html_text = _decode_html(body)
    if challenges.is_bot_challenge(html_text):
        return ''
    parts: list[str] = []
    supplement = _extract_contact_supplement(html_text)
    if supplement:
        parts.append(supplement)
    cleaned_html = _strip_boilerplate_html(html_text)
    cleaned_text = description_text(cleaned_html) or ''
    if cleaned_text and not _LOGIN_WALL_RE.search(cleaned_text[:800]):
        focused = _trim_around_posting(cleaned_text, job_title) or cleaned_text[:MAX_POSTING_CHARS]
        if focused:
            parts.append(focused)
    return '\n\n'.join(parts)[:MAX_POSTING_CHARS].strip()


def fetch_posting_contact_text(
    url: str | None,
    *,
    job_title: str = '',
    client_factory: Any = None,
) -> str | None:
    """Fetch a public job posting page to discover contact person and email details.

    Must only be called outside DB write transactions. Fails open (returns None) on any error.
    """
    fetch_url, _ = _normalize_fetch_url(url)
    if not fetch_url:
        return None
    cache_key = (fetch_url, _clean_text(job_title).casefold())
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _CONTACT_CACHE.get(cache_key)
        if cached is not None and now - cached[0] < _CACHE_TTL_SECONDS:
            _CONTACT_CACHE.move_to_end(cache_key)
            return cached[1] or None

    extracted = ''
    try:
        client = (
            client_factory()
            if client_factory is not None
            else Client(
                Path(tempfile.gettempdir()) / 'radius-posting-fetch',
                timeout=6,
                delay=0.2,
                max_requests=4,
                persist_captures=False,
            )
        )
        record, body = client.get(fetch_url)
        content_type = str(record.get('content_type') or '').casefold()
        if record.get('state') != 'ok' or not body or (content_type and 'html' not in content_type):
            return None
        final_url = str(record.get('final_url') or fetch_url)
        html_text = _decode_html(body)
        if challenges.is_bot_challenge(html_text):
            return None

        detail_url = _find_card_detail_url(html_text, final_url, job_title)
        if detail_url:
            detail_rec, detail_body = client.get(detail_url)
            detail_ct = str(detail_rec.get('content_type') or '').casefold()
            if (
                detail_rec.get('state') == 'ok'
                and detail_body
                and (not detail_ct or 'html' in detail_ct)
            ):
                extracted = extract_posting_contact_text(
                    detail_body,
                    str(detail_rec.get('final_url') or detail_url),
                    job_title=job_title,
                )
        if not extracted:
            extracted = extract_posting_contact_text(body, final_url, job_title=job_title)
    except Exception as exc:
        logger.debug('Posting contact fetch skipped for %s: %s', fetch_url, exc)
        return None

    with _CACHE_LOCK:
        _CONTACT_CACHE[cache_key] = (now, extracted)
        _CONTACT_CACHE.move_to_end(cache_key)
        while len(_CONTACT_CACHE) > _CACHE_MAX_SIZE:
            _CONTACT_CACHE.popitem(last=False)
    return extracted or None


def fetch_posting_detail(
    url: str | None,
    *,
    job_title: str = '',
    existing_description: str = '',
    force: bool = False,
    client_factory: Any = None,
) -> tuple[str | None, str | None]:
    """Fetch the full posting description and resolved detail URL when a listing is thin, truncated, or synthetic.

    Returns ``(description, detail_url)`` where ``detail_url`` is populated only when a multi-role
    listing unambiguously resolves to a single verified detail page matching ``job_title``.
    Must only be called outside DB write transactions. Fails open on any error.
    """
    if not force and not needs_full_posting_fetch(existing_description, url):
        return None, None
    fetch_url, _ = _normalize_fetch_url(url)
    if not fetch_url:
        return None, None

    cache_key = (fetch_url, _clean_text(job_title).casefold())
    existing_len = len((existing_description or '').strip())
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _CACHE.get(cache_key)
        if cached is not None and now - cached[0] < _CACHE_TTL_SECONDS:
            _CACHE.move_to_end(cache_key)
            cached_desc, cached_detail_url = cached[1], cached[2]
            desc = (
                cached_desc
                if cached_desc and len(cached_desc) >= max(_MIN_ENRICHED_CHARS, existing_len + _MIN_GAIN_CHARS)
                else None
            )
            return desc, cached_detail_url

    extracted = ''
    resolved_detail_url: str | None = None
    try:
        client = (
            client_factory()
            if client_factory is not None
            else Client(
                Path(tempfile.gettempdir()) / 'radius-posting-fetch',
                timeout=6,
                delay=0.2,
                max_requests=6,
                persist_captures=False,
            )
        )
        record, body = client.get(fetch_url)
        content_type = str(record.get('content_type') or '').casefold()
        if record.get('state') != 'ok' or not body or (content_type and 'html' not in content_type):
            return None, None
        final_url = str(record.get('final_url') or fetch_url)
        html_text = _decode_html(body)
        if challenges.is_bot_challenge(html_text):
            return None, None

        detail_url = _find_card_detail_url(html_text, final_url, job_title)
        if detail_url:
            detail_rec, detail_body = client.get(detail_url)
            detail_ct = str(detail_rec.get('content_type') or '').casefold()
            if (
                detail_rec.get('state') == 'ok'
                and detail_body
                and (not detail_ct or 'html' in detail_ct)
            ):
                detail_final_url = str(detail_rec.get('final_url') or detail_url)
                detail_extracted = extract_full_posting_text(
                    detail_body,
                    detail_final_url,
                    job_title=job_title,
                )
                if detail_extracted:
                    extracted = detail_extracted
                    normalized_detail = _normalize_fetch_url(detail_final_url)[0] or detail_url
                    normalized_listing = _normalize_fetch_url(final_url)[0] or fetch_url
                    if normalized_detail != normalized_listing:
                        resolved_detail_url = normalized_detail

        if not extracted:
            extracted = extract_full_posting_text(body, final_url, job_title=job_title)
    except Exception as exc:
        logger.debug('Full posting fetch skipped for %s: %s', fetch_url, exc)
        return None, None

    with _CACHE_LOCK:
        _CACHE[cache_key] = (now, extracted, resolved_detail_url)
        _CACHE.move_to_end(cache_key)
        while len(_CACHE) > _CACHE_MAX_SIZE:
            _CACHE.popitem(last=False)

    description = (
        extracted
        if extracted and len(extracted) >= max(_MIN_ENRICHED_CHARS, existing_len + _MIN_GAIN_CHARS)
        else None
    )
    return description, resolved_detail_url


def fetch_full_posting_description(
    url: str | None,
    *,
    job_title: str = '',
    existing_description: str = '',
    force: bool = False,
    client_factory: Any = None,
) -> str | None:
    """Fetch and extract the full job posting description when the stored description is thin or truncated.

    Must only be called outside DB write transactions. Fails open (returns None) on any network,
    SSRF, bot-challenge, or parsing error so application preparation degrades gracefully.
    """
    description, _detail_url = fetch_posting_detail(
        url,
        job_title=job_title,
        existing_description=existing_description,
        force=force,
        client_factory=client_factory,
    )
    return description
