from __future__ import annotations

import hashlib
import json

from typing import Any

from sqlalchemy import select

from hiring_scraper.app.models import JobAnalysis, MatchEvidence


class MatchDocuments(dict):
    pass


USABLE_ANALYSIS_STATUSES = ('ok', 'stale')


def _usable_analysis(row) -> bool:
    return getattr(row, 'status', None) in USABLE_ANALYSIS_STATUSES and isinstance(getattr(row, 'payload', None), dict)


def load_match_documents(session, jobs, profiles) -> MatchDocuments:
    jobs, profiles = list(jobs), list(profiles)
    documents = MatchDocuments()
    if session is None or not jobs:
        return documents
    job_ids = sorted({job.id for job in jobs if job.id is not None})
    profile_ids = sorted({profile.id for profile in profiles if profile.id is not None})
    for start in range(0, len(job_ids), 800):
        batch = job_ids[start:start + 800]
        for row in session.scalars(
            select(JobAnalysis).where(JobAnalysis.job_id.in_(batch)).execution_options(populate_existing=True)
        ):
            if _usable_analysis(row):
                documents[('job', row.job_id)] = row
        if profile_ids:
            for row in session.scalars(select(MatchEvidence).where(
                    MatchEvidence.job_id.in_(batch), MatchEvidence.profile_id.in_(profile_ids)
            ).execution_options(populate_existing=True)):
                documents[('pair', row.profile_id, row.job_id)] = row
    return documents


def evidence_output_digest(payload: dict) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def evidence_stamp(analysis_hash: str | None, evidence_analysis_hash: str | None,
                   evidence_units_hash: str | None, evidence_version: str | None = None) -> str:
    version = hashlib.sha256((evidence_version or '').encode('utf-8')).hexdigest()[:16] if evidence_version else ''
    return ':'.join([analysis_hash or '', (evidence_analysis_hash or '')[:16], (evidence_units_hash or '')[:16],
                     version])


def pair_rows(documents, job_id: int | None, profile_id: int | None) -> tuple[Any, Any]:
    if not documents or job_id is None or profile_id is None:
        return None, None
    analysis = documents.get(('job', job_id))
    evidence = documents.get(('pair', profile_id, job_id))
    if analysis is None or not _usable_analysis(analysis):
        return None, None
    if evidence is None or evidence.analysis_hash != analysis.result_hash or not isinstance(evidence.payload, dict):
        return analysis, None
    return analysis, evidence


def documents_stamp(documents, job_id: int | None, profile_id: int | None) -> str:
    analysis, evidence = pair_rows(documents, job_id, profile_id)
    return evidence_stamp(
        getattr(analysis, "result_hash", None) if analysis is not None else None,
        getattr(evidence, 'analysis_hash', None), getattr(evidence, 'units_hash', None),
        getattr(evidence, 'version', None),
    )


def pair_inputs(documents, job_id: int | None, profile_id: int | None) -> tuple[dict | None, dict | None]:
    analysis, evidence = pair_rows(documents, job_id, profile_id)
    if analysis is None or evidence is None:
        return None, None
    return analysis.payload, evidence.payload
