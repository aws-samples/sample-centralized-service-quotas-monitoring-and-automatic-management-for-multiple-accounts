# Secret Rotation Guide

QuotaWarden stores five secrets in AWS Secrets Manager under the stack name
you chose (`StackName` in the params file). The monitored accounts'
ExternalIds live in the account registry. This document describes
how to rotate all of them.

## Secrets Inventory

| Secret | Path | Read by | Purpose | Rotation impact |
|--------|------|---------|---------|-----------------|
| API Key | `<StackName>/api-key` | web function, authorizer | Authenticates external API calls | API consumers need the new key |
| Flask Secret Key | `<StackName>/flask-secret-key` | web function, authorizer, scheduler | Signs session cookies | Active sessions invalidated (users sign in again) |
| Cognito Client Secret | `<StackName>/cognito-client-secret` | web function | OAuth2 client authentication | Sign-in fails until new web function instances start |
| Slack Webhook URL | `<StackName>/slack-webhook-url` | scheduler | Unhappy-path Slack notifications | Old webhook used until the scheduler restarts |
| Jira API Token | `<StackName>/jira-api-token` | scheduler | Jira ticket creation | Ticket creation fails until the scheduler restarts |

The ExternalIds are not in Secrets Manager. Each one is an attribute of its
account's item in the account registry (`<StackName>-Accounts`), encrypted
with the stack's KMS key `alias/<StackName>-externalid` and the encryption
context `{"qw_stack": "<StackName>", "account_id": "<id>"}`. Only the
scheduler and the collector roles may decrypt it; the web role is denied by
the key policy. KMS rotates the key material yearly (`EnableKeyRotation`).

ECS reads secrets when the scheduler task starts, and the web function reads
its three secrets when an instance starts (`deploy/secret_env.py`). After a
change, restart the scheduler service and publish a new web function version
(step 3). The authorizer caches the Flask key and the API key for at most 5
minutes, and re-reads them at once when a cookie does not verify with the
cached key.

## API key and Flask key: the script

`deploy/scripts/rotate-secrets.sh` writes new random values to
`<StackName>/api-key` and `<StackName>/flask-secret-key`, restarts the
scheduler and publishes a new web function version on the `live` alias. It asks for confirmation unless you pass `--yes`:

```bash
STACK_PREFIX=<StackName> AWS_REGION=<region> ./deploy/scripts/rotate-secrets.sh
```

Every API client then needs the new key, and every dashboard user is signed
out. The manual steps below do the same for any single secret.

## Rotation Procedure

### 1. Generate a new value

```bash
# API Key (32 bytes, URL-safe)
NEW_API_KEY=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")

# Flask Secret Key (48 bytes, URL-safe)
NEW_FLASK_KEY=$(python3 -c "import secrets; print(secrets.token_urlsafe(48))")
```

### 2. Update the secret in Secrets Manager

```bash
aws secretsmanager put-secret-value \
  --secret-id <StackName>/api-key \
  --secret-string "$NEW_API_KEY"
```

Keep `ApiKey` and `FlaskSecretKey` empty in the params file: `deploy.sh`
then reuses the stored values. A value in the params file overwrites the
secret on the next deploy. The same applies to `SlackWebhookUrl` and
`JiraApiToken` (keep them `placeholder`).

### 3. Restart the scheduler and the web function

```bash
aws ecs update-service --cluster <StackName>-cluster --service <StackName>-scheduler --force-new-deployment
```

For the web function, run `rotate-secrets.sh` (it does the same for the API
key and Flask key), or publish a new version yourself: change any
environment variable of `<StackName>-web` (for example add
`QW_SECRETS_ROTATED_AT`), `aws lambda publish-version`, then
`aws lambda update-alias --name live --function-version <new version>`.
Requests in flight finish on the old version.

### 4. Verify

```bash
aws ecs describe-services --cluster <StackName>-cluster \
  --services <StackName>-scheduler \
  --query "services[].{name:serviceName,deployments:deployments[].rolloutState}"
aws lambda get-alias --function-name <StackName>-web --name live
```

`/api/v1/health` doesn't need the API key, so it only shows the service is
up. To check the new key, call an authenticated `/api/v1/...` endpoint with
the `X-API-Key` header.

## Cognito Client Secret

The Cognito client secret is managed by Cognito itself. To rotate it:

1. Cognito console → User pool → App client → generate a new secret.
2. Update Secrets Manager:
   ```bash
   aws secretsmanager put-secret-value \
     --secret-id <StackName>/cognito-client-secret \
     --secret-string "<new-client-secret>"
   ```
3. Publish a new web function version (step 3 above).

## ExternalIds

An ExternalId is shared with the account owner, who set it in their
`quotawarden-direct-trust` stack. Rotate it in two phases so collection never
stops:

1. Generate a new value (`openssl rand -hex 32`) and start the rotation. The
   new value is read from `QW_NEW_EXTERNAL_ID`, or prompted for twice with
   hidden input; it is never on the command line:
   ```bash
   read -r -s QW_NEW_EXTERNAL_ID && export QW_NEW_EXTERNAL_ID   # paste, then Enter
   ./deploy/scripts/rotate-direct-external-id.sh deploy/cloudformation/parameters.json <ACCOUNT_ID>
   unset QW_NEW_EXTERNAL_ID
   ```
   The registry item now holds the new ExternalId and the previous one.
   QuotaWarden tries the new value first. When the customer role refuses it,
   it retries once with the previous value and logs
   `QW_EXTERNAL_ID_FALLBACK account=<id>` (never the value).
2. The account owner updates their stack with the new `ExternalId`.
3. When `QW_EXTERNAL_ID_FALLBACK` no longer appears for the account in the
   scheduler log (`/ecs/<StackName>`) and the collector log
   (`/aws/lambda/<StackName>-QuotaCollector-logs`), finish the rotation:
   ```bash
   ./deploy/scripts/rotate-direct-external-id.sh deploy/cloudformation/parameters.json <ACCOUNT_ID> --finish
   ```
   This deletes the previous ExternalId.

Instead of one account ID, pass `--all` or a file with one account ID per
line. A second rotation of an account is refused until the first is
finished. The collector caches registry items for up to 30 seconds, so let a
minute pass between step 1 and the account owner's change.

To replace an ExternalId at once (for example after a compromise, when the
old value must stop working immediately), have the account owner update
their stack and run `add-direct-account.sh` for the account with the new
value in `QW_EXTERNAL_ID`; collection fails between the two changes.

## Rotation Schedule

| Secret | Recommended frequency | Trigger |
|--------|----------------------|---------|
| API Key | Every 90 days | Scheduled or on suspected compromise |
| Flask Secret Key | Every 180 days | Scheduled |
| Cognito Client Secret | On suspected compromise | Manual |
| Slack Webhook URL | On team/workspace changes | As needed |
| Jira API Token | Every 90 days or on staff changes | Scheduled |
| ExternalIds | Per customer, on suspected compromise or staff changes | As needed (two-phase rotation) |

## Emergency Rotation (Suspected Compromise)

1. Rotate immediately (steps 1-3 above).
2. Check CloudTrail for `GetSecretValue` calls, and `Decrypt` calls on the
   ExternalId key, from unexpected principals.
3. Review the API Gateway access logs (`/aws/apigateway/<StackName>-dashboard`) and the web function logs (`/aws/lambda/<StackName>-web`) for unexpected API usage.
4. If the API key was compromised, give the new key to the API consumers.
