import json
import re
from functools import lru_cache


@lru_cache(maxsize=128)
def _tex_language_pairs(source):
    from hiring_scraper.matching import LANGUAGE_PATTERNS, LANGUAGE_LEVEL
    if not isinstance(source, str) or len(source) > 100000:
        return ()
    source = re.sub(r'(?<!\\)%[^\n]*', '', source)
    sections = list(re.finditer(r'\\(?:cvsection|(?:sub)?section)\*?\s*\{([^{}\n]+)\}', source, re.I))
    found = {}
    allowed = {'textbf', 'emph', 'textit', 'textnormal', 'textsf', 'textrm', 'small',
               'footnotesize', 'normalsize', 'quad', 'qquad', 'hfill', 'hspace',
               'vspace', 'par', 'noindent', 'textbar'}
    for index, heading in enumerate(sections):
        prefix = source[:heading.start()]
        depth = 0
        for command in re.findall(r'\\(?:if[A-Za-z]*|fi)\b', prefix):
            depth = max(0, depth - 1) if command == r'\fi' else depth + 1
        braces = re.sub(r'\\[{}]', '', prefix)
        if depth or braces.count('{') != braces.count('}'):
            continue
        if heading[1].strip().casefold() not in {'languages', 'language skills', 'sprachen', 'sprachkenntnisse', 'idiomas', 'langues'}:
            continue
        end = sections[index + 1].start() if index + 1 < len(sections) else len(source)
        document_end = source.find(r'\end{document}', heading.end())
        if document_end >= 0:
            end = min(end, document_end)
        text = re.sub(r'(?<!\\)%[^\n]*', '', source[heading.end():end])
        commands = set(re.findall(r'\\([A-Za-z]+)', text))
        if commands - allowed:
            continue
        text = re.sub(r'\\[A-Za-z]+\*?(?:\[[^\]]*\])?', ' ', text)
        text = re.sub(r'[{}~\\|&]', ' ', text)
        hits = sorted((hit.start(), hit.end(), name) for name, pattern in LANGUAGE_PATTERNS.items()
                      for hit in pattern.finditer(text))
        for offset, (_, stop, name) in enumerate(hits):
            next_start = hits[offset + 1][0] if offset + 1 < len(hits) else len(text)
            level = LANGUAGE_LEVEL.search(text[stop:next_start])
            if level:
                value = level.group().upper()
                value = value if re.fullmatch(r'[ABC][12]', value) else 'native'
                found.setdefault(name, set()).add(value)
    return tuple((name, next(iter(values))) for name, values in found.items() if len(values) == 1)


def parse_tex_languages(source):
    return dict(_tex_language_pairs(source))


def cv_language_fallback(cv, declared_levels):
    if cv is None:
        return {}
    variants = cv.variants or {}
    canonical = variants.get('en') or variants.get('de')
    source = canonical.get('text', '') if canonical else cv.extracted_text
    declared = {name.casefold() for name in (declared_levels or {})}
    return {name: level for name, level in _parsed_languages(source or '').items() if name.casefold() not in declared}


@lru_cache(maxsize=8)
def _parsed_languages_cached(source: str) -> tuple:
    return tuple(parse_tex_languages(source).items())


def _parsed_languages(source: str) -> dict:
    return dict(_parsed_languages_cached(source))


@lru_cache(maxsize=8)
def _career_facts_cached(source: str) -> str:
    return json.dumps(career_facts_from_tex(source))


def _description(text):
    text = re.sub(r'^\\newcommand\{\\Radius[A-Za-z]+\}\{(.*)\}\s*$', r'\1', text, flags=re.MULTILINE)
    escapes = []
    def escape(match):
        escapes.append(match[1] or {'textbackslash': '\\', 'textasciitilde': '~', 'textasciicircum': '^'}[match[2]])
        return f'\x00{len(escapes) - 1}\x00'
    text = re.sub(r'\\([&%$#_{}])|\\(textbackslash|textasciitilde|textasciicircum)\{\}', escape, text)
    text = re.sub(r'%[^\n]*', '', text)
    text = re.sub(r'\\(?:begin|end)\{itemize\}', '', text)
    text = re.sub(r'\\(?:item|par)\b', '\n', text)
    text = re.sub(r'\\(?:textbf|emph)\{', '{', text)
    if re.search(r'\\[a-zA-Z]', text):
        raise ValueError('Use plain text, itemize, textbf, emph and par inside responsibility blocks.')
    text = re.sub(r'[{}]', '', text)
    text = re.sub(r'\x00(\d+)\x00', lambda m: escapes[int(m[1])], text)
    return '\n'.join(line.strip() for line in text.splitlines() if line.strip())


def parse_tex_cv(source):
    from hiring_scraper.app.profiles import ApplicationExperience
    if len(source) > 100000 or '\\begin{document}' not in source or '\\end{document}' not in source:
        raise ValueError('Use a complete LaTeX CV under 100,000 characters.')
    result = {'experiences': [], 'education': []}
    entry, description, ids = None, None, set()
    profile, profile_seen = None, False
    def fail():
        raise ValueError('Invalid CV history markers. Use the CV formatting prompt; check IDs, dates and entry boundaries.')
    for line in source.splitlines():
        marker = re.fullmatch(r'\s*% radius:(.*)', line)
        if marker:
            token = marker[1]
            if token == 'profile':
                if entry is not None or profile is not None or profile_seen:
                    fail()
                profile, profile_seen = [], True
            elif token == 'endprofile':
                if profile is None:
                    fail()
                if len(_description('\n'.join(profile))) > 10000:
                    fail()
                profile = None
            elif token.startswith('entry '):
                if entry is not None or profile is not None:
                    fail()
                try:
                    data = json.loads(token[6:])
                    if not isinstance(data, dict) or set(data) != {'id', 'kind', 'company', 'title', 'location', 'start', 'end', 'current'}:
                        fail()
                    kind = data.pop('kind')
                    if kind not in {'work', 'study'}:
                        fail()
                    entry = ApplicationExperience.model_validate(data, strict=True).model_dump()
                except (ValueError, TypeError):
                    fail()
                if entry['id'] in ids:
                    fail()
                ids.add(entry['id'])
                description = None
            elif token == 'responsibilities':
                if entry is None or description is not None:
                    fail()
                description = []
            elif token == 'end':
                if entry is None or description is None:
                    fail()
                entry['description'] = _description('\n'.join(description))
                if len(entry['description']) > 10000:
                    fail()
                result['experiences' if kind == 'work' else 'education'].append(entry)
                entry, description = None, None
            else:
                fail()
        elif profile is not None:
            profile.append(line)
        elif description is not None:
            description.append(line)
    if entry is not None or profile is not None or not ids or any(len(rows) > 20 for rows in result.values()):
        fail()
    return result


def history_facts(history):
    return {kind: sorted((row['id'], row['company'], row['start'], row['end'] or '', row['current'])
                         for row in history[kind]) for kind in ('experiences', 'education')}


@lru_cache(maxsize=128)
def _career_facts_json(source):
    try:
        facts = parse_tex_cv(source)
    except ValueError:
        return '{}'
    return json.dumps({kind: [{key: value for key, value in row.items()
                              if key not in ('id', 'cv_bullet_ids')} for row in rows]
                       for kind, rows in facts.items() if rows}, ensure_ascii=False)


def career_facts_from_tex(source):
    return json.loads(_career_facts_json(source))


def cv_career_fallback(cv):
    if cv is None:
        return {}
    variants = cv.variants or {}
    canonical = variants.get('en') or variants.get('de')
    source = canonical.get('text', '') if canonical else cv.extracted_text
    return json.loads(_career_facts_cached(source or ''))


_PROJECT_TITLES = {'academic projects', 'studienprojekte', 'projects', 'projekte'}
_MATCH_SECTION_TITLES = _PROJECT_TITLES | {
    'certifications and training', 'zertifikate und weiterbildung',
    'certifications', 'zertifikate', 'publication', 'publications', 'publikation', 'publikationen',
}


@lru_cache(maxsize=8)
def _matching_sections(source, language):
    from hiring_scraper.documents import import_marked_tex
    from hiring_scraper.documents.text import unit_full_text

    try:
        doc = import_marked_tex(source, language=language)
    except (ImportError, ValueError):
        # Older marked CVs can have valid history in an unsupported page layout.
        return ()
    rows = []
    for section in doc.sections:
        if section.kind not in ('profile', 'skills') and section.title.casefold() not in _MATCH_SECTION_TITLES:
            continue
        for unit in section.units:
            if not unit.hidden and (text := unit_full_text(unit)):
                label = section.title or section.kind
                if label.casefold() in _PROJECT_TITLES:
                    project, _, evidence = text.partition(': ')
                    if evidence and len(project) <= 100:
                        label, text = f'{label} — {project}', evidence
                kind = 'project' if section.title.casefold() in _PROJECT_TITLES else 'section'
                rows.append((f'{kind}.{language}.{unit.id}', label, text))
                if len(rows) == 60:
                    return tuple(rows)
    return tuple(rows)


def cv_matching_sources(cv):
    if cv is None:
        return ()
    variants = cv.variants or {'en': {'text': cv.extracted_text}}
    rows = []
    for language in ('en', 'de'):
        source = (variants.get(language) or {}).get('text')
        if not source:
            continue
        if language == 'de' and variants.get('en'):
            # Translations are evidence only. Work history and dates stay canonical.
            for kind, entries in career_facts_from_tex(source).items():
                for index, entry in enumerate(entries):
                    key = f'cv.de.{kind}[{index}]'
                    rows.append((key, '', f"{entry['title']}: {entry['description']}"))
        rows.extend(_matching_sections(source, language))
    # Keep projects in both languages and translated duties ahead of repeat skill lists.
    rows.sort(key=lambda row: 0 if row[0].startswith('project.') else 1 if row[0].startswith('cv.') else 2)
    return tuple(rows)
