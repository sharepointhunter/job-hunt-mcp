"""Fetch a job description from a careers-page URL.

Ported from job-agent/scrapers/url_job_fetcher.py (generic path only):
JSON-LD JobPosting schema first, then known ATS containers, then the largest text block.
LinkedIn pages and Playwright are intentionally not used here: they need a logged-in
browser session and are blocked from cloud servers. Paste those JDs with add_job_from_text.
"""

from __future__ import annotations

import json
import re
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from .guardrails import MAX_DESCRIPTION_CHARS, check_public_url

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

_CLASS_HINTS = [
    "jobPostingDescription", "job__description", "section-wrapper", "iCIMS_JobContent", "job-ad-display",
    "job-description", "job-details", "jobDescription", "jobDetails", "description__text", "posting-content",
    "job-posting",
]
_ID_HINTS = ["content", "job-content", "job-description", "jobDescription"]


def _jsonld(soup: BeautifulSoup) -> dict | None:
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        for item in data if isinstance(data, list) else [data]:
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                org = item.get("hiringOrganization") or {}
                loc = item.get("jobLocation") or {}
                if isinstance(loc, list):
                    loc = loc[0] if loc else {}
                addr = (loc.get("address") or {}) if isinstance(loc, dict) else {}
                return {
                    "title": item.get("title", ""),
                    "company": org.get("name", "") if isinstance(org, dict) else "",
                    "location": ", ".join(x for x in [addr.get("addressLocality"), addr.get("addressRegion")] if x),
                    "description": BeautifulSoup(item.get("description", ""), "html.parser").get_text("\n", strip=True),
                }
    return None


def _containers(soup: BeautifulSoup) -> str:
    candidates = [soup.find(attrs={"data-automation-id": "jobPostingDescription"})]
    candidates += [soup.find(id=i) for i in _ID_HINTS]
    candidates += [soup.find(class_=lambda c, h=h: c and h in c) for h in _CLASS_HINTS]
    candidates += [soup.find(t) for t in ("article", "main", "section")]
    for el in candidates:
        if el:
            text = el.get_text("\n", strip=True)
            if len(text) > 200:
                return text
    best = ""
    for div in soup.find_all("div"):
        t = div.get_text(" ", strip=True)
        if 300 < len(t) < 20_000 and len(t) > len(best):
            best = t
    return best


def _title_company(soup: BeautifulSoup, url: str) -> tuple[str, str]:
    title = ""
    og = soup.find("meta", property="og:title")
    if og and og.get("content"):
        m = re.match(r"^(.+?)\s+at\s+(.+?)$", og["content"].strip())
        if m:
            return m.group(1).strip(), m.group(2).strip()
        title = re.sub(r"\s*[|\-–]\s*.+$", "", og["content"]).strip()
    if not title and (h1 := soup.find("h1")):
        title = h1.get_text(strip=True)
    site = soup.find("meta", property="og:site_name")
    if site and site.get("content"):
        return title, site["content"].strip()
    skip = {"www", "jobs", "careers", "boards", "com", "net", "org", "io", "co"}
    parts = [p for p in (urlparse(url).hostname or "").split(".") if p not in skip]
    return title, parts[0].title() if parts else ""


def fetch_job(url: str) -> dict:
    """Return {'title','company','location','description','url'}; description may be '' if the page is JS-only."""
    if "linkedin.com" in url or "indeed.com" in url:
        raise ValueError("LinkedIn/Indeed pages need a logged-in browser. Paste the description with add_job_from_text.")
    # Follow redirects manually so every hop is re-checked against the SSRF guardrail.
    with httpx.Client(timeout=20, headers=_HEADERS, follow_redirects=False) as client:
        current = url
        for _ in range(4):
            r = client.get(check_public_url(current))
            if r.is_redirect:
                current = str(r.next_request.url) if r.next_request else r.headers["location"]
                continue
            break
        r.raise_for_status()
    if len(r.content) > 5_000_000:
        raise ValueError("Page is larger than 5 MB.")
    soup = BeautifulSoup(r.text, "html.parser")
    if data := _jsonld(soup):
        data["description"] = data["description"][:MAX_DESCRIPTION_CHARS]
        return {**data, "url": url}
    title, company = _title_company(soup, url)
    return {"title": title, "company": company, "location": "",
            "description": _containers(soup)[:MAX_DESCRIPTION_CHARS], "url": url}
