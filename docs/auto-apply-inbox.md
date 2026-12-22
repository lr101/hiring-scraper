# Application inbox

Enable **Read employer replies** in **Settings → Auto-apply** to poll a dedicated mailbox. Polling is off by default. Saving sent copies uses a separate IMAP connection and can run with polling off.

## Read-only IMAP

* TLS only: IMAPS (993) or STARTTLS on 143. Plain socket timeouts (30 s) bound every command.
* The inbox folder is opened with `EXAMINE`. Messages are read with `BODY.PEEK[]` (headers only above
  5 MiB). Inbox polling never issues `STORE`, `EXPUNGE`, `MOVE`, `COPY` or `APPEND`, and never sets
  `\Seen`. (Separately, after sending a live application email over SMTP, Radius can `APPEND` a
  `\Seen` copy to your Sent folder so it appears in providers like GMX; see [auto-apply.md](auto-apply.md).)
* Credentials come from the environment only. User and password default to the SMTP ones. Errors
  are kept as fixed categories (`connect_failed`, `tls_failed`, `auth_failed`, `folder_missing`,
  `protocol_error`, `timeout`, `db`, `other`), never as server text.

## What gets stored

For interview and rejection checks, the model receives the application context, subject and first 4,000 characters of the message body.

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
3. **Domain:** the sender's registrable domain (or `Reply-To` domain when sent through a shared ATS
   domain) matches the job URL, company domain/website, or application address of exactly one
   canonical application at stage `waiting_for_reply`, `automated_application` or `interview`.
   Free-mail, job-board and ATS domains never match on their own.

## The automatic-effect rule

A stage change (or a bounce) happens automatically only if **all** of these hold:

* the message is a thread reply or unambiguous unique domain match (rejection or interview), or a
  DSN (bounce), as above;
* it has exactly one well-formed Message-ID;
* it carries no auto-reply or bulk marker in any occurrence: `Auto-Submitted` other than `no`
  (DSNs are exempt from this one), `Precedence: bulk/list/junk/auto_reply`, any `List-*`
  header, `X-Autoreply`/`X-Autorespond`, or an out-of-office subject;
* the rules give exactly one clear decision, and for a rejection or interview the model confirms
  the same kind as a current decision for that application (`matches_application`) with confidence
  ≥ 0.8;
* the permanent effects log (`auto_apply_inbox_effects`) has no entry for
  `(account_id, Message-ID)`. The entry is written in the same transaction as the effect, and
  Undo keeps it, so a message changes a status automatically at most once.

Automatic interview transitions start from `waiting_for_reply` or `automated_application`. Automatic
rejection transitions start from `waiting_for_reply`, `automated_application` or `interview`.
Everything else with a target is stored as a suggestion. That includes automated/bulk messages,
messages without a Message-ID, a model that is unavailable or unsure, and anything malformed.

## Effects and Undo

* **Rejection / interview:** the canonical Journey row moves to `rejected` / `interview`. An
  interview also records one interview momentum event. Matched emails appear on the job page (with
  Confirm, Dismiss and Undo controls) and as a mail icon with count next to the stage picker in
  Journey.
* **Bounce:** the ledger row goes from `sent` or `uncertain` to `needs_manual` (`bounced`) and an
  `automated_application` Journey row moves back to `new` (**To review**) for manual intervention. A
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
| `RADIUS_APPLY_ADDRESS_ALIASES` | Your other addresses (mail from them is excluded from matching). |
