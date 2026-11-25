# Permissions

QuotaWarden uses one role in each monitored account and five roles in the central account (plus the Region's API Gateway logging role when the Region has none). All of them are created by the CloudFormation templates in this repository. The role that runs the deployment scripts needs the permissions in [Deployer](#deployer).

## Monitored account: the QuotaWarden role

The account owner deploys `deploy/cloudformation/customer-trusting-role-direct.yaml`. It creates one role (default name `QuotaWarden-Direct-Collector`, must start with `QuotaWarden-Direct-`).

**Trust.** The principal is the central account, with two conditions:

- `sts:ExternalId` must equal the `ExternalId` parameter;
- `aws:PrincipalArn` must be `<StackName>-task-role` or `<StackName>-quota-collector-role` in the central account.

No other role or user in the central account can assume it. The session lasts at most one hour.

**Permissions.** Every action below is read-only except `StartAutoManagement` and `StopAutoManagement`. The table says what QuotaWarden shows when an action is missing. A missing permission never turns into a business result such as "no risk".

| Action | Used for | If denied, the dashboard shows |
|---|---|---|
| `servicequotas:ListServices`, `ListServiceQuotas`, `GetServiceQuota` | Quota list, limits, assessment | Region "incomplete" in Scan Coverage with "access denied" services; the job retries |
| `servicequotas:GetAutoManagementConfiguration` | AM status and compliance | AM status "Read Only", compliance "Unknown" |
| `servicequotas:StartAutoManagement`, `StopAutoManagement` | Enabling AM (`notify_only` and `notify_and_adjust` modes, manual Enable/Disable) | AM status "Read Only / Requires PowerUser". Not needed in `observe` mode |
| `servicequotas:ListRequestedServiceQuotaChangeHistory` | Increase history on Health events | Event details without request history |
| `health:DescribeEvents`, `DescribeEventDetails`, `DescribeAffectedEntities` | Quota Health events (Business or Enterprise Support) | No events; an entity read failure keeps the event as "needs investigation" |
| `support:DescribeSeverityLevels` | Support plan | Support level "Unknown" |
| `ec2:DescribeRegions` | Enabled Regions | "Region list unconfirmed"; the last known list is used |
| `cloudwatch:GetMetricStatistics` | 7-day peak usage (minimum needed) | Region "incomplete"; assessment group "Unmanaged (usage unknown)" |
| `cloudwatch:GetMetricData` | Batched usage reads (faster); Bedrock per-minute usage | Falls back to `GetMetricStatistics`; "Optional permission missing"; Bedrock check skipped |
| `cloudwatch:ListMetrics` | Only metrics that have data are queried; in-use detection | Every usage metric is queried (more billed requests); "Optional permission missing" |
| `ec2:DescribeVpcs` | Exact "VPCs per Region" count | "Optional permission missing"; CloudWatch value used |
| `iam:GetAccountSummary` | Exact IAM roles and policies counts | "Optional permission missing"; CloudWatch value used |
| `ce:GetCostAndUsage` | Region gap check | "Optional permission missing" (or "unavailable" if Cost Explorer is off for the account) |

### Minimum for read-only monitoring

With `observe` mode, the minimum is:

- `servicequotas:ListServices`, `ListServiceQuotas`, `GetServiceQuota`, `GetAutoManagementConfiguration`, `ListRequestedServiceQuotaChangeHistory`
- `health:DescribeEvents`, `DescribeEventDetails`, `DescribeAffectedEntities`
- `support:DescribeSeverityLevels`
- `ec2:DescribeRegions`
- `cloudwatch:GetMetricStatistics`

Optional (QuotaWarden works without them and shows "Optional permission missing"): `cloudwatch:GetMetricData`, `cloudwatch:ListMetrics`, `ec2:DescribeVpcs`, `iam:GetAccountSummary` and `ce:GetCostAndUsage`. `StartAutoManagement` and `StopAutoManagement` are needed only in the notify modes and for Enable/Disable.

### Cost in the monitored account

CloudWatch and Cost Explorer calls are made with the role's credentials, so they are billed to the monitored account. `GetMetricStatistics` and `ListMetrics` count against the standard CloudWatch API requests; `GetMetricData` is billed per metric requested. The `ListMetrics` prefilter keeps the number of metrics low. `RegionGapCheck=false` removes the Cost Explorer call (US$0.01 per account per day).

### When access is gone

If the role can't be assumed (deleted, trust changed, wrong ExternalId), the account shows "Access revoked or expired". Its collection jobs are acknowledged (log `QW_ACCESS_MISSING`) instead of retried into the dead-letter queue, and dispatch pauses until access returns.

## Central account roles

| Role | Used by | Can do |
|---|---|---|
| `<StackName>-task-role` | Scheduler (ECS) | `sts:AssumeRole` on roles whose name starts with `DirectRoleNamePrefix` (optionally limited by `AllowedOrgIds` / `AllowedOrgPaths`); `kms:Decrypt` of ExternalIds with the stack's ExternalId key; read and write this stack's DynamoDB tables; publish to its SNS topics, with `kms:GenerateDataKey*` and `kms:Decrypt` on the topic key only (the `NotificationsKmsKeyArn` output of the notifications stack, through SNS only); send jobs to its SQS queue. It has no Service Quotas, Health, Support or EC2 permissions in the central account: those calls run with the assumed customer role |
| `<StackName>-quota-collector-role` | Lambda collector | `sts:AssumeRole` on roles whose name starts with `DirectRoleNamePrefix` (same optional Organization limits); `kms:Decrypt` of ExternalIds with the stack's ExternalId key; read registry items; write quota, summary and coverage items and read Region config in DynamoDB; queue alerts; consume and send to its own SQS queue; write to its own log group |
| `<StackName>-web-task-role` | Web dashboard (the `<StackName>-web` Lambda function; trusts `lambda.amazonaws.com` only) | Read its three secrets (`<StackName>/api-key`, `flask-secret-key`, `cognito-client-secret`) at start, with `kms:Decrypt` through Secrets Manager only; decrypt its own function environment; write X-Ray traces; VPC network interfaces and its log group (`AWSLambdaVPCAccessExecutionRole`). Read this stack's dashboard tables (the account registry only through its `ByStatus` index). Write: its own sessions; AM and Collect Now requests as `AmRequests` puts limited to the request attributes; Mark resolved / Reopen as an `UpdateItem` limited to the resolution attributes of a record; Enforce, renames, the global Collect Now request and the cache-generation counter (`_web_cache_generation`) in the account and Region config tables. Manage SNS subscriptions. An explicit Deny blocks `sts:AssumeRole`, `sts:TagSession`, `servicequotas:StartAutoManagement`, `StopAutoManagement` and `sqs:SendMessage` |
| `<StackName>-web-authorizer-role` | API Gateway authorizer (`<StackName>-web-authorizer`) | `secretsmanager:GetSecretValue` on the Flask key and API key secrets only; `dynamodb:GetItem` on `<StackName>-Sessions` only; `kms:Decrypt` on the data key through Secrets Manager and DynamoDB, and for its own environment; X-Ray; VPC network interfaces and its log group. An explicit Deny blocks the ExternalId key |
| `<StackName>-execution-role` | ECS task execution (scheduler) | Pull the image, write logs, and read this stack's secrets to inject them into the scheduler container |

The web dashboard never assumes customer roles and never reads ExternalIds: IAM denies it the registry base table and the key policy denies it `kms:Decrypt`. Actions from the dashboard are queued in DynamoDB and run by the scheduler.

The SNS topics are encrypted with a customer managed key (`alias/<StackName>-notifications`, or `KmsKeyArn` when set). Only the scheduler task role publishes, so only it has an IAM grant on that key; the web role and the collector role don't publish and have none. CloudWatch alarms publish through the key policy, which allows `cloudwatch.amazonaws.com` only for alarms named `<StackName>-*` in this account and Region ([architecture.md](architecture.md#encryption)).

Two limits of the web role's write grants, accepted for this sample:

- `AmRequests`: the web tier writes requests with `BatchWriteItem` (25 per call). IAM authorizes `BatchWriteItem` as one action and can't allow its puts without its deletes, so the web role could delete a request item. The attribute list (`dynamodb:Attributes`) limits what a put may carry. The table holds queued requests only (no secrets, 30-day TTL), and the scheduler runs only items it finds.
- `QuotaWardenRecords`: the grant is limited to the resolution attributes and the table and index keys (`account_id`, `quota_key`, `path_status`, `last_updated`), and `ReturnValues` can't return the whole item. Within those attributes the web role can update any record of this stack.

`test_web_role_layout.py` lists every DynamoDB write of the web routes and checks it against the web role, conditions included.

The `sts:AssumeRole` grant covers a role-name prefix in any account rather than a list of ARNs, so registering an account changes no IAM policy and there is no per-stack account limit. Three checks keep it narrow: the customer role trusts only your two QuotaWarden roles with the ExternalId, QuotaWarden assumes a role only for an `active` registry account, and the optional `AllowedOrgIds` / `AllowedOrgPaths` parameters limit the grant to your customers' Organizations ([onboarding-at-scale.md](onboarding-at-scale.md#limits-and-guardrails)).

## Deployer

The role that runs `build-and-push.sh` and `deploy.sh` needs permissions to
create the stacks ([deployment.md](deployment.md#prerequisites)). Two groups
of permissions are easy to miss:

| Permissions | Resource | Why |
|---|---|---|
| `kms:CreateGrant`, `kms:RetireGrant`, `kms:DescribeKey`, `kms:Decrypt`, `kms:GenerateDataKey*` | The data key (`alias/<StackName>-data`, or `KmsKeyArn`) | DynamoDB, ECR and Secrets Manager create grants on the key when CloudFormation creates the tables, the repository and the secrets, and retire them on deletion. `deploy.sh` writes secret values and uploads the Lambda package to the artifacts bucket (SSE-KMS). |
| `apigateway:*` on `arn:<partition>:apigateway:<region>::/restapis*`, `apigateway:GET`/`PATCH` on `/account`, `wafv2:*` (Regional web ACLs and `AssociateWebACL`), `lambda:*` on `<StackName>-*` functions (including `PublishVersion`, aliases, `PutProvisionedConcurrencyConfig`, `AddPermission`), `iam:PassRole` for `<StackName>-web-task-role`, `<StackName>-web-authorizer-role` and the API Gateway logging role, `ecr:SetRepositoryPolicy`/`GetRepositoryPolicy` | API Gateway, WAF, Lambda and ECR | The web tier: the REST API, its stage and gateway responses, the regional web ACL, the web function and the authorizer, and the repository policy that lets Lambda pull the image. No CloudFront or Elastic Load Balancing permissions are needed. |

With the data key created by the stack, the key policy's account-root
statement lets IAM policies grant these actions. With your own key in
`KmsKeyArn`, its key policy must allow them for the deployer.
