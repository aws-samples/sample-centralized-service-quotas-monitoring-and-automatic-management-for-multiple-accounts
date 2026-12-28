# QuotaWarden Architecture

![QuotaWarden architecture](architecture.svg)

The diagram source is [architecture.svg](architecture.svg). A Mermaid version
of the same components is in [architecture.mmd](architecture.mmd).

QuotaWarden runs in one central account and reads Service Quotas and
CloudWatch usage in each monitored account through an IAM role. The stacks
are deployed by `deploy/scripts/deploy.sh` in this order: database,
networking, ECR, notifications, IAM, secrets, artifacts, service, Lambda
collector, auth, service again, monitoring, tracking.

## Components

| Component | Stack | Purpose |
|---|---|---|
| Amazon API Gateway REST API + AWS WAF | service | The only public entry point: the Regional default endpoint `https://<api-id>.execute-api.<region>.amazonaws.com/prod/`. Security policy `SecurityPolicy_TLS13_1_2_2021_06` (TLS 1.3 and 1.2 only), endpoint access mode `STRICT`, a regional WAF web ACL on the `prod` stage (managed rule groups and a per-IP rate limit, `WafRateLimit`, default 1,000 requests per 5 minutes), access logs with the TLS version of each request. |
| Lambda authorizer | service | `<StackName>-web-authorizer`, a REQUEST authorizer on every method that runs for every request (no cache). `WebAuthorizerReservedConcurrency` (120). It allows the public paths, checks the API key on the three external read-only routes, and otherwise requires a valid session cookie and a live row in the `Sessions` table. |
| Amazon Cognito user pool | auth | Hosted sign-in, groups `QuotaWardenAdmins` (read and change) and `QuotaWardenViewers` (read only). |
| Lambda web function | service | `<StackName>-web`: the dashboard and API. The same container image as the scheduler, run by the AWS Lambda Web Adapter (gunicorn on `127.0.0.1:5000`, responses streamed). `WebFunctionMemory` (1,024 MB), timeout 900 s, `WebReservedConcurrency` (120), optional `WebProvisionedConcurrency` (0). See [Web tier limits](#web-tier-limits). In the private subnets by default. It never assumes customer roles. |
| ECS Fargate scheduler service | service | One task. Discovery, Automatic Management, Health events, notification digests and dispatch of collection jobs. |
| Amazon SQS job queue + DLQ | Lambda collector | One message per (account, Region). |
| AWS Lambda quota collector | Lambda collector | Reads Service Quotas and CloudWatch usage in the monitored account. Runs outside the VPC. Concurrency is set by `MaximumConcurrency` and `ReservedConcurrency`; see [sizing.md](sizing.md). |
| Amazon DynamoDB | database | On-demand tables, including the `<StackName>-Accounts` registry. |
| AWS Secrets Manager | secrets | API key, Flask session key, Cognito client secret, Slack and Jira credentials. |
| AWS KMS | database, notifications | The data key `alias/<StackName>-data` and the SNS topic key `alias/<StackName>-notifications` (both replaced by your key when `KmsKeyArn` is set), and the ExternalId key `alias/<StackName>-externalid`, which always exists. See [Encryption](#encryption). |
| Amazon SNS | notifications | Alert and Health topics with email subscriptions; Slack and Jira are called directly. |
| CloudWatch | service, collector, monitoring | Log groups, alarms and the `<StackName>-operations` dashboard. |
| Amazon S3 | artifacts | Lambda code bucket (collector and authorizer ZIPs) and the access-log bucket. |
| IAM role `QuotaWarden-Direct-*` | each monitored account | Read-only access plus Automatic Management start/stop. The trust policy requires the ExternalId. |

## Network defaults

| Parameter | Default | Effect |
|---|---|---|
| `UsePrivateSubnets` | `true` | The web function, the authorizer and the scheduler task run in two private subnets with no public IP. With `false`, the scheduler task runs in the public subnets with a public IP and the two functions run outside the VPC (a Lambda network interface never gets a public IP). |
| `UseNatGateway` | `true` | One NAT gateway in a public subnet gives the private subnets internet egress. |
| `CreateVpcEndpoints` | `true` | Interface endpoints for sqs, sts, secretsmanager, logs, ecr.api, ecr.dkr, kms, sns and monitoring in both private subnets, with private DNS. Their security group admits only TCP 443 from the task security group. |

The DynamoDB and S3 gateway endpoints are always created with the private
subnets. S3 is required because ECR serves image layers from S3. The
existing-VPC options (`ExistingVpcId`, `ExistingPublicSubnetIds`,
`ExistingPrivateSubnetIds`, `ExistingVpcCidr`) still work. When
`ExistingPrivateSubnetIds` is empty, the scheduler task falls back to the
public subnets with a public IP and the functions run outside the VPC, so
they keep their egress.

**What breaks without NAT.** With `UseNatGateway=false` the private subnets reach only
the AWS services that have a VPC endpoint in the central Region. The
following then fail, so `preflight.sh` warns about this setting:

- Sign-in: the Cognito hosted-UI token endpoint has no VPC endpoint.
- Slack and Jira webhooks.
- Calls made with customer credentials to other Regions: Service Quotas,
  AWS Health, Cost Explorer and AWS Support.

Use `UseNatGateway=false` only when another egress path (for example a
transit gateway with central egress) serves the private subnets.

`CreateVpcEndpoints=false` saves about $131 per month; that traffic then
goes through the NAT gateway. See [cost-estimates.md](cost-estimates.md).

## Exposure model
- API Gateway is the only public entry point. The REST API is Regional and
  uses its default `execute-api` endpoint with the security policy
  `SecurityPolicy_TLS13_1_2_2021_06`: clients must use TLS 1.3 or 1.2; TLS
  1.0 and 1.1 handshakes are refused. `EndpointAccessMode: STRICT` rejects a
  request whose `Host` header does not match the TLS server name
  ([security policies for REST APIs](https://docs.aws.amazon.com/apigateway/latest/developerguide/apigateway-security-policies.html)).
  No domain name or certificate is needed.
- The regional WAF web ACL (`EnableWaf`, default `true`) is associated with
  the `prod` stage: `AWSManagedRulesCommonRuleSet`,
  `AWSManagedRulesKnownBadInputsRuleSet` and a per-IP rate limit
  (`WafRateLimit`). The stage also throttles at `ApiThrottleRateLimit`
  (100) requests per second with a burst of `ApiThrottleBurstLimit` (100);
  above that API Gateway answers 429 (see [Web tier limits](#web-tier-limits)).
- Every method (`/` and `/{proxy+}`) uses the REQUEST Lambda authorizer;
  none is open (`AuthorizationType: CUSTOM`). It has no identity source and
  no result cache, so it runs for every request, including the signed-out
  ones. Without a session it allows only these exact paths under `/prod`:
  `/api/v1/health`, `/auth/login`, `/auth/callback`, `/auth/logout` and
  `/static/<name>.js|css|svg`. Any other spelling (encoded characters, `..`,
  `//`, other case, a missing stage) needs a session. The three external
  read-only routes need the `X-API-Key` header. Every other path needs a
  `cognito_session` cookie with a valid signature (the Flask signing key,
  HMAC-SHA256, at most 12 hours old) whose session row exists, is not
  revoked and has not expired. A signed-out page gets a 302 to
  `/prod/auth/login`; a signed-out API call gets 401, and the dashboard
  script then reloads the page and so signs in again. Errors fail closed.
- The app checks every route again: the Cognito session (refreshed with
  Cognito every hour), the `QuotaWardenAdmins` group for every change, and a
  session-bound CSRF header on every state-changing request. The authorizer
  is defence in depth; the admin/viewer separation is in the app.
- The web function sits behind API Gateway only: its resource policy allows
  `apigateway.amazonaws.com` from this API's `prod` stage, and the
  authorizer's only from this API's authorizer. gunicorn binds
  `127.0.0.1:5000` inside the Lambda sandbox, where only the Lambda Web
  Adapter connects. The task security group has no inbound rules.
- Cookies are scoped to the stage (`Path=/prod`), with `Secure`, `HttpOnly`
  and `SameSite=Lax` (the session) or `SameSite=Strict` (the CSRF cookie). The
  app sets the security headers itself (CSP with `script-src 'self'`, HSTS,
  `X-Frame-Options: DENY`, `nosniff`, referrer policy); API Gateway adds
  none.
- The public subnets set `MapPublicIpOnLaunch: true` for the NAT gateway and,
  when `UsePrivateSubnets=false`, for the scheduler task. Nothing in them
  accepts inbound traffic from the internet.
- The scheduler container runs as uid 10001 with a read-only root
  filesystem (`ReadonlyRootFilesystem=true`); `/tmp` is a task volume. On
  Lambda the image runs read-only with a writable `/tmp`.

Scanner findings that remain by design are listed with their reasons in
[security-scan-notes.md](security-scan-notes.md).

## Web tier limits

| Limit | Default | What happens above it |
|---|---|---|
| Stage throttle, burst (`ApiThrottleBurstLimit`) | 100 requests at once | 429 `Too many requests` with `Retry-After: 1` |
| Stage throttle, rate (`ApiThrottleRateLimit`) | 100 requests per second | 429, as above |
| WAF per-IP rate (`WafRateLimit`) | 1,000 requests per 5 minutes per IP | 403 from WAF |
| Authorizer reserved concurrency (`WebAuthorizerReservedConcurrency`) | 120 | The throttled (or failed) authorizer call answers 429 with `Retry-After: 2`; nothing is let through |
| Web function reserved concurrency (`WebReservedConcurrency`) | 120 | API Gateway answers 500 (it does not pass on Lambda's 429), so the stage throttle is set to act first |
| Integration timeout (both methods, streamed) | 900,000 ms (15 minutes, the streaming maximum) | 504 before the first byte; a cut stream after it |
| Web function timeout | 900 s | The invocation stops |
| CSV export budget (`QW_EXPORT_DEADLINE_SECONDS`) | 840 s | The file ends with `#truncated,<rows>,time_limit` |
| CSV exports running at once (`WebMaxConcurrentExports`) | 10 in the whole deployment | 429 `Too many exports are running` with `Retry-After: 30`, before anything is read |
| CSV exports per user (`WebMaxExportsPerUser`) | 1 per signed-in user (API key callers share one) | 429 `You already have an export running` with `Retry-After: 30` |
| JSON request budget (`QW_REQUEST_DEADLINE_SECONDS`) | 25 s (at most 50) | The list is returned with `partial`, or 503 |
| Stream idle timeout (Regional endpoint) | 5 minutes without a byte | API Gateway closes the stream |

The order is deliberate: burst (100) ≤ web function (120) ≤ authorizer
(120). API Gateway applies the stage throttle before it calls the
authorizer, so a burst above 100 gets 429 and does not reach Lambda. The
stage throttle limits how fast requests are admitted, not how many are in
flight: on a cold burst requests take 3 to 7 s, so more than 100 can be
running at once and the authorizer can reach its reservation (at 150
simultaneous requests the load test saw 14 authorizer throttles). Those
answer 429 as well (below), never 500. Every
request runs the authorizer (no result cache), and on a cold start each new
authorizer instance is busy for about 3 s, so the authorizer needs one
instance per simultaneous request. The web function keeps 20 instances above
the burst for CSV exports, which hold an instance for minutes; the export cap
(`WebMaxConcurrentExports`, 10) keeps them inside that room. `preflight.sh`
fails when the authorizer has less reserved concurrency than the web
function, fails when the export cap is above web reserved concurrency minus
the burst, and warns when the burst is above the web function's. The load test before
this change (authorizer 20, web 50, burst 200) returned HTTP 500 for 9 to 17
of 40 simultaneous requests, all from authorizer throttles.

The authorizer's throttles and errors answer 429 (gateway responses
`AUTHORIZER_CONFIGURATION_ERROR` and `AUTHORIZER_FAILURE`), so the API 5xx
alarm does not count them; the `<StackName>-web-authorizer-throttles` and
`<StackName>-web-authorizer-errors` alarms do.

**Account concurrency.** Reserved concurrency is taken out of the Region's
Lambda concurrency for the account (default quota 1,000, Service Quotas code
`L-B99A9384`), and Lambda always keeps 100 unreserved. The defaults reserve
300: web 120, authorizer 120 and collector 60 (`ReservedConcurrency`),
which leaves 700 for every other function in the account and Region (the
previous defaults reserved 130). An account with a lower quota fails the
deployment with "decreases account's UnreservedConcurrentExecution below its
minimum value of [100]": raise the quota or lower the three parameters,
keeping burst ≤ web ≤ authorizer.

**CSV exports.** Exports stream through the same methods. The
1,000-account load test (498,608 quota rows, 1,024 MB) streamed about 1,600
rows per second, so the full quotas export takes about 5 minutes and about
70 MB; the 840 s budget fits about 1.3 million rows. Each export holds one
web function instance until it finishes, also when the client stops reading
(Lambda keeps running after API Gateway closes the stream, and the Lambda
Web Adapter does not report the disconnect to the app). So the number of
exports is capped: before it reads anything, an export takes a per-user slot
(`WebMaxExportsPerUser`, 1) and a deployment-wide slot
(`WebMaxConcurrentExports`, 10). The slots are leases on `_export_user#…`
and `_export_slot#…` rows in `QuotaWardenAccountConfig` (conditional
UpdateItem; the user is stored as a hash). They are given back when the
response closes (complete, truncated, failed or aborted) and expire on their
own 60 s after the export budget (900 s), so an instance that dies cannot
keep one. When a slot is not free the export gets 429 with `Retry-After: 30`
and the server logs `QW_EXPORT_REJECTED`; a DynamoDB error on the slot gets
503 (fail closed). Without the cap, about 120 abandoned export requests
would hold every web instance for about 5.5 minutes and every other request
would get HTTP 500. `QW_EXPORT_COMPLETE` in the log means the function wrote
every row, not that the client received them. A filtered export
that matches few rows can go 5 minutes without sending a byte and is then cut
by the idle timeout; the file then has no trailer line (see
[dashboard.md](dashboard.md#export)).

**Cold start.** Measured on the load test stack: web function Init 1.3 to
2.1 s and the first request on a new instance another 1.4 to 1.6 s; the
authorizer's first invocation on a new instance 2.7 to 3.4 s (warm p95
21 ms). The first page after an idle period takes about 3 to 4.5 s.
`WebProvisionedConcurrency` keeps web function instances warm (about US$11
per instance per month at 1,024 MB, [cost-estimates.md](cost-estimates.md#web-tier));
it does not warm the authorizer.

## Encryption

Every store is encrypted with a customer managed key. The database stack
(`00-database.yaml`) creates the **data key** `alias/<StackName>-data`
(automatic yearly rotation, `DeletionPolicy: Retain`) when `KmsKeyArn` is
empty, and exports it as `DataKmsKeyArn`. `deploy.sh` passes that output as
`KmsKeyArn` to the ECR, IAM, secrets, artifacts, service and collector
stacks. The data key encrypts:

- the DynamoDB tables;
- the Secrets Manager secrets;
- the SQS job queue and its dead-letter queue;
- the log groups `/ecs/<StackName>`, `/aws/lambda/<StackName>-web`,
  `/aws/lambda/<StackName>-web-authorizer`,
  `/aws/apigateway/<StackName>-dashboard` (API access logs) and
  `/aws/lambda/<StackName>-QuotaCollector-logs`;
- the environment variables of the web function and the authorizer (secret
  ARNs and settings only; no secret values);
- the ECR repository;
- the artifacts bucket (SSE-KMS with an S3 Bucket Key).

Set `KmsKeyArn` to the ARN of your own customer managed key to use it
instead; the stack then creates no data key, and `DataKmsKeyArn` carries
your key.

Key policy of the data key:

| Principal | Actions | Why |
|---|---|---|
| The account root (`arn:<partition>:iam::<account>:root`) | `kms:*` | Lets IAM policies grant the key, and keeps the key manageable. |
| `logs.<region>.amazonaws.com` | `kms:Encrypt*`, `kms:Decrypt*`, `kms:ReEncrypt*`, `kms:GenerateDataKey*`, `kms:Describe*`, with condition `kms:EncryptionContext:aws:logs:arn` equal to the ARN of one of the five log groups above | CloudWatch Logs encrypts the log groups. |

DynamoDB, SQS, Secrets Manager, S3 and ECR use the key on behalf of an IAM
caller or through a grant they create, so the key policy names no other
service. Each role gets an IAM managed policy on the data key ARN with
`kms:ViaService` for the services it uses in the Region. These grants are
unconditional (they exist on every deployment):

| Role | Policy | Actions | `kms:ViaService` |
|---|---|---|---|
| Scheduler task role | `TaskRoleKmsPolicy` (`03-iam.yaml`) | `kms:Decrypt`, `kms:Encrypt`, `kms:GenerateDataKey*`, `kms:DescribeKey` | `dynamodb`, `sqs` |
| Web role (web function) | `WebTaskRoleKmsPolicy` (`03-iam.yaml`) | the same, plus `kms:Decrypt` | `dynamodb`; `secretsmanager` (Decrypt only); its own environment through `kms:EncryptionContext:LambdaFunctionName` = `<StackName>-web` |
| Authorizer role | `WebAuthorizerRole` inline policy (`03-iam.yaml`) | `kms:Decrypt` | `secretsmanager`, `dynamodb`; its own environment (`<StackName>-web-authorizer`) |
| ECS task execution role | `ExecutionRoleKmsPolicy` (`03-iam.yaml`) | `kms:Decrypt` | `secretsmanager` |
| Collector role | `CollectorKmsPolicy` (`05-lambda-quota-collector.yaml`) | `kms:Decrypt`, `kms:Encrypt`, `kms:GenerateDataKey*`, `kms:DescribeKey` | `dynamodb`, `sqs` |

The web role's explicit deny on `kms:Decrypt` covers only the ExternalId key
(by alias and by its `qw_stack` encryption context), so it does not block
the data key. Image pulls need no IAM grant: ECR creates its own grant on the
key when it creates the repository. When you bring your own key, its key
policy must contain the two statements above; the IAM side is the same.
The deployer also needs some key permissions ([permissions.md](permissions.md#deployer)).

**ExternalId key.** `alias/<StackName>-externalid` (database stack) is
separate from the data key and always exists. Only the scheduler and
collector roles can decrypt with it; the web role cannot.

**SNS topics use the notifications key.** CloudWatch alarms cannot publish
to a topic encrypted with the AWS managed `alias/aws/sns` key, so that key
can't be the default. When `KmsKeyArn` is empty, the notifications stack
(`06-notifications.yaml`) creates the key `alias/<StackName>-notifications`
(automatic yearly rotation, `DeletionPolicy: Retain`; `destroy.sh --purge`
schedules its deletion) and encrypts the health-events, alerts and collector
DLQ-alert topics with it. Its key policy:

| Principal | Actions | Why |
|---|---|---|
| The account root (`arn:<partition>:iam::<account>:root`) | `kms:*` | Lets IAM policies grant the key, and keeps the key manageable. |
| `cloudwatch.amazonaws.com` | `kms:Decrypt`, `kms:GenerateDataKey*`, with conditions `aws:SourceAccount` = your account ID and `aws:SourceArn` like `arn:<partition>:cloudwatch:<region>:<account>:alarm:<StackName>-*` | This stack's alarms publish to the encrypted topics. |

No EventBridge rule targets the topics, so `events.amazonaws.com` has no
access. The scheduler task role is the only QuotaWarden role that publishes;
the IAM stack (`03-iam.yaml`, `TaskRoleNotificationsKmsPolicy`) grants it
`kms:GenerateDataKey*` and `kms:Decrypt` on this key ARN only, through
`kms:ViaService` `sns.<region>.amazonaws.com`. `deploy.sh` deploys the
notifications stack before the IAM stack and passes its
`NotificationsKmsKeyArn` output to the IAM and collector stacks. Email
subscriptions need no key access: SNS decrypts the message for delivery.
When `KmsKeyArn` is set, the topics use that key instead and no topic key is
created; its key policy then also needs the `cloudwatch.amazonaws.com`
statement above (with `alarm:*` or `alarm:<StackName>-*`).

**ECR uses the data key.** ECR encryption can't change after a repository
is created. An existing repository with AES256 encryption is kept as it is;
see [deployment.md](deployment.md#upgrades). Image tags are `IMMUTABLE`;
`build-and-push.sh` refuses to reuse an explicit tag.

**The access-log bucket stays on SSE-S3.** S3 server access logs can be
delivered only to buckets with SSE-S3 default encryption
([Access logs](#access-logs)).

## Monitoring

The monitoring stack (`10-monitoring.yaml`, `<StackName>-monitoring`) adds
the alarms below and the dashboard `<StackName>-operations`. Every alarm
notifies the alerts topic (`AlertsTopicArn`) and treats missing data as not
breaching.

| Alarm | Metric | Threshold parameter |
|---|---|---|
| `<StackName>-collector-errors` | Lambda `Errors`, sum over 15 minutes | `LambdaErrorsThreshold` (5) |
| `<StackName>-collector-throttles` | Lambda `Throttles`, sum over 15 minutes | > 0 |
| `<StackName>-collection-queue-age` | SQS `ApproximateAgeOfOldestMessage`, 3 × 5 minutes | `QueueAgeAlarmSeconds` (21,600) |
| `<StackName>-dispatch-skipped` | EMF `DispatchSkipped`, 3 of 3 hours | > 0 |
| `<StackName>-cycle-duration` | EMF `CycleDurationSeconds`, maximum per hour | `CycleDurationAlarmSeconds` (21,600) |
| `<StackName>-ddb-throttles-<table>` | DynamoDB read + write throttle events, 3 of 3 × 5 minutes; one per table and one each for the `UsageIndex` and `AccountUsageIndex` indexes | `DynamoThrottleThreshold` (10) |
| `<StackName>-api-5xx` | API Gateway `5XXError` (`ApiName=<StackName>-dashboard`, `Stage=prod`), sum over 5 minutes | `Api5xxThreshold` (10) |
| `<StackName>-api-latency-p95` | API Gateway `Latency` p95, 3 × 5 minutes | `ApiP95LatencyMs` (5,000) |
| `<StackName>-web-errors` | Lambda `Errors` of `<StackName>-web`, sum over 15 minutes | `WebErrorsThreshold` (5) |
| `<StackName>-web-throttles` | Lambda `Throttles` of `<StackName>-web`, sum over 15 minutes | > 0 |
| `<StackName>-web-authorizer-throttles` | Lambda `Throttles` of `<StackName>-web-authorizer` (clients got 429), sum over 15 minutes | > 0 |
| `<StackName>-web-authorizer-errors` | Lambda `Errors` of `<StackName>-web-authorizer` (clients got 429), sum over 15 minutes | > 0 |
| `<StackName>-web-duration-p95` | Lambda `Duration` p95 of `<StackName>-web`, 3 × 5 minutes | `WebDurationP95Ms` (10,000) |
| `<StackName>-scheduler-below-desired` | Container Insights desired minus running scheduler tasks, 2 of 3 × 5 minutes | > 0 |

The alarms that already existed stay in their stacks and appear on the
dashboard: `<StackName>-no-successful-cycle-26h`,
`<StackName>-collection-cycle-failed` and
`<StackName>-notification-delivery-failed` (service stack), and
`<StackName>-quota-collector-dlq-depth` (collector stack).

### EMF metric contract

The scheduler writes three metrics in CloudWatch embedded metric format:

| Metric | Unit | When | Namespace | Dimension |
|---|---|---|---|---|
| `DispatchSkipped` | Count | One per skipped dispatch | `QuotaWarden` | `StackName=<StackName>` |
| `CycleDurationSeconds` | Seconds | One per scheduler cycle | `QuotaWarden` | `StackName=<StackName>` |
| `NotifyGiveUp` | Count | One per notification that ran out of send attempts (also logged as `QW_NOTIFY_GIVE_UP`, which the `notification-delivery-failed` alarm counts) | `QuotaWarden` | `StackName=<StackName>` |

The namespace and the metric names are parameters of the monitoring stack
(`MetricsNamespace`, `DispatchSkippedMetricName`, `CycleDurationMetricName`),
so they can follow the code without a template change. The log metric
filters `CycleSucceeded` and `CycleFailed` in the namespace
`QuotaWarden/<StackName>` come from the service stack.

## Log retention

`LogRetentionDays` (default 30; allowed 1, 3, 7, 14, 30, 60, 90, 180, 365)
sets the retention of the ECS log group `/ecs/<StackName>`, the web
function, authorizer and API access log groups (service stack) and the
collector's Lambda log group `/aws/lambda/<StackName>-QuotaCollector-logs`
(collector stack); `deploy.sh` passes it to both stacks.

## Access logs
**API Gateway access logs** go to `/aws/apigateway/<StackName>-dashboard`
(data key, `LogRetentionDays`): request ID, client IP, time, method, path,
status, response length, latencies, TLS version, cipher suite and the WAF
status of every request. The stage also writes execution logs at `ERROR`
level (no request or response bodies). Both need the Region's API Gateway
CloudWatch Logs role; the service stack creates it (and keeps it on delete)
only when the Region has none (`ApiGatewayCloudWatchRoleArn`, see
[deployment.md](deployment.md)).

The artifacts stack always creates the bucket
`<StackName>-access-logs-<account>` for **S3 server access logs**:
- `DeletionPolicy: Retain`, SSE-S3, all four S3 Block Public Access settings,
  object ownership `BucketOwnerEnforced` (ACLs disabled).
- Versioning on. Objects expire after `AccessLogRetentionDays` (default 90),
  noncurrent versions after 1 day, and expired delete markers are removed.
- The bucket policy denies requests without TLS and lets the S3 logging
  service write only under `s3/artifacts/` (with `aws:SourceArn` set to the
  artifacts bucket) and `s3/access-logs/` (with `aws:SourceArn` set to this
  bucket), both with an `aws:SourceAccount` condition.

| Prefix | Source |
|---|---|
| `s3/artifacts/` | S3 server access logs of the artifacts bucket |
| `s3/access-logs/` | S3 server access logs of this bucket |

The log bucket logs into its own prefix so every bucket has access logging;
this causes a small extra stream of log records that expire with
`AccessLogRetentionDays`. Access logs record each request's client IP
address, time and path. Set lower retention values to keep them for less
time.

## Removing QuotaWarden

`deploy/scripts/destroy.sh` deletes the stacks in reverse order, including
the monitoring stack. Resources with `DeletionPolicy: Retain` stay: DynamoDB
tables, the artifacts and access-log buckets, the collector queues, and the
KMS keys. The collector log group has no retain policy and is deleted with
its stack.

`destroy.sh --purge` also deletes them:

1. After the first confirmation (`destroy`), it lists the retained
   resources from the stacks' own resource lists. When a stack is already
   gone, it uses only exact names: tables matching `<prefix>-<Name>`, the
   buckets `<prefix>-artifacts-<account>` and `<prefix>-access-logs-<account>`,
   and the queues `<prefix>-QuotaCollection` and `<prefix>-QuotaCollectionDLQ`.
2. It asks you to type `purge <prefix>`. Any other answer skips the purge;
   the stacks are still deleted.
3. After the stacks are gone, it turns off deletion protection on the
   tables and deletes them, empties and deletes the buckets (all object
   versions), deletes the queues and log groups, and schedules the KMS keys
   for deletion in 30 days. If a table delete fails, it waits 5 seconds and
   tries once more. A table that is already gone counts as deleted. If the
   retry also fails, it prints the AWS error message and the run ends with
   `Purge INCOMPLETE`.

The purge cannot be undone. Export what you need first.

`destroy.sh` takes about 30 to 40 minutes. Deleting `<StackName>-service` can show no progress for 20 minutes or more while Lambda releases its network interfaces; let it run.

Two log groups are not owned by any stack: `/aws/ecs/containerinsights/<StackName>-cluster/performance` and `API-Gateway-Execution-Logs_<api-id>/prod` (`<api-id>` is the first part of the dashboard URL). Delete them with `aws logs delete-log-group` after `destroy.sh`.
