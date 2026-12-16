"""DynamoDB storage backend (used on AWS Lambda). Same interface as the SQLite Store.

Single-table design, partition key `pk` and sort key `sk` (both strings):

  JOB#<job_id>        META     the job (title, company, location, url, posted_date, description)
  JOB#<job_id>        REVIEW   human review status for that job
  JOB#<job_id>        APP      application status for that job
  PLAN#<plan_id>      META     search plan
  DRAFT#<draft_id>    META     tailored resume draft
  COMPANIES#<list_id> META     company list
  AUDIT               <ts>#id  audit log entry (queried newest first)
  PROFILE             master   the master resume text

Lists by type use a filtered scan; at personal-project scale that stays well inside the free tier.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import boto3
from boto3.dynamodb.conditions import Attr, Key

from .models import Application, ApplicationStatus, Candidate, CompanyList, Job, ReviewStatus, SearchPlan


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class DynamoStore:
    def __init__(self, table_name: str, region: str | None = None):
        self.table = boto3.resource("dynamodb", region_name=region).Table(table_name)

    # ---------- helpers ----------

    def _put(self, pk: str, sk: str, etype: str, **attrs) -> None:
        self.table.put_item(Item={"pk": pk, "sk": sk, "etype": etype, **attrs})

    def _get(self, pk: str, sk: str) -> dict | None:
        return self.table.get_item(Key={"pk": pk, "sk": sk}).get("Item")

    def _scan(self, etype: str, **equals) -> list[dict]:
        cond = Attr("etype").eq(etype)
        for k, v in equals.items():
            cond = cond & Attr(k).eq(v)
        items, kwargs = [], {"FilterExpression": cond}
        while True:
            resp = self.table.scan(**kwargs)
            items += resp.get("Items", [])
            if "LastEvaluatedKey" not in resp:
                return items
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    # ---------- jobs ----------

    def save_jobs(self, jobs: list[Job]) -> None:
        with self.table.batch_writer(overwrite_by_pkeys=["pk", "sk"]) as batch:
            for j in jobs:
                batch.put_item(Item={"pk": f"JOB#{j.job_id}", "sk": "META", "etype": "job", **j.model_dump()})

    def get_job(self, job_id: str) -> Job:
        item = self._get(f"JOB#{job_id}", "META")
        if not item:
            raise KeyError(f"Job '{job_id}' not found. Run a search (propose_search, approve_search_plan) or add_job_from_text first.")
        return Job(**{k: item.get(k, "") for k in Job.model_fields})

    # ---------- applications ----------

    def upsert_application(self, app: Application) -> Application:
        self._put(f"JOB#{app.job_id}", "APP", "app", job_id=app.job_id, status=app.status.value, notes=app.notes,
                  updated_at=app.updated_at.isoformat())
        return app

    def list_applications(self, status: ApplicationStatus | None = None) -> list[Application]:
        items = self._scan("app", **({"status": status.value} if status else {}))
        apps = [Application(job_id=i["job_id"], status=i["status"], notes=i.get("notes", ""), updated_at=i["updated_at"])
                for i in items]
        return sorted(apps, key=lambda a: a.updated_at, reverse=True)

    # ---------- audit ----------

    def audit(self, tool: str, target: str, outcome: str, detail: str = "") -> None:
        at = _now()
        self._put("AUDIT", f"{at}#{uuid.uuid4().hex[:6]}", "audit", at=at, tool=tool, target=target,
                  outcome=outcome, detail=detail[:500])

    def recent_audit(self, limit: int = 50) -> list[dict]:
        resp = self.table.query(KeyConditionExpression=Key("pk").eq("AUDIT"), ScanIndexForward=False, Limit=limit)
        return [{"id": i["sk"], "at": i["at"], "tool": i["tool"], "target": i.get("target", ""),
                 "outcome": i["outcome"], "detail": i.get("detail", "")} for i in resp.get("Items", [])]

    # ---------- profile ----------

    def get_profile(self) -> str | None:
        item = self._get("PROFILE", "master")
        return item["text"] if item else None

    def set_profile(self, text: str) -> None:
        self._put("PROFILE", "master", "profile", text=text, updated_at=_now())

    # ---------- search plans ----------

    def save_plan(self, plan: SearchPlan) -> SearchPlan:
        self._put(f"PLAN#{plan.plan_id}", "META", "plan", status=plan.status.value, body=plan.model_dump_json())
        return plan

    def get_plan(self, plan_id: str) -> SearchPlan:
        item = self._get(f"PLAN#{plan_id}", "META")
        if not item:
            raise KeyError(f"Search plan '{plan_id}' not found.")
        return SearchPlan.model_validate_json(item["body"])

    def plans_with_status(self, status: str) -> list[SearchPlan]:
        return [SearchPlan.model_validate_json(i["body"]) for i in self._scan("plan", status=status)]

    # ---------- reviews ----------

    def set_review(self, job_id: str, status: ReviewStatus, plan_id: str = "", hits: list[str] | None = None,
                   note: str = "") -> None:
        existing = self._get(f"JOB#{job_id}", "REVIEW") or {}
        self._put(f"JOB#{job_id}", "REVIEW", "review", job_id=job_id, status=status.value,
                  plan_id=plan_id or existing.get("plan_id", ""),
                  keyword_hits=hits if hits is not None else existing.get("keyword_hits", []),
                  note=note, updated_at=_now())

    def review_status(self, job_id: str) -> ReviewStatus | None:
        item = self._get(f"JOB#{job_id}", "REVIEW")
        return ReviewStatus(item["status"]) if item else None

    def candidates(self, status: ReviewStatus | None = None, plan_id: str | None = None) -> list[Candidate]:
        filters = {}
        if status:
            filters["status"] = status.value
        if plan_id:
            filters["plan_id"] = plan_id
        out = []
        for r in self._scan("review", **filters):
            job = self._get(f"JOB#{r['job_id']}", "META")
            if job:
                out.append(Candidate(job_id=r["job_id"], title=job.get("title", ""), company=job.get("company", ""),
                                     location=job.get("location", ""), url=job.get("url", ""),
                                     posted_date=job.get("posted_date", ""), review_status=ReviewStatus(r["status"]),
                                     keyword_hits=list(r.get("keyword_hits", [])), plan_id=r.get("plan_id", "")))
        return sorted(out, key=lambda c: (-len(c.keyword_hits), c.company, c.title))

    def jobs_for_export(self, status: str | None = None, plan_id: str | None = None) -> list[dict]:
        rows = []
        for c in self.candidates(ReviewStatus(status) if status else None, plan_id):
            job = self.get_job(c.job_id)
            rows.append({"company": job.company, "title": job.title, "location": job.location,
                         "posted_date": job.posted_date, "url": job.url, "status": c.review_status.value,
                         "description": job.description})
        return sorted(rows, key=lambda r: (r["company"], r["posted_date"]), reverse=False)

    # ---------- resume drafts ----------

    def save_draft(self, draft_id: str, job_id: str, body: str, status: str, feedback: str = "") -> None:
        self._put(f"DRAFT#{draft_id}", "META", "draft", draft_id=draft_id, job_id=job_id, body=body, status=status,
                  feedback=feedback, updated_at=_now())

    def get_draft(self, draft_id: str) -> dict:
        item = self._get(f"DRAFT#{draft_id}", "META")
        if not item:
            raise KeyError(f"Resume draft '{draft_id}' not found.")
        return {k: item.get(k, "") for k in ("draft_id", "job_id", "body", "status", "feedback", "updated_at")}

    def drafts_with_status(self, status: str) -> list[dict]:
        return [{k: i.get(k, "") for k in ("draft_id", "job_id", "status", "updated_at")}
                for i in self._scan("draft", status=status)]

    # ---------- company lists ----------

    def save_company_list(self, cl: CompanyList) -> CompanyList:
        self._put(f"COMPANIES#{cl.list_id}", "META", "companies", status=cl.status.value, body=cl.model_dump_json(),
                  updated_at=_now())
        return cl

    def get_company_list(self, list_id: str) -> CompanyList:
        item = self._get(f"COMPANIES#{list_id}", "META")
        if not item:
            raise KeyError(f"Company list '{list_id}' not found.")
        return CompanyList.model_validate_json(item["body"])

    def approved_company_list(self) -> CompanyList | None:
        items = sorted(self._scan("companies", status="approved"), key=lambda i: i["updated_at"], reverse=True)
        return CompanyList.model_validate_json(items[0]["body"]) if items else None

    def company_lists_with_status(self, status: str) -> list[CompanyList]:
        return [CompanyList.model_validate_json(i["body"]) for i in self._scan("companies", status=status)]
