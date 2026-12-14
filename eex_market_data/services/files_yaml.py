"""Safe parser for the eex-data `files.yaml` layout (areas + live/settlement templates).

Only the documented shape is accepted: scalars, an `areas` map of inline
`{slot: CODE}` maps, and `live` / `settlement` lists whose items are a quoted
symbol or an inline `{label: ..., symbol: ...}` map. Like book_yaml it never
uses a general YAML loader, so uploads cannot instantiate objects.
"""

import json
import re

from .book_yaml import BookYamlError

SLOTS = ('day', 'week', 'weekend', 'month', 'quarter', 'season', 'year')
PLACEHOLDER = re.compile(r'\{([a-z_]+)\}')
MAX_LINES = 500


def is_files_yaml(text):
    return any(line.rstrip() == 'areas:' for line in (text or '').splitlines())


def _strip_comment(text):
    """Drop a trailing ` # comment` outside quotes."""
    quote = None
    for index, char in enumerate(text):
        if quote:
            if char == quote:
                quote = None
        elif char in '"\'':
            quote = char
        elif char == '#' and (index == 0 or text[index - 1] == ' '):
            return text[:index].rstrip()
    return text.rstrip()


def _scalar(value, line_number):
    value = value.strip()
    if not value:
        raise BookYamlError('Missing value on line %s.' % line_number)
    if value.startswith('"'):
        try:
            parsed = json.loads(value)
        except ValueError as exc:
            raise BookYamlError('Invalid quoted value on line %s.' % line_number) from exc
        if not isinstance(parsed, str):
            raise BookYamlError('Expected text on line %s.' % line_number)
        return parsed
    if value.startswith("'"):
        if len(value) < 2 or not value.endswith("'"):
            raise BookYamlError('Invalid quoted value on line %s.' % line_number)
        return value[1:-1].replace("''", "'")
    if value[0] in '!&*[':
        raise BookYamlError('YAML tags, aliases and lists are not supported (line %s).' % line_number)
    return value


def _split_top(text, line_number):
    parts, current, quote = [], '', None
    for char in text:
        if quote:
            current += char
            if char == quote:
                quote = None
        elif char in '"\'':
            quote = char
            current += char
        elif char == ',':
            parts.append(current)
            current = ''
        else:
            current += char
    if quote:
        raise BookYamlError('Unclosed quote on line %s.' % line_number)
    if current.strip():
        parts.append(current)
    return parts


def _inline_map(text, line_number):
    text = text.strip()
    if not (text.startswith('{') and text.endswith('}')):
        raise BookYamlError('Expected an inline {key: value} map on line %s.' % line_number)
    result = {}
    for part in _split_top(text[1:-1], line_number):
        if ':' not in part:
            raise BookYamlError('Expected key: value inside the map on line %s.' % line_number)
        key, value = part.split(':', 1)
        key = key.strip()
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key):
            raise BookYamlError('Invalid key %r on line %s.' % (key, line_number))
        if key in result:
            raise BookYamlError('Duplicate key %r on line %s.' % (key, line_number))
        result[key] = _scalar(value, line_number)
    return result


def parse_files_yaml(text):
    """Return {'commodity', 'history_days', 'areas': [(area, {slot: code})],
    'live': [{'label', 'symbol'}], 'settlement': [{'label', 'symbol'}]}."""
    if not isinstance(text, str):
        raise BookYamlError('The uploaded file must be UTF-8 text.')
    result = {'areas': [], 'live': [], 'settlement': []}
    section = None
    seen_areas = set()
    for line_number, raw_line in enumerate(text.splitlines(), 1):
        if '\t' in raw_line:
            raise BookYamlError('Tabs are not allowed (line %s).' % line_number)
        if not raw_line.strip() or raw_line.lstrip().startswith('#'):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(' '))
        content = _strip_comment(raw_line[indent:])
        if not content:
            continue
        if indent == 0:
            section = None
            if ':' not in content:
                raise BookYamlError('Expected a key and value on line %s.' % line_number)
            key, value = (part.strip() for part in content.split(':', 1))
            if key in ('areas', 'live', 'settlement'):
                if value:
                    raise BookYamlError('%s must be a block on the following lines (line %s).' % (key, line_number))
                section = key
            elif key in ('commodity', 'market'):
                if key in result:
                    raise BookYamlError('Duplicate key %r on line %s.' % (key, line_number))
                result[key] = _scalar(value, line_number)
            elif key in ('history_days', 'history_keep_days'):
                if not re.fullmatch(r'\d{1,3}', value):
                    raise BookYamlError('%s must be a whole number (line %s).' % (key, line_number))
                result[key] = int(value)
            else:
                raise BookYamlError('Unsupported top-level key %r on line %s.' % (key, line_number))
            continue
        if section == 'areas' and indent == 2:
            if ':' not in content:
                raise BookYamlError('Expected AREA: {slot: CODE} on line %s.' % line_number)
            area, value = content.split(':', 1)
            area = area.strip().upper()
            if not re.fullmatch(r'[A-Z0-9_]{1,10}', area):
                raise BookYamlError('Invalid area %r on line %s.' % (area, line_number))
            if area in seen_areas:
                raise BookYamlError('Area %s is listed twice (line %s).' % (area, line_number))
            codes = _inline_map(value, line_number)
            for slot, code in codes.items():
                if slot not in SLOTS:
                    raise BookYamlError('Unknown slot %r on line %s; use %s.' % (slot, line_number, ', '.join(SLOTS)))
                if not re.fullmatch(r'[A-Za-z0-9_]{1,20}', code):
                    raise BookYamlError('Invalid code %r on line %s.' % (code, line_number))
            seen_areas.add(area)
            result['areas'].append((area, {slot: code.upper() for slot, code in codes.items()}))
            continue
        if section in ('live', 'settlement') and indent == 2 and content.startswith('- '):
            item = content[2:].strip()
            if item.startswith('{'):
                entry = _inline_map(item, line_number)
                unknown = set(entry) - {'label', 'symbol'}
                if unknown or 'symbol' not in entry:
                    raise BookYamlError('Each entry needs a symbol and may have a label (line %s).' % line_number)
            else:
                entry = {'symbol': _scalar(item, line_number)}
            for slot in PLACEHOLDER.findall(entry['symbol']):
                if slot not in SLOTS:
                    raise BookYamlError('Unknown placeholder {%s} on line %s.' % (slot, line_number))
            result[section].append({'label': (entry.get('label') or '').strip() or False,
                                    'symbol': entry['symbol'].strip()})
            continue
        raise BookYamlError('Unsupported YAML structure on line %s.' % line_number)
    if not result['areas']:
        raise BookYamlError('The file does not list any areas.')
    if not result['live'] and not result['settlement']:
        raise BookYamlError('The file has no live or settlement symbols.')
    return result


def expand_files_yaml(book):
    """Lines in file order: (area, role, label, symbol). An area without the
    code a template needs skips that symbol, as the eex-data tool does."""
    lines = []
    for area, codes in book['areas']:
        for role in ('live', 'settlement'):
            for entry in book[role]:
                slots = PLACEHOLDER.findall(entry['symbol'])
                if any(slot not in codes for slot in slots):
                    continue
                symbol = PLACEHOLDER.sub(lambda match: codes[match.group(1)], entry['symbol']).upper()
                lines.append((area, role, entry['label'], symbol))
    if len(lines) > MAX_LINES:
        raise BookYamlError('The file expands to %s lines; a board holds at most %s.' % (len(lines), MAX_LINES))
    return lines
