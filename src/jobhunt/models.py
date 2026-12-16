"""Pydantic schemas: every tool input/output and every LLM response is validated against these.

TailoredResume mirrors the JSON shape the original job-agent asked Claude for
(tailored_summary / tailored_skills / tailored_experience / ats_keywords / cover_letter),
but it is now enforced by structured outputs instead of regex parsing and retries.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum

from pydantic import BaseModel, Field


class JobSummary(BaseModel):
    job_id: str = Field(description="Stable id, e.g. 'greenhouse:stripe:123456', 'url:ab12cd34' or 'manual:ab12cd34'")
    title: str
    company: str
    location: str = ""
    url: str = ""
    posted_date: str = Field(default="", description="yyyy-mm-dd when known ('≤' prefix = at least that old)")


class Job(JobSummary):
    description: str = Field(description="Plain-text job description")


class KeywordList(BaseModel):
    """Structured output from Claude: the ATS keywords a job description screens for."""

    required: list[str] = Field(description="Skills/tools/qualifications the JD requires")
    preferred: list[str] = Field(default_factory=list, description="Nice-to-have keywords")


class AtsScore(BaseModel):
    job_id: str
    score_percent: float = Field(ge=0, le=100)
    matched: list[str]
    missing_required: list[str]
    missing_preferred: list[str]
    method: str = Field(description="'claude-keywords' or 'heuristic' (offline fallback)")


class SkillGroup(BaseModel):
    category: str
    items: list[str]


class ExperienceEntry(BaseModel):
    title: str
    company: str
    duration: str
    bullets: list[str]


class TailoredResume(BaseModel):
    """Structured output from Claude. Must only use facts present in the profile."""

    ats_keywords: list[str] = Field(description="Keywords from the JD that the tailored resume now covers")
    tailored_summary: str = Field(description="3-4 sentences; first names the target role and main JD requirement")
    tailored_skills: list[SkillGroup]
    tailored_experience: list[ExperienceEntry]
    cover_letter: str = Field(description="3 paragraphs, under 300 words")
    unsupported_keywords: list[str] = Field(
        description="JD keywords the profile does NOT support. Listed for the human to confirm; never invented into the resume."
    )


class ApplicationStatus(str, Enum):
    saved = "saved"
    tailored = "tailored"
    applied = "applied"
    interviewing = "interviewing"
    offer = "offer"
    rejected = "rejected"


class Application(BaseModel):
    job_id: str
    status: ApplicationStatus
    notes: str = ""
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


# ---------------- Human-in-the-loop (HITL) workflow ----------------

class SearchPlanDraft(BaseModel):
    """Structured output from Claude when it proposes a search from the profile."""

    titles: list[str] = Field(description="Job titles to search for, most relevant first (3-8)")
    keywords: list[str] = Field(description="Skills used to rank results (5-12)")
    rationale: str = Field(description="One or two sentences on why these titles fit the profile")


class PlanStatus(str, Enum):
    awaiting_approval = "awaiting_approval"
    approved = "approved"
    rejected = "rejected"


class SearchPlan(BaseModel):
    plan_id: str
    mode: str = Field(description="'profile' or 'title'")
    titles: list[str]
    keywords: list[str]
    locations: list[str] = Field(default_factory=list, description="Empty = any location")
    boards: list[str] = Field(default_factory=list, description="e.g. workday:host/tenant/site, greenhouse:stripe")
    companies: dict[str, str] = Field(default_factory=dict, description="board -> company name")
    rationale: str = ""
    status: PlanStatus = PlanStatus.awaiting_approval
    note: str = ""


class ReviewStatus(str, Enum):
    pending_review = "pending_review"
    shortlisted = "shortlisted"
    rejected = "rejected"


class Candidate(JobSummary):
    review_status: ReviewStatus = ReviewStatus.pending_review
    keyword_hits: list[str] = Field(default_factory=list, description="Plan keywords found in the description")
    plan_id: str = ""


class SearchResults(BaseModel):
    plan: SearchPlan
    candidates: list[Candidate]
    next_step: str


class ReviewDecision(BaseModel):
    job_id: str
    decision: ReviewStatus = Field(description="shortlisted or rejected")
    note: str = ""


class DraftStatus(str, Enum):
    awaiting_approval = "awaiting_approval"
    approved = "approved"
    rejected = "rejected"


class PendingApprovals(BaseModel):
    company_lists: list["CompanyList"] = Field(default_factory=list)
    search_plans: list[SearchPlan]
    jobs_to_review: list[Candidate]
    resume_drafts: list[dict]


# ---------------- Step 0: company list ----------------

class Company(BaseModel):
    name: str
    careers_url: str = ""
    industry: str = ""
    board: str = Field(default="", description="workday:host/tenant/site | greenhouse:x | lever:x | other:<host> | ''")
    tier: str = Field(default="", description="A = recent Atlanta tech postings, B = announced expansion, C = Fortune HQ")
    hiring_signal: str = ""
    signal_source: str = ""
    note: str = ""

    @property
    def supported(self) -> bool:
        return self.board.split(":", 1)[0] in ("workday", "greenhouse", "lever")


class CompanyList(BaseModel):
    list_id: str
    region: str
    companies: list[Company]
    status: PlanStatus = PlanStatus.awaiting_approval
    summary: str = ""


PendingApprovals.model_rebuild()
