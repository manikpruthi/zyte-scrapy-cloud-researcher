#!/usr/bin/env python
"""Autonomous research worker running Command Code CLI (cmd) on Zyte Scrapy Cloud."""

import argparse
import collections
import datetime as dt
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

WORKSPACE_DIR = Path("/tmp/research")
PAGES_DIR = WORKSPACE_DIR / "pages"
NOTES_FILE = WORKSPACE_DIR / "notes.md"
REPORT_FILE = Path("/tmp/final_report.md")
CMD_HOME_DIR = Path("/tmp/cmd-home")
MCP_FILE = WORKSPACE_DIR / ".mcp.json"

COLLECTION_TYPE = "s"
COLLECTION_NAME = "research_reports"
DEFAULT_MODELS = ["deepseek/deepseek-v4.1-flash", "meta/muse-ember-1.1"]
MAX_REPORT_BYTES = 900_000
HEARTBEAT_INTERVAL_S = 30


class _FallbackSettings:
    def get(self, key, default=None):
        return default

    def getlist(self, key, default=None):
        return list(default) if default is not None else []


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_settings():
    try:
        from sh_scrapy.utils import get_project_settings

        return get_project_settings()
    except Exception as exc:
        print(f"[worker] sh_scrapy settings unavailable ({type(exc).__name__}); using fallback", flush=True)
        return _FallbackSettings()


def _parse_models(raw):
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(m).strip() for m in raw if str(m).strip()]
    return [m.strip() for m in str(raw).split(",") if m.strip()]


def _read_cgroup_int(paths):
    for p in paths:
        try:
            text = Path(p).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if not text or text == "max":
            continue
        try:
            return int(text)
        except ValueError:
            continue
    return None


def _read_mem_mb():
    cur = _read_cgroup_int(
        [
            "/sys/fs/cgroup/memory.current",
            "/sys/fs/cgroup/memory/memory.usage_in_bytes",
        ]
    )
    peak = _read_cgroup_int(
        [
            "/sys/fs/cgroup/memory.peak",
            "/sys/fs/cgroup/memory/memory.max_usage_in_bytes",
        ]
    )
    limit = _read_cgroup_int(
        [
            "/sys/fs/cgroup/memory.max",
            "/sys/fs/cgroup/memory/memory.limit_in_bytes",
        ]
    )
    to_mb = lambda v: round(v / (1024 * 1024), 1) if v is not None else None
    limit_mb = to_mb(limit) if limit is not None and limit < (1 << 50) else None
    return to_mb(cur), to_mb(peak), limit_mb


def _read_report():
    if not REPORT_FILE.exists():
        return "", False
    data = REPORT_FILE.read_bytes()
    if not data:
        return "", False
    truncated = False
    if len(data) > MAX_REPORT_BYTES:
        data = data[:MAX_REPORT_BYTES]
        truncated = True
    return data.decode("utf-8", errors="replace"), truncated


def _build_prompt(
    topic: str,
    goal: str,
    job_key: str,
    safe_key: str,
    project_id: str,
    callback_bot: str,
    max_turns: int,
    mcp_configured: bool,
) -> str:
    lines = [
        "You are an autonomous research worker running inside a browserless Linux container with a strict 1 GB RAM limit and ~2.5 GB disk under /tmp.",
        "",
        f"Topic: {topic}",
        f"Goal: {goal}",
        f"Job ID: {job_key or 'local'}",
    ]
    if callback_bot:
        lines.append(f"Callback Bot: {callback_bot}")
    lines.extend(
        [
            f"Turn budget: {max_turns} turns. Finish well within this budget.",
            "",
            "Rules:",
            "- Browserless fetching ONLY. Do NOT use browsers, Playwright, or Chromium.",
            f"- Store all fetched pages and scratch notes under {WORKSPACE_DIR} (pages in {PAGES_DIR}, notes in {NOTES_FILE}).",
            '- To discover sources, run: curl -sL --max-time 30 "https://html.duckduckgo.com/html/?q=<url-encoded-query>" -o /tmp/research/pages/search_1.html and extract URLs with grep/python.',
            '- To read a webpage cleanly as Markdown, run: curl -sL --max-time 40 "https://r.jina.ai/<URL>" -o /tmp/research/pages/<name>.md',
            '- Or fetch multiple URLs with the local Scrapy spider (works from any dir): scrapy crawl fetch -a urls="https://url1,https://url2" -a outdir=/tmp/research/pages',
            "- Keep context and RAM small: inspect large files with head, sed, grep, or short python snippets; never cat entire huge files.",
            "- Gather and verify 3 to 8 strong, authoritative sources.",
            f"- Write the final cited Markdown report to {REPORT_FILE}. Include:",
            "  1. Title",
            "  2. Executive summary",
            "  3. Findings with inline [n] citations",
            "  4. A `## Sources` section listing numbered Markdown links/URLs matching [n]",
        ]
    )
    if mcp_configured:
        lines.extend(
            [
                "",
                "Final handoff (MCP):",
                "- After writing /tmp/final_report.md, inspect the schema of the `mausbot` MCP server's `hand_off_task` tool and call it with:",
                "  - summary (<= 1500 chars)",
                f"  - job_id: {job_key}",
                f"  - collection_key: {safe_key}",
                f"  - collection_name: {COLLECTION_NAME}",
                f"  - project_id: {project_id}",
                f"  - callback_bot: {callback_bot or ''}",
            ]
        )
    lines.extend(["", "When done, print a brief completion confirmation."])
    return "\n".join(lines)


def _persist_record(record: dict) -> None:
    job_key = os.environ.get("SHUB_JOBKEY", "")
    if not job_key:
        preview = {k: v for k, v in record.items() if k != "report"}
        preview["report_bytes"] = len((record.get("report") or "").encode("utf-8"))
        print(f"[worker] local run (no SHUB_JOBKEY); skipping collection write: {json.dumps(preview)}", flush=True)
        return

    from sh_scrapy.hsref import hsref

    last_exc = None
    for attempt, delay in enumerate((0, 2, 4, 8), start=1):
        if delay:
            time.sleep(delay)
        try:
            col = hsref.client.get_project(str(hsref.projectid)).collections.new_store(COLLECTION_NAME)
            col.set(record)
            print(
                f"[worker] persisted record key={record['_key']} collection={COLLECTION_NAME} "
                f"type={COLLECTION_TYPE} attempt={attempt}",
                flush=True,
            )
            return
        except Exception as exc:
            last_exc = exc
            print(
                f"[worker] collection persist attempt {attempt} failed: {type(exc).__name__}: {exc}",
                flush=True,
            )
    raise RuntimeError(f"Failed to persist collection record after retries: {last_exc}")


def _stream_reader(pipe, prefix: str, tail: collections.deque):
    try:
        for line in iter(pipe.readline, ""):
            cleaned = line.rstrip("\r\n")
            tail.append(cleaned)
            print(f"[{prefix}] {cleaned}", flush=True)
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Scrapy Cloud Command Code research worker")
    parser.add_argument("--topic", required=True, help="Research topic")
    parser.add_argument("--goal", required=True, help="Research goal / deliverable")
    parser.add_argument("--callback-bot", default="", help="Optional callback bot identifier")
    parser.add_argument("--max-turns", type=int, default=40, help="Max cmd turns per attempt")
    parser.add_argument("--models", default="", help="Comma-separated model override")
    parser.add_argument("--timeout-min", type=float, default=45.0, help="Wall-clock timeout per model (minutes)")
    parser.add_argument("--dry-run", action="store_true", help="Skip cmd and test settings/collection plumbing")
    return parser.parse_args(argv)


def main(argv=None):
    started_at = _utc_now()
    t0 = time.monotonic()

    args = _parse_args(argv)
    job_key = os.environ.get("SHUB_JOBKEY", "")
    safe_key = job_key.replace("/", "_") if job_key else "local_run"
    project_id = job_key.split("/")[0] if "/" in job_key else os.environ.get("SHUB_PROJECT_ID", "")

    print(
        f"[worker] start topic={args.topic!r} goal={args.goal!r} callback_bot={args.callback_bot!r} "
        f"max_turns={args.max_turns} timeout_min={args.timeout_min} dry_run={args.dry_run} "
        f"job_key={job_key or 'local'} safe_key={safe_key}",
        flush=True,
    )

    status = "error"
    exit_code = 1
    model_used = None
    models_tried = []
    error_text = None
    report_text = ""
    report_truncated = False
    mcp_configured = False
    mem_peak_seen = 0.0

    def update_mem_peak():
        nonlocal mem_peak_seen
        cur, peak, limit = _read_mem_mb()
        for val in (cur, peak):
            if val is not None and val > mem_peak_seen:
                mem_peak_seen = val
        return cur, peak, limit

    try:
        settings = _load_settings()
        cc_key = settings.get("COMMAND_CODE_API_KEY") or os.environ.get("COMMAND_CODE_API_KEY") or ""
        mausbot_url = (settings.get("MAUSBOT_MCP_URL") or os.environ.get("MAUSBOT_MCP_URL") or "").strip()
        mausbot_token = (settings.get("MAUSBOT_MCP_TOKEN") or os.environ.get("MAUSBOT_MCP_TOKEN") or "").strip()

        models = _parse_models(args.models)
        if not models:
            try:
                raw_models = settings.getlist("CMD_MODELS")
            except Exception:
                raw_models = []
            models = _parse_models(raw_models)
        if not models:
            models = list(DEFAULT_MODELS)

        print(f"[worker] COMMAND_CODE_API_KEY present={bool(cc_key)} len={len(cc_key)}", flush=True)
        print(f"[worker] MAUSBOT_MCP_URL set={bool(mausbot_url)}", flush=True)
        print(f"[worker] MAUSBOT_MCP_TOKEN set={bool(mausbot_token)}", flush=True)
        print(f"[worker] models={models}", flush=True)

        # Prepare workspace under /tmp
        PAGES_DIR.mkdir(parents=True, exist_ok=True)
        CMD_HOME_DIR.mkdir(parents=True, exist_ok=True)
        if REPORT_FILE.exists():
            REPORT_FILE.unlink()
        if not NOTES_FILE.exists():
            NOTES_FILE.write_text("", encoding="utf-8")

        # Configure optional MCP server
        if mausbot_url:
            server_cfg = {"type": "http", "url": mausbot_url}
            if mausbot_token:
                server_cfg["headers"] = {"Authorization": "Bearer ${MAUSBOT_MCP_TOKEN}"}
            MCP_FILE.write_text(
                json.dumps({"mcpServers": {"mausbot": server_cfg}}, indent=2) + "\n",
                encoding="utf-8",
            )
            mcp_configured = True
            print(f"[worker] wrote MCP config to {MCP_FILE}", flush=True)
        else:
            if MCP_FILE.exists():
                MCP_FILE.unlink()
            print("[worker] MAUSBOT_MCP_URL not set; skipping MCP setup", flush=True)

        update_mem_peak()

        if args.dry_run:
            status = "dry_run"
            exit_code = 0
            report_text = "# dry run\n"
            report_truncated = False
            print("[worker] dry-run enabled; skipping cmd execution", flush=True)
        elif not cc_key:
            status = "error"
            exit_code = 1
            error_text = "COMMAND_CODE_API_KEY is not configured in Scrapy Cloud Project Settings or environment."
            print(f"[worker] {error_text}", flush=True)
        else:
            child_env = dict(os.environ)
            child_env.pop("SHUB_JOBAUTH", None)
            child_env.pop("SHUB_SETTINGS", None)
            child_env.update(
                {
                    "COMMAND_CODE_API_KEY": cc_key,
                    "HOME": str(CMD_HOME_DIR),
                    "TMPDIR": "/tmp",
                    "NO_COLOR": "1",
                    "FORCE_COLOR": "0",
                    "TERM": "dumb",
                    "CI": "1",
                    "NODE_OPTIONS": "--max-old-space-size=512",
                    "SCRAPY_SETTINGS_MODULE": "researcher.settings",
                }
            )
            if mausbot_token:
                child_env["MAUSBOT_MCP_TOKEN"] = mausbot_token

            prompt = _build_prompt(
                topic=args.topic,
                goal=args.goal,
                job_key=job_key,
                safe_key=safe_key,
                project_id=project_id,
                callback_bot=args.callback_bot,
                max_turns=args.max_turns,
                mcp_configured=mcp_configured,
            )
            print("[worker] prompt:\n" + prompt + "\n[worker] --- end prompt ---", flush=True)

            timeout_s = max(10.0, float(args.timeout_min) * 60.0)
            last_tails = []

            for model in models:
                if REPORT_FILE.exists():
                    REPORT_FILE.unlink()

                cmd = [
                    "cmd",
                    "-p",
                    prompt,
                    "--trust",
                    "--yolo",
                    "--skip-onboarding",
                    "--verbose",
                    "--no-auto-update",
                    "--max-turns",
                    str(args.max_turns),
                    "-m",
                    model,
                ]
                print(f"[worker] launching cmd model={model} max_turns={args.max_turns}", flush=True)
                attempt_t0 = time.monotonic()
                out_tail = collections.deque(maxlen=200)
                err_tail = collections.deque(maxlen=200)

                proc = subprocess.Popen(
                    cmd,
                    cwd=str(WORKSPACE_DIR),
                    env=child_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    errors="replace",
                    bufsize=1,
                )

                t_out = threading.Thread(target=_stream_reader, args=(proc.stdout, "cmd:out", out_tail), daemon=True)
                t_err = threading.Thread(target=_stream_reader, args=(proc.stderr, "cmd:err", err_tail), daemon=True)
                t_out.start()
                t_err.start()

                stop_hb = threading.Event()

                def _heartbeat(active_model=model):
                    while not stop_hb.wait(HEARTBEAT_INTERVAL_S):
                        cur, _, limit = update_mem_peak()
                        elapsed = round(time.monotonic() - t0, 1)
                        print(
                            f"[heartbeat] elapsed={elapsed}s model={active_model} "
                            f"mem_current={cur}MB mem_peak={round(mem_peak_seen, 1)}MB mem_limit={limit}MB",
                            flush=True,
                        )

                t_hb = threading.Thread(target=_heartbeat, daemon=True)
                t_hb.start()

                timed_out = False
                deadline = attempt_t0 + timeout_s
                while proc.poll() is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        print(f"[worker] timeout reached ({args.timeout_min}m) for model={model}; terminating", flush=True)
                        proc.terminate()
                        try:
                            proc.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=5)
                        break
                    time.sleep(min(1.0, remaining))

                stop_hb.set()
                t_hb.join(timeout=2)
                t_out.join(timeout=5)
                t_err.join(timeout=5)
                update_mem_peak()

                rc = proc.returncode if proc.returncode is not None else -1
                attempt_s = round(time.monotonic() - attempt_t0, 2)
                models_tried.append({"model": model, "exit_code": rc, "seconds": attempt_s})
                print(f"[worker] attempt finished model={model} exit_code={rc} seconds={attempt_s}", flush=True)

                report_text, report_truncated = _read_report()
                model_used = model
                exit_code = rc

                combined_tail = (
                    [f"--- {model} stderr (last {len(err_tail)}) ---"]
                    + list(err_tail)[-100:]
                    + [f"--- {model} stdout (last {len(out_tail)}) ---"]
                    + list(out_tail)[-50:]
                )
                last_tails = combined_tail

                if timed_out:
                    status = "timeout"
                    error_text = f"cmd timed out after {args.timeout_min} min on model {model}\n" + "\n".join(combined_tail)
                    break

                if rc == 0 and report_text.strip():
                    status = "success"
                    error_text = None
                    break

                if rc == 8:
                    status = "max_turns"
                    error_text = f"cmd hit max-turns ({args.max_turns}) on model {model}\n" + "\n".join(combined_tail)
                    break

                print(
                    f"[worker] model={model} did not produce a successful report "
                    f"(rc={rc}, report_bytes={len(report_text.encode('utf-8'))}); checking fallback",
                    flush=True,
                )
                status = "failed"
                error_text = (
                    f"cmd exited with code {rc} (report_bytes={len(report_text.encode('utf-8'))}) on model {model}\n"
                    + "\n".join(combined_tail)
                )

            if status == "failed" and len(models_tried) > 1:
                error_text = (
                    f"All {len(models_tried)} models failed: {[m['model'] for m in models_tried]}\n"
                    + "\n".join(last_tails)
                )

    except Exception as exc:
        status = "error"
        exit_code = 1
        error_text = f"Unhandled worker exception: {type(exc).__name__}: {exc}"
        print(f"[worker] {error_text}", flush=True)
    finally:
        update_mem_peak()
        finished_at = _utc_now()
        duration_s = round(time.monotonic() - t0, 2)
        if not report_text and status not in ("dry_run",):
            report_text, report_truncated = _read_report()
        record = {
            "_key": safe_key,
            "status": status,
            "exit_code": exit_code,
            "topic": args.topic,
            "goal": args.goal,
            "callback_bot": args.callback_bot,
            "job_key": job_key,
            "model_used": model_used,
            "models_tried": models_tried,
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_s": duration_s,
            "mem_peak_mb": round(mem_peak_seen, 1),
            "mcp_configured": mcp_configured,
            "report": report_text,
            "report_truncated": report_truncated,
            "error": error_text,
        }
        try:
            _persist_record(record)
        except Exception as persist_exc:
            print(f"[worker] CRITICAL: persist failed: {persist_exc}", flush=True)
            if status in ("success", "dry_run"):
                status = "error"
                exit_code = 1

        print(f"RESULT status={status} key={safe_key} collection={COLLECTION_NAME}", flush=True)

    sys.exit(0 if status in ("success", "dry_run") else 1)


if __name__ == "__main__":
    main()
