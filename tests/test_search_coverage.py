"""Search coverage: looser title matching, Workday paging + pre-filter, failed sites reported (network mocked)."""

from __future__ import annotations

import dataclasses
import json

import httpx
import pytest
from mcp.client import Client

from jobhunt import freshness, hitl, server, sources
from jobhunt.models import Job, PlanStatus, SearchPlan

TITLES = ["Senior Site Reliability Engineer", "Technical Lead", "Senior AI Engineer"]


@pytest.mark.parametrize("title, ok", [
    ("Senior Site Reliability Engineer", True),
    ("Sr. Site Reliability Engineer", True),
    ("Site Reliability Engineer III", True),
    ("Lead SRE - Payments", True),
    ("Staff SRE", True),
    ("Technical Lead, Cloud Platform", True),
    ("Generative AI Engineer (Remote)", True),
    ("Senior Software Engineer", False),
    ("Site Reliability Engineering Manager", False),   # not the plan's role
    ("Junior Site Reliability Engineer", False),       # excluded term
    ("Technical Writer", False),
])
def test_title_matching(title, ok):
    assert hitl._title_ok(title, TITLES) is ok


def test_location_matching():
    assert hitl._location_ok("Atlanta, GA; Dallas, TX", ["Atlanta", "Remote"])
    assert hitl._location_ok("US-Any", ["Atlanta", "Remote"], "Senior AI Engineer (Remote)")
    assert not hitl._location_ok("Dallas, TX", ["Atlanta", "Remote"], "Senior AI Engineer")


def test_workday_pages_and_prefilter(monkeypatch):
    monkeypatch.setattr(sources.time, "sleep", lambda s: None)
    page0 = [{"title": f"Store Associate {i}", "externalPath": f"/job/Dallas/Store_{i}", "locationsText": "Dallas, TX"}
             for i in range(19)]
    page0.append({"title": "Sr. SRE", "externalPath": "/job/Multi/Sr-SRE_R1", "locationsText": "3 Locations"})
    page1 = [{"title": "Site Reliability Engineer II", "externalPath": "/job/Atlanta/SRE_R2", "locationsText": "Atlanta, GA"},
             {"title": "Site Reliability Engineer II", "externalPath": "/job/Denver/SRE_R3", "locationsText": "Denver, CO"}]
    details = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            offset = json.loads(request.content)["offset"]
            return httpx.Response(200, json={"jobPostings": {0: page0, 20: page1}.get(offset, [])})
        details.append(request.url.path)
        rid = request.url.path.rsplit("_", 1)[-1]
        info = {"R1": {"location": "Dallas, TX", "additionalLocations": ["Atlanta, GA"]},
                "R2": {"location": "Atlanta, GA"}}[rid]
        return httpx.Response(200, json={"jobPostingInfo": {"title": "SRE", "startDate": "2026-12-05", **info}})

    keep = lambda title, loc, posted: hitl._title_ok(title, ["Site Reliability Engineer"]) and (
        hitl._location_ok(loc, ["Atlanta"]) or bool(hitl._MULTI_LOC.search(loc)))
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        jobs = sources.fetch_workday("acme.wd5.myworkdayjobs.com/acme/Careers", client, search_terms=["SRE"], keep=keep)

    assert sorted(j.job_id for j in jobs) == ["workday:acme:R1", "workday:acme:R2"]   # page 2 reached
    assert len(details) == 2                                   # no detail calls for store or Denver jobs
    assert "Atlanta, GA" in next(j for j in jobs if j.job_id.endswith("R1")).location  # additional location kept


@pytest.mark.anyio
async def test_check_new_jobs_reports_failed_sites(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "store", server.Store(tmp_path / "e.db"))
    monkeypatch.setattr(server, "settings", dataclasses.replace(server.settings, db_path=tmp_path / "jobhunt.db"))

    def fake_search(boards, **kw):
        sources.last_errors.clear()
        sources.last_errors["workday:ncr.wd1.myworkdayjobs.com/ncr/ext_apac"] = "HTTPStatusError: 429"
        return [Job(job_id="greenhouse:acme:1", title="Lead SRE", company="Acme", location="Atlanta, GA",
                    posted_date="", description="Python")]

    monkeypatch.setattr(sources, "search", fake_search)
    plan = SearchPlan(plan_id="p1", mode="title", titles=["Site Reliability Engineer"], keywords=["Python"],
                      locations=["Atlanta"], boards=["greenhouse:acme", "workday:ncr.wd1.myworkdayjobs.com/ncr/ext_apac"],
                      companies={"workday:ncr.wd1.myworkdayjobs.com/ncr/ext_apac": "NCR Voyix"},
                      status=PlanStatus.approved)
    server.store.save_plan(plan)

    async with Client(server.mcp) as c:
        r = await c.call_tool("check_new_jobs", {})
        assert not r.is_error, r.content
        out = r.structured_content
    assert out["new_count"] == 1
    assert out["board_errors"] == {"NCR Voyix": "HTTPStatusError: 429"}
    assert "NCR Voyix" in out["next_step"]


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_code_edits_reload_without_restart(monkeypatch, tmp_path):
    import os
    from jobhunt import devreload, hitl as hitl_mod

    monkeypatch.setattr(devreload, "_mtimes", {})
    devreload.enable()
    monkeypatch.setattr(hitl_mod, "_title_ok", lambda *a: "old code")   # stands in for the code before the edit
    assert devreload.reload_changed() == []           # nothing edited: no reload

    src = sources.__file__
    st = os.stat(src)
    os.utime(src, (st.st_atime, st.st_mtime + 5))     # simulate an edit to sources.py
    try:
        assert devreload.reload_changed() == ["sources"]
        assert hitl_mod._title_ok("Sr. SRE", ["Site Reliability Engineer"]) is True   # code on disk is back
    finally:
        os.utime(src, (st.st_atime, st.st_mtime))
        devreload.enabled = False


def _board(monkeypatch, pages):
    """Fake Workday site: `pages` = {offset: [postings]}; counts listing and detail calls."""
    monkeypatch.setattr(sources.time, "sleep", lambda s: None)
    calls = {"list": 0, "detail": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            calls["list"] += 1
            return httpx.Response(200, json={"jobPostings": pages.get(json.loads(request.content)["offset"], [])})
        calls["detail"] += 1
        return httpx.Response(200, json={"jobPostingInfo": {"title": "SRE", "location": "Atlanta, GA"}})
    return calls, httpx.Client(transport=httpx.MockTransport(handler))


def _post(i, title="Site Reliability Engineer", loc="Atlanta, GA", posted="Posted Today"):
    return {"title": title, "externalPath": f"/job/A/X_R{i}", "locationsText": loc, "postedOn": posted}


KEEP = lambda title, loc, posted: hitl._title_ok(title, ["Site Reliability Engineer"]) and "Atlanta" in loc \
    and freshness.is_recent(posted, 14)


def test_paging_stops_when_a_page_has_no_match(monkeypatch):
    noise = [_post(i, title="Store Associate") for i in range(20)]
    calls, client = _board(monkeypatch, {0: noise, 20: noise, 40: noise})
    with client:
        sources.fetch_workday("acme.wd5.myworkdayjobs.com/acme/C", client, search_terms=["SRE", "Lead"], keep=KEEP)
    assert calls == {"list": 2, "detail": 0}         # 1 page per term instead of 3, no detail calls


def test_seen_and_stale_jobs_get_no_detail_call(monkeypatch):
    page = [_post(1), _post(2), _post(3, posted="Posted 30+ Days Ago")]
    calls, client = _board(monkeypatch, {0: page})
    with client:
        jobs = sources.fetch_workday("acme.wd5.myworkdayjobs.com/acme/C", client, search_terms=["SRE"], keep=KEEP,
                                     skip_ids={"workday:acme:R1"})
    assert [j.job_id for j in jobs] == ["workday:acme:R2"] and calls["detail"] == 1


def test_slow_site_is_cut_off_and_reported(monkeypatch):
    calls, client = _board(monkeypatch, {0: [_post(i) for i in range(20)]})
    monkeypatch.setattr(sources, "WORKDAY_BOARD_SECONDS", -1)   # budget already used up
    sources.last_errors.clear()
    with client:
        sources.fetch_workday("acme.wd5.myworkdayjobs.com/acme/C", client, search_terms=["SRE"], keep=KEEP)
    assert calls["list"] == 0
    assert "partial" in sources.last_errors["workday:acme.wd5.myworkdayjobs.com/acme/C"]
