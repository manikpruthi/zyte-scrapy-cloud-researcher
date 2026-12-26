# Zyte Scrapy Cloud Deep Research Worker

Autonomous multi-round, disk-backed deep research worker running Command Code CLI (`cmd`) inside a custom Docker image on Zyte Scrapy Cloud, built and deployed automatically via GitHub Actions, persisting verified cited Markdown reports to Scrapy Cloud Collections and handing off directly to MausBot via MCP.

![Scrapy Cloud job <PROJECT_ID>/2/3 log showing heartbeats, peak RAM of 227.6 MB, and RESULT status=success](docs/screenshots/job-log.png)

> Looking to update `command-code`, packages, worker code, models, or secrets? See [docs/MAINTENANCE.md](docs/MAINTENANCE.md).

## Features

- **Multi-round deep research (`--depth`):** runs fresh `--no-session` `cmd` processes per round so RAM stays flat (~160–250 MB out of 1 GB) even across multi-hour runs, saving extracted evidence to `/tmp/research` (2.5 GB container disk).
- **Depth presets:** `quick` (1×25 + 16 synth, 30m), `standard` (2×30 + 20 synth, 60m), `deep` (4×35 + 24 synth, 3h), and `exhaustive` (6×40 + 28 synth, 6h), with early exit when `/tmp/research/DONE` is written.
- **Canonical URL deduplication & rate-limit resilience (`research_fetch.py`):** stdlib-only batch fetcher with canonical URL normalization (`url_index.json` + `sources.jsonl`), skipping cached URLs (`[CACHED]`) and prior non-rate-limit errors (`[SKIP_PREV_ERR]`), per-domain throttling, **GitHub API pacing** (`search/*` ≥ 7 s apart, core ≥ 2 s apart), **wait-for-reset retry** on HTTP 403/429 (up to 60 s on `quick`, 120 s on `standard`, 30 m on `deep`, ~61 m on `exhaustive`), zero-quota HTML metadata fallback for GitHub repos when API-limited, 300 MB disk guard, and Jina Reader + HTML fallback.
- **Publication-ready synthesis entirely inside Scrapy Cloud:**
  - **Dynamic `pages_digest.md`:** lists ALL `ok` sources in a complete index and dynamically scales excerpt length so 100+ sources fit inside one synthesis read.
  - **Stage B1 (Curated synthesis):** enforces readable prose + Top Standout Findings + scannable tables, filtering out 0-star homework/tutorials, dead 404s, and self-references to `zyte-scrapy-cloud-researcher`.
  - **Stage B2 (Editorial polish):** fresh offline pass that smooths prose, tables, spacing, and strips remaining fluff/internal notes (restoring the B1 draft automatically if shortened/corrupted).
  - **Stage B3 (Deterministic Python citation normalizer):** renumbers inline `[n]` sequentially `[1]..[K]`, removes 404s, deduplicates `.html`/`.md` doc pairs, and rewrites a clean numbered `## Sources` list.
- **Optional `CMD_SYNTH_MODELS`:** lets synthesis/polish use a stronger writer model independently of extraction (`CMD_MODELS`).
- **Cross-job continuation (`--seed-job`):** loads a prior job's report into `prior_context.md` and seeds `url_index.json` so follow-up runs don't re-scrape URLs already gathered (override with `--refetch-seed`).
- **Live NDJSON observability & checkpoints:** runs `cmd --output-format json` to stream concise tool-call lines (`[r1/2 t04] shell_command: ...`, filtering noisy lifecycle events), logs RAM + free disk every 30 s, checkpoints `in_progress` (with `updated_at`) to Collections at job start (Round 0) and after every round, and traps `SIGTERM`/`SIGINT` cleanly.
- **Citation audit & fetch errors:** records `sources_count`, `verified_urls_count`, `unfetched_urls_in_report` (ignoring URLs inside inline backticks and fenced code blocks), `fetch_errors_count` / `fetch_errors` (up to 25 real HTTP failures/timeouts), and a compact `sources` list (up to 200 items) in `research_reports`.
- **Direct Python MCP handoff:** persists the Collection record *first*, then calls MausBot's `hand_off_task` directly via HTTP JSON-RPC 2.0 (with `User-Agent: ZyteResearchWorker/1.0` to pass Cloudflare) on **every** terminal state (`success`, `partial`, `failed`, `timeout`, `cancelled`, `error`) — eliminating both the Collection 404 race and watchdog wait times.
- **Optional `GITHUB_TOKEN`:** inject a read-only fine-grained PAT in Project Settings to raise GitHub API limits from 10 to 30 search req/min and 60 to 5,000 core req/hr.
- **Automated GitHub Actions CI/CD** on `ubuntu-latest` (public repo, free minutes, native `linux/amd64`): `deploy.yml` builds, smoke-tests, deploys via `shub image`, and runs a live `--dry-run` check; `update-models.yml` switches `CMD_MODELS` safely.

## Requirements

- Zyte Scrapy Cloud **student or paid** plan (`<PROJECT_ID>` runs on 1 full Container Unit: 1 GB RAM, 2.5 GB `/tmp` disk, unlimited runtime, 120-day retention, 1 concurrent job slot).
- Command Code API key (`COMMAND_CODE_API_KEY`) stored in Scrapy Cloud Project Settings.
- GitHub Actions secrets `SHUB_APIKEY` (Scrapy Cloud API key) and `SHUB_PROJECT_ID` (numeric Scrapy Cloud project ID) for CI deploys and model updates.
- No Zyte MCP, local Docker daemon, or Raspberry Pi required for routine updates.

## Install and Deploy

### Recommended: GitHub Actions CI/CD

1. **Code / dependency updates:** edit `Dockerfile`, `requirements.txt`, `setup.py`, `bin/`, or `researcher/`, bump `version` in `setup.py`, and push to `main`. `.github/workflows/deploy.yml` builds natively for `linux/amd64`, smoke-tests `research_fetch.py` (including dedup), `cmd --version`, `scrapy crawl fetch`, and `research_worker.py --dry-run`, deploys via `shub image test/push/deploy` (without `-v`), and runs a live `--dry-run` job on Scrapy Cloud.
2. **One-click `command-code` or base-image updates:** run **Actions → Build & Deploy to Scrapy Cloud → Run workflow** with optional `command_code_version`, `image_version`, `no_cache=true`, and `run_dry_run=true`.
3. **Switch LLM models:** run **Actions → Update Scrapy Cloud Models → Run workflow** and pick `default-deepseek-ember`, `free-models`, or `custom` (never paste API keys into workflow inputs).

### Manual fallback (local Docker)

On native `linux/amd64`, copy `scrapinghub.yml.example` to `scrapinghub.yml` (git-ignored), fill in your project ID, and run `shub image build --version <ver>`. On ARM hosts (Apple Silicon or Raspberry Pi 5), pass `--build-arg CMD_BUILD_PLATFORM=linux/arm64` via `docker buildx` (see [docs/MAINTENANCE.md](docs/MAINTENANCE.md)). Never pass `-v` to `shub image deploy` in shared logs.

## Configuration (Project Settings)

Managed via `GET` + `PATCH https://app.zyte.com/api/v2/projects/<PROJECT_ID>` (`python-scrapinghub`'s `project.settings.set()` returned HTTP `403` for this key). Always `GET` existing settings first so other keys are preserved; see the snippet in [docs/MAINTENANCE.md](docs/MAINTENANCE.md).

- `COMMAND_CODE_API_KEY` (secret): exported to `cmd` subprocesses.
- `CMD_MODELS` (non-secret): comma-separated fallback chain for extraction rounds (`deepseek/deepseek-v4.1-flash,meta/muse-ember-1.1` when unset). Update via **Update Scrapy Cloud Models**.
- `CMD_SYNTH_MODELS` (optional non-secret): comma-separated model chain for Stage B1 synthesis and Stage B2 editorial polish (defaults to `CMD_MODELS` when unset). Update via **Update Scrapy Cloud Models** with `target=CMD_SYNTH_MODELS`.
- `GITHUB_TOKEN` (optional secret): fine-grained read-only PAT used by `research_fetch.py` for higher GitHub REST API limits.
- `MAUSBOT_MCP_URL` (optional): publicly reachable HTTP MCP endpoint (`https://mcp.example.com`). Used directly by Python for `hand_off_task` (not exposed to `cmd`).
- `MAUSBOT_MCP_TOKEN` (optional secret): Bearer token sent on MCP requests when set.

## Usage

### Trigger a deep research job

```bash
curl -sS -u "$ZYTE_API_KEY:" https://app.zyte.com/api/run.json \
  -d project=<PROJECT_ID> \
  -d spider=py:research_worker.py \
  -d priority=4 \
  --data-urlencode 'cmd_args=--topic "Scrapy Cloud patterns" --goal "Analyze public GitHub repos using Scrapy Cloud features..." --depth deep --callback-bot scrapyCloudBot'
```

### `cmd_args` flags

- `--topic` (required): Research topic.
- `--goal` (required): Deliverable description and seed URLs/criteria.
- `--depth` (default `standard`): `quick` (1×25 + 16 synth, 30m), `standard` (2×30 + 20 synth, 60m), `deep` (4×35 + 24 synth, 180m), `exhaustive` (6×40 + 28 synth, 360m).
- `--rounds`, `--turns-per-round`, `--synth-turns`, `--timeout-min`: Fine-grained overrides for any preset.
- `--max-turns`: Backward-compatible override.
- `--callback-bot` (optional): Passed as `to_bot` in MCP `hand_off_task`.
- `--models` (optional): Comma-separated model list overriding `CMD_MODELS` for extraction rounds.
- `--synth-models` (optional): Comma-separated model list overriding `CMD_SYNTH_MODELS` for synthesis/polish passes.
- `--seed-job` (optional): Prior job ID (e.g. `<PROJECT_ID>/2/3`) to load context from and skip already-fetched URLs.
- `--refetch-seed` (optional): Re-fetch URLs from `--seed-job` instead of skipping them.
- `--no-handoff` (optional): Skip calling `hand_off_task`.
- `--dry-run` (optional): Skip `cmd` and verify settings injection and collection persistence.

### Poll status, fetch logs, and read the report

```bash
# Status
curl -sS -u "$ZYTE_API_KEY:" \
  "https://app.zyte.com/api/jobs/list.json?project=<PROJECT_ID>&job=<PROJECT_ID>/2/3"

# Live/finished logs (both storage.zyte.com and storage.scrapinghub.com return HTTP 200)
curl -sS -u "$ZYTE_API_KEY:" \
  "https://storage.zyte.com/logs/<PROJECT_ID>/2/3?format=text"

# Saved report (job key with '/' replaced by '_')
curl -sS -u "$ZYTE_API_KEY:" \
  "https://storage.zyte.com/collections/<PROJECT_ID>/s/research_reports/<PROJECT_ID>_2_3"
```

## How it works

1. Scrapy Cloud launches `py:research_worker.py` (with `SHUB_JOBAUTH`, `SHUB_SETTINGS`, `MAUSBOT_MCP_URL`, and `MAUSBOT_MCP_TOKEN` stripped from every `cmd` child env).
2. Optional `--seed-job` loads prior context and seeds `/tmp/research/url_index.json` to avoid redundant scraping.
3. **Stage A (Extraction rounds):** Each round launches a fresh `cmd --no-session --output-format json` process (`HOME=/tmp/cmd-home-<phase>`, deleted after exit). `cmd` batches URL fetches via `research_fetch.py` (canonical dedup, GitHub REST/raw support, Jina Reader + HTML fallback), saves structured notes in `/tmp/research/findings/round_<r>.md`, updates `/tmp/research/frontier.md`, and optionally writes `/tmp/research/DONE`. Progress checkpoints are written to Collections after every round.
4. **Stage B (3-step offline synthesis & curation):**
   - **B1 (Synthesis):** Python builds a dynamic `/tmp/research/pages_digest.md` indexing all `ok` sources with scaled excerpts; a fresh `cmd --no-session` pass formats `/tmp/final_report.md` with prose, Top Standout Findings, comparison tables, and noise filtering.
   - **B2 (Editorial polish):** a fresh offline `cmd` pass polishes prose, tables, and strips remaining filler (with automatic rollback to the B1 draft if shortened/corrupted).
   - **B3 (Citation normalizer):** Python deterministically renumbers `[1]..[K]`, strips 404s, deduplicates `.html`/`.md` pairs, and emits a clean `## Sources` list.
   If every synthesis model fails, Python assembles a fallback report from `findings/*.md` / `pages_digest.md`.
5. **Citation audit:** Compares all URLs in the report against `sources.jsonl` to record `verified_urls_count` and `unfetched_urls_in_report`.
6. **Stage C (Persist then handoff):** Persists the final record (`success`, `partial`, `timeout`, `max_turns`, `cancelled`, `failed`, or `error`) to `research_reports/<safe_key>` first, then calls MausBot's `hand_off_task` directly from Python with `User-Agent: ZyteResearchWorker/1.0` and exits (`0` for `success`/`partial`/`dry_run`, `1` otherwise).

## Project layout

```text
.
├── .github/
│   └── workflows/
│       ├── deploy.yml          # Native linux/amd64 build, smoke tests, deploy & live dry-run
│       └── update-models.yml   # One-click CMD_MODELS switcher (GET+PATCH, preserves secrets)
├── bin/
│   ├── research_fetch.py       # Batch deduplicating URL fetcher (GitHub + Jina + HTML)
│   └── research_worker.py      # Multi-round deep research orchestrator & MCP handoff
├── docs/
│   ├── MAINTENANCE.md          # Self-contained ops & update guide for future maintainers/agents
│   └── screenshots/
│       └── job-log.png         # Excerpt from verified job <PROJECT_ID>/2/3
├── researcher/
│   ├── __init__.py
│   ├── settings.py             # Lightweight Scrapy settings (no browser)
│   └── spiders/
│       ├── __init__.py
│       └── fetch.py            # Browserless fetcher spider (Scrapy 2.20 async start)
├── .dockerignore
├── .gitignore
├── Dockerfile
├── LICENSE
├── README.md
├── requirements.txt
├── scrapinghub.yml.example     # Template; copy to git-ignored scrapinghub.yml (CI writes it from SHUB_PROJECT_ID)
├── scrapy.cfg
└── setup.py
```

## Known limitations

- **1 concurrent job slot:** project `<PROJECT_ID>` currently has `kumounits: 1`, so a second job queues until the active job finishes. Within a single job, `research_fetch.py` fetches up to 4 URLs in parallel (max 2 per domain).
- **Search discovery:** `https://html.duckduckgo.com/html/` often returns HTTP `202` anti-bot challenges to Scrapy Cloud IPs, and `https://s.jina.ai/` returns HTTP `401` without a key; `r.jina.ai/<URL>` works unauthenticated. Provide seed URLs in `--goal`, and optionally configure `GITHUB_TOKEN` for GitHub Search API jobs.
- **Inactivity timeout:** full units have no hard runtime limit, but any job producing no log output for 1 hour is cancelled as stalled (prevented by the 30-second heartbeat).
- **Collection size:** reports above `900,000` UTF-8 bytes are truncated with `report_truncated: true`; `sources` stores up to `200` compact entries.

## License

MIT — see [LICENSE](LICENSE).
