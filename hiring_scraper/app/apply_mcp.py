"""Stdio MCP server that exposes an apply session's browser tools to ``codex exec``.

Codex starts this as ``python -m hiring_scraper.app.apply_mcp <socket>``. Each tool
call is forwarded as one JSON line over the session's private Unix socket; the
session executes it in its browser and enforces the never-submit guard.
"""
from __future__ import annotations

import json
import socket
import sys

_REF = {'type': 'string', 'description': 'Element ref from the latest observe result, e.g. "f0e12".'}

TOOLS = [
    {'name': 'observe', 'description': (
        'Describe the current page: URL, visible text (3500 chars from text_offset) and every visible '
        'field, button and link with a ref, label, current value, options, required flag and validation '
        'error. Refs change after navigation; call observe again after each step.'),
     'inputSchema': {'type': 'object', 'properties': {
         'text_offset': {'type': 'integer', 'minimum': 0, 'description': 'Read more page text from here.'}}}},
    {'name': 'fill', 'description': 'Replace the value of a text input, textarea, date/number input or contenteditable.',
     'inputSchema': {'type': 'object', 'required': ['ref', 'value'],
                     'properties': {'ref': _REF, 'value': {'type': 'string'}}}},
    {'name': 'type_text', 'description': (
        'Click a field and type text key by key, for autocomplete/combobox inputs. Observe afterwards '
        'and click the matching suggestion.'),
     'inputSchema': {'type': 'object', 'required': ['ref', 'value'],
                     'properties': {'ref': _REF, 'value': {'type': 'string'}}}},
    {'name': 'select_option', 'description': 'Choose an option of a native <select> by its visible label.',
     'inputSchema': {'type': 'object', 'required': ['ref', 'option'],
                     'properties': {'ref': _REF, 'option': {'type': 'string'}}}},
    {'name': 'set_checked', 'description': 'Check or uncheck a checkbox, or choose a radio button.',
     'inputSchema': {'type': 'object', 'required': ['ref', 'checked'],
                     'properties': {'ref': _REF, 'checked': {'type': 'boolean'}}}},
    {'name': 'click', 'description': (
        'Click a button, link, tab or custom dropdown option. Refused for controls that would submit '
        'the application.'),
     'inputSchema': {'type': 'object', 'required': ['ref'], 'properties': {'ref': _REF}}},
    {'name': 'upload_file', 'description': 'Attach one of the applicant\'s prepared PDFs to a file input.',
     'inputSchema': {'type': 'object', 'required': ['ref', 'document'], 'properties': {
         'ref': _REF, 'document': {'type': 'string', 'enum': ['cv', 'cover_letter']}}}},
    {'name': 'press_key', 'description': 'Press a key on the focused element, e.g. Enter, Tab, Escape, ArrowDown.',
     'inputSchema': {'type': 'object', 'required': ['key'], 'properties': {'key': {'type': 'string'}}}},
    {'name': 'wait', 'description': 'Wait for the page to update (max 8 seconds).',
     'inputSchema': {'type': 'object', 'properties': {'seconds': {'type': 'number'}}}},
    {'name': 'finish', 'description': (
        'Call once when done or blocked. The applicant then reviews and submits.'),
     'inputSchema': {'type': 'object', 'required': ['summary', 'needs_user'], 'properties': {
         'summary': {'type': 'string', 'description': 'What you filled, in one or two sentences.'},
         'needs_user': {'type': 'array', 'items': {'type': 'string'},
                        'description': 'Each question, consent or blocker the applicant must handle.'}}}},
]


def main(path: str) -> None:
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.connect(path)
    stream = connection.makefile('rwb')

    def send(message):
        sys.stdout.write(json.dumps(message) + '\n')
        sys.stdout.flush()

    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        identifier, method = message.get('id'), message.get('method')
        if method == 'initialize':
            send({'jsonrpc': '2.0', 'id': identifier, 'result': {
                'protocolVersion': (message.get('params') or {}).get('protocolVersion', '2025-06-18'),
                'capabilities': {'tools': {}}, 'serverInfo': {'name': 'radius-apply', 'version': '1'}}})
        elif method == 'tools/list':
            send({'jsonrpc': '2.0', 'id': identifier, 'result': {'tools': TOOLS}})
        elif method == 'tools/call':
            params = message.get('params') or {}
            stream.write(json.dumps({'tool': params.get('name'), 'args': params.get('arguments') or {}}).encode() + b'\n')
            stream.flush()
            reply = json.loads(stream.readline() or b'{"ok": false, "error": "The browser session ended."}')
            text = reply['result'] if reply.get('ok') else reply.get('error', 'failed')
            if not isinstance(text, str):
                text = json.dumps(text, ensure_ascii=False, separators=(',', ':'))
            send({'jsonrpc': '2.0', 'id': identifier,
                  'result': {'content': [{'type': 'text', 'text': text}], 'isError': not reply.get('ok')}})
        elif identifier is not None:
            send({'jsonrpc': '2.0', 'id': identifier, 'result': {}})


if __name__ == '__main__':
    main(sys.argv[1])
