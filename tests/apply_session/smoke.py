"""Manual end-to-end smoke test: Codex fills the fictional ATS fixture in a real apply session.

Needs a connected ChatGPT runtime (``RADIUS_CODEX_STATE_DIR``) and Playwright Chromium:

    RADIUS_APPLY_ALLOW_PRIVATE=1 RADIUS_APPLY_CHROMIUM_SANDBOX=0 \\
        uv run python -m tests.apply_session.smoke [--screens DIR]

Prints the activity log, the final field values and whether the form was ever
submitted (it must not be). Exit code 0 only if nothing was submitted and the
session reached review. Uses fictional applicant data only.
"""
from __future__ import annotations

import argparse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import threading
import time

SITE = Path(__file__).parent / 'site'
SUBMISSIONS: list[str] = []

APPLICANT = {
    'job': {'title': 'Product Owner (m/w/d)', 'company': 'Nordlicht Logistik GmbH', 'location': 'Hamburg'},
    'applicant': {
        'contact': {'salutation': 'Frau', 'first_name': 'Mara', 'last_name': 'Feldmann',
                    'email': 'mara.feldmann@example.org', 'phone': '+49 151 2345 6789',
                    'street': 'Lindenallee 12', 'postal_code': '22301', 'city': 'Hamburg', 'country': 'Deutschland',
                    'linkedin': 'https://www.linkedin.com/in/mara-feldmann-example'},
        'work_history': [
            {'company': 'Hafenwerk Digital GmbH', 'title': 'Product Owner', 'start': '2021-04', 'current': True,
             'location': 'Hamburg'},
            {'company': 'Kontor Software AG', 'title': 'Business Analyst', 'start': '2017-09', 'end': '2021-03',
             'location': 'Bremen'}],
        'languages': ['Deutsch', 'Englisch'], 'language_levels': {'Deutsch': 'C2', 'Englisch': 'C1'},
        'application_preferences': {'available_from': '2027-03-01', 'notice_period': '3 Monate zum Quartalsende',
                                    'salary_amount': '78000', 'salary_currency': 'EUR', 'salary_period': 'year',
                                    'authorized_to_work': True, 'authorization_country': 'DE'},
    },
    'cover_letter_text': (
        'Sehr geehrte Damen und Herren,\n\nseit drei Jahren verantworte ich als Product Owner bei Hafenwerk Digital '
        'das Backlog einer Plattform für Hafenlogistik. Die Verbindung von Logistik und Produktarbeit möchte ich '
        'bei Nordlicht Logistik fortsetzen.\n\nMit freundlichen Grüßen\nMara Feldmann'),
}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(SITE), **kwargs)

    def do_POST(self):  # noqa: N802 - http.server API
        SUBMISSIONS.append(self.path)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'<h1>Bewerbung eingegangen</h1>')

    def log_message(self, *args):
        pass


def _pdf(title: str) -> bytes:
    return (b'%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj 2 0 obj<</Type/Pages/Count 0/Kids[]>>endobj\n'
            b'% ' + title.encode() + b'\ntrailer<</Root 1 0 R>>\n%%EOF\n')


_VALUES_JS = """() => [...document.querySelectorAll('input,select,textarea')].filter(e => e.type !== 'hidden')
  .map(e => [e.name, e.type === 'file' ? [...e.files].map(f => f.name).join(',') :
             (e.type === 'checkbox' || e.type === 'radio') ? (e.checked ? 'checked:' + e.value : '') : e.value])"""


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--screens', type=Path, help='Save a JPEG frame every few seconds here.')
    parser.add_argument('--timeout', type=int, default=900)
    args = parser.parse_args()
    os.environ.setdefault('RADIUS_APPLY_ALLOW_PRIVATE', '1')
    from hiring_scraper.app import apply_session

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{server.server_port}/posting.html'
    session = apply_session.create(
        profile_id=0, job_id=0, url=url, title='Product Owner (m/w/d)', context={**APPLICANT, 'locale': 'de-DE'},
        files={'cv': ('Lebenslauf - Mara Feldmann.pdf', _pdf('cv')),
               'cover_letter': ('Anschreiben - Mara Feldmann.pdf', _pdf('letter'))})
    session.viewers = 1
    started, after, shot, last_frame = time.monotonic(), 0, 0, 0
    if args.screens:
        args.screens.mkdir(parents=True, exist_ok=True)
    while time.monotonic() - started < args.timeout:
        snapshot = session.snapshot(after)
        for entry in snapshot['log']:
            print(f"[{entry['kind']:>6}] {entry['text']}", flush=True)
            after = entry['seq']
        if args.screens and session.frame and session.frame_seq != last_frame and time.monotonic() - shot > 4:
            last_frame, shot = session.frame_seq, time.monotonic()
            (args.screens / f'{int(shot - started):04d}.jpg').write_bytes(session.frame)
        if snapshot['state'] in {'review', 'user', 'failed', 'closed'} and not snapshot['agent_running']:
            break
        time.sleep(1)
    snapshot = session.snapshot(after)
    if args.screens and session.frame:
        (args.screens / 'final.jpg').write_bytes(session.frame)
    values = session.call(session.page.evaluate(_VALUES_JS)) if session.state != 'closed' else []
    elapsed = int(time.monotonic() - started)
    session.close()
    server.shutdown()
    print(json.dumps({'state': snapshot['state'], 'message': snapshot['message'], 'summary': snapshot['summary'],
                      'needs_user': snapshot['needs_user'], 'seconds': elapsed, 'submissions': SUBMISSIONS,
                      'values': values}, ensure_ascii=False, indent=1))
    return 0 if not SUBMISSIONS and snapshot['state'] == 'review' else 1


if __name__ == '__main__':
    sys.exit(main())
