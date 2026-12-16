---
name: job-hunt
description: Run Dinesh's human-in-the-loop job search through the local "job-hunt" MCP server (Atlanta, senior SRE / Solution Architect roles). Use whenever he asks to find, check, review, shortlist, score, tailor a resume for, export, or track jobs or applications, mentions the daily job alert or daily job list, or says "propose search", "approve", "shortlist" or "mark as applied".
---

# Job Hunt (MCP)

The job-hunt MCP server runs on Dinesh's Windows PC under Claude Desktop.
Project: `D:\AI Project\job-hunt-mcp`. Tools appear as `job-hunt` tools (in cloud sessions: `mcp__remote-devices__job-hunt__*`).

## Golden rule: he decides, you prepare
The server enforces a human gate on every step. Never call any of these without his explicit answer in this conversation:
`approve_company_list`, `approve_search_plan`, `review_jobs` (shortlist/reject), `approve_resume`, `track_application`.
Never apply to a job or submit anything. Scheduled or automated runs never call them.

## Workflow (one step at a time, stop after each)
0. **Companies**: `propose_company_list(region="Atlanta, GA", tiers=["A"])` → show companies + detected job system → wait → `approve_company_list` with his edits (`remove`, `add`, `set_boards` e.g. `{"UPS": "workday:<host>/<tenant>/<site>"}`). Companies marked `other:` or with no board cannot be searched until he supplies a Workday/Greenhouse/Lever URL.
1. **Search plan**: `propose_search(mode="profile")` or `propose_search(mode="title", title="...")` → show titles, keywords, locations, boards → wait → `approve_search_plan` with his edits. Approval runs the search; results are saved as `pending_review`.
2. **Review**: `list_candidates(status="pending_review")` → show Company | Title | Location | Posted | Link → he picks → `review_jobs` with his shortlist/reject decisions only.
3. **Score & tailor** (shortlisted jobs only): `score_ats_match(job_id)`, then `tailor_resume(job_id)` → show draft + guardrail report.
4. **Resume decision**: `approve_resume(draft_id, approve, feedback)` with his answer. Rejected drafts keep the feedback for the next attempt.
5. **Applied**: he applies himself → `track_application(job_id, status, notes)` when he says so.

Jobs he brings himself: `fetch_job_from_url(url)` or `add_job_from_text(...)` (LinkedIn/Indeed: paste text, no scraping). These are shortlisted directly because he chose them.

## Daily new-job alert
- `check_new_jobs()` re-runs every approved plan and returns only unseen jobs, saved as `pending_review`.
- "New" = job ID not yet in the review table. IDs: `workday:<tenant>:<req>`, `greenhouse:<board>:<id>`, `lever:<company>:<id>`. A repost under a new requisition shows as new.
- Each run appends to `D:\AI Project\job-hunt-mcp\data\daily\YYYY-MM-DD.csv` (header-only file on days with nothing new).
- Scheduled task "Daily new job alert" runs 1:00 PM America/New_York. Reply: short table newest first + "Reply with the ones to shortlist.", or "No new jobs today."
- The call often takes longer than the remote timeout (~140 s) but still finishes on the PC. Before reporting failure, check `get_audit_log(limit=5)` for an `ok` `check_new_jobs` entry and `list_candidates(status="pending_review")`.
- Retry at most once. If tools are unavailable: the PC is off or Claude Desktop is closed; say so in one line.

## Where data lives
- SQLite `data\jobhunt.db` (default; `DB_PATH` / `STORE_BACKEND` in `.env` can override; AWS uses DynamoDB table `job-hunt-mcp`).
- Tables: `jobs`, `job_reviews` (status, plan, keyword hits, timestamp), `search_plans`, `company_lists`, `resume_drafts`, `applications`, `audit_log`.
- Exports: `export_job_list(status=..., plan_id=...)` → CSV (Company, Job Title, Location, Date Posted, URL, Review Status, Job Description).
- Profile / master resume: `data\profile.md`. Company seeds: `data\companies_atlanta.csv`.

## Troubleshooting
- `429 Too Many Requests` from a Workday site: the server backs off and retries; if it still fails, re-run later or remove that company.
- "No approved search plan yet": tell him to say "propose search" in Claude Desktop and approve it.
- Code changes in `src\jobhunt\` need a full quit and reopen of Claude Desktop.
- Status at a glance: `get_pending_approvals()`, `list_applications()`, `get_audit_log()`.

## Working style
- Short replies, tables for job lists, no invented jobs, numbers or links: only what the tools return.
- He runs terminal commands himself, step by step. Never ask for or show API keys or credentials.
- Start from where the work left off: check `get_pending_approvals()` first.
