"""Copy your local SQLite data to the cloud DynamoDB table, so the AWS daily alert starts where your PC left off.

Copies: approved search plans, the approved company list, every job you have already seen (with its review
status, so old jobs are not emailed again) and your master resume (data/profile.md).
Usage:  python scripts/migrate_to_dynamo.py job-hunt-mcp us-east-1
Safe to run more than once (items are overwritten, not duplicated).
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from jobhunt.dynamo_store import DynamoStore  # noqa: E402
from jobhunt.models import PlanStatus  # noqa: E402
from jobhunt.store import Store  # noqa: E402


def migrate(local: Store, cloud: DynamoStore, profile: Path | None = None) -> dict:
    plans = local.plans_with_status(PlanStatus.approved.value)
    for p in plans:
        cloud.save_plan(p)
    cl = local.approved_company_list()
    if cl:
        cloud.save_company_list(cl)
    cands = local.candidates()
    jobs = []
    for c in cands:
        try:
            jobs.append(local.get_job(c.job_id))
        except KeyError:
            pass
    cloud.save_jobs(jobs)
    for c in cands:
        cloud.set_review(c.job_id, c.review_status, c.plan_id, c.keyword_hits)
    if profile and profile.exists():
        cloud.set_profile(profile.read_text(encoding="utf-8"))
    return {"plans": len(plans), "company_list": bool(cl), "jobs": len(jobs), "reviews": len(cands),
            "profile": bool(profile and profile.exists())}


if __name__ == "__main__":
    table = sys.argv[1] if len(sys.argv) > 1 else "job-hunt-mcp"
    region = sys.argv[2] if len(sys.argv) > 2 else "us-east-1"
    result = migrate(Store(ROOT / "data" / "jobhunt.db"), DynamoStore(table, region=region), ROOT / "data" / "profile.md")
    print(f"Copied to {table}: {result}")
