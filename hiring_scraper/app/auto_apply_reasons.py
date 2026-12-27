from __future__ import annotations

from typing import Any

REASON_COPY: dict[str, tuple[str, str]] = {
    'very_fitting_manual': (
        'Great match — kept for you',
        'Score is at or above your manual threshold so you can apply personally.',
    ),
    'ambiguous_channel': (
        'Unclear application route',
        'No clear application email or website was found. Open the posting or re-check.',
    ),
    'channel_disabled': (
        'Channel turned off',
        'This job uses a channel that is currently disabled in Configuration.',
    ),
    'bounced': (
        'Email bounced',
        'Delivery failed. Verify the employer address before applying again.',
    ),
    'form_ready': (
        'Ready to finish on website',
        'Documents are prepared. Open the apply link to complete the form.',
    ),
    'sheet_stale': (
        'Waiting for sheet sync',
        'Auto-apply paused until your manual tracking sheet imports cleanly.',
    ),
    'chatgpt_not_connected': (
        'AI provider disconnected',
        'Reconnect your AI provider in Settings to resume document preparation.',
    ),
    'form_automation_off': (
        'Website automation off',
        'Turn on website automation in Configuration or apply manually.',
    ),
    'circuit_breaker_paused': (
        'Paused by safety breaker',
        'Resume sending after reviewing recent bounces or uncertain submissions.',
    ),
    'outside_send_window': (
        'Waiting for sending hours',
        'Live sending pauses overnight and resumes during the 07:00–22:00 window.',
    ),
    'company_cooldown': (
        'Company cooldown active',
        'Recently applied to this company — another role unlocks after 15 days.',
    ),
    'company_active_radius': (
        'Active in Journey',
        'You already have an active application at this company in Journey.',
    ),
    'company_active_sheet': (
        'Active in tracking sheet',
        'You already have an active application at this company in your sheet.',
    ),
    'company_active_ledger': (
        'Another role in progress',
        'Another auto-apply attempt at this company is already in progress.',
    ),
    'match_ineligible': (
        'Does not meet must-haves',
        'The job failed one of your profile eligibility requirements.',
    ),
    'score_below_min': (
        'Below minimum score',
        'Match score dropped below your configured auto-apply minimum.',
    ),
    'job_filtered': (
        'Filtered out',
        'Excluded by your scrape or job filters.',
    ),
    'match_requires_verification': (
        'Needs a fact check first',
        'The match depends on an unverified requirement — review on the job page.',
    ),
    'already_in_ledger': (
        'Already handled',
        'Another auto-apply record already covers this vacancy.',
    ),
    'already_tracked': (
        'Already in Journey',
        'This job is already tracked in your Journey or external sheet.',
    ),
    'skipped_by_user': (
        'Not interested',
        'You marked this role Not interested here or in your Journey.',
    ),
    'job_inactive': (
        'Posting closed',
        'The job is no longer active on the employer feed.',
    ),
    'posting_unavailable': (
        'Posting closed on portal',
        'The employer portal reported this vacancy is closed or not found.',
    ),
    'posting_language_unsupported': (
        'Unsupported posting language',
        'The posting is written in a language other than German or English.',
    ),
    'linkedin_excluded': (
        'LinkedIn excluded',
        'LinkedIn postings are not auto-applied.',
    ),
    'smtp_not_configured': (
        'SMTP not configured',
        'Configure SMTP on the server to send email applications.',
    ),
    'target_changed': (
        'Apply route changed',
        'The job URL or contact email changed after this application was queued.',
    ),
    'job_or_profile_missing': (
        'Job unavailable',
        'The job or profile record is no longer stored.',
    ),
    'daily_limit_reached': (
        'Daily cap reached',
        'Deferred until the next UTC day.',
    ),
    'profile_match_stale': (
        'Match index refreshing',
        'Waiting for match scores to finish updating after profile edits.',
    ),
    'job_match_dirty': (
        'Match score refreshing',
        'Waiting for this job match score to recompute.',
    ),
    'salutation_recipient_mismatch': (
        'Greeting and recipient do not match',
        'The email goes to one person but greets another. Correct the salutation in the cover letter, then re-check.',
    ),
    'missing_requested_salary': (
        'Posting asks for your salary expectation',
        'Save your salary expectation in Profile or add it to the cover letter, then re-check.',
    ),
    'missing_requested_start_date': (
        'Posting asks for your start date',
        'Save your earliest start date or notice period in Profile or add it to the cover letter, then re-check.',
    ),
    'missing_posting_reference': (
        'Posting asks for a reference number',
        'Find the right reference number in the posting and add it to the cover letter subject, then re-check.',
    ),
    'attachments_too_large': (
        'Default documents exceed the email limit',
        'Shrink a saved document or stop including one by default in Profile, then re-check.',
    ),
}

_LANGUAGE_NAMES = {
    'fr': 'French',
    'sv': 'Swedish',
    'nl': 'Dutch',
    'es': 'Spanish',
    'it': 'Italian',
}


def reason_code(reason: str | None) -> str | None:
    if not reason:
        return None
    if reason in REASON_COPY:
        return reason
    if reason.startswith('posting_language_unsupported:'):
        return 'posting_language_unsupported'
    if reason.startswith('Review before approving:'):
        return 'review_before_approving'
    if reason.startswith('Prepared documents need manual review: Document preparation fell back'):
        return 'unverified_draft'
    if reason.startswith('Prepared documents need manual review:'):
        return 'document_quality'
    if reason.startswith('No confirmed base CV in '):
        return 'missing_base_cv'
    if reason.startswith('Could not determine posting language'):
        return 'unclear_language'
    if reason.startswith('Documents for this job were edited by hand') or reason.startswith('Hand-edited documents'):
        return 'hand_edited'
    if reason.startswith('Posting requests a single combined PDF'):
        return 'combined_pdf'
    if reason.startswith('PDF render failed for '):
        return 'pdf_render_failed'
    if 'captcha' in reason.casefold():
        return 'captcha'
    return None


def human_reason(reason: str | None) -> str | None:
    if not reason:
        return None
    if reason in REASON_COPY:
        return REASON_COPY[reason][0]
    if reason.startswith('posting_language_unsupported:'):
        lang = reason.split(':', 1)[1].strip().lower()
        name = _LANGUAGE_NAMES.get(lang)
        return f'Posting is in {name}' if name else REASON_COPY['posting_language_unsupported'][0]
    return reason


def instruction(reason: str) -> str:
    if reason not in REASON_COPY:
        return reason
    title, action = REASON_COPY[reason]
    return f'{title}. {action}'


def issue_summary(
    *,
    state: str,
    channel: str,
    reason: str | None,
    blocker: str | None = None,
    send_attempted: bool = False,
    pdf_issue_count: int = 0,
    stale_inputs: bool = False,
    has_user_edits: bool = False,
) -> dict[str, Any]:
    raw = (reason or '').strip()
    code = reason_code(raw)

    if state == 'uncertain':
        return {
            'title': 'Confirm whether this went out',
            'action': 'Check your sent mail or the employer portal before retrying or marking sent.',
            'tone': 'warn',
            'detail': raw or 'Submission stopped after starting; outcome could not be confirmed.',
        }

    if state == 'awaiting_approval':
        if stale_inputs:
            return {
                'title': (
                    'Profile changed — update hand-edited documents'
                    if has_user_edits
                    else 'Profile changed — regenerate before approving'
                ),
                'action': (
                    'Your profile changed after these documents were prepared. Open Edit documents to update or regenerate your hand edits before approving.'
                    if has_user_edits
                    else 'Your profile or base CV changed after these documents were prepared. Regenerate to update them before approving.'
                ),
                'tone': 'warn',
                'detail': raw.removeprefix('Review before approving:').strip() or None,
            }
        if raw.startswith('Review before approving:') or pdf_issue_count > 0:
            count_note = (
                f'{pdf_issue_count} PDF check issue{"s" if pdf_issue_count != 1 else ""} flagged.'
                if pdf_issue_count > 0
                else 'Flagged during quality checks.'
            )
            return {
                'title': 'Review flagged documents before sending',
                'action': f'{count_note} Check the preview, re-render, or approve if it looks good.',
                'tone': 'error' if pdf_issue_count > 0 else 'warn',
                'detail': raw.removeprefix('Review before approving:').strip() or None,
            }
        return {
            'title': 'Ready for your approval',
            'action': (
                'Inspect the prepared CV and cover letter, then approve to run the automated form.'
                if channel == 'form'
                else 'Review the email and attached PDFs, then approve to send.'
            ),
            'tone': 'info',
            'detail': None,
        }

    if state == 'sent':
        return {
            'title': 'Sent by email' if channel == 'email' else 'Submitted on website',
            'action': 'Recorded with a send receipt.',
            'tone': 'ok',
            'detail': None,
        }

    if state == 'dry_run_done':
        if stale_inputs:
            return {
                'title': 'Profile changed — dry-run preview outdated',
                'action': (
                    'Your profile changed after this dry run. Open Edit documents to update hand edits.'
                    if has_user_edits
                    else 'Your profile or base CV changed after this dry run. Regenerate to preview updated documents.'
                ),
                'tone': 'warn',
                'detail': None,
            }
        return {
            'title': 'Dry run complete',
            'action': 'Prepared for preview only — nothing was sent.',
            'tone': 'info',
            'detail': None,
        }

    if state == 'failed':
        return {
            'title': 'Automatic attempt failed',
            'action': 'Review the error below or apply manually.',
            'tone': 'error',
            'detail': raw or 'Radius stopped retrying this application.',
        }

    if state in ('queued', 'preparing', 'ready', 'sending'):
        labels = {
            'queued': ('Queued', 'Waiting to prepare tailored documents.'),
            'preparing': ('Preparing documents', 'Generating and verifying tailored CV and cover letter.'),
            'ready': ('Ready to send', 'Queued for the next send slot.'),
            'sending': ('Submitting now', 'Application submission is currently in progress.'),
        }
        title, action = labels[state]
        if code and code in REASON_COPY:
            title, action = REASON_COPY[code]
        return {'title': title, 'action': action, 'tone': 'info', 'detail': raw if raw and code not in REASON_COPY else None}

    if state == 'skipped':
        if raw.startswith('posting_language_unsupported:'):
            lang = raw.split(':', 1)[1].strip().lower()
            name = _LANGUAGE_NAMES.get(lang)
            return {
                'title': f'Posting is in {name}' if name else 'Unsupported posting language',
                'action': 'Auto-apply only prepares German and English applications.',
                'tone': 'muted',
                'detail': None,
            }
        if code and code in REASON_COPY:
            title, action = REASON_COPY[code]
            return {'title': title, 'action': action, 'tone': 'muted', 'detail': None}
        return {
            'title': 'Not auto-applied',
            'action': raw or 'Skipped by auto-apply rules.',
            'tone': 'muted',
            'detail': None,
        }

    if stale_inputs and not send_attempted:
        return {
            'title': 'Profile changed — documents outdated',
            'action': (
                'Your profile changed after these documents were prepared. Open Edit documents to update your hand edits.'
                if has_user_edits
                else 'Your profile or base CV changed after these documents were prepared. Regenerate to prepare updated documents.'
            ),
            'tone': 'warn',
            'detail': raw or None,
        }

    if raw in REASON_COPY:
        title, action = REASON_COPY[raw]
        tone = 'error' if raw == 'bounced' else 'warn'
        return {'title': title, 'action': action, 'tone': tone, 'detail': None}

    if blocker == 'captcha' or code == 'captcha':
        return {
            'title': 'CAPTCHA or verification gate',
            'action': 'Open the employer portal to complete verification and submit manually.',
            'tone': 'warn',
            'detail': raw or None,
        }

    if blocker == 'base_cv' or code == 'missing_base_cv':
        return {
            'title': raw or 'Missing base CV',
            'action': 'Confirm a base CV in this language under Profile, then re-check.',
            'tone': 'warn',
            'detail': None,
        }

    if blocker == 'language' or code == 'unclear_language':
        return {
            'title': 'Could not confirm posting language',
            'action': 'Check the posting language on the job page or re-check.',
            'tone': 'warn',
            'detail': None,
        }

    if blocker == 'draft' or code == 'unverified_draft':
        return {
            'title': 'Unverified document draft',
            'action': 'Run full preparation from the job page to verify a clean draft.',
            'tone': 'warn',
            'detail': raw.removeprefix('Prepared documents need manual review:').strip() or None,
        }

    if blocker in ('documents', 'findings') or code == 'document_quality':
        return {
            'title': 'Document quality check flagged',
            'action': 'Inspect the PDF below, re-render, or open the document editor.',
            'tone': 'error',
            'detail': raw.removeprefix('Prepared documents need manual review:').strip() or None,
        }

    if blocker == 'edits' or code == 'hand_edited':
        return {
            'title': 'Hand-edited documents',
            'action': 'Review your edits and apply manually, or turn on live approval.',
            'tone': 'warn',
            'detail': raw or None,
        }

    if blocker == 'combined_pdf' or code == 'combined_pdf':
        return {
            'title': 'Single combined PDF requested',
            'action': 'Combine CV and cover letter into one PDF and apply manually.',
            'tone': 'warn',
            'detail': raw or None,
        }

    if blocker == 'website' or send_attempted:
        lowered = raw.casefold()
        if any(phrase in lowered for phrase in (
            'seite nicht gefunden', 'no longer open', 'active posting url', 'gültige posting-url',
            'posting-url', 'page not found', 'expired',
        )):
            return {
                'title': 'Posting looks closed on portal',
                'action': 'Verify the link or skip this job to clear it from your queue.',
                'tone': 'warn',
                'detail': raw or None,
            }
        if 'keine bewerbungsmaske' in lowered or 'stopped before finishing' in lowered:
            return {
                'title': 'No online form found on page',
                'action': 'Open the apply link to finish manually, or skip if closed.',
                'tone': 'warn',
                'detail': raw or None,
            }
        return {
            'title': 'Website form needs your input',
            'action': 'Open the employer portal, check if anything was saved, and finish applying.',
            'tone': 'warn',
            'detail': raw or None,
        }

    return {
        'title': 'Needs manual attention',
        'action': 'Review the details below and apply manually or skip.',
        'tone': 'warn',
        'detail': raw or None,
    }
