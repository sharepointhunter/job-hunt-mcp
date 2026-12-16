# Job Hunt MCP

An **MCP (Model Context Protocol) server** that exposes an AI job-search workflow as tools any MCP client can discover and call: Claude Desktop, Claude Code, or your own agents. It covers job discovery, careers-page parsing, ATS keyword scoring, **Claude resume tailoring with structured outputs**, application tracking, and a **guardrails layer** for untrusted input and LLM output. It runs locally over stdio, or serverless on **AWS Lambda + DynamoDB** behind an HTTPS Function URL with bearer-token auth (about $0/month inside the always-free tier).

Evolved from a personal 4-agent Python/Playwright job-hunt pipeline: the reusable logic (tailoring rules, title filters, JSON-LD careers-page parsing) was moved behind a standard protocol so it can be used from chat, by other agents, or remotely.

## Architecture

```mermaid
flowchart TB
  subgraph Clients["MCP clients"]
    CD[Claude Desktop] --- CC[Claude Code] --- OA["Orchestrator agent (next: A2A)"]
  end
  Clients -->|"MCP: stdio locally / HTTPS + bearer token in AWS"| S
  subgraph S["Job Hunt MCP server (Python, MCP SDK v2)"]
    G["Guardrails: input limits, prompt-injection fencing, SSRF block, grounding check, rate limit, audit log"]
    A0["Step 0: company list (human approves)"] --> A1["Step 1: search plan (human approves)"]
    A1 --> A2["Step 2: shortlist jobs (human decides)"] --> A3["Step 3: score + tailor draft"]
    A3 --> A4["Step 4: approve resume (human)"] --> A5["Step 5: human applies, agent tracks"]
  end
  A3 -->|structured outputs| C[Claude API]
  A1 --> J["Workday / Greenhouse / Lever job feeds"]
  S --> D[("SQLite locally / DynamoDB on Lambda: companies, plans, jobs, reviews, drafts, audit log")]
```

**AWS deployment (serverless):** one Docker image in Amazon ECR runs on **AWS Lambda** through the Lambda Web Adapter, exposed by a Lambda **Function URL** (HTTPS). State lives in a single **DynamoDB** table, secrets in **SSM Parameter Store** (SecureString), logs in **CloudWatch**. IAM is least-privilege: the function can only touch its own table and parameters. The MCP server runs in stateless HTTP mode, and human approvals use input-required round trips, so nothing depends on a long-lived connection.

## Human-in-the-loop workflow

Every agent step stops for a human decision, and the **server enforces the order**: a step refuses to run until the previous one was approved, no matter which client or agent calls it. When the MCP client supports elicitation, approvals also pop up as a form for the human, so the model cannot approve on its own. This works over stdio and over stateless HTTP (input-required round trips), so it runs on Lambda too.

| Step | Agent | Tools | Human gate |
|---|---|---|---|
| 0 | Company agent | `propose_company_list` → `approve_company_list` | Approve or edit the Atlanta company list; the agent detects each company's hiring system (Workday, Greenhouse, Lever; others flagged) |
| 1 | Search agent | `propose_search` (from profile or a title) → `approve_search_plan` | Approve or edit titles, locations and companies before anything is searched |
| 2 | Review | `review_jobs`, `list_candidates`, `export_job_list` | Shortlist or reject each job (company, title, location, **date posted**, description) |
| 3 | Scoring / tailoring agent | `score_ats_match`, `tailor_resume` | Only shortlisted jobs; tailoring returns a draft with a guardrail report |
| 4 | Resume approval | `approve_resume` | Approve or reject the draft with feedback |
| 5 | Apply | `track_application` | The human applies; the agent only records it |

Also: `fetch_job_from_url` / `add_job_from_text` (human-chosen jobs go straight to the shortlist), `get_pending_approvals`, `get_audit_log`, and the `profile://master` resource.

**Company seed:** `data/companies_atlanta.csv`, 58 Atlanta employers ranked by evidence of active hiring (recent Atlanta tech postings, announced expansions, Fortune 1000 HQs), with the source for each.

**Job sources:** Workday career-site feeds (`workday:<host>/<tenant>/<site>`), Greenhouse and Lever public APIs. Every job includes its posted date. LinkedIn/Indeed are not scraped; paste those postings instead.

## Guardrails

| Risk | Guardrail |
|---|---|
| Prompt injection in job descriptions | JD treated as untrusted data: instruction-like phrases are flagged, tag look-alikes are neutralised, and the system prompt forbids following embedded instructions |
| LLM inventing experience | **Grounding check** after every tailoring call: skills, keywords and employers not in the profile are removed; numbers not in the profile are flagged; the result is marked `needs_human_review` |
| SSRF via URL fetching | Only public `http(s)` hosts; every redirect hop is re-checked; private, loopback, link-local and cloud-metadata IPs are blocked |
| Cost / abuse | Size limits on all text inputs, page-size cap, per-hour Claude call limit, bearer-token auth, non-root container |
| Accountability | Every tool call is written to an audit log; applications are never auto-submitted (human-in-the-loop) |

## Run locally

```powershell
py -3.12 -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env                 # add ANTHROPIC_API_KEY and MCP_API_KEY
copy data\profile.example.md data\profile.md   # paste your master resume (git-ignored)
python -m pytest                       # 24 offline tests: every guardrail and human gate, on SQLite and DynamoDB (moto)
$env:PYTHONPATH="src"; python -m jobhunt.server --transport http
python scripts\smoke_test.py http://localhost:8000/mcp <MCP_API_KEY>
```

See [RUNBOOK.md](RUNBOOK.md) for Claude Desktop setup, GitHub, and the AWS deployment.

## Roadmap

- Multi-agent orchestration: orchestrator delegating to discovery, tailoring and tracking agents over A2A
- Evaluation harness: keyword accuracy, groundedness, tool-selection, latency and cost per run
- OpenTelemetry traces for LLM and tool calls
- GitHub Actions: test and deploy to Lambda on every push
