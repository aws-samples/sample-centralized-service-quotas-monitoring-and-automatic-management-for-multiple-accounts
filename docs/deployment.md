# Deploying QuotaWarden

This guide deploys QuotaWarden in your central AWS account. Monitored accounts are added afterwards: one at a time with [direct-onboarding.md](direct-onboarding.md), or many at once with [onboarding-at-scale.md](onboarding-at-scale.md).

## Prerequisites

- An AWS account for QuotaWarden, with permissions to create the stacks (CloudFormation, IAM, VPC, ECS, ECR, API Gateway, WAF, Cognito, DynamoDB, Lambda, SQS, SNS, S3, KMS, CloudWatch and Secrets Manager; see [permissions.md](permissions.md#deployer)).
- Tools: AWS CLI v2, `jq`, `openssl`, `zip`, `python3` 3.10 or later with `boto3` (the onboarding and offboarding scripts use it; macOS's `/usr/bin/python3` is 3.9, so install a newer Python), bash, and Docker or [Finch](https://github.com/runfinch/finch).
- Business or Enterprise Support in the monitored accounts if you want Health events.

> Finch shares only your home folder with its VM. Clone the repository somewhere under `~` (not `/tmp`), or the image build fails with `lstat .../deploy/Containerfile: no such file or directory`.

## Step 1: Clone the repository

```bash
git clone <REPOSITORY_URL> ~/quotawarden
cd ~/quotawarden
```

## Step 2: Configure parameters

```bash
cp deploy/cloudformation/parameters.example.json deploy/cloudformation/parameters.json
```

`parameters.json` is git-ignored. After onboarding it holds the ExternalIds, so keep it out of source control and shared drives.

The Region is not a parameter: every script uses `AWS_REGION` (default `us-east-1`). Export the same `AWS_REGION` for `build-and-push.sh`, `deploy.sh`, the onboarding scripts and `destroy.sh`.

| Parameter | Default in the example | Meaning |
|---|---|---|
| `StackName` | `quotawarden` | Prefix for every stack and resource. Lowercase letters, digits and `-`. |
| `RepositoryName` | `quotawarden` | ECR repository name. Use a different value for each QuotaWarden stack in the same account. |
| `ImageUri` | placeholder | Leave it. `build-and-push.sh` writes it in Step 3. |
| `RegionAllowlist` | `us-east-1` | Comma-separated Regions to collect for every account. **Required**: empty means nothing is collected, and preflight fails. |
| `DirectRoleNamePrefix` | `QuotaWarden-Direct-` | Accepted role name prefix, or a comma-separated list. |
| `DirectRoleSessionName` | `quotawarden-direct` (not in the example) | Role session name, visible in the monitored account's CloudTrail. |
| `CognitoDomainPrefix` | `quotawarden-<ACCOUNT_ID>` | Cognito hosted sign-in domain. Must be globally unique. |
| `AdminEmail` | empty | Optional email of the `admin` dashboard user (marked verified), used for password resets and the audit log. |
| `AlertEmail` | empty | Optional email subscribed to the Health events and alerts topics and to the collector dead-letter alarm. Confirm the subscription emails AWS sends. |
| `CognitoMfa` | `ON` | `ON` requires TOTP MFA for every user; `OPTIONAL` lets each user turn it on. Cognito accepts `ON` only when the user pool is created, so an existing pool keeps its setting unless you set this; decide before the first deployment. |
| `ApiKey`, `FlaskSecretKey` | empty | Leave empty. They are generated on the first deployment and kept in Secrets Manager. Set a value only to rotate ([secret-rotation.md](secret-rotation.md)). |
| `SlackWebhookUrl`, `JiraApiToken` | `placeholder` | `placeholder` means unset. See [Slack and Jira](#optional-slack-and-jira). |
| `JiraBaseUrl`, `JiraEmail`, `JiraProjectKey` | empty | Jira settings for Action required records. |
| `QuotaWardenMode` | `observe` | Default Automatic Management mode: `observe`, `notify_only` or `notify_and_adjust`. An account's `am_mode` in the map overrides it. |
| `QuotaWardenPaused` | `false` | `true` stops every Automatic Management change (kill switch). |
| `QuotaWatchPct`, `QuotaWarningPct`, `QuotaCriticalPct` | empty (Warning - 10), `80`, `95` | Utilization levels. Invalid values fall back to the defaults. |
| `QuotaAlertsEnabled` | `true` | Email the alerts topic when a quota rises to Warning or Critical (once per rise). |
| `RegionGapCheck` | `true` | Daily Cost Explorer check for spend in Regions QuotaWarden doesn't scan (US$0.01 per account per day). |
| `BedrockCheckEnabled` | `true` | Per-model Bedrock tokens and requests per minute from CloudWatch. |
| `CollectorMemorySize` | `512` | Lambda collector memory in MB. |
| `UsePrivateSubnets` | `true` | Runs the web function, the authorizer and the scheduler task in private subnets behind a NAT gateway. `false` puts the scheduler task in the public subnets and runs the two functions outside the VPC. Nothing accepts inbound connections in either case. |
| `WebFunctionMemory` | `1024` | Web function memory in MB (512, 1024, 1769, 2048 or 3008). CPU scales with memory. |
| `WebProvisionedConcurrency` | `0` | Pre-warmed web function instances on the `live` alias. `0` means on-demand only: the first request after an idle period takes about 3 to 4.5 s. Each instance costs about US$11 per month at 1,024 MB ([cost-estimates.md](cost-estimates.md)) and does not warm the authorizer. |
| `WebReservedConcurrency` | `120` | Reserved concurrency of the web function (at least `WebProvisionedConcurrency`, and above `ApiThrottleBurstLimit`). |
| `WebAuthorizerReservedConcurrency` | `120` | Reserved concurrency of the authorizer function. Must be at least `WebReservedConcurrency`. |
| `WebMaxConcurrentExports`, `WebMaxExportsPerUser` | `10`, `1` | CSV exports running at once in the deployment and per user; above them the export gets 429 with `Retry-After`. The total must be at most `WebReservedConcurrency` minus `ApiThrottleBurstLimit` (preflight fails otherwise). |
| `ApiThrottleBurstLimit`, `ApiThrottleRateLimit` | `100`, `100` | API Gateway stage throttle (burst, requests per second). Above it clients get 429. Keep the burst at or below both reserved concurrencies. |
| `ReservedConcurrency`, `MaximumConcurrency` | `60`, `50` | Collector Lambda reserved concurrency and SQS maximum concurrency. Maximum must not exceed reserved. |
| `ExistingVpcId`, `ExistingPublicSubnetIds`, `SnsHealthTopicArn`, `SnsAlertsTopicArn` | empty | Not used by `deploy.sh`. It always creates the VPC and the SNS topics. Leave them empty. |
| `AdoptionTracking` | `true` | `false` skips the tracking stack. See [Operational metrics](../README.md#operational-metrics). |

Optional keys that are not in the example file:

| Parameter | Default | Meaning |
|---|---|---|
| `SchedulerTaskCpu`, `SchedulerTaskMemory` | `512`, `2048` | Scheduler task size. |
| `MaxEventAgeDays` | `7` | Health events that started (or were last updated) longer ago than this are recorded but not notified. `0` turns the check off. |
| `ReminderDays` | `7` | An Action required record that stays open gets one reminder per channel this often. `0` turns reminders off. |
| `EscalationDeltaPct` | `2` | A new Health event for a quota with an open record notifies again only when utilization rose by more than this many points, the level rose, or another event type appeared. |
| `AutoResolveBelowThreshold`, `AutoResolveCollections` | `false`, `2` | `true` resolves an Action required record after that many collections in a row below the warning threshold. Health event closures never resolve a record. |
| `NotificationProtocols` | `email` | Protocols allowed when subscribing endpoints from the dashboard. |
| `EnableWaf` | `true` | Regional AWS WAF web ACL on the API Gateway stage. |

The defaults reserve 300 of the Region's Lambda concurrency (web 120,
authorizer 120, collector 60). Lambda keeps 100 unreserved, so the account
needs a concurrency quota of at least 400 in that Region (the default is
1,000; `preflight.sh` warns when the reservations need more). See
[architecture.md](architecture.md#web-tier-limits).

## Step 3: Build and push the image

```bash
export AWS_REGION=us-east-1          # and AWS_PROFILE if you use one
./deploy/scripts/build-and-push.sh deploy/cloudformation/parameters.json
```

To tag every stack and its resources, set `QW_STACK_TAGS="Key=Value ..."` for both scripts before the first run.

On the first run this creates the `<StackName>-database` stack (it holds the data KMS key that encrypts the repository) and the ECR repository (stack `<StackName>-ecr`). It builds the image for linux/amd64, pushes it, and writes `ImageUri` into your parameters file. The tag is the git commit when the image sources are committed, otherwise a hash of the sources.

## Step 4: Deploy

```bash
./deploy/scripts/deploy.sh deploy/cloudformation/parameters.json
```

`deploy.sh` first runs `preflight.sh` and stops before creating anything if the configuration can't work, for example an empty `RegionAllowlist`, invalid parameter formats or placeholder secret values. You can run the check on its own: `./deploy/scripts/preflight.sh <parameters-file>`.

It then deploys, in order: DynamoDB, networking, ECR, SNS, IAM, secrets, the artifacts bucket (and uploads the authorizer ZIP), the service stack (API Gateway, WAF, web function, authorizer, ECS scheduler), the Lambda quota collector with its SQS queue, Cognito, the service stack again with the Cognito settings, monitoring and the tracking stack. A first deployment takes about 20 to 30 minutes.

API Gateway needs a Region-wide CloudWatch Logs role for its access and execution logs. `deploy.sh` reads it with `aws apigateway get-account` and passes it as `ApiGatewayCloudWatchRoleArn`. When the Region has none, the service stack creates `ApiGatewayCloudWatchRole` and sets the account setting (both kept when the stack is deleted, because other APIs in the Region may use them). An existing setting is never overwritten.

At the end it prints the dashboard URL (the `DashboardUrl` output, `https://<api-id>.execute-api.<region>.amazonaws.com/prod/`; the Cognito callback and sign-out URLs are set from it) and writes a temporary admin password to `quotawarden-admin-credentials.txt` in the current folder (git-ignored). Sign in, set a new password, and delete the file. If you set `AlertEmail`, confirm the subscription emails.

## Step 5: Verify

1. Open the dashboard URL and sign in. A new API can answer 403 (`ForbiddenException`) for about 2 minutes after it is created; retry.
2. Onboard at least one account ([direct-onboarding.md](direct-onboarding.md)). The onboarding scripts queue a Collect Now.
3. After the collection (one job per account and Region) you should see the account, its support plan, quota data for every Region in `RegionAllowlist`, and Health events if the account has Business or Enterprise Support.

## Upgrades

Pull the new code and re-run the same two scripts:

```bash
./deploy/scripts/build-and-push.sh deploy/cloudformation/parameters.json
./deploy/scripts/deploy.sh deploy/cloudformation/parameters.json
```

`deploy.sh` skips stacks whose template and parameters didn't change, and `build-and-push.sh` reuses an image already in ECR for the same sources. Set `QW_FORCE_DEPLOY=1` or `QW_FORCE_BUILD=1` to do everything anyway. To tag every stack (and, through CloudFormation, every taggable resource in it), set `QW_STACK_TAGS="Key=Value Key2=Value2"` for both scripts; a skipped stack keeps its old tags, so use `QW_FORCE_DEPLOY=1` when you change them. Keep using the same parameters file.

The sample targets fresh installs. When you upgrade a stack deployed by an
earlier release, expect the following:

- **ECR repository.** The repository is now encrypted with the data key
  ([architecture.md](architecture.md#encryption)). ECR encryption can't be
  changed after a repository is created, so when the repository already
  exists with AES256 encryption, `deploy.sh` prints a NOTE and skips the ECR
  stack. The repository keeps working with AES256. To move it to KMS, delete
  the repository (and its images) and the `<StackName>-ecr` stack, then run
  `build-and-push.sh` again.
- **DynamoDB tables.** The tables switch to the data key in place at the
  database step, before the IAM step grants the roles access to that key.
  Table reads and writes can fail for a few minutes, until the IAM step
  finishes.
- **Artifacts bucket.** When `<StackName>-artifacts-<account>` exists but is
  not managed by the artifacts stack, `deploy.sh` prints the import command
  and stops, because the collector and service stacks need the buckets that
  the artifacts stack manages. Import the bucket as shown, then run
  `deploy.sh` again.

### Upgrades from the CloudFront release

Earlier releases served the dashboard through CloudFront, an internal ALB
and an ECS web service. That release can't be updated in place: the
networking stack would have to delete the ALB security group while the ALB
still uses it. `deploy.sh` checks for a `LoadBalancer` resource in
`<StackName>-service` and stops with these steps:

1. Delete `<StackName>-monitoring`, then `<StackName>-service`
   (`aws cloudformation delete-stack`). The DynamoDB tables are in the
   database stack and keep all data; dashboard users stay in Cognito.
2. Run `build-and-push.sh` and `deploy.sh` again. The dashboard URL changes
   to the API Gateway URL; `deploy.sh` updates the Cognito callback URLs.
3. Users sign in again (the session cookie format changed to HMAC-SHA256).

Keys that only the old release used are ignored when they stay in the
parameters file: `CustomDomainName`, `ViewerCertificateArn`,
`OriginDomainName`, `OriginCertificateArn`, `EnableAccessLogs`, `TaskCpu`,
`TaskMemory`, `WebDesiredCount`, `WebMaxCount`, `WebCpuTargetPct`,
`GunicornWorkers`, `GunicornThreads` and `SeparateScheduler` (the scheduler
always runs as its own ECS service).

## Custom domain names
A custom domain name is out of scope for this sample. The dashboard uses the
API Gateway default `execute-api` endpoint, which already enforces TLS 1.3 or
1.2. The template sets the web function's `DASHBOARD_DOMAIN` and
`QW_BASE_PATH` to that endpoint and the `/prod` stage, the authorizer expects
the `/prod` stage path, and `deploy.sh` resets the Cognito callback and
sign-out URLs to the `execute-api` URL on every run. Serving another hostname
therefore needs changes to the templates and to `deploy.sh`, not only an API
Gateway custom domain name.
## Optional: Slack and Jira

Unhappy-path quota events can post to Slack and open Jira tickets. Store the secrets directly:

```bash
aws secretsmanager put-secret-value --secret-id <StackName>/slack-webhook-url \
  --secret-string "https://hooks.slack.com/services/..."
aws secretsmanager put-secret-value --secret-id <StackName>/jira-api-token \
  --secret-string "<token>"
```

The Slack webhook URL and `JiraBaseUrl` must be `https://` URLs; any other scheme is treated as unset and nothing is sent. Keep `SlackWebhookUrl` and `JiraApiToken` as `placeholder` in the parameters file afterwards; another value there overwrites these secrets on the next deployment. Set `JiraBaseUrl`, `JiraEmail` and `JiraProjectKey`, re-run `deploy.sh`, then restart the scheduler so it reads the new secrets (the web function does not use them):

```bash
aws ecs update-service --cluster <StackName>-cluster --service <StackName>-scheduler --force-new-deployment
```

## Operations

| Task | How |
|---|---|
| Collection | Every 24 hours (`QUOTAWARDEN_COLLECTION_INTERVAL`), or **Collect Now** (8-hour cooldown, `QUOTAWARDEN_COLLECT_COOLDOWN`) |
| Add accounts | [direct-onboarding.md](direct-onboarding.md) or [onboarding-at-scale.md](onboarding-at-scale.md), about a minute, no redeploy |
| Remove an account | [offboarding.md](offboarding.md) |
| New Regions | Add them to `RegionAllowlist` and re-run `deploy.sh` |
| New code | [Upgrades](#upgrades) |
| Secret rotation | [secret-rotation.md](secret-rotation.md) |
| Dashboard users | `aws cognito-idp admin-create-user --user-pool-id <id> --username <email>` |

## Logs

```bash
# Scheduler: discovery, Automatic Management, notifications, dispatch
aws logs tail /ecs/<StackName> --log-stream-name-prefix scheduler --since 1h
# Web function and authorizer
aws logs tail /aws/lambda/<StackName>-web --since 1h
aws logs tail /aws/lambda/<StackName>-web-authorizer --since 1h
# API Gateway access logs (one JSON line per request, with tlsVersion)
aws logs tail /aws/apigateway/<StackName>-dashboard --since 1h
# Collector jobs
aws logs tail /aws/lambda/<StackName>-QuotaCollector --since 1h
```

## Troubleshooting

| Symptom | Cause or fix |
|---|---|
| Preflight fails | Read the `[FAIL]` line; it names the parameter. |
| `deploy.sh` stops: "is the CloudFront/ALB release" | See [Upgrades from the CloudFront release](#upgrades-from-the-cloudfront-release). |
| 403 `ForbiddenException` right after the first deployment | A new API can take about 2 minutes to answer; retry. A request whose `Host` header is not the `execute-api` hostname is always refused (`STRICT`). |
| Every page redirects to sign-in in a loop | The session row is missing or the cookie is from another stage or stack. Clear the site cookies and sign in again; check the authorizer log for `QW_AUTHZ_DENY`. |
| Build: `lstat ... Containerfile` (Finch) | The repository is outside your home folder. |
| `docker-credential-osxkeychain` not found (Finch) | Link Finch's helper: `sudo ln -sf /Applications/Finch/cred-helpers/docker-credential-osxkeychain /usr/local/bin/`. |
| Account missing from the dashboard | It is not registered and `active` in the account registry, or its entry is invalid (the scheduler log names the problem). Run Collect Now after fixing it. |
| Account shows "Access revoked or expired" | The role can't be assumed. Check the ExternalId, the role ARN and the customer stack parameters `PartnerAccountId` and `PartnerQuotaWardenStackName` ([direct-onboarding.md](direct-onboarding.md#5-verify)). |
| No Health events for an account | The Health API needs Business or Enterprise Support. |
| Old Health event not notified | Older than `MaxEventAgeDays` (by design). |
| A job is rejected by the collector | Its Region is not in `RegionAllowlist`, or the account is not in the map. This is on purpose. |
| Collector job failed on throttling | SQS retries it. Persistent failures land in `<StackName>-QuotaCollectionDLQ`. |
| `ListServiceQuotas ... throttled on attempt 1/5; retrying` | Normal in large Regions such as us-east-1; the collector backs off and retries. Only a job with `errors>0` or a DLQ message needs action. |
| `no SQS queue configured — skipping quota dispatch` on a fresh install | The first scheduler task can start before the collector stack creates the queue. After `deploy.sh` finishes, the scheduler dispatches on its own. Act only if it repeats. |
