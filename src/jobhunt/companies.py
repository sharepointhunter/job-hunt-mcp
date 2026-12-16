"""Step 0 (company agent): build the list of target companies and find where each one posts jobs.

Seeded from data/companies_atlanta.csv: Atlanta employers with recent tech job postings (tier A), announced
Atlanta expansions (tier B) and Atlanta Fortune 1000 headquarters (tier C), each with its hiring evidence. For each company the
agent opens its careers page and detects the hiring system (ATS) behind it. Workday, Greenhouse and
Lever have public job feeds and can be searched automatically; other systems (Avature, iCIMS, Taleo,
SuccessFactors) are flagged so the human can add postings with fetch_job_from_url instead.
The list is only used after a human approves it.
"""

from __future__ import annotations

import csv
import json
import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from . import guardrails, llm, sources
from .config import ROOT
from .models import Company, CompanyList

DATA = ROOT / "data"
BOARD_CACHE = Path(os.getenv("BOARD_CACHE_PATH") or DATA / "board_cache.json")


def _region_key(region: str) -> str:
    """'Richmond, VA' -> 'richmond'; 'San Francisco' -> 'san_francisco'."""
    return re.sub(r"[^a-z0-9]+", "_", region.lower().split(",")[0].strip()).strip("_")


def seed_regions() -> list[str]:
    return [f.stem.removeprefix("companies_") for f in sorted(DATA.glob("companies_*.csv"))]


_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"}


def load_seed(region: str) -> list[Company]:
    """Seed list for any region: data/companies_<region>.csv if present; otherwise Claude suggests employers
    once and the result is saved as that CSV, so the next call for the region is instant (and editable)."""
    key = _region_key(region)
    path = DATA / f"companies_{key}.csv"
    if not path.exists():
        if not llm.available():
            raise guardrails.GuardrailError(f"No seed list for '{region}' and ANTHROPIC_API_KEY is not set. "
                                            f"Available: {', '.join(seed_regions())}.")
        _write_seed(path, region)
    with path.open(newline="", encoding="utf-8") as f:
        return [Company(name=r["company"], careers_url=r["careers_url"], industry=r.get("industry", ""),
                        board=r.get("board", ""), tier=r.get("tier", ""), hiring_signal=r.get("hiring_signal", ""),
                        signal_source=r.get("signal_source", ""))
                for r in csv.DictReader(f)]


def _write_seed(path: Path, region: str) -> None:
    rows = [{"company": s.name, "careers_url": s.careers_url, "industry": s.industry, "board": "", "tier": "A",
             "hiring_signal": s.hiring_signal, "signal_source": "Claude suggestion; confirm openings in the live search"}
            for s in llm.suggest_companies(region)]
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["company", "careers_url", "industry", "board", "tier", "hiring_signal",
                                          "signal_source"])
        w.writeheader()
        w.writerows(rows)


def _load_cache() -> dict[str, str]:
    try:
        return json.loads(BOARD_CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def detect_board(careers_url: str, client: httpx.Client) -> tuple[str, str]:
    """Open the careers page (SSRF-checked on every hop) and look for a known ATS. Returns (board, note)."""
    url, seen = careers_url, []
    try:
        for _ in range(5):
            r = client.get(guardrails.check_public_url(url))
            seen.append(str(r.url))
            if r.is_redirect and r.next_request is not None:
                url = str(r.next_request.url)
                continue
            break
        board = sources.detect_ats(" ".join(seen) + " " + r.text[:2_000_000])
        if board:
            return board, "detected from careers page"
        return "", "no known ATS link found; open the careers page and add the board manually"
    except (httpx.HTTPError, guardrails.GuardrailError) as e:
        return "", f"could not open careers page: {type(e).__name__}"


def build_company_list(region: str, detect: bool = True, tiers: list[str] | None = None) -> CompanyList:
    companies = load_seed(region)
    if tiers:
        wanted = {t.upper() for t in tiers}
        companies = [c for c in companies if c.tier.upper() in wanted]
    if detect:
        cache = _load_cache()
        todo = []
        for c in companies:
            if not c.board and cache.get(c.name.lower()):
                c.board, c.note = cache[c.name.lower()], "board from cache"
            elif not c.board and c.careers_url:
                todo.append(c)
        if todo:  # open careers pages in parallel: ~1 page-load total instead of one per company
            with httpx.Client(timeout=10, headers=_HEADERS, follow_redirects=False) as client, \
                    ThreadPoolExecutor(max_workers=12) as pool:
                for c, (board, note) in zip(todo, pool.map(lambda x: detect_board(x.careers_url, client), todo)):
                    c.board, c.note = board, note
            cache.update({c.name.lower(): c.board for c in todo if c.board})
            try:
                BOARD_CACHE.write_text(json.dumps(cache, indent=1, sort_keys=True), encoding="utf-8")
            except OSError:
                pass
    cl = CompanyList(list_id=f"companies-{uuid.uuid4().hex[:8]}", region=region, companies=companies)
    cl.summary = summarize(cl)
    return cl


def summarize(cl: CompanyList) -> str:
    auto = [c.name for c in cl.companies if c.supported]
    manual = [c.name for c in cl.companies if not c.supported]
    return (f"{len(cl.companies)} companies: {len(auto)} searchable automatically (Workday/Greenhouse/Lever), "
            f"{len(manual)} need a board added or manual job URLs. Review, edit, then approve.")


def apply_edits(cl: CompanyList, remove: list[str], add: list[Company], set_boards: dict[str, str]) -> CompanyList:
    names = {n.lower() for n in remove}
    cl.companies = [c for c in cl.companies if c.name.lower() not in names]
    for c in cl.companies:
        if c.name in set_boards:
            c.board, c.note = set_boards[c.name].strip(), "board set by the human"
    existing = {c.name.lower() for c in cl.companies}
    cl.companies += [c for c in add if c.name.lower() not in existing]
    for c in cl.companies:
        if c.board.startswith("workday:"):
            sources.parse_workday(c.board.split(":", 1)[1])  # validate format early
    cl.summary = summarize(cl)
    return cl
