# Auto-apply inbox: review round 4 (sol re-check of round-2 fixes) and the fix plan

The re-check of edae4a4b found no P0. Items 1, 3, 7, 9 and 11 are fixed; the rest are partial.
The main weakness is the rule-only classifier: realistic receipts produced 0.9-confidence
rejections and interviews ("Im Fall einer Absage benachrichtigen wir Sie", "how to schedule an
interview", "No nos gustaría invitarte…"), and common real rejections and interview invitations
were missed. Patching phrase lists one by one will keep failing, so the design changes.

## A. Two independent signals before any automatic stage change

1. **A model check, then rules as a cross-check.** Mail volume is tiny (a few per day), so the LLM-capacity bottleneck of job
   analysis does not apply. For every mail with a strong match (round-2 item 5) that is not
   excluded (auto-reply, bulk, own From), call the selected ChatGPT model through
   `codex_runtime.generate(prompt, schema)` (as `remote_matching._generate` does). It is called with:
   - the authored, quote-stripped text only (max 4000 characters);
   - the subject;
   - the job title and company of the matched application;
   - any calendar summary.

   The schema is:
   `{kind: acknowledgement|rejection|interview|offer|request|other, addressed_to_applicant: bool,
   decision_is_current: bool, evidence_quote: string (verbatim from the text, ≤ 300 chars),
   confidence: 0..1}`. The prompt states plainly:
   - conditional, hypothetical, negated, generic or process-explaining wording is not a decision;
   - quoted earlier messages are excluded;
   - the evidence quote must be copied verbatim.
2. **An automatic effect (rejection or interview stage change) needs all of these:**
   - a strong match;
   - the model says the same kind, `addressed_to_applicant` and `decision_is_current`, with confidence ≥ 0.8;
   - `evidence_quote` is found verbatim (whitespace-normalised) in the authored text;
   - the rule classifier does **not** contradict it. A contradiction means the rules found a different
     decision kind (rejection versus interview versus offer); rules saying acknowledgement or other is not a contradiction.

   Everything else goes to review, with the model's kind and quote shown as the suggestion.
3. **When the model is unavailable** (not connected, quota, error, timeout), nothing is applied
   automatically. The mail is stored with the rule suggestion and marked `pending_model`. The worker retries
   the model up to 3 times over 24 h, then leaves the mail in review. Never block polling on the model.
4. **Store** `model_kind`, `model_confidence` and `evidence_quote` (≤ 300 chars) on the email row. Do not
   store the prompt or the full text.
5. **Rules stay**, as the cross-check and the review suggestion. Fix the guard scope:
   - Normalise wrapped prose: join lines, normalise apostrophes and quotes.
   - Treat these as conditional or process wording:
     - "Im Fall einer Absage", "im Falle", "falls", "sollten wir";
     - "how to schedule", "next steps may include", "if your profile", "should your profile";
     - "selected candidates".
   - Negation applies within the same clause: "won't", "will not", "no nos gustaría", "nicht".
   - Add sol's missed variants:
     - "Leider können wir Ihre Bewerbung nicht weiter berücksichtigen";
     - softer English and Spanish rejections;
     - "We'd like to invite you to a Teams video call";
     - Spanish Teams availability requests.

     Each one is a test case.

## B. Content extraction

1. Remove HTML quote containers before text extraction: `blockquote`, `div.gmail_quote`,
   `div[type=cite]`, `#divRplyFwdMsg` and everything after it, `div.OutlookMessageHeader`, and
   `<hr>` followed by a From/Von header block.
2. Apply the attachment exclusion at the root too: if the root part is an attachment, there is no text.
3. Choose the snippet and classification text from the top-level body: prefer `text/plain`, but
   when the first body part is HTML and no plain part exists at the same level, use the HTML.
4. Calendar: a `.ics` counts as interview evidence only if it is `METHOD:REQUEST`, the applicant's
   address (the application From address or a configured alias) is an ATTENDEE, and the
   SUMMARY/DESCRIPTION mentions an interview or conversation word, or the job title or company.
5. Strip NUL and other control characters (except `\n` and `\t`) from every persisted string.

## C. Matching and senders

1. **Registrable domains use the public suffix list, including private suffixes.** Add a small pinned dependency
   (`tldextract` with its bundled snapshot and network fetching disabled, or `publicsuffix2`). Pin it in
   `pyproject.toml` / `uv.lock`, and use it for both inbox matching and the browser site checks. Without a
   network fetch at runtime, `acme.github.io` ≠ `other.github.io`.
2. **No-effect headers count by presence.**
   - `List-Id` / `List-Unsubscribe` count if present, even when empty.
   - `X-Autoreply` / `X-Autorespond` count if present, unless the value is exactly `no` / `false`.
   - `Auto-Submitted` counts unless its value is `no`.
3. **Own-address aliases.** Add `RADIUS_APPLY_ADDRESS_ALIASES` (comma-separated, env only), used for own-From
   detection and calendar attendees.

## D. DSN exactness

1. Parse each per-recipient block on its own.
   - `Action` must be exactly `failed`.
   - `Status` must match `^5\.\d{1,3}\.\d{1,3}$` after trimming.
   - `Final-Recipient` must be `rfc822;` followed by one address.
2. The tuple `(original Message-ID, Final-Recipient)` must match one ledger row's `(message_id, target)`.
   Message-ID comparison is exact, keeping case and allowing only the angle brackets to be stripped; the address comparison ignores case.
3. Revalidate the tuple under the ledger lock when applying a bounce, including manual assignment.
4. The DSN fingerprint includes the canonical DSN fields, so distinct reports never collapse.

## E. Undo and effects

1. Re-applying is idempotent: if the effect already exists, keep the original effect record (never
   overwrite it with `None`).
2. The effect record notes whether the Journey row was created by this effect. Undo then deletes that row
   (under the lock, and only if it is unchanged since) instead of restoring a synthetic `new`.
3. Sheet-only targets: the API and UI prompt say "Record as suggestion for the sheet row". It never
   promises a stage move. Derive the prompt from the server's eligible effect (return `effect_preview` in the list API).
4. Weak acknowledgements never write a ledger Message-ID without confirmation.

## F. Lock order (applies E1 of round 3 to the inbox)

Every inbox transaction that may touch ledger or Journey rows takes the `auto_apply_authorise`
advisory lock first, then locks the email row, the ledger rows and the Journey rows, in that order. This covers
poll persistence with fingerprint updates, review and assign actions, undo, and the form-confirmation
Message-ID write. Re-read rows after locking. Each message's effects run in their own short transaction.

## G. Cursor, bounds and persistence

1. **Missing UIDVALIDITY fails the poll** (category `protocol_error`) without touching the cursor.
   The cursor write is conditional on the previous `(folder, uidvalidity, last_uid)`, so an overlapping poll cannot
   move it backwards.
2. **Unknown or missing `RFC822.SIZE` → quarantine as `size_unknown`** (headers only). Fetch the body
   with a partial fetch capped at 5 MB (`BODY.PEEK[]<0.5242880>`). If the literal is truncated, quarantine it.
3. **The deadline covers the whole poll.** It is checked before each IMAP command, after parsing and before
   persisting. The IMAP socket timeout is set to the remaining budget (minimum 5 s).
4. **Message persistence runs in a savepoint.** Any database error quarantines that message (kind
   `unparseable`, empty snippet). The cursor advances only past a committed row, a quarantine or a verified
   duplicate. Log inbox persistence failures without SQL parameters: catch the exception, log its type
   only, and do not let the generic database exception logger dump the parameters for this path.
5. Quarantine rows carry a fingerprint over (folder, uidvalidity, uid), so they are deduplicated too.
   The delivery key must handle a `NULL` uidvalidity, which can no longer happen per G1.

## H. Frontend inbox

1. After a mutation, clamp the offset to the last page and re-fetch.
2. Use one abortable list request per (tab, offset); stale responses are ignored.
3. The confirmation prompt text comes from the server's `effect_preview` (E3).

## Migration

All schema changes go into the single squashed `0054_auto_apply` migration that round 3
creates (nothing is deployed). If round 3 has not yet squashed it when this starts, finish the squash first.
