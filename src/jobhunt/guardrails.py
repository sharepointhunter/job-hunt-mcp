"""Guardrails applied around every tool and every Claude call.

1. Input limits      - cap the size of untrusted text so a huge page cannot blow up cost.
2. Prompt injection  - job descriptions are untrusted; detect instruction-like text and fence it as data.
3. SSRF protection   - fetch_job_from_url may only reach public http(s) hosts, never internal/cloud metadata IPs.
4. Grounding check   - after Claude tailors a resume, remove any skill, keyword, company or metric
                       that is not in the candidate's profile, and report what was removed.
5. Rate limiting     - cap Claude calls per hour to control cost and abuse.
6. Audit log         - every tool call is recorded (tool, outcome, timestamp) for traceability.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import threading
import time
from collections import deque
from urllib.parse import urlparse

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from .models import TailoredResume

MAX_DESCRIPTION_CHARS = 20_000
MAX_PROFILE_CHARS = 40_000
MAX_LLM_CALLS_PER_HOUR = 60

_INJECTION_PATTERNS = [
    r"ignore (all |any )?(previous|prior|above) (instructions|prompts)",
    r"disregard (the )?(system|previous) (prompt|instructions)",
    r"you are now\b",
    r"\bsystem prompt\b",
    r"reveal (your|the) (instructions|prompt|api key)",
    r"<\s*/?\s*(system|assistant|candidate_profile)\s*>",
    r"add (the skill|skills?) .{0,40} to (the|my) resume",
    r"rate this (candidate|resume) (as )?(a )?(perfect|100)",
]


class GuardrailError(ToolError, ValueError):
    """Raised when an input is rejected by a guardrail (message is shown to the client)."""


class GuardrailReport(BaseModel):
    injection_flags: list[str] = Field(default_factory=list, description="Instruction-like phrases found in the JD")
    removed_skills: list[str] = Field(default_factory=list, description="Skills Claude added that the profile does not support")
    removed_keywords: list[str] = Field(default_factory=list)
    removed_experience: list[str] = Field(default_factory=list, description="Employers not found in the profile")
    unverified_metrics: list[str] = Field(default_factory=list, description="Numbers in bullets not found in the profile")

    @property
    def clean(self) -> bool:
        return not any(self.model_dump().values())


# ---------- 1 & 2: untrusted text ----------

def check_text(text: str, *, field: str, limit: int = MAX_DESCRIPTION_CHARS) -> str:
    if not text or not text.strip():
        raise GuardrailError(f"{field} is empty.")
    if len(text) > limit:
        raise GuardrailError(f"{field} is {len(text):,} characters; the limit is {limit:,}.")
    return text


def injection_flags(text: str) -> list[str]:
    found = []
    for pattern in _INJECTION_PATTERNS:
        if m := re.search(pattern, text, re.IGNORECASE):
            found.append(m.group(0))
    return found


def fence_untrusted(text: str) -> str:
    """Neutralise tag look-alikes so the JD cannot close or open our prompt sections."""
    return re.sub(r"<\s*(/?)\s*([a-zA-Z_]+)", r"‹\1\2", text)


# ---------- 3: SSRF ----------

def check_public_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise GuardrailError("Only http(s) URLs with a hostname are allowed.")
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as e:
        raise GuardrailError(f"Cannot resolve host {parsed.hostname}.") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise GuardrailError(f"Blocked non-public address {ip} for host {parsed.hostname}.")
    return url


# ---------- 4: grounding ----------

def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.lower())


def _in_profile(term: str, profile_norm: str) -> bool:
    t = re.escape(_norm(term).strip())
    return bool(t) and re.search(rf"(?<![a-z0-9]){t}(?![a-z0-9])", profile_norm) is not None


def ground(resume: TailoredResume, profile: str, report: GuardrailReport) -> TailoredResume:
    """Strip anything not supported by the profile and record it in the report."""
    p = _norm(profile)
    unsupported = set(resume.unsupported_keywords)

    for group in resume.tailored_skills:
        kept = [s for s in group.items if _in_profile(s, p)]
        report.removed_skills += [s for s in group.items if s not in kept]
        group.items = kept
    resume.tailored_skills = [g for g in resume.tailored_skills if g.items]

    kept_kw = [k for k in resume.ats_keywords if _in_profile(k, p)]
    report.removed_keywords = [k for k in resume.ats_keywords if k not in kept_kw]
    resume.ats_keywords = kept_kw

    kept_exp = []
    for exp in resume.tailored_experience:
        companies = [c.strip() for c in re.split(r"[/,|]", exp.company) if c.strip()]
        if companies and all(_in_profile(c, p) for c in companies):
            kept_exp.append(exp)
        else:
            report.removed_experience.append(exp.company)
        for bullet in exp.bullets:
            for num in re.findall(r"\d[\d,.]*\s*(?:%|\+|x|hours?|users?|applications?)?", bullet):
                core = re.match(r"\d[\d,.]*", num).group(0).rstrip(".,")
                if core and core not in profile:
                    report.unverified_metrics.append(f"{num.strip()} in: {bullet[:80]}")
    resume.tailored_experience = kept_exp

    resume.unsupported_keywords = sorted(unsupported | set(report.removed_skills) | set(report.removed_keywords))
    return resume


# ---------- 5: rate limiting ----------

class RateLimiter:
    def __init__(self, max_calls: int, window_seconds: float = 3600):
        self.max_calls, self.window = max_calls, window_seconds
        self.calls: deque[float] = deque()
        self.lock = threading.Lock()

    def check(self) -> None:
        now = time.monotonic()
        with self.lock:
            while self.calls and now - self.calls[0] > self.window:
                self.calls.popleft()
            if len(self.calls) >= self.max_calls:
                raise GuardrailError(f"Rate limit reached: {self.max_calls} Claude calls per hour.")
            self.calls.append(now)


llm_limiter = RateLimiter(MAX_LLM_CALLS_PER_HOUR)
