# Onboarding many accounts with CloudFormation StackSets

This guide creates the QuotaWarden role in many accounts of an AWS Organization with a service-managed StackSet, then registers all of them in QuotaWarden with one run of `add-direct-accounts-bulk.sh`. For a single account, see [direct-onboarding.md](direct-onboarding.md).

## Prerequisites

- QuotaWarden is deployed in the central account ([deployment.md](deployment.md)). The bulk script stops if the stack has no account registry table (`<StackName>-Accounts`).
- In the Organization that holds the accounts: trusted access for CloudFormation StackSets is turned on (service-managed permissions). You run the StackSet commands in the management account, or in a delegated administrator account with `--call-as DELEGATED_ADMIN` added to each command.
- `jq`, `openssl`, AWS CLI v2, and `python3` with `boto3` (`pip install boto3`) for the registry scripts.

The central account can be a member of the same Organization or of a different one. The role template trusts the central account ID you pass, whichever Organization it belongs to.

## 1. Choose an ExternalId strategy

Use **one random ExternalId per Organization** (or per customer, if you monitor several customers' Organizations):

```bash
mkdir -p ~/.quotawarden && chmod 700 ~/.quotawarden
(umask 077; openssl rand -hex 32 > ~/.quotawarden/org-example.externalid)
```

Sharing one value across the accounts of one Organization is acceptable because the ExternalId is not the main control. The role's trust policy also pins `aws:PrincipalArn` to `<StackName>-task-role` and `<StackName>-quota-collector-role` in your central account, so no other identity can assume it even with the ExternalId. Keep the file private and never pass the value on the command line.

If you need a different ExternalId per account, deploy the stack instances one account at a time with `--parameter-overrides` for each account, and put one `external_id` per row in the input file in step 4.

## 2. Create the StackSet

Write the StackSet parameters to a file with mode 0600, reading the ExternalId from its file:

```bash
(umask 077; jq -n --rawfile eid ~/.quotawarden/org-example.externalid \
  --arg central "<CENTRAL_ACCOUNT_ID>" --arg stack "<StackName>" \
  '[{ParameterKey:"PartnerAccountId",ParameterValue:$central},
    {ParameterKey:"PartnerQuotaWardenStackName",ParameterValue:$stack},
    {ParameterKey:"ExternalId",ParameterValue:($eid|rtrimstr("\n"))}]' \
  > ~/.quotawarden/stackset-params.json)
```

Create the StackSet. IAM is global, so the role needs only one Region:

```bash
aws cloudformation create-stack-set \
  --stack-set-name quotawarden-direct-trust \
  --template-body file://deploy/cloudformation/customer-trusting-role-direct.yaml \
  --permission-model SERVICE_MANAGED \
  --auto-deployment Enabled=true,RetainStacksOnAccountRemoval=false \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameters file://$HOME/.quotawarden/stackset-params.json
```

Deploy it to one or more organizational units (OUs), in one Region:

```bash
aws cloudformation create-stack-instances \
  --stack-set-name quotawarden-direct-trust \
  --deployment-targets OrganizationalUnitIds=ou-xxxx-xxxxxxxx \
  --regions us-east-1 \
  --operation-preferences FailureTolerancePercentage=10,MaxConcurrentPercentage=25,RegionConcurrencyType=PARALLEL
```

Follow the operation with `aws cloudformation describe-stack-set-operation --stack-set-name quotawarden-direct-trust --operation-id <id>`, and list failed instances with `aws cloudformation list-stack-instances --stack-set-name quotawarden-direct-trust`.

Notes:

- A service-managed StackSet doesn't deploy to the Organization's management account. If you want to monitor it, create the role there with a normal stack ([direct-onboarding.md](direct-onboarding.md#2-customer-account-create-the-role)).
- An account that already has a role named `QuotaWarden-Direct-Collector` (for example from a single-account onboarding) fails with "already exists". Delete the old stack first, or set another `RoleName` that starts with `QuotaWarden-Direct-`.
- The role ARN in every account is `arn:aws:iam::<ACCOUNT_ID>:role/QuotaWarden-Direct-Collector` unless you set `RoleName`.

## 3. Build the account list

The bulk script accepts a JSON list of objects. This avoids quoting problems with account names that contain commas:

```bash
aws organizations list-accounts-for-parent --parent-id ou-xxxx-xxxxxxxx \
  --query 'Accounts[?Status==`ACTIVE`].{account_id:Id,name:Name}' \
  --output json > accounts.json
```

`list-accounts-for-parent` returns only the accounts directly in that OU, not in child OUs. Run it per OU and merge the lists (`jq -s 'add' a.json b.json > accounts.json`), or use `aws organizations list-accounts` for the whole Organization.

A CSV works too. It needs a header row; the columns are `account_id` (required), `role_arn`, `external_id`, `name` and `am_mode`, in any order. Lines starting with `#` and blank lines are skipped, and an unknown column is an error:

```csv
account_id,name,am_mode
111111111111,Example Corp production,notify_only
222222222222,Example Corp development,
```

Row rules:

- An empty `role_arn` becomes `arn:<partition>:iam::<account_id>:role/<QW_ROLE_NAME>`. `QW_ROLE_NAME` defaults to `QuotaWarden-Direct-Collector`. The partition comes from the first explicit `role_arn` in the file, otherwise `aws`.
- An empty `external_id` takes `QW_EXTERNAL_ID`, or the script asks once with hidden input.
- `name` and `am_mode` follow the [account field rules](direct-onboarding.md#account-fields). When they are empty, a registered value is kept.

## 4. Check, then register

Read the ExternalId from its file, check the input without any AWS call, then run it:

```bash
QW_EXTERNAL_ID="$(cat ~/.quotawarden/org-example.externalid)"
export QW_EXTERNAL_ID
QW_DRY_RUN=1 ./deploy/scripts/add-direct-accounts-bulk.sh deploy/cloudformation/parameters.json accounts.json
./deploy/scripts/add-direct-accounts-bulk.sh deploy/cloudformation/parameters.json accounts.json
unset QW_EXTERNAL_ID
```

The script validates every row with the same parser QuotaWarden uses at runtime, and lists every error. Nothing is written if any row is invalid. Then it writes one item per account to the account registry, the DynamoDB table `<StackName>-Accounts`, 16 at a time:
- the ExternalId is encrypted with the stack's KMS key (`alias/<StackName>-externalid`) and stored as ciphertext; only the scheduler and the collector roles may decrypt it;
- a new account is written only if it isn't registered yet, and an existing one is updated only if nobody changed it since it was read, so two people running the scripts at the same time don't overwrite each other;
- one Collect Now request is queued per added or updated account.

It prints one line per account and `added N, updated M, unchanged K, failed F`. ExternalIds are never printed or passed on a command line.

No stack is updated and no service restarts. The IAM roles may assume any role whose name starts with `DirectRoleNamePrefix` (see [Limits and guardrails](#limits-and-guardrails)), and QuotaWarden assumes a role only for an account that is `active` in the registry.

The first collection of many accounts takes a while: one job per account and Region. With the defaults (Lambda `MaximumConcurrency` 50, about 210 s per job), 1,000 accounts in 4 Regions take about 4 to 5 hours.

## New accounts

With auto-deployment on, an account that joins a target OU gets the role from the StackSet. QuotaWarden doesn't monitor it until it is registered. Re-run step 3 and step 4: registered accounts are reported as `unchanged`, and only the new ones are added.

## Limits and guardrails

- There is no fixed account limit per stack. Each account is one registry item, and the design point is 1,000 accounts in 4 Regions collected daily.
- The scheduler and collector roles may call `sts:AssumeRole` on `arn:aws:iam::*:role/<DirectRoleNamePrefix>*` (up to three comma-separated prefixes). The customer role's trust policy (ExternalId plus `aws:PrincipalArn` pinned to your two QuotaWarden roles) and the registry check decide which accounts are reached.
- To restrict the grant to your customers' Organizations, set the optional parameters `AllowedOrgIds` (comma-separated `o-...` IDs, checked with `aws:ResourceOrgID`) or `AllowedOrgPaths` (`o-.../r-.../ou-.../`, checked with `aws:ResourceOrgPaths`) on the IAM and Lambda collector stacks. Leave both empty to allow accounts outside any Organization.

## ExternalId rotation

Rotate in two phases so collection never stops:

```bash
read -r -s QW_NEW_EXTERNAL_ID && export QW_NEW_EXTERNAL_ID   # paste, then Enter
./deploy/scripts/rotate-direct-external-id.sh deploy/cloudformation/parameters.json --all
unset QW_NEW_EXTERNAL_ID
```

1. The script stores the new ExternalId and keeps the current one as the previous ExternalId. QuotaWarden tries the new value first and, when the role refuses it, the previous one (log `QW_EXTERNAL_ID_FALLBACK account=<id>`).
2. Update the StackSet with the new value (`aws cloudformation update-stack-set ... --parameters` with a new 0600 parameters file, as in step 2).
3. When `QW_EXTERNAL_ID_FALLBACK` no longer appears in the collector and scheduler logs, finish:
   ```bash
   ./deploy/scripts/rotate-direct-external-id.sh deploy/cloudformation/parameters.json --all --finish
   ```

Instead of `--all`, pass one account ID or a file of account IDs. See [secret-rotation.md](secret-rotation.md#externalids).

## Offboarding at scale

1. Decide per account whether to stop Automatic Management, and do it while QuotaWarden still has access ([offboarding.md](offboarding.md#1-agree-what-happens-to-automatic-management)).
2. Remove the accounts from QuotaWarden with one run. The file holds one account ID per line, or a CSV with an `account_id` column:
   ```bash
   ./deploy/scripts/remove-direct-accounts-bulk.sh deploy/cloudformation/parameters.json leaving.txt
   ```
   Each account is marked `removed` in the registry and its encrypted ExternalId is deleted, so QuotaWarden stops assuming its role at once (the collector within 30 seconds; jobs still queued for it are acknowledged and dropped, not retried). The script refuses a run that would leave no registered account. Add `--purge` to also delete the accounts' stored quota rows and summaries; it asks for confirmation unless you add `--yes`.
3. Delete the roles. For some accounts, delete their stack instances:
   ```bash
   aws cloudformation delete-stack-instances \
     --stack-set-name quotawarden-direct-trust \
     --deployment-targets OrganizationalUnitIds=ou-xxxx-xxxxxxxx,Accounts=111111111111,AccountFilterType=INTERSECTION \
     --regions us-east-1 --no-retain-stacks
   ```
   For all accounts, delete the instances for every target OU, wait for the operation to finish, then run `aws cloudformation delete-stack-set --stack-set-name quotawarden-direct-trust`. With `RetainStacksOnAccountRemoval=false`, an account that leaves a target OU loses the role when it leaves.
4. Delete the accounts' other data if you need to ([offboarding.md](offboarding.md#3-delete-the-accounts-data)).
