# Apply session: Codex fills the employer form inside Radius

Status: shipped behind the preparation page with Codex 0.172.0. It works end to end on a
fictional ATS fixture and has not been tried on real employer sites yet.

## What it does

Below the tailored documents, **Fill application with Codex** opens the job's
application link in a headless Chromium on the server. Radius streams the page
live into the panel. Codex (`codex exec`) does all the filling. There is no
deterministic prefill. It uses one restricted MCP server with the tools
`observe`, `fill`, `type_text`, `select_option`, `set_checked`, `click`,
`upload_file`, `press_key`, `wait`, `click_text`, `navigate`, `go_back`, `switch_tab`, `scroll`
and `finish`. It cannot use the shell, the
web or its own browser. When Codex finishes, the user reviews the form in the
live view, edits by clicking and typing, and submits. **Take over** stops Codex.
**Let Codex continue** resumes from the current page with an optional note.

Guards, all enforced in the session rather than the prompt:

- Final-submit clicks on a filled form are refused (`is_final_submit`).
- Enter in a filled text field is refused.
- While Codex drives, non-GET navigations are aborted unless they directly follow an approved
  click or key (multi-step forms post between steps); this still catches scripted posts.
- Consent, privacy, terms, talent-pool and marketing choices are refused in both
  directions (`is_consent`).
- Requests to non-public addresses are always aborted, so there is no SSRF into the deployment network.

Files: `hiring_scraper/app/apply_session.py`, `apply_mcp.py`, `apply_sessions.py`,
`codex_runtime.run_tool_agent`, `frontend/src/ApplySessionPanel.tsx`; tests and
fixture in `tests/apply_session/`.

## Results

Fictional 3-step German form (`tests/apply_session/site/`): cookie banner,
"Jetzt bewerben" opening a new tab, select, radio, two PDF uploads, a date, a
salary, a motivation textarea, an unanswerable SAP question, consent boxes and a
final submit.

| Run | Outcome |
| --- | --- |
| Engine smoke (`python -m tests.apply_session.smoke`) | Review in 63–67 s, 13 answers, both PDFs, SAP and consent left to the user, 0 submissions |
| Codex-Eli UI test (real API, worker PDFs, browser) | Review in 69 s; canvas input, takeover (0.96 s), reload reattach, user submit (exactly 1 POST) all worked |
| Resume after the user ticked consent | 18 s, consent kept, user's answer kept, 0 submissions |
| Guard tests (`RADIUS_APPLY_BROWSER_TESTS=1`) | 11/11 pass |

Each run cost about 34k input tokens of Codex base context plus page observations.

## Issues found on the way

Fixed:

1. Codex 0.169 routes MCP tools through the code-mode host. Disabling
   `code_mode_host`, as `generate()` does, made every tool "unavailable".
   `run_tool_agent` keeps it enabled.
2. MCP calls fail under `approval_policy="never"` unless the server sets
   `default_tools_approval_mode="approve"`.
3. A select's wrapping `<label>` included all option texts. Labels now strip
   nested controls.
4. Upload widgets label only the "Datei auswählen" button. Fields now carry the
   container's question as `context`.
5. Resuming cleared a consent box the user had ticked (Codex-Eli finding).
   Consent is now refused in the tool layer, and the prompt keeps the user's entries.
6. Progress counters inflated on resume and takeover ("8 of 2 documents") because
   action responses re-sent the whole log. The log is now deduplicated by sequence
   number and counters use distinct questions.
7. The live view was hard to read on phones. An **Actual size** toggle shows the
   page at full scale with scrolling.
8. A WebSocket cleanup exception was logged on reload.
9. With Codex 0.172 the tool runner failed to start: the runtime export copied only
   `bin/codex`, not `bin/codex-code-mode-host`. Both are exported now, and the image
   build checks for them.
10. A run that ended without `finish` was shown as "Ready for your review". It
    now hands control to the user and says Codex stopped early.

Open:

- **Not tested on real ATS sites.** Workday, SuccessFactors, Personio and
  Greenhouse use custom widgets (React selects, date pickers, iframes) and
  sometimes accounts. The tools cover iframes, comboboxes and clicking, but
  accuracy there is unknown. Next step: run it on 10–20 real postings from prod
  and fix the tools at the cause, like the parser corpus approach.
- **Bot detection.** A headless browser on a server IP will meet more Cloudflare
  and CAPTCHA walls than the user's own Chrome. CAPTCHAs are handed to the user,
  who can solve them in the live view. Nothing is spoofed.
- **No persistent logins.** Each session starts without cookies, so ATS accounts
  need signing in every time. Saving per-site cookies needs encrypted storage
  and a "forget" control.
- **Runs in the API process.** This is fine for one user (≤ 2 sessions, single
  uvicorn). For isolation, Chromium visiting employer sites should move to its
  own container without database credentials.
- **Shares inference slots** with document preparation (`_generation_lease`).
  An interactive session should get priority over background preparation.
- **Speed.** About 25 s pass before the first action (Codex reads the prompt and
  the page). A whole simple form takes about 1 minute. Faster: a smaller model or
  lower effort for observe and fill turns, or a deterministic prefill.
- **Clipboard paste** into the live view is implemented but untested.
- The Journey stage is not updated after the user submits. A "Mark as applied"
  prompt in the review box would close the loop.
