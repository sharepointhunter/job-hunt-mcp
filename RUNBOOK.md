# Runbook: tonight's build (Windows PowerShell)

Run every command yourself, one step at a time. Nothing here touches `D:\AI Project\job-agent`.
**Never paste API keys or AWS credentials into chat or commit them.** They live only in `.env` (git-ignored) and AWS SSM Parameter Store.

---

## Step 1: Set up the new project folder

Unzip `job-hunt-mcp.zip` to `D:\AI Project\job-hunt-mcp` (a sibling of `job-agent`), then:

```powershell
cd "D:\AI Project\job-hunt-mcp"
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
notepad .env          # set ANTHROPIC_API_KEY (same key as job-agent) and a long random MCP_API_KEY
copy data\profile.example.md data\profile.md
notepad data\profile.md   # paste your master resume text
python -m pytest
```

Expected: `24 passed`.

## Step 2: Test it as an HTTP server

Window 1:
```powershell
$env:PYTHONPATH="src"; python -m jobhunt.server --transport http
```
Window 2 (venv activated):
```powershell
python scripts\smoke_test.py http://localhost:8000/mcp <your MCP_API_KEY>
```
Expected: the tool list, then an ATS score with `"method": "claude-keywords"`.

## Step 3: Use it from Claude Desktop (local, stdio)

Claude Desktop, then **Settings > Developer > Edit Config**. Add the following, keeping any servers already in the file:

```json
{
  "mcpServers": {
    "job-hunt": {
      "command": "D:\\AI Project\\job-hunt-mcp\\.venv\\Scripts\\python.exe",
      "args": ["-m", "jobhunt.server", "--transport", "stdio"],
      "env": { "PYTHONPATH": "D:\\AI Project\\job-hunt-mcp\\src" }
    }
  }
}
```

Fully quit and reopen Claude Desktop, then walk the workflow. Claude stops for you at every step:

1. *"Propose the Atlanta company list."* Review the detected job sites. For companies marked `other:` or with no board, open their careers site, find the Workday/Greenhouse/Lever URL if there is one, and tell Claude to set it (for example: *"set UPS to workday:<host>/<tenant>/<site>"*). Then say *"approve"*.
2. *"Propose a search from my profile"* (or *"... for the title Principal SRE"*). Edit titles and locations, then approve.
3. Review the jobs (company, title, date posted, description) and tell Claude which to shortlist. *"Export the shortlisted jobs as CSV"* gives you the list.
4. *"Score and tailor my resume for <job>"*. Review the draft and its guardrail report, then approve or reject with feedback.
5. Apply yourself, then *"mark <job> as applied"*.

**Tip:** In Claude Desktop's tool permissions, set the `approve_*` and `review_jobs` tools to always ask, so these steps always wait for your click.

## Step 4: Push to GitHub

Create an **empty** repo on GitHub named `job-hunt-mcp` (no README or .gitignore). Then:

```powershell
git init
git add .
git status            # confirm .env, data\profile*.md and *.db are NOT listed
git commit -m "Job Hunt MCP server with structured outputs and guardrails"
git branch -M main
git remote add origin https://github.com/<your-username>/job-hunt-mcp.git
git push -u origin main
```

## Step 5: AWS safety net (do this first)

In the AWS console: **Billing and Cost Management > Budgets > Create budget**, choose the **Monthly cost budget** template, set **$5**, and enter your email. You get an alert if anything ever starts costing money.

Then, in PowerShell (AWS CLI v2 signed in, Docker Desktop running):

```powershell
$REGION="us-east-1"
$ACCOUNT = aws sts get-caller-identity --query Account --output text
```

## Step 6: DynamoDB table and your profile

```powershell
aws dynamodb create-table --table-name job-hunt-mcp `
  --attribute-definitions AttributeName=pk,AttributeType=S AttributeName=sk,AttributeType=S `
  --key-schema AttributeName=pk,KeyType=HASH AttributeName=sk,KeyType=RANGE `
  --billing-mode PROVISIONED --provisioned-throughput ReadCapacityUnits=5,WriteCapacityUnits=5 `
  --region $REGION
aws dynamodb wait table-exists --table-name job-hunt-mcp --region $REGION

python scripts\upload_profile.py data\profile.md job-hunt-mcp $REGION   # or run Step 14a, which also copies it
```

5 read and 5 write units stay inside DynamoDB's always-free allowance.

## Step 7: Secrets in SSM Parameter Store (free)

```powershell
$MCP_KEY = (Select-String -Path .env -Pattern '^MCP_API_KEY=(.*)$').Matches[0].Groups[1].Value
$CLAUDE_KEY = (Select-String -Path .env -Pattern '^ANTHROPIC_API_KEY=(.*)$').Matches[0].Groups[1].Value
aws ssm put-parameter --name /job-hunt-mcp/ANTHROPIC_API_KEY --type SecureString --value $CLAUDE_KEY --region $REGION
aws ssm put-parameter --name /job-hunt-mcp/MCP_API_KEY --type SecureString --value $MCP_KEY --region $REGION
```

## Step 8: IAM role for the function (least privilege)

```powershell
aws iam create-role --role-name job-hunt-mcp-lambda --assume-role-policy-document file://deploy/lambda-trust.json
aws iam attach-role-policy --role-name job-hunt-mcp-lambda --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
(Get-Content deploy\lambda-policy.json -Raw).Replace("<REGION>", $REGION).Replace("<ACCOUNT_ID>", $ACCOUNT) | Set-Content deploy\lambda-policy.local.json
aws iam put-role-policy --role-name job-hunt-mcp-lambda --policy-name job-hunt-mcp-access --policy-document file://deploy/lambda-policy.local.json
```

The function can only read and write its own table and read its own `/job-hunt-mcp` parameters.

## Step 9: Build and push the image to Amazon ECR

```powershell
$REPO = "$ACCOUNT.dkr.ecr.$REGION.amazonaws.com/job-hunt-mcp"
aws ecr create-repository --repository-name job-hunt-mcp --region $REGION
aws ecr get-login-password --region $REGION | docker login --username AWS --password-stdin "$ACCOUNT.dkr.ecr.$REGION.amazonaws.com"
docker build --provenance=false -t job-hunt-mcp .
docker tag job-hunt-mcp:latest "${REPO}:latest"
docker push "${REPO}:latest"
```

`--provenance=false` matters: Lambda rejects images that carry Docker's extra build-attestation manifest.

## Step 10: Create the Lambda function and its HTTPS URL

```powershell
aws lambda create-function --function-name job-hunt-mcp --package-type Image `
  --code ImageUri="${REPO}:latest" `
  --role "arn:aws:iam::${ACCOUNT}:role/job-hunt-mcp-lambda" `
  --timeout 120 --memory-size 1024 --architectures x86_64 `
  --environment 'Variables={STORE_BACKEND=dynamodb,DYNAMODB_TABLE=job-hunt-mcp,SSM_PARAMETER_PATH=/job-hunt-mcp,ALLOWED_HOSTS=*,CLAUDE_MODEL=claude-sonnet-5-5}' `
  --region $REGION
aws lambda wait function-active-v2 --function-name job-hunt-mcp --region $REGION

aws lambda create-function-url-config --function-name job-hunt-mcp --auth-type NONE --region $REGION
aws lambda add-permission --function-name job-hunt-mcp --statement-id FunctionUrlPublic `
  --action lambda:InvokeFunctionUrl --principal "*" --function-url-auth-type NONE --region $REGION
aws lambda add-permission --function-name job-hunt-mcp --statement-id FunctionUrlInvoke `
  --action lambda:InvokeFunction --principal "*" --invoked-via-function-url --region $REGION

$URL = aws lambda get-function-url-config --function-name job-hunt-mcp --query FunctionUrl --output text --region $REGION
$URL
```

The URL is public at the network level, but every request except `/health` needs your bearer token (`MCP_API_KEY`).
If it fails because the role is new, wait a minute and run it again (IAM changes take a moment to spread).

## Step 11: Test it

```powershell
curl.exe "${URL}health"
python scripts\smoke_test.py "${URL}mcp" $MCP_KEY
aws logs tail /aws/lambda/job-hunt-mcp --since 10m --region $REGION
```

The first call after the function has been idle takes a couple of seconds (cold start).

## Step 12: Connect your clients

- **Claude Code:**
  `claude mcp add --transport http job-hunt "${URL}mcp" --header "Authorization: Bearer <MCP_API_KEY>"`
- **Claude Desktop (sharing the same cloud data):** keep the local stdio config from Step 3 and add these to its `"env"` block:
  `"STORE_BACKEND": "dynamodb", "DYNAMODB_TABLE": "job-hunt-mcp", "AWS_REGION": "us-east-1"`
  Desktop then reads and writes the same DynamoDB table as the Lambda, using your local AWS sign-in.

## Step 13: Lock down, update, clean up

- **Lock the Host header** to your function's hostname (the part of `$URL` between `https://` and the trailing `/`):
  ```powershell
  aws lambda update-function-configuration --function-name job-hunt-mcp --region $REGION `
    --environment 'Variables={STORE_BACKEND=dynamodb,DYNAMODB_TABLE=job-hunt-mcp,SSM_PARAMETER_PATH=/job-hunt-mcp,ALLOWED_HOSTS=<host>,CLAUDE_MODEL=claude-sonnet-5-5}'
  ```
- **Deploy code changes:** rebuild and push (Step 9), then:
  `aws lambda update-function-code --function-name job-hunt-mcp --image-uri "${REPO}:latest" --region $REGION`
- **Rotate the MCP key:** `aws ssm put-parameter --name /job-hunt-mcp/MCP_API_KEY --type SecureString --value <new> --overwrite`, then redeploy or wait for new instances.
- **Delete everything:**
  ```powershell
  aws lambda delete-function --function-name job-hunt-mcp --region $REGION
  aws dynamodb delete-table --table-name job-hunt-mcp --region $REGION
  aws ecr delete-repository --repository-name job-hunt-mcp --force --region $REGION
  aws ssm delete-parameters --names /job-hunt-mcp/ANTHROPIC_API_KEY /job-hunt-mcp/MCP_API_KEY --region $REGION
  ```

## Step 14: Daily job alert in the cloud (PC can be off)

A second function, `job-hunt-daily`, uses the same image but has **no URL**. EventBridge Scheduler starts it at
1:00 PM Eastern; it re-runs your approved search plans and emails new jobs through SNS.

```powershell
# 14a. Copy your local data (approved plan, company list, jobs already seen, resume) to DynamoDB
python scripts\migrate_to_dynamo.py job-hunt-mcp $REGION

# 14b. Email topic (confirm the subscription from the email AWS sends you)
$TOPIC = aws sns create-topic --name job-hunt-alerts --region $REGION --query TopicArn --output text
aws sns subscribe --topic-arn $TOPIC --protocol email --notification-endpoint <your-email> --region $REGION

# 14c. Daily function (same image, DAILY_MODE=1, no function URL)
@{Variables=@{STORE_BACKEND="dynamodb"; DYNAMODB_TABLE="job-hunt-mcp"; SSM_PARAMETER_PATH="/job-hunt-mcp";
  ALLOWED_HOSTS="localhost"; DAILY_MODE="1"; ALERT_TOPIC_ARN=$TOPIC; AWS_LWA_PASS_THROUGH_PATH="/events";
  MAX_JOB_AGE_DAYS="14"}} | ConvertTo-Json | Set-Content deploy\daily-env.local.json -Encoding ascii
aws lambda create-function --function-name job-hunt-daily --package-type Image --code ImageUri="${REPO}:latest" `
  --role "arn:aws:iam::${ACCOUNT}:role/job-hunt-mcp-lambda" --timeout 600 --memory-size 1024 `
  --architectures x86_64 --environment file://deploy/daily-env.local.json --region $REGION
aws lambda wait function-active-v2 --function-name job-hunt-daily --region $REGION
aws lambda put-function-event-invoke-config --function-name job-hunt-daily --maximum-retry-attempts 0 --region $REGION

# 14d. Test it now (you should get the email)
'{"source":"manual-test"}' | Set-Content deploy\test-event.local.json -Encoding ascii
aws lambda invoke --function-name job-hunt-daily --payload fileb://deploy/test-event.local.json `
  --cli-read-timeout 900 deploy\daily-out.local.json --region $REGION
Get-Content deploy\daily-out.local.json

# 14e. Schedule: every day 1:00 PM America/New_York
foreach ($f in "scheduler-trust","scheduler-policy") {
  (Get-Content "deploy\$f.json" -Raw).Replace("<REGION>",$REGION).Replace("<ACCOUNT_ID>",$ACCOUNT) |
    Set-Content "deploy\$f.local.json" -Encoding ascii }
aws iam create-role --role-name job-hunt-scheduler --assume-role-policy-document file://deploy/scheduler-trust.local.json
aws iam put-role-policy --role-name job-hunt-scheduler --policy-name invoke-daily --policy-document file://deploy/scheduler-policy.local.json
@{Arn="arn:aws:lambda:${REGION}:${ACCOUNT}:function:job-hunt-daily"; RoleArn="arn:aws:iam::${ACCOUNT}:role/job-hunt-scheduler";
  Input='{"source":"daily-schedule"}'; RetryPolicy=@{MaximumRetryAttempts=0}} | ConvertTo-Json |
  Set-Content deploy\schedule-target.local.json -Encoding ascii
aws scheduler create-schedule --name job-hunt-daily --schedule-expression "cron(0 13 * * ? *)" `
  --schedule-expression-timezone America/New_York --flexible-time-window Mode=OFF `
  --target file://deploy/schedule-target.local.json --region $REGION
```

Deploy code changes to both functions after Step 9:
`aws lambda update-function-code --function-name job-hunt-daily --image-uri "${REPO}:latest" --region $REGION`

Clean up: `aws scheduler delete-schedule --name job-hunt-daily --region $REGION`,
`aws lambda delete-function --function-name job-hunt-daily --region $REGION`, `aws sns delete-topic --topic-arn $TOPIC --region $REGION`.
