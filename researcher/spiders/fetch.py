import hashlib
import re
from pathlib import Path
from urllib.parse import urlparse

import scrapy


def _slugify_url(url: str) -> str:
    parsed = urlparse(url)
    raw = f"{parsed.netloc}{parsed.path}".strip("/") or "index"
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-._")[:80] or "page"
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]
    return f"{cleaned}-{digest}"


class FetchSpider(scrapy.Spider):
    name = "fetch"

    def __init__(self, urls=None, urls_file=None, outdir="/tmp/research/pages", *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.outdir = Path(outdir)
        self.outdir.mkdir(parents=True, exist_ok=True)
        targets = []
        if urls:
            targets.extend(u.strip() for u in urls.split(",") if u.strip())
        if urls_file:
            p = Path(urls_file)
            if p.exists():
                for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                    line = line.strip()
                    if line and not line.startswith("#"):
                        targets.append(line)
        self.target_urls = targets

    async def start(self):
        for url in self.target_urls:
            yield scrapy.Request(url=url, callback=self.parse)

    def parse(self, response):
        slug = _slugify_url(response.url)
        html_path = self.outdir / f"{slug}.html"
        text_path = self.outdir / f"{slug}.txt"

        html_path.write_bytes(response.body)

        title = (response.xpath("//title/text()").get() or "").strip()
        raw_parts = response.xpath(
            "//body//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
        ).getall()
        text = re.sub(r"\s+", " ", " ".join(raw_parts)).strip()
        text_path.write_text(text, encoding="utf-8")

        yield {
            "url": response.url,
            "status": response.status,
            "title": title,
            "html_path": str(html_path),
            "text_path": str(text_path),
            "bytes": len(response.body),
        }
