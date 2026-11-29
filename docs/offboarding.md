# Offboarding an account

Use this when an account should no longer be monitored. Do the steps in order: stopping Automatic Management (AM) needs QuotaWarden's access to the account, so do it before access is removed. For many accounts, see also [onboarding-at-scale.md](onboarding-at-scale.md#offboarding-at-scale).

## 1. Agree what happens to Automatic Management

AM keeps adjusting quotas in the account after QuotaWarden stops watching it. Agree with the account owner, per Region, whether to:

- **leave AM on** (the account owner manages it from now on), or
- **stop AM** before access is removed.

To stop it, use **Disable AM** for each Region on the dashboard (the kill switch `QuotaWardenPaused` must be `false`), or the account owner can run, in each Region:

```bash
aws service-quotas stop-auto-management --region <region>
```

## 2. Remove the account from QuotaWarden

```bash
./deploy/scripts/remove-direct-account.sh deploy/cloudformation/parameters.json <ACCOUNT_ID>
```

It takes seconds and updates no stack. It marks the account `removed` in the account registry and deletes its encrypted ExternalId, so QuotaWarden stops assuming the account's role at once (the collector within 30 seconds; jobs still queued for it are acknowledged and dropped, not retried), and the dashboard stops showing it after the next scheduler poll. It doesn't change AM (step 1). It refuses to remove the last registered account.

Add `--purge` to also delete the account's stored quota rows (`<StackName>-ServiceQuotas`) and summaries (`<StackName>-Summaries`); it asks for confirmation unless you add `--yes`. Other data stays until you delete it (step 3). For many accounts, use `remove-direct-accounts-bulk.sh` with a file of account IDs.

## 3. Delete the account's data

All DynamoDB tables use `DeletionPolicy: Retain`, and removing the account doesn't delete its items. Delete the items whose `account_id` is the account's ID from every table that holds per-account data:

- `-ServiceQuotas` (partition key `<ACCOUNT_ID>#<region>`) and `-Summaries` (partition key `acct#<ACCOUNT_ID>`): `remove-direct-account.sh --purge` deletes them.
- `-Accounts`: the registry item stays with status `removed` and no ExternalId; delete it with `delete-item` if you need to.
- `account_id` is the partition key, so `query` finds the items: `<StackName>-QuotaWardenRecords`, `-QuotaWardenAccountConfig`, `-QuotaWardenRegionConfig`, `-QuotaWardenAssessments`.
- `account_id` is the key of an index: query `-HealthEvents` with `--index-name EventsByAccount`, then delete each item by its table key (`event_arn`).


For example, for the Region config table:

```bash
aws dynamodb query --table-name <StackName>-QuotaWardenRegionConfig \
  --key-condition-expression "account_id = :a" \
  --expression-attribute-values '{":a":{"S":"<ACCOUNT_ID>"}}' \
  --projection-expression "account_id, #r" --expression-attribute-names '{"#r":"region"}'
# then delete-item for each key returned
```

Check your own retention obligations before deleting anything.

## 4. Remove access

Ask the account owner to delete the role stack (`quotawarden-direct-trust` if they used the example name; the stack that has the `TrustingRoleArn` output). If the role was created by a StackSet, delete the account's stack instance instead ([onboarding-at-scale.md](onboarding-at-scale.md#offboarding-at-scale)).
