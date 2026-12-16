"""Human-in-the-loop workflow tests (network mocked)."""

from __future__ import annotations

import os

os.environ["ANTHROPIC_API_KEY"] = ""  # empty, not removed: .env must not re-add a real key
os.environ["DB_PATH"] = "data/test_hitl.db"
os.environ["PROFILE_PATH"] = "tests/fixtures/profile.md"

import json
from datetime import date

import httpx
import pytest
from mcp import types
from mcp.client import Client

from jobhunt import companies, server, sources
from jobhunt.models import Job

WD = "workday:acme.wd5.myworkdayjobs.com/acme/Careers"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True, params=["sqlite", "dynamodb"])
def fresh_db(request, monkeypatch, tmp_path):
    if request.param == "sqlite":
        monkeypatch.setattr(server, "store", server.Store(tmp_path / "t.db"))
    else:
        from moto import mock_aws
        from jobhunt.dynamo_store import DynamoStore
        mock = mock_aws()
        mock.start()
        request.addfinalizer(mock.stop)
        import boto3
        boto3.client("dynamodb", region_name="us-east-1").create_table(
            TableName="job-hunt-mcp", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "sk", "AttributeType": "S"}])
        monkeypatch.setattr(server, "store", DynamoStore("job-hunt-mcp", region="us-east-1"))
    monkeypatch.setattr(companies, "detect_board",
                        lambda url, client: (WD, "detected") if "acme" in url else ("other:x.avature.net", "detected"))
    monkeypatch.setattr(companies, "load_seed", lambda region: [
        companies.Company(name="Acme Corp", careers_url="https://careers.acme.com"),
        companies.Company(name="Other Inc", careers_url="https://careers.other.com"),
    ])
    fake = [
        Job(job_id="workday:acme:R1", title="Senior Site Reliability Engineer", company="Acme Corp",
            location="Atlanta, GA", url="https://x/1", posted_date="2026-11-30",
            description="Python Kubernetes Splunk incident management"),
        Job(job_id="workday:acme:R2", title="Junior Software Engineer", company="Acme Corp",
            location="Atlanta, GA", url="https://x/2", posted_date="2026-11-29", description="Java"),
        Job(job_id="workday:acme:R3", title="Senior SRE", company="Acme Corp", location="Remote",
            url="https://x/3", posted_date="2026-11-01", description="Python"),
    ]
    monkeypatch.setattr(sources, "search", lambda boards, **kw: fake)


async def call(c, name, args):
    r = await c.call_tool(name, args)
    assert not r.is_error, r.content
    return r.structured_content


async def error_text(c, name, args):
    r = await c.call_tool(name, args)
    assert r.is_error
    return " ".join(getattr(x, "text", "") for x in r.content)


@pytest.mark.anyio
async def test_full_flow_requires_a_human_at_every_step():
    async with Client(server.mcp) as c:
        # Step 1 cannot start before Step 0 is approved
        assert "company list" in await error_text(c, "propose_search", {"mode": "profile"})

        # Step 0: company list, then human edits and approves
        cl = await call(c, "propose_company_list", {"region": "Atlanta, GA"})
        assert cl["status"] == "awaiting_approval"
        assert {x["board"] for x in cl["companies"]} == {WD, "other:x.avature.net"}
        cl = await call(c, "approve_company_list", {"list_id": cl["list_id"], "approve": True, "remove": ["Other Inc"]})
        assert cl["status"] == "approved" and [x["name"] for x in cl["companies"]] == ["Acme Corp"]

        # Step 1: plan is only proposed; human narrows it to Atlanta before it runs
        plan = await call(c, "propose_search", {"mode": "title", "title": "Site Reliability Engineer"})
        assert plan["status"] == "awaiting_approval" and plan["boards"] == [WD]
        res = await call(c, "approve_search_plan", {"plan_id": plan["plan_id"], "approve": True,
                                                    "titles": ["Site Reliability Engineer", "SRE"],
                                                    "locations": ["Atlanta"]})
        cands = res["candidates"]
        assert [x["job_id"] for x in cands] == ["workday:acme:R1"]          # junior + remote filtered out
        assert cands[0]["posted_date"] == "2026-11-30" and cands[0]["review_status"] == "pending_review"
        assert "already approved" in await error_text(c, "approve_search_plan",
                                                     {"plan_id": plan["plan_id"], "approve": True})

        # Step 2: nothing can be scored or tailored until the human shortlists it
        assert "shortlist" in await error_text(c, "score_ats_match", {"job_id": "workday:acme:R1"})
        await call(c, "review_jobs", {"decisions": [{"job_id": "workday:acme:R1", "decision": "shortlisted"}]})
        score = await call(c, "score_ats_match", {"job_id": "workday:acme:R1"})
        assert "Python" in score["matched"]

        # Export: company, title, description, date posted
        csv_text = (await c.call_tool("export_job_list", {"status": "shortlisted"})).structured_content["result"]
        header, row = csv_text.splitlines()[:2]
        assert header == "Company,Job Title,Location,Date Posted,URL,Review Status,Job Description"
        assert row.startswith("Acme Corp,Senior Site Reliability Engineer,") and "2026-11-30" in row

        pending = await call(c, "get_pending_approvals", {})
        assert pending["company_lists"] == [] and pending["search_plans"] == []


@pytest.mark.anyio
async def test_human_can_decline_in_the_client_popup():
    asked = []

    async def decline(context, params):
        asked.append(params.message)
        return types.ElicitResult(action="decline")

    async with Client(server.mcp, elicitation_callback=decline) as c:
        cl = await call(c, "propose_company_list", {})
        out = await call(c, "approve_company_list", {"list_id": cl["list_id"], "approve": True})
    assert asked and out["status"] == "rejected"   # the model said approve, the human said no


def test_posted_date_normalization():
    today = date(2026, 12, 2)
    assert sources.normalize_posted("Posted Today", today) == "2026-12-02"
    assert sources.normalize_posted("Posted Yesterday", today) == "2026-12-01"
    assert sources.normalize_posted("Posted 3 Days Ago", today) == "2026-11-29"
    assert sources.normalize_posted("Posted 30+ Days Ago", today) == "≤2026-11-02"
    assert sources.normalize_posted("2026-11-15T10:00:00-05:00", today) == "2026-11-15"
    assert sources.normalize_posted(1764547200000, today) == "2025-12-01"


def test_detect_ats_from_careers_pages():
    assert sources.detect_ats('<a href="https://att.wd1.myworkdayjobs.com/en-US/ATTGeneral/job/x">') == \
        "workday:att.wd1.myworkdayjobs.com/att/ATTGeneral"
    assert sources.detect_ats("https://job-boards.greenhouse.io/stripe") == "greenhouse:stripe"
    assert sources.detect_ats("see jobs.lever.co/netflix") == "lever:netflix"
    assert sources.detect_ats("https://delta.avature.net/en_US/careers") == "other:delta.avature.net"
    assert sources.detect_ats("<html>nothing here</html>") == ""


def test_workday_feed_parsing(monkeypatch):
    monkeypatch.setattr(sources.time, "sleep", lambda s: None)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert json.loads(request.content)["searchText"] == "SRE"
            return httpx.Response(200, json={"total": 1, "jobPostings": [
                {"title": "Senior SRE", "externalPath": "/job/Atlanta-GA/Senior-SRE_R123",
                 "locationsText": "Atlanta, GA", "postedOn": "Posted 2 Days Ago"}]})
        return httpx.Response(200, json={
            "jobPostingInfo": {"title": "Senior SRE", "jobDescription": "<p>Run <b>Kubernetes</b></p>",
                               "location": "Atlanta, GA", "startDate": "2026-11-28",
                               "externalUrl": "https://acme.wd5.myworkdayjobs.com/Careers/job/x"},
            "hiringOrganization": {"name": "Acme Corp"}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        jobs = sources.fetch_workday("acme.wd5.myworkdayjobs.com/acme/Careers", client, search_terms=["SRE"])
    assert len(jobs) == 1
    j = jobs[0]
    assert (j.job_id, j.company, j.posted_date, j.description) == \
        ("workday:acme:R123", "Acme Corp", "2026-11-28", "Run Kubernetes")


@pytest.mark.anyio
async def test_human_edits_in_popup_are_applied():
    async def accept(context, params):
        if "job search" in params.message:
            return types.ElicitResult(action="accept", content={"approve": True, "add_titles": "Staff SRE",
                                                                 "locations": "Atlanta"})
        return types.ElicitResult(action="accept", content={"approve": True, "remove": ""})

    async with Client(server.mcp, elicitation_callback=accept) as c:
        cl = await call(c, "propose_company_list", {})
        await call(c, "approve_company_list", {"list_id": cl["list_id"], "approve": True})
        plan = await call(c, "propose_search", {"mode": "title", "title": "Site Reliability Engineer"})
        res = await call(c, "approve_search_plan", {"plan_id": plan["plan_id"], "approve": True})
    assert "Staff SRE" in res["plan"]["titles"] and res["plan"]["locations"] == ["Atlanta"]
    assert [x["job_id"] for x in res["candidates"]] == ["workday:acme:R1"]


@pytest.mark.anyio
async def test_audit_and_profile_roundtrip():
    server.store.set_profile("Profile from the database")
    assert server.store.get_profile() == "Profile from the database"
    async with Client(server.mcp) as c:
        await c.call_tool("score_ats_match", {"job_id": "nope"})
        log = (await c.call_tool("get_audit_log", {"limit": 3})).structured_content["result"]
    assert log[0]["tool"] == "score_ats_match" and log[0]["outcome"] == "error"
