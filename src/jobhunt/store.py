"""SQLite persistence for jobs seen and the application tracker."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .models import Application, ApplicationStatus, Candidate, CompanyList, Job, ReviewStatus, SearchPlan

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  job_id TEXT PRIMARY KEY, title TEXT, company TEXT, location TEXT, url TEXT, posted_date TEXT, description TEXT
);
CREATE TABLE IF NOT EXISTS company_lists (list_id TEXT PRIMARY KEY, body TEXT NOT NULL, status TEXT NOT NULL, updated_at TEXT);
CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, tool TEXT NOT NULL, target TEXT,
  outcome TEXT NOT NULL, detail TEXT
);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS search_plans (plan_id TEXT PRIMARY KEY, body TEXT NOT NULL, status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS job_reviews (
  job_id TEXT PRIMARY KEY, status TEXT NOT NULL, plan_id TEXT, keyword_hits TEXT, note TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS resume_drafts (
  draft_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL, feedback TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS applications (
  job_id TEXT PRIMARY KEY, status TEXT NOT NULL, notes TEXT, updated_at TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(_SCHEMA)

    def save_jobs(self, jobs: list[Job]) -> None:
        self.db.executemany(
            "INSERT OR REPLACE INTO jobs VALUES (:job_id,:title,:company,:location,:url,:posted_date,:description)",
            [j.model_dump() for j in jobs],
        )
        self.db.commit()

    def get_job(self, job_id: str) -> Job:
        row = self.db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if not row:
            raise KeyError(f"Job '{job_id}' not found. Run a search (propose_search, approve_search_plan) or add_job_from_text first.")
        return Job(**dict(row))

    def upsert_application(self, app: Application) -> Application:
        self.db.execute(
            "INSERT OR REPLACE INTO applications VALUES (?,?,?,?)",
            (app.job_id, app.status.value, app.notes, app.updated_at.isoformat()),
        )
        self.db.commit()
        return app

    def list_applications(self, status: ApplicationStatus | None = None) -> list[Application]:
        sql, args = "SELECT * FROM applications", ()
        if status:
            sql, args = sql + " WHERE status=?", (status.value,)
        return [Application(**dict(r)) for r in self.db.execute(sql + " ORDER BY updated_at DESC", args)]

    def audit(self, tool: str, target: str, outcome: str, detail: str = "") -> None:
        self.db.execute(
            "INSERT INTO audit_log (at, tool, target, outcome, detail) VALUES (?,?,?,?,?)",
            (datetime.now(timezone.utc).isoformat(), tool, target, outcome, detail[:500]),
        )
        self.db.commit()

    def recent_audit(self, limit: int = 50) -> list[dict]:
        rows = self.db.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    # ---------- HITL state ----------

    def _now(self) -> str:
        return datetime.now(timezone.utc).isoformat()

    def save_plan(self, plan: SearchPlan) -> SearchPlan:
        self.db.execute("INSERT OR REPLACE INTO search_plans VALUES (?,?,?)",
                        (plan.plan_id, plan.model_dump_json(), plan.status.value))
        self.db.commit()
        return plan

    def get_plan(self, plan_id: str) -> SearchPlan:
        row = self.db.execute("SELECT body FROM search_plans WHERE plan_id=?", (plan_id,)).fetchone()
        if not row:
            raise KeyError(f"Search plan '{plan_id}' not found.")
        return SearchPlan.model_validate_json(row["body"])

    def plans_with_status(self, status: str) -> list[SearchPlan]:
        rows = self.db.execute("SELECT body FROM search_plans WHERE status=?", (status,))
        return [SearchPlan.model_validate_json(r["body"]) for r in rows]

    def set_review(self, job_id: str, status: ReviewStatus, plan_id: str = "", hits: list[str] | None = None,
                   note: str = "") -> None:
        existing = self.db.execute("SELECT * FROM job_reviews WHERE job_id=?", (job_id,)).fetchone()
        plan_id = plan_id or (existing["plan_id"] if existing else "")
        hits_json = json.dumps(hits) if hits is not None else (existing["keyword_hits"] if existing else "[]")
        self.db.execute("INSERT OR REPLACE INTO job_reviews VALUES (?,?,?,?,?,?)",
                        (job_id, status.value, plan_id, hits_json, note, self._now()))
        self.db.commit()

    def review_status(self, job_id: str) -> ReviewStatus | None:
        row = self.db.execute("SELECT status FROM job_reviews WHERE job_id=?", (job_id,)).fetchone()
        return ReviewStatus(row["status"]) if row else None

    def candidates(self, status: ReviewStatus | None = None, plan_id: str | None = None) -> list[Candidate]:
        sql = ("SELECT j.job_id, j.title, j.company, j.location, j.url, j.posted_date, r.status, r.keyword_hits, r.plan_id "
               "FROM job_reviews r JOIN jobs j ON j.job_id = r.job_id WHERE 1=1")
        args: list = []
        if status:
            sql += " AND r.status=?"; args.append(status.value)
        if plan_id:
            sql += " AND r.plan_id=?"; args.append(plan_id)
        out = []
        for r in self.db.execute(sql, args):
            out.append(Candidate(job_id=r["job_id"], title=r["title"], company=r["company"], location=r["location"],
                                 url=r["url"], posted_date=r["posted_date"] or "", review_status=ReviewStatus(r["status"]),
                                 keyword_hits=json.loads(r["keyword_hits"] or "[]"), plan_id=r["plan_id"] or ""))
        return out

    def save_draft(self, draft_id: str, job_id: str, body: str, status: str, feedback: str = "") -> None:
        self.db.execute("INSERT OR REPLACE INTO resume_drafts VALUES (?,?,?,?,?,?)",
                        (draft_id, job_id, body, status, feedback, self._now()))
        self.db.commit()

    def get_draft(self, draft_id: str) -> dict:
        row = self.db.execute("SELECT * FROM resume_drafts WHERE draft_id=?", (draft_id,)).fetchone()
        if not row:
            raise KeyError(f"Resume draft '{draft_id}' not found.")
        return dict(row)

    def drafts_with_status(self, status: str) -> list[dict]:
        rows = self.db.execute("SELECT draft_id, job_id, status, updated_at FROM resume_drafts WHERE status=?", (status,))
        return [dict(r) for r in rows]

    def save_company_list(self, cl: CompanyList) -> CompanyList:
        self.db.execute("INSERT OR REPLACE INTO company_lists VALUES (?,?,?,?)",
                        (cl.list_id, cl.model_dump_json(), cl.status.value, self._now()))
        self.db.commit()
        return cl

    def get_company_list(self, list_id: str) -> CompanyList:
        row = self.db.execute("SELECT body FROM company_lists WHERE list_id=?", (list_id,)).fetchone()
        if not row:
            raise KeyError(f"Company list '{list_id}' not found.")
        return CompanyList.model_validate_json(row["body"])

    def approved_company_list(self) -> CompanyList | None:
        row = self.db.execute("SELECT body FROM company_lists WHERE status='approved' ORDER BY updated_at DESC LIMIT 1").fetchone()
        return CompanyList.model_validate_json(row["body"]) if row else None

    def company_lists_with_status(self, status: str) -> list[CompanyList]:
        rows = self.db.execute("SELECT body FROM company_lists WHERE status=?", (status,))
        return [CompanyList.model_validate_json(r["body"]) for r in rows]

    def jobs_for_export(self, status: str | None = None, plan_id: str | None = None) -> list[dict]:
        sql = ("SELECT j.company, j.title, j.location, j.posted_date, j.url, r.status, j.description "
               "FROM jobs j JOIN job_reviews r ON r.job_id = j.job_id WHERE 1=1")
        args: list = []
        if status:
            sql += " AND r.status=?"; args.append(status)
        if plan_id:
            sql += " AND r.plan_id=?"; args.append(plan_id)
        return [dict(r) for r in self.db.execute(sql + " ORDER BY j.company, j.posted_date DESC", args)]

    def get_profile(self) -> str | None:
        row = self.db.execute("SELECT v FROM kv WHERE k='profile'").fetchone()
        return row["v"] if row else None

    def set_profile(self, text: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv VALUES ('profile', ?)", (text,))
        self.db.commit()


def make_store(settings):
    """SQLite locally; DynamoDB when STORE_BACKEND=dynamodb (AWS Lambda)."""
    if settings.store_backend == "dynamodb":
        from .dynamo_store import DynamoStore

        if not settings.dynamodb_table:
            raise RuntimeError("Set DYNAMODB_TABLE when STORE_BACKEND=dynamodb.")
        return DynamoStore(settings.dynamodb_table)
    return Store(settings.db_path)
