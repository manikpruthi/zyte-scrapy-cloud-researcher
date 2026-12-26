# Maintenance & Operations Guide

Self-contained guide for maintaining, updating, and deploying this Scrapy Cloud deep research worker. No local Docker daemon, Apple Silicon workaround, or Raspberry Pi is required — GitHub Actions builds natively on `ubuntu-latest` (`linux/amd64`).

## Coordinates

- GitHub repository: `https://github.com/manikpruthi/zyte-scrapy-cloud-researcher` (public)
- Zyte Scrapy Cloud Project ID: `<PROJECT_ID>` (Org `<ORG_ID>`: 1 Container Unit = 1 GB RAM, 2.5 GB `/tmp` disk, unlimited runtime, 120-day retention, 1 concurrent job slot)
- Image registry: `images.scrapinghub.com/project/<PROJECT_ID>`
- Scripts: `py:research_worker.py` (orchestrator), `research_fetch.py` (dedup batch fetcher)
- Fetcher spider: `fetch` (`researcher/spiders/fetch.py`)
- Collection: `research_reports` (type `s`), key = `<jobid>` with `/` replaced by `_` (e.g. `<PROJECT_ID>_2_3`)
- Required GitHub Actions secrets: `SHUB_APIKEY` (Scrapy Cloud API key) and `SHUB_PROJECT_ID` (numeric Scrapy Cloud project ID; CI writes `scrapinghub.yml` dynamically from it — copy `scrapinghub.yml.example` to git-ignored `scrapinghub.yml` for local `shub` use)

## Workflows

### 1. Build & Deploy to Scrapy Cloud (`.github/workflows/deploy.yml`)

- Runs automatically on push to `main` when `Dockerfile`, `requirements.txt`, `setup.py`, `scrapy.cfg`, `bin/**`, `researcher/**`, or `.github/workflows/deploy.yml` change.
- Manual run inputs (**Actions → Build & Deploy to Scrapy Cloud → Run workflow**):
  - `image_version`: explicit tag (default `<setup.py version>-r<run_number>`).
  - `command_code_version`: npm override for `command-code` (e.g. `1.101.0` or `latest`). Blank uses `ARG COMMAND_CODE_VERSION` in `Dockerfile`.
  - `no_cache`: pass `--pull --no-cache` for fresh base images / OS patches / pip packages.
  - `run_dry_run`: run a live `--dry-run` verification job after deploy (default `true`).
- Steps: native `linux/amd64` Docker build → smoke tests (`uname -m`, `node`, `cmd`, `entry_points`, `research_fetch.py` + canonical dedup check, `research_worker.py --depth quick --dry-run`, `scrapy crawl fetch`) → `shub image test/push/deploy` (without `-v`) → live Scrapy Cloud dry-run check.

### 2. Update Scrapy Cloud Models (`.github/workflows/update-models.yml`)

- Manual only (`workflow_dispatch`). Updates `CMD_MODELS` or `CMD_SYNTH_MODELS` (via `target` input) using `GET` + `PATCH https://app.zyte.com/api/v2/projects/<PROJECT_ID>`, preserving all other settings (`COMMAND_CODE_API_KEY`, `GITHUB_TOKEN`, `MAUSBOT_MCP_URL`, `MAUSBOT_MCP_TOKEN`).
- Presets: `default-deepseek-ember` (`deepseek/deepseek-v4.1-flash,meta/muse-ember-1.1`), `free-models` (`reflection/beam-contributor:free,stealth/glyph-cluster:free,recursive/flint-v1.1:free`), or `custom` (comma-separated IDs, never paste keys).
- CLI equivalent:

```bash
gh workflow run update-models.yml \
  -R manikpruthi/zyte-scrapy-cloud-researcher \
  -f preset=default-deepseek-ember
```

## Common Update Tasks

### Update `command-code` CLI (`cmd`)

- **Quickest (no edit):** Actions → **Build & Deploy to Scrapy Cloud** → set `command_code_version`.
- **Permanent / pinned:** update `ARG COMMAND_CODE_VERSION=<version>` in `Dockerfile`, bump `version` in `setup.py`, commit, and push to `main`.

### Update Python packages or OS / Node / Python base images

1. Edit `requirements.txt` and/or `FROM` tags in `Dockerfile`.
2. Bump `version` in `setup.py`, update docs if needed, and push to `main` (use `no_cache=true` for unpinned OS/transitive updates).

### Update worker, fetcher, or spider code

1. Edit `bin/research_worker.py`, `bin/research_fetch.py`, `researcher/spiders/fetch.py`, or `researcher/settings.py`.
2. Syntax check locally:
   ```bash
   python3 -m py_compile bin/research_worker.py bin/research_fetch.py researcher/spiders/fetch.py researcher/settings.py
   ```
3. Bump `version` in `setup.py`, update `README.md` / `docs/MAINTENANCE.md` if flags or settings changed, commit, and push to `main`.

### Add or rotate secret Project Settings (`COMMAND_CODE_API_KEY`, `GITHUB_TOKEN`, `MAUSBOT_MCP_URL`, `MAUSBOT_MCP_TOKEN`)

Never commit secrets to this repo and never pass them as GitHub Actions `workflow_dispatch` inputs (inputs appear in public logs). Always `GET` existing settings first so other keys are preserved, then `PATCH`:

```bash
python3 - <<'PY'
import base64, getpass, json, urllib.request

project_id = "<PROJECT_ID>"
zyte_key = getpass.getpass("Zyte Scrapy Cloud API key: ").strip()
setting_name = input("Setting name (e.g. GITHUB_TOKEN): ").strip()
setting_value = getpass.getpass("Setting value: ").strip()

url = f"https://app.zyte.com/api/v2/projects/{project_id}"
auth = base64.b64encode(f"{zyte_key}:".encode()).decode()

with urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": f"Basic {auth}"})) as r:
    settings = dict((json.loads(r.read().decode()).get("settings") or {}))

settings[setting_name] = setting_value
req = urllib.request.Request(
    url,
    data=json.dumps({"settings": settings}).encode(),
    method="PATCH",
    headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"},
)
with urllib.request.urlopen(req) as r:
    updated = json.loads(r.read().decode())
    print(f"HTTP {r.status} keys={sorted((updated.get('settings') or {}).keys())}")
PY
```

For `GITHUB_TOKEN`, avoid using your primary personal account token for aggressive automated scraping or shared/public disposable accounts (violates GitHub ToS). Leaving `GITHUB_TOKEN` unset is safe because `research_fetch.py` already fetches READMEs via `raw.githubusercontent.com` without hitting the Search API limit; if you ever need authenticated API limits, create a dedicated fine-grained PAT with **Public Repositories (read-only)** only, zero write permissions, and a short expiry.

## Critical Guardrails (Public Repo)

- **Never commit API keys or tokens.** Run a leak grep before pushing.
- **Never pass `-v` or `--verbose` to `shub image deploy`:** verbose mode echoes `project_settings` and `pull_auth_config`.
- **Never trigger `deploy.yml` on `pull_request`.**
- **Never pass secrets in `workflow_dispatch` inputs.**

## Known Platform Quirks

- **Session isolation:** every round and synthesis/polish call uses `cmd --no-session` with a fresh `HOME=/tmp/cmd-home-<phase>` deleted right after exit, so runs never leak history or RAM across jobs or rounds.
- **GitHub API pacing & rate-limit waits:** `research_fetch.py` paces `api.github.com/search/*` ≥ 7 s apart and core calls ≥ 2 s apart, sleeps with 30 s heartbeat logs until `X-RateLimit-Reset` when within `RESEARCH_MAX_RATE_WAIT` (`60` s `quick`, `120` s `standard`, `1800` s `deep`, `3700` s `exhaustive`), and falls back to zero-quota GitHub HTML metadata + `raw.githubusercontent.com` READMEs when rate-limited.
- **Stage B1/B2/B3 report pipeline:** dynamic `pages_digest.md` (complete source index + scaled excerpts), curated synthesis (B1), editorial polish with rollback safety (B2), and deterministic Python citation normalization (B3).
- **Status semantics & checkpoints:** writes an initial `in_progress` checkpoint at job start (Round 0) and after each round (with `updated_at`, `fetch_errors_count`, and `fetch_errors`); `_audit_citations` skips URLs inside inline backticks and fenced code blocks; `status: "success"` whenever all planned rounds complete (or `DONE` is written) and synthesis succeeds — even if an earlier extraction round hit its per-round turn cap before advancing.
- **MCP Cloudflare rule:** endpoints behind Cloudflare (e.g. `https://mcp.example.com`) block Python's default `urllib` User-Agent with Cloudflare Error `1010`; `research_worker.py` always sends `User-Agent: ZyteResearchWorker/1.0`.
- **MCP handoff ownership:** `research_worker.py` strips `MAUSBOT_MCP_URL` / `MAUSBOT_MCP_TOKEN` from `cmd`'s env, persists the Collection record first, and calls `hand_off_task` directly from Python on all terminal states (`success`, `partial`, `timeout`, `max_turns`, `cancelled`, `failed`, `error`).
- **Scrapy 2.20:** uses `async def start()` instead of `start_requests()`.
- **Settings API:** `python-scrapinghub`'s `project.settings.set()` returns HTTP `403` for this key; always use `GET` + `PATCH https://app.zyte.com/api/v2/projects/<PROJECT_ID>`.
- **Search discovery:** `https://html.duckduckgo.com/html/` returns HTTP `202` anti-bot challenges to Scrapy Cloud IPs; `https://s.jina.ai/` returns `401` unauthenticated; `https://r.jina.ai/<URL>` works unauthenticated.
- **1-unit concurrency:** project `<PROJECT_ID>` runs 1 job at a time (a second job queues). Within one job, `research_fetch.py` fetches up to 4 URLs in parallel (max 2 per domain).
- **ARM local builds:** V8 crashes under `qemu-x86_64` on 16 KB-page ARM hosts (e.g. Raspberry Pi 5); `Dockerfile` exposes `ARG CMD_BUILD_PLATFORM=linux/amd64` (override to `linux/arm64` locally). GitHub Actions runs natively on `linux/amd64`.
- **Rotating `SHUB_APIKEY`:** update the repo secret with `gh secret set SHUB_APIKEY -R manikpruthi/zyte-scrapy-cloud-researcher`.
