#!/usr/bin/env bash
# Rotate the QuotaWarden API key and Flask signing key.
#
# Writes new random values to <StackName>/api-key and
# <StackName>/flask-secret-key in Secrets Manager, then forces a new
# deployment of the scheduler ECS service and publishes a new version of the
# web Lambda function (new instances read the secrets at start). The API
# Gateway authorizer re-reads the secrets within 5 minutes, or at once when a
# cookie fails to verify with the cached key.
#
# Effects:
#   - every API client must switch to the new API key (read it from Secrets Manager);
#   - every dashboard user is signed out (old session cookies stop verifying).
#
# The next deploy.sh run keeps the rotated values: with ApiKey and
# FlaskSecretKey empty in the parameters file it reuses the stored secrets.
#
# Usage:
#   STACK_PREFIX=quotawarden AWS_REGION=us-east-1 ./deploy/scripts/rotate-secrets.sh [--yes]
set -euo pipefail

STACK_PREFIX="${STACK_PREFIX:-}"
REGION="${AWS_REGION:-us-east-1}"
ASSUME_YES="false"
[[ "${1:-}" == "--yes" ]] && ASSUME_YES="true"

if [[ -z "${STACK_PREFIX}" ]]; then
    echo "ERROR: set STACK_PREFIX to the StackName from your parameters file." >&2
    exit 2
fi

CLUSTER="${STACK_PREFIX}-cluster"
SERVICES=("${STACK_PREFIX}-scheduler")
WEB_FUNCTION="${STACK_PREFIX}-web"
echo "This rotates ${STACK_PREFIX}/api-key and ${STACK_PREFIX}/flask-secret-key in ${REGION},"
echo "then redeploys ${SERVICES[*]} in ${CLUSTER} and the ${WEB_FUNCTION} function."
echo "All users are signed out and API clients need the new key."
if [[ "${ASSUME_YES}" != "true" ]]; then
    read -r -p "Continue? [y/N] " answer
    [[ "${answer}" =~ ^[Yy]$ ]] || { echo "Aborted."; exit 1; }
fi

# Write the values to private temp files so they never appear in a process listing.
tmp="$(mktemp -d)"
chmod 700 "${tmp}"
trap 'rm -rf "${tmp}"' EXIT
( umask 077; openssl rand -hex 24 | tr -d '\n' > "${tmp}/api"; openssl rand -hex 32 | tr -d '\n' > "${tmp}/flask" )

aws secretsmanager put-secret-value --region "${REGION}" \
    --secret-id "${STACK_PREFIX}/api-key" --secret-string "file://${tmp}/api" >/dev/null
aws secretsmanager put-secret-value --region "${REGION}" \
    --secret-id "${STACK_PREFIX}/flask-secret-key" --secret-string "file://${tmp}/flask" >/dev/null
echo "Secrets updated."

for svc in "${SERVICES[@]}"; do
    status="$(aws ecs describe-services --region "${REGION}" --cluster "${CLUSTER}" \
        --services "${svc}" --query 'services[0].status' --output text 2>/dev/null || true)"
    if [[ "${status}" == "ACTIVE" ]]; then
        aws ecs update-service --region "${REGION}" --cluster "${CLUSTER}" \
            --service "${svc}" --force-new-deployment >/dev/null
        echo "Redeploying ${svc}."
    else
        echo "Skipping ${svc} (not found or not active)."
    fi
done


# New web function instances: publish a version with a changed marker
# variable and point the live alias at it (provisioned concurrency follows).
if aws lambda get-alias --region "${REGION}" --function-name "${WEB_FUNCTION}" --name live >/dev/null 2>&1; then
    env_json="$(aws lambda get-function-configuration --region "${REGION}" --function-name "${WEB_FUNCTION}" \
        --query 'Environment.Variables' --output json)"
    printf '{"Variables": %s}' "$(jq --arg t "$(date -u +%Y%m%dT%H%M%SZ)" '. + {QW_SECRETS_ROTATED_AT: $t}' <<<"${env_json}")" \
        > "${tmp}/env.json"
    aws lambda update-function-configuration --region "${REGION}" --function-name "${WEB_FUNCTION}" \
        --environment "file://${tmp}/env.json" >/dev/null
    aws lambda wait function-updated --region "${REGION}" --function-name "${WEB_FUNCTION}"
    version="$(aws lambda publish-version --region "${REGION}" --function-name "${WEB_FUNCTION}" \
        --description "secrets rotated" --query Version --output text)"
    aws lambda update-alias --region "${REGION}" --function-name "${WEB_FUNCTION}" --name live \
        --function-version "${version}" >/dev/null
    echo "Published ${WEB_FUNCTION} version ${version} on the live alias."
else
    echo "Skipping ${WEB_FUNCTION} (no live alias found)."
fi
echo ""
echo "Read the new API key for your API clients with:"
echo "  aws secretsmanager get-secret-value --region ${REGION} --secret-id ${STACK_PREFIX}/api-key --query SecretString --output text"
echo "Users must sign in again. The next deploy.sh run publishes the template's"
echo "configuration again (without QW_SECRETS_ROTATED_AT); the secrets are kept."
