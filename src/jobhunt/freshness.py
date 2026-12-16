"""Job freshness: drop stale postings and duplicates, and check whether a job is still open.

1. is_recent / filter_fresh: drop jobs older than MAX_JOB_AGE_DAYS (unknown dates are kept).
2. dedupe: one job per company + title (the same role is often posted for several locations).
3. check_open: ask the company's own job system whether the posting still exists.
   Greenhouse / Lever / Workday have public JSON endpoints, so no browser or scraping is needed.

The human stays in charge: check_open only reports open / closed / unknown; it never rejects a job.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlparse

import httpx

from .guardrails import GuardrailError, check_public_url
from .models import Job

_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_CLOSED_TEXT = re.compile(
    r"no longer accepting applications|no longer available|position (?:has been )?filled|job (?:has )?expired"
    r"|(?:posting|position|job) (?:is|has been) closed|job you are looking for (?:is no longer|does not exist)",
    re.I)
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                     "Chrome/124.0 Safari/537.36", "Accept": "application/json, text/html;q=0.9"}


# ---------------- 1. age filter ----------------

def is_recent(posted_date: str, max_age_days: int, today: date | None = None) -> bool:
    """True if posted within max_age_days. Unknown dates are kept; max_age_days <= 0 turns the filter off.
    A '≤' prefix means 'at least this old', so the date is still a fair upper bound on freshness."""
    if max_age_days <= 0:
        return True
    m = _DATE.search(posted_date or "")
    if not m:
        return True
    today = today or datetime.now(timezone.utc).date()
    return date.fromisoformat(m.group(1)) >= today - timedelta(days=max_age_days)


# ---------------- 2. duplicates ----------------

def _norm(text: str) -> str:
    text = re.sub(r"\(.*?\)", " ", (text or "").lower())            # "(Hybrid)", "(Remote)"
    text = re.sub(r"[^a-z0-9]+", " ", text)
    text = re.sub(r"\b(inc|llc|corp|corporation|co|company|the)\b", " ", text)
    return " ".join(text.split())


def dedupe(items: list, key=lambda x: x) -> list:
    """Keep the first item per company + title. Pass the list best-first so the best copy wins."""
    seen, out = set(), []
    for item in items:
        job = key(item)
        k = (_norm(job.company), _norm(job.title))
        if k not in seen:
            seen.add(k)
            out.append(item)
    return out


def filter_fresh(items: list, max_age_days: int, key=lambda x: x, today: date | None = None) -> list:
    """Age filter + dedupe in one call (works on Jobs or on (Job, extra) pairs via key)."""
    return dedupe([i for i in items if is_recent(key(i).posted_date, max_age_days, today)], key)


# ---------------- 3. still open? ----------------

def _workday_detail_url(job: Job) -> str | None:
    """Workday job URL .../<site>/job/<loc>/<title>_<id> -> https://<host>/wday/cxs/<tenant>/<site>/job/..."""
    tenant = job.job_id.split(":")[1] if job.job_id.count(":") >= 2 else ""
    u = urlparse(job.url)
    parts = u.path.split("/job/", 1)
    if not (tenant and u.hostname and len(parts) == 2):
        return None
    site = parts[0].rstrip("/").rsplit("/", 1)[-1]
    return f"https://{u.hostname}/wday/cxs/{tenant}/{site}/job/{parts[1]}"


def _api_url(job: Job) -> str | None:
    kind, _, rest = job.job_id.partition(":")
    board, _, ident = rest.rpartition(":")
    if kind == "greenhouse" and board and ident:
        return f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{ident}"
    if kind == "lever" and board and ident:
        return f"https://api.lever.co/v0/postings/{board}/{ident}"
    if kind == "workday":
        return _workday_detail_url(job)
    return None


def check_open(job: Job, client: httpx.Client) -> tuple[str, str]:
    """Return (status, reason) with status 'open', 'closed' or 'unknown'."""
    api = _api_url(job)
    url = api or job.url
    if not url:
        return "unknown", "no URL to check"
    if not api and ("linkedin.com" in url or "indeed.com" in url):
        return "unknown", "LinkedIn/Indeed need a login; check by hand"
    try:
        for _ in range(4):  # follow redirects by hand so every hop passes the SSRF guardrail
            r = client.get(check_public_url(url), follow_redirects=False)
            if not r.is_redirect:
                break
            url = str(r.next_request.url) if r.next_request else r.headers["location"]
    except GuardrailError as e:
        return "unknown", f"blocked URL: {e}"
    except httpx.HTTPError as e:
        return "unknown", f"{type(e).__name__}"
    if r.status_code in (404, 410):
        return "closed", f"posting removed (HTTP {r.status_code})"
    if r.status_code != 200:
        return "unknown", f"HTTP {r.status_code}"
    if api and job.job_id.startswith("workday:"):
        try:
            ok = bool(r.json().get("jobPostingInfo"))
        except ValueError:
            ok = False
        return ("open", "listed on the company's Workday site") if ok else ("closed", "no longer on Workday")
    if api:
        return "open", "listed on the company's job board"
    if m := _CLOSED_TEXT.search(r.text[:500_000]):
        return "closed", f'page says "{m.group(0)}"'
    return "open", "page is up"


def _client() -> httpx.Client:
    return httpx.Client(timeout=15, headers=_UA)


def check_many(jobs: list[Job]) -> list[tuple[Job, str, str]]:
    with _client() as client:
        return [(j, *check_open(j, client)) for j in jobs]
