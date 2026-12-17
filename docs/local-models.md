# Models for job matching

Radius ranks jobs either with a connected subscription (**GPT-6 Luna** via ChatGPT, default; **Claude**; or **Google Antigravity**) or
with two small local models; you switch by hand (see [Choosing the matching model](#choosing-the-matching-model)).
The local models run on CPU in their own containers, served by
[llama.cpp](https://github.com/ggml-org/llama.cpp), and start only with the
`local-models` Compose profile. Local matching uses no subscription quota. Other features, including application preparation, can still send data to your connected AI provider.

| Container | Model | Size | Job |
|---|---|---|---|
| `llm` | [Qwen3.5-4B](https://huggingface.co/unsloth/Qwen3.5-4B-GGUF), Q4_K_M | 2.7 GB | Reads a posting and lists its duties and requirements |
| `llm-reranker` | [Qwen3-Reranker-0.6B](https://huggingface.co/ggml-org/Qwen3-Reranker-0.6B-Q8_0-GGUF), Q8_0 | 0.6 GB | Checks whether a CV line shows a duty or requirement |
| `semantic-search-worker` (existing) | multilingual-e5-small (ONNX) | 0.2 GB | Picks the few CV lines worth checking |

All three are multilingual (German and English) and Apache-2.0 licensed. The weights
download once from a pinned Hugging Face revision into the `llm_models` volume, and
the server image is pinned by digest (`compose.yaml`).

## How matching works

1. **Job analysis** (once per posting, in `job-analysis-worker`). The posting is split
   into numbered lines. The LLM writes a fixed line format, enforced by a grammar,
   that names the occupational field and industry, then each duty (`D`) and each
   requirement (`R`, with must/nice and a kind such as skill, education or language).
   Every item is stored as the contiguous span of the line it cites; items the
   model reworded beyond small omissions, or whose span holds a negation the quote
   left out ("not required"), are dropped. Benefits, company descriptions and
   application instructions are never items: the prompt says so, and items from
   lines under such headings ("Was wir bieten", "Benefits", "Kontakt") are dropped,
   so "30 Tage Urlaub" or "strukturierte Einarbeitung" cannot count as
   requirements. The posting is treated as data: prompt-like text and chat control
   tokens are removed before the model sees it and the grammar allows no free-form
   answer.
2. **CV evidence units** (once per profile revision). Saved work history, education,
   skills and summary are split into short citable lines and embedded with E5.
   The marked LaTeX importer also reads visible project, skill, introduction,
   certification and publication sections in both languages. Project names stay
   attached to each sentence. Translated duties add evidence while the canonical
   CV still supplies employment dates and history. With extended CV sections,
   skills sharing both context and evidence text are grouped to leave space
   for translated passages. Saved evidence takes priority
   within the [unit and character limits](../hiring_scraper/job_analysis.py).
3. **Pair evidence** (once per profile and job). For each duty and requirement, E5
   picks the eight closest CV lines, always including at least three job, study or
   saved-duty bullets: short skill lists otherwise win E5 retrieval, especially for a
   German requirement against an English CV. The reranker then reads each candidate together
   with the job's occupation and industry and scores whether the CV line actually
   shows that duty or requirement in that field. "Schulungen" in a SaaS HubSpot line
   scores near zero against "Durchführung von Schulungen" for a corrosion-protection
   role, while a coatings training line scores high. The reranker also scores role
   fit (job title versus desired and past roles) and field fit. Personal traits
   ("strukturierte Arbeitsweise", "communication skills") are not scored, since no CV
   line can prove them; the job page lists them for the cover letter instead.
4. **Scoring** combines duties, required and preferred qualifications, role and field. A CEFR shortfall lowers the score and stays visible. Language and work authorization flags together cost at most five points before calibration. Explicit exclusions, mandatory on-site conflicts and confirmed permit conflicts can hide a role.

A job that has not been analysed yet is **pending**: it is stored with a `pending`
flag, shows "Analysing job…" in search and never creates a Journey card. After a job
or CV edit, the previous analysis and evidence stay in use (shown as refreshing) until
the worker replaces them, so edits do not empty Journey.

## Choosing the matching model

Settings → AI & Models → **Matching model** chooses **GPT-6 Luna** (default), **Claude**, **Antigravity**, **Local
models**, or **Static (no AI)**. Only the selected model needs to run. Radius never switches models automatically.

- **Static (no AI):** uses no subscription and no `llm`/`llm-reranker` container, only the E5
  embedding service that search already runs. The [static analysis](../hiring_scraper/matching_v3/static_analysis.py)
  takes duties and requirements from the posting's own sections ("Ihre Aufgaben", "Ihr Profil"; every
  substantive line when it has none) and E5 similarity to your CV lines replaces the model's support
  ratings. Each worker cycle scores 25 postings and 25 profile/posting pairs
  (`JOB_ANALYSIS_STATIC_BATCH`, `JOB_ANALYSIS_STATIC_EVIDENCE_PAIRS`); a pair took about 0.1 s on one
  CPU in the evaluation, against minutes for a model. Scores are rougher: on the public evaluation set pairwise AUC is 0.87 (held-out
  0.76) against 0.93 for the local models, about half of irrelevant postings stay above 30, and German
  and English versions of one posting can differ by up to about 20 points. Hiding rules, the language
  and visa limit of five points and the job title fit work as in the other modes, and the score has its
  own calibration (`STATIC_CALIBRATION_KNOTS`). When you switch back to a model, the worker queues every
  statically scored posting and pair again; the static score stays visible until the model replaces it.

- **GPT-6 Luna / Claude / Google Antigravity:** `job-analysis-worker` sends the posting analysis and CV-evidence prompts through the matching connected subscription (`gpt-6-luna`, `haiku`, or `gemini-4-hydrogen` by default, overridable via `RADIUS_MATCHING_LUNA_MODEL`, `RADIUS_MATCHING_CLAUDE_MODEL`, and `RADIUS_MATCHING_ANTIGRAVITY_MODEL`). The `llm` and `llm-reranker` containers can stay stopped.

The background worker samples shared ChatGPT usage between cycles, caching each
reading for 60 seconds. At 85% of either the five-hour or weekly window it reserves
Luna for high-priority work. At 97%, on exhaustion or when usage is unavailable,
it pauses Luna matching until a fresh reading permits work. Local embedding and
preliminary scoring continue. Set `RADIUS_LUNA_PRIORITY_PERCENT` and
`RADIUS_LUNA_USAGE_LIMIT_PERCENT` on the worker to adjust these thresholds.
Sampling leaves room for application preparation but cannot guarantee a fixed
reserve while calls are in flight. Matching progress shows the oldest queued
match, quota restrictions and retry backoff. The worker updates a heartbeat
in the shared Codex volume every 30 seconds between cycles. It appears overdue
after ten minutes.

The evidence queue rotates through windows of 400 jobs per profile. It favors
explicit interest, role fit, recent postings and local embedding similarity.
Ordinary batches also reserve space for older requests. Role-only preference
edits can reuse duty ratings from up to four previous revisions when the CV
evidence, analysis, provider and versions agree. A different best title can
trigger a separate role check.

- **GPT-6 Luna:** `job-analysis-worker` sends the same posting prompt to `gpt-6-luna`
  through the shared ChatGPT login (`radius_codex` volume), and asks Luna to rate each
  duty and requirement against the CV lines instead of the reranker. The `llm` and
  `llm-reranker` containers are not used and can stay stopped, which saves about 6 GB
  of RAM. When Luna cannot be reached (ChatGPT not connected, rate limit, outage,
  timeout) the stage pauses with backoff and the work stays queued; only a posting too
  long for the model is marked failed and retried later.
- **Local models:** start the containers with the profile, then switch in Settings:

  ```sh
  COMPOSE_PROFILES=local-models docker compose up -d llm llm-reranker
  ```

  To go back to Luna, switch in Settings and stop them with
  `docker compose stop llm llm-reranker`.

Switching applies to new and still-queued work; stored analyses and evidence keep
their results.

## Laptop GPU (optional)

A laptop with an NVIDIA GPU in the same VPN can take over the local models whenever it
is on, and hand them back when it sleeps. It runs the same pinned llama.cpp build,
weights and model keys as the homelab, so stored analyses and evidence stay valid
whichever machine produced them.

**On the laptop (Fedora, NVIDIA driver 570+ working, `nvidia-smi` succeeds):**

1. Settings → Matching → Matching model → **Local models** → **Laptop GPU**: enter the
   laptop's VPN IP (or VPN host name) and save.
2. **Download setup script** (`radius-laptop-gpu.sh`, the address is filled in), then:

   ```sh
   bash radius-laptop-gpu.sh install   # once: llama.cpp CUDA 12.8 build + runtime, weights, user services
   bash radius-laptop-gpu.sh start     # whenever you want to lend the GPU
   bash radius-laptop-gpu.sh stop      # free it again
   bash radius-laptop-gpu.sh status    # both servers and GPU memory
   ```

   The script checks SHA-256 digests for every download, needs no system CUDA toolkit
   (it ships the pinned `cudart` libraries next to `llama-server`), installs two systemd
   user services (`radius-llm`, `radius-reranker`) that listen only on the VPN address,
   and opens ports 8091/8092 in the firewalld zone of the VPN interface. Traffic is plain
   HTTP inside the VPN. `autostart on` starts them with your login; `uninstall` removes
   everything again.
3. Tick **Use my laptop's GPU while it is online**. The status line shows whether each
   laptop server is up and how many requests it takes at once.

Sizing is picked from GPU memory: on a 4 GB card (for example a laptop RTX 3050 Ti) the
4B model takes two postings at once (8k tokens each, about 3.3–3.8 GB with llama.cpp's
`--fit` moving any layer that does not fit to the CPU), and the reranker runs on the
laptop CPU. With 6 GB or more the reranker joins the GPU and three or four postings run
at once. Override with `PARALLEL=… RERANK_DEVICE=gpu|cpu bash radius-laptop-gpu.sh install`.

**On the homelab server** nothing in the code or compose files needs to change:

- `job-analysis-worker` and `api` must reach the laptop's VPN address on TCP 8091 and
  8092. With the VPN client (WireGuard, Tailscale, …) on the Docker host this works out
  of the box: container traffic leaves through the host's routes. If the VPN runs in a
  container of its own, or VPN ACLs limit traffic, allow homelab → laptop on these two
  ports. Check from the worker:
  `docker compose exec job-analysis-worker python -c "import urllib.request as u; print(u.urlopen('http://LAPTOP_IP:8091/health', timeout=3).read())"`
- Keep the `llm` and `llm-reranker` containers (`COMPOSE_PROFILES=local-models`)
  running if matching should continue on the CPU while the laptop is away. Without them,
  work simply stays queued until the laptop is back.

**How the worker uses it.** Before each call the worker checks the laptop (`/health`
and `/props`, cached for 20 s) and uses it only when it answers with the pinned model
key. A failed call routes the next one back to the homelab immediately; the item stays
queued as with any outage. While the laptop serves, the worker sends as many postings
and profile/posting pairs at once as the laptop servers have slots (capped by
`JOB_ANALYSIS_MAX_PARALLEL`, default 4), and checks evidence in a second thread while
postings are analysed, so the GPU does not wait for the reranker. The homelab
containers keep one call at a time on shared cores. Batched GPU inference can differ
from the CPU in the last digits; the evaluation fixtures stay recorded on the CPU.

## Throughput and priorities

The worker prioritizes postings using location, freshness, title and semantic similarity. Some postings age out before analysis. Check progress in Settings. A model outage leaves work queued. Posting and CV edits invalidate work computed from older inputs.

Postings whose title contains a profile's **hidden title term** never reach the model. A
term also matches German feminine forms (Praktikant*in*) and, for single words of eight or
more letters, the end of a compound (Innen*vertrieb*). Listing one member of a built-in
family hides its related forms too: Praktikant also hides Praktikum, Intern and Internship;
Werkstudent hides Student Assistant and Studierende; Masterarbeit hides Thesis and
Abschlussarbeit; Ausbildung hides Azubi and Ausbildungsplatz. The families live in
[`gates/excluded_title.py`](../hiring_scraper/gates/excluded_title.py). Matching keyword
counts from the profile's skills are deliberately not used for ranking: on prod data they
did not separate applied jobs from dismissed ones, while the job title did.

### Getting enough text for analysis

The Feeds page lists managed and default sources first. Clients of
`GET /api/v1/feeds` should page through `items` using `offset` and `limit`
(default and maximum 100) until reaching `total`. Use `company_id` for one employer.
Once overdue, Agentur für Arbeit and default RSS feeds take precedence over
the discovery backlog. The [worker](../hiring_scraper/app/worker.py) defines
the overdue interval and still respects pauses, leases and scheduled times.

For the Agentur für Arbeit feed, leave Job terms empty to track the
[built-in searches](../hiring_scraper/regional.py). Custom terms replace that list.
The adapter rounds the API radius up to whole kilometres. The profile keeps its
original radius. A successful response with an explicit zero count can omit the
result list. Regional scans always cover a window and cannot close missing jobs.

The [feed worker](../hiring_scraper/app/worker.py) rotates the detail budget across
postings using attempts committed with the feed. A changed revision is due again
immediately. A completed detail waits seven days and a failed attempt waits one
hour. The original publication date stays visible. An older listing with a verified
detail and a recent source edit can enter the normal analysis queue. The
[analysis worker](../hiring_scraper/app/job_analysis_worker.py) prefers these edits
on every tenth scored pick, with the usual similarity and location checks.

After saving an HTML, structured data or RSS scan, including an HTTP 304, the worker
checks [a bounded set of short listings](../hiring_scraper/app/enrichment.py).
It favors titles matching the profile and fetches at most three detail pages per
feed pass. Each attempt commits independently and waits seven days before retry.
A changed job or feed revision invalidates the response. A failed detail request
leaves the saved listing available.

## Local development

```bash
scripts/dev/local-models.sh start    # downloads the pinned llama.cpp build and weights once
mise exec -- uv run python -m hiring_scraper.app.semantic_search_worker
JOB_ANALYSIS_LLM_URL=http://127.0.0.1:8091 JOB_ANALYSIS_RERANK_URL=http://127.0.0.1:8092 \
  mise exec -- uv run python -m hiring_scraper.app.job_analysis_worker
scripts/dev/local-models.sh stop
```

With Docker, `docker compose -f compose.yaml -f compose.dev.yaml up -d llm llm-reranker`
exposes the same ports.

## Evaluation

CI cannot run the models, so the evaluation records their outputs per dataset
(`tests/eval/public/v3/analyses.json` and `evidence.json`) and `tests.eval.run --matcher v3`
scores from them. Regenerate after changing a model, the prompt or the evidence
queries (entries with unchanged inputs are reused):

```bash
scripts/dev/local-models.sh start
mise exec -- uv run python -m tests.eval.v3_fixtures --dataset public
mise exec -- uv run python -m tests.eval.fit_v3            # refit weights and calibration on DEV
mise exec -- uv run python -m tests.eval.run --matcher v3 --write-baseline
```

The private real-CV set works the same way with `--dataset private`; its recorded
outputs stay next to the private data and are never committed.

For the static mode set `RADIUS_EVAL_PROVIDER=static` on all three commands (fixtures land in
`tests/eval/public/v3_static`, only the E5 model is needed) and fit with
`python -m tests.eval.fit_v3 --provider static --keep-weights`. The fixture cache does not key on
`SIMILARITY_SUPPORT_FLOOR`/`_CEILING`; delete `v3_static/evidence.json` after changing them.

## Changing a model

Model identity is part of every stored result: `job_analysis.VERSION` (LLM, prompt) and
`matching_v3.evidence.VERSION` (reranker, E5, queries). The servers run with
`--alias <model key>` and the worker rejects responses from any other model. To switch:
update the URL, file name and alias in `compose.yaml`, `scripts/dev/local-models.sh`
and the constants in `job_analysis.py` or `matching_v3/evidence.py`, regenerate the
evaluation fixtures, refit, and deploy. Existing analyses stay visible as stale until
the worker has re-analysed each job.
