"""Seed a local Radius with a fictional applicant and a job on the apply-session fixture ATS.

    DATABASE_URL=... uv run python -m tests.apply_session.seed_demo --api http://127.0.0.1:8000 \\
        --job-url http://127.0.0.1:8765/posting.html

Uses the fictional CV fixture (Maren Lindner, tests/fixtures/documents/marked_de_cv.tex) through the
real API: profile, German base CV, a tailored CV and a cover letter. Prints the
preparation page URL. Development only.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from hiring_scraper.app.database import SessionLocal
from hiring_scraper.app.models import Company, Job, JobFeed

ROOT = Path(__file__).resolve().parents[2]
DETAILS = {
    'salutation': 'Frau', 'first_name': 'Maren', 'last_name': 'Lindner', 'email': 'maren.lindner@example.test',
    'phone': '+49 421 555 0142', 'street': 'Schlachte 12', 'postal_code': '28195', 'city': 'Bremen',
    'country': 'Deutschland', 'linkedin': 'https://www.linkedin.com/in/maren-lindner-example',
    'preferences': {'available_from': '2027-02-01', 'notice_period': '3 Monate zum Monatsende',
                    'salary_amount': '68000', 'salary_currency': 'EUR', 'salary_period': 'year',
                    'authorized_to_work': True, 'authorization_country': 'DE', 'willing_to_relocate': True},
}


def call(api, method, path, body=None, raw=None, content_type='application/json'):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    request = Request(api + path, data=data, method=method, headers={'Content-Type': content_type})
    try:
        with urlopen(request, timeout=60) as response:
            return json.loads(response.read() or b'null')
    except HTTPError as error:
        raise SystemExit(f'{method} {path}: {error.code} {error.read()[:500]!r}') from None


def unit(identifier, text, role=''):
    return {'id': identifier, 'text': text, 'lead_in': '', 'origin': 'ai', 'sources': [], 'role': role, 'hidden': False}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--api', default='http://127.0.0.1:8000')
    parser.add_argument('--job-url', required=True)
    args = parser.parse_args()

    with SessionLocal.begin() as session:
        company = Company(source='demo', source_id='nordlicht-logistik', name='Nordlicht Logistik GmbH')
        session.add(company)
        session.flush()
        feed = JobFeed(company_id=company.id, provider='html', feed_url=args.job_url, status='active')
        session.add(feed)
        session.flush()
        job = Job(feed_id=feed.id, employer_company_id=company.id, external_id='po-2026', title='Product Owner (m/w/d)',
                  url=args.job_url, location_text='Hamburg', employment_type='Vollzeit',
                  description='Du verantwortest das Backlog unserer Transport-Management-Plattform.')
        session.add(job)
        session.flush()
        job_id = job.id

    profile = call(args.api, 'POST', '/api/v1/profiles', {'name': 'Maren Lindner (demo)', 'application_details': DETAILS})
    pid = profile['id']
    tex = (ROOT / 'tests/fixtures/documents/marked_de_cv.tex').read_bytes()
    call(args.api, 'PUT', f'/api/v1/profiles/{pid}/cv?filename=marked_de_cv.tex&language=de', raw=tex,
         content_type='application/octet-stream')
    structure = call(args.api, 'GET', f'/api/v1/profiles/{pid}/cv/structure?language=de')
    call(args.api, 'PUT', f'/api/v1/profiles/{pid}/cv/structure?language=de',
         {'expected_revision': structure['revision'], 'document': structure['document']})
    cv = structure['document']
    letter = {
        'format': 'radius-letter-v2', 'language': 'de', 'template': 'classic-serif-v1', 'page': 'a4',
        'sender': {'name': 'Maren Lindner', 'lines': ['Schlachte 12', '28195 Bremen', 'maren.lindner@example.test']},
        'recipient_lines': ['Nordlicht Logistik GmbH', 'Hamburg'], 'place_date': 'Bremen, 30. November 2026',
        'subject': unit('u-subject', 'Bewerbung als Product Owner (m/w/d)'),
        'salutation': unit('u-salutation', 'Sehr geehrte Damen und Herren,'),
        'paragraphs': [
            unit('u-p1', 'als Operations Coordinator bei Nordwind Logistics habe ich drei Jahre lang Abläufe zwischen '
                         'Disposition, Lager und IT abgestimmt und Anforderungen für unsere Systeme formuliert.', 'motivation'),
            unit('u-p2', 'Diese Verbindung aus Fachbereich und Entwicklung möchte ich als Product Owner Ihrer '
                         'Transport-Management-Plattform einbringen.', 'bring')],
        'closing': unit('u-closing', 'Mit freundlichen Grüßen'), 'signature': 'Maren Lindner',
    }
    for kind, body in (('cv', cv), ('letter', letter)):
        call(args.api, 'PUT', f'/api/v1/profiles/{pid}/application-documents/{kind}?job_id={job_id}',
             {'expected_version': 0, 'body': body})
    print(json.dumps({'profile_id': pid, 'job_id': job_id,
                      'page': f'/jobs/{job_id}/apply?profile_id={pid}'}))


if __name__ == '__main__':
    main()
