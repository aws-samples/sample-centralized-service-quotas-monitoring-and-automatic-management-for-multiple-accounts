# Monitor Service Quotas and roll out Automatic Management across many AWS accounts with QuotaWarden

Teams that run dozens or hundreds of AWS accounts, such as AWS Partners that
operate customer accounts or enterprises with many member accounts, need to
know which Service Quotas are close to their limits before a workload fails.
This post describes QuotaWarden, a sample that monitors Service Quotas across
many accounts and Regions from one central account.

## Problem

Service Quotas and CloudWatch usage metrics are scoped to one account and
one Region. With many accounts, an operator has to sign in to each account,
or build their own collection, to see utilization. Service Quotas Automatic
Management (AM) can raise some limits or send notifications, but it is
turned on per account and per Region, and its Health events arrive in each
account separately. When AWS cannot raise a limit on its own, someone has
to notice the event and open a quota increase request.

## Solution

QuotaWarden runs in one central account. Each monitored account gets one IAM
role that only QuotaWarden can assume, with an ExternalId. Every collection
cycle (every 24 hours by default, or on demand with **Collect Now**), the
scheduler:

- discovers the accounts that are registered and `active` in the account
  registry, a DynamoDB table;
- detects the support plan of each account;
- applies Automatic Management in the account's mode: `observe` (the
  default, no changes), `notify_only` or `notify_and_adjust`;
- collects Service Quotas Health events, which need Business or Enterprise
  Support in the monitored account;
- sends one collection job per account and Region in `RegionAllowlist`;
- rates each quota as OK, Watch, Warning or Critical, with growth per day,
  days to the limit and a suggested new limit.

When a manual increase is needed, QuotaWarden opens an **Action required**
record with next steps, and notifies through Amazon SNS, Slack or Jira. The
record stays open until someone marks it resolved. The dashboard also shows
utilization trends, including Amazon Bedrock tokens and requests per minute.

## Architecture

![QuotaWarden architecture](architecture.svg)

The central account runs these components:

- **Amazon API Gateway** (a Regional REST API) is the only public entry
  point. Its default `execute-api` endpoint accepts only TLS 1.3 and 1.2,
  so no domain name or certificate is needed. A regional **AWS WAF** web
  ACL protects the stage, and a **Lambda authorizer** checks every request
  before it reaches the dashboard.
- **Amazon Cognito** provides hosted sign-in with two groups:
  `QuotaWardenAdmins` (read and change) and `QuotaWardenViewers` (read only).
- **An AWS Lambda web function** serves the dashboard and API from the
  same container image as the scheduler, through the AWS Lambda Web
  Adapter, and never assumes customer roles. It costs nothing while idle.
- **Amazon ECS on AWS Fargate** runs the scheduler service: discovery,
  Automatic Management, Health events, notifications and job dispatch.
- **Amazon SQS and an AWS Lambda collector** process one job per account and
  Region. The collector reads each quota and its peak usage over the last
  7 days, and writes only rows that changed.
- **Amazon DynamoDB** holds state, **AWS Secrets Manager** holds keys and
  tokens, and **Amazon CloudWatch** holds logs, alarms and an operations
  dashboard.

The design point is 1,000 accounts at
4 Regions with a daily cycle. That scale was validated with a synthetic load
test, not with 1,000 real accounts. The [sizing guide](sizing.md) gives the
collector concurrency for 10 to 1,000 accounts.

## How to deploy

1. Copy `deploy/cloudformation/parameters.example.json` to
   `parameters.json`. Set at least `StackName`, `RepositoryName`,
   `RegionAllowlist`, `CognitoDomainPrefix` and `AlertEmail`.
2. Build and push the container image:

   ```bash
   export AWS_REGION=us-east-1
   ./deploy/scripts/build-and-push.sh deploy/cloudformation/parameters.json
   ```

3. Deploy the stacks:

   ```bash
   ./deploy/scripts/deploy.sh deploy/cloudformation/parameters.json
   ```

`deploy.sh` first runs a preflight check and stops before it creates
anything if the configuration can't work. A first deployment takes about 20
to 30 minutes, and `deploy.sh` prints the dashboard URL
(`https://<api-id>.execute-api.<region>.amazonaws.com/prod/`). The
[deployment guide](deployment.md) lists every parameter, how to add your own
domain name, and troubleshooting steps.

## Onboard accounts at scale

QuotaWarden monitors only the accounts in its registry, so you can add and
remove accounts without a stack update. For one account, the account owner
deploys `customer-trusting-role-direct.yaml`, and you run
`add-direct-account.sh`. This takes about a minute.

For many accounts, deploy the same role template with a service-managed
CloudFormation StackSet across an AWS Organization. Then register all
accounts with one run of `add-direct-accounts-bulk.sh`. Use one random
ExternalId per Organization, or per customer. The scripts never take ExternalIds on the command line,
and they store them encrypted with a KMS key.
The [onboarding-at-scale guide](onboarding-at-scale.md) walks through the
StackSet commands, the input file and offboarding.

## Security

- **Least privilege.** The customer role is read-only, except
  `servicequotas:StartAutoManagement` and `StopAutoManagement`, which are
  needed only in the notify modes. Its trust policy requires the ExternalId
  and allows only the scheduler and collector roles of your stack.
  `AllowedOrgIds` and `AllowedOrgPaths` can limit role assumption to your
  Organizations.
- **Web tier isolation.** The web function cannot assume customer roles and
  cannot decrypt ExternalIds. Actions from the dashboard are queued in
  DynamoDB and run by the scheduler.
- **Network.** By default, the web function, the authorizer and the
  scheduler task run in private subnets with no public IP and reach AWS
  APIs through VPC endpoints. Nothing in the VPC accepts inbound
  connections; API Gateway invokes the functions.
- **Encryption.** The stack creates a customer managed data key for the
  tables, secrets, queues, log groups, image repository and artifacts
  bucket. The SNS topics use their own customer managed key, and ExternalIds
  use a third key. You can supply your own key with `KmsKeyArn`.
- **Access.** TLS 1.3 or 1.2 only, with `STRICT` endpoint access. The
  authorizer allows only the sign-in, health and static paths without a
  session; every other route needs a Cognito session (MFA required by
  default), checked again by the app, and changes require the admin group.
- **Logging.** API Gateway access logs record every request with its TLS
  version, and the S3 server access logs of both buckets (the access-log
  bucket logs into its own prefix) go to a private access-log bucket.

The [architecture document](architecture.md) describes the exposure model
and the key policies. The [scanner notes](security-scan-notes.md) list the
scanner findings that remain by design, with their reasons.

## Cost

The [cost estimates](cost-estimates.md) use us-east-1 on-demand list prices
and the default sizes. They are estimates, not quotes:

| Part | Estimated monthly cost |
|---|---|
| Fixed, central account with the default networking | about US$210 to 230 |
| Fixed with `CreateVpcEndpoints=false` | about US$80 to 100 |
| Web tier (API Gateway, web function, authorizer) | about US$1 per 100,000 requests |
| Per monitored account at 4 Regions | about US$1 to 3 |

The CloudWatch usage reads are made with the customer role, so
they are billed to the monitored account. Use the AWS Pricing Calculator
for your own Regions and usage.

## Clean up

1. For each monitored account, follow the offboarding guide: decide whether
   to stop Automatic Management and ask the account owner to delete the role
   stack or the StackSet instances. Run `remove-direct-account.sh` for every
   account except the last one; the script refuses to remove the last
   account, and `destroy.sh --purge` deletes the registry with it.
2. Delete the central stacks:

   ```bash
   ./deploy/scripts/destroy.sh deploy/cloudformation/parameters.json
   ```

`destroy.sh` keeps the DynamoDB tables, the buckets, the collector queues
and the KMS keys, because they have `DeletionPolicy: Retain`. To delete
them too, run `destroy.sh` with `--purge` and type `purge <StackName>` when
asked. The purge cannot be undone, so export what you need first.

## Disclaimer

This is sample code, for non-production usage. You should work with your
security and legal teams to meet your organizational security, regulatory,
and compliance requirements before deployment.
