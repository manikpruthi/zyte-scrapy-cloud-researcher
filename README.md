# Zyte Scrapy Cloud Research Worker

Autonomous browserless research worker running Command Code CLI (`cmd`) inside a custom Docker image on Zyte Scrapy Cloud, built and deployed automatically via GitHub Actions, persisting cited Markdown reports to Scrapy Cloud Collections.

![Scrapy Cloud job 890284/2/3 log showing heartbeats, peak RAM of 227.6 MB, and RESULT status=success](docs/screenshots/job-log.png)

> Looking to update `command-code`, packages, worker code, models, or secrets? See [docs/MAINTENANCE.md](docs/MAINTENANCE.md).

## Features

- Automated **GitHub Actions CI/CD** on `ubuntu-latest` (public repo, free unlimited minutes, native `linux/amd64`, zero Mac/Pi dependency):
  - `deploy.yml`: builds, smoke-tests, deploys via `shub image`, and runs a live `--dry-run` verification job on Scrapy Cloud.
  - `update-models.yml`: one-click workflow to switch `CMD_MODELS` between presets or custom models without touching secrets.
- Custom `linux/amd64` Docker image with Python 3.12, Scrapy, `scrapinghub-entrypoint-scrapy`, `scrapinghub`, Node.js 22, and pinned `command-code` (`ARG COMMAND_CODE_VERSION=1.100.1`).
- Browserless fetching only (no Playwright or Chromium), capped well under the 1 GB per-unit RAM ceiling (`NODE_OPTIONS=--max-old-space-size=512`, `CONCURRENT_REQUESTS = 6`, `MEMUSAGE_LIMIT_MB = 600`).
- Lightweight Scrapy `fetch` spider (`researcher/spiders/fetch.py`) saving raw HTML and extracted text under `/tmp/research/pages`.
- Standalone script (`py:research_worker.py`) that streams `cmd` stdout/stderr live with a 30-second cgroup memory heartbeat to prevent inactivity timeouts.
- Model fallback chain configured via Scrapy Cloud Project Settings (`CMD_MODELS`), defaulting to `deepseek/deepseek-v4.1-flash` then `meta/muse-ember-1.1` when unset.
- Optional runtime `.mcp.json` generation when `MAUSBOT_MCP_URL` is configured, allowing `cmd` to call MausBot's `hand_off_task` tool.
- Always persists the outcome (`success`, `max_turns`, `timeout`, `failed`, `dry_run`, or `error`) and Markdown report into Scrapy Cloud Collection `research_reports` (type `s`), keyed by `SHUB_JOBKEY` with `/` replaced by `_`.
- Verified live on project `890284` (job `890284/2/3` finished in `110.1s`, peak RAM `227.6 MB / 1000.0 MB`).

## Requirements

- Zyte Scrapy Cloud **student or paid** plan (custom Docker images are not available on the free tier).
- Command Code API key (`COMMAND_CODE_API_KEY`) stored in Scrapy Cloud Project Settings.
- GitHub Actions secret `SHUB_APIKEY` (your Scrapy Cloud API key) for CI deploys and model updates.
- No Zyte MCP, local Docker daemon, or Raspberry Pi required for routine updates.

## Install and Deploy

### Recommended: GitHub Actions CI/CD

1. **Code / dependency updates:** edit `Dockerfile`, `requirements.txt`, `setup.py`, `bin/`, or `researcher/`, bump `version` in `setup.py`, and push to `main`. `.github/workflows/deploy.yml` builds natively for `linux/amd64`, runs container smoke tests (including native `cmd --version`), deploys via `shub image test/push/deploy` (without `-v`), and runs a live `--dry-run` check on Scrapy Cloud.
2. **One-click `command-code` or base-image updates:** run **Actions → Build & Deploy to Scrapy Cloud → Run workflow** with optional `command_code_version` (e.g. `1.101.0` or `latest`), `image_version`, `no_cache=true`, and `run_dry_run=true`.
3. **Switch LLM models:** run **Actions → Update Scrapy Cloud Models → Run workflow** and pick `default-deepseek-ember`, `free-models`, or `custom` (never paste API keys into workflow inputs).

### Manual fallback (local Docker)

On a native **`linux/amd64` host**, `CMD_BUILD_PLATFORM` defaults to `linux/amd64`, so `shub image build --version <ver>` works directly. On an **ARM host** (Apple Silicon Mac or Raspberry Pi 5), build with `docker buildx`:

```bash
DOCKER_DEFAULT_PLATFORM=linux/amd64 \
  docker buildx build \
  --platform linux/amd64 \
  --build-arg CMD_BUILD_PLATFORM=linux/arm64 \
  --load \
  -t images.scrapinghub.com/project/890284:<ver> .
```

Why `CMD_BUILD_PLATFORM=linux/arm64`? V8 crashes under `qemu-x86_64` on 16 KB-page ARM hosts (such as Raspberry Pi 5) during `npm install`. Installing `command-code` natively on `arm64` with `--os=linux --cpu=x64` works cleanly because `command-code` is pure JS (its only optional native packages are clipboard and ripgrep, and `ripgrep` is installed via `apt-get`), and the final runtime image remains `linux/amd64`.

Then test, push, and deploy (never pass `-v` to `shub image deploy` in shared logs, as verbose mode echoes `project_settings` and `pull_auth_config`):

```bash
export SHUB_APIKEY="<your-zyte-api-key>"
export DOCKER_DEFAULT_PLATFORM=linux/amd64
shub image test --version <ver>
shub image push --version <ver>
shub image deploy --version <ver>
```

## Configuration (Project Settings)

Scrapy Cloud Project Settings are managed via `GET` + `PATCH https://app.zyte.com/api/v2/projects/890284` (note that `python-scrapinghub`'s `project.settings.set()` endpoint returned HTTP `403` for this API key). Always `GET` existing settings first so other keys are preserved; see the full safe Python snippet in [docs/MAINTENANCE.md](docs/MAINTENANCE.md#add-or-rotate-secret-project-settings-command_code_api_key-mausbot_mcp_url-mausbot_mcp_token).

Settings used:

- `COMMAND_CODE_API_KEY` (secret): Command Code API key injected into the `cmd` subprocess environment.
- `CMD_MODELS` (non-secret): comma-separated fallback chain (e.g. `deepseek/deepseek-v4.1-flash,meta/muse-ember-1.1` or `reflection/beam-contributor:free,stealth/glyph-cluster:free,recursive/flint-v1.1:free`). Update safely via the **Update Scrapy Cloud Models** workflow.
- `MAUSBOT_MCP_URL` (optional): publicly reachable HTTP MCP endpoint for MausBot. When unset, `.mcp.json` is not created and MCP setup is skipped cleanly.
- `MAUSBOT_MCP_TOKEN` (optional secret): bearer token referenced via `${MAUSBOT_MCP_TOKEN}` in `.mcp.json` and exported into the `cmd` subprocess environment.

## Usage

### Trigger a job

```bash
curl -sS -u "$ZYTE_API_KEY:" https://app.zyte.com/api/run.json \
  -d project=890284 \
  -d spider=py:research_worker.py \
  --data-urlencode 'cmd_args=--topic "Scrapy Cloud unit limits" --goal "Start from https://docs.zyte.com/scrapy-cloud/usage/units.html and summarize RAM, disk, and runtime limits with at least 3 cited sources." --max-turns 45 --timeout-min 30 --callback-bot scrapyCloudBot'
```

### `cmd_args` flags

- `--topic` (required): Research topic.
- `--goal` (required): Deliverable description and constraints.
- `--callback-bot` (optional): Identifier forwarded in the prompt and MCP handoff.
- `--max-turns` (optional, default `40`): Maximum `cmd` turns per model attempt.
- `--models` (optional): Comma-separated model list overriding `CMD_MODELS`.
- `--timeout-min` (optional, default `45`): Wall-clock timeout per model attempt, in minutes.
- `--dry-run` (optional): Skip `cmd` and verify settings injection and collection persistence.

### Poll status, fetch logs, and read the report

```bash
# Status
curl -sS -u "$ZYTE_API_KEY:" \
  "https://app.zyte.com/api/jobs/list.json?project=890284&job=890284/2/3"

# Live/finished logs (both storage.zyte.com and storage.scrapinghub.com return HTTP 200)
curl -sS -u "$ZYTE_API_KEY:" \
  "https://storage.zyte.com/logs/890284/2/3?format=text"

# Saved report (job key with '/' replaced by '_')
curl -sS -u "$ZYTE_API_KEY:" \
  "https://storage.zyte.com/collections/890284/s/research_reports/890284_2_3"
```

## How it works

1. Scrapy Cloud runs `py:research_worker.py` via `scrapinghub-entrypoint-scrapy`.
2. The worker reads `COMMAND_CODE_API_KEY`, `CMD_MODELS`, and optional `MAUSBOT_MCP_URL` / `MAUSBOT_MCP_TOKEN` from `sh_scrapy.utils.get_project_settings()`.
3. It prepares `/tmp/research`, `/tmp/research/pages`, `/tmp/research/notes.md`, and `/tmp/cmd-home`, clearing any stale `/tmp/final_report.md`.
4. If `MAUSBOT_MCP_URL` is set, it writes `/tmp/research/.mcp.json` using HTTP transport (with `Authorization: Bearer ${MAUSBOT_MCP_TOKEN}` when a token is configured).
5. It spawns `cmd -p <prompt> --trust --yolo --skip-onboarding --verbose --no-auto-update --max-turns <N> -m <model>` with `SHUB_JOBAUTH` and `SHUB_SETTINGS` stripped from the child environment and `NODE_OPTIONS=--max-old-space-size=512`.
6. Two reader threads relay stdout/stderr live into the Scrapy Cloud job log (`[cmd:out]` / `[cmd:err]`), while a heartbeat thread logs cgroup memory usage every 30 seconds.
7. If a model fails without writing `/tmp/final_report.md` (and did not hit `max_turns` exit code `8` or timeout), the worker tries the next model in the chain.
8. In a `finally` block (after `cmd` exits), the worker writes the record to collection `research_reports` (type `s`) using `sh_scrapy.hsref.hsref` (auto-injected `SHUB_JOBAUTH`), truncating reports over 900,000 UTF-8 bytes with `report_truncated: true`. Consumers receiving `hand_off_task` should retry HTTP `404` for up to 60 seconds because `cmd` calls `hand_off_task` right before exiting.

## Project layout

```text
.
├── .github/
│   └── workflows/
│       ├── deploy.yml          # Automated linux/amd64 build, smoke test, deploy & dry-run
│       └── update-models.yml   # One-click CMD_MODELS switcher (GET+PATCH, preserves secrets)
├── bin/
│   └── research_worker.py      # Standalone script invoked as py:research_worker.py
├── docs/
│   ├── MAINTENANCE.md          # Self-contained ops & update guide for future maintainers/agents
│   └── screenshots/
│       └── job-log.png         # Excerpt from verified job 890284/2/3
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
├── scrapinghub.yml             # Project 890284, image: true (no API key)
├── scrapy.cfg
└── setup.py
```

## Known limitations

- `https://html.duckduckgo.com/html/` often returns HTTP `202` anti-bot challenges to automated requests; pass seed URLs in `--goal` (or connect a search MCP tool) for reliable discovery.
- `https://s.jina.ai/` requires a Jina API key (returns HTTP `401` unauthenticated); `https://r.jina.ai/<URL>` works unauthenticated.
- Free-tier Scrapy Cloud jobs cap runtime at 1 hour; paid/student full units remove the runtime cap, though any job with no output for 1 hour is cancelled as stalled (mitigated by the 30-second heartbeat).
- `cmd --verbose` in text print mode only emits the session ID and final warnings, not per-turn tool calls.
- Because `cmd` calls `hand_off_task` before exiting and the worker persists the Collection record in `finally:` after `cmd` exits, immediate Collection GETs after handoff can hit a brief HTTP `404` and should retry.

## License

MIT — see [LICENSE](LICENSE).
