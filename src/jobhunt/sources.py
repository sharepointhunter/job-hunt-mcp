"""Job sources with public, program-readable job feeds (no login, no scraping of LinkedIn/Indeed).

Board formats:
  greenhouse:<board>                        e.g. greenhouse:stripe
  lever:<company>                           e.g. lever:netflix
  workday:<host>/<tenant>/<site>            e.g. workday:att.wd1.myworkdayjobs.com/att/ATTGeneral

Every job carries a posted_date (ISO yyyy-mm-dd when known).
"""

from __future__ import annotations

import html
import os
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import httpx

from .models import Job

_TAG = re.compile(r"<[^>]+>")
_UA = {"User-Agent": "job-hunt-mcp/0.2 (personal job search)", "Accept": "application/json"}
def _env_num(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


# Tunable per environment (the AWS daily function is rate-limited harder than a home connection):
WORKDAY_DETAIL_LIMIT = int(_env_num("WORKDAY_DETAIL_LIMIT", 40))  # detail calls per board per search
WORKDAY_PAGE = 20                                                  # Workday's maximum page size
WORKDAY_PAGES = int(_env_num("WORKDAY_PAGES", 3))                  # pages per search term
SEARCH_BUDGET_SECONDS = _env_num("SEARCH_BUDGET_SECONDS", 0)       # whole-run time budget (0 = no limit)
_run_deadline: float | None = None                                 # set by search() when a budget applies


def _time_left() -> float:
    return float("inf") if _run_deadline is None else _run_deadline - time.monotonic()
last_errors: dict[str, str] = {}   # board -> error from the most recent search (boards are skipped, not fatal)

# All company Workday sites share *.myworkdayjobs.com, which rate-limits by caller IP across tenants.
# So Workday traffic is throttled globally (not per board), and a 429 pauses every Workday request.
WORKDAY_WORKERS = 2          # Workday boards searched at the same time
WORKDAY_MIN_GAP = _env_num("WORKDAY_MIN_GAP", 0.5)  # seconds between any two Workday requests (~2 req/s overall)
WORKDAY_RETRY_COOLDOWN = 20  # seconds to wait before one retry pass over rate-limited Workday boards
_wd_lock = threading.Lock()
_wd_next = 0.0


def _workday_slot() -> None:
    """Wait for this caller's turn to hit Workday (shared across threads)."""
    global _wd_next
    with _wd_lock:
        now = time.monotonic()
        wait = max(0.0, _wd_next - now)
        _wd_next = max(now, _wd_next) + WORKDAY_MIN_GAP
    if wait:
        time.sleep(wait)


def _workday_cooldown(seconds: float) -> None:
    """After a 429, hold back *all* Workday requests, not just the one that was refused."""
    global _wd_next
    with _wd_lock:
        _wd_next = max(_wd_next, time.monotonic() + seconds)


def _request(client: httpx.Client, method: str, url: str, **kw) -> httpx.Response:
    """HTTP call that backs off on 429/503 (honours Retry-After) instead of failing the whole search."""
    workday = "myworkdayjobs.com" in url
    for attempt in range(4):
        if workday:
            _workday_slot()
        r = client.request(method, url, **kw)
        if r.status_code not in (429, 503) or attempt == 3 or _time_left() < 60:
            return r   # out of retries, or out of run time: report it instead of waiting
        wait = r.headers.get("Retry-After", "")
        pause = min(float(wait), 20) if wait.replace(".", "", 1).isdigit() else 2 * (attempt + 1) ** 2
        if workday:
            _workday_cooldown(pause)   # the next slot waits; no extra sleep here
        else:
            time.sleep(pause)
    return r


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", _TAG.sub(" ", html.unescape(text or ""))).strip()


def normalize_posted(value, today: date | None = None) -> str:
    """Turn ISO timestamps, epoch millis, or Workday text ('Posted 3 Days Ago') into yyyy-mm-dd."""
    today = today or datetime.now(timezone.utc).date()
    if value in (None, ""):
        return ""
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc).date().isoformat()
    text = str(value).strip()
    if m := re.match(r"(\d{4}-\d{2}-\d{2})", text):
        return m.group(1)
    low = text.lower()
    if "today" in low:
        return today.isoformat()
    if "yesterday" in low:
        return (today - timedelta(days=1)).isoformat()
    if m := re.search(r"(\d+)\+?\s*day", low):
        prefix = "≤" if "+" in low else ""
        return prefix + (today - timedelta(days=int(m.group(1)))).isoformat()
    return text


# ---------------- Greenhouse ----------------

def fetch_greenhouse(board: str, client: httpx.Client, company: str = "") -> list[Job]:
    r = client.get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs", params={"content": "true"})
    r.raise_for_status()
    return [
        Job(job_id=f"greenhouse:{board}:{j['id']}", title=j.get("title", ""), company=company or board,
            location=(j.get("location") or {}).get("name", ""), url=j.get("absolute_url", ""),
            posted_date=normalize_posted(j.get("first_published") or j.get("updated_at")),
            description=_plain(j.get("content", "")))
        for j in r.json().get("jobs", [])
    ]


# ---------------- Lever ----------------

def fetch_lever(slug: str, client: httpx.Client, company: str = "") -> list[Job]:
    r = client.get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"})
    r.raise_for_status()
    return [
        Job(job_id=f"lever:{slug}:{j['id']}", title=j.get("text", ""), company=company or slug,
            location=(j.get("categories") or {}).get("location", ""), url=j.get("hostedUrl", ""),
            posted_date=normalize_posted(j.get("createdAt")),
            description=_plain(j.get("descriptionPlain") or j.get("description", "")))
        for j in r.json()
    ]


# ---------------- Workday (public career-site JSON) ----------------

def parse_workday(board: str) -> tuple[str, str, str]:
    host, tenant, site = (board.split("/") + ["", ""])[:3]
    if not (host.endswith("myworkdayjobs.com") and tenant and site):
        raise ValueError(f"Workday board must look like 'host/tenant/site', got '{board}'.")
    return host, tenant, site


Keep = Callable[[str, str, str], bool]   # (title, locations text, posted yyyy-mm-dd or '') -> worth fetching?
WORKDAY_BOARD_SECONDS = _env_num("WORKDAY_BOARD_SECONDS", 60)  # time budget per company site; a slow site cannot stall the whole run


def _workday_id(tenant: str, path: str) -> str:
    return f"workday:{tenant}:{path.rsplit('_', 1)[-1]}"


def fetch_workday(board: str, client: httpx.Client, company: str = "", search_terms: list[str] | None = None,
                  keep: Keep | None = None, skip_ids: frozenset[str] | set[str] = frozenset()) -> list[Job]:
    """Search the listing pages first (cheap), then fetch details only for new, matching jobs.
    Paging stops when a page has no match (results are relevance-ordered) or the time budget runs out."""
    host, tenant, site = parse_workday(board)
    base = f"https://{host}/wday/cxs/{tenant}/{site}"
    deadline = min(time.monotonic() + WORKDAY_BOARD_SECONDS, time.monotonic() + max(_time_left() - 30, 0))
    postings: dict[str, dict] = {}
    for term in (search_terms or [""])[:8]:
        for page in range(WORKDAY_PAGES):
            if time.monotonic() > deadline:
                break
            r = _request(client, "POST", f"{base}/jobs", json={
                "appliedFacets": {}, "limit": WORKDAY_PAGE, "offset": page * WORKDAY_PAGE, "searchText": term})
            r.raise_for_status()
            time.sleep(0.3)  # spread requests out; Workday rate-limits bursts
            batch = r.json().get("jobPostings", [])
            matched = 0
            for p in batch:
                path = p.get("externalPath")
                if not path or (keep and not keep(p.get("title", ""), p.get("locationsText", ""),
                                                  normalize_posted(p.get("postedOn")))):
                    continue
                matched += 1
                if _workday_id(tenant, path) not in skip_ids:  # already seen: no detail call needed
                    postings.setdefault(path, p)
            if len(batch) < WORKDAY_PAGE or (keep and not matched):
                break
    if time.monotonic() > deadline:
        last_errors[f"workday:{board}"] = f"partial: stopped after {WORKDAY_BOARD_SECONDS}s (site slow or rate-limiting)"
    jobs = []
    for path, p in list(postings.items())[:WORKDAY_DETAIL_LIMIT]:
        if time.monotonic() > deadline + 30 or _time_left() < 20:  # details get a little extra time, then stop
            break
        time.sleep(0.2)  # be polite to the company's career site
        d = _request(client, "GET", f"{base}{path}")
        if d.status_code != 200:
            continue
        info = d.json().get("jobPostingInfo", {})
        org = (d.json().get("hiringOrganization") or {}).get("name", "")
        jobs.append(Job(
            job_id=_workday_id(tenant, path), title=info.get("title") or p.get("title", ""),
            company=company or org or tenant,
            location="; ".join([info.get("location") or p.get("locationsText", ""), *(info.get("additionalLocations") or [])]),
            url=info.get("externalUrl") or f"https://{host}/en-US/{site}{path}",
            posted_date=normalize_posted(info.get("startDate") or p.get("postedOn") or info.get("postedOn")),
            description=_plain(info.get("jobDescription", "")),
        ))
    return jobs


# ---------------- dispatcher ----------------

SUPPORTED = ("greenhouse", "lever", "workday")


def fetch_board(entry: str, client: httpx.Client, company: str = "", search_terms: list[str] | None = None,
                keep: Keep | None = None, skip_ids: frozenset[str] | set[str] = frozenset()) -> list[Job]:
    kind, _, name = entry.partition(":")
    kind = kind.strip().lower()
    if kind == "greenhouse":
        return fetch_greenhouse(name.strip(), client, company)
    if kind == "lever":
        return fetch_lever(name.strip(), client, company)
    if kind == "workday":
        return fetch_workday(name.strip(), client, company, search_terms, keep, skip_ids)
    raise ValueError(f"Unsupported board '{entry}'. Supported: greenhouse:<board>, lever:<company>, workday:<host>/<tenant>/<site>.")


def search(boards: list[str], keyword: str = "", location: str = "", limit: int = 25,
           companies: dict[str, str] | None = None, search_terms: list[str] | None = None,
           keep: Keep | None = None, skip_ids: frozenset[str] | set[str] = frozenset()) -> list[Job]:
    """boards: list of board entries. companies: optional {board: company name} for nicer labels."""
    global _run_deadline
    found: list[Job] = []
    last_errors.clear()
    _run_deadline = time.monotonic() + SEARCH_BUDGET_SECONDS if SEARCH_BUDGET_SECONDS > 0 else None

    def one(entry: str) -> list[Job]:
        if _time_left() < 30:   # run budget used up: skip, report, and let the alert still go out
            last_errors[entry] = "not searched today: time budget used up (site was rate-limiting)"
            return []
        try:
            return fetch_board(entry, client, (companies or {}).get(entry, ""), search_terms, keep, skip_ids)
        except (httpx.HTTPError, ValueError, KeyError) as e:  # one bad board must not sink the whole search
            last_errors[entry] = f"{type(e).__name__}: {str(e)[:200]}"
            return []

    # Greenhouse/Lever boards are separate hosts, so they run wide; Workday boards share one host, so they run narrow.
    wd = [b for b in boards if b.strip().lower().startswith("workday:")]
    other = [b for b in boards if b not in wd]
    results: dict[str, list[Job]] = {}
    with httpx.Client(timeout=25, headers=_UA) as client:
        with ThreadPoolExecutor(max_workers=8) as pool, ThreadPoolExecutor(max_workers=WORKDAY_WORKERS) as wd_pool:
            futures = {b: pool.submit(one, b) for b in other} | {b: wd_pool.submit(one, b) for b in wd}
            for b, f in futures.items():
                results[b] = f.result()
        # one slow retry pass for Workday boards that were rate-limited, after the limit has had time to clear
        limited = [b for b in wd if "429" in last_errors.get(b, "")]
        if limited and _time_left() > WORKDAY_RETRY_COOLDOWN + 120:
            time.sleep(WORKDAY_RETRY_COOLDOWN)
            for b in limited:
                last_errors.pop(b, None)
                results[b] = one(b)
    _run_deadline = None
    for b in boards:
        found.extend(results.get(b, []))
    kw, loc = keyword.lower(), location.lower()
    hits = [j for j in found
            if (not kw or kw in j.title.lower() or kw in j.description.lower()) and (not loc or loc in j.location.lower())]
    return hits[:limit]


# ---------------- ATS detection from a careers page ----------------

_ATS_PATTERNS = [
    (re.compile(r"https?://([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)"),
     lambda m: f"workday:{m.group(1)}.{m.group(2)}.myworkdayjobs.com/{m.group(1)}/{m.group(3)}"),
    (re.compile(r"(?:boards|job-boards)\.greenhouse\.io/(?:embed/job_board\?for=)?([a-z0-9_-]+)", re.I),
     lambda m: f"greenhouse:{m.group(1)}"),
    (re.compile(r"jobs\.lever\.co/([a-z0-9_-]+)", re.I), lambda m: f"lever:{m.group(1)}"),
    (re.compile(r"([a-z0-9-]+\.avature\.net)", re.I), lambda m: f"other:{m.group(1)}"),
    (re.compile(r"([a-z0-9-]+\.icims\.com)", re.I), lambda m: f"other:{m.group(1)}"),
    (re.compile(r"([a-z0-9-]+\.successfactors\.(?:com|eu))", re.I), lambda m: f"other:{m.group(1)}"),
    (re.compile(r"([a-z0-9-]+\.taleo\.net)", re.I), lambda m: f"other:{m.group(1)}"),
]
_SKIP_SITES = {"www", "wday", "community"}


def detect_ats(text: str) -> str:
    """Find the first known ATS link in a careers page's HTML or final URL. Returns '' if none found."""
    for pattern, build in _ATS_PATTERNS:
        for m in pattern.finditer(text):
            board = build(m)
            if board.startswith("workday:") and board.rsplit("/", 1)[-1].lower() in _SKIP_SITES:
                continue
            return board
    return ""
