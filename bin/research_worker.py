#!/usr/bin/env python
"""Multi-round disk-backed deep research worker running Command Code CLI (cmd) on Zyte Scrapy Cloud."""

import argparse
import collections
import datetime as dt
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

WORKSPACE_DIR = Path("/tmp/research")
PAGES_DIR = WORKSPACE_DIR / "pages"
FINDINGS_DIR = WORKSPACE_DIR / "findings"
INDEX_FILE = WORKSPACE_DIR / "url_index.json"
SOURCES_FILE = WORKSPACE_DIR / "sources.jsonl"
FRONTIER_FILE = WORKSPACE_DIR / "frontier.md"
DIGEST_FILE = WORKSPACE_DIR / "pages_digest.md"
PRIOR_FILE = WORKSPACE_DIR / "prior_context.md"
DONE_FILE = WORKSPACE_DIR / "DONE"
REPORT_FILE = Path("/tmp/final_report.md")

COLLECTION_TYPE = "s"
COLLECTION_NAME = "research_reports"
DEFAULT_MODELS = ["deepseek/deepseek-v4.1-flash", "meta/muse-ember-1.1"]
MAX_REPORT_BYTES = 900_000
MAX_DIGEST_CHARS = 65_000
MAX_DIGEST_PER_SOURCE = 1_800
HEARTBEAT_INTERVAL_S = 30
USER_AGENT = "ZyteResearchWorker/1.0"

DEPTH_PROFILES = {
    "quick": {"rounds": 1, "turns_per_round": 25, "synth_turns": 16, "timeout_min": 30.0, "target_sources": "3-6"},
    "standard": {"rounds": 2, "turns_per_round": 30, "synth_turns": 20, "timeout_min": 60.0, "target_sources": "6-12"},
    "deep": {"rounds": 4, "turns_per_round": 35, "synth_turns": 24, "timeout_min": 180.0, "target_sources": "12-25"},
    "exhaustive": {"rounds": 6, "turns_per_round": 40, "synth_turns": 28, "timeout_min": 360.0, "target_sources": "25-50+"},
}

TRACKING_PARAMS = {"fbclid", "gclid", "mc_cid", "mc_eid", "ref_src", "ref_url", "si"}


class _FallbackSettings:
    def get(self, key, default=None):
        return default

    def getlist(self, key, default=None):
        return list(default) if default is not None else []


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonicalize_url(url: str) -> str:
    raw = (url or "").strip().rstrip(".,);]>'\"")
    if not raw:
        return ""
    parsed = urllib.parse.urlsplit(raw)
    scheme = (parsed.scheme or "https").lower()
    netloc = (parsed.netloc or "").lower()
    if scheme == "http" and netloc.endswith(":80"):
        netloc = netloc[:-3]
    elif scheme == "https" and netloc.endswith(":443"):
        netloc = netloc[:-4]
    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    query_items = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    filtered = [
        (k, v)
        for k, v in query_items
        if k.lower() not in TRACKING_PARAMS and not k.lower().startswith("utm_")
    ]
    filtered.sort()
    query = urllib.parse.urlencode(filtered, doseq=True)
    return urllib.parse.urlunsplit((scheme, netloc, path, query, ""))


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


def _read_disk_free_mb() -> float:
    try:
        target = WORKSPACE_DIR if WORKSPACE_DIR.exists() else Path("/tmp")
        return round(shutil.disk_usage(target).free / (1024 * 1024), 1)
    except OSError:
        return -1.0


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


def _load_url_index() -> dict:
    if not INDEX_FILE.exists():
        return {}
    try:
        data = json.loads(INDEX_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _load_sources_list() -> list:
    by_url = {}
    if INDEX_FILE.exists():
        for canon, entry in _load_url_index().items():
            if isinstance(entry, dict):
                by_url[canon] = entry
    if SOURCES_FILE.exists():
        for line in SOURCES_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
                if isinstance(entry, dict) and entry.get("url"):
                    by_url[entry["url"]] = entry
            except Exception:
                continue
    return sorted(by_url.values(), key=lambda e: int(e.get("id", 0) or 0))


def _compact_sources_for_record(sources: list) -> list:
    out = []
    for s in sources[:200]:
        out.append(
            {
                "url": s.get("url", ""),
                "title": (s.get("title") or "")[:160],
                "http_code": s.get("http_code", 0),
                "status": s.get("status", ""),
            }
        )
    return out


def _workspace_artifact_counts():
    pages = len(list(PAGES_DIR.glob("*"))) if PAGES_DIR.exists() else 0
    findings = len(list(FINDINGS_DIR.glob("*.md"))) if FINDINGS_DIR.exists() else 0
    sources = len(_load_sources_list())
    return pages, findings, sources


def _compact_fetch_errors(sources: list):
    errors = []
    for s in sources:
        if s.get("status") == "ok":
            continue
        errors.append(
            {
                "url": s.get("url", ""),
                "http_code": s.get("http_code", 0),
                "status": s.get("status", ""),
                "error": (s.get("error") or "")[:200],
            }
        )
    return len(errors), errors[:25]


def _audit_citations(report_text: str, sources: list):
    fetched_ok = {_canonicalize_url(s.get("url", "")) for s in sources if s.get("status") == "ok" and s.get("url")}
    # Ignore URLs inside fenced code blocks and inline backticks (e.g. `https://mcp.zyte.com/v1/mcp`)
    cleaned = re.sub(r"```[\s\S]*?```", "", report_text or "")
    cleaned = re.sub(r"`[^`\n]+`", "", cleaned)
    cited_raw = re.findall(r"https?://[^\s\)\]>\"'`]+", cleaned)
    cited = set()
    for u in cited_raw:
        c = _canonicalize_url(u)
        if c:
            cited.add(c)
    verified = sorted(cited & fetched_ok)
    unfetched = sorted(cited - fetched_ok)[:25]
    return len(verified), unfetched


def _dedup_doc_key(canon_url: str) -> str:
    parsed = urllib.parse.urlsplit(canon_url)
    path = parsed.path
    if parsed.netloc == "docs.zyte.com" and path.endswith(".md"):
        path = path[:-3] + ".html"
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, ""))


def _normalize_citations(report_text: str, sources: list) -> str:
    """Deterministically renumber citations [1..K] and deduplicate/clean ## Sources."""
    if not report_text or not report_text.strip():
        return report_text

    # Locate last ## Sources / ## References heading
    heading_re = re.compile(r"^##\s+(?:Sources|References)\b[^\n]*$", re.IGNORECASE | re.MULTILINE)
    matches = list(heading_re.finditer(report_text))
    if not matches:
        return report_text
    last_m = matches[-1]
    body = report_text[: last_m.start()].rstrip()
    sources_sec = report_text[last_m.end() :]

    by_id = {}
    ok_urls = {}
    bad_urls = set()
    for s in sources:
        sid = s.get("id")
        cu = _canonicalize_url(s.get("url", ""))
        if not cu:
            continue
        if s.get("status") == "ok":
            ok_urls[cu] = (s.get("title") or cu).strip()
            if sid is not None:
                by_id[str(sid)] = (cu, (s.get("title") or cu).strip())
        else:
            bad_urls.add(cu)

    # Parse existing ## Sources entries: map old_num -> (canon_url, label)
    old_map = {}
    line_patterns = [
        re.compile(r"^\s*\[(\d+)\]\s+(.+?)\s+[—–-]+\s+(https?://\S+)\s*$"),
        re.compile(r"^\s*(\d+)\.\s+\[([^\]]+)\]\((https?://[^)\s]+)\)\s*$"),
        re.compile(r"^\s*\[(\d+)\]:\s*(https?://\S+)(?:\s+(.+))?$"),
        re.compile(r"^\s*\[(\d+)\]\s+\[([^\]]+)\]\((https?://[^)\s]+)\)\s*$"),
        re.compile(r"^\s*\[(\d+)\]\s+(https?://\S+)\s*$"),
    ]
    unnumbered_entries = []
    for line in sources_sec.splitlines():
        sline = line.strip()
        if not sline:
            continue
        matched = False
        for idx, pat in enumerate(line_patterns):
            m = pat.match(sline)
            if not m:
                continue
            matched = True
            old_num = m.group(1)
            if idx in (0, 1, 3):
                label, url = m.group(2).strip(), _canonicalize_url(m.group(3))
            elif idx == 2:
                url = _canonicalize_url(m.group(2))
                label = (m.group(3) or "").strip() or ok_urls.get(url) or url
            else:
                url = _canonicalize_url(m.group(2))
                label = ok_urls.get(url) or url
            if url and url not in bad_urls:
                # If duplicate old_num exists, keep the first valid entry in old_map and preserve extras
                if old_num not in old_map:
                    old_map[old_num] = (url, label)
                else:
                    unnumbered_entries.append((url, label))
            break
        if not matched:
            m_any = re.search(r"https?://[^\s\)\]>\"'`]+", sline)
            if m_any:
                url = _canonicalize_url(m_any.group(0))
                if url and url not in bad_urls:
                    unnumbered_entries.append((url, ok_urls.get(url) or url))

    # Build preferred URL per dedup_key (prefer .html over .md on docs.zyte.com)
    best_url_for_key = {}
    label_for_key = {}
    all_candidates = list(old_map.values()) + unnumbered_entries
    for url, label in all_candidates:
        dk = _dedup_doc_key(url)
        cur = best_url_for_key.get(dk)
        if cur is None or (cur.endswith(".md") and url.endswith(".html")):
            best_url_for_key[dk] = url
        if dk not in label_for_key or (label and label != url and label_for_key[dk] == best_url_for_key[dk]):
            clean_lbl = re.sub(r"\s*\((?:html|md|id)\s*(?:variant)?\)\s*$", "", label, flags=re.IGNORECASE).strip()
            label_for_key[dk] = clean_lbl or ok_urls.get(url) or url

    def _resolve_old_num(num_str: str):
        if num_str in old_map:
            return old_map[num_str]
        if num_str in by_id:
            return by_id[num_str]
        return None

    dk_to_new = {}
    ordered_keys = []

    def _assign_dk(dk: str, fallback_url: str, fallback_label: str) -> int:
        if dk in dk_to_new:
            return dk_to_new[dk]
        new_id = len(ordered_keys) + 1
        dk_to_new[dk] = new_id
        ordered_keys.append(dk)
        if dk not in best_url_for_key:
            best_url_for_key[dk] = fallback_url
        if dk not in label_for_key:
            label_for_key[dk] = fallback_label
        return new_id

    # Rewrite inline numeric citation brackets in body (ignore [text](url) and code blocks)
    cite_re = re.compile(r"\[(\d+(?:\s*[-–,]\s*\d+)*)\](?!\()")

    def _expand_group(raw_group: str):
        nums = []
        for part in raw_group.split(","):
            part = part.strip()
            m_rng = re.match(r"^(\d+)\s*[-–]\s*(\d+)$", part)
            if m_rng:
                a, b = int(m_rng.group(1)), int(m_rng.group(2))
                if 0 <= b - a <= 20:
                    nums.extend(str(x) for x in range(a, b + 1))
                else:
                    nums.extend([str(a), str(b)])
            elif part.isdigit():
                nums.append(part)
        return nums

    def _replace_cite(m):
        raw_nums = _expand_group(m.group(1))
        new_ids = []
        for rn in raw_nums:
            resolved = _resolve_old_num(rn)
            if not resolved:
                continue
            url, label = resolved
            if url in bad_urls:
                continue
            dk = _dedup_doc_key(url)
            nid = _assign_dk(dk, url, ok_urls.get(url) or label)
            if nid not in new_ids:
                new_ids.append(nid)
        if not new_ids:
            return ""
        new_ids.sort()
        return "[" + ", ".join(str(x) for x in new_ids) + "]"

    # Avoid mutating fenced code blocks
    segments = re.split(r"(```[\s\S]*?```)", body)
    for i in range(0, len(segments), 2):
        segments[i] = cite_re.sub(_replace_cite, segments[i])
        segments[i] = re.sub(r"[ \t]+\.", ".", segments[i])
        segments[i] = re.sub(r"[ \t]+,", ",", segments[i])
    new_body = "".join(segments).rstrip()

    # Append any valid sources from ## Sources not explicitly referenced inline
    for url, label in all_candidates:
        dk = _dedup_doc_key(url)
        _assign_dk(dk, url, label)

    source_lines = ["## Sources", ""]
    for idx, dk in enumerate(ordered_keys, start=1):
        url = best_url_for_key[dk]
        label = (label_for_key.get(dk) or ok_urls.get(url) or url).replace("[", "(").replace("]", ")")
        source_lines.append(f"{idx}. [{label}]({url})")

    return new_body + "\n\n" + "\n".join(source_lines).strip() + "\n"


def _build_pages_digest(sources: list) -> int:
    """Create a dynamic single-file digest covering ALL ok sources."""
    ok_sources = [s for s in sources if s.get("status") == "ok" and Path(s.get("file") or "").is_file()]
    sections = [
        "# Complete Fetched Source Index",
        "",
    ]
    for s in ok_sources:
        sections.append(f"- [{s.get('id', '?')}] {s.get('title') or s.get('url')} — {s.get('url')}")
    sections.extend(
        [
            "",
            "# Source Excerpts",
            "",
            "Compact excerpts scaled to cover every successfully fetched source. "
            "Spot-check a specific `File:` path only when you need exact code or quotes.",
            "",
        ]
    )
    index_len = sum(len(x) + 1 for x in sections)
    remaining_budget = max(15_000, MAX_DIGEST_CHARS - index_len)
    per_source = max(320, min(MAX_DIGEST_PER_SOURCE, remaining_budget // max(1, len(ok_sources))))
    total_len = index_len
    included = 0
    for s in ok_sources:
        fpath = Path(s.get("file") or "")
        try:
            raw = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        raw = re.sub(r"^<!--.*?-->\s*", "", raw, count=1, flags=re.DOTALL)
        excerpt = re.sub(r"\n{3,}", "\n\n", raw).strip()
        excerpt = re.sub(r"[ \t]{2,}", " ", excerpt)
        if len(excerpt) > per_source:
            excerpt = excerpt[:per_source].rstrip() + " ..."
        block = (
            f"## [{s.get('id', '?')}] {s.get('title') or s.get('url')}\n"
            f"- URL: {s.get('url')}\n"
            f"- File: {fpath}\n\n"
            f"{excerpt}\n\n"
        )
        if total_len + len(block) > MAX_DIGEST_CHARS + 2000:
            sections.append(f"_Digest budget reached; {len(ok_sources) - included} remaining files are in `{PAGES_DIR}`._\n")
            break
        sections.append(block)
        total_len += len(block)
        included += 1
    DIGEST_FILE.write_text("\n".join(sections), encoding="utf-8")
    print(f"[worker] built pages_digest.md sources={included}/{len(ok_sources)} per_source={per_source} chars={total_len}", flush=True)
    return included


def _assemble_fallback_report(topic: str, goal: str, sources: list, reason: str) -> str:
    parts = [
        f"# {topic}",
        "",
        f"> **Note:** Automated final synthesis did not complete ({reason}). "
        "Below is the raw compiled evidence extracted across research rounds so no work is lost.",
        "",
        f"**Original Goal:** {goal}",
        "",
    ]
    finding_files = sorted(FINDINGS_DIR.glob("*.md")) if FINDINGS_DIR.exists() else []
    if finding_files:
        parts.append("## Extracted Round Findings")
        parts.append("")
        for ff in finding_files:
            content = ff.read_text(encoding="utf-8", errors="replace").strip()
            if content:
                parts.append(f"### {ff.stem}")
                parts.append("")
                parts.append(content)
                parts.append("")
    elif DIGEST_FILE.exists():
        digest_content = DIGEST_FILE.read_text(encoding="utf-8", errors="replace").strip()
        if digest_content:
            parts.append("## Extracted Source Digests")
            parts.append("")
            parts.append(digest_content[:50_000])
            parts.append("")
    ok_sources = [s for s in sources if s.get("status") == "ok"]
    if ok_sources:
        parts.append("## Sources")
        parts.append("")
        for i, s in enumerate(ok_sources[:100], start=1):
            label = (s.get("title") or s.get("url") or "source").strip()
            parts.append(f"{i}. [{label}]({s['url']})")
    return "\n".join(parts).strip() + "\n"


def _seed_from_prior_job(seed_job: str, refetch_seed: bool) -> None:
    if not os.environ.get("SHUB_JOBKEY"):
        print(f"[worker] local run: cannot fetch --seed-job {seed_job}", flush=True)
        return
    safe = seed_job.strip().replace("/", "_")
    try:
        from sh_scrapy.hsref import hsref

        col = hsref.client.get_project(str(hsref.projectid)).collections.new_store(COLLECTION_NAME)
        prior = col.get(safe)
        if not prior:
            print(f"[worker] --seed-job {seed_job} ({safe}) not found in {COLLECTION_NAME}", flush=True)
            return
        if isinstance(prior, bytes):
            prior = json.loads(prior.decode("utf-8", errors="replace"))
        elif isinstance(prior, str):
            prior = json.loads(prior)
        prior_report = (prior.get("report") or "").strip()
        prior_lines = [
            f"# Prior Research Context (job {seed_job})",
            "",
            f"- Prior topic: {prior.get('topic', '')}",
            f"- Prior status: {prior.get('status', '')}",
            f"- Prior sources count: {prior.get('sources_count', len(prior.get('sources') or []))}",
            "",
            prior_report[:40_000],
        ]
        PRIOR_FILE.write_text("\n".join(prior_lines) + "\n", encoding="utf-8")
        seeded = 0
        if not refetch_seed:
            idx = _load_url_index()
            for s in prior.get("sources") or []:
                url = _canonicalize_url(s.get("url", ""))
                if not url or url in idx:
                    continue
                idx[url] = {
                    "id": len(idx) + 1,
                    "url": url,
                    "orig_url": s.get("url", url),
                    "title": (s.get("title") or "")[:160],
                    "status": s.get("status", "ok"),
                    "http_code": s.get("http_code", 200),
                    "file": "(from prior job)",
                    "chars": 0,
                    "truncated": False,
                    "round": 0,
                    "fetched_at": "",
                    "error": "",
                }
                seeded += 1
            if seeded:
                tmp = INDEX_FILE.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(idx, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                os.replace(tmp, INDEX_FILE)
        print(f"[worker] loaded --seed-job {seed_job}: prior_report_chars={len(prior_report)} seeded_urls={seeded}", flush=True)
    except Exception as exc:
        print(f"[worker] warning: failed to load --seed-job {seed_job}: {type(exc).__name__}: {exc}", flush=True)


def _persist_record(record: dict, label: str = "final") -> None:
    job_key = os.environ.get("SHUB_JOBKEY", "")
    if not job_key:
        preview = {k: v for k, v in record.items() if k not in ("report", "sources")}
        preview["report_bytes"] = len((record.get("report") or "").encode("utf-8"))
        preview["sources_len"] = len(record.get("sources") or [])
        print(f"[worker] local run (no SHUB_JOBKEY); skipping {label} collection write: {json.dumps(preview)}", flush=True)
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
                f"[worker] persisted {label} record key={record['_key']} status={record['status']} "
                f"collection={COLLECTION_NAME} type={COLLECTION_TYPE} attempt={attempt}",
                flush=True,
            )
            return
        except Exception as exc:
            last_exc = exc
            print(
                f"[worker] collection {label} persist attempt {attempt} failed: {type(exc).__name__}: {exc}",
                flush=True,
            )
    raise RuntimeError(f"Failed to persist {label} collection record after retries: {last_exc}")


def _send_mcp_handoff(
    mcp_url: str,
    mcp_token: str,
    record: dict,
    project_id: str,
) -> tuple:
    """Directly invoke MausBot's hand_off_task tool via HTTP JSON-RPC 2.0.

    Returns (ok: bool, info: str).
    """
    status = record["status"]
    job_key = record.get("job_key") or record["_key"]
    safe_key = record["_key"]
    topic = record.get("topic") or ""
    callback_bot = record.get("callback_bot") or ""
    report_text = record.get("report") or ""
    err_text = record.get("error") or ""

    if status in ("success", "partial"):
        summary = re.sub(r"\n{3,}", "\n\n", report_text.strip())[:1500]
        task_text = (
            f"Scrapy Cloud research job {job_key} finished with status={status}.\n"
            f"Topic: {topic}\n"
            f"1. Mark job {job_key} completed and cancel its 30-minute watchdog probe.\n"
            f"2. Fetch the full report from Scrapy Cloud Collections:\n"
            f"   GET https://storage.zyte.com/collections/{project_id}/s/{COLLECTION_NAME}/{safe_key}\n"
            f"3. Verify claims against the original goal (verified_urls={record.get('verified_urls_count', 0)}, "
            f"sources_fetched={record.get('sources_count', 0)}, report_truncated={record.get('report_truncated', False)}).\n"
            f"4. Present the verified report clearly to Manik."
        )
        context_text = json.dumps(
            {
                "job_id": job_key,
                "collection_key": safe_key,
                "collection_name": COLLECTION_NAME,
                "project_id": project_id,
                "status": status,
                "depth": record.get("depth"),
                "rounds_completed": record.get("rounds_completed"),
                "rounds_planned": record.get("rounds_planned"),
                "sources_count": record.get("sources_count"),
                "verified_urls_count": record.get("verified_urls_count"),
                "duration_s": record.get("duration_s"),
                "mem_peak_mb": record.get("mem_peak_mb"),
                "model_used": record.get("model_used"),
                "summary": summary,
            },
            indent=2,
        )
    else:
        task_text = (
            f"Scrapy Cloud research job {job_key} ended with status={status} (exit_code={record.get('exit_code')}).\n"
            f"Topic: {topic}\n"
            f"1. Mark job {job_key} completed and cancel its 30-minute watchdog probe.\n"
            f"2. Fetch the Collection record and logs:\n"
            f"   GET https://storage.zyte.com/collections/{project_id}/s/{COLLECTION_NAME}/{safe_key}\n"
            f"   GET https://storage.zyte.com/logs/{job_key}?format=text\n"
            f"3. Report the clear failure reason to Manik."
        )
        context_text = json.dumps(
            {
                "job_id": job_key,
                "collection_key": safe_key,
                "collection_name": COLLECTION_NAME,
                "project_id": project_id,
                "status": status,
                "exit_code": record.get("exit_code"),
                "duration_s": record.get("duration_s"),
                "mem_peak_mb": record.get("mem_peak_mb"),
                "model_used": record.get("model_used"),
                "error": err_text[:4000],
            },
            indent=2,
        )

    arguments = {
        "task": task_text[:8000],
        "from": "Zyte Scrapy Cloud Research Worker",
        "context": context_text[:16000],
    }
    if callback_bot:
        arguments["to_bot"] = callback_bot

    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "hand_off_task",
                "arguments": arguments,
            },
        }
    ).encode("utf-8")

    headers = {
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if mcp_token:
        headers["Authorization"] = f"Bearer {mcp_token}"

    last_info = ""
    for attempt, delay in enumerate((0, 2, 5, 10), start=1):
        if delay:
            time.sleep(delay)
        req = urllib.request.Request(mcp_url, data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read().decode("utf-8", errors="replace")[:500]
                is_err = '"isError":true' in body or '"isError": true' in body
                print(
                    f"[worker] handoff attempt={attempt} http={resp.status} is_error={is_err} body={body}",
                    flush=True,
                )
                return (not is_err), f"http={resp.status} is_error={is_err} body={body[:200]}"
        except urllib.error.HTTPError as exc:
            err_body = exc.read(500).decode("utf-8", errors="replace")
            last_info = f"http={exc.code} body={err_body[:200]}"
            print(f"[worker] handoff attempt={attempt} failed: {last_info}", flush=True)
            if 400 <= exc.code < 500:
                return False, last_info
        except Exception as exc:
            last_info = f"{type(exc).__name__}: {exc}"
            print(f"[worker] handoff attempt={attempt} failed: {last_info}", flush=True)
    return False, last_info


def _build_round_prompt(
    topic: str,
    goal: str,
    round_num: int,
    total_rounds: int,
    turns_budget: int,
    target_sources: str,
    has_github_token: bool,
) -> str:
    pages_n, findings_n, sources_n = _workspace_artifact_counts()
    finding_files = sorted(f.name for f in FINDINGS_DIR.glob("*.md")) if FINDINGS_DIR.exists() else []
    frontier_preview = ""
    if FRONTIER_FILE.exists():
        frontier_preview = FRONTIER_FILE.read_text(encoding="utf-8", errors="replace").strip()[:2500]
    prior_note = (
        f"- Prior job context is available at `{PRIOR_FILE}` (and its URLs are already seeded in `{INDEX_FILE}` so you will not re-scrape them)."
        if PRIOR_FILE.exists()
        else "- No prior job context."
    )
    gh_note = (
        "- `GITHUB_TOKEN` is available in your env (authenticated GitHub REST API rate limits apply)."
        if has_github_token
        else "- `GITHUB_TOKEN` is NOT set (unauthenticated GitHub Search API is heavily rate-limited to 10 req/min). Prefer `research_fetch.py` on `github.com/<owner>/<repo>` URLs and `raw.githubusercontent.com` URLs over spamming `api.github.com/search`."
    )
    lines = [
        f"You are executing EXTRACTION ROUND {round_num} of {total_rounds} for an autonomous deep research job (browserless Linux, 1 GB RAM, 2.5 GB disk under /tmp).",
        "",
        f"Topic: {topic}",
        f"Goal: {goal}",
        f"Target breadth for full job: {target_sources} authoritative sources.",
        f"Turn budget for this round: {turns_budget} turns. (A dedicated offline synthesis round runs after extraction, so focus on thorough extraction and saving structured notes to disk.)",
        "",
        "Current workspace state:",
        f"- Cached pages in `{PAGES_DIR}`: {pages_n}",
        f"- Indexed URLs in `{INDEX_FILE}` / `{SOURCES_FILE}`: {sources_n}",
        f"- Existing findings files: {finding_files or 'none yet'}",
        prior_note,
        gh_note,
    ]
    if frontier_preview:
        lines.extend(["", "Open frontier from previous round:", frontier_preview])
    lines.extend(
        [
            "",
            "Mandatory workflow (follow strictly):",
            f"1. **Batch fetch with `research_fetch.py`:** Put 4-10 candidate URLs into `/tmp/research/batch_r{round_num}.txt` (one per line) and run:",
            f"   `research_fetch.py --urls-file /tmp/research/batch_r{round_num}.txt --round {round_num}`",
            "   - `research_fetch.py` automatically deduplicates URLs against `url_index.json`, paces `api.github.com` requests and waits out rate-limit resets when possible, falls back to HTML metadata if the GitHub API is rate-limited, formats GitHub search JSON cleanly, and uses Jina Reader with HTML fallback.",
            "   - Prioritize high-signal, actively used repositories and official docs. Skip 0-star student homework, coding-challenge submissions, basic tutorials, and NEVER include `manikpruthi/zyte-scrapy-cloud-researcher` (this worker itself).",
            "   - Do NOT loop `curl` one URL per turn. Do NOT retry 403/429/404 URLs. Avoid DuckDuckGo HTML (often returns HTTP 202).",
            "   - For multi-page static HTML crawling you may also use: `scrapy crawl fetch -a urls_file=/tmp/research/batch_r{0}.txt -a outdir=/tmp/research/pages`.".format(round_num),
            "2. **Read smartly to save context & RAM:** Inspect fetched files with `head`, `rg`, `sed`, or short Python snippets; never `cat` entire huge files.",
            f"3. **Save structured evidence:** Before your turns run out, write/update `{FINDINGS_DIR}/round_{round_num}.md` with concrete extracted facts, metrics, repo names, star counts, techniques, quotes, and exact source URLs (including `[id]` from `sources.jsonl`).",
            f"4. **Update frontier:** Update `{FRONTIER_FILE}` with unanswered questions, gaps, and specific next candidate URLs for Round {round_num + 1}.",
            f"5. **Early stop:** If `{FINDINGS_DIR}` already thoroughly answers the goal with strong verified sources, create `{DONE_FILE}` with a 1-2 line summary explaining why extraction is complete.",
            "",
            "Do NOT write `/tmp/final_report.md` in this round unless Round {0} is the final step; the dedicated synthesis pass handles final formatting. Print a concise round summary when finished.".format(total_rounds),
        ]
    )
    return "\n".join(lines)


def _build_synthesis_prompt(topic: str, goal: str, has_prior: bool, has_digest: bool) -> str:
    pages_n, findings_n, sources_n = _workspace_artifact_counts()
    finding_files = sorted(str(f) for f in FINDINGS_DIR.glob("*.md")) if FINDINGS_DIR.exists() else []
    lines = [
        "You are executing the CURATED SYNTHESIS & WRITING PASS (Stage B1). Write a publication-ready Markdown report directly for a human reader.",
        "",
        f"Topic: {topic}",
        f"Goal: {goal}",
        "",
        "Strict rules:",
        "- **OFFLINE ONLY:** Do NOT run `curl`, `research_fetch.py`, `scrapy`, or any network request.",
        f"- All gathered research is on disk: {sources_n} indexed URLs in `{SOURCES_FILE}`, {findings_n} findings files ({finding_files}), and {pages_n} cached pages in `{PAGES_DIR}`.",
    ]
    if has_prior:
        lines.append(f"- Prior job context is at `{PRIOR_FILE}`.")
    if has_digest:
        lines.append(f"- A pre-built digest covering ALL fetched sources is at `{DIGEST_FILE}` — read it FIRST in a single call instead of scanning individual raw pages!")
    lines.extend(
        [
            f"- **Fast start (turns 1–2):** Read `{DIGEST_FILE}` (if present) and `{FINDINGS_DIR}/*.md` (if non-empty). Spot-check `{PAGES_DIR}/*.md` with `rg`/`head`/`sed` ONLY to verify exact quotes, star counts, or code patterns.",
            "- **Write real, readable prose — NOT telegraphic shorthand or raw note dumps.** Every finding should explain clearly *what it does*, *why it is clever*, and *how to apply it* in complete sentences.",
            "- **Signal over noise:** EXCLUDE 0-star student homework, coding challenges, trivial tutorials, unrelated projects, and dead 404/archived repos from the main sections. Mention notable removed or relocated repos briefly inside `## Gaps & Limitations` only.",
            "- **No self-reference:** NEVER cite `manikpruthi/zyte-scrapy-cloud-researcher` (this worker's own repo) as an external example.",
            "- **Clean sequential citations:** Cite ONLY real `200 OK` URLs from `sources.jsonl` (or `prior_context.md`). Renumber inline citations cleanly `[1]`, `[2]`, ... with each number mapping to ONE unique URL in `## Sources` (no duplicate numbers, no 404 URLs, no duplicate `.html`/`.md` pairs).",
            f"- Write the complete formatted Markdown report to `{REPORT_FILE}` with this structure:",
            "  1. `# <Clear Title>`",
            "  2. `## Executive Summary` (3–5 crisp sentences summarizing the key takeaways)",
            "  3. `## Top Standout Findings` (the 5–8 strongest discoveries with concrete takeaways + a scannable comparison table)",
            "  4. Clean thematic deep-dive sections with clickable links `[name](url)` and concise code/config snippets where illuminating",
            "  5. `## Gaps & Limitations` (honest, concise bullets on 404s, relocations, rate limits, or unverified claims — no internal scratch tags like `[round 6 notes]`)",
            "  6. `## Sources` (numbered Markdown list `1. [Title](URL)` matching inline `[n]` citations)",
            "- Finish cleanly with a short confirmation once `/tmp/final_report.md` is written.",
        ]
    )
    return "\n".join(lines)


def _build_polish_prompt(topic: str, goal: str) -> str:
    return "\n".join(
        [
            "You are executing the EDITORIAL POLISH PASS (Stage B2). **OFFLINE ONLY** — do NOT run network commands.",
            "",
            f"Topic: {topic}",
            f"Goal: {goal}",
            "",
            f"Read `{REPORT_FILE}` completely, then edit/rewrite `{REPORT_FILE}` in place to make it truly publication-ready:",
            "1. Expand any terse/telegraphic fragments or dense note-walls into clear, readable prose and scannable Markdown tables with clean spacing.",
            "2. Ensure `## Executive Summary` and `## Top Standout Findings` immediately give actionable value before deep dives.",
            "3. Remove any leftover 0-star student homework/coding-test fluff, unrelated repos, internal scratch artifacts (e.g. `[round 6 notes]`, `404 via jina`), or self-references to `zyte-scrapy-cloud-researcher`.",
            "4. Keep all verified facts, numbers, star counts, code snippets, and working URLs intact — NEVER invent new URLs or numbers.",
            "5. Ensure every heading, Markdown link `[text](url)`, table, and `## Sources` entry is cleanly formatted.",
            "Finish immediately with a 1-line confirmation once `/tmp/final_report.md` is updated.",
        ]
    )


_QUIET_EVENTS = {
    "run_start",
    "run_end",
    "turn_start",
    "turn_end",
    "message_start",
    "message_end",
    "message_update",
    "model_request_start",
    "model_request_end",
    "model_trace",
    "thinking_start",
    "thinking_end",
    "tool_queued",
    "tool_update",
    "tool_completed",
    "assistant_text",
    "text_delta",
    "token",
    "reasoning_delta",
    "thinking_delta",
}


def _extract_tool_preview(ev: dict) -> str:
    for key in ("description", "command", "path", "file_path", "label", "summary"):
        val = ev.get(key)
        if val:
            return re.sub(r"\s+", " ", str(val)).strip()[:160]
    for container_key in ("input", "args", "params"):
        val = ev.get(container_key)
        if isinstance(val, dict):
            for k in ("command", "cmd", "path", "file_path", "pattern", "query", "url"):
                if val.get(k):
                    return re.sub(r"\s+", " ", str(val[k])).strip()[:160]
            return re.sub(r"\s+", " ", json.dumps(val)).strip()[:140]
        if isinstance(val, str) and val.strip():
            return re.sub(r"\s+", " ", val).strip()[:160]
    return ""


def _format_ndjson_event(obj: dict, turn_counter: list) -> str:
    ev = obj.get("event")
    if not isinstance(ev, dict):
        return ""
    etype = str(ev.get("type") or "")
    if etype == "turn_start":
        turn_counter[0] += 1
        return ""
    if etype in _QUIET_EVENTS:
        return ""
    tool = str(ev.get("toolName") or ev.get("tool") or "")
    desc = _extract_tool_preview(ev)
    if etype in ("tool_running", "tool_start", "tool_call"):
        if tool and desc:
            return f"{tool}: {desc}"
        return tool or desc or etype
    parts = [p for p in (etype, tool, desc) if p]
    return " ".join(parts)


def _run_cmd_phase(
    phase_label: str,
    model: str,
    prompt: str,
    max_turns: int,
    deadline_mono: float,
    base_child_env: dict,
    cancelled_event: threading.Event,
    t0: float,
    update_mem_peak,
    mem_peak_ref: list,
    active_proc_ref: list,
) -> dict:
    cmd_home = Path(f"/tmp/cmd-home-{phase_label}-{int(time.time() * 1000)}")
    cmd_home.mkdir(parents=True, exist_ok=True)
    child_env = dict(base_child_env)
    child_env["HOME"] = str(cmd_home)

    cmd = [
        "cmd",
        "-p",
        prompt,
        "--no-session",
        "--output-format",
        "json",
        "--trust",
        "--yolo",
        "--skip-onboarding",
        "--no-auto-update",
        "--max-turns",
        str(max_turns),
        "-m",
        model,
    ]
    print(f"[worker] launching {phase_label} model={model} max_turns={max_turns}", flush=True)
    attempt_t0 = time.monotonic()
    err_tail = collections.deque(maxlen=120)
    raw_out_tail = collections.deque(maxlen=60)
    result_frame = {}
    turn_counter = [0]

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
    active_proc_ref[0] = proc

    def _out_reader():
        try:
            for line in iter(proc.stdout.readline, ""):
                s = line.rstrip("\r\n")
                if not s:
                    continue
                if s.startswith("{"):
                    try:
                        obj = json.loads(s)
                        otype = obj.get("type")
                        if otype == "event":
                            msg = _format_ndjson_event(obj, turn_counter)
                            if msg:
                                print(f"[{phase_label} t{turn_counter[0]:02d}] {msg}", flush=True)
                            continue
                        if otype == "result":
                            result_frame.update(obj)
                            print(
                                f"[{phase_label}:result] subtype={obj.get('subtype')} "
                                f"stopReason={obj.get('stopReason')} durationMs={obj.get('durationMs')} "
                                f"error={str(obj.get('error') or '')[:200]}",
                                flush=True,
                            )
                            continue
                    except Exception:
                        pass
                raw_out_tail.append(s[:300])
                print(f"[{phase_label}:out] {s[:300]}", flush=True)
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass

    def _err_reader():
        try:
            for line in iter(proc.stderr.readline, ""):
                s = line.rstrip("\r\n")
                if not s:
                    continue
                err_tail.append(s[:300])
                print(f"[{phase_label}:err] {s[:300]}", flush=True)
        finally:
            try:
                proc.stderr.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_out_reader, daemon=True)
    t_err = threading.Thread(target=_err_reader, daemon=True)
    t_out.start()
    t_err.start()

    stop_hb = threading.Event()

    def _heartbeat():
        while not stop_hb.wait(HEARTBEAT_INTERVAL_S):
            cur, _, limit = update_mem_peak()
            elapsed = round(time.monotonic() - t0, 1)
            disk_mb = _read_disk_free_mb()
            print(
                f"[heartbeat] elapsed={elapsed}s phase={phase_label} model={model} "
                f"mem_current={cur}MB mem_peak={round(mem_peak_ref[0], 1)}MB mem_limit={limit}MB "
                f"disk_free={disk_mb}MB",
                flush=True,
            )

    t_hb = threading.Thread(target=_heartbeat, daemon=True)
    t_hb.start()

    timed_out = False
    cancelled = False
    while proc.poll() is None:
        if cancelled_event.is_set():
            cancelled = True
            print(f"[worker] cancel signal received during {phase_label}; terminating cmd", flush=True)
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            break
        remaining = deadline_mono - time.monotonic()
        if remaining <= 0:
            timed_out = True
            print(f"[worker] deadline reached during {phase_label}; terminating cmd", flush=True)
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
    active_proc_ref[0] = None
    update_mem_peak()
    shutil.rmtree(cmd_home, ignore_errors=True)

    rc = proc.returncode if proc.returncode is not None else -1
    seconds = round(time.monotonic() - attempt_t0, 2)
    print(f"[worker] finished {phase_label} model={model} exit_code={rc} seconds={seconds} turns={turn_counter[0]}", flush=True)
    return {
        "phase": phase_label,
        "model": model,
        "exit_code": rc,
        "seconds": seconds,
        "timed_out": timed_out,
        "cancelled": cancelled,
        "subtype": result_frame.get("subtype"),
        "stop_reason": result_frame.get("stopReason"),
        "error": result_frame.get("error"),
        "stderr_tail": list(err_tail),
        "stdout_tail": list(raw_out_tail),
    }


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Multi-round Scrapy Cloud Command Code deep research worker")
    parser.add_argument("--topic", required=True, help="Research topic")
    parser.add_argument("--goal", required=True, help="Research goal / deliverable")
    parser.add_argument("--depth", choices=tuple(DEPTH_PROFILES.keys()), default="standard", help="Research depth preset")
    parser.add_argument("--rounds", type=int, default=0, help="Override number of extraction rounds")
    parser.add_argument("--turns-per-round", type=int, default=0, help="Override turns per extraction round")
    parser.add_argument("--synth-turns", type=int, default=0, help="Override turns for offline synthesis pass")
    parser.add_argument("--max-turns", type=int, default=0, help="Backward-compatible turn override")
    parser.add_argument("--timeout-min", type=float, default=0.0, help="Override total job wall-clock timeout (minutes)")
    parser.add_argument("--callback-bot", default="", help="Optional callback bot name for MCP hand_off_task")
    parser.add_argument("--models", default="", help="Comma-separated model override for extraction rounds")
    parser.add_argument("--synth-models", default="", help="Comma-separated model override for synthesis/polish passes")
    parser.add_argument("--seed-job", default="", help="Prior Scrapy Cloud job ID (e.g. 890284/2/3) to build upon")
    parser.add_argument("--refetch-seed", action="store_true", help="Allow re-fetching URLs from --seed-job")
    parser.add_argument("--no-handoff", action="store_true", help="Skip MCP hand_off_task call")
    parser.add_argument("--dry-run", action="store_true", help="Skip cmd and test settings/collection plumbing")
    return parser.parse_args(argv)


def main(argv=None):
    started_at = _utc_now()
    t0 = time.monotonic()

    args = _parse_args(argv)
    profile = DEPTH_PROFILES[args.depth]
    rounds_planned = args.rounds if args.rounds > 0 else profile["rounds"]
    synth_turns = args.synth_turns if args.synth_turns > 0 else profile["synth_turns"]
    if args.turns_per_round > 0:
        turns_per_round = args.turns_per_round
    elif args.max_turns > 0:
        turns_per_round = max(12, args.max_turns - synth_turns) if rounds_planned == 1 else args.max_turns
    else:
        turns_per_round = profile["turns_per_round"]
    timeout_min = args.timeout_min if args.timeout_min > 0 else profile["timeout_min"]
    timeout_s = max(60.0, float(timeout_min) * 60.0)
    synth_reserve_s = min(900.0, max(300.0, timeout_s * 0.15))
    if timeout_s <= synth_reserve_s:
        synth_reserve_s = timeout_s * 0.25

    job_key = os.environ.get("SHUB_JOBKEY", "")
    safe_key = job_key.replace("/", "_") if job_key else "local_run"
    project_id = job_key.split("/")[0] if "/" in job_key else os.environ.get("SHUB_PROJECT_ID", "890284")

    print(
        f"[worker] start topic={args.topic!r} depth={args.depth} rounds={rounds_planned} "
        f"turns_per_round={turns_per_round} synth_turns={synth_turns} timeout_min={timeout_min} "
        f"callback_bot={args.callback_bot!r} seed_job={args.seed_job!r} dry_run={args.dry_run} "
        f"job_key={job_key or 'local'} safe_key={safe_key}",
        flush=True,
    )

    cancelled_event = threading.Event()
    active_proc_ref = [None]

    def _on_signal(signum, _frame):
        print(f"[worker] received signal {signum}; initiating graceful shutdown", flush=True)
        cancelled_event.set()
        proc = active_proc_ref[0]
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    try:
        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)
    except Exception:
        pass

    status = "error"
    exit_code = 1
    model_used = None
    models_tried = []
    error_text = None
    report_text = ""
    report_truncated = False
    rounds_completed = 0
    stop_reason_note = ""
    mcp_configured = False
    handoff_sent = False
    handoff_info = ""
    mausbot_url = ""
    mausbot_token = ""
    mem_peak_ref = [0.0]

    def update_mem_peak():
        cur, peak, limit = _read_mem_mb()
        for val in (cur, peak):
            if val is not None and val > mem_peak_ref[0]:
                mem_peak_ref[0] = val
        return cur, peak, limit

    def build_record(cur_status: str, cur_report: str = "", cur_truncated: bool = False, cur_err=None):
        sources = _load_sources_list()
        verified_n, unfetched_urls = _audit_citations(cur_report, sources) if cur_report else (0, [])
        fetch_errors_n, fetch_errors_list = _compact_fetch_errors(sources)
        now_utc = _utc_now()
        return {
            "_key": safe_key,
            "status": cur_status,
            "exit_code": exit_code,
            "topic": args.topic,
            "goal": args.goal,
            "depth": args.depth,
            "rounds_planned": rounds_planned,
            "rounds_completed": rounds_completed,
            "callback_bot": args.callback_bot,
            "job_key": job_key,
            "seed_job": args.seed_job,
            "model_used": model_used,
            "models_tried": models_tried,
            "started_at": started_at,
            "updated_at": now_utc,
            "finished_at": now_utc,
            "duration_s": round(time.monotonic() - t0, 2),
            "mem_peak_mb": round(mem_peak_ref[0], 1),
            "disk_free_mb": _read_disk_free_mb(),
            "mcp_configured": mcp_configured,
            "handoff_sent": handoff_sent,
            "handoff_info": handoff_info,
            "sources_count": len(sources),
            "verified_urls_count": verified_n,
            "unfetched_urls_in_report": unfetched_urls,
            "fetch_errors_count": fetch_errors_n,
            "fetch_errors": fetch_errors_list,
            "sources": _compact_sources_for_record(sources),
            "report": cur_report,
            "report_truncated": cur_truncated,
            "error": cur_err,
        }

    try:
        settings = _load_settings()
        cc_key = settings.get("COMMAND_CODE_API_KEY") or os.environ.get("COMMAND_CODE_API_KEY") or ""
        mausbot_url = (settings.get("MAUSBOT_MCP_URL") or os.environ.get("MAUSBOT_MCP_URL") or "").strip()
        mausbot_token = (settings.get("MAUSBOT_MCP_TOKEN") or os.environ.get("MAUSBOT_MCP_TOKEN") or "").strip()
        github_token = (settings.get("GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
        mcp_configured = bool(mausbot_url)

        models = _parse_models(args.models)
        if not models:
            try:
                raw_models = settings.getlist("CMD_MODELS")
            except Exception:
                raw_models = []
            models = _parse_models(raw_models)
        if not models:
            models = list(DEFAULT_MODELS)

        synth_models = _parse_models(args.synth_models)
        if not synth_models:
            try:
                raw_synth = settings.getlist("CMD_SYNTH_MODELS")
            except Exception:
                raw_synth = []
            synth_models = _parse_models(raw_synth)
        if not synth_models:
            synth_models = list(models)

        rate_wait_map = {"quick": 60, "standard": 120, "deep": 1800, "exhaustive": 3700}
        max_rate_wait = int(min(rate_wait_map.get(args.depth, 120), max(60.0, timeout_s - synth_reserve_s)))

        print(f"[worker] COMMAND_CODE_API_KEY present={bool(cc_key)} len={len(cc_key)}", flush=True)
        print(f"[worker] GITHUB_TOKEN present={bool(github_token)} len={len(github_token)}", flush=True)
        print(f"[worker] MAUSBOT_MCP_URL set={bool(mausbot_url)}", flush=True)
        print(f"[worker] MAUSBOT_MCP_TOKEN set={bool(mausbot_token)}", flush=True)
        print(f"[worker] models={models}", flush=True)
        print(f"[worker] synth_models={synth_models}", flush=True)
        print(f"[worker] max_rate_wait_s={max_rate_wait}", flush=True)

        # Clean workspace for fresh run
        for p in (REPORT_FILE, DONE_FILE):
            if p.exists():
                p.unlink()
        PAGES_DIR.mkdir(parents=True, exist_ok=True)
        FINDINGS_DIR.mkdir(parents=True, exist_ok=True)
        for stale in (INDEX_FILE, SOURCES_FILE, FRONTIER_FILE, DIGEST_FILE, PRIOR_FILE):
            if stale.exists():
                stale.unlink()
        for f in list(PAGES_DIR.glob("*")) + list(FINDINGS_DIR.glob("*")):
            try:
                if f.is_file():
                    f.unlink()
            except OSError:
                pass

        if args.seed_job:
            _seed_from_prior_job(args.seed_job, args.refetch_seed)

        update_mem_peak()

        if args.dry_run:
            status = "dry_run"
            exit_code = 0
            report_text = "# dry run\n"
            print("[worker] dry-run enabled; skipping cmd execution", flush=True)
        elif not cc_key:
            status = "error"
            exit_code = 1
            error_text = "COMMAND_CODE_API_KEY is not configured in Scrapy Cloud Project Settings or environment."
            print(f"[worker] {error_text}", flush=True)
        else:
            # Build sanitized child env (strip Zyte & MausBot secrets!)
            base_child_env = dict(os.environ)
            for strip_key in ("SHUB_JOBAUTH", "SHUB_SETTINGS", "MAUSBOT_MCP_URL", "MAUSBOT_MCP_TOKEN"):
                base_child_env.pop(strip_key, None)
            base_child_env.update(
                {
                    "COMMAND_CODE_API_KEY": cc_key,
                    "TMPDIR": "/tmp",
                    "NO_COLOR": "1",
                    "FORCE_COLOR": "0",
                    "TERM": "dumb",
                    "CI": "1",
                    "NODE_OPTIONS": "--max-old-space-size=512",
                    "SCRAPY_SETTINGS_MODULE": "researcher.settings",
                    "RESEARCH_MAX_RATE_WAIT": str(max_rate_wait),
                }
            )
            if github_token:
                base_child_env["GITHUB_TOKEN"] = github_token

            overall_deadline = t0 + timeout_s
            extract_deadline = overall_deadline - synth_reserve_s
            active_model_idx = 0
            round_cut_short = False
            all_rounds_failed = False

            # Initial Round-0 checkpoint so early polls find an in_progress record instead of 404
            try:
                _persist_record(build_record("in_progress", "", False, None), label="checkpoint-start")
            except Exception as ck_exc:
                print(f"[worker] warning: start checkpoint persist failed: {ck_exc}", flush=True)

            # === Stage A: Iterative Extraction Rounds ===
            for r in range(1, rounds_planned + 1):
                if cancelled_event.is_set():
                    stop_reason_note = "cancelled"
                    break
                if DONE_FILE.exists():
                    print(f"[worker] DONE marker present before round {r}; moving to synthesis", flush=True)
                    break
                remaining_for_extract = extract_deadline - time.monotonic()
                if r > 1 and remaining_for_extract <= 60.0:
                    print(f"[worker] extraction time budget exhausted before round {r}; moving to synthesis", flush=True)
                    round_cut_short = True
                    stop_reason_note = "time_budget_cutoff"
                    break

                round_deadline = max(time.monotonic() + 60.0, extract_deadline)
                prompt = _build_round_prompt(
                    topic=args.topic,
                    goal=args.goal,
                    round_num=r,
                    total_rounds=rounds_planned,
                    turns_budget=turns_per_round,
                    target_sources=profile["target_sources"],
                    has_github_token=bool(github_token),
                )

                pages_before, findings_before, sources_before = _workspace_artifact_counts()
                round_ok = False
                last_res = None

                while active_model_idx < len(models):
                    m = models[active_model_idx]
                    res = _run_cmd_phase(
                        phase_label=f"r{r}/{rounds_planned}",
                        model=m,
                        prompt=prompt,
                        max_turns=turns_per_round,
                        deadline_mono=round_deadline,
                        base_child_env=base_child_env,
                        cancelled_event=cancelled_event,
                        t0=t0,
                        update_mem_peak=update_mem_peak,
                        mem_peak_ref=mem_peak_ref,
                        active_proc_ref=active_proc_ref,
                    )
                    last_res = res
                    models_tried.append(
                        {
                            "phase": res["phase"],
                            "model": m,
                            "exit_code": res["exit_code"],
                            "seconds": res["seconds"],
                            "subtype": res["subtype"],
                        }
                    )
                    model_used = m
                    exit_code = res["exit_code"]

                    if res["cancelled"]:
                        stop_reason_note = "cancelled"
                        break
                    if res["timed_out"]:
                        round_cut_short = True
                        stop_reason_note = "time_budget_cutoff"
                        break

                    pages_after, findings_after, sources_after = _workspace_artifact_counts()
                    made_progress = (
                        pages_after > pages_before
                        or findings_after > findings_before
                        or sources_after > sources_before
                        or DONE_FILE.exists()
                    )

                    if res["exit_code"] == 0:
                        round_ok = True
                        break
                    if res["exit_code"] == 8 and made_progress:
                        print(f"[worker] round {r} hit max-turns (8) with new disk artifacts; keeping progress", flush=True)
                        round_ok = True
                        round_cut_short = True
                        if not stop_reason_note:
                            stop_reason_note = "round_max_turns"
                        break

                    print(
                        f"[worker] round {r} failed on model={m} (rc={res['exit_code']}, progress={made_progress}); trying fallback",
                        flush=True,
                    )
                    active_model_idx += 1

                if cancelled_event.is_set():
                    break
                if round_ok:
                    rounds_completed = r
                    try:
                        _persist_record(build_record("in_progress", "", False, None), label=f"checkpoint-r{r}")
                    except Exception as ck_exc:
                        print(f"[worker] warning: checkpoint persist failed: {ck_exc}", flush=True)
                elif last_res and last_res["timed_out"]:
                    break
                elif active_model_idx >= len(models):
                    all_rounds_failed = True
                    error_text = f"All models failed during round {r}: {models_tried}"
                    break

            # === Stage B: Dedicated Offline Synthesis & Formatting ===
            pages_n, findings_n, sources_n = _workspace_artifact_counts()
            has_evidence = (findings_n > 0 or sources_n > 0 or PRIOR_FILE.exists())

            if has_evidence:
                _build_pages_digest(_load_sources_list())

            if cancelled_event.is_set():
                status = "cancelled"
                if has_evidence:
                    report_text = _assemble_fallback_report(args.topic, args.goal, _load_sources_list(), "job received SIGTERM")
                error_text = "Job cancelled via SIGTERM/SIGINT."
            elif has_evidence:
                synth_deadline = max(time.monotonic() + 120.0, overall_deadline)
                synth_prompt = _build_synthesis_prompt(args.topic, args.goal, PRIOR_FILE.exists(), DIGEST_FILE.exists())
                # Prefer CMD_SYNTH_MODELS, then any remaining models from CMD_MODELS
                synth_order = []
                for m in synth_models:
                    if m not in synth_order:
                        synth_order.append(m)
                if active_model_idx < len(models) and models[active_model_idx] not in synth_order:
                    synth_order.insert(0, models[active_model_idx]) if not args.synth_models and synth_models == models else synth_order.append(models[active_model_idx])
                for m in models:
                    if m not in synth_order:
                        synth_order.append(m)

                synth_succeeded = False
                synth_model_used = None
                for sm in synth_order:
                    if cancelled_event.is_set():
                        break
                    if REPORT_FILE.exists():
                        REPORT_FILE.unlink()
                    res = _run_cmd_phase(
                        phase_label="synthesis",
                        model=sm,
                        prompt=synth_prompt,
                        max_turns=synth_turns,
                        deadline_mono=synth_deadline,
                        base_child_env=base_child_env,
                        cancelled_event=cancelled_event,
                        t0=t0,
                        update_mem_peak=update_mem_peak,
                        mem_peak_ref=mem_peak_ref,
                        active_proc_ref=active_proc_ref,
                    )
                    models_tried.append(
                        {
                            "phase": "synthesis",
                            "model": sm,
                            "exit_code": res["exit_code"],
                            "seconds": res["seconds"],
                            "subtype": res["subtype"],
                        }
                    )
                    model_used = sm
                    exit_code = res["exit_code"]
                    report_text, report_truncated = _read_report()
                    if res["exit_code"] == 0 and report_text.strip():
                        synth_succeeded = True
                        synth_model_used = sm
                        break
                    if report_text.strip():
                        synth_succeeded = True
                        synth_model_used = sm
                        round_cut_short = True
                        if not stop_reason_note:
                            stop_reason_note = f"synthesis_rc_{res['exit_code']}"
                        break
                    error_text = f"synthesis failed on {sm}: rc={res['exit_code']} err={res['error']}"

                # Stage B2: Editorial Polish Pass
                if synth_succeeded and not cancelled_event.is_set() and (synth_deadline - time.monotonic()) > 90.0:
                    draft_backup = Path("/tmp/final_report.draft.md")
                    draft_text = report_text
                    draft_backup.write_text(draft_text, encoding="utf-8")
                    polish_res = _run_cmd_phase(
                        phase_label="polish",
                        model=synth_model_used,
                        prompt=_build_polish_prompt(args.topic, args.goal),
                        max_turns=8,
                        deadline_mono=synth_deadline,
                        base_child_env=base_child_env,
                        cancelled_event=cancelled_event,
                        t0=t0,
                        update_mem_peak=update_mem_peak,
                        mem_peak_ref=mem_peak_ref,
                        active_proc_ref=active_proc_ref,
                    )
                    models_tried.append(
                        {
                            "phase": "polish",
                            "model": synth_model_used,
                            "exit_code": polish_res["exit_code"],
                            "seconds": polish_res["seconds"],
                            "subtype": polish_res["subtype"],
                        }
                    )
                    polished_text, polished_trunc = _read_report()
                    if polished_text.strip() and len(polished_text.strip()) >= max(300, int(len(draft_text.strip()) * 0.35)):
                        report_text, report_truncated = polished_text, polished_trunc
                        print(f"[worker] polish pass accepted ({len(draft_text)} -> {len(report_text)} chars)", flush=True)
                    else:
                        REPORT_FILE.write_text(draft_text, encoding="utf-8")
                        report_text = draft_text
                        print("[worker] polish pass empty or too short; restored B1 draft", flush=True)
                    try:
                        draft_backup.unlink()
                    except OSError:
                        pass

                # Stage B3: Deterministic Python Citation Normalizer
                if synth_succeeded and report_text.strip():
                    before_len = len(report_text)
                    report_text = _normalize_citations(report_text, _load_sources_list())
                    REPORT_FILE.write_text(report_text, encoding="utf-8")
                    print(f"[worker] normalized citations ({before_len} -> {len(report_text)} chars)", flush=True)

                if synth_succeeded:
                    coverage_complete = (rounds_completed >= rounds_planned or DONE_FILE.exists()) and not all_rounds_failed and stop_reason_note != "time_budget_cutoff"
                    status = "success" if coverage_complete else "partial"
                    if status == "success":
                        error_text = None
                        exit_code = 0
                    else:
                        error_text = f"Completed with partial coverage ({stop_reason_note or 'incomplete rounds'})."
                elif cancelled_event.is_set():
                    status = "cancelled"
                    report_text = _assemble_fallback_report(args.topic, args.goal, _load_sources_list(), "cancelled during synthesis")
                    error_text = "Job cancelled during synthesis."
                else:
                    status = "partial"
                    report_text = _assemble_fallback_report(args.topic, args.goal, _load_sources_list(), error_text or "synthesis produced no file")
                    error_text = f"Automated synthesis failed; raw findings assembled. ({error_text})"
            else:
                status = "timeout" if stop_reason_note == "time_budget_cutoff" else ("max_turns" if exit_code == 8 else "failed")
                if not error_text:
                    error_text = f"No evidence collected across {rounds_planned} rounds (models_tried={models_tried})."

    except Exception as exc:
        status = "error"
        exit_code = 1
        error_text = f"Unhandled worker exception: {type(exc).__name__}: {exc}"
        print(f"[worker] {error_text}", flush=True)
    finally:
        update_mem_peak()
        if not report_text and status not in ("dry_run",):
            report_text, report_truncated = _read_report()

        record = build_record(status, report_text, report_truncated, error_text)
        try:
            _persist_record(record, label="final")
        except Exception as persist_exc:
            print(f"[worker] CRITICAL: final persist failed: {persist_exc}", flush=True)
            if status in ("success", "partial", "dry_run"):
                status = "error"
                exit_code = 1
                record["status"] = status
                record["exit_code"] = exit_code

        # Stage C: Direct Python MCP handoff AFTER Collection persistence
        if mausbot_url and not args.dry_run and not args.no_handoff:
            handoff_sent, handoff_info = _send_mcp_handoff(mausbot_url, mausbot_token, record, project_id)
            record["handoff_sent"] = handoff_sent
            record["handoff_info"] = handoff_info
            # Update record with handoff status (best-effort)
            if os.environ.get("SHUB_JOBKEY"):
                try:
                    _persist_record(record, label="handoff-status")
                except Exception as exc:
                    print(f"[worker] warning: failed updating handoff status: {exc}", flush=True)
        else:
            reason = "dry-run" if args.dry_run else ("--no-handoff" if args.no_handoff else "MAUSBOT_MCP_URL unset")
            print(f"[worker] skipping MCP handoff ({reason})", flush=True)

        print(
            f"RESULT status={status} key={safe_key} collection={COLLECTION_NAME} "
            f"rounds={rounds_completed}/{rounds_planned} sources={record['sources_count']} "
            f"verified_urls={record['verified_urls_count']} mem_peak_mb={record['mem_peak_mb']} "
            f"handoff_sent={handoff_sent}",
            flush=True,
        )

    sys.exit(0 if status in ("success", "partial", "dry_run") else 1)


if __name__ == "__main__":
    main()
