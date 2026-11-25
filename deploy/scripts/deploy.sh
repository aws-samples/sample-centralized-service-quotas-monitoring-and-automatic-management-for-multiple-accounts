#!/usr/bin/env bash
#
# Deploy QuotaWarden CloudFormation stacks in order.
#
# Usage:
#   ./deploy/scripts/deploy.sh [parameters-file.json] [AWS_PROFILE]
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
DEFAULT_PARAMS="${REPO_ROOT}/deploy/cloudformation/parameters.json"

PARAMS_FILE="${1:-${DEFAULT_PARAMS}}"
PROFILE="${2:-${AWS_PROFILE:-}}"
REGION="${AWS_REGION:-us-east-1}"

# Profile arguments - empty when no profile is set (env var credentials).
# Expanded as ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} (bash 3.2 + set -u).
PROFILE_ARGS=()
if [[ -n "${PROFILE}" ]]; then
    PROFILE_ARGS=(--profile "${PROFILE}")
fi

# One private (0700) temp dir per run for every file this script writes:
# secret values, the admin input JSON, templates and the Lambda build.
QW_TMP="$(umask 077 && mktemp -d "${TMPDIR:-/tmp}/qw-deploy.XXXXXX")"
cleanup_tmp() { rm -rf "${QW_TMP}"; }
trap cleanup_tmp EXIT

TEMPLATES_DIR="${REPO_ROOT}/deploy/cloudformation/templates"

# Optional stack tags: QW_STACK_TAGS="Key=Value Key2=Value2". CloudFormation
# copies stack tags to every resource in the stack that supports tags.
STACK_TAG_ARGS=()
if [[ -n "${QW_STACK_TAGS:-}" ]]; then
    read -r -a QW_STACK_TAG_LIST <<< "${QW_STACK_TAGS}"
    STACK_TAG_ARGS=(--tags "${QW_STACK_TAG_LIST[@]}")
fi

if [[ ! -f "${PARAMS_FILE}" ]]; then
    echo "ERROR: parameters file not found: ${PARAMS_FILE}"
    echo "Copy deploy/cloudformation/parameters.example.json and fill it in (see docs/deployment.md)."
    exit 1
fi

# Sanity check that ImageUri has been filled in.
IMAGE_URI_CHECK="$(jq -r '.ImageUri // ""' "${PARAMS_FILE}")"
if [[ -z "${IMAGE_URI_CHECK}" || "${IMAGE_URI_CHECK}" == "TO_BE_FILLED_AFTER_BUILD" ]]; then
    echo "ERROR: ImageUri is not set in ${PARAMS_FILE}."
    echo "Build and push the image first, then update the file."
    exit 1
fi

STACK_PREFIX="$(jq -r '.StackName // "quotawarden"' "${PARAMS_FILE}")"

get_param() {
    local key="$1"
    jq -r --arg k "${key}" '.[$k] // empty' "${PARAMS_FILE}"
}

# get_param with a fallback for parameters that have AllowedValues (an empty
# string would fail CloudFormation validation).
get_param_or() {
    local value
    value="$(get_param "$1")"
    echo "${value:-$2}"
}

# Top-level parameter names of a template: the 2-space-indented keys under
# the top-level "Parameters:" block (python3 stdlib only, no YAML library).
template_parameters() {
    python3 - "$1" <<'PY'
import re, sys
inside = False
with open(sys.argv[1], encoding="utf-8") as fh:
    for line in fh:
        line = line.rstrip("\r\n")
        if not inside:
            inside = re.match(r"^Parameters:\s*(#.*)?$", line) is not None
            continue
        if line and not line[0].isspace() and not line.startswith("#"):
            break
        m = re.match(r"^  ([A-Za-z0-9]+):", line)
        if m:
            print(m.group(1))
PY
}

# Sets FILTERED_PARAMS to the Key=value pairs the template declares. Other
# stacks' templates gain parameters in parallel releases, so a key a template
# does not declare (yet) is reported and dropped instead of failing the
# deploy. For this repository's own templates a unit test checks that every
# key passed is declared, so typos are still caught.
filter_params() {
    local template="$1" declared kv
    shift
    declared="$(template_parameters "${template}")"
    FILTERED_PARAMS=()
    for kv in "$@"; do
        case $'\n'"${declared}"$'\n' in
            *$'\n'"${kv%%=*}"$'\n'*) FILTERED_PARAMS+=("${kv}") ;;
            *) echo "  Note: $(basename "${template}") has no parameter ${kv%%=*}; not passed." ;;
        esac
    done
}

# First 16 hex characters of the SHA-256 of the newline-joined arguments.
config_revision() {
    if command -v sha256sum >/dev/null 2>&1; then
        printf '%s\n' "$@" | sha256sum | cut -c1-16
    else
        printf '%s\n' "$@" | shasum -a 256 | cut -c1-16
    fi
}
deploy_stack() {
    local template="$1"
    local stack_name="$2"
    shift 2

    echo ""
    echo "============================================================"
    echo "Deploying ${stack_name}"
    echo "  Template: ${template}"
    echo "============================================================"

    filter_params "${template}" "$@"
    local params=(${FILTERED_PARAMS[@]+"${FILTERED_PARAMS[@]}"})
    # The web function publishes a new version only when its configuration
    # changes: WebConfigRevision is a hash of the service parameters.
    if [[ "$(basename "${template}")" == "04-service.yaml" ]]; then
        params+=("WebConfigRevision=$(config_revision ${params[@]+"${params[@]}"})")
    fi

    # Skip the change set (15-30 s per stack) when the deployed stack
    # already has this exact template and these exact parameter values.
    # QW_FORCE_DEPLOY=1 always deploys.
    if [[ "${QW_FORCE_DEPLOY:-}" != "1" ]] && stack_unchanged "${template}" "${stack_name}" ${params[@]+"${params[@]}"}; then
        echo "  Unchanged (same template and parameters) - skipped."
        return 0
    fi

    aws cloudformation deploy \
        --template-file "${template}" \
        --stack-name "${stack_name}" \
        --parameter-overrides ${params[@]+"${params[@]}"} \
        --capabilities CAPABILITY_NAMED_IAM \
        --region "${REGION}" \
        ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} \
        ${STACK_TAG_ARGS[@]+"${STACK_TAG_ARGS[@]}"} \
        --no-fail-on-empty-changeset

    echo "  Done."
}

# True only when the stack is in a stable state, its deployed template is
# byte-identical to the local one, and every parameter passed here has the
# same deployed value. Anything else (new stack, failed or rolled-back stack,
# NoEcho parameter, API error) returns false and the normal deploy runs.
stack_unchanged() {
    local template="$1" stack_name="$2"
    shift 2
    local deployed_tpl stack_json rc
    stack_json="$(aws cloudformation describe-stacks --stack-name "${stack_name}" \
        --region "${REGION}" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} --output json 2>/dev/null)" || return 1
    deployed_tpl="$(mktemp "${QW_TMP}/template.XXXXXX")"
    if ! aws cloudformation get-template --stack-name "${stack_name}" --template-stage Original \
            --region "${REGION}" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} --query TemplateBody --output json \
            > "${deployed_tpl}" 2>/dev/null; then
        rm -f "${deployed_tpl}"
        return 1
    fi
    rc=0
    QW_STACK_JSON="${stack_json}" python3 - "${template}" "${deployed_tpl}" "$@" <<'PY' || rc=1
import json, os, sys
local_tpl, deployed_tpl, *overrides = sys.argv[1:]
stack = json.loads(os.environ["QW_STACK_JSON"])["Stacks"][0]
ok = stack["StackStatus"] in ("CREATE_COMPLETE", "UPDATE_COMPLETE")
# A JSON template comes back as an object: never treated as unchanged. The CLI
# may store non-ASCII characters (dashes in descriptions) as "?", depending on
# the locale, so both sides map them to "?" before comparing.
def norm(text):
    return text.encode("ascii", "replace").decode().rstrip("\n")
body = json.load(open(deployed_tpl))
same = isinstance(body, str) and norm(open(local_tpl, encoding="utf-8").read()) == norm(body)
deployed = {p["ParameterKey"]: p.get("ParameterValue", "") for p in stack.get("Parameters", [])}
for kv in overrides:
    key, _, value = kv.partition("=")
    have = deployed.get(key)
    if have is None or have == "****" or have != value:
        same = False
        break
sys.exit(0 if ok and same else 1)
PY
    rm -f "${deployed_tpl}"
    return ${rc}
}

get_output() {
    local stack_name="$1"
    local key="$2"
    aws cloudformation describe-stacks \
        --stack-name "${stack_name}" \
        --query "Stacks[0].Outputs[?OutputKey=='${key}'].OutputValue" \
        --output text \
        --region "${REGION}" \
        ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"}
}

echo "============================================================"
echo "  QuotaWarden — Deploying Infrastructure"
echo "============================================================"
echo "  Region:  ${REGION}"
echo "  Profile: ${PROFILE}"
echo "  Prefix:  ${STACK_PREFIX}"
echo ""

# Preflight runs BEFORE any stack is touched: the fail-closed collection scope
# (region allowlist), emails, concurrency, parameter formats and secrets. A
# missing setting fails the deploy here instead of producing a stack that
# collects nothing.
bash "${SCRIPT_DIR}/preflight.sh" "${PARAMS_FILE}"

# Optional customer managed KMS key (the operator's). Only the database and
# notifications stacks take it directly; each creates its own key when empty.
KMS_KEY_ARN="$(get_param KmsKeyArn)"

# -----------------------------------------------------------------------------
# 0. Database (DynamoDB tables — DeletionPolicy: Retain)
# -----------------------------------------------------------------------------
deploy_stack \
    "${TEMPLATES_DIR}/00-database.yaml" \
    "${STACK_PREFIX}-database" \
    "StackName=${STACK_PREFIX}" \
    "KmsKeyArn=${KMS_KEY_ARN}"

# The data key: KmsKeyArn when set, else the key the database stack creates
# (alias/<prefix>-data). Every later stack that encrypts data at rest gets it
# as its required KmsKeyArn parameter.
DATA_KMS_KEY_ARN="$(get_output "${STACK_PREFIX}-database" DataKmsKeyArn)"
if [[ -z "${DATA_KMS_KEY_ARN}" || "${DATA_KMS_KEY_ARN}" == "None" ]]; then
    echo "ERROR: ${STACK_PREFIX}-database has no DataKmsKeyArn output." >&2
    exit 1
fi

# -----------------------------------------------------------------------------
# 1. Networking
# -----------------------------------------------------------------------------
# Upgrade guard: releases before the API Gateway web tier ran the dashboard
# on ECS behind an internal ALB and CloudFront. The networking stack can't
# drop the ALB security group while that ALB exists, so an in-place upgrade
# is not supported (docs/deployment.md, "Upgrades from the CloudFront
# release"). DynamoDB tables are retained when the service stack is deleted.
if aws cloudformation describe-stack-resource --stack-name "${STACK_PREFIX}-service" \
        --logical-resource-id LoadBalancer \
        --region "${REGION}" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} &>/dev/null; then
    echo "ERROR: ${STACK_PREFIX}-service is the CloudFront/ALB release. Delete the" >&2
    echo "       ${STACK_PREFIX}-monitoring and ${STACK_PREFIX}-service stacks (the DynamoDB" >&2
    echo "       data is retained), then run this script again. See docs/deployment.md," >&2
    echo "       \"Upgrades from the CloudFront release\"." >&2
    exit 1
fi
# The web Lambda function and the scheduler task run in private subnets by
# default, with a NAT gateway for internet egress (Cognito token endpoint,
# webhooks, cross-Region calls) and VPC endpoints for the AWS APIs.
# UseNatGateway / CreateVpcEndpoints=false drop those costs; see
# docs/architecture.md for what then stops working.
USE_PRIVATE_SUBNETS="$(get_param_or UsePrivateSubnets true)"
USE_NAT_GATEWAY="$(get_param_or UseNatGateway true)"
CREATE_VPC_ENDPOINTS="$(get_param_or CreateVpcEndpoints true)"
deploy_stack \
    "${TEMPLATES_DIR}/01-networking.yaml" \
    "${STACK_PREFIX}-networking" \
    "StackName=${STACK_PREFIX}" \
    "UsePrivateSubnets=${USE_PRIVATE_SUBNETS}" \
    "UseNatGateway=${USE_NAT_GATEWAY}" \
    "CreateVpcEndpoints=${CREATE_VPC_ENDPOINTS}"

SUBNET_IDS="$(get_output "${STACK_PREFIX}-networking" PublicSubnetIds)"
TASK_SUBNET_IDS="$(get_output "${STACK_PREFIX}-networking" TaskSubnetIds)"
TASK_ASSIGN_PUBLIC_IP="$(get_output "${STACK_PREFIX}-networking" TaskAssignPublicIp)"
TASK_SG="$(get_output "${STACK_PREFIX}-networking" TaskSecurityGroupId)"

# -----------------------------------------------------------------------------
# 2. ECR (idempotent). ECR encryption can't change after a repository is
#    created, so an existing repository without KMS keeps its stack as is.
# -----------------------------------------------------------------------------
ECR_ENCRYPTION="$(aws ecr describe-repositories \
    --repository-names "$(get_param_or RepositoryName quotawarden)" \
    --query 'repositories[0].encryptionConfiguration.encryptionType' \
    --output text \
    --region "${REGION}" \
    ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} 2>/dev/null || true)"
if [[ -n "${ECR_ENCRYPTION}" && "${ECR_ENCRYPTION}" != "None" && "${ECR_ENCRYPTION}" != "KMS" ]]; then
    echo "  NOTE: the ECR repository exists with ${ECR_ENCRYPTION} encryption. ECR encryption"
    echo "        can't be changed after creation and this sample targets fresh installs,"
    echo "        so the ECR stack is skipped (docs/deployment.md, \"Upgrades\")."
else
    deploy_stack \
        "${TEMPLATES_DIR}/02-ecr.yaml" \
        "${STACK_PREFIX}-ecr" \
        "StackName=${STACK_PREFIX}" \
        "RepositoryName=$(get_param RepositoryName)" \
        "KmsKeyArn=${DATA_KMS_KEY_ARN}"
fi

# -----------------------------------------------------------------------------
# 2b. Notifications (SNS topics). Before IAM: the topics are encrypted with
#     KmsKeyArn or a key this stack creates, and the IAM stack grants the
#     scheduler that key (NotificationsKmsKeyArn). The collector stack's DLQ
#     alert topic uses the same key by its alias.
# -----------------------------------------------------------------------------
deploy_stack \
    "${TEMPLATES_DIR}/06-notifications.yaml" \
    "${STACK_PREFIX}-notifications" \
    "StackName=${STACK_PREFIX}" \
    "AlertEmail=$(get_param AlertEmail)" \
    "KmsKeyArn=${KMS_KEY_ARN}"

SNS_HEALTH_ARN="$(get_output "${STACK_PREFIX}-notifications" HealthEventsTopicArn)"
SNS_ALERTS_ARN="$(get_output "${STACK_PREFIX}-notifications" AlertsTopicArn)"
SNS_KMS_KEY_ARN="$(get_output "${STACK_PREFIX}-notifications" NotificationsKmsKeyArn)"

# -----------------------------------------------------------------------------
# 3. IAM
# -----------------------------------------------------------------------------
# The collector roles may assume ${DirectRoleNamePrefix}* roles; the optional
# AllowedOrgIds / AllowedOrgPaths limit that to your AWS Organizations scope.
# Which accounts are collected comes from the <StackName>-Accounts table, and
# every assume call first checks that the account is registered and active.
deploy_stack \
    "${TEMPLATES_DIR}/03-iam.yaml" \
    "${STACK_PREFIX}-iam" \
    "StackName=${STACK_PREFIX}" \
    "AllowedOrgIds=$(get_param AllowedOrgIds)" \
    "AllowedOrgPaths=$(get_param AllowedOrgPaths)" \
    "KmsKeyArn=${DATA_KMS_KEY_ARN}" \
    "NotificationsKmsKeyArn=${SNS_KMS_KEY_ARN}" \
    "DirectRoleNamePrefix=$(get_param_or DirectRoleNamePrefix QuotaWarden-Direct-)"

TASK_ROLE_ARN="$(get_output "${STACK_PREFIX}-iam" TaskRoleArn)"
WEB_TASK_ROLE_ARN="$(get_output "${STACK_PREFIX}-iam" WebTaskRoleArn)"
WEB_AUTHORIZER_ROLE_ARN="$(get_output "${STACK_PREFIX}-iam" WebAuthorizerRoleArn)"
EXEC_ROLE_ARN="$(get_output "${STACK_PREFIX}-iam" ExecutionRoleArn)"

# -----------------------------------------------------------------------------
# 3c. Secrets Manager (API key, Flask secret, Cognito client secret)
# -----------------------------------------------------------------------------
# Secrets should not live in committed params files. Resolution order:
#   1. value in the params file (explicit override / rotation)
#   2. the value already stored in Secrets Manager (keeps it stable across
#      redeploys, so sessions and API clients are not invalidated)
#   3. a freshly generated random value (first deploy)
existing_secret() {
    aws secretsmanager get-secret-value \
        --region "${REGION}" \
        --secret-id "${STACK_PREFIX}/$1" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} \
        --query SecretString --output text 2>/dev/null || true
}

# Fixed, non-secret value a new secrets stack is created with (see below).
BOOTSTRAP_SECRET="pending-deploy-000000"

resolve_secret() {
    # $1 = params key, $2 = secret suffix, $3 = generator length (bytes)
    local value
    value="$(get_param "$1")"
    if [[ -n "${value}" ]]; then
        echo "${value}"
        return
    fi
    value="$(existing_secret "$2")"
    if [[ -n "${value}" && "${value}" != "None" && "${value}" != "${BOOTSTRAP_SECRET}" ]]; then
        echo "${value}"
        return
    fi
    openssl rand -hex "$3"
}

# Writes a secret value with put-secret-value through a 0600 file in the
# private temp dir. printf is a shell builtin, so the value never appears on
# any command line, and the file is removed straight after the call.
put_secret_file() {
    local secret_id="$1" file rc=0
    file="$(umask 077 && mktemp "${QW_TMP}/secret.XXXXXX")"
    printf '%s' "$2" > "${file}"
    aws secretsmanager put-secret-value --region "${REGION}" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} \
        --secret-id "${secret_id}" \
        --secret-string "file://${file}" >/dev/null || rc=$?
    rm -f "${file}"
    if [[ ${rc} -ne 0 ]]; then
        echo "ERROR: could not write the secret ${secret_id}" >&2
        return 1
    fi
}

# $1 = label, $2 = secret ARN, $3 = wanted value. Writes only when the stored
# value differs.
reconcile_secret() {
    local stored
    stored="$(aws secretsmanager get-secret-value --region "${REGION}" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} \
        --secret-id "$2" --query SecretString --output text 2>/dev/null || true)"
    if [[ "${stored}" == "$3" ]]; then
        echo "  $1: unchanged in Secrets Manager"
    else
        put_secret_file "$2" "$3"
        echo "  $1: written to Secrets Manager"
    fi
}

API_KEY_VALUE="$(resolve_secret ApiKey api-key 24)"
FLASK_SECRET_KEY="$(resolve_secret FlaskSecretKey flask-secret-key 32)"

# Refuse to deploy a placeholder or short key, including one already
# stored in Secrets Manager by an earlier deploy (e.g. from an unedited
# parameters file).
SECRET_POLICY="${REPO_ROOT}/dashboard/app/secret_policy.py"
for pair in "ApiKey:${STACK_PREFIX}/api-key:API_KEY_VALUE" "FlaskSecretKey:${STACK_PREFIX}/flask-secret-key:FLASK_SECRET_KEY"; do
    IFS=: read -r param_name secret_name var_name <<< "${pair}"
    if ! problem="$(printf '%s' "${!var_name}" | python3 "${SECRET_POLICY}" "${param_name}")"; then
        echo "ERROR: ${problem} (parameters file or Secrets Manager secret ${secret_name})."
        echo "       Rotate it:  STACK_PREFIX=${STACK_PREFIX} AWS_REGION=${REGION} ${SCRIPT_DIR}/rotate-secrets.sh"
        echo "       or set a random value of 32+ characters for ${param_name} in ${PARAMS_FILE}."
        exit 1
    fi
done

# Secret values never go into CloudFormation parameters (they would sit in
# the stack's parameter history) or on a command line. A NEW secrets stack is
# created with fixed, non-secret bootstrap values: pending-deploy-000000 is
# 21 characters: above the template MinLength (16) but below the 32-character
# secret policy, so wsgi.py refuses to
# start if one is ever left behind. An EXISTING stack gets none of these keys,
# so CloudFormation keeps its previous values. The real values are written
# right after the stack deploy with put_secret_file.
SECRETS_PARAMS=(
    "StackName=${STACK_PREFIX}"
    "CognitoAppClientSecretValue=placeholder-updated-after-cognito"
    "KmsKeyArn=${DATA_KMS_KEY_ARN}"
)
if ! aws cloudformation describe-stacks --stack-name "${STACK_PREFIX}-secrets" \
        --region "${REGION}" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} &>/dev/null; then
    SECRETS_PARAMS+=(
        "ApiKeyValue=pending-deploy-000000"
        "FlaskSecretKeyValue=pending-deploy-000000"
        "SlackWebhookUrlValue=placeholder"
        "JiraApiTokenValue=placeholder"
    )
fi
deploy_stack \
    "${TEMPLATES_DIR}/07-secrets.yaml" \
    "${STACK_PREFIX}-secrets" \
    "${SECRETS_PARAMS[@]}"

API_KEY_SECRET_ARN="$(get_output "${STACK_PREFIX}-secrets" ApiKeySecretArn)"
FLASK_SECRET_ARN="$(get_output "${STACK_PREFIX}-secrets" FlaskSecretKeySecretArn)"
COGNITO_SECRET_ARN="$(get_output "${STACK_PREFIX}-secrets" CognitoClientSecretArn)"
SLACK_WEBHOOK_SECRET_ARN="$(get_output "${STACK_PREFIX}-secrets" SlackWebhookUrlSecretArn)"
JIRA_TOKEN_SECRET_ARN="$(get_output "${STACK_PREFIX}-secrets" JiraApiTokenSecretArn)"

reconcile_secret "API key (${STACK_PREFIX}/api-key)" "${API_KEY_SECRET_ARN}" "${API_KEY_VALUE}"
reconcile_secret "Flask secret key" "${FLASK_SECRET_ARN}" "${FLASK_SECRET_KEY}"
# Slack and Jira: written only when the params file sets them; otherwise the
# stored value (or the bootstrap placeholder) stays.
SLACK_WEBHOOK_URL="$(get_param SlackWebhookUrl)"
if [[ -n "${SLACK_WEBHOOK_URL}" ]]; then
    reconcile_secret "Slack webhook URL" "${SLACK_WEBHOOK_SECRET_ARN}" "${SLACK_WEBHOOK_URL}"
fi
JIRA_API_TOKEN="$(get_param JiraApiToken)"
if [[ -n "${JIRA_API_TOKEN}" ]]; then
    reconcile_secret "Jira API token" "${JIRA_TOKEN_SECRET_ARN}" "${JIRA_API_TOKEN}"
fi

ACCOUNT_ID="$(aws sts get-caller-identity ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} \
    --query Account --output text --region "${REGION}")"

# -----------------------------------------------------------------------------
# 3d. Artifacts bucket (Lambda code) and the access-logs bucket.
#     The collector stack's code ZIP is uploaded to the artifacts bucket.
# -----------------------------------------------------------------------------
ARTIFACTS_BUCKET="${STACK_PREFIX}-artifacts-${ACCOUNT_ID}"
ACCESS_LOGS_BUCKET=""
# Manage the artifacts bucket in CloudFormation (versioning +
# encryption + public-access-block + retain) instead of `aws s3 mb`.
#
# Safe rollout for existing deployments: if the bucket already exists but is
# NOT managed by the artifacts stack, we do NOT try to CFN-create it (that
# would fail with BucketAlreadyExists). We print an import hint and stop: the
# collector stack needs the artifacts bucket managed by the artifacts stack.
# New deployments get a fully managed, versioned bucket.
if aws cloudformation describe-stacks --stack-name "${STACK_PREFIX}-artifacts" \
    --region "${REGION}" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} &>/dev/null; then
    # Already CFN-managed — reconcile any template changes.
    deploy_stack \
        "${TEMPLATES_DIR}/08-artifacts.yaml" \
        "${STACK_PREFIX}-artifacts" \
        "StackName=${STACK_PREFIX}" \
        "KmsKeyArn=${DATA_KMS_KEY_ARN}" \
        "AccessLogRetentionDays=$(get_param_or AccessLogRetentionDays 90)"
    ACCESS_LOGS_BUCKET="$(get_output "${STACK_PREFIX}-artifacts" AccessLogsBucketName)"
elif aws s3api head-bucket --bucket "${ARTIFACTS_BUCKET}" \
    --region "${REGION}" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} 2>/dev/null; then
    echo ""
    echo "  NOTE: artifacts bucket ${ARTIFACTS_BUCKET} exists but is not managed by CloudFormation."
    echo "  To bring it under management (adds versioning + encryption + TLS-only), import it:"
    echo "    aws cloudformation create-change-set --change-set-type IMPORT \\"
    echo "      --stack-name ${STACK_PREFIX}-artifacts \\"
    echo "      --template-body file://${TEMPLATES_DIR}/08-artifacts.yaml \\"
    echo "      --resources-to-import '[{\"ResourceType\":\"AWS::S3::Bucket\",\"LogicalResourceId\":\"ArtifactsBucket\",\"ResourceIdentifier\":{\"BucketName\":\"${ARTIFACTS_BUCKET}\"}}]' \\"
    echo "      --parameters ParameterKey=StackName,ParameterValue=${STACK_PREFIX} \\"
    echo "      --change-set-name import-artifacts-bucket --region ${REGION}${PROFILE:+ --profile ${PROFILE}}"
    echo "  The collector stack needs the artifacts bucket and its access-logs bucket"
    echo "  from the artifacts stack, so the deployment stops here."
    echo "  Import the bucket as shown above, then re-run deploy.sh."
    echo ""
    exit 1
else
    # Fresh deployment — create the bucket via CloudFormation.
    deploy_stack \
        "${TEMPLATES_DIR}/08-artifacts.yaml" \
        "${STACK_PREFIX}-artifacts" \
        "StackName=${STACK_PREFIX}" \
        "KmsKeyArn=${DATA_KMS_KEY_ARN}" \
        "AccessLogRetentionDays=$(get_param_or AccessLogRetentionDays 90)"
    ACCESS_LOGS_BUCKET="$(get_output "${STACK_PREFIX}-artifacts" AccessLogsBucketName)"
fi
if [[ -z "${ACCESS_LOGS_BUCKET}" || "${ACCESS_LOGS_BUCKET}" == "None" ]]; then
    echo "ERROR: the ${STACK_PREFIX}-artifacts stack has no AccessLogsBucketName output." >&2
    exit 1
fi

# -----------------------------------------------------------------------------
# 3e. Lambda code ZIPs: helpers, and the web authorizer (the service stack
#     needs it; the collector ZIP is built in 4b).
# -----------------------------------------------------------------------------
# Build artifacts in a FRESH per-run directory (never a fixed
# /tmp path; it lives in the private temp dir removed on exit), so an
# interrupted build cannot leave a stale ZIP behind for the next run to reuse.
BUILD_DIR="${QW_TMP}/lambda-build"
mkdir "${BUILD_DIR}"

# Helper: sha256 of a file (portable across macOS/Linux).
sha256_of() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | awk '{print $1}'
    else
        shasum -a 256 "$1" | awk '{print $1}'
    fi
}

# Helper: upload an artifact under a CONTENT-ADDRESSED key (lambda/<name>-<sha>.zip)
# and verify the uploaded object's checksum matches the local hash before we
# reference it in CloudFormation. Echoes the final S3 key on stdout.
upload_content_addressed() {
    local local_file="$1" name="$2"
    local sha key
    sha="$(sha256_of "${local_file}")"
    key="lambda/${name}-${sha}.zip"

    # SHA256 is content-addressed, so re-uploading the same content is a no-op
    # but we still verify the object exists and matches after upload.
    aws s3 cp "${local_file}" "s3://${ARTIFACTS_BUCKET}/${key}" \
        --region "${REGION}" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} >&2

    # Verify: fetch back and compare hashes (rollback evidence / integrity).
    local verify_file="${BUILD_DIR}/verify-${name}.zip"
    aws s3 cp "s3://${ARTIFACTS_BUCKET}/${key}" "${verify_file}" \
        --region "${REGION}" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} >&2
    local uploaded_sha
    uploaded_sha="$(sha256_of "${verify_file}")"
    rm -f "${verify_file}"
    if [[ "${uploaded_sha}" != "${sha}" ]]; then
        echo "ERROR: uploaded ${name} hash ${uploaded_sha} != local ${sha}" >&2
        exit 1
    fi
    echo "  Uploaded ${name}: s3://${ARTIFACTS_BUCKET}/${key} (sha256=${sha})" >&2
    echo "${key}"
}

echo "  Packaging the web authorizer code..."
(cd "${REPO_ROOT}/deploy/lambda/web_authorizer" \
    && zip -X "${BUILD_DIR}/web-authorizer.zip" handler.py >/dev/null)
WEB_AUTHORIZER_S3_KEY="$(upload_content_addressed "${BUILD_DIR}/web-authorizer.zip" "web-authorizer")"
# -----------------------------------------------------------------------------
# 4. Web tier (API Gateway + Lambda) and the ECS scheduler (first pass —
#    creates the API, Cognito params empty)
# -----------------------------------------------------------------------------
# API Gateway logs need the Region's account-level CloudWatch role. Keep an
# existing setting; the service stack creates the role only when there is
# none (or when it already owns the setting).
if aws cloudformation describe-stack-resource --stack-name "${STACK_PREFIX}-service" \
        --logical-resource-id ApiGatewayAccount \
        --region "${REGION}" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} &>/dev/null; then
    APIGW_CW_ROLE=""
else
    APIGW_CW_ROLE="$(aws apigateway get-account --query cloudwatchRoleArn --output text \
        --region "${REGION}" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} 2>/dev/null || true)"
    [[ "${APIGW_CW_ROLE}" == "None" ]] && APIGW_CW_ROLE=""
fi
deploy_stack \
    "${TEMPLATES_DIR}/04-service.yaml" \
    "${STACK_PREFIX}-service" \
    "StackName=${STACK_PREFIX}" \
    "PublicSubnetIds=${SUBNET_IDS}" \
    "TaskSubnetIds=${TASK_SUBNET_IDS}" \
    "TaskAssignPublicIp=${TASK_ASSIGN_PUBLIC_IP}" \
    "TaskSecurityGroupId=${TASK_SG}" \
    "TaskRoleArn=${TASK_ROLE_ARN}" \
    "WebTaskRoleArn=${WEB_TASK_ROLE_ARN}" \
    "ExecutionRoleArn=${EXEC_ROLE_ARN}" \
    "ImageUri=$(get_param ImageUri)" \
    "SnsHealthTopicArn=${SNS_HEALTH_ARN}" \
    "SnsAlertsTopicArn=${SNS_ALERTS_ARN}" \
    "ApiKeySecretArn=${API_KEY_SECRET_ARN}" \
    "FlaskSecretKeySecretArn=${FLASK_SECRET_ARN}" \
    "CognitoClientSecretArn=${COGNITO_SECRET_ARN}" \
    "SlackWebhookUrlSecretArn=${SLACK_WEBHOOK_SECRET_ARN}" \
    "JiraApiTokenSecretArn=${JIRA_TOKEN_SECRET_ARN}" \
    "JiraBaseUrl=$(get_param JiraBaseUrl)" \
    "JiraEmail=$(get_param JiraEmail)" \
    "JiraProjectKey=$(get_param JiraProjectKey)" \
    "QuotaWarningPct=$(get_param_or QuotaWarningPct 80)" \
    "QuotaCriticalPct=$(get_param_or QuotaCriticalPct 95)" \
    "QuotaWatchPct=$(get_param QuotaWatchPct)" \
    "RegionGapCheck=$(get_param_or RegionGapCheck true)" \
    "RegionAllowlist=$(get_param RegionAllowlist)" \
    "DirectRoleNamePrefix=$(get_param_or DirectRoleNamePrefix QuotaWarden-Direct-)" \
    "SchedulerTaskCpu=$(get_param_or SchedulerTaskCpu 512)" \
    "SchedulerTaskMemory=$(get_param_or SchedulerTaskMemory 2048)" \
    "MaxEventAgeDays=$(get_param_or MaxEventAgeDays 7)" \
    "ReminderDays=$(get_param_or ReminderDays 7)" \
    "EscalationDeltaPct=$(get_param_or EscalationDeltaPct 2)" \
    "AutoResolveBelowThreshold=$(get_param_or AutoResolveBelowThreshold false)" \
    "AutoResolveCollections=$(get_param_or AutoResolveCollections 2)" \
    "QuotaWardenMode=$(get_param_or QuotaWardenMode observe)" \
    "QuotaWardenPaused=$(get_param_or QuotaWardenPaused false)" \
    "NotificationProtocols=$(get_param_or NotificationProtocols email)" \
    "EnableWaf=$(get_param_or EnableWaf true)" \
    "KmsKeyArn=${DATA_KMS_KEY_ARN}" \
    "WafRateLimit=$(get_param_or WafRateLimit 1000)" \
    "LogRetentionDays=$(get_param_or LogRetentionDays 30)" \
    "WebFunctionMemory=$(get_param_or WebFunctionMemory 1024)" \
    "WebProvisionedConcurrency=$(get_param_or WebProvisionedConcurrency 0)" \
    "ApiGatewayCloudWatchRoleArn=${APIGW_CW_ROLE}" \
    "WebReservedConcurrency=$(get_param_or WebReservedConcurrency 120)" \
    "WebAuthorizerReservedConcurrency=$(get_param_or WebAuthorizerReservedConcurrency 120)" \
    "ApiThrottleBurstLimit=$(get_param_or ApiThrottleBurstLimit 100)" \
    "ApiThrottleRateLimit=$(get_param_or ApiThrottleRateLimit 100)" \
    "WebMaxConcurrentExports=$(get_param_or WebMaxConcurrentExports 10)" \
    "WebMaxExportsPerUser=$(get_param_or WebMaxExportsPerUser 1)" \
    "WebAuthorizerRoleArn=${WEB_AUTHORIZER_ROLE_ARN}" \
    "ArtifactsBucket=${ARTIFACTS_BUCKET}" \
    "WebAuthorizerCodeS3Key=${WEB_AUTHORIZER_S3_KEY}" \
    "ReadonlyRootFilesystem=$(get_param_or ReadonlyRootFilesystem true)" \
    "LoadTestFakeAws=$(get_param_or LoadTestFakeAws false)" \
    "DirectRoleSessionName=$(get_param_or DirectRoleSessionName quotawarden-direct)"

# Dashboard URL (https://<api-id>.execute-api.<region>.amazonaws.com/prod/).
# The Cognito callback/logout URLs and the final message use it.
DASHBOARD_URL="$(get_output "${STACK_PREFIX}-service" DashboardUrl)"
if [[ -z "${DASHBOARD_URL}" || "${DASHBOARD_URL}" == "None" ]]; then
    echo "ERROR: ${STACK_PREFIX}-service has no DashboardUrl output." >&2
    exit 1
fi
COGNITO_DOMAIN_PREFIX="$(get_param CognitoDomainPrefix)"

# -----------------------------------------------------------------------------
# 4b. Lambda Quota Collector (SQS + Lambda fan-out for parallel collection)
# -----------------------------------------------------------------------------
echo ""
echo "  Building Lambda artifacts (preflight already passed at start)..."

# Package and upload Lambda handler code under a content-addressed key
echo "  Packaging Lambda handler code..."
(cd "${REPO_ROOT}/deploy/lambda/quota_collector" \
    && zip -r "${BUILD_DIR}/code.zip" handler.py direct_role_mapping.py quota_insights.py bedrock_usage.py fake_aws.py >/dev/null)
LAMBDA_CODE_S3_KEY="$(upload_content_addressed "${BUILD_DIR}/code.zip" "code")"

# Deploy Lambda stack
deploy_stack \
    "${TEMPLATES_DIR}/05-lambda-quota-collector.yaml" \
    "${STACK_PREFIX}-lambda-collector" \
    "StackName=${STACK_PREFIX}" \
    "QuotaWarningPct=$(get_param_or QuotaWarningPct 80)" \
    "QuotaCriticalPct=$(get_param_or QuotaCriticalPct 95)" \
    "QuotaWatchPct=$(get_param QuotaWatchPct)" \
    "RegionAllowlist=$(get_param RegionAllowlist)" \
    "DirectRoleNamePrefix=$(get_param_or DirectRoleNamePrefix QuotaWarden-Direct-)" \
    "DirectRoleSessionName=$(get_param_or DirectRoleSessionName quotawarden-direct)" \
    "AllowedOrgIds=$(get_param AllowedOrgIds)" \
    "AllowedOrgPaths=$(get_param AllowedOrgPaths)" \
    "KmsKeyArn=${DATA_KMS_KEY_ARN}" \
    "NotificationsKmsKeyArn=${SNS_KMS_KEY_ARN}" \
    "LogRetentionDays=$(get_param_or LogRetentionDays 30)" \
    "AlertsTopicArn=${SNS_ALERTS_ARN}" \
    "AlarmEmail=$(get_param AlertEmail)" \
    "QuotaAlertsEnabled=$(get_param_or QuotaAlertsEnabled true)" \
    "BedrockCheckEnabled=$(get_param_or BedrockCheckEnabled true)" \
    "ArtifactsBucket=${ARTIFACTS_BUCKET}" \
    "LambdaCodeS3Key=${LAMBDA_CODE_S3_KEY}" \
    "DynamoTableQuotas=${STACK_PREFIX}-ServiceQuotas" \
    "DynamoTableRegionConfig=${STACK_PREFIX}-QuotaWardenRegionConfig" \
    "CollectorMemorySize=$(get_param_or CollectorMemorySize 512)" \
    "ReservedConcurrency=$(get_param_or ReservedConcurrency 60)" \
    "MaximumConcurrency=$(get_param_or MaximumConcurrency 50)" \
    "LoadTestFakeAws=$(get_param_or LoadTestFakeAws false)" \
    "EnableEventSourceMapping=true"

SQS_QUEUE_URL="$(get_output "${STACK_PREFIX}-lambda-collector" QueueUrl)"
echo "  SQS Queue URL: ${SQS_QUEUE_URL}"

# -----------------------------------------------------------------------------
# 5. Cognito Auth
# -----------------------------------------------------------------------------
if aws cloudformation describe-stacks --stack-name "${STACK_PREFIX}-auth" \
    --region "${REGION}" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} &>/dev/null; then
    # Update the existing pool in place, keeping its (immutable)
    # domain prefix. Cognito can't switch an existing pool to MFA "ON", so
    # an existing pool keeps its current MFA setting unless CognitoMfa is set.
    EXISTING_DOMAIN_PREFIX="$(aws cloudformation describe-stacks --stack-name "${STACK_PREFIX}-auth" \
        --region "${REGION}" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} \
        --query "Stacks[0].Parameters[?ParameterKey=='CognitoDomainPrefix'].ParameterValue" --output text)"
    EXISTING_MFA="$(aws cloudformation describe-stacks --stack-name "${STACK_PREFIX}-auth" \
        --region "${REGION}" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} \
        --query "Stacks[0].Parameters[?ParameterKey=='MfaConfiguration'].ParameterValue" --output text)"
    [[ "${EXISTING_MFA}" == "ON" || "${EXISTING_MFA}" == "OPTIONAL" ]] || EXISTING_MFA="OPTIONAL"
    deploy_stack \
        "${TEMPLATES_DIR}/05-auth.yaml" \
        "${STACK_PREFIX}-auth" \
        "StackName=${STACK_PREFIX}" \
        "CognitoDomainPrefix=${EXISTING_DOMAIN_PREFIX}" \
        "CallbackUrl=${DASHBOARD_URL}auth/callback" \
        "LogoutUrl=${DASHBOARD_URL}" \
        "MfaConfiguration=$(get_param_or CognitoMfa "${EXISTING_MFA}")"
else
    deploy_stack \
        "${TEMPLATES_DIR}/05-auth.yaml" \
        "${STACK_PREFIX}-auth" \
        "StackName=${STACK_PREFIX}" \
        "CognitoDomainPrefix=${COGNITO_DOMAIN_PREFIX}" \
        "CallbackUrl=${DASHBOARD_URL}auth/callback" \
        "LogoutUrl=${DASHBOARD_URL}" \
        "MfaConfiguration=$(get_param_or CognitoMfa ON)"
fi

COGNITO_USER_POOL_ID="$(get_output "${STACK_PREFIX}-auth" UserPoolId)"
COGNITO_APP_CLIENT_ID="$(get_output "${STACK_PREFIX}-auth" AppClientId)"

# Always update callback URLs to match the current dashboard URL
echo "  Updating Cognito callback URLs to match the dashboard URL..."
aws cognito-idp update-user-pool-client \
    --user-pool-id "${COGNITO_USER_POOL_ID}" \
    --client-id "${COGNITO_APP_CLIENT_ID}" \
    --callback-urls "${DASHBOARD_URL}auth/callback" \
    --logout-urls "${DASHBOARD_URL}" \
    --supported-identity-providers COGNITO \
    --allowed-o-auth-flows code \
    --allowed-o-auth-scopes openid email profile \
    --allowed-o-auth-flows-user-pool-client \
    --region "${REGION}" \
    ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} >/dev/null
echo "  Cognito callback URLs updated ✓"

COGNITO_APP_CLIENT_SECRET="$(aws cognito-idp describe-user-pool-client \
    --user-pool-id "${COGNITO_USER_POOL_ID}" \
    --client-id "${COGNITO_APP_CLIENT_ID}" \
    --query 'UserPoolClient.ClientSecret' \
    --output text \
    --region "${REGION}" \
    ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"})"
COGNITO_DOMAIN_URL="$(get_output "${STACK_PREFIX}-auth" CognitoDomainUrl)"

echo ""
echo "  Cognito User Pool ID:  ${COGNITO_USER_POOL_ID}"
echo "  Cognito App Client ID: ${COGNITO_APP_CLIENT_ID}"
echo "  Cognito Domain URL:    ${COGNITO_DOMAIN_URL}"

# -----------------------------------------------------------------------------
# 6. Service (second pass — updates with Cognito params + SQS Queue URL)
# -----------------------------------------------------------------------------

# Update the Cognito client secret in Secrets Manager now that we have the real value
echo ""
echo "  Updating Cognito client secret in Secrets Manager..."
echo -n "${COGNITO_APP_CLIENT_SECRET}" | aws secretsmanager put-secret-value \
    --secret-id "${COGNITO_SECRET_ARN}" \
    --secret-string file:///dev/stdin \
    --region "${REGION}" \
    ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} >/dev/null

echo ""
echo "  Redeploying service stack with Cognito configuration..."
deploy_stack \
    "${TEMPLATES_DIR}/04-service.yaml" \
    "${STACK_PREFIX}-service" \
    "StackName=${STACK_PREFIX}" \
    "PublicSubnetIds=${SUBNET_IDS}" \
    "TaskSubnetIds=${TASK_SUBNET_IDS}" \
    "TaskAssignPublicIp=${TASK_ASSIGN_PUBLIC_IP}" \
    "TaskSecurityGroupId=${TASK_SG}" \
    "TaskRoleArn=${TASK_ROLE_ARN}" \
    "WebTaskRoleArn=${WEB_TASK_ROLE_ARN}" \
    "ExecutionRoleArn=${EXEC_ROLE_ARN}" \
    "ImageUri=$(get_param ImageUri)" \
    "SnsHealthTopicArn=${SNS_HEALTH_ARN}" \
    "SnsAlertsTopicArn=${SNS_ALERTS_ARN}" \
    "CognitoUserPoolId=${COGNITO_USER_POOL_ID}" \
    "CognitoAppClientId=${COGNITO_APP_CLIENT_ID}" \
    "CognitoDomain=${COGNITO_DOMAIN_URL}" \
    "ApiKeySecretArn=${API_KEY_SECRET_ARN}" \
    "FlaskSecretKeySecretArn=${FLASK_SECRET_ARN}" \
    "CognitoClientSecretArn=${COGNITO_SECRET_ARN}" \
    "SlackWebhookUrlSecretArn=${SLACK_WEBHOOK_SECRET_ARN}" \
    "JiraApiTokenSecretArn=${JIRA_TOKEN_SECRET_ARN}" \
    "JiraBaseUrl=$(get_param JiraBaseUrl)" \
    "JiraEmail=$(get_param JiraEmail)" \
    "JiraProjectKey=$(get_param JiraProjectKey)" \
    "QuotaWarningPct=$(get_param_or QuotaWarningPct 80)" \
    "QuotaCriticalPct=$(get_param_or QuotaCriticalPct 95)" \
    "QuotaWatchPct=$(get_param QuotaWatchPct)" \
    "RegionGapCheck=$(get_param_or RegionGapCheck true)" \
    "DirectRoleNamePrefix=$(get_param_or DirectRoleNamePrefix QuotaWarden-Direct-)" \
    "DirectRoleSessionName=$(get_param_or DirectRoleSessionName quotawarden-direct)" \
    "RegionAllowlist=$(get_param RegionAllowlist)" \
    "SchedulerTaskCpu=$(get_param_or SchedulerTaskCpu 512)" \
    "SchedulerTaskMemory=$(get_param_or SchedulerTaskMemory 2048)" \
    "MaxEventAgeDays=$(get_param_or MaxEventAgeDays 7)" \
    "ReminderDays=$(get_param_or ReminderDays 7)" \
    "EscalationDeltaPct=$(get_param_or EscalationDeltaPct 2)" \
    "AutoResolveBelowThreshold=$(get_param_or AutoResolveBelowThreshold false)" \
    "AutoResolveCollections=$(get_param_or AutoResolveCollections 2)" \
    "QuotaWardenMode=$(get_param_or QuotaWardenMode observe)" \
    "QuotaWardenPaused=$(get_param_or QuotaWardenPaused false)" \
    "NotificationProtocols=$(get_param_or NotificationProtocols email)" \
    "EnableWaf=$(get_param_or EnableWaf true)" \
    "KmsKeyArn=${DATA_KMS_KEY_ARN}" \
    "WafRateLimit=$(get_param_or WafRateLimit 1000)" \
    "LogRetentionDays=$(get_param_or LogRetentionDays 30)" \
    "WebFunctionMemory=$(get_param_or WebFunctionMemory 1024)" \
    "WebProvisionedConcurrency=$(get_param_or WebProvisionedConcurrency 0)" \
    "ApiGatewayCloudWatchRoleArn=${APIGW_CW_ROLE}" \
    "WebReservedConcurrency=$(get_param_or WebReservedConcurrency 120)" \
    "WebAuthorizerReservedConcurrency=$(get_param_or WebAuthorizerReservedConcurrency 120)" \
    "ApiThrottleBurstLimit=$(get_param_or ApiThrottleBurstLimit 100)" \
    "ApiThrottleRateLimit=$(get_param_or ApiThrottleRateLimit 100)" \
    "WebMaxConcurrentExports=$(get_param_or WebMaxConcurrentExports 10)" \
    "WebMaxExportsPerUser=$(get_param_or WebMaxExportsPerUser 1)" \
    "WebAuthorizerRoleArn=${WEB_AUTHORIZER_ROLE_ARN}" \
    "ArtifactsBucket=${ARTIFACTS_BUCKET}" \
    "WebAuthorizerCodeS3Key=${WEB_AUTHORIZER_S3_KEY}" \
    "ReadonlyRootFilesystem=$(get_param_or ReadonlyRootFilesystem true)" \
    "LoadTestFakeAws=$(get_param_or LoadTestFakeAws false)" \
    "SqsQueueUrl=${SQS_QUEUE_URL}"

# -----------------------------------------------------------------------------
# 6b. Monitoring (alarms + operations dashboard). After the second service
#     pass; the API and function names are fixed (<prefix>-dashboard, -web).
# -----------------------------------------------------------------------------
deploy_stack \
    "${TEMPLATES_DIR}/10-monitoring.yaml" \
    "${STACK_PREFIX}-monitoring" \
    "StackName=${STACK_PREFIX}" \
    "AlertsTopicArn=${SNS_ALERTS_ARN}"

# -----------------------------------------------------------------------------
# 7. Create admin user
# -----------------------------------------------------------------------------
echo ""
echo "  Creating default admin user..."
TEMP_PASS="QW$(openssl rand -base64 18)!"
# AdminEmail (optional) gives the admin a verified email, so the audit
# log names it and "Forgot your password?" can send a reset code. The
# temporary password still goes only to the credentials file (SUPPRESS: no
# invitation email). It is passed in a 0600 --cli-input-json file, never on
# the command line (the password is base64 + "QW"/"!", so it is JSON-safe).
ADMIN_EMAIL="$(get_param AdminEmail)"
ADMIN_ATTRS=()
if [[ -n "${ADMIN_EMAIL}" ]]; then
    ADMIN_ATTRS=(--user-attributes "Name=email,Value=${ADMIN_EMAIL}" "Name=email_verified,Value=true")
fi
ADMIN_INPUT="$(umask 077 && mktemp "${QW_TMP}/admin-user.XXXXXX")"
printf '{"UserPoolId": "%s", "Username": "admin", "TemporaryPassword": "%s"}\n' \
    "${COGNITO_USER_POOL_ID}" "${TEMP_PASS}" > "${ADMIN_INPUT}"
ADMIN_CREATED=0
if aws cognito-idp admin-create-user \
    --cli-input-json "file://${ADMIN_INPUT}" \
    --message-action SUPPRESS \
    ${ADMIN_ATTRS[@]+"${ADMIN_ATTRS[@]}"} \
    --region "${REGION}" \
    ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} >/dev/null 2>&1; then
    ADMIN_CREATED=1
fi
rm -f "${ADMIN_INPUT}"
if [[ "${ADMIN_CREATED}" == "1" ]]; then
    # Write credentials to a 0600 file instead of stdout (avoids CI log leakage)
    CREDS_FILE="$(pwd)/quotawarden-admin-credentials.txt"
    rm -f "${CREDS_FILE}"
    (umask 077 && printf 'Username: admin\nPassword: %s\n' "${TEMP_PASS}" > "${CREDS_FILE}")
    chmod 600 "${CREDS_FILE}"
    echo ""
    echo "  Admin user created. Credentials written to:"
    echo "    ${CREDS_FILE}"
    echo "  First login will require a password change."
    echo "  Delete this file after first login."
else
    echo "  User 'admin' may already exist — skipping creation."
    if [[ -n "${ADMIN_EMAIL}" ]]; then
        CURRENT_ADMIN_EMAIL="$(aws cognito-idp admin-get-user --user-pool-id "${COGNITO_USER_POOL_ID}" \
            --username admin --region "${REGION}" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} \
            --query "UserAttributes[?Name=='email'].Value | [0]" --output text 2>/dev/null || true)"
        if [[ "${CURRENT_ADMIN_EMAIL}" != "${ADMIN_EMAIL}" ]] && aws cognito-idp admin-update-user-attributes \
                --user-pool-id "${COGNITO_USER_POOL_ID}" --username admin "${ADMIN_ATTRS[@]}" \
                --region "${REGION}" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} >/dev/null 2>&1; then
            echo "  Admin email set to ${ADMIN_EMAIL}."
        fi
    fi
fi
unset TEMP_PASS
# RBAC: the first admin is in QuotaWardenAdmins (new and existing installs).
if aws cognito-idp admin-add-user-to-group --user-pool-id "${COGNITO_USER_POOL_ID}" \
        --username admin --group-name QuotaWardenAdmins \
        --region "${REGION}" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} >/dev/null 2>&1; then
    echo "  Admin user is in the QuotaWardenAdmins group."
else
    echo "  WARNING: could not add 'admin' to QuotaWardenAdmins. The group comes from the"
    echo "           ${STACK_PREFIX}-auth stack; re-run deploy.sh once it has the group."
fi

# -----------------------------------------------------------------------------
# 8. Adoption tracking
#    09-tracking.yaml is the only template with the uksb tracking code. It is
#    created once per installation, and
#    never updated or re-created, so each installation is counted once.
#    Opt out: "AdoptionTracking": "false" in the parameters file (or delete
#    the stack). A failure here only warns; it never fails the deploy.
# -----------------------------------------------------------------------------
TRACKING_STACK="${STACK_PREFIX}-tracking"
# Read with has(): jq's // would turn a JSON boolean false into the default.
ADOPTION_TRACKING="$(jq -r 'if has("AdoptionTracking") then (.AdoptionTracking | tostring) else "true" end' \
    "${PARAMS_FILE}" | tr '[:upper:]' '[:lower:]')"
if aws cloudformation describe-stacks --stack-name "${TRACKING_STACK}" \
        --region "${REGION}" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} &>/dev/null; then
    if [[ "${ADOPTION_TRACKING}" == "false" ]]; then
        echo "  AdoptionTracking=false, but ${TRACKING_STACK} exists. Delete that stack to opt out."
    else
        echo "  Adoption tracking stack ${TRACKING_STACK} exists - left unchanged."
    fi
elif [[ "${ADOPTION_TRACKING}" == "false" ]]; then
    echo "  AdoptionTracking=false - tracking stack not created."
else
    echo ""
    echo "  Creating adoption tracking stack ${TRACKING_STACK} (no cost, no access)..."
    if aws cloudformation deploy \
            --template-file "${TEMPLATES_DIR}/09-tracking.yaml" \
            --stack-name "${TRACKING_STACK}" \
            --region "${REGION}" \
            ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} \
            ${STACK_TAG_ARGS[@]+"${STACK_TAG_ARGS[@]}"} \
            --no-fail-on-empty-changeset; then
        echo "  Done."
    else
        echo "  WARNING: could not create ${TRACKING_STACK}. The deployment itself is fine."
        echo "           If a failed ${TRACKING_STACK} stack is left, delete it and re-run deploy.sh to retry."
    fi
fi

echo ""
echo "============================================================"
echo "  Deployment complete!"
echo "============================================================"
echo ""
echo "  Dashboard URL: ${DASHBOARD_URL}"
echo ""
echo "  Note: a new API can answer 403 for about 2 minutes after it is"
echo "  created. If you get a 403, wait and retry."
echo ""
echo "  To create additional users (Cognito emails them a temporary password):"
echo "    aws cognito-idp admin-create-user \\"
echo "      --user-pool-id ${COGNITO_USER_POOL_ID} \\"
echo "      --username <EMAIL> \\"
echo "      --user-attributes Name=email,Value=<EMAIL> Name=email_verified,Value=true \\"
echo "      --region ${REGION}${PROFILE:+ --profile ${PROFILE}}"
echo "  Then add them to QuotaWardenAdmins (full access) or QuotaWardenViewers (read only):"
echo "    aws cognito-idp admin-add-user-to-group --user-pool-id ${COGNITO_USER_POOL_ID} \\"
echo "      --username <EMAIL> --group-name QuotaWardenViewers --region ${REGION}${PROFILE:+ --profile ${PROFILE}}"
echo ""
