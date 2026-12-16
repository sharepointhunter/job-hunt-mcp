"""Title include/exclude rules, ported from job-agent/core/job_filter.py.

Exclude is checked first; include is the final gate.
"""

from __future__ import annotations

import re

INCLUDE_TERMS = [
    "Solution Architect", "Solutions Architect", "Software Engineer", "Cloud Architect",
    "AI/ML Architect", "AI Engineer", "Principal Engineer", "Senior Solutions Engineer", "Senior SRE",
    "Senior Software Engineer", "Site Reliability Engineer", "SRE", "Tech Lead", "Technical Lead",
    "Technical Manager", "Technical Delivery Lead", "IT Technical Delivery", "Staff Engineer",
    "Principal Architect", "Principal Integration Architect", "Cloud Solutions Architect",
    "Forward Deployed Engineer", "Release Manager",
]

EXCLUDE_TERMS = [
    "Enterprise Architect", "Internship", "Intern", "Junior", "Entry Level", "Android", "Front-end",
    "Frontend", "UI Engineer", "Graduate", "Associate Engineer", "Salesforce", "CRM Solution",
    "Oracle ERP", "Oracle EPM", "Oracle Cloud ERP", "SAP", "AV/VTC", "Dynamics 365", "Dynamics CRM",
    "Power Systems", "Mainframe", "AS400", "iSeries",
]


def _has_term(title: str, terms: list[str]) -> str | None:
    t = title.lower()
    for term in terms:
        if re.search(r"\b" + re.escape(term.lower()) + r"\b", t):
            return term
    return None


def title_matches(title: str) -> tuple[bool, str]:
    """Return (keep, reason)."""
    if term := _has_term(title, EXCLUDE_TERMS):
        return False, f"excluded: '{term}'"
    if term := _has_term(title, INCLUDE_TERMS):
        return True, f"included: '{term}'"
    return False, "no include match"
