# Maintenance & Operations Guide

Self-contained guide for maintaining, updating, and deploying this Scrapy Cloud worker. No local Docker daemon, Apple Silicon workaround, or Raspberry Pi is required — GitHub Actions builds natively on `ubuntu-latest` (`linux/amd64`).

## Coordinates

- GitHub repository: `https://github.com/manikpruthi/zyte-scrapy-cloud-researcher` (public)
- Zyte Scrapy Cloud Project ID: `890284`
- Image registry: `images.scrapinghub.com/project/890284`
- Script name (`spider` parameter): `py:research_worker.py`
- Fetcher spider: `fetch` (`researcher/spiders/fetch.py`)
- Collection: `research_reports` (type `s`), key = `<jobid>` with `/` replaced by `_` (e.g. `890284_2_3`)
- Required GitHub Actions secret: `SHUB_APIKEY` (Scrapy Cloud API key)

## Workflows

### 1. Build & Deploy to Scrapy Cloud (`.github/workflows/deploy.yml`)

- Runs automatically on push to `main` when any of these change: `Dockerfile`, `requirements.txt`, `setup.py`, `scrapinghub.yml`, `scrapy.cfg`, `bin/**`, `researcher/**`, `.github/workflows/deploy.yml`.
- Can also be triggered manually from **Actions → Build & Deploy to Scrapy Cloud → Run workflow** with optional inputs:
  - `image_version`: explicit tag (default: `<setup.py version>-r<run_number>`).
  - `command_code_version`: npm version override for `command-code` (e.g. `1.101.0` or `latest`). Leave blank to use `ARG COMMAND_CODE_VERSION` in `Dockerfile`.
  - `no_cache`: set `true` to pass `--pull --no-cache` and pull fresh base images / OS security updates / pip packages.
  - `run_dry_run`: set `true` (default) to trigger a live `--dry-run` job on Scrapy Cloud after deploy and confirm it writes `status: "dry_run"` to `research_reports`.
- Steps performed: native `linux/amd64` Docker build → smoke tests (`uname -m`, `node`, `cmd`, entry point, `--dry-run`, `scrapy crawl fetch`) → `shub image test/push/deploy` (without `-v`) → live Scrapy Cloud dry-run check.

### 2. Update Scrapy Cloud Models (`.github/workflows/update-models.yml`)

- Manual only (`workflow_dispatch`). Updates only the non-secret `CMD_MODELS` Project Setting via `GET` + `PATCH https://app.zyte.com/api/v2/projects/890284`, preserving all other settings (`COMMAND_CODE_API_KEY`, `MAUSBOT_MCP_URL`, `MAUSBOT_MCP_TOKEN`).
- Presets:
  - `default-deepseek-ember`: `deepseek/deepseek-v4.1-flash,meta/muse-ember-1.1`
  - `free-models`: `reflection/beam-contributor:free,stealth/glyph-cluster:free,recursive/flint-v1.1:free`
  - `custom`: comma-separated model IDs in `custom_models` (never put API keys or tokens in workflow inputs).
- CLI equivalent:

```bash
gh workflow run update-models.yml \
  -R manikpruthi/zyte-scrapy-cloud-researcher \
  -f preset=default-deepseek-ember
```

## Common Update Tasks

### Update `command-code` CLI (`cmd`)

- **Quickest (no edit):** Actions → **Build & Deploy to Scrapy Cloud** → set `command_code_version` (e.g. `1.101.0` or `latest`).
- **Permanent / pinned (recommended):** update `ARG COMMAND_CODE_VERSION=<version>` in `Dockerfile`, bump `version` in `setup.py`, commit, and push to `main`.

### Update Python packages or OS / Node / Python base images

1. Edit `requirements.txt` (Python dependencies) and/or `FROM` tags in `Dockerfile` (base images).
2. Bump `version` in `setup.py`.
3. Update `README.md` / `docs/MAINTENANCE.md` if behavior or pinned versions changed.
4. Commit and push to `main`. For unpinned OS security patches or transitive pip updates, run **Build & Deploy to Scrapy Cloud** with `no_cache=true`.

### Update worker or spider code

1. Edit `bin/research_worker.py` and/or `researcher/spiders/fetch.py` / `researcher/settings.py`.
2. Run syntax checks locally:
   ```bash
   python3 -m py_compile bin/research_worker.py researcher/spiders/fetch.py researcher/settings.py
   ```
3. Bump `version` in `setup.py` and update `README.md` / `docs/MAINTENANCE.md` if flags, settings, or behavior changed.
4. Commit and push to `main` (triggers build, smoke tests, deploy, and live `--dry-run` verification).

### Add or rotate secret Project Settings (`COMMAND_CODE_API_KEY`, `MAUSBOT_MCP_URL`, `MAUSBOT_MCP_TOKEN`)

Never commit secrets to this repo and never pass them as GitHub Actions `workflow_dispatch` inputs (inputs appear in public logs). Always `GET` existing settings first so no other keys are overwritten, then `PATCH`:

```bash
python3 - <<'PY'
import base64, getpass, json, urllib.request

project_id = "890284"
zyte_key = getpass.getpass("Zyte Scrapy Cloud API key: ").strip()
setting_name = input("Setting name (e.g. MAUSBOT_MCP_URL): ").strip()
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

## Critical Guardrails (Public Repo)

- **Never commit API keys or tokens.** Run a leak check before pushing.
- **Never pass `-v` or `--verbose` to `shub image deploy`:** verbose mode prints `project_settings` (including `COMMAND_CODE_API_KEY`) and `pull_auth_config` (including `SHUB_APIKEY`).
- **Never trigger `deploy.yml` on `pull_request`:** PRs from forks must not touch deploy workflows or secrets.
- **Never pass secrets in `workflow_dispatch` inputs:** inputs are visible in public Actions run history.

## Known Platform Quirks

- **Scrapy 2.20:** uses `async def start()` instead of `start_requests()` (already updated in `researcher/spiders/fetch.py`).
- **Settings API:** `python-scrapinghub`'s `project.settings.set()` (`POST https://storage.scrapinghub.com/projects/890284/settings`) returns HTTP `403` for this API key. Always use `GET` + `PATCH https://app.zyte.com/api/v2/projects/890284`.
- **Search discovery:** `https://html.duckduckgo.com/html/` returns HTTP `202` anti-bot challenges to Scrapy Cloud IPs, and `https://s.jina.ai/` returns HTTP `401` without a Jina key. Pass seed URLs in `--goal` or attach a search MCP tool. `https://r.jina.ai/<URL>` works unauthenticated.
- **MCP handoff timing:** `cmd` calls `hand_off_task` before exiting, while `bin/research_worker.py` writes to Scrapy Cloud Collections inside `finally:` *after* `cmd` exits. Callers receiving `hand_off_task` should retry HTTP `404` every 5 seconds for up to 60 seconds when reading Collections.
- **ARM builds (if building locally without CI):** V8 crashes under `qemu-x86_64` on 16 KB-page ARM hosts (e.g. Raspberry Pi 5), so `Dockerfile` exposes `ARG CMD_BUILD_PLATFORM=linux/amd64` (override to `linux/arm64` on ARM hosts). GitHub Actions runs on native `linux/amd64` and uses the default.
- **GitHub Actions `SHUB_APIKEY` rotation:** if you rotate the Zyte API key, update the repository secret via `gh secret set SHUB_APIKEY -R manikpruthi/zyte-scrapy-cloud-researcher`.
