from __future__ import annotations

import json
import socket
import sys

FINISH_OUTCOMES = (
    'captcha', 'form_unavailable', 'account_or_otp', 'missing_fact',
    'posting_gone', 'posting_unclear', 'not_eligible', 'completed',
)

_REF = {'type': 'string', 'description': 'Element ref from the latest observe result, e.g. "@e12" (from snapshot) or "f0e12" (from frames).'}

TOOLS = [
    {'name': 'observe', 'description': (
        'Describe the current page: URL, visible text (6000 chars from text_offset), open tabs, a compact '
        'context-preserving accessibility tree (snapshot with @eN refs, including cross-origin iframes and '
        'Shadow DOM), and structured DOM frames (f0eN refs with labels, values, options, hidden file inputs, '
        'required flags and validation errors). Refs change after navigation or opening/closing dropdown '
        'modals; call observe again after each step.'),
     'inputSchema': {'type': 'object', 'properties': {
         'text_offset': {'type': 'integer', 'minimum': 0, 'description': 'Read more page text from here.'}}}},
    {'name': 'fill', 'description': (
        'Replace the value of a text input, textarea, date/number input (YYYY-MM-DD sets full HTML5 date '
        'inputs even when shown as spinbuttons) or contenteditable.'),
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
    {'name': 'click_text', 'description': (
        'Click the visible element whose text matches, e.g. "Jetzt bewerben", when observe lists no ref '
        'for it (script links, styled divs). Same submit guard as click.'),
     'inputSchema': {'type': 'object', 'required': ['text'], 'properties': {
         'text': {'type': 'string'},
         'exact': {'type': 'boolean', 'description': 'Match the whole text instead of a substring.'}}}},
    {'name': 'navigate', 'description': (
        'Open a public http(s) URL in the current tab, e.g. a link href, the careers page or an ATS '
        'application URL found in the page text.'),
     'inputSchema': {'type': 'object', 'required': ['url'], 'properties': {'url': {'type': 'string'}}}},
    {'name': 'go_back', 'description': 'Go back one page in the current tab.',
     'inputSchema': {'type': 'object', 'properties': {}}},
    {'name': 'switch_tab', 'description': 'Show and work in another open tab (index from observe.tabs).',
     'inputSchema': {'type': 'object', 'required': ['index'], 'properties': {'index': {'type': 'integer', 'minimum': 0}}}},
    {'name': 'scroll', 'description': (
        'Scroll the page (direction up/down/top/bottom) or scroll an element into view (ref), to load '
        'lazy content or reveal more fields.'),
     'inputSchema': {'type': 'object', 'properties': {
         'direction': {'type': 'string', 'enum': ['up', 'down', 'top', 'bottom']}, 'ref': _REF}}},
    {'name': 'upload_file', 'description': 'Attach one of the applicant\'s prepared PDFs (CV, cover letter, or saved additional documents such as Arbeitszeugnisse / certificates) to a file input (including hidden ones) or an upload button/dropzone.',
     'inputSchema': {'type': 'object', 'required': ['ref', 'document'], 'properties': {
         'ref': _REF, 'document': {'type': 'string', 'description': 'Document key from "Documents you can upload", e.g. "cv", "cover_letter", or "attachment_<id>".'}}}},
    {'name': 'press_key', 'description': 'Press a key on the focused element, e.g. Enter, Tab, Escape, ArrowDown.',
     'inputSchema': {'type': 'object', 'required': ['key'], 'properties': {'key': {'type': 'string'}}}},
    {'name': 'wait', 'description': 'Wait for the page to update (max 8 seconds).',
     'inputSchema': {'type': 'object', 'properties': {'seconds': {'type': 'number'}}}},
    {'name': 'prepare_email', 'description': (
        'Prepare an application email draft when no working web application form is available '
        '(e.g. the employer only accepts applications by email, or the form is broken/blocked) and '
        'an employer application email address is shown. Leave subject/body empty to use Radius defaults; '
        'the applicant reviews and sends it in Radius.'),
     'inputSchema': {'type': 'object', 'required': ['to'], 'properties': {
         'to': {'type': 'string', 'description': 'Employer application email address from the posting or site.'},
         'subject': {'type': 'string', 'description': 'Optional subject line (e.g. with reference number). Leave empty for Radius default.'},
         'body': {'type': 'string', 'description': 'Optional email body. Leave empty for Radius default crafted from the cover letter.'},
         'attachments': {'type': 'array', 'items': {'type': 'string'},
                         'description': 'Optional document keys from "Documents you can upload" (defaults to all available documents).'},
         'reason': {'type': 'string', 'description': 'Short explanation why applying by email instead of a web form.'}}}},
    {'name': 'finish', 'description': (
        'Call once when done or blocked. The applicant then reviews and submits.'),
     'inputSchema': {'type': 'object', 'required': ['summary', 'needs_user'], 'properties': {
         'summary': {'type': 'string', 'description': 'What you filled, in one or two sentences.'},
         'needs_user': {'type': 'array', 'items': {'type': 'string'},
                        'description': 'Each question, consent or blocker the applicant must handle.'}}}},
]

EMAIL_SEND_TOOL = {
    'name': 'send_email',
    'description': (
        'Send the application by email ONCE when no working web application form is available '
        '(e.g. the posting only accepts email applications or the form cannot be completed before submission) '
        'and an employer application email address is given. The applicant explicitly enabled email sending '
        'for this session. Uses the applicant\'s prepared PDFs; never call when a usable web form exists '
        'or more than once.'
    ),
    'inputSchema': {
        'type': 'object',
        'required': ['to'],
        'properties': {
            'to': {'type': 'string', 'description': 'Employer application email address from the posting or site.'},
            'subject': {'type': 'string', 'description': 'Optional subject line (e.g. with reference number). Leave empty for Radius default.'},
            'body': {'type': 'string', 'description': 'Optional email body. Leave empty for Radius default crafted from the cover letter.'},
            'attachments': {'type': 'array', 'items': {'type': 'string'},
                            'description': 'Optional document keys from "Documents you can upload" (defaults to all available documents).'},
            'reason': {'type': 'string', 'description': 'Short explanation why applying by email instead of a web form.'},
        },
    },
}

AUTONOMOUS_TOOLS = [
    {**tool, 'description': 'Click a non-final control, including registration/login. Use submit_application for final submission.'}
    if tool['name'] in {'click', 'click_text'} else
    {
        'name': 'finish',
        'description': 'Record the result and any blockers after confirming receipt or exhausting supported actions.',
        'inputSchema': {
            'type': 'object',
            'required': ['summary', 'needs_user'],
            'properties': {
                'summary': {'type': 'string', 'description': 'What you observed or filled, in one or two sentences.'},
                'needs_user': {
                    'type': 'array',
                    'items': {'type': 'string'},
                    'description': 'Each question, consent or blocker the applicant must handle.',
                },
                'outcome': {
                    'type': 'string',
                    'enum': list(FINISH_OUTCOMES),
                    'description': (
                        'Why you stopped. captcha: a CAPTCHA or anti-bot gate blocks the form. '
                        'form_unavailable: this exact job is open but has no working web form. '
                        'account_or_otp: login, email verification or a one-time code is required. '
                        'missing_fact: a mandatory answer is not in the applicant facts. '
                        'posting_gone: the posting is closed, expired or not found. '
                        'posting_unclear: you could not confirm that the page belongs to this exact job. '
                        'not_eligible: the page states a requirement the applicant does not meet. '
                        'completed: the application was submitted.'
                    ),
                },
                'fallback_email': {
                    'type': 'string',
                    'description': (
                        'If no web application form is available (or the form is blocked before submission) '
                        'and the employer page provides an application email address, put that exact email address here.'
                    ),
                },
                'posting_unavailable': {
                    'type': 'boolean',
                    'description': (
                        'Set true ONLY when the posting is closed, expired, or returns 404/not found '
                        'and no submission was attempted.'
                    ),
                },
                'unavailable_evidence': {
                    'type': 'string',
                    'description': 'Exact visible text from the page confirming the posting is closed or not found.',
                },
            },
        },
    }
    if tool['name'] == 'finish' else tool for tool in TOOLS if tool['name'] != 'prepare_email'
] + [
    {'name': 'submit_application', 'description': 'Attempt the final application submission ONCE after validation and authorisation.',
     'inputSchema': {'type': 'object', 'required': ['ref'], 'properties': {'ref': _REF}}},
    {'name': 'confirm_submission', 'description': 'Verify the exact visible employer application receipt confirmation after submitting.',
     'inputSchema': {'type': 'object', 'required': ['evidence'], 'properties': {'evidence': {'type': 'string'}}}},
    {'name': 'account_password', 'description': 'Fill a password input with the stored origin/email account password, creating one if needed.',
     'inputSchema': {'type': 'object', 'required': ['ref'], 'properties': {'ref': _REF}}},
]


def main(path: str, autonomous: bool = False, allow_email_send: bool = False) -> None:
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
            if autonomous:
                tools = AUTONOMOUS_TOOLS
            elif allow_email_send:
                tools = [*TOOLS, EMAIL_SEND_TOOL]
            else:
                tools = TOOLS
            send({'jsonrpc': '2.0', 'id': identifier, 'result': {'tools': tools}})
        elif method == 'tools/call':
            params = message.get('params') or {}
            stream.write(json.dumps({'tool': params.get('name'), 'args': params.get('arguments') or {}}).encode() + b'\n')
            stream.flush()
            reply = json.loads(stream.readline() or b'{"ok": false, "error": "The browser session ended."}')
            result = reply['result'] if reply.get('ok') else reply.get('error', 'failed')
            value = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, separators=(',', ':'))
            send({'jsonrpc': '2.0', 'id': identifier,
                  'result': {'content': [{'type': 'text', 'text': value}], 'isError': not reply.get('ok')}})
        elif identifier is not None:
            send({'jsonrpc': '2.0', 'id': identifier, 'result': {}})


if __name__ == '__main__':
    main(
        sys.argv[1],
        autonomous='--autonomous' in sys.argv[2:],
        allow_email_send='--allow-email-send' in sys.argv[2:],
    )
