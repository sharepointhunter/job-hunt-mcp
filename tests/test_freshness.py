"""Freshness: age filter, dedupe, and the still-open check (network mocked)."""

from __future__ import annotations

import dataclasses
from datetime import date, timedelta

import httpx
import pytest
from mcp.client import Client

from jobhunt import freshness, hitl, server, sources
from jobhunt.models import Job, ReviewStatus, SearchPlan

TODAY = date(2026, 12, 6)


def job(job_id="manual:1", title="Senior SRE", company="Acme", posted="", url="", location="Atlanta, GA"):
    return Job(job_id=job_id, title=title, company=company, posted_date=posted, url=url,
               location=location, description="Python")


# ---------------- 1. age ----------------

def test_is_recent():
    assert freshness.is_recent("2026-12-01", 14, TODAY)
    assert freshness.is_recent("2026-11-22", 14, TODAY)            # exactly 14 days: kept
    assert not freshness.is_recent("2026-11-21", 14, TODAY)
    assert not freshness.is_recent("≤2026-11-06", 14, TODAY)       # "30+ days ago" from Workday
    assert freshness.is_recent("", 14, TODAY)                      # unknown date: kept for the human
    assert freshness.is_recent("Posted recently", 14, TODAY)
    assert freshness.is_recent("2020-01-01", 0, TODAY)             # 0 = filter off


# ---------------- 2. dedupe ----------------

def test_dedupe_keeps_first_copy_per_company_and_title():
    jobs = [job("a", "Tech Lead (Hybrid)", "The Coca-Cola Company"),
            job("b", "Tech Lead", "Coca-Cola Co", location="Remote"),
            job("c", "Tech Lead", "Delta Air Lines"),
            job("d", "Staff Engineer", "Coca-Cola")]
    assert [j.job_id for j in freshness.dedupe(jobs)] == ["a", "c", "d"]


def test_run_plan_drops_stale_and_duplicate_jobs(monkeypatch):
    today = date.today()
    fake = [
        job("w:1", "Senior SRE", posted=(today - timedelta(days=2)).isoformat()),
        job("w:2", "Senior SRE", posted=(today - timedelta(days=1)).isoformat(), location="Alpharetta, GA"),
        job("w:3", "SRE Lead", posted=(today - timedelta(days=40)).isoformat()),
        job("w:4", "Principal SRE", posted=""),
    ]
    monkeypatch.setattr(sources, "search", lambda boards, **kw: fake)
    monkeypatch.setattr(hitl, "settings", dataclasses.replace(hitl.settings, max_job_age_days=14))
    plan = SearchPlan(plan_id="p", mode="title", titles=["SRE"], keywords=["Python"], boards=["greenhouse:acme"])
    assert [j.job_id for j, _ in hitl.run_plan(plan)] == ["w:1", "w:4"]


# ---------------- 3. still open ----------------

def mock_client(routes: dict[str, httpx.Response]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        return routes.get(str(request.url), httpx.Response(404))
    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def no_dns(monkeypatch):
    monkeypatch.setattr(freshness, "check_public_url", lambda url: url)


WD_URL = "https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/Atlanta-GA/Senior-SRE_R123"
WD_API = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers/job/Atlanta-GA/Senior-SRE_R123"
ROUTES = {
    "https://boards-api.greenhouse.io/v1/boards/stripe/jobs/111": httpx.Response(200, json={"id": 111}),
    WD_API: httpx.Response(200, json={"jobPostingInfo": {"title": "Senior SRE"}}),
    "https://careers.x.com/job/7": httpx.Response(200, text="<h1>Sorry, this position has been filled</h1>"),
    "https://careers.x.com/job/8": httpx.Response(200, text="<h1>Senior SRE</h1><p>Apply now</p>"),
    "https://careers.x.com/old": httpx.Response(301, headers={"location": "https://careers.x.com/job/8"}),
    "https://careers.x.com/job/9": httpx.Response(503),
}


@pytest.mark.parametrize("j, status", [
    (job("greenhouse:stripe:111"), "open"),
    (job("greenhouse:stripe:222"), "closed"),                       # 404 from the API
    (job("lever:netflix:abc-123"), "closed"),
    (job("workday:acme:R123", url=WD_URL), "open"),
    (job("workday:acme:R999", url=WD_URL.replace("R123", "R999")), "closed"),
    (job("url:1", url="https://careers.x.com/job/7"), "closed"),   # page text says filled
    (job("url:2", url="https://careers.x.com/job/8"), "open"),
    (job("url:3", url="https://careers.x.com/old"), "open"),       # redirect followed
    (job("url:4", url="https://careers.x.com/job/9"), "unknown"),  # server error: human checks
    (job("manual:5", url="https://www.linkedin.com/jobs/view/1"), "unknown"),
    (job("manual:6"), "unknown"),                                   # no URL
])
def test_check_open(j, status):
    assert freshness.check_open(j, mock_client(ROUTES))[0] == status


def test_workday_detail_url():
    assert freshness._workday_detail_url(job("workday:acme:R123", url=WD_URL)) == WD_API
    assert freshness._workday_detail_url(job("workday:acme:R1", url="https://x.com/no-job-path")) is None


# ---------------- verify_jobs tool ----------------

@pytest.mark.anyio
async def test_verify_jobs_reports_but_never_rejects(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "store", server.Store(tmp_path / "v.db"))
    monkeypatch.setattr(freshness, "_client", lambda: mock_client(ROUTES))
    jobs = [job("greenhouse:stripe:111", "Senior SRE", "Stripe"), job("lever:netflix:gone", "SRE", "Netflix")]
    server.store.save_jobs(jobs)
    for j in jobs:
        server.store.set_review(j.job_id, ReviewStatus.shortlisted, "p", [])

    async with Client(server.mcp) as c:
        r = await c.call_tool("verify_jobs", {})
        assert not r.is_error, r.content
        out = r.structured_content
    assert (out["checked"], out["open"], out["closed"]) == (2, 1, 1)
    assert out["jobs"][0]["job_id"] == "lever:netflix:gone"          # closed jobs listed first
    assert "review_jobs" in out["next_step"]
    assert server.store.review_status("lever:netflix:gone") == ReviewStatus.shortlisted  # human decides


@pytest.fixture
def anyio_backend():
    return "asyncio"
