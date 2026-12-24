# Centralized Service Quotas monitoring and Automatic Management for multiple accounts (QuotaWarden)

> **Disclaimer:** This is sample code, for non-production usage. You should work with your security and legal teams to meet your organizational security, regulatory, and compliance requirements before deployment.

QuotaWarden monitors Service Quotas across many AWS accounts from one central account. It rolls out and governs Service Quotas Automatic Management (AM) per account, and tracks the AM Health events for both outcomes: when AWS raised the limit, and when a manual request is needed. Each outcome becomes a record that you can mark resolved or reopen. It also shows utilization trends, including Amazon Bedrock tokens and requests per minute, and sends alerts through Amazon SNS, Slack or Jira.

It is meant for teams that manage many accounts, such as AWS Partners with customer accounts or enterprises with many member accounts. Each monitored account gets one IAM role that only QuotaWarden can assume, with an ExternalId.

## Contents

- [How it works](#how-it-works)
- [Architecture](#architecture)
- [Prerequisites](#prerequisites)
- [Quick start](#quick-start)
- [Onboarding customer accounts](#onboarding-customer-accounts)
- [Dashboard users: Admins and Viewers](#dashboard-users-admins-and-viewers)
- [Automatic Management modes](#automatic-management-modes)
- [Sizing and cost](#sizing-and-cost)
- [Security](#security)
- [Operational metrics](#operational-metrics)
- [Clean-up](#clean-up)
- [Limitations](#limitations)
- [Testing](#testing)
- [License](#license)

## How it works

Every collection cycle (every 24 hours by default, or when you click **Collect Now**), the scheduler service:

1. **Discovers accounts.** Only the accounts that are registered and `active` in the account registry (the DynamoDB table `<StackName>-Accounts`) are monitored. The registry is re-read before each cycle, so adding or removing an account needs no stack update.
2. **Detects the support plan** (Basic, Business or Enterprise) with the AWS Support API.
3. **Applies Automatic Management** in the account's mode: observe (default, no changes), notify only, or notify and adjust. See [Automatic Management modes](#automatic-management-modes).
4. **Collects Service Quotas Health events.** These need Business or Enterprise Support in the monitored account. Notifications are per quota, not per event: AWS opens a new event every day while a quota stays at its threshold and closes each one about seven days later, so a closed event, or a new event for a quota whose record is still open, is linked to the record and sends nothing. A quota notifies again when its level rises, its utilization rises by more than `EscalationDeltaPct` points, or another event type appears; an open record gets one reminder per channel every `ReminderDays` days. Events older than `MaxEventAgeDays` are recorded but not notified.
   - When AWS raised the limit, the event is shown as handled.
   - When a manual increase is needed, QuotaWarden opens an **Action required** record with next steps and notifies through SNS, Slack or Jira. The record stays open until someone clicks **Mark resolved** (or, with `AutoResolveBelowThreshold=true`, until utilization stays below the warning threshold for `AutoResolveCollections` collections); **Reopen** undoes it. A Health event closing doesn't resolve the record.
5. **Dispatches quota collection.** It sends one SQS job per account and Region in `RegionAllowlist` when that pair is due, spread over the collection window. The Lambda collector reads each quota and its peak usage over the last 7 days from CloudWatch, writes only rows that changed, and keeps per-account summaries that the dashboard reads instead of scanning every quota.
6. **Rates each quota** as OK, Watch, Warning or Critical, with growth per day, days to the limit and a suggested new limit. It emails the alerts topic when a quota rises to Warning or Critical.
7. **Shows scan coverage** per account and Region, and Regions with spend that are not scanned.

Notifications are collected in an outbox and sent as an hourly digest per channel. The first collection of a new account records a baseline and sends one summary instead of an alert per quota.

The dashboard is at the `DashboardUrl` that `deploy.sh` prints, `https://<api-id>.execute-api.<region>.amazonaws.com/prod/` (the API Gateway default endpoint; no domain name needed). Lists are paged on the server, and accounts are found with a search box, so the dashboard stays usable with 1,000 accounts ([docs/dashboard.md](docs/dashboard.md)).

## Architecture

![QuotaWarden architecture](docs/architecture.svg)

An overview article is in [docs/overview-article.md](docs/overview-article.md).
See [docs/architecture.md](docs/architecture.md) for network defaults, the exposure model, encryption, monitoring and clean-up, and [docs/sizing.md](docs/sizing.md) for concurrency and cost estimates from 10 to 1,000 accounts.

```mermaid
flowchart LR
  user([Operator])
  subgraph central["Central account - deployed with CloudFormation"]
    direction TB
    api[API Gateway REST API + AWS WAF<br/>Regional, TLS 1.3/1.2 only]
    cog[Amazon Cognito user pool<br/>hosted sign-in<br/>MFA required by default]
    subgraph vpc["VPC (private subnets + NAT + VPC endpoints by default)"]
      authz[Lambda authorizer<br/>session cookie or API key]
      web[Lambda web function<br/>dashboard + API<br/>no customer access]
      sched[ECS Fargate: scheduler service<br/>discovery, Automatic Management,<br/>Health events, notifications, dispatch]
    end
    sqs[Amazon SQS job queue<br/>one job per account + region<br/>+ DLQ]
    lam[AWS Lambda: quota collector<br/>Service Quotas + CloudWatch usage<br/>Bedrock TPM/RPM per model]
    ddb[(Amazon DynamoDB<br/>account registry, quotas,<br/>summaries, requests, sessions)]
    sm[AWS Secrets Manager<br/>API key, session key, Cognito client secret,<br/>Slack webhook URL, Jira API token]
    sns[Alerts: Amazon SNS to email<br/>Slack and Jira called directly]
    cw[CloudWatch alarms + logs]
  end
  subgraph monitored["Each monitored account"]
    direction TB
    role[IAM role QuotaWarden-Direct-*<br/>read-only access +<br/>Automatic Management start/stop<br/>ExternalId required]
    sq[Service Quotas<br/>+ Automatic Management]
    cwm[CloudWatch usage metrics]
  end
  user -->|HTTPS| api --> web
  api -.->|every request| authz
  user <-->|sign-in redirect| cog
  web -.->|validate token| cog
  web --> ddb
  web --> sm
  sched --> ddb
  sched --> sm
  sched -->|enqueue| sqs --> lam
  lam --> ddb
  sched --> sns
  lam -.-> cw
  sched -->|sts:AssumeRole + ExternalId| role
  lam -->|sts:AssumeRole + ExternalId| role
  role --> sq
  role --> cwm
```

This Mermaid chart is a simplified view without the network and encryption details. The full diagram is [docs/architecture.svg](docs/architecture.svg) above; [docs/architecture.mmd](docs/architecture.mmd) is the full Mermaid version.

Components in the central account:

- **Amazon API Gateway REST API** (Regional, default `execute-api` endpoint) with the security policy `SecurityPolicy_TLS13_1_2_2021_06` (TLS 1.3 and 1.2 only), `STRICT` endpoint access and a regional **AWS WAF** web ACL. A **Lambda authorizer** checks every request: public sign-in and static paths, the API key on the three external read-only routes, otherwise a live session.
- **Amazon Cognito** user pool for dashboard sign-in, with TOTP MFA required by default.
- **Lambda web function**: the dashboard and API, from the same container image as the scheduler, run by the AWS Lambda Web Adapter with streamed responses. Its role cannot reach customer accounts.
- **ECS Fargate scheduler service**: discovery, Automatic Management, Health events, notifications and dispatch.
- **Amazon SQS and an AWS Lambda quota collector**: one job per account and Region, with a dead-letter queue.
- **Amazon DynamoDB** tables for state (including the account registry `<StackName>-Accounts`, whose ExternalIds are encrypted with the stack's KMS key `alias/<StackName>-externalid`), **AWS Secrets Manager** for keys and tokens, **Amazon SNS** topics for alerts, and **CloudWatch** alarms and logs.

In each monitored account, QuotaWarden needs one IAM role created from [`deploy/cloudformation/customer-trusting-role-direct.yaml`](deploy/cloudformation/customer-trusting-role-direct.yaml). The role requires an ExternalId, and only two roles in the central account may assume it: `<StackName>-task-role` (scheduler) and `<StackName>-quota-collector-role` (collector). Its permissions are listed in [docs/permissions.md](docs/permissions.md).

## Prerequisites

- An AWS account for QuotaWarden (the central account), with permissions to create the CloudFormation stacks, IAM roles, VPC, ECS, API Gateway, WAF, Cognito, DynamoDB, Lambda, SQS, SNS, ECR, S3, KMS, CloudWatch and Secrets Manager resources.
- AWS CLI v2, `jq`, `python3` 3.10 or later with `boto3` (the onboarding and offboarding scripts use it; macOS's `/usr/bin/python3` is 3.9, so install a newer Python), `openssl`, `zip`, bash, and Docker or [Finch](https://github.com/runfinch/finch).
- Business or Enterprise Support in the monitored accounts for Health events. Quota and usage monitoring works with any support plan.

## Quick start

Full guide, parameter reference and troubleshooting: [docs/deployment.md](docs/deployment.md).

1. Create your parameters file and set at least `StackName`, `RepositoryName`, `RegionAllowlist` and `CognitoDomainPrefix`. `AlertEmail` is optional; set it if you want alert emails:
   ```bash
   cp deploy/cloudformation/parameters.example.json deploy/cloudformation/parameters.json
   ```
2. Build and push the container image:
   ```bash
   export AWS_REGION=us-east-1   # and AWS_PROFILE if you use one
   ./deploy/scripts/build-and-push.sh deploy/cloudformation/parameters.json
   ```
   The Region is not a parameter: every script uses `AWS_REGION` (default `us-east-1`). Export the same `AWS_REGION` for `build-and-push.sh`, `deploy.sh`, the onboarding scripts and `destroy.sh`. To tag every stack and its resources, set `QW_STACK_TAGS="Key=Value ..."` for both scripts before the first run.
3. Deploy the stacks (a first deployment takes about 20 to 30 minutes):
   ```bash
   ./deploy/scripts/deploy.sh deploy/cloudformation/parameters.json
   ```
4. Open the dashboard URL that `deploy.sh` prints (`https://<api-id>.execute-api.<region>.amazonaws.com/prod/`). A new API can answer 403 for about 2 minutes. Sign in as `admin` with the temporary password in `quotawarden-admin-credentials.txt` (written to the folder where you ran `deploy.sh`), set a new password, register an authenticator app (MFA is required by default), and delete the file. Cognito shows a QR code; choose **Show secret key** to enter the key by hand. Enter a 6-digit code and an optional device name. Later sign-ins ask for a code.

`parameters.json` and the credentials file are git-ignored. Never commit them. `deploy.sh` reads secret values from the parameters file and writes them to Secrets Manager through temporary files, never on the command line.

### Platform parameters

| Parameter | Default | Purpose |
|---|---|---|
| `UsePrivateSubnets` | `true` | Run the web function, the authorizer and the scheduler task in private subnets with no public IP. |
| `UseNatGateway` | `true` | NAT for internet egress. Needed for Cognito sign-in, Slack/Jira webhooks and cross-Region AWS calls. |
| `CreateVpcEndpoints` | `true` | Nine interface endpoints (about US$131/month). Set `false` to rely on NAT only. |
| `KmsKeyArn` | empty | Customer managed key for tables, topics, queues, secrets, log groups and the artifacts bucket. See docs/architecture.md for the key policy. |
| `AccessLogRetentionDays` | `90` | Expiry of the S3 server access logs in `<StackName>-access-logs-<account>`. |
| `LogRetentionDays` | `30` | Retention of the ECS, web function, authorizer, API access and collector log groups. |
| `EnableWaf` / `WafRateLimit` | `true` / `1000` | Regional WAF web ACL on the API stage; requests per 5 minutes per IP. |
| `WebFunctionMemory` | `1024` | Memory (MB) of the web function; CPU scales with it (1769 = 1 vCPU). |
| `WebReservedConcurrency` | `120` | Most dashboard requests served at once. |
| `WebProvisionedConcurrency` | `0` | Pre-warmed web function instances (no web cold start; about US$11 per instance per month at 1,024 MB). |
| `WebAuthorizerReservedConcurrency` | `120` | Concurrency of the authorizer function (at least `WebReservedConcurrency`). |
| `ApiThrottleBurstLimit` / `ApiThrottleRateLimit` | `100` / `100` | API Gateway stage throttle; above it clients get 429. |
| `WebMaxConcurrentExports` / `WebMaxExportsPerUser` | `10` / `1` | CSV exports running at once (deployment / per user); above them the export gets 429. |
| `ReadonlyRootFilesystem` | `true` | Read-only root of the scheduler container; `/tmp` is a task volume. |
| `AllowedOrgIds` / `AllowedOrgPaths` | empty | Limit role assumption to these AWS Organizations IDs or paths. |
| `DirectRoleNamePrefix` | `QuotaWarden-Direct-` | Name prefix of the customer roles QuotaWarden may assume. |
| `ReservedConcurrency` / `MaximumConcurrency` | `60` / `50` | Collector Lambda concurrency (up to 1,000; see docs/sizing.md). |

## Onboarding customer accounts

QuotaWarden monitors only the accounts that are registered and active in its account registry (the DynamoDB table `<StackName>-Accounts`). You can deploy QuotaWarden first and add accounts afterwards; onboarding and offboarding need no stack update.

- **One account:** the customer deploys `customer-trusting-role-direct.yaml`, then you run `add-direct-account.sh` (about a minute, no redeploy). See [docs/direct-onboarding.md](docs/direct-onboarding.md).
  ```bash
  read -r -s QW_EXTERNAL_ID && export QW_EXTERNAL_ID   # paste, then Enter
  ./deploy/scripts/add-direct-account.sh deploy/cloudformation/parameters.json \
      <ACCOUNT_ID> arn:aws:iam::<ACCOUNT_ID>:role/QuotaWarden-Direct-Collector
  unset QW_EXTERNAL_ID
  ```
- **Many accounts:** deploy the role with CloudFormation StackSets across an AWS Organization, then register all accounts with one run of `add-direct-accounts-bulk.sh`. See [docs/onboarding-at-scale.md](docs/onboarding-at-scale.md).

Each registry entry has these fields:

| Field | Required | Meaning |
|---|---|---|
| `role_arn` | yes | ARN of the role in that account. It must belong to the same account ID and its name must start with `DirectRoleNamePrefix` (default `QuotaWarden-Direct-`). |
| `external_id` | yes | The ExternalId set on the role: 8 to 1224 characters from `A-Z a-z 0-9 + = , . @ : / - _`. |
| `name` | no | Display name for the account (up to 100 characters). A rename in the dashboard takes precedence. |
| `am_mode` | no | `observe`, `notify_only` or `notify_and_adjust`. Overrides `QuotaWardenMode` for this account. |

ExternalIds are never passed on the command line or printed. The scripts read them from `QW_EXTERNAL_ID`, a hidden prompt, or the input file, and store them encrypted with the stack's KMS key.

## Dashboard users: Admins and Viewers

Dashboard users sign in with the Cognito user pool that the deployment creates. Two Cognito groups decide what a user can do:

| Group | Can |
|---|---|
| `QuotaWardenAdmins` | Everything: Automatic Management actions, Enforce, bulk actions, Collect Now, Mark resolved and Reopen, renames, notification subscriptions. |
| `QuotaWardenViewers` | Read every page and download exports. |

Users in no group are read-only. The server checks the group on every change request and answers 403 for non-admins. `deploy.sh` puts the first `admin` user in `QuotaWardenAdmins`. Add more users with `aws cognito-idp admin-add-user-to-group` ([docs/dashboard.md](docs/dashboard.md#roles)).

Lost authenticator: an admin deletes and re-creates the user (`aws cognito-idp admin-delete-user`, then `admin-create-user` and `admin-add-user-to-group`); the user registers a new authenticator at the next sign-in.

## Automatic Management modes

QuotaWarden changes nothing in Automatic Management until you choose a mode:

- `observe` (default): read-only. The dashboard shows what QuotaWarden would do.
- `notify_only`: enables AM in NotifyOnly mode where it is not configured.
- `notify_and_adjust`: enables AM in NotifyAndAdjust mode, so AWS can raise quotas on its own. Use it only with the account owner's agreement.

If an account owner turns AM off, QuotaWarden alerts and leaves it off, unless **Enforce** is on for that Region.

Precedence, highest first:

1. `QuotaWardenPaused=true` stops every AM change, manual or by QuotaWarden.
2. A per-Region choice from the dashboard ⋯ menu (Enable AM, switch mode, Disable AM). It runs even when the account's mode is `observe`. QuotaWarden re-applies it after drift only when **Enforce** is on for that Region and the account's mode is `notify_only` or `notify_and_adjust`, because `observe` blocks every change QuotaWarden would make on its own.
3. The account's `am_mode` in the account registry. It decides what QuotaWarden does on its own in Regions without a manual choice, which mode compliance expects, and the mode an Enable without an explicit mode uses (NotifyOnly when the account is in `observe`).
4. The deployment default `QuotaWardenMode` (default `observe`).

A change to `am_mode` takes effect at the next cycle or Collect Now.

## Sizing and cost

These are estimates, not quotes. They use us-east-1 on-demand list prices and the default sizes. Check the [AWS Pricing Calculator](https://calculator.aws/) for your Region and usage.

| Part | Estimated monthly cost |
|---|---|
| Fixed, central account with the default networking (1 Fargate scheduler task, WAF, NAT gateway, nine interface VPC endpoints, Secrets Manager, KMS keys, alarms) | about US$210 to 230 |
| Fixed with `CreateVpcEndpoints=false` | about US$80 to 100 |
| Web tier (API Gateway, web function, authorizer), per 100,000 dashboard requests | about US$1 |
| Per monitored account at 4 Regions (Lambda, SQS, DynamoDB, CloudWatch reads, Cost Explorer when `RegionGapCheck` is on) | about US$1 to 3 |

The NAT gateway costs about US$33 per month plus data processed, and the interface endpoints about US$131 per month. `UseNatGateway=false` and `CreateVpcEndpoints=false` remove them ([docs/architecture.md](docs/architecture.md#network-defaults) lists what then stops working). The CloudWatch usage reads are made with the customer role, so they are billed to the monitored account.

- [docs/sizing.md](docs/sizing.md): collector concurrency (`ReservedConcurrency`, `MaximumConcurrency`), cycle time and DynamoDB cost for 10 to 1,000 accounts at 4 and 17 Regions.
- [docs/cost-estimates.md](docs/cost-estimates.md): the line items behind the table above.

## Security

- **Least privilege.** The customer role is read-only except `servicequotas:StartAutoManagement` and `StopAutoManagement` ([docs/permissions.md](docs/permissions.md)). The central roles may assume only roles whose name starts with `DirectRoleNamePrefix`, optionally limited to your AWS Organizations (`AllowedOrgIds`, `AllowedOrgPaths`), and only for accounts that are registered and active.
- **Trust.** The customer role requires an ExternalId and allows only `<StackName>-task-role` and `<StackName>-quota-collector-role` as `aws:PrincipalArn`.
- **Web tier isolation.** The web function has no permission to assume customer roles, never returns role ARNs or ExternalIds and cannot decrypt ExternalIds. Its DynamoDB writes are limited to sessions, queued requests, record resolution and dashboard settings; the two remaining limits of those grants (an `AmRequests` item can be deleted, and the resolution attributes of any record can be updated) are described in [docs/permissions.md](docs/permissions.md#central-account-roles).
- **Secrets** (API key, Flask session key, Cognito app client secret, Slack webhook URL and Jira API token) are stored in Secrets Manager, not in task definitions, function environments or stack parameters. The web function reads its three secrets (API key, Flask session key, Cognito app client secret) at start. ExternalIds are KMS-encrypted in the account registry; the web role cannot decrypt them. Rotation: [docs/secret-rotation.md](docs/secret-rotation.md).
- **Access.** HTTPS only, TLS 1.3 or 1.2 (`SecurityPolicy_TLS13_1_2_2021_06`; TLS 1.0 and 1.1 are refused) on the API Gateway default endpoint, with `STRICT` endpoint access, so no custom domain or certificate is needed. A regional AWS WAF web ACL (managed common and known-bad-inputs rules, per-IP rate limit) is on the stage in every Region. A Lambda authorizer runs on every request and lets through only the sign-in, health and static paths without a session. The app then checks the Cognito session, groups and CSRF token on every route. The session cookie is `Secure`, `HttpOnly`, `SameSite=Lax` and scoped to `/prod`; the CSRF cookie is `Secure` and `SameSite=Strict`, and the page reads it to send the `X-QW-CSRF` header. Cognito sign-in requires TOTP MFA by default (`CognitoMfa=ON`; `OPTIONAL` is available). Users in the Cognito group `QuotaWardenViewers` can only read; changes (Automatic Management, bulk actions, Collect Now, renames) need `QuotaWardenAdmins`. `deploy.sh` puts the first `admin` user in `QuotaWardenAdmins`.
- **Network.** The web function, the authorizer and the scheduler task run in private subnets with no public IP by default, and AWS APIs are reached through VPC endpoints. Nothing in the VPC accepts inbound connections; the only entry point is API Gateway.
- **Encryption.** By default every store uses a customer managed key that the stack creates, with yearly rotation. The data key (`alias/<StackName>-data`) encrypts the DynamoDB tables, Secrets Manager secrets, SQS queues, CloudWatch log groups, ECR repository and artifacts bucket. The SNS topics use `alias/<StackName>-notifications`, because CloudWatch alarms cannot publish to topics encrypted with the AWS managed SNS key. ExternalIds use a separate key. Set `KmsKeyArn` to use your own customer managed key instead ([docs/architecture.md](docs/architecture.md#encryption)).
- **Safe defaults.** `QuotaWardenMode=observe` makes no AM changes. `QuotaWardenPaused=true` is a kill switch for every AM change.
- **Monitoring.** The `<StackName>-monitoring` stack adds alarms for collector errors and throttles, queue age, skipped dispatches, cycle duration, DynamoDB throttles, API Gateway 5xx and latency, web function errors, throttles and duration, authorizer throttles and errors, and the scheduler task below its desired count, plus the `<StackName>-operations` CloudWatch dashboard ([docs/architecture.md](docs/architecture.md#monitoring)).

See [SECURITY.md](SECURITY.md) and [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications) for more information.

## Operational metrics

The tracking stack `<StackName>-tracking` (`09-tracking.yaml`) has the tracking ID `uksb-8hl48rcn3c` in its Description. AWS uses it to count how many times QuotaWarden is deployed. It is read from the CloudFormation stack metadata only: QuotaWarden sends no data and collects nothing from the monitored accounts. The stack holds one `AWS::CloudFormation::WaitConditionHandle`, which costs nothing and grants no access. `deploy.sh` creates it once per installation and never updates or re-creates it. If it can't be created, `deploy.sh` prints a warning and the deployment continues.

To opt out, set `"AdoptionTracking": "false"` in the parameters file before deploying, or delete the `<StackName>-tracking` stack.

## Clean-up

1. For each monitored account, follow [docs/offboarding.md](docs/offboarding.md): decide whether to stop Automatic Management and ask the account owner to delete the role stack (`quotawarden-direct-trust` if they used the example name; the stack that has the `TrustingRoleArn` output), or delete the StackSet instances ([docs/onboarding-at-scale.md](docs/onboarding-at-scale.md#offboarding-at-scale)). Run `remove-direct-account.sh` for every account except the last one; the script refuses to remove the last account, and `destroy.sh --purge` deletes the registry with it.
2. Delete the central stacks:
   ```bash
   ./deploy/scripts/destroy.sh deploy/cloudformation/parameters.json
   ```
   `destroy.sh` deletes all `<StackName>-*` stacks and the ECR images. It keeps the DynamoDB tables, the artifacts and access-log buckets, the collector queues and the KMS keys: the ExternalId key, and the data and SNS keys when the stack created them (`DeletionPolicy: Retain`). To delete them too, run `./deploy/scripts/destroy.sh <params> [profile] --purge` and type `purge <StackName>` when asked.

   `destroy.sh` takes about 30 to 40 minutes. Deleting `<StackName>-service` can show no progress for 20 minutes or more while Lambda releases its network interfaces; let it run.

   Two log groups are not owned by any stack: `/aws/ecs/containerinsights/<StackName>-cluster/performance` and `API-Gateway-Execution-Logs_<api-id>/prod` (`<api-id>` is the first part of the dashboard URL). Delete them with `aws logs delete-log-group` after `destroy.sh`.

## Limitations

- **Scale.** The design point is 1,000 accounts at 4 Regions with a daily cycle. That scale is validated with a synthetic load test (fake AWS clients for 1,000 accounts), not with 1,000 real accounts. Collection time in your accounts depends on Service Quotas throttling, so start with the [sizing](docs/sizing.md) values and measure.
- **Health events** need Business or Enterprise Support in the monitored account.
- **Organizations-wide Health and payer Cost Explorer** are not used. Each account is read with its own role.
- **One Region per installation.** The central stacks run in one Region; the collector reads the monitored Regions from there.
- **Dashboard limits** (search totals, bulk size of 5,000 targets) are listed in [docs/dashboard.md](docs/dashboard.md#known-limits).
- **No custom domain.** The dashboard uses the API Gateway default `execute-api` hostname and the `/prod` stage path. A custom domain name is out of scope: the template, the authorizer and `deploy.sh` (which resets the Cognito callback and sign-out URLs on every run) all assume that endpoint, so another hostname needs template and script changes. See [docs/deployment.md](docs/deployment.md#custom-domain-names).
- **Cold starts.** After idle periods the first request on a new instance takes about 3 to 4.5 s (measured: web function start 1.3 to 2.1 s plus its first request, and about 3 s for the authorizer's first invocation). `WebProvisionedConcurrency` keeps web function instances warm (about US$11 per instance per month); the authorizer start remains.
- **Request limits.** The API stage accepts 100 requests at once and 100 per second (`ApiThrottleBurstLimit`, `ApiThrottleRateLimit`); above that clients get 429 with `Retry-After`. The defaults reserve 300 of the Region's Lambda concurrency (web 120, authorizer 120, collector 60), so the account needs a concurrency quota of at least 400. See [docs/architecture.md](docs/architecture.md#web-tier-limits).
- **CSV exports** may run up to 15 minutes (export budget 840 s). At most 10 run at once in a deployment and 1 per user (`WebMaxConcurrentExports`, `WebMaxExportsPerUser`); another one gets 429 with `Retry-After: 30` until one finishes. The full quotas export for 1,000 accounts (about 500,000 rows, 70 MB) takes about 5 minutes. The last line of every export is `#rows,<N>` when it is complete and `#truncated,<N>,<reason>` when it is not; a file with neither was cut in transit ([docs/dashboard.md](docs/dashboard.md#export)).
- **Responses are not compressed** by API Gateway (streamed responses do not support content encoding). Large CSV exports stream at full speed for the first 10 MB, then at about 2 MB/s.
- **Sign-in returns to the dashboard root.** When a signed-out browser opens a deep link, the authorizer sends it to sign-in, and after sign-in it lands on the dashboard root, not on the deep link.

## Testing

```bash
cd dashboard
python3 -m pip install -r requirements-dev.txt
env -u AWS_PROFILE AWS_ACCESS_KEY_ID=testing AWS_SECRET_ACCESS_KEY=testing \
  AWS_DEFAULT_REGION=us-east-1 python3 -m pytest tests/ -q
node --test tests/js/
```

CI (`.github/workflows/ci.yml`) also runs the JavaScript tests (`node --test tests/js/`), cfn-lint, checkov, bandit and shellcheck. With `CI=true` (set by GitHub Actions) the time budgets of `tests/perf` are reported but not asserted; their no-Scan and items-read checks still run.

The tests mock AWS calls. The dummy credentials keep them from reaching a real account.

## Project structure

```
├── dashboard/                  # Flask app (web and scheduler share this code)
│   ├── app/api/quotawarden.py   # API and dashboard routes
│   ├── app/services/           # orchestrator, scheduler, collectors, dispatcher
│   └── tests/                  # pytest
├── deploy/
│   ├── Dockerfile
│   ├── lambda/quota_collector/ # Lambda quota collector
│   ├── lambda/web_authorizer/  # API Gateway REQUEST authorizer
│   ├── secret_env.py           # web function: secrets from Secrets Manager at start
│   ├── cloudformation/         # templates/, parameters.example.json, customer role template
│   └── scripts/                # build-and-push, deploy, preflight, destroy, add/remove accounts, rotate secrets and ExternalIds
└── docs/                       # deployment, onboarding, permissions, offboarding, secrets, costs
```

## License

This library is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file.
