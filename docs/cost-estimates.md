# QuotaWarden Cost Estimates
Costs fall in the central account (where QuotaWarden runs) and, for the
CloudWatch usage reads, in each monitored account. Prices below are us-east-1
on-demand list prices at the time of writing; check the AWS pricing pages
for your Region before quoting them. Every figure on this page is an
estimate, not a quote. For costs at 10 to 1,000 accounts, see
[sizing.md](sizing.md).
## What is billed
| Component | Default size | Billing model |
|---|---|---|
| API Gateway REST API | 1 Regional API, `prod` stage, response streaming | Per request ($3.50 per million in us-east-1; a streamed response counts one request per started 10 MB) + data out |
| Lambda web function | `WebFunctionMemory` 1,024 MB, on demand (`WebProvisionedConcurrency=0`) | Per request + GB-seconds; provisioned instances per hour |
| Lambda authorizer | 256 MB, runs for every request | Per request + GB-seconds |
| ECS Fargate scheduler service | 1 task, 0.5 vCPU, 2 GB (`SchedulerTaskCpu`/`SchedulerTaskMemory`) | Always on |
| AWS WAF web ACL (regional) | 1 ACL, 3 rules (2 managed rule groups + rate limit `WafRateLimit`) | Monthly per ACL and rule + requests |
| Secrets Manager | 5 secrets | Monthly per secret + API calls |
| NAT gateway | 1, on by default (`UseNatGateway=true`) | Hourly + data processed |
| VPC endpoints | 9 interface endpoints in 2 AZs (`CreateVpcEndpoints=true`); DynamoDB and S3 gateway endpoints | Interface: hourly per AZ + data; gateway: free |
| Lambda quota collector | 512 MB (`CollectorMemorySize`), one job per account and region | Per request + GB-seconds |
| SQS | Job queue + DLQ | Per request |
| DynamoDB | On-demand tables, including the `<StackName>-Accounts` registry | Per request + storage |
| KMS | ExternalId key (always); the data key `alias/<StackName>-data` and the SNS topic key `alias/<StackName>-notifications` (when `KmsKeyArn` is empty) or your key when `KmsKeyArn` is set | Monthly per key + requests |
| CloudWatch | Log groups (`LogRetentionDays`), 29 alarms (about 42 alarm metrics), the `<StackName>-operations` dashboard, custom metrics | Ingestion, storage, per alarm metric, per dashboard |
| S3 access-log bucket | The server access logs of both buckets (including the log bucket's own, a small extra stream) | Storage + requests |
| SNS, Cognito, ECR, S3 artifacts bucket | Small | Mostly within free tiers at this scale |
| Cost Explorer (`RegionGapCheck`) | 1 `GetCostAndUsage` call per account per day | USD 0.01 per call, billed to the account that makes it |
| CloudWatch usage reads | `ListMetrics`, then `GetMetricData` / `GetMetricStatistics` | Made with customer credentials, so billed to the **customer** account |
## Fixed cost (independent of account count)
With the default networking (private subnets, NAT gateway, VPC endpoints):
| Item | Calculation | Monthly |
|---|---|---|
| Scheduler task | 730 h × (0.5 × $0.04048 + 2 × $0.004445) | ~$21 |
| WAF | $5 per ACL + 3 × $1 per rule, plus requests | ~$8 |
| Secrets Manager | 5 × $0.40 | ~$2 |
| NAT gateway | 730 h × $0.045, plus $0.045 per GB processed | ~$33 + data |
| VPC interface endpoints | 9 × 2 AZs × 730 h × $0.01 | ~$131 |
| CloudWatch alarms and dashboard | 42 alarm metrics × $0.10 + 1 dashboard × $3 | ~$7 |
| KMS keys | ExternalId key + data key + SNS topic key, 3 × $1, plus requests ([KMS pricing](https://aws.amazon.com/kms/pricing/)) | ~$3 |
| **Subtotal** | | **~$205** |
DynamoDB storage, ECR, log ingestion, the access-log bucket, NAT data and
the other small items add to this. The fixed cost comes to about **US$210 to
230 per month** with the defaults.

## Web tier

The dashboard runs on API Gateway and Lambda, so it costs nothing while
nobody uses it (with `WebProvisionedConcurrency=0`). Per 100,000 requests
(pages, API calls and static files) it is about US$1: API Gateway $0.35, the
web function about $0.52 (300 ms at 1,024 MB, plus $0.20 per million
requests), the authorizer about $0.03 and WAF requests $0.06. See
[sizing.md](sizing.md#web-tier) for the calculation.

`WebProvisionedConcurrency` removes cold starts. Each provisioned instance at
1,024 MB costs about **US$11 per month** (1 GB × 730 h × 3,600 s ×
$0.0000041667 per GB-second, [Lambda pricing](https://aws.amazon.com/lambda/pricing/)),
billed whether it serves requests or not. On demand, the first request
after an idle period took 3 to 4.5 s in the load test on a test deployment
in us-east-1 (November 2026). Provisioned concurrency shortens it by the web
function's part, about 1.5 to 3.5 s; the authorizer's first invocation on a
new instance (about 3 s) stays, because provisioned concurrency is set only
on the web function. Two instances, enough for one or two operators, cost
about US$22 per month. The cost model inputs are in
[sizing.md](sizing.md#inputs).

A full quotas CSV export for 1,000 accounts runs the web function for about
5 minutes: about 300 s × 1 GB × $0.0000166667, or US$0.005 per export, plus
API Gateway streaming charges ([API Gateway pricing](https://aws.amazon.com/api-gateway/pricing/)).
The export cap (`WebMaxConcurrentExports` 10) bounds this at 10 exports
running at once; each export also writes 4 small DynamoDB items (take and
give back two slot leases), well under US$0.01 per thousand exports.

Reserved concurrency (`WebReservedConcurrency` 120,
`WebAuthorizerReservedConcurrency` 120) costs nothing; it only sets aside
part of the account's Regional Lambda concurrency ([architecture.md](architecture.md#web-tier-limits)).

`CreateVpcEndpoints=false` removes the interface endpoints (about $131 per
month) and sends that traffic through the NAT gateway, where it is billed per
GB processed. The fixed cost is then about **US$80 to 100 per month**.
`UseNatGateway=false` removes the NAT gateway too, but then sign-in,
Slack/Jira webhooks and cross-Region calls fail; see
[architecture.md](architecture.md#network-defaults).
## Cost per account
The variable cost in the central account is the collector Lambda, SQS and
DynamoDB requests. We estimate it at about **$0.45 per account per month**
at 4 Regions with row skipping. This is an estimate from the model inputs in
[sizing.md](sizing.md#inputs) (job time, memory and list prices), not a
measurement. The daily Cost Explorer call adds USD 0.01 per
account per day (about $0.30 a month) to whichever account it is billed to.
The collector skips quota rows that didn't change (rewritten at least
weekly), and it queries only the usage metrics that have data, which keeps
both the Lambda time and the customer's CloudWatch requests low.
Lambda duration depends mainly on the number of regions per account
(`RegionAllowlist`) and on Service Quotas throttling in large regions.
[sizing.md](sizing.md) gives the concurrency settings, the cycle time and
an upper bound for DynamoDB for 10 to 1,000 accounts at 4 and 17 Regions.
## Summary
| Part | Estimate |
|---|---|
| Fixed, central account | about US$210 to 230 per month (about US$80 to 100 with `CreateVpcEndpoints=false`) |
| Web tier | about US$1 per 100,000 dashboard requests, plus about US$11 per month per `WebProvisionedConcurrency` instance |
| Per monitored account | about US$1 to 3 per month |
The per-account range covers the collector, SQS and DynamoDB requests in the
central account (about $0.45), the daily Cost Explorer call (about $0.30),
and the CloudWatch usage reads billed to the monitored account. It grows
with the number of Regions in `RegionAllowlist` and the number of usage
metrics with data. These figures are estimates from the components above,
not measurements; use the [AWS Pricing Calculator](https://calculator.aws/)
for your own case.
`RegionGapCheck=false` removes the Cost Explorer calls, and
`BedrockCheckEnabled=false` removes the per-model Bedrock CloudWatch reads. The 8-hour cooldown on **Collect Now**
(`QUOTAWARDEN_COLLECT_COOLDOWN`) prevents repeated full collections.
