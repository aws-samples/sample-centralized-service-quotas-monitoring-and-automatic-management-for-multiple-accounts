# QuotaWarden Sizing

This page sizes the collector and estimates the monthly cost for 10 to 1,000
accounts at 4 and 17 Regions. **Every number on this page is an estimate**,
computed from the inputs below. None of them is a measurement at that scale
or a quote. Check the AWS pricing pages for your Region and use the
[AWS Pricing Calculator](https://calculator.aws/) for your own case.

## Inputs

| Input | Value | Source |
|---|---|---|
| Collector job time | 210 s average, 391 s maximum | Measured on 3 accounts; one job is one (account, Region) |
| Collector memory | 512 MB (`CollectorMemorySize`) | Template default |
| Lambda price | $0.0000166667 per GB-second | us-east-1 list price, x86 |
| DynamoDB on-demand | $0.125 per million read request units, $0.625 per million write request units, $0.25 per GB-month | us-east-1 list price |
| Collection window | 6 hours (21,600 s) per daily cycle | Design target |
| Fargate | $0.04048 per vCPU-hour, $0.004445 per GB-hour | us-east-1 list price, Linux/x86 |
| API Gateway REST | $3.50 per million requests (a streamed response counts one request per started 10 MB) | us-east-1 list price ([API Gateway pricing](https://aws.amazon.com/api-gateway/pricing/)) |
| Lambda requests | $0.20 per million | us-east-1 list price ([Lambda pricing](https://aws.amazon.com/lambda/pricing/)) |

Job time depends mainly on Service Quotas throttling in large Regions and on
the number of usage metrics with data, so measure it in your own accounts
before you size a large deployment.

## Formulas

- Jobs per day = accounts × Regions (`RegionAllowlist`).
- `MaximumConcurrency` = ceil(jobs × 210 / 21,600), so that a cycle finishes
  within 6 hours, with a minimum of 2. The table rounds the result up to a
  multiple of 5 below 50 and to a multiple of 50 above it, for headroom.
- `ReservedConcurrency` is `MaximumConcurrency` plus headroom for retries and
  Collect Now (5 to 20 extra).
- Cycle hours = jobs × 210 / `MaximumConcurrency` / 3,600.
- Lambda $/month = jobs × 30 × 210 × 0.5 GB × $0.0000166667.

## Collector sizing (estimates)

| Accounts × Regions | Jobs/day | MaximumConcurrency | ReservedConcurrency | Cycle h | Lambda $/mo |
|---|---|---|---|---|---|
| 10 × 4 | 40 | 2 | 5 | 1.2 | 2 |
| 100 × 4 | 400 | 5 | 10 | 4.7 | 21 |
| 500 × 4 | 2,000 | 20 | 30 | 5.8 | 105 |
| 1,000 × 4 | 4,000 | 40 | 50 | 5.8 | 210 |
| 10 × 17 | 170 | 2 | 5 | 5.0 | 9 |
| 100 × 17 | 1,700 | 20 | 30 | 5.0 | 89 |
| 500 × 17 | 8,500 | 100 | 120 | 5.0 | 446 |
| 1,000 × 17 | 17,000 | 200 | 220 | 5.0 | 893 |

Set `MaximumConcurrency` and `ReservedConcurrency` in the parameters file.
`preflight.sh` fails when `MaximumConcurrency` is larger than
`ReservedConcurrency` or when `ReservedConcurrency` is above 1,000. Check the
limits that the collector template version you deploy accepts for both
parameters.

### Lambda concurrency quota

The default Lambda concurrent-executions quota is 1,000 per account and
Region, and Lambda keeps 100 of it unreserved. 1,000 accounts at 17 Regions
needs `ReservedConcurrency` 220, which fits the default quota only when other
functions in the central account reserve less than about 680. Request a
quota increase in Service Quotas before you deploy at that size if the
account runs other Lambda workloads.

## DynamoDB (upper bound)

These figures are the upper bound **before** the collector skips unchanged
rows. With row skipping the reads and writes are lower.

- Reads: about 5,500 read request units per job.
- Writes: every quota row is rewritten at least weekly, about 11,000 write
  request units per (account, Region) per week.
- Storage: about 1 KB × 11,500 items per (account, Region).

| Accounts × Regions | Reads $/mo | Writes $/mo | Storage $/mo |
|---|---|---|---|
| 10 × 4 | 0.8 | 1.2 | 0.1 |
| 100 × 4 | 8 | 12 | 1 |
| 500 × 4 | 41 | 59 | 6 |
| 1,000 × 4 | 83 | 118 | 12 |
| 10 × 17 | 3.5 | 5 | 0.5 |
| 100 × 17 | 35 | 50 | 5 |
| 500 × 17 | 175 | 250 | 24 |
| 1,000 × 17 | 351 | 501 | 49 |

Reads = jobs × 30 × 5,500 × $0.125 / 1,000,000. Writes = jobs × 30/7 ×
11,000 × $0.625 / 1,000,000. Storage = jobs × 11.5 MB × $0.25 per GB.

## Fixed platform cost (estimates)

These costs do not depend on the number of accounts. They use the template
defaults (private subnets, NAT gateway, VPC endpoints, on-demand web function).

| Item | Default | Calculation | $/mo |
|---|---|---|---|
| Web tier | API Gateway, web function (`WebFunctionMemory` 1,024 MB) and authorizer, billed per request; no idle cost with `WebProvisionedConcurrency=0` | see [Web tier](#web-tier) | about 1 per 100,000 requests |
| Scheduler service | 1 task × 0.5 vCPU / 2 GB (`SchedulerTaskCpu`, `SchedulerTaskMemory`) | 730 h × (0.5 × 0.04048 + 2 × 0.004445) | 21 |
| AWS WAF | 1 web ACL, 3 rules | $5 + 3 × $1, plus requests | 8 |
| Secrets Manager | 5 secrets | 5 × $0.40 | 2 |
| NAT gateway | 1 (`UseNatGateway=true`) | 730 h × $0.045, plus $0.045 per GB processed | 33 + data |
| VPC interface endpoints | 9 endpoints × 2 AZs (`CreateVpcEndpoints=true`) | 18 × 730 h × $0.01 | 131 |
| CloudWatch alarms | About 42 alarm metrics (29 alarms: the monitoring stack plus the service and collector alarms) | 42 × $0.10 | 4 |
| CloudWatch dashboard | 1 (`<StackName>-operations`) | $3 | 3 |
| KMS | ExternalId key (always created), the data key `alias/<StackName>-data` and the SNS topic key `alias/<StackName>-notifications` | 3 × $1 | 3 |
| **Total** | | | **about 205 + NAT data + requests** |

`CreateVpcEndpoints=false` removes the interface endpoints (about $131) and
sends that traffic through the NAT gateway instead, where it is billed per GB
processed. The DynamoDB and S3 gateway endpoints are free and stay.
With `KmsKeyArn` set, your key ($1 per month plus requests) replaces the data
key and the SNS topic key, so the total is about $1 lower.
### Web tier

The web tier has no fixed hourly cost unless `WebProvisionedConcurrency` is
set. Per 100,000 dashboard requests (each a page, an API call or a static
file), assuming 300 ms average web function time at 1,024 MB and 30 ms in
the 256 MB authorizer:

| Item | Calculation | $ |
|---|---|---|
| API Gateway | 100,000 × $3.50 / 1,000,000 | 0.35 |
| Web function | 100,000 × 0.3 s × 1 GB × $0.0000166667, plus 100,000 × $0.20 / 1,000,000 | 0.52 |
| Authorizer | 100,000 × 0.03 s × 0.25 GB × $0.0000166667, plus requests | 0.03 |
| WAF requests | 100,000 × $0.60 / 1,000,000 | 0.06 |
| **Total** | | **about 1** |

`WebProvisionedConcurrency=N` keeps N instances warm and adds about
N × $11 per month at 1,024 MB (1 GB × 2,628,000 s × $0.0000041667 per
GB-second, [Lambda pricing](https://aws.amazon.com/lambda/pricing/)); the
duration of requests served by those instances is then billed at the lower
provisioned rate.

Each web function instance serves one request at a time (Lambda), and
`WebReservedConcurrency` (120) caps the instances; the stage throttle
(`ApiThrottleBurstLimit` 100) is set below it
([architecture.md](architecture.md#web-tier-limits)). Size
`WebFunctionMemory` up (1769 MB is one vCPU) if your p95 duration alarm
fires.

### Scheduler size

Keep the scheduler at 0.5 vCPU / 2 GB up to about 500 accounts. From 500
accounts on, set `SchedulerTaskCpu=1024` and `SchedulerTaskMemory=4096`
(1 vCPU / 4 GB, about $42 per month, $21 more than the default). The
scheduler then has room for discovery, dispatch and the notification digests
in one cycle.

## Monthly total (estimates)

Fixed platform cost + Lambda + DynamoDB upper bound, with the larger
scheduler from 500 accounts on. SQS, the web tier requests, ECR, SNS, Cognito, log
ingestion and NAT data are small at these sizes and are not included.

| Accounts × Regions | With VPC endpoints $/mo | `CreateVpcEndpoints=false` $/mo |
|---|---|---|
| 10 × 4 | 210 | 78 |
| 100 × 4 | 248 | 116 |
| 500 × 4 | 438 | 306 |
| 1,000 × 4 | 649 | 517 |
| 10 × 17 | 223 | 92 |
| 100 × 17 | 385 | 253 |
| 500 × 17 | 1,123 | 992 |
| 1,000 × 17 | 2,020 | 1,888 |

`RegionGapCheck=true` adds one Cost Explorer `GetCostAndUsage` call per
account per day (USD 0.01 per call, about $0.30 per account per month),
billed to the account that makes the call. The CloudWatch usage reads are
made with customer credentials and are billed to each monitored account.

## Measured with a synthetic load test

A test deployment (`QW_FAKE_AWS=1`, 1,000 synthetic accounts × 4 Regions,
300 services × 37 quotas = 11,100 quotas per account and Region, default
`MaximumConcurrency` 50) gave these numbers. The fake customer APIs answer
with no latency, so the collector job time below covers only the QuotaWarden
side (DynamoDB, SQS, KMS). Real jobs also wait on Service Quotas and
CloudWatch in the monitored account; plan with the 210 s above.

| Measurement | First collection (new tables) | Later collections |
|---|---|---|
| 4,000 jobs finished in | 1 h 34 min | 14 min |
| Job time p50 / p99 | 28 s / 291 s | 6.7 s / 11.9 s |
| ServiceQuotas write request units | 43.7 million (+10.9 million for the monthly Automatic Management assessment) | 0 (unchanged rows are skipped) |
| ServiceQuotas read request units | 21.9 million | 0.4 million |
| DynamoDB throttled BatchWriteItem requests | 11.6 % | 0 |
| DynamoDB cost per collection | about $37 | about $0.19 |

- **The first collection is write-bound.** A new on-demand table accepts
  about 4,000 write request units per second at first, and every quota row is
  written once, so the first collection of a large fleet takes longer and is
  throttled (the collector retries; nothing is lost). Later collections
  write only changed rows. If the first collection has to be faster,
  pre-warm the ServiceQuotas table (DynamoDB warm throughput, a one-time
  charge) before you onboard a large fleet.
- **Later collections cost less than the DynamoDB upper bound above**: about
  $0.19 of DynamoDB per collection for 1,000 × 4 (about $6 per month) instead
  of about $6.70 per collection. With 210 s jobs the Lambda part is about $7
  per collection, as in the table above.

## Future: Organizations Health and payer Cost Explorer

This release calls AWS Health and Cost Explorer in each monitored account.
Reading Health events through the AWS Organizations organizational view and
Cost Explorer once in the payer account would remove those per-account calls
at large sizes. That is not part of this release.

See also [cost-estimates.md](cost-estimates.md) and
[architecture.md](architecture.md).
