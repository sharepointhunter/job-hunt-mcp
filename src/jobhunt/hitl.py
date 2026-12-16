"""Human-in-the-loop gates for every agent step.

Workflow (each arrow is a human approval):
  propose_search  ->[human approves/edits plan]->  search runs  ->[human shortlists jobs]->
  score / tailor  ->[human approves resume draft]->  human applies and records it

Two layers:
1. Server-enforced gates: a step refuses to run unless the previous step was approved. This holds no
   matter which client or agent calls the tools, so an AI can never skip a human decision.
2. Elicitation: when the MCP client supports it, approval tools ask the human directly in the
   client UI (a form the model cannot fill in), as a second confirmation.
"""

from __future__ import annotations

import re
import uuid

from mcp.server.elicitation import render_elicitation_schema
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import NoBackChannelError
from mcp_types import ElicitRequest, ElicitRequestFormParams, InputRequiredResult
from pydantic import BaseModel, Field

from . import ats, filters, freshness, guardrails, llm, sources
from .config import settings
from .models import Candidate, Job, ReviewStatus, SearchPlan


class GateError(ToolError):
    """Raised when a step is attempted before the required human approval (message is shown to the client)."""


# ---------- elicitation forms (MCP allows only primitive fields) ----------

class PlanConfirmation(BaseModel):
    approve: bool = Field(description="Run this search?")
    add_titles: str = Field(default="", description="Extra titles, comma-separated (optional)")
    locations: str = Field(default="", description="Locations, comma-separated (optional, replaces plan)")


class CompanyListConfirmation(BaseModel):
    approve: bool = Field(description="Use this company list?")
    remove: str = Field(default="", description="Companies to drop, comma-separated (optional)")


class ResumeConfirmation(BaseModel):
    approve: bool = Field(description="Approve this resume draft?")
    feedback: str = Field(default="", description="What to change (optional)")


def _csv(text: str) -> list[str]:
    return [t.strip() for t in text.split(",") if t.strip()]


async def ask_human(ctx, key: str, message: str, schema: type[BaseModel]):
    """Ask the human directly through the MCP client, bypassing the AI model.

    Returns:
      - the human's answer (an instance of `schema`), or
      - an InputRequiredResult that the tool must return as-is: the client shows the form to the human
        and calls the tool again with the answer (stateless HTTP / Lambda friendly), or
      - None when the client cannot show forms; the server-side gates still apply.
    """
    if ctx is None:
        return None
    responses = ctx.input_responses or {}
    if key in responses:  # second round: the human already answered
        r = responses[key]
        if getattr(r, "action", None) == "accept" and getattr(r, "content", None) is not None:
            return schema.model_validate(r.content)
        return schema.model_validate({"approve": False})
    caps = ctx.client_capabilities
    if not caps or getattr(caps, "elicitation", None) is None:
        return None
    try:  # older protocol: ask over the live connection
        result = await ctx.elicit(message, schema)
        if result.action == "accept" and result.data is not None:
            return result.data
        return schema.model_validate({"approve": False})
    except NoBackChannelError:  # newer, stateless protocol: return the question, the client retries
        form = ElicitRequestFormParams(message=message, requested_schema=render_elicitation_schema(schema))
        return InputRequiredResult(input_requests={key: ElicitRequest(params=form)})


# ---------- step 1: plan ----------

def build_plan(mode: str, profile: str, title: str, locations: list[str], boards: list[str],
               companies: dict[str, str]) -> SearchPlan:
    """boards: explicit boards from the caller; otherwise every searchable company in the approved list."""
    if mode not in ("profile", "title"):
        raise guardrails.GuardrailError("mode must be 'profile' or 'title'.")
    if mode == "title" and not title.strip():
        raise guardrails.GuardrailError("Give a title when mode='title'.")
    guardrails.check_text(title or "x", field="title", limit=200)

    if llm.available():
        draft = llm.propose_plan(profile, title if mode == "title" else "")
        titles, keywords, rationale = draft.titles, draft.keywords, draft.rationale
        if mode == "title" and title not in titles:
            titles = [title, *titles]
    else:  # offline fallback: derive from the profile text
        found = [t for t in filters.INCLUDE_TERMS if re.search(rf"\b{re.escape(t)}\b", profile, re.I)]
        titles = [title] if mode == "title" else (found[:6] or filters.INCLUDE_TERMS[:5])
        keywords = ats.heuristic_keywords(Job(job_id="profile", title="", company="", description=profile)).required[:10]
        rationale = "Derived from titles and skills that appear in the profile (offline mode)."

    return SearchPlan(
        plan_id=f"plan-{uuid.uuid4().hex[:8]}", mode=mode, titles=list(dict.fromkeys(titles))[:10],
        keywords=keywords[:15], locations=locations, boards=boards or list(companies), rationale=rationale,
        companies={b: companies.get(b, "") for b in (boards or list(companies))},
    )


# ---------- step 2: run an approved plan ----------

_LEAD_WORDS = re.compile(r"^(?:(?:senior|lead|principal|staff|chief) )+")
_MULTI_LOC = re.compile(r"\b\d+\s+locations\b", re.I)


def _core(title: str) -> str:
    """Lower-case, 'Sr.' -> 'senior', 'SRE' -> 'site reliability engineer', punctuation -> spaces."""
    t = re.sub(r"\bsr\b\.?", "senior", title.lower())
    t = re.sub(r"\bsre\b", "site reliability engineer", t)
    return " ".join(re.sub(r"[^a-z0-9/+]+", " ", t).split())


def _title_ok(job_title: str, titles: list[str]) -> bool:
    """Match the plan title's core role, ignoring leading seniority words, so 'Senior Site Reliability
    Engineer' also finds 'Sr. SRE', 'Site Reliability Engineer III' and 'Lead SRE'."""
    if filters._has_term(job_title, filters.EXCLUDE_TERMS):
        return False
    jt = _core(job_title)
    for x in titles:
        core = _LEAD_WORDS.sub("", _core(x))
        if core and re.search(rf"(?<![a-z0-9]){re.escape(core)}(?![a-z0-9])", jt):
            return True
    return False


def _location_ok(location: str, locations: list[str], title: str = "") -> bool:
    if not locations:
        return True
    loc = location.lower()
    if any(l.lower() in loc for l in locations):
        return True
    return any(l.lower() == "remote" for l in locations) and "remote" in title.lower()


def run_plan(plan: SearchPlan, limit: int = 25, skip_ids: frozenset[str] | set[str] = frozenset()
             ) -> list[tuple[Job, list[str]]]:
    """skip_ids: jobs already seen; Workday skips their detail calls (the daily check only wants new jobs)."""
    if not plan.boards:
        raise guardrails.GuardrailError(
            "The plan has no job boards. Approve it with boards like ['greenhouse:<company>', 'lever:<company>'].")
    if len(plan.boards) > 30:
        raise guardrails.GuardrailError("At most 30 boards per search.")
    def keep(title: str, location: str, posted: str) -> bool:  # Workday pre-filter: detail calls only for matches
        return (_title_ok(title, plan.titles)
                and (_location_ok(location, plan.locations, title) or bool(_MULTI_LOC.search(location)))
                and freshness.is_recent(posted, settings.max_job_age_days))

    jobs = sources.search(plan.boards, limit=5000, companies=plan.companies, search_terms=plan.titles, keep=keep,
                          skip_ids=skip_ids)
    ranked = []
    for job in jobs:
        if _title_ok(job.title, plan.titles) and _location_ok(job.location, plan.locations, job.title):
            text = job.description.lower()
            hits = [k for k in plan.keywords if k.lower() in text]
            ranked.append((job.model_copy(update={"description": job.description[: guardrails.MAX_DESCRIPTION_CHARS]}), hits))
    ranked.sort(key=lambda pair: len(pair[1]), reverse=True)
    # drop stale postings (MAX_JOB_AGE_DAYS) and the same role posted for several locations; best match wins
    ranked = freshness.filter_fresh(ranked, settings.max_job_age_days, key=lambda pair: pair[0])
    return ranked[: min(limit, 50)]


# ---------- gates ----------

def require_company_list(approved) -> None:
    if approved is None:
        raise GateError("No approved company list yet. Run propose_company_list and approve it first "
                        "(or pass explicit boards to propose_search).")


def require_shortlisted(status: ReviewStatus | None, job_id: str) -> None:
    if status != ReviewStatus.shortlisted:
        raise GateError(
            f"Job '{job_id}' is {status.value if status else 'not reviewed'}. "
            "A human must shortlist it with review_jobs before it can be scored or tailored.")


def summarize(candidates: list[Candidate]) -> str:
    if not candidates:
        return "No matching jobs. Edit the plan (titles, locations, boards) and propose again."
    return (f"{len(candidates)} jobs are waiting for your review. Shortlist or reject them with review_jobs; "
            "only shortlisted jobs can be scored or tailored.")
