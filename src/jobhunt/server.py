"""Job Hunt MCP server.

Exposes the job-hunt workflow as MCP tools so any MCP client (Claude Desktop, Claude Code,
or our own orchestrator agent) can discover and call them.

Run locally for Claude Desktop:   python -m jobhunt.server --transport stdio
Run as an HTTP service (Docker):  python -m jobhunt.server --transport http
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import os
from contextlib import contextmanager

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import InputRequiredResult
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.responses import JSONResponse

import csv
import io

from . import ats, companies, devreload, fetch, freshness, guardrails, hitl, llm, sources
from .config import settings
from .guardrails import GuardrailReport
from .models import (Application, ApplicationStatus, AtsScore, Candidate, Company, CompanyList, DraftStatus, Job,
                     PendingApprovals,
                     PlanStatus, ReviewDecision, ReviewStatus, SearchPlan, SearchResults, TailoredResume)
from .store import Store, make_store

mcp = MCPServer(
    name="job-hunt",
    instructions=(
        "Human-in-the-loop job search. Every step needs the human's approval and the server enforces it: "
        "0) propose_company_list -> show the companies and detected job systems, WAIT for the human -> "
        "approve_company_list with their edits. "
        "1) propose_search (from the profile or a title) -> show the plan and WAIT for the human -> "
        "approve_search_plan only with the human's decision and edits. "
        "2) Show the candidate jobs -> review_jobs with the human's shortlist/reject choices. "
        "3) score_ats_match / tailor_resume work only on shortlisted jobs. "
        "4) Show the resume draft and guardrail report -> approve_resume only with the human's decision. "
        "5) The human applies; record it with track_application. Never approve, shortlist or apply on the "
        "human's behalf, and never submit applications."
    ),
)
store = make_store(settings)


def _profile() -> str:
    """Master resume, from the first source that has it: PROFILE_TEXT, data/profile.md (local),
    or the database (uploaded with scripts/upload_profile.py; used on Lambda)."""
    text = settings.profile_text
    if not text and settings.profile_path.exists():
        text = settings.profile_path.read_text(encoding="utf-8")
    if not text:
        text = store.get_profile()
    if not text:
        raise FileNotFoundError("No profile found. Copy data/profile.example.md to data/profile.md "
                                "or run scripts/upload_profile.py.")
    return guardrails.check_text(text, field="profile", limit=guardrails.MAX_PROFILE_CHARS)


@contextmanager
def audited(tool: str, target: str = ""):
    """Guardrail 6: record every tool call and its outcome. Locally, also pick up code edits first."""
    try:
        devreload.reload_changed()
        yield
    except ToolError as e:
        store.audit(tool, target, "blocked" if isinstance(e, (hitl.GateError, guardrails.GuardrailError)) else "error",
                    f"{type(e).__name__}: {e}")
        raise
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as e:
        store.audit(tool, target, "error", f"{type(e).__name__}: {e}")
        raise ToolError(str(e).strip("'\"")) from e  # show the reason to the client instead of a generic error
    except Exception as e:
        store.audit(tool, target, "error", f"{type(e).__name__}: {e}")
        raise
    store.audit(tool, target, "ok")


class TailoringResult(BaseModel):
    draft_id: str
    status: DraftStatus = DraftStatus.awaiting_approval
    resume: TailoredResume
    guardrails: GuardrailReport
    needs_human_review: bool = Field(description="True when guardrails removed or flagged anything")


def _short_id(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:10]


@mcp.tool()
def propose_company_list(region: str = "Atlanta, GA", detect_ats: bool = True,
                         tiers: list[str] | None = None) -> CompanyList:
    """Step 0 (company agent): propose the target company list for a region and detect each company's
    hiring system (Workday / Greenhouse / Lever are searchable; others need manual URLs).
    tiers: optional filter, e.g. ["A"] = only companies with recent Atlanta tech postings.
    Show the list to the human and wait for their decision before calling approve_company_list."""
    with audited("propose_company_list", region):
        return store.save_company_list(companies.build_company_list(region, detect_ats, tiers))


@mcp.tool()
async def approve_company_list(list_id: str, approve: bool, remove: list[str] | None = None,
                               add: list[Company] | None = None, set_boards: dict[str, str] | None = None,
                               ctx: Context | None = None) -> CompanyList | InputRequiredResult:
    """Human decision on a company list, with optional edits. Call ONLY with the human's explicit answer.

    remove: company names to drop. add: new companies. set_boards: {company name: board}, e.g.
    {"UPS": "workday:ups.wd5.myworkdayjobs.com/ups/UPS_Careers"} after the human finds the jobs site.
    """
    with audited("approve_company_list", f"{list_id} approve={approve}"):
        cl = store.get_company_list(list_id)
        if cl.status != PlanStatus.awaiting_approval:
            raise hitl.GateError(f"Company list {list_id} is already {cl.status.value}.")
        cl = companies.apply_edits(cl, remove or [], add or [], set_boards or {})
        if approve:
            answer = await hitl.ask_human(ctx, "approve_company_list",
                                          f"Use this list of {len(cl.companies)} companies?\n{cl.summary}",
                                          hitl.CompanyListConfirmation)
            if isinstance(answer, InputRequiredResult):
                return answer
            if answer is not None:
                approve = answer.approve
                if answer.remove:
                    cl = companies.apply_edits(cl, hitl._csv(answer.remove), [], {})
        cl.status = PlanStatus.approved if approve else PlanStatus.rejected
        return store.save_company_list(cl)


@mcp.tool()
def list_companies() -> CompanyList | None:
    """The currently approved company list (None if nothing is approved yet)."""
    return store.approved_company_list()


@mcp.tool()
def propose_search(mode: str = "profile", title: str = "", locations: list[str] | None = None,
                   boards: list[str] | None = None) -> SearchPlan:
    """Step 1 (search agent): propose a job-search plan. Nothing is searched yet.

    mode='profile' derives titles and skills from the master profile; mode='title' starts from `title`.
    locations: e.g. ["Atlanta", "Remote"]. boards: e.g. ["greenhouse:stripe", "lever:netflix"].
    By default it searches every searchable company in the approved company list (Step 0).
    Show the plan to the human and wait for their decision before calling approve_search_plan.
    """
    with audited("propose_search", f"{mode}:{title}"):
        approved = store.approved_company_list()
        if not boards:
            hitl.require_company_list(approved)
        company_boards = {c.board: c.name for c in approved.companies if c.supported} if approved else {}
        plan = hitl.build_plan(mode, _profile(), title, locations or [], boards or [], company_boards)
        return store.save_plan(plan)


@mcp.tool()
async def approve_search_plan(plan_id: str, approve: bool, titles: list[str] | None = None,
                              keywords: list[str] | None = None, locations: list[str] | None = None,
                              boards: list[str] | None = None, note: str = "",
                              ctx: Context | None = None) -> SearchResults | InputRequiredResult:
    """Human decision on a search plan, with optional edits. Call ONLY with the human's explicit answer.

    If approved, the search runs and every result is saved as 'pending_review' for the human to shortlist.
    """
    with audited("approve_search_plan", f"{plan_id} approve={approve}"):
        plan = store.get_plan(plan_id)
        if plan.status != PlanStatus.awaiting_approval:
            raise hitl.GateError(f"Plan {plan_id} is already {plan.status.value}. Propose a new search.")
        edits = {k: v for k, v in {"titles": titles, "keywords": keywords, "locations": locations,
                                   "boards": boards}.items() if v is not None}
        plan = plan.model_copy(update={**edits, "note": note})
        if approve:
            answer = await hitl.ask_human(
                ctx, "approve_search_plan", f"Run this job search?\nTitles: {', '.join(plan.titles)}\nLocations: "
                     f"{', '.join(plan.locations) or 'any'}\nBoards: {', '.join(plan.boards) or '(none)'}",
                hitl.PlanConfirmation)
            if isinstance(answer, InputRequiredResult):
                return answer
            if answer is not None:
                approve = answer.approve
                if answer.add_titles:
                    plan.titles = list(dict.fromkeys([*plan.titles, *hitl._csv(answer.add_titles)]))
                if answer.locations:
                    plan.locations = hitl._csv(answer.locations)
        if not approve:
            plan.status = PlanStatus.rejected
            store.save_plan(plan)
            return SearchResults(plan=plan, candidates=[], next_step="Plan rejected. Propose a new search.")
        plan.status = PlanStatus.approved
        store.save_plan(plan)
        found = hitl.run_plan(plan)
        store.save_jobs([job for job, _ in found])
        for job, hits in found:
            if store.review_status(job.job_id) is None:
                store.set_review(job.job_id, ReviewStatus.pending_review, plan.plan_id, hits)
        candidates = store.candidates(plan_id=plan.plan_id)
        return SearchResults(plan=plan, candidates=candidates, next_step=hitl.summarize(candidates))


@mcp.tool()
def review_jobs(decisions: list[ReviewDecision]) -> list[Candidate]:
    """Step 2 (human review): record the human's shortlist/reject decision for each job.
    Call ONLY with decisions the human made."""
    with audited("review_jobs", f"{len(decisions)} decisions"):
        for d in decisions:
            if d.decision == ReviewStatus.pending_review:
                raise guardrails.GuardrailError("Decision must be 'shortlisted' or 'rejected'.")
            store.get_job(d.job_id)
            store.set_review(d.job_id, d.decision, note=d.note[:500])
        return store.candidates(status=ReviewStatus.shortlisted)


@mcp.tool()
def list_candidates(status: ReviewStatus | None = None) -> list[Candidate]:
    """List jobs by review status (pending_review, shortlisted, rejected)."""
    return store.candidates(status=status)


class NewJob(BaseModel):
    job_id: str
    company: str
    title: str
    location: str = ""
    posted_date: str = ""
    url: str = ""
    matched: list[str] = Field(default_factory=list)


class NewJobsReport(BaseModel):
    plans_checked: list[str]
    new_count: int
    new_jobs: list[NewJob]
    board_errors: dict[str, str] = Field(default_factory=dict, description="Job sites that failed this run")
    next_step: str


def _save_daily_list(jobs: list) -> str:
    """Append this check's new jobs to data/daily/YYYY-MM-DD.csv (one file per day; created even when empty).
    Best effort: a failed write never fails the check. Returns the file path, or '' on failure."""
    import datetime as _dt
    try:
        folder = settings.db_path.parent / "daily"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{_dt.date.today().isoformat()}.csv"
        is_new = not path.exists()
        with path.open("a", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            if is_new:
                w.writerow(["Checked At", "Company", "Job Title", "Location", "Date Posted", "URL", "Job ID",
                            "Matched Keywords"])
            stamp = _dt.datetime.now().strftime("%H:%M")
            for j in jobs:
                w.writerow([stamp, j.company, j.title, j.location, j.posted_date, j.url, j.job_id,
                            "; ".join(j.matched)])
        return str(path)
    except OSError:
        return ""


@mcp.tool()
def check_new_jobs(plan_id: str = "") -> NewJobsReport:
    """Daily alert: re-run search plan(s) the human ALREADY approved and return only jobs not seen before.
    New jobs are saved as 'pending_review'; nothing is shortlisted, scored or applied to automatically.
    plan_id: one approved plan, or empty for every approved plan."""
    with audited("check_new_jobs", plan_id or "all approved plans"):
        plans = [store.get_plan(plan_id)] if plan_id else store.plans_with_status(PlanStatus.approved.value)
        plans = [p for p in plans if p.status == PlanStatus.approved]
        if not plans:
            raise hitl.GateError("No approved search plan yet. Propose a search and approve it first.")
        new: dict[str, NewJob] = {}
        errors: dict[str, str] = {}
        seen = {c.job_id for c in store.candidates()}  # known jobs: skip their Workday detail calls
        for plan in plans:
            found = hitl.run_plan(plan, skip_ids=seen)
            errors.update({plan.companies.get(b) or b: e for b, e in sources.last_errors.items()})
            fresh = [(j, h) for j, h in found if store.review_status(j.job_id) is None and j.job_id not in new]
            store.save_jobs([j for j, _ in fresh])
            for j, h in fresh:
                store.set_review(j.job_id, ReviewStatus.pending_review, plan.plan_id, h)
                new[j.job_id] = NewJob(job_id=j.job_id, company=j.company, title=j.title, location=j.location,
                                       posted_date=j.posted_date or "", url=j.url, matched=list(h or []))
        jobs = sorted(new.values(), key=lambda x: x.posted_date, reverse=True)
        saved = _save_daily_list(jobs)
        step = ("Show these to the human; shortlist only the ones they pick (review_jobs)." if jobs
                else "No new jobs since the last check.") + (f" Daily list: {saved}" if saved else "")
        if errors:
            step += f" {len(errors)} job sites failed and were skipped: {', '.join(sorted(errors))}."
        return NewJobsReport(plans_checked=[p.plan_id for p in plans], new_count=len(jobs), new_jobs=jobs,
                             board_errors=errors, next_step=step)


class JobCheck(BaseModel):
    job_id: str
    company: str
    title: str
    url: str = ""
    status: str = Field(description="open, closed or unknown")
    reason: str


class VerifyReport(BaseModel):
    checked: int
    open: int
    closed: int
    unknown: int
    jobs: list[JobCheck]
    next_step: str


@mcp.tool()
def verify_jobs(status: ReviewStatus = ReviewStatus.shortlisted, job_ids: list[str] | None = None,
                limit: int = 15) -> VerifyReport:
    """Check whether jobs are still open on the company's own job system (Greenhouse, Lever, Workday API;
    other sites by page). Default: the shortlisted jobs. Reports only: it never rejects a job; the human
    decides with review_jobs. Run it before tailoring a resume."""
    with audited("verify_jobs", ",".join(job_ids or []) or status.value):
        if job_ids:
            jobs = [store.get_job(j) for j in job_ids[:50]]
        else:
            jobs = [store.get_job(c.job_id) for c in store.candidates(status=status)[: max(1, min(limit, 50))]]
        rows = [JobCheck(job_id=j.job_id, company=j.company, title=j.title, url=j.url, status=s, reason=r)
                for j, s, r in freshness.check_many(jobs)]
        rows.sort(key=lambda x: ("closed", "unknown", "open").index(x.status))
        count = {k: sum(r.status == k for r in rows) for k in ("open", "closed", "unknown")}
        step = (f"{count['closed']} closed: ask the human whether to reject them with review_jobs. "
                if count["closed"] else "") + \
               (f"{count['unknown']} could not be checked: the human should open those links. "
                if count["unknown"] else "") + ("All checked jobs are open." if rows and not
                                                 (count["closed"] or count["unknown"]) else "")
        return VerifyReport(checked=len(rows), **count, jobs=rows, next_step=step.strip() or "No jobs to check.")


@mcp.tool()
def fetch_job_from_url(url: str) -> Job:
    """Fetch a job the human chose from a careers page URL (Workday, Greenhouse, Lever, iCIMS, ...).
    The human picked it, so it is shortlisted directly."""
    with audited("fetch_job_from_url", url):
        data = fetch.fetch_job(url)  # SSRF guardrail runs inside, on every redirect hop
        if not data["description"]:
            raise ValueError("Could not read a description from that page (it may need JavaScript). Use add_job_from_text.")
        job = Job(job_id=f"url:{_short_id(url)}", **data)
        store.save_jobs([job])
        store.set_review(job.job_id, ReviewStatus.shortlisted, note="added by the human from a URL")
    return job


@mcp.tool()
def add_job_from_text(title: str, company: str, description: str, url: str = "", location: str = "") -> Job:
    """Save a job the human pasted (e.g. from LinkedIn). The human chose it, so it is shortlisted directly."""
    guardrails.check_text(description, field="description")
    guardrails.check_text(title, field="title", limit=200)
    guardrails.check_text(company, field="company", limit=200)
    with audited("add_job_from_text", f"{company}: {title}"):
        job = Job(job_id=f"manual:{_short_id(company + title + description[:200])}", title=title, company=company,
                  description=description, url=url, location=location)
        store.save_jobs([job])
        store.set_review(job.job_id, ReviewStatus.shortlisted, note="pasted by the human")
    return job


@mcp.tool()
def export_job_list(status: ReviewStatus | None = None, plan_id: str = "", description_chars: int = 1500) -> str:
    """Export jobs as CSV: Company, Job Title, Location, Date Posted, URL, Review Status, Job Description.
    Filter by review status and/or search plan. Descriptions are trimmed to description_chars."""
    rows = store.jobs_for_export(status.value if status else None, plan_id or None)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Company", "Job Title", "Location", "Date Posted", "URL", "Review Status", "Job Description"])
    for r in rows:
        w.writerow([r["company"], r["title"], r["location"], r["posted_date"], r["url"], r["status"],
                    (r["description"] or "")[: max(0, min(description_chars, 20000))]])
    return buf.getvalue()


@mcp.tool()
def get_job(job_id: str) -> Job:
    """Return a saved job with its full description."""
    return store.get_job(job_id)


@mcp.tool()
def score_ats_match(job_id: str) -> AtsScore:
    """Step 3: score how well the profile covers a SHORTLISTED job's ATS keywords, and list what is missing."""
    with audited("score_ats_match", job_id):
        job = store.get_job(job_id)
        hitl.require_shortlisted(store.review_status(job_id), job_id)
        return ats.score(job, _profile())


@mcp.tool()
def tailor_resume(job_id: str) -> TailoringResult:
    """Step 3: tailor the master profile to a SHORTLISTED job with Claude. Returns a DRAFT for human approval.

    Guardrails: the JD is treated as untrusted (prompt-injection phrases are flagged and fenced),
    and the output is grounded against the profile; any skill, keyword, employer or metric that the
    profile does not support is removed and reported for human review.
    """
    if not llm.available():
        raise ToolError("ANTHROPIC_API_KEY is not set.")
    with audited("tailor_resume", job_id):
        job = store.get_job(job_id)
        hitl.require_shortlisted(store.review_status(job_id), job_id)
        profile = _profile()
        report = GuardrailReport(injection_flags=guardrails.injection_flags(job.description))
        missing = ats.score(job, profile)
        draft = llm.tailor(job, profile, missing.missing_required + missing.missing_preferred)
        resume = guardrails.ground(draft, profile, report)
        result = TailoringResult(draft_id=f"draft-{_short_id(job_id + resume.tailored_summary)}", resume=resume,
                                 guardrails=report, needs_human_review=not report.clean)
        store.save_draft(result.draft_id, job_id, result.model_dump_json(), DraftStatus.awaiting_approval.value)
    return result


@mcp.tool()
async def approve_resume(draft_id: str, approve: bool, feedback: str = "",
                         ctx: Context | None = None) -> dict | InputRequiredResult:
    """Step 4 (human review): the human approves or rejects a tailored resume draft.
    Call ONLY with the human's explicit decision. Rejected drafts keep the feedback for the next attempt."""
    with audited("approve_resume", f"{draft_id} approve={approve}"):
        draft = store.get_draft(draft_id)
        if draft["status"] != DraftStatus.awaiting_approval.value:
            raise hitl.GateError(f"Draft {draft_id} is already {draft['status']}.")
        if approve:
            answer = await hitl.ask_human(ctx, "approve_resume",
                                          f"Approve the resume draft {draft_id} for job {draft['job_id']}?",
                                          hitl.ResumeConfirmation)
            if isinstance(answer, InputRequiredResult):
                return answer
            if answer is not None:
                approve, feedback = answer.approve, answer.feedback or feedback
        status = DraftStatus.approved if approve else DraftStatus.rejected
        store.save_draft(draft_id, draft["job_id"], draft["body"], status.value, feedback[:2000])
        if approve:
            store.upsert_application(Application(job_id=draft["job_id"], status=ApplicationStatus.tailored,
                                                 notes=f"resume {draft_id} approved"))
        return {"draft_id": draft_id, "job_id": draft["job_id"], "status": status.value, "feedback": feedback,
                "next_step": "Apply yourself, then record it with track_application." if approve
                else "Draft rejected. Call tailor_resume again; your feedback is saved."}


@mcp.tool()
def get_pending_approvals() -> PendingApprovals:
    """Everything waiting for a human decision: search plans, jobs to review, and resume drafts."""
    return PendingApprovals(company_lists=store.company_lists_with_status(PlanStatus.awaiting_approval.value),
                            search_plans=store.plans_with_status(PlanStatus.awaiting_approval.value),
                            jobs_to_review=store.candidates(status=ReviewStatus.pending_review),
                            resume_drafts=store.drafts_with_status(DraftStatus.awaiting_approval.value))


@mcp.tool()
def track_application(job_id: str, status: ApplicationStatus, notes: str = "") -> Application:
    """Record or update an application's status (saved, tailored, applied, interviewing, offer, rejected)."""
    with audited("track_application", f"{job_id} -> {status.value}"):
        store.get_job(job_id)  # fail clearly on unknown ids
        return store.upsert_application(Application(job_id=job_id, status=status, notes=notes[:2000]))


@mcp.tool()
def list_applications(status: ApplicationStatus | None = None) -> list[Application]:
    """List tracked applications, newest first, optionally filtered by status."""
    return store.list_applications(status)


@mcp.tool()
def get_audit_log(limit: int = 50) -> list[dict]:
    """Return the most recent tool calls and their outcomes (guardrail audit trail)."""
    return store.recent_audit(min(limit, 500))


@mcp.resource("profile://master")
def master_profile() -> str:
    """The candidate's master resume (Markdown)."""
    return _profile()


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


# ---------- daily cloud alert (separate Lambda, no public URL, started by EventBridge Scheduler) ----------

def _daily_enabled() -> bool:
    return os.getenv("DAILY_MODE", "") == "1"


def format_alert(report: "NewJobsReport | None", error: str = "") -> tuple[str, str]:
    """Plain-text email (subject, body) for the daily alert."""
    if error:
        return "Job alert: action needed", f"The daily job check could not run:\n{error}\n"
    if not report.new_count:
        body = "No new jobs today."
    else:
        lines = [f"{j.company} | {j.title} | {j.location or '-'} | posted {j.posted_date or '?'}\n  {j.url}"
                 for j in report.new_jobs]
        body = (f"{report.new_count} new job(s):\n\n" + "\n\n".join(lines) +
                "\n\nOpen Claude and say which ones to shortlist.")
    if report.board_errors:
        body += f"\n\nSkipped (site errors): {', '.join(sorted(report.board_errors))}"
    return f"Job alert: {report.new_count} new job(s)", body + "\n"


def run_daily_alert() -> dict:
    """Run check_new_jobs and email the result through SNS (ALERT_TOPIC_ARN). Never raises."""
    try:
        report, error = check_new_jobs(), ""
    except Exception as e:  # noqa: BLE001 - the alert itself must still go out
        report, error = None, f"{type(e).__name__}: {str(e)[:500]}"
    subject, body = format_alert(report, error)
    topic = os.getenv("ALERT_TOPIC_ARN", "")
    sent = False
    if topic:
        import boto3

        boto3.client("sns").publish(TopicArn=topic, Subject=subject[:100], Message=body)
        sent = True
    return {"subject": subject, "new_count": report.new_count if report else 0, "emailed": sent, "error": error}


@mcp.custom_route("/events", methods=["POST"])
async def scheduled_event(_: Request) -> JSONResponse:
    """Lambda Web Adapter forwards non-HTTP events (the daily schedule) here. Only on the daily function."""
    if not _daily_enabled():
        return JSONResponse({"error": "not found"}, status_code=404)
    import anyio

    return JSONResponse(await anyio.to_thread.run_sync(run_daily_alert))


class BearerAuth:
    """Require 'Authorization: Bearer <MCP_API_KEY>' on every request except /health."""

    def __init__(self, app, token: str):
        self.app, self.token = app, token.encode()

    async def __call__(self, scope, receive, send):
        # /events is open only on the daily function, which has no URL: just the Lambda adapter can reach it
        open_paths = {"/health", "/events"} if _daily_enabled() else {"/health"}
        if scope["type"] == "http" and scope["path"] not in open_paths:
            header = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(header, b"Bearer " + self.token):
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def http_app():
    if not settings.mcp_api_key:
        raise RuntimeError("MCP_API_KEY must be set when serving over HTTP.")
    # Host-header (DNS-rebinding) protection. "*" turns it off, e.g. for the first cloud deploy before the
    # service hostname is known; bearer-token auth still protects every request.
    if "*" in settings.allowed_hosts:
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    else:
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[h for host in settings.allowed_hosts for h in (host, f"{host}:*")],
            allowed_origins=[],
        )
    app = mcp.streamable_http_app(stateless_http=True, json_response=True, transport_security=security, host="0.0.0.0")
    return BearerAuth(app, settings.mcp_api_key)


def main() -> None:
    parser = argparse.ArgumentParser(description="Job Hunt MCP server")
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    args = parser.parse_args()
    if args.transport == "stdio":
        devreload.enable()  # local only: code edits apply on the next tool call, no Claude Desktop restart
        mcp.run("stdio")
    else:
        import uvicorn

        uvicorn.run(http_app(), host="0.0.0.0", port=settings.port)


if __name__ == "__main__":
    main()
