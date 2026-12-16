# Job Hunt MCP: project handoff (Dec 2, 2026)

Context for continuing this work in the "Job Hunt -MCP" Claude project.

## What it is
An MCP server (Python, MCP SDK v2) that turns Dinesh's job search into tools any MCP client can use (Claude Desktop, Claude Code, own agents). New repo `job-hunt-mcp`, separate from the original `D:\AI Project\job-agent` (4-agent Playwright pipeline, left untouched).

## Decisions made
- **Workflow with a human gate on every step (enforced by the server):**
  0. Company agent: Atlanta company list plus each company's hiring system, approved by the human.
  1. Search agent: plan from the profile or a title, approved or edited by the human.
  2. Results (company, title, location, date posted, description) shortlisted or rejected by the human; CSV export available.
  3. ATS score and tailored resume draft, only for shortlisted jobs.
  4. The human approves or rejects the draft.
  5. The human applies; the agent only records it.
- **Approvals:** server-side state gates, plus MCP elicitation when the client supports it. On stateless HTTP this uses the input-required round trip.
- **Structured outputs:** Claude `messages.parse` returning Pydantic models. This replaced the old regex and retry JSON parsing.
- **Guardrails:** prompt-injection flagging and fencing, a grounding check that removes skills, employers or keywords not in the profile and flags unverified numbers, SSRF blocking on URL fetches, input size limits, a per-hour Claude call limit, bearer auth, and an audit log.
- **Job sources:** Workday career-site JSON, Greenhouse and Lever public APIs. No LinkedIn or Indeed scraping in the cloud; paste those postings instead.
- **Hosting:** AWS **Lambda + DynamoDB + SSM Parameter Store**, chosen because App Runner closed to new customers on Apr 30, 2026 and ECS Express costs about $50 a month. One Docker image runs everywhere, via the Lambda Web Adapter (1.0.0) behind a Function URL. Free-tier account; set a $5 budget alert first.
- **Storage:** SQLite locally, a DynamoDB single table on AWS (pk/sk), behind the same interface.
- **Working style:** Dinesh runs all terminal commands himself, step by step. Never put keys or credentials in chat.

## Status
- Built and tested: 18 tools, 24 offline tests (every guardrail and gate, on both SQLite and DynamoDB through moto).
- **Not yet run live:** real Workday, Greenhouse and Lever searches, real Claude calls, Claude Desktop connection, AWS deploy (RUNBOOK steps 5–13).
- Company seed list: `data/companies_atlanta.csv`, 58 Atlanta employers. Tier A (38) have recent Atlanta tech postings (Crustdata to Dec 1 2026; jobspipe.dev Nov 2026); tier B is Glytec's expansion; tier C (19) is the earlier Fortune 1000 HQ list.

## Next steps
1. Unzip `job-hunt-mcp.zip` to `D:\AI Project\job-hunt-mcp`, then follow RUNBOOK steps 1–4 (venv, tests, local HTTP smoke test, Claude Desktop).
2. Run Step 0 with `tiers=["A"]` and fix job sites for companies marked `other:`.
3. Deploy: RUNBOOK steps 5–13 (budget alert, DynamoDB, SSM, IAM, ECR, Lambda, Function URL).
4. Later: A2A orchestrator agent, evaluation harness, OpenTelemetry traces, GitHub Actions deploy. Then update the Senior AI Engineer resume and STAR results with real numbers.

## Files to upload to the project
- `job-hunt-mcp.zip`: source, tests, README.md, RUNBOOK.md
- `Job_Hunt_MCP_AI_FDE_Interview_Guide.docx`: topics, 18 Q&As, 5 STAR stories
- `Atlanta_Companies_Hiring_Dec2026.csv`: company seed list with hiring evidence
- this handoff file
