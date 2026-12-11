# Application inbox

The inbox reads replies to your applications from a dedicated mailbox. It moves a Journey stage,
or marks an auto-apply email as bounced, only when the evidence is unambiguous. Everything else
becomes a suggestion that you confirm with one click. Code: `auto_apply_inbox.py` (IMAP client,
parser, rules) and `app/auto_apply_inbox.py` (cursor, matching, effects, API helpers).

It is **off by default**. Set the `RADIUS_APPLY_IMAP_*` variables, then switch on *Read employer
replies* under *Auto-apply → Configuration* (`/auto-apply#settings`). Until then Radius never connects to the mailbox and never
sends mail text to the model.

## Read-only IMAP

* TLS only: IMAPS (993) or STARTTLS on 143. Plain socket timeouts (30 s) bound every command.
* The inbox folder is opened with `EXAMINE`. Messages are read with `BODY.PEEK[]` (headers only above
  5 MiB). Inbox polling never issues `STORE`, `EXPUNGE`, `MOVE`, `COPY` or `APPEND`, and never sets
  `\Seen`. (Separately, after sending a live application email over SMTP, Radius can `APPEND` a
  `\Seen` copy to your Sent folder so it appears in providers like GMX; see [auto-apply.md](auto-apply.md).)
* Credentials come from the environment only. User and password default to the SMTP ones. Errors
  are kept as fixed categories (`connect_failed`, `tls_failed`, `auth_failed`, `folder_missing`,
  `protocol_error`, `timeout`, `db`, `other`), never as server text.
* The account id is the first 32 hex characters of `sha256(lower(host):port:lower(user))`. The
  user name is never stored.

## Cursor

One row per `(account_id, folder)` in `auto_apply_inbox_state` holds `uidvalidity` and `last_uid`.

* Each poll (every 5 minutes) runs `UID SEARCH <last_uid+1>:*` and handles up to 50 messages.
* Each message is stored and committed together with the cursor advance, before the next fetch.
* On the first run, or when `UIDVALIDITY` changes, the poll runs `SEARCH SINCE <30 days ago>`
  instead. Messages already stored for the account (same Message-ID) are skipped.
* A transient IMAP or database error stops the poll before that UID; the next poll retries it.

Stored identity is unique on `(account_id, folder, uidvalidity, uid)`.

## What gets stored

`application_emails` keeps sender, subject, date and a snippet. The snippet is at most 600
characters of the authored text, with quoted history, attachments and returned messages left
out. It also keeps the rule kind (`rejection`, `interview`, `acknowledgement`, `bounce`,
`other`), the matched job or ledger row, and a state:

| State | Meaning |
|---|---|
| `info` | Nothing to do (no target, or not a decision). |
| `suggested` | A possible rejection, interview or bounce for a known application. |
| `applied` | The effect was applied (`applied_by`: `auto` or `user`). |
| `undone` | You undid an applied effect. |
| `dismissed` | You dismissed a suggestion. |

Snippets are cleared after 180 days (`CLEANUP_EMAIL_SNIPPET_DAYS`); the metadata stays. Messages
whose Message-ID is a reminder digest Radius sent (`auto_apply_notifications`) are skipped. Mail
from your own addresses is stored but never matched to an application.

## Matching

1. **Thread:** `In-Reply-To`/`References` contain the Message-ID of exactly one live email Radius
   sent.
2. **DSN:** a standard delivery report (`multipart/report; report-type=delivery-status`) whose
   returned original Message-ID exactly equals one Radius sent.
3. **Domain:** the sender's registrable domain matches the job URL or application address of
   exactly one application at stage `waiting_for_reply`, `automated_application` or `interview`.
   Free-mail, job-board and ATS domains never match. Domain matches are **suggestions only**.

## The automatic-effect rule

A stage change (or a bounce) happens automatically only if **all** of these hold:

* the message is a thread reply (rejection or interview) or a DSN (bounce), as above;
* it has exactly one well-formed Message-ID;
* it carries no auto-reply or bulk marker in any occurrence: `Auto-Submitted` other than `no`
  (DSNs are exempt from this one), `Precedence: bulk/list/junk/auto_reply`, any `List-*`
  header, `X-Autoreply`/`X-Autorespond`, or an out-of-office subject;
* the rules give exactly one clear decision, and for a rejection or interview the model confirms
  the same kind as a current decision with confidence ≥ 0.8;
* the permanent effects log (`auto_apply_inbox_effects`) has no entry for
  `(account_id, Message-ID)`. The entry is written in the same transaction as the effect, and
  Undo keeps it, so a message changes a status automatically at most once.

Automatic Journey changes start only from `waiting_for_reply` or `automated_application`.
Everything else with a target is stored as a suggestion. That includes domain matches, form
applications, messages without a Message-ID, a model that is unavailable or unsure, and anything
malformed.

## Classification

Rules decide the kind on ASCII-folded German, English and Spanish text. Conditional, hypothetical
or process wording ("if you are selected", "sollte Ihr Profil passen") and negated invitations
are never clear decisions. A message with both a rejection and an interview signal is `other`.
The model (`codex_runtime.generate`, 90 s timeout) is asked only to confirm a rule-based
rejection or interview. Its answer is never stored.

DSNs are parsed with the standard library: a bounce needs every recipient block to show
`Action: failed` with a `5.x.x` status. Delays, unknown formats and plain-text bounce notices are
not automatic bounces.

## Effects and Undo

* **Rejection / interview:** the canonical Journey row moves to `rejected` / `interview`. An
  interview also records one interview momentum event and shows on Today's focus for 30 days.
* **Bounce:** the ledger row goes from `sent` or `uncertain` to `needs_manual` (`bounced`). A
  bounced row no longer blocks its company.
* **Confirm** a suggestion: the same effect, allowed from a few more stages (a rejection also
  from `open` or `interview`; an interview also from `new` or `open`).
* **Undo** restores the previous stage only if nothing changed it since (otherwise 409). It also
  deletes the momentum event the effect created.

All writes take the authorise advisory lock that Journey writes and auto-apply sends use.

## Configuration

| Variable | Purpose |
|---|---|
| `RADIUS_APPLY_IMAP_HOST` | IMAP server (required to enable the inbox). |
| `RADIUS_APPLY_IMAP_PORT` | 993 (IMAPS) or 143 (STARTTLS). |
| `RADIUS_APPLY_IMAP_USER`, `_PASSWORD` or `_PASSWORD_FILE` | Default to the SMTP values. |
| `RADIUS_APPLY_IMAP_FOLDER` | Default `INBOX`. |
| `RADIUS_APPLY_ADDRESS_ALIASES` | Your other addresses (mail from them is ignored). |

## API

| Endpoint | Purpose |
|---|---|
| `GET /api/v1/auto-apply/inbox?view=suggestions\|all` | Suggestions and applied effects, or everything. |
| `POST /api/v1/auto-apply/inbox/{id}` with `{"action": "confirm"\|"dismiss"\|"undo"}` | Act on one email. |

Responses send `Cache-Control: no-store`. Inbox status (enabled, folder, last poll, last error
category, counts) is part of `GET /api/v1/auto-apply`.
