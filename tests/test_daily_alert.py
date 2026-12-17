"""Daily cloud alert: /events runs check_new_jobs and emails through SNS, only on the daily function."""
import pytest
from starlette.testclient import TestClient

from jobhunt import server
from jobhunt.models import Job, PlanStatus, SearchPlan


def _client():
    return TestClient(server.http_app(), base_url="http://localhost")


def test_events_closed_on_public_function(monkeypatch):
    monkeypatch.delenv("DAILY_MODE", raising=False)
    with _client() as c:
        assert c.post("/events", json={}).status_code == 401          # bearer still required
        r = c.post("/events", json={}, headers={"Authorization": "Bearer test-key"})
        assert r.status_code == 404                                   # and the route is off


def test_events_runs_check_and_formats_email(monkeypatch, tmp_path):
    monkeypatch.setenv("DAILY_MODE", "1")
    monkeypatch.delenv("ALERT_TOPIC_ARN", raising=False)
    monkeypatch.setattr(server, "store", server.Store(tmp_path / "d.db"))
    monkeypatch.setattr(server, "_save_daily_list", lambda jobs: "")   # never write test jobs to data/daily
    monkeypatch.setattr(server.sources, "search", lambda boards, **kw: [
        Job(job_id="greenhouse:acme:9", title="Principal Site Reliability Engineer", company="Acme",
            location="Atlanta, GA", posted_date="", url="https://x/9", description="Python")])
    server.store.save_plan(SearchPlan(plan_id="p9", mode="title", titles=["Site Reliability Engineer"],
                                      keywords=["Python"], locations=["Atlanta"], boards=["greenhouse:acme"],
                                      status=PlanStatus.approved))
    with _client() as c:
        out = c.post("/events", json={"source": "scheduler"}).json()   # no bearer needed on the daily function
    assert out["new_count"] == 1 and out["emailed"] is False and out["error"] == ""
    assert "1 new job" in out["subject"]


def test_format_alert_error_and_empty():
    subject, body = server.format_alert(None, "GateError: No approved search plan yet.")
    assert "action needed" in subject and "No approved search plan" in body
    empty = server.NewJobsReport(plans_checked=["p"], new_count=0, new_jobs=[], board_errors={}, next_step="")
    assert server.format_alert(empty)[1].startswith("No new jobs today.")


def test_migrate_to_dynamo(tmp_path):
    import importlib.util

    import boto3
    from moto import mock_aws

    from jobhunt.dynamo_store import DynamoStore
    from jobhunt.models import ReviewStatus

    spec = importlib.util.spec_from_file_location("mig", "scripts/migrate_to_dynamo.py")
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)
    local = server.Store(tmp_path / "m.db")
    local.save_plan(SearchPlan(plan_id="pm", mode="title", titles=["SRE"], keywords=[], locations=["Atlanta"],
                               boards=["greenhouse:acme"], status=PlanStatus.approved))
    local.save_jobs([Job(job_id="greenhouse:acme:1", title="SRE", company="Acme", location="Atlanta", description="x")])
    local.set_review("greenhouse:acme:1", ReviewStatus.shortlisted, "pm", ["Python"])
    prof = tmp_path / "profile.md"
    prof.write_text("resume", encoding="utf-8")
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-1").create_table(
            TableName="t", BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"},
                                  {"AttributeName": "sk", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}])
        cloud = DynamoStore("t", region="us-east-1")
        out = mig.migrate(local, cloud, prof)
        assert out == {"plans": 1, "company_list": False, "jobs": 1, "reviews": 1, "profile": True}
        assert cloud.get_plan("pm").status == PlanStatus.approved
        assert cloud.review_status("greenhouse:acme:1") == ReviewStatus.shortlisted
        assert cloud.get_profile() == "resume"


def test_search_budget_skips_remaining_boards(monkeypatch):
    """When the run time budget is used up, remaining boards are skipped and reported, not waited on."""
    from jobhunt import sources

    monkeypatch.setattr(sources, "SEARCH_BUDGET_SECONDS", 0.01)
    calls = []
    monkeypatch.setattr(sources, "fetch_board", lambda entry, *a, **k: calls.append(entry) or [])
    out = sources.search(["greenhouse:a", "greenhouse:b", "workday:x.wd1.myworkdayjobs.com/t/s"])
    assert out == [] and calls == []
    assert all("time budget" in v for v in sources.last_errors.values()) and len(sources.last_errors) == 3
    assert sources._run_deadline is None   # budget does not leak into the next search
