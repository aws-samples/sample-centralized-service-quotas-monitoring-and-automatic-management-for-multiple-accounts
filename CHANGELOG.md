# Changelog

## Unreleased

### Issue templates
- New `.github/ISSUE_TEMPLATE/` with a bug report and a feature request template that ask for the fields in CONTRIBUTING.md (steps to reproduce, version, your changes, environment). `config.yml` adds a "Report a security issue" link to the AWS vulnerability reporting page on the "New issue" page.

### CI runs each check once on pull requests
- `ci.yml` now runs on `push` only for `main` and on `pull_request` only for pull requests that target `main`. Before, a push to a branch with an open pull request started two runs of every job. Job names, permissions, pinned actions and the `concurrency` block are unchanged.

### destroy.sh --purge table delete
- `destroy.sh --purge` no longer reports a DynamoDB table as failed when it is already gone (`ResourceNotFoundException`). A failed `delete-table` is retried once after 5 seconds, and the warning now shows the AWS error message. A real failure still ends with `Purge INCOMPLETE`. New tests in `test_destroy_purge.py`.

### CI runs the JavaScript tests
- `ci.yml` has a new `js-tests` job that runs `node --test tests/js/` from `dashboard/`. It uses a SHA-pinned `actions/setup-node`, read-only permissions and no secrets.

### Fixes and docs from a new-user deploy test
- Docs: `AlertEmail` is marked optional in the README quick start (it already was in deployment.md), and the prerequisites say that `python3` needs `boto3` and that macOS's built-in Python 3.9 is too old.

- Scan coverage: the account list no longer stays on "Loading…" with `notes.push is not a function` when an account has a region gap, a Bedrock note or a missing optional permission (a second `var notes = ''` replaced the list). New node test `tests/js/coverage_render.test.mjs`.
- `add-direct-account.sh` and the other registry scripts: when the `<StackName>-Accounts` table can't be read, the error also asks to check the aws CLI, the AWS profile and `AWS_REGION` before redeploying. Behavior is unchanged.
- Docs: `DirectRoleNamePrefix` and the web, API throttle and collector concurrency keys are in the example file (collector defaults `60`/`50`, not `50`/`15`); the Region comes only from `AWS_REGION`; `QW_STACK_TAGS` before the first run; `build-and-push.sh` also creates `<StackName>-database`; authenticator setup and lost authenticators; where the admin credentials file is written; the role template path, ExternalId kept out of shell history and `--tags` for the customer role stack; `remove-direct-account.sh` refuses the last account; `destroy.sh` duration; two log groups that no stack owns; the role stack name to delete.

### Security hardening

- Content Security Policy: `style-src` and `font-src` no longer allow `https://cdnjs.cloudflare.com` (nothing loads from it).
- Service Quotas links in the dashboard and the customer report are shown only when they are `https://` AWS console URLs.
- Account ID, Region, service and request ID inputs are length-checked before the format check.
- The Collect Now cooldown fails closed: when its DynamoDB record can't be read or its timestamp can't be parsed, nothing is dispatched (Collect Now answers 429 or 503) and a warning is logged. The first dispatch (no record yet) is still allowed.
- Logs name the signed-in user by Cognito `sub` only (or `anonymous`), never by email address or username, and SNS subscription logs no longer include the endpoint.

### Web tier: API Gateway and Lambda

- The dashboard is served by an Amazon API Gateway REST API (Regional, default `execute-api` endpoint, security policy `SecurityPolicy_TLS13_1_2_2021_06` with TLS 1.3 and 1.2 only, `STRICT` endpoint access) and a Lambda web function that runs the existing image through the AWS Lambda Web Adapter with streamed responses. TLS 1.2 or later is enforced without a custom domain.
- A REQUEST Lambda authorizer runs on every request: an exact public allowlist under `/prod`, the API key on the three external read-only routes, and otherwise a signed session cookie with a live session row. Signed-out pages are redirected to sign-in; API calls get 401.
- Removed: the CloudFront distribution and VPC origins, the CloudFront WAF and response-headers policy, the internal ALB, its listener, target group and security group, the ECS web service and its autoscaling. The scheduler ECS service and the collector are unchanged. The regional WAF web ACL (same rules) is on the API stage in every Region.
- App: served under the stage prefix (`QG_BASE_PATH`); cookies scoped to `Path=/prod`; HSTS and the other security headers come from the app; session cookies are signed with HMAC-SHA256; rename, resolve and reopen clear the read caches of every web instance.
- New parameters: `WebFunctionMemory`, `WebProvisionedConcurrency`, `WebReservedConcurrency`, `WebAuthorizerReservedConcurrency`. Removed: `CustomDomainName`, `ViewerCertificateArn`, `OriginDomainName`, `OriginCertificateArn`, `EnableAccessLogs`, `TaskCpu`, `TaskMemory`, `WebDesiredCount`, `WebMaxCount`, `WebCpuTargetPct`, `GunicornWorkers`, `GunicornThreads`, `SeparateScheduler`.
- Monitoring: API Gateway 5xx and p95 latency, web function errors, throttles and p95 duration replace the ALB and ECS web alarms.
- About US$53 per month less fixed cost (no web Fargate tasks, ALB or CloudFront).
- CSV exports: the streaming methods' integration timeout is 900 s (was 29 s, which cut the 1,000-account quotas export after about 45,000 of 498,608 rows without a marker), the web function timeout 900 s and the export budget 840 s (`QG_EXPORT_DEADLINE_SECONDS`). Every export ends with `#rows,<N>` when complete or `#truncated,<N>,<reason>` (`time_limit`, `read_failed`, `error`) when not, and the dashboard warns when neither line is there.
- Burst capacity: new parameters `ApiThrottleBurstLimit` and `ApiThrottleRateLimit` (100 and 100; the stage throttle was 200 burst and 100 per second), `WebReservedConcurrency` 120 (was 50) and `WebAuthorizerReservedConcurrency` 120 (was 20). A throttled or failed authorizer now answers 429 with `Retry-After` instead of 500, and two new alarms watch the authorizer's throttles and errors.
- Export cap: new parameters `WebMaxConcurrentExports` (10) and `WebMaxExportsPerUser` (1). An export takes a per-user and a deployment-wide slot (DynamoDB lease in `QuotaWardenAccountConfig`, given back when the response closes, expiring after 900 s) before it reads anything; without a free slot it gets 429 with `Retry-After: 30`. This keeps long exports, also abandoned ones, from using up the web function's reserved concurrency. `preflight.sh` fails when the total is above `WebReservedConcurrency` minus `ApiThrottleBurstLimit`.
- Upgrading from the CloudFront release needs the service and monitoring stacks deleted first ([deployment.md](docs/deployment.md#upgrades-from-the-cloudfront-release)).

## 1.0.0 (first public release)

### Monitoring and Automatic Management
- Monitor Service Quotas across many AWS accounts from one central account. Each monitored account gets one IAM role with an ExternalId, trusted only by the QuotaWarden scheduler and collector roles (`customer-trusting-role-direct.yaml`).
- Roll out and govern Service Quotas Automatic Management per account and Region: `observe`, `notify_only` or `notify_and_adjust`, Enforce per Region, and the `QuotaWardenPaused` kill switch.
- Track Automatic Management Health events: handled increases, and Action required records with next steps, Mark resolved and Reopen.
- Utilization per quota with Watch, Warning and Critical levels, growth, days to the limit and a suggested limit; Amazon Bedrock tokens and requests per minute per model; scan coverage and a Region gap check.

### Scale (design point: 1,000 accounts at 4 Regions, daily)
- Account registry: the DynamoDB table `<StackName>-Accounts`, with ExternalIds encrypted by a stack KMS key (`alias/<StackName>-externalid`) that the web tier cannot use. Onboarding and offboarding write registry items and need no stack update.
- The scheduler and collector may assume roles whose name starts with `DirectRoleNamePrefix`, optionally limited by `AllowedOrgIds` / `AllowedOrgPaths`, and only for registered, active accounts.
- Onboarding at scale: `add-direct-accounts-bulk.sh` for many accounts from a CSV or JSON file, and CloudFormation StackSets guidance for AWS Organizations.
- Rolling dispatch per account and Region with in-flight claims; a request thread for Collect Now and Automatic Management requests; a lease with a heartbeat.
- Collector: quota rows keyed by account and Region, a sparse usage index, 30-day TTL, rows rewritten only when they change, permanent errors acknowledged and only failed services retried, per-account summaries, and the monthly Automatic Management coverage assessment.
- Notifications through an outbox: an hourly digest per channel (Amazon SNS email, Slack, Jira), one Jira ticket per account, a silent first-run baseline, and Slack `Retry-After` handling.
- Notifications per quota, not per Health event: closed events and the daily repeat events of a quota with an open record are linked to the record and send nothing; a level rise, a utilization rise beyond `EscalationDeltaPct` or another event type notifies once; open records get one reminder per channel every `ReminderDays`; optional `AutoResolveBelowThreshold`. Each notification claim allows at most 5 send attempts.
- Dashboard: server-side paging, account search, bulk actions with a dry run, streamed CSV export, and no table scans in request paths.

### Security and platform
- Dashboard roles: Cognito groups `QuotaWardenAdmins` (all changes) and `QuotaWardenViewers` (read only); server-side sessions in their own table; CSRF protection on every change request.
- Private subnets by default with VPC endpoints and an optional NAT gateway; CloudFront with AWS WAF in front of an internal ALB; read-only container root file system; optional customer managed key (`KmsKeyArn`) for tables, queues, topics, secrets and logs; optional ALB and CloudFront access logs.
- Secrets are written to Secrets Manager from temporary files, never on the command line.
- `10-monitoring.yaml`: alarms for the collector, queue, dispatch, cycle duration, DynamoDB throttles, ALB and ECS, and an operations dashboard.
- `destroy.sh --purge` also deletes the retained tables, buckets, queues and key.
- CI: pytest, cfn-lint, checkov, bandit and shellcheck.
- Opt-out deployment tracking stack (`AdoptionTracking`).
