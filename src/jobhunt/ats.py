"""Deterministic ATS scoring: keyword coverage of the profile against a job's keywords.

Keywords come from Claude (structured output) when an API key is set, otherwise from a built-in
vocabulary so the server still works offline and in tests.
"""

from __future__ import annotations

import re

from . import llm
from .models import AtsScore, Job, KeywordList

_VOCAB = [
    "Python", "Java", "Go", "TypeScript", "C#", "SQL", "NoSQL", "AWS", "Azure", "GCP", "Kubernetes",
    "Docker", "Terraform", "CI/CD", "Jenkins", "GitHub Actions", "GitHub", "ServiceNow", "Jira",
    "Splunk", "Dynatrace", "Grafana", "Prometheus", "OpenTelemetry", "Observability", "SRE",
    "Incident management", "Root cause analysis", "Microservices", "REST", "gRPC", "Kafka",
    "LLM", "RAG", "MCP", "A2A", "Prompt engineering", "Vector database", "Machine learning",
    "Agile", "SAFe", "Scrum", "Release management", "Change management", "ITSM", "Power BI",
]


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower())


def _contains(haystack: str, keyword: str) -> bool:
    k = re.escape(_norm(keyword))
    return re.search(rf"(?<![a-z0-9]){k}(?![a-z0-9])", haystack) is not None


def heuristic_keywords(job: Job) -> KeywordList:
    text = _norm(job.description + " " + job.title)
    return KeywordList(required=[k for k in _VOCAB if _contains(text, k)], preferred=[])


def score(job: Job, profile: str) -> AtsScore:
    if llm.available():
        kws, method = llm.extract_keywords(job), "claude-keywords"
    else:
        kws, method = heuristic_keywords(job), "heuristic"
    text = _norm(profile)
    req = list(dict.fromkeys(kws.required))
    pref = [k for k in dict.fromkeys(kws.preferred) if k not in req]
    matched = [k for k in req + pref if _contains(text, k)]
    # Required keywords count double, mirroring how ATS filters weigh "must have" terms.
    total = 2 * len(req) + len(pref)
    got = 2 * sum(k in matched for k in req) + sum(k in matched for k in pref)
    return AtsScore(
        job_id=job.job_id,
        score_percent=round(100 * got / total, 1) if total else 0.0,
        matched=matched,
        missing_required=[k for k in req if k not in matched],
        missing_preferred=[k for k in pref if k not in matched],
        method=method,
    )
