#!/usr/bin/env python
"""Batch URL fetcher with canonical deduplication, disk guard, and GitHub support.

Stdlib-only helper invoked by Command Code during deep research rounds on Zyte Scrapy Cloud.
"""

import argparse
import collections
import concurrent.futures
import datetime as dt
import hashlib
import html.parser
import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

USER_AGENT = "ZyteResearchWorker/1.0"
MAX_DOWNLOAD_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_SAVED_CHARS = 120_000
MIN_FREE_DISK_BYTES = 300 * 1024 * 1024  # 300 MB

TRACKING_PARAMS = {
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "ref_src",
    "ref_url",
    "si",
}

GITHUB_RESERVED = {
    "about",
    "collections",
    "contact",
    "customer-stories",
    "enterprise",
    "events",
    "explore",
    "features",
    "issues",
    "join",
    "login",
    "marketplace",
    "new",
    "notifications",
    "organizations",
    "orgs",
    "pricing",
    "pulls",
    "readme",
    "search",
    "security",
    "settings",
    "signup",
    "sponsors",
    "team",
    "topics",
    "trending",
}

RAW_TEXT_EXTS = (".md", ".markdown", ".txt", ".json", ".yaml", ".yml", ".toml", ".csv", ".rst")
NO_RETRY_CODES = {400, 401, 403, 404, 410, 422, 429, 451}


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonicalize_url(url: str) -> str:
    raw = (url or "").strip()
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


def _slugify_url(canon_url: str) -> str:
    parsed = urllib.parse.urlsplit(canon_url)
    base = f"{parsed.netloc}{parsed.path}".strip("/") or "index"
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-._")[:72] or "page"
    digest = hashlib.sha1(canon_url.encode("utf-8")).hexdigest()[:10]
    return f"{cleaned}-{digest}"


def _parse_github_repo(canon_url: str):
    parsed = urllib.parse.urlsplit(canon_url)
    if parsed.netloc != "github.com":
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) != 2:
        return None
    owner, repo = parts
    if owner.lower() in GITHUB_RESERVED:
        return None
    repo = repo[:-4] if repo.endswith(".git") else repo
    if not owner or not repo:
        return None
    return owner, repo


class _HTMLTextExtractor(html.parser.HTMLParser):
    _SKIP_TAGS = {"script", "style", "noscript", "svg", "template"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts = []
        self.text_parts = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
        elif t == "title" and self._skip_depth == 0:
            self._in_title = True
        elif t in {"p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article"}:
            if self._skip_depth == 0:
                self.text_parts.append("\n")

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
        self.text_parts.append(data)

    def get_title(self) -> str:
        return re.sub(r"\s+", " ", " ".join(self.title_parts)).strip()

    def get_text(self) -> str:
        raw = "".join(self.text_parts)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        compact = "\n".join(ln for ln in lines if ln)
        return re.sub(r"\n{3,}", "\n\n", compact).strip()


_GH_PACE_LOCK = threading.Lock()
_GH_LAST_TS = {"search": 0.0, "core": 0.0}
_GH_MIN_GAP = {"search": 7.0, "core": 2.0}


def _pace_github_api(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.netloc != "api.github.com":
        return
    bucket = "search" if parsed.path.startswith("/search/") else "core"
    min_gap = _GH_MIN_GAP[bucket]
    with _GH_PACE_LOCK:
        now = time.monotonic()
        wait = min_gap - (now - _GH_LAST_TS[bucket])
        if wait > 0:
            time.sleep(wait)
        _GH_LAST_TS[bucket] = time.monotonic()


def _sleep_with_heartbeat(wait_s: int, url: str) -> None:
    print(f"[RATE_LIMIT] waiting {wait_s}s until reset for {url}", flush=True)
    remaining = int(wait_s)
    while remaining > 0:
        step = min(30, remaining)
        time.sleep(step)
        remaining -= step
        if remaining > 0:
            print(f"[RATE_LIMIT] sleeping... remaining={remaining}s for {url}", flush=True)


def _http_get(url: str, headers: dict, timeout: int, max_rate_wait: int = 90):
    """Return (http_code, body_bytes, resp_headers, error_str)."""
    req_headers = {"User-Agent": USER_AGENT}
    req_headers.update(headers or {})
    last_err = None
    waited_rate_limit = False
    for attempt in range(3):
        _pace_github_api(url)
        req = urllib.request.Request(url, headers=req_headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                code = getattr(resp, "status", 200)
                data = resp.read(MAX_DOWNLOAD_BYTES + 1)
                if len(data) > MAX_DOWNLOAD_BYTES:
                    data = data[:MAX_DOWNLOAD_BYTES]
                return code, data, dict(resp.headers.items()), ""
        except urllib.error.HTTPError as exc:
            body = exc.read(8192).decode("utf-8", errors="replace")
            hdrs = dict(exc.headers.items()) if exc.headers else {}
            err_msg = f"HTTP {exc.code}"
            if exc.code in (403, 429):
                rem = hdrs.get("X-RateLimit-Remaining") or hdrs.get("x-ratelimit-remaining")
                rst = hdrs.get("X-RateLimit-Reset") or hdrs.get("x-ratelimit-reset")
                retry_after = hdrs.get("Retry-After") or hdrs.get("retry-after")
                if rem is not None or rst is not None:
                    err_msg += f" (ratelimit remaining={rem}, reset={rst})"
                wait_s = None
                if not waited_rate_limit and max_rate_wait > 0:
                    if retry_after and retry_after.isdigit():
                        wait_s = max(5, int(retry_after) + 2)
                    elif str(rem) == "0" and rst and str(rst).isdigit():
                        wait_s = max(5, int(int(rst) - time.time()) + 3)
                    elif exc.code == 429:
                        wait_s = 15
                if wait_s is not None and wait_s <= max_rate_wait:
                    waited_rate_limit = True
                    _sleep_with_heartbeat(wait_s, url)
                    continue
                return exc.code, b"", hdrs, err_msg
            elif body:
                snippet = re.sub(r"\s+", " ", body)[:160]
                err_msg += f" ({snippet})"
            if exc.code in NO_RETRY_CODES or exc.code < 500 or attempt >= 1:
                return exc.code, b"", hdrs, err_msg
            last_err = err_msg
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            if attempt >= 1:
                return 0, b"", {}, last_err
        time.sleep(2)
    return 0, b"", {}, last_err or "unknown error"


def _github_headers() -> dict:
    hdrs = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    return hdrs


def _format_github_api_json(url: str, data: bytes):
    try:
        obj = json.loads(data.decode("utf-8", errors="replace"))
    except Exception:
        return "GitHub API JSON", data.decode("utf-8", errors="replace")

    if isinstance(obj, dict) and isinstance(obj.get("items"), list):
        total = obj.get("total_count", len(obj["items"]))
        lines = [f"# GitHub Search Results ({len(obj['items'])} shown, {total} total)", ""]
        for i, item in enumerate(obj["items"][:50], start=1):
            if not isinstance(item, dict):
                continue
            full_name = item.get("full_name") or item.get("name") or (item.get("repository") or {}).get("full_name") or ""
            html_url = item.get("html_url") or ""
            stars = item.get("stargazers_count")
            pushed = (item.get("pushed_at") or "")[:10]
            lang = item.get("language") or ""
            archived = item.get("archived")
            desc = re.sub(r"\s+", " ", str(item.get("description") or "")).strip()[:240]
            topics = item.get("topics") or []
            meta = []
            if stars is not None:
                meta.append(f"stars={stars}")
            if lang:
                meta.append(f"lang={lang}")
            if pushed:
                meta.append(f"pushed={pushed}")
            if archived:
                meta.append("ARCHIVED")
            if topics:
                meta.append("topics=" + ",".join(str(t) for t in topics[:6]))
            header = f"{i}. **{full_name}**" if full_name else f"{i}."
            if html_url:
                header += f" — {html_url}"
            lines.append(header)
            if meta:
                lines.append("   " + " | ".join(meta))
            if desc:
                lines.append(f"   {desc}")
            # Code search matches carry path
            if item.get("path") and not desc:
                lines.append(f"   path: `{item['path']}`")
        return f"GitHub search ({len(obj['items'])} items)", "\n".join(lines)

    if isinstance(obj, dict) and obj.get("full_name"):
        lines = [
            f"# {obj['full_name']}",
            "",
            f"- URL: {obj.get('html_url', url)}",
            f"- Stars: {obj.get('stargazers_count')} | Forks: {obj.get('forks_count')}",
            f"- Language: {obj.get('language')} | Default branch: {obj.get('default_branch')}",
            f"- Pushed: {(obj.get('pushed_at') or '')[:10]} | Archived: {obj.get('archived')}",
            f"- License: {(obj.get('license') or {}).get('spdx_id')}",
            f"- Topics: {', '.join(obj.get('topics') or [])}",
            f"- Description: {obj.get('description') or ''}",
        ]
        return obj["full_name"], "\n".join(lines)

    return "GitHub API response", json.dumps(obj, indent=2)


def _extract_jina_title(md: str) -> str:
    m = re.search(r"^Title:\s*(.+)$", md, flags=re.MULTILINE)
    return m.group(1).strip()[:160] if m else ""


def _scrape_github_repo_html_meta(canon_url: str, owner: str, repo: str, timeout: int):
    """Best-effort HTML metadata fallback (stars, description) using zero GitHub API quota."""
    code, data, _, _ = _http_get(canon_url, {"Accept": "text/html"}, timeout, max_rate_wait=0)
    if code != 200 or not data:
        return "", ""
    text = data.decode("utf-8", errors="replace")
    desc = ""
    m_desc = re.search(r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']+)["\']', text, re.IGNORECASE)
    if m_desc:
        desc = re.sub(r"\s+", " ", m_desc.group(1)).strip()[:240]
    stars = ""
    m_star = re.search(r'id=["\']repo-stars-counter-star["\'][^>]*title=["\']([^"\']+)["\']', text, re.IGNORECASE)
    if not m_star:
        m_star = re.search(r'id=["\']repo-stars-counter-star["\'][^>]*>([^<]+)<', text, re.IGNORECASE)
    if m_star:
        stars = m_star.group(1).strip()
    meta_lines = [f"# {owner}/{repo}", "", f"- Repo: {canon_url}"]
    if stars:
        meta_lines.append(f"- Stars: {stars}")
    if desc:
        meta_lines.append(f"- Description: {desc}")
    meta_lines.extend(["", "## README", ""])
    return desc, "\n".join(meta_lines)


def _fetch_content(canon_url: str, timeout: int, max_rate_wait: int = 90):
    """Return (status_str, http_code, title, markdown_body, error_str)."""
    # 1. GitHub repository root
    gh_repo = _parse_github_repo(canon_url)
    if gh_repo:
        owner, repo = gh_repo
        api_url = f"https://api.github.com/repos/{owner}/{repo}"
        code, meta_bytes, _, meta_err = _http_get(api_url, _github_headers(), timeout, max_rate_wait=max_rate_wait)
        meta_md = ""
        branch = "HEAD"
        title = f"{owner}/{repo}"
        if code == 200 and meta_bytes:
            try:
                meta = json.loads(meta_bytes.decode("utf-8", errors="replace"))
                branch = meta.get("default_branch") or "HEAD"
                title = f"{meta.get('full_name', title)}"
                if meta.get("description"):
                    title += f" - {meta['description'][:100]}"
                meta_md = "\n".join(
                    [
                        f"# {meta.get('full_name', f'{owner}/{repo}')}",
                        "",
                        f"- Repo: {meta.get('html_url', canon_url)}",
                        f"- Stars: {meta.get('stargazers_count')} | Forks: {meta.get('forks_count')} | Open issues: {meta.get('open_issues_count')}",
                        f"- Language: {meta.get('language')} | Default branch: {branch}",
                        f"- Pushed: {(meta.get('pushed_at') or '')[:10]} | Archived: {meta.get('archived')}",
                        f"- License: {(meta.get('license') or {}).get('spdx_id')}",
                        f"- Topics: {', '.join(meta.get('topics') or [])}",
                        f"- Description: {meta.get('description') or ''}",
                        "",
                        "## README",
                        "",
                    ]
                )
            except Exception:
                meta_md = ""
        elif code in (403, 429):
            # Zero-quota HTML metadata fallback when GitHub REST API is rate-limited
            h_desc, h_md = _scrape_github_repo_html_meta(canon_url, owner, repo, timeout)
            if h_md:
                meta_md = h_md
                if h_desc:
                    title = f"{owner}/{repo} - {h_desc[:100]}"
        readme_text = ""
        readme_code = 0
        for candidate in (
            f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/README.md",
            f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/readme.md",
            f"https://raw.githubusercontent.com/{owner}/{repo}/HEAD/README.rst",
        ):
            rc, rb, _, _ = _http_get(candidate, {}, timeout, max_rate_wait=0)
            readme_code = rc
            if rc == 200 and rb.strip():
                readme_text = rb.decode("utf-8", errors="replace")
                break
        if not readme_text:
            jc, jb, _, jerr = _http_get(f"https://r.jina.ai/{canon_url}", {"X-Return-Format": "markdown"}, timeout, max_rate_wait=0)
            if jc == 200 and jb.strip():
                readme_text = jb.decode("utf-8", errors="replace")
                readme_code = jc
                if not title:
                    title = _extract_jina_title(readme_text)
            elif not meta_md:
                return "error", jc or code, f"{owner}/{repo}", "", jerr or meta_err
        body = (meta_md + readme_text).strip()
        if not body:
            return "error", readme_code or code, f"{owner}/{repo}", "", meta_err or "empty repo content"
        return "ok", 200, title, body, ""

    parsed = urllib.parse.urlsplit(canon_url)

    # 2. GitHub REST API
    if parsed.netloc == "api.github.com":
        code, data, _, err = _http_get(canon_url, _github_headers(), timeout, max_rate_wait=max_rate_wait)
        if code == 200 and data:
            title, body = _format_github_api_json(canon_url, data)
            return "ok", code, title, body, ""
        return "error", code, parsed.path, "", err or "empty GitHub API response"

    # 3. Raw text / markdown / JSON / YAML
    if parsed.netloc == "raw.githubusercontent.com" or parsed.path.lower().endswith(RAW_TEXT_EXTS):
        code, data, _, err = _http_get(canon_url, {}, timeout, max_rate_wait=min(90, max_rate_wait))
        if code == 200 and data:
            body = data.decode("utf-8", errors="replace")
            title = parsed.path.rsplit("/", 1)[-1] or parsed.netloc
            return "ok", code, title, body, ""
        return "error", code, parsed.path, "", err or "empty raw response"

    # 4. General webpages & PDFs: Jina Reader first, direct HTML fallback second
    j_code, j_data, _, j_err = _http_get(
        f"https://r.jina.ai/{canon_url}",
        {"X-Return-Format": "markdown"},
        timeout,
        max_rate_wait=min(90, max_rate_wait),
    )
    if j_code == 200 and j_data.strip():
        body = j_data.decode("utf-8", errors="replace")
        # Detect Jina wrapping a target 404/403 page
        if "Warning: Target URL returned error 404" in body[:500]:
            return "error", 404, _extract_jina_title(body), "", "target returned 404 via Jina Reader"
        title = _extract_jina_title(body) or parsed.netloc
        return "ok", 200, title, body, ""

    d_code, d_data, d_hdrs, d_err = _http_get(canon_url, {}, timeout)
    if d_code == 200 and d_data:
        ct = (d_hdrs.get("Content-Type") or d_hdrs.get("content-type") or "").lower()
        raw_text = d_data.decode("utf-8", errors="replace")
        if "html" in ct or "<html" in raw_text[:400].lower():
            parser = _HTMLTextExtractor()
            try:
                parser.feed(raw_text)
                title = parser.get_title() or parsed.netloc
                body = parser.get_text()
            except Exception:
                title = parsed.netloc
                body = re.sub(r"<[^>]+>", " ", raw_text)
        else:
            title = parsed.path.rsplit("/", 1)[-1] or parsed.netloc
            body = raw_text
        if body.strip():
            return "ok", d_code, title, body, ""
        return "error", d_code, title, "", "empty extracted body"

    return "error", d_code or j_code, parsed.netloc, "", f"jina={j_err}; direct={d_err}"


def _load_index(index_path: Path) -> dict:
    if not index_path.exists():
        return {}
    try:
        data = json.loads(index_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_index_atomic(index_path: Path, index_data: dict) -> None:
    tmp = index_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(index_data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, index_path)


def _next_source_id(index_data: dict) -> int:
    max_id = 0
    for entry in index_data.values():
        if isinstance(entry, dict):
            try:
                max_id = max(max_id, int(entry.get("id", 0)))
            except Exception:
                pass
    return max_id + 1


def main(argv=None):
    parser = argparse.ArgumentParser(description="Batch deduplicating URL fetcher for research worker")
    parser.add_argument("urls", nargs="*", help="URLs to fetch")
    parser.add_argument("--urls-file", default="", help="File with one URL per line")
    parser.add_argument("--workspace", default="/tmp/research", help="Research workspace directory")
    parser.add_argument("--round", type=int, default=1, help="Current research round number")
    parser.add_argument("--max-workers", type=int, default=4, help="Parallel fetch threads (1..6)")
    parser.add_argument("--timeout", type=int, default=35, help="Per-request timeout in seconds")
    parser.add_argument(
        "--max-rate-wait",
        type=int,
        default=int(os.environ.get("RESEARCH_MAX_RATE_WAIT", "90") or "90"),
        help="Max seconds to wait on HTTP 403/429 rate-limit reset before failing (env: RESEARCH_MAX_RATE_WAIT)",
    )
    parser.add_argument("--refetch", action="store_true", help="Re-fetch URLs even if cached in url_index.json")
    args = parser.parse_args(argv)

    workspace = Path(args.workspace)
    pages_dir = workspace / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)
    index_path = workspace / "url_index.json"
    ledger_path = workspace / "sources.jsonl"

    raw_urls = list(args.urls)
    if args.urls_file:
        uf = Path(args.urls_file)
        if uf.exists():
            for line in uf.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    raw_urls.append(line)

    # Deduplicate within this invocation while preserving order
    seen_batch = set()
    targets = []
    for u in raw_urls:
        c = canonicalize_url(u)
        if not c or not c.startswith(("http://", "https://")):
            print(f"[INVALID] {u}", flush=True)
            continue
        if c in seen_batch:
            print(f"[DUP_IN_BATCH] {u}", flush=True)
            continue
        seen_batch.add(c)
        targets.append((u.strip(), c))

    if not targets:
        print("No valid URLs provided.", flush=True)
        return 0

    lock = threading.Lock()
    domain_sems = collections.defaultdict(lambda: threading.Semaphore(2))
    index_data = _load_index(index_path)

    to_fetch = []
    for orig_url, canon in targets:
        existing = index_data.get(canon)
        if existing and not args.refetch:
            st = existing.get("status", "unknown")
            sid = existing.get("id", "?")
            if st == "ok":
                print(
                    f"[CACHED] [{sid}] {canon} -> {existing.get('file', '')} | {existing.get('title', '')}",
                    flush=True,
                )
            else:
                print(
                    f"[SKIP_PREV_ERR {existing.get('http_code', 0)}] {canon} | {existing.get('error', '')}",
                    flush=True,
                )
            continue
        to_fetch.append((orig_url, canon))

    if not to_fetch:
        return 0

    free_bytes = shutil.disk_usage(workspace).free
    if free_bytes < MIN_FREE_DISK_BYTES:
        print(
            f"[DISK_LOW] free={free_bytes // (1024 * 1024)}MB < 300MB; skipping {len(to_fetch)} downloads",
            flush=True,
        )
        return 2

    workers = max(1, min(6, int(args.max_workers)))
    ok_count = 0
    err_count = 0

    def _work(item):
        nonlocal ok_count, err_count
        orig_url, canon = item
        domain = urllib.parse.urlsplit(canon).netloc
        with lock:
            sem = domain_sems[domain]
        with sem:
            if shutil.disk_usage(workspace).free < MIN_FREE_DISK_BYTES:
                status, code, title, body, err = "disk_low", 0, "", "", "free disk under 300 MB"
            else:
                status, code, title, body, err = _fetch_content(canon, args.timeout, max_rate_wait=args.max_rate_wait)

        truncated = False
        file_rel = ""
        saved_chars = 0
        if status == "ok":
            if len(body) > MAX_SAVED_CHARS:
                body = body[:MAX_SAVED_CHARS]
                truncated = True
            saved_chars = len(body)
            slug = _slugify_url(canon)
            out_path = pages_dir / f"{slug}.md"
            frontmatter = (
                f"<!-- Source: {canon} | HTTP: {code} | Title: {title} | Fetched: {_utc_now()} | Truncated: {truncated} -->\n\n"
            )
            out_path.write_text(frontmatter + body + "\n", encoding="utf-8")
            file_rel = str(out_path)

        with lock:
            prev = index_data.get(canon)
            sid = int(prev["id"]) if isinstance(prev, dict) and prev.get("id") else _next_source_id(index_data)
            entry = {
                "id": sid,
                "url": canon,
                "orig_url": orig_url,
                "title": (title or "")[:160],
                "status": status,
                "http_code": code,
                "file": file_rel,
                "chars": saved_chars,
                "truncated": truncated,
                "round": args.round,
                "fetched_at": _utc_now(),
                "error": (err or "")[:240],
            }
            index_data[canon] = entry
            _save_index_atomic(index_path, index_data)
            with ledger_path.open("a", encoding="utf-8") as lf:
                lf.write(json.dumps(entry) + "\n")
            if status == "ok":
                ok_count += 1
            else:
                err_count += 1

        if status == "ok":
            tflag = " (truncated)" if truncated else ""
            print(f"[OK {code}] [{sid}] {canon} -> {file_rel} ({saved_chars} chars{tflag}) | {entry['title']}", flush=True)
        else:
            print(f"[ERR {code}] [{sid}] {canon} | {status}: {entry['error']}", flush=True)

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_work, item) for item in to_fetch]
        for f in concurrent.futures.as_completed(futs):
            f.result()

    print(f"[SUMMARY] fetched={len(to_fetch)} ok={ok_count} err={err_count} total_indexed={len(index_data)}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
