# Onboarding a customer account

QuotaWarden reaches each monitored account through an IAM role in that account. It calls `sts:AssumeRole` with a mandatory ExternalId. The role trusts only two roles in the central account: `<StackName>-task-role` (scheduler) and `<StackName>-quota-collector-role` (collector).

This page onboards one account at a time. For many accounts in an AWS Organization, use [onboarding-at-scale.md](onboarding-at-scale.md).

The role is read-only except `servicequotas:StartAutoManagement` and `StopAutoManagement`. It can read Service Quotas, Health, the support plan, EC2 Regions and VPCs, CloudWatch metrics, the IAM account summary and Cost Explorer. The full list is in [permissions.md](permissions.md).

## The short version

1. **You** generate an ExternalId (`openssl rand -hex 32`) and send the account owner `customer-trusting-role-direct.yaml`, your central account ID, your `StackName` and the ExternalId ([step 1](#1-central-account-prepare-the-values)).
2. **The account owner** deploys the template and sends back the `TrustingRoleArn` output ([step 2](#2-customer-account-create-the-role)).
3. **You** run `add-direct-account.sh` (seconds, no redeploy, [step 3](#3-central-account-register-the-account)):
   ```bash
   read -r -s QW_EXTERNAL_ID && export QW_EXTERNAL_ID   # paste, then Enter
   ./deploy/scripts/add-direct-account.sh deploy/cloudformation/parameters.json \
       <ACCOUNT_ID> <TrustingRoleArn>
   unset QW_EXTERNAL_ID
   ```
4. **You** check that the account appears after the collection the script queues ([step 5](#5-verify)).

To remove an account, see [offboarding.md](offboarding.md).

## 1. Central account: prepare the values

1. Your **central account ID**: the AWS account QuotaWarden is deployed in. The template calls it `PartnerAccountId`.
2. Your QuotaWarden **StackName** (from your parameters file). The template calls it `PartnerQuotaWardenStackName`.
3. A new **ExternalId** for this account. Keep it private and share it over a secure channel, not in a ticket or chat history:
   ```bash
   openssl rand -hex 32
   ```
   The main protection is that only your two QuotaWarden roles may assume the role (`aws:PrincipalArn`). The ExternalId adds confused-deputy protection on top.
4. Send the account owner `deploy/cloudformation/customer-trusting-role-direct.yaml` and the three values.

## 2. Customer account: create the role

In the monitored account (IAM is global, so one stack in any Region). Read the ExternalId without echo first, so it stays out of shell history:

```bash
read -r -s QW_EXTERNAL_ID   # paste, then Enter
aws cloudformation deploy \
  --template-file deploy/cloudformation/customer-trusting-role-direct.yaml \
  --stack-name quotawarden-direct-trust \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides \
      PartnerAccountId=<CENTRAL_ACCOUNT_ID> \
      PartnerQuotaWardenStackName=<StackName> \
      ExternalId="$QW_EXTERNAL_ID"
unset QW_EXTERNAL_ID
```

`--template-file` is the path from the repository root; use the file name alone if the account owner runs it from the folder you sent it to. Add `--tags Key=Value` to tag the role stack.

Or create the stack in the CloudFormation console with the same parameters.

- `RoleName` defaults to `QuotaWarden-Direct-Collector`. It must start with `QuotaWarden-Direct-`; the template enforces this. If one account is monitored by two QuotaWarden stacks, give each its own role name.
- The role can be assumed only by the two QuotaWarden roles, and only with the ExternalId. Other roles and users in the central account can't assume it.

The account owner sends back the `TrustingRoleArn` stack output, for example `arn:aws:iam::<ACCOUNT_ID>:role/QuotaWarden-Direct-Collector`.

## 3. Central account: register the account

```bash
read -r -s QW_EXTERNAL_ID && export QW_EXTERNAL_ID   # paste, then Enter
QW_ACCOUNT_NAME="Example Corp production" QW_AM_MODE=observe \
./deploy/scripts/add-direct-account.sh deploy/cloudformation/parameters.json \
    <ACCOUNT_ID> arn:aws:iam::<ACCOUNT_ID>:role/QuotaWarden-Direct-Collector
unset QW_EXTERNAL_ID
```

Without `QW_EXTERNAL_ID` the script asks for it with hidden input, so the ExternalId is never on the command line. `QW_ACCOUNT_NAME` and `QW_AM_MODE` are optional. When they are unset, a registered `name` or `am_mode` is kept. The script:
1. validates the entry before any AWS call;
2. writes one item to the account registry, the DynamoDB table `<StackName>-Accounts`, with the ExternalId encrypted by the stack's KMS key (`alias/<StackName>-externalid`);
3. queues a Collect Now for the account.

It updates no stack and restarts nothing: the scheduler and the collector read the registry at runtime. The parameters file is read (`StackName`, `DirectRoleNamePrefix`) but not written. Use the same script to change an account's role ARN, ExternalId, name or mode. The scripts need `python3` with `boto3`.

If the script says `table <StackName>-Accounts not found` after a successful deploy, first check the shell: `aws sts get-caller-identity` must work and `AWS_REGION` must be the deployment Region.

### Account fields

Each registry item holds these fields:

| Field | Required | Rules |
|---|---|---|
| `role_arn` | yes | Must belong to the account, and the role name must start with `DirectRoleNamePrefix` (default `QuotaWarden-Direct-`, up to three comma-separated prefixes). |
| ExternalId | yes | 8 to 1224 characters matching `^[\w+=,.@:/-]+$`. Stored only as KMS ciphertext (`external_id_ct`). |
| `name` | no | Display name, up to 100 characters, no `<`, `>` or control characters. Used in the dashboard, Slack, Jira, SNS and reports. A rename in the dashboard (✎ or ⋯ → Rename) takes precedence. |
| `am_mode` | no | `observe`, `notify_only` or `notify_and_adjust`. The scripts also accept `NotifyOnly`, `notify-only`, `NotifyAndAdjust`, `unchanged` and `leave_unchanged`, and store the normalized value. |
| `status` | set by the scripts | `active` (collected), `paused` (shown, not collected) or `removed`. |

QuotaWarden assumes a role only for an `active` account whose role ARN passes these rules and whose ExternalId decrypts. Anything else is refused before any STS call.

The IAM roles of the scheduler and the collector may call `sts:AssumeRole` on roles whose name starts with `DirectRoleNamePrefix` in any account, optionally limited to your customers' Organizations with the `AllowedOrgIds` or `AllowedOrgPaths` stack parameters. The customer role's trust policy and the registry check decide which accounts are reached.

The ExternalIds don't appear in task definitions, the Lambda configuration, stack parameters, logs or the web API. Only the scheduler and the collector roles may decrypt them. Collection covers the Regions in `RegionAllowlist`.

## 4. Automatic Management

QuotaWarden changes nothing in an account's Automatic Management (AM) until you choose a mode. The deployment default is `QuotaWardenMode` in the parameters file, and an account's `am_mode` overrides it:

- `observe` (default): read-only. The dashboard shows what QuotaWarden would do.
- `notify_only`: enables AM in NotifyOnly mode where it is not configured.
- `notify_and_adjust`: enables AM in NotifyAndAdjust mode, so AWS can raise quotas on its own. Use it only after the account owner has agreed in writing.

If the account owner turns AM off, QuotaWarden alerts and leaves it off, unless **Enforce** is on for that Region.

Precedence, highest first:

1. `QuotaWardenPaused=true`: no AM change at all, manual or by QuotaWarden.
2. A per-Region choice from the dashboard region ⋯ menu (Enable AM, Switch to Notify only or Notify and adjust, Disable AM). QuotaWarden applies it to that Region even when the account's mode is `observe`. It re-applies it after drift only when **Enforce** is on for that Region and the account's mode is `notify_only` or `notify_and_adjust`. With `observe`, QuotaWarden changes nothing on its own, so drift is reported but not corrected.
3. The account's `am_mode` in the registry. It decides what QuotaWarden does on its own in Regions without a manual choice, which mode compliance expects, and the mode used by an Enable without an explicit mode. In an `observe` account, that Enable uses NotifyOnly.
4. The deployment default `QuotaWardenMode` (default `observe`).

A change to `am_mode` or `name` takes effect at the next cycle or Collect Now.

## 5. Verify

1. Click **Collect Now** in the dashboard, or wait for the collection the script queued.
2. The account appears with its name (or account ID) and support plan.
3. Logs:
   ```bash
   # Scheduler: the account is discovered and dispatched
   aws logs tail /ecs/<StackName> --log-stream-name-prefix scheduler --since 30m
   # Collector: one job per Region
   aws logs tail /aws/lambda/<StackName>-QuotaCollector-logs --since 30m | grep "source=direct"
   ```

If the role can't be assumed, the dashboard shows the account as **Access revoked or expired**, even on a first onboarding, and the collector logs `QW_ACCESS_MISSING`. The job is acknowledged rather than retried, and dispatch for the account pauses until access works. Check the ExternalId and the role ARN, and check that `PartnerAccountId` and `PartnerQuotaWardenStackName` in the customer stack match your deployment. Then click **Collect Now**.

Health events need Business or Enterprise Support in the monitored account.

## Rotating the ExternalId

Use the two-phase rotation, so collection continues while the account owner updates their stack:

1. Run `rotate-direct-external-id.sh` with the new value in `QW_NEW_EXTERNAL_ID`. QuotaWarden then tries the new value first and falls back to the old one.
2. The account owner updates their stack with the new `ExternalId`.
3. Run `rotate-direct-external-id.sh ... --finish` to drop the old value.

Details: [secret-rotation.md](secret-rotation.md#externalids).

## Removing an account

Follow [offboarding.md](offboarding.md): agree whether to stop Automatic Management, run `remove-direct-account.sh`, delete the account's data if needed, and ask the account owner to delete the role stack (`quotawarden-direct-trust` if they used the example name; the stack that has the `TrustingRoleArn` output).
