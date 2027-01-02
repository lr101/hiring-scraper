# Prepare application documents

Open **Prepare application** on a job. Attach a marked
English or German LaTeX CV in the profile. On first use in a language, review
the imported base CV and choose **Confirm and save base CV**. Radius stores the
structured document and projects its career facts for matching. The history
IDs, employers and dates must agree across translations.

Choose an AI provider in Settings (**ChatGPT**, **Claude**, or **Google Antigravity**) and connect its subscription through **Continue with ChatGPT**, **Continue with Claude**, or **Continue with Google Antigravity**. Radius uses the bundled subscription runtimes (`codex`, `claude`, and `agy`) and the connected account's entitlement — no API key is needed. ChatGPT uses a 15-minute device code sign-in; Claude and Google Antigravity open a browser OAuth URL and complete sign-in when you paste the authorization code (or callback URL) back into Settings.

**Prepare documents** creates a CV and then a cover letter. **Full** mode also
reviews the pair. **Fast** skips model review. The worker keeps completed
stages across retries. Open the page again to check progress and review any
documents already published.

### Cover letter structure

The letter answers the question employers often ask: what draws you to this job and
this company? Before writing, Radius reads the employer's homepage, its products or
solutions page and its about page (`hiring_scraper/app/company_research.py`) when the
company has a website on file. When the letter instructions in the profile ask for a
personal introduction, the first sentence gives it. The opening then tells the evidence closest to the main
work of the job and ends with what the applicant wants to do there. Paid work wins when two examples
are equally close, but a study project may lead when it is clearly closer. A story is used only when
the incident itself shows work or judgment the employer needs. This outranks story suggestions in the
profile's letter instructions. After the opening, each experience paragraph
starts from one concrete aspect of the employer's products, customers or role and uses
one directly relevant experience or project to explain why it matters to the applicant.
Radius picks one or two such experiences and leaves loosely related ones to the CV.
Company facts come only from the posting and this research. Without a website, letters
start from the role's concrete work instead. Add the company website to get
product-specific letters.

Each reason also says what it means for the employer: their customers, the problem
behind the hire or a goal the posting names, not only what the applicant enjoys.
The paragraphs follow one line of thought. Each example picks up the previous
paragraph's idea, says why the reason matters through one story, and at most one
example ends with a forward-looking sentence. The closing paragraph on languages,
work permit and relocation starts from what matters for the role and names the
work location once. German letters use German terms instead of English business
jargon. Company names that the posting or CV sets in capitals ("HONEYWELL",
"DIGITAL CONNECT") appear in normal capitalization in the letter and email.
Short capitalized names such as "BASF" are kept because they are usually acronyms.

Letters avoid the signs recruiters read as generated text: value statements about the
applicant without proof, general truths that fit any letter, restating the advert's
duties back to the employer, stock bridges such as German "genau" or a repeated "reizt
mich", every paragraph in the same shape, and tool or deliverable details the posting
does not ask for. The letter does not repeat the email's "ich bin <Vorname>" opening.

**Why this job?** is an optional note of up to 600 characters on the preparation page,
saved per profile and job when the field loses focus or before preparing. The letter and
email treat it as the applicant's own strongest reason for that job and build the opening
on it; the CV never sees it. Changing the note marks earlier documents for that job as
stale. Without it, letters can only draw reasons from the posting, company research and
the profile, which tends to produce generic motivation.

**Suggest reasons from my profile** asks the AI provider for up to three reasons that link
a specific profile or CV fact to something specific in the posting or company research.
Each suggestion must cite at least one profile or CV fact; a reason that only praises the
employer is dropped. Suggestions are never saved or used on their own: choosing one copies
it into the field for editing, and it is saved like a note you typed.

### Job directions

**Profile → Job goals → Other directions** holds up to five fields the applicant wants to move into
without matching experience. Each has its own job titles, titles to leave out, a reason in the
applicant's words and letter instructions.

- **Assignment:** a job belongs to the first direction whose titles occur in the job title. **Letter
  direction** on the preparation page overrides this for one job, including back to the standard letter.
- **Letter and CV:** `prompts/direction.txt` is added to the letter, review and revision prompts, and
  `prompts/direction_cv.txt` is added to the CV prompt. The letter states the change of field, one
  relevant reason from the profile text, and transferable work without claiming knowledge of the field.
  The CV foregrounds transferable daily work in the profile, bullet order and skills while keeping the
  usual headline and email prompts.
- **Search and score:** up to 10 direction titles are searched on Arbeitsagentur in addition to the 20 profile
  roles. Matching jobs are analysed earlier and score between 45 and 100. The score breakdown shows the
  score from the CV alone, which auto-apply compares with its minimum.

### Letter topics

**Profile → CVs & writing → Letter topics** holds up to five kinds of knowledge that only some employers ask
for, each with words to look for, true facts and optional instructions. A topic is active when a word occurs in
the job title or in the duties and requirements from the job analysis. Without an analysis the description is searched.
`prompts/topic.txt` then asks the writer to confirm that the job really wants this knowledge and to show it in
the first or second paragraph. The facts reach only the letter. A topic may mention AI use in
the applicant's own job search, which letters otherwise leave out.

The profile's **Salutation / Anrede** is the applicant's own form of address. With "Frau"
or "Herr", German letters refer to the applicant's role in the matching form. The subject
line keeps the posting title unless the generated subject only adds a person suffix such
as "-in" ("IT-Projektmanagerin"). Radius never derives this form from the name.

### Posting keywords

Radius compares the posting's requirements and duties with skills, tools and phrases
in the base CV and profile. If matcher analysis is unavailable it uses the job
description. It gives the writer up to 20 matching terms with source references,
prioritizing required skills. The writer checks those sources and uses relevant
wording in the achievement or project that demonstrates it, and may also update the
skills section (reordering items, mirroring verified posting terms, or adding up to
four grounded skills from CV or profile evidence while keeping proficiency qualifiers
and citations intact). A skill on its own does not establish where it was used or how
proficient the applicant is.

Fast and Full check the visible draft for these terms. Full also asks the reviewer
to restore missing wording where the existing citations support it, then checks
the result again. Keyword notes in the review panel are advisory. A different
inflection or a synonym can be appropriate, especially in German. An unsupported
qualification should stay out of the application. The preparation result records
the terms present, newly introduced and missing under `telemetry.cv_keywords`.
These lists describe literal text coverage and do not predict a hiring decision.

Use the inline review panel in the editor to step through AI changes in document
order, inspect word diffs against the original wording, check versioned source
citations and act on findings (accept, edit, restore original wording, or apply a
suggested replacement). Accepted state saves with the document and clears when a
unit is edited. **Download PDF** requests a render, also with unreviewed changes. Style checks, such as repeated openings or phrases,
surface as suggestions in both modes and give Full review targets for small
wording edits. Edits save automatically. If another tab or the worker saved a
newer version, the editor keeps your text and offers to reload or overwrite.
**Improve with AI** opens a prompt next to the unit you clicked and shows the
suggested replacement there to accept or dismiss. Tailoring and revisions keep the
base headline and profile format (separator, number of parts, sentence count,
paragraphs and similar length) and change only the wording. Automatic CV tailoring
and review leave the education / university section unchanged from the base CV
while keeping its facts available as evidence for the profile, skills and cover letter. Once a tailored CV
exists, the page shows only that CV; the base CV editor appears while none exists.
Use **Version
history** to restore an earlier version and **Download PDF** to render the
currently saved version (review metadata is excluded from the PDF). CVs use the
shared print layout with an optional saved portrait. When Radius flags changed
inputs after profile or base CV edits, regenerate an individual job on its preparation
page or use **Regenerate all** on Journey (`POST /api/v1/profiles/{profile_id}/application-documents/regenerate-stale`)
to re-queue all outdated AI-generated documents for active pre-submission roles (hand-edited drafts are preserved). Radius leaves submission to you.

## Fill the application form with Codex

Below the documents, **Fill application with Codex** opens the job's application
page in a browser that runs on the Radius server and shows it live on the page.
Codex dismisses cookie banners with the most restrictive option, opens the form
and fills every answer it can support from your profile, application details and
cover letter. It attaches the tailored CV and cover letter PDFs. Each action
appears in the progress line and the Activity log.

When Codex finishes, the panel shows **Ready for your review** and lists what
needs you. This includes questions without saved facts, consent and talent-pool
boxes, logins, email codes and CAPTCHAs. Click into the live view to edit the
form. Typing, scrolling and pasting work there too. **Take over** stops Codex at
any time. **Let Codex continue** resumes from the current page, for example after
you sign in, with an optional note. You press the employer's submit button
yourself. Radius refuses final-submit clicks during assisted filling.

If the employer does not provide a working web application form and accepts
applications by email, Codex prepares an application email draft (recipient,
subject, cover message and verified PDFs) right below the live view so you can
review and send it through Radius's configured SMTP mailbox (`RADIUS_APPLY_SMTP_*`
and `RADIUS_APPLY_FROM`). The draft always uses Radius's short email from the
cover letter step, never text Codex writes itself, and your own edits are sent as
written. Radius drops salary and start-date sentences from that email unless the
posting asks for them (`drop_unrequested_terms` in `hiring_scraper/app/auto_apply.py`).
You can also open **Apply by email instead** directly,
or tick **Allow AI to send application by email if no form is possible** before
starting or resuming a session to let the assistant send the fallback email once
automatically. Every email send enforces the 15-day company limit, writes durable
send receipts before SMTP `DATA`, saves a Sent copy when IMAP is configured, and
moves the job in Journey to `waiting_for_reply`.

Sessions run in the API process, at most two at a time. A session closes after
20 minutes without a viewer. The browser reaches only public hosts. Each session
starts without saved cookies, so an employer login lasts only for that session.
Interactive Apply Prep shares the `agent-browser` CDP automation backend, safety
guards, and configuration (`RADIUS_APPLY_BROWSER_BACKEND`, `RADIUS_AGENT_BROWSER_BIN`,
`AGENT_BROWSER_EXECUTABLE_PATH`) documented in [Auto-apply](auto-apply.md#browser-automation-backend-agent-browser-over-cdp).

## Faster browser applications, pre-drafted fields, and Chrome companion

For postings imported from Agentur für Arbeit, Radius prefers a direct employer
application URL whenever one is present in the API metadata (`externeURL`,
`externeUrl`, or `bewerbung`) or on an active sibling posting in the same vacancy
group. Radius never bypasses bot protection or CAPTCHAs on `arbeitsagentur.de`.

When a resolved direct employer URL is publicly readable, document preparation
also performs a non-blocking, fail-open form inspection after CV and cover letter
publication to detect custom non-contact fields (such as *"Deine Nachricht / Erzähl
uns bitte etwas von dir"*, salary, notice period, or referral selects) and pre-draft
grounded answers in the form's *Du/Sie* or English tone. Missing applicant facts
and legal consent boxes are always flagged as `needs_user`. You can also scan a
public form on demand (**Scan employer form**) or paste any extra question into
**Answer an extra form question** inside the browser handoff panel.

On desktop Chrome, you can download the thin **Chrome companion** from **Settings
→ AI & Models → Chrome companion** (`/api/v1/companion/download`)
or package it locally with `python scripts/build_extension.py`. The extension runs
directly in your normal browser tab (with your own logins and cookies), fills
standard profile fields and pre-drafted answers in one click, attaches verified
CV and cover letter PDFs, sends any remaining custom questions to Radius for
grounded AI answers, saves employer URLs back to Radius when you navigate from
Agentur für Arbeit, and lets you mark the role applied without leaving the tab.
It never checks consent boxes or clicks Submit.

## Data and deployment

- Radius sends the selected base CV, relevant profile preferences and job
  context to the connected AI runtime (ChatGPT/Codex, Claude, or Google Antigravity). Voice notes and language-matched
  style examples guide wording. Profile photos are used by the local renderer.
- `RADIUS_CODEX_BIN`, `RADIUS_CLAUDE_BIN`, and `RADIUS_ANTIGRAVITY_BIN` can point a local API or worker to the pinned runtimes
  from `runtime/codex`, `runtime/claude`, and `runtime/antigravity`. `RADIUS_AI_PROVIDER` selects the default provider (`codex`, `claude`, or `antigravity`). `RADIUS_CODEX_STATE_DIR` selects the private persistent
  state directory shared across providers. Compose mounts the state volume at `/var/lib/radius/codex`.
  Use a private Radius deployment with its existing access controls. An
  authenticated connection can invoke the server's connected subscription.
- The structured documents and verified PDFs are stored in PostgreSQL. Radius
  keeps up to 20 versions per job, profile and document kind. A pending download
  displays render progress and can be retried after a failure. Removing the
  base CV also removes these documents, their render cache and queued work.
- The worker needs Chromium and the built `frontend/dist/print.html` entry
  for PDF rendering. See the architecture guide for queue and worker details.

## Recover a v1 working draft

Before starting v2, stop the v1 API and preparation worker so all saved files
stay stable. With the v2 image configured, export each profile that has legacy
edits. Replace `1` with its Radius profile ID and run this in a private directory:

```sh
umask 077
docker compose run --rm --no-deps -T --user 10001:10001 --entrypoint python app \
  -m hiring_scraper.app.legacy_application_drafts 1 > radius-v1-drafts-1.zip
```

The ZIP includes saved working drafts and revision records from the private
Codex volume. Use the job ID in each filename to locate the draft. Copy any
edits you want to keep into the corresponding v2 editor after preparation.
Keep the archive private. Removing a profile or its base CV also removes its
legacy records from the Radius volume.

## PDF export

The preparation worker uses sandboxed Chromium with the Compose seccomp and
AppArmor settings documented in the README. PDF export requires an extractable
text layer, the applicant's name and contact lines, and readable glyphs.
Pagination, reading order and overflow checks are advisory. The renderer prints
one document at a time, with a 192 KiB structured input limit and a 12-page
hard cap. The recommended limits remain two pages for a CV and one for a letter.

Cover letters print the sender block, place and date, but no addressee block
(company and city); older drafts that still store one render without it.
Downloads, email attachments and form uploads are named
`<Label>_<Company>_<FirstName>.pdf`, for example `Anschreiben_Kestrel_Werke_Eli.pdf`.
The label is `Lebenslauf` or `Anschreiben` for German documents and `CV` or
`Cover_Letter` for English ones. The company drops legal forms such as GmbH, and
the first name comes from the profile's application details
(`hiring_scraper/app/document_filenames.py`). Already sent applications keep the
filenames recorded when they were sent.

## Rollback

Back up the database and Codex volume before upgrading. Restore a matching database backup and image together if rollback is necessary. A downgrade to revision 0043 traverses later auto-apply migrations and can drop submission receipts. Keep live sending disabled until you reconcile any attempts since the backup.
