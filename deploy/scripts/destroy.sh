#!/usr/bin/env bash
#
# Destroy all QuotaWarden CloudFormation stacks in reverse order.
#
# By default the resources with DeletionPolicy: Retain (DynamoDB tables, the
# artifacts and access-log buckets, the collector queues and log group, KMS
# keys) are kept. --purge also deletes them, after a second typed
# confirmation. Only the resources the stacks themselves list are purged;
# when a stack is already gone, only exact <prefix>-<Name> names are used.
#
# Usage:
#   ./deploy/scripts/destroy.sh [--purge] [PARAMETERS_FILE] [AWS_PROFILE]
#   (--purge may appear anywhere)
#
set -euo pipefail

PURGE=0
POSITIONAL=()
for arg in "$@"; do
    case "${arg}" in
        --purge) PURGE=1 ;;
        *) POSITIONAL+=("${arg}") ;;
    esac
done
PARAMS_FILE="${POSITIONAL[0]:-deploy/cloudformation/parameters.json}"
PROFILE="${POSITIONAL[1]:-${AWS_PROFILE:-default}}"
REGION="${AWS_REGION:-us-east-1}"

if [[ ! -f "${PARAMS_FILE}" ]]; then
    echo "ERROR: parameters file not found: ${PARAMS_FILE}" >&2
    exit 1
fi

STACK_PREFIX="$(jq -r '.StackName // "quotawarden"' "${PARAMS_FILE}")"
REPO_NAME="$(jq -r '.RepositoryName // "quotawarden"' "${PARAMS_FILE}")"

echo "============================================================"
echo "  QuotaWarden — Destroy"
echo "============================================================"
echo "  Region:        ${REGION}"
echo "  Profile:       ${PROFILE}"
echo "  Stack prefix:  ${STACK_PREFIX}"
echo "  ECR repo:      ${REPO_NAME}"
echo ""
echo "This will PERMANENTLY DELETE:"
echo "  - All ${STACK_PREFIX}-* CloudFormation stacks"
echo "  - All images in ECR repository ${REPO_NAME}"
echo "  - VPC, API Gateway, Lambda web function, ECS scheduler and cluster"
echo "  - Cognito User Pool and all users"
echo ""
if [[ "${PURGE}" == "1" ]]; then
    echo "--purge: you will be asked separately before the retained data"
    echo "(DynamoDB tables, buckets, queues, log groups, KMS keys) is deleted."
else
    echo "DynamoDB tables, the artifacts bucket and the collector queues are"
    echo "retained (DeletionPolicy: Retain) and will NOT be deleted."
fi
echo ""
read -r -p "Type 'destroy' to proceed: " CONFIRM
if [[ "${CONFIRM}" != "destroy" ]]; then
    echo "Aborted."
    exit 1
fi

# Stacks in deletion order (the tracking stack is created last by deploy.sh).
STACKS=(tracking monitoring service auth lambda-collector artifacts notifications
    secrets iam ecr networking database)

stack_exists() {
    aws cloudformation describe-stacks --stack-name "$1" \
        --region "${REGION}" --profile "${PROFILE}" \
        --query 'Stacks[0].StackStatus' --output text &>/dev/null
}

# Physical IDs of one resource type in one stack, one per line.
stack_resources() {
    aws cloudformation describe-stack-resources --stack-name "$1" \
        --region "${REGION}" --profile "${PROFILE}" \
        --query "StackResources[?ResourceType=='$2'].PhysicalResourceId" \
        --output text 2>/dev/null | tr '\t' '\n' | grep -v -e '^None$' -e '^$' || true
}

# ---------------------------------------------------------------------------
# --purge: collect the retained resources BEFORE any stack is deleted, from
# the stacks' own resource lists. Exact names are only a fallback for a stack
# that is already gone, so another installation's resources (for example
# qg-pub-* next to qg-*) are never matched.
# ---------------------------------------------------------------------------
PURGE_TABLES=()
PURGE_BUCKETS=()
PURGE_QUEUES=()
PURGE_LOG_GROUPS=()
PURGE_KEYS=()
if [[ "${PURGE}" == "1" ]]; then
    echo ""
    echo "---- Collecting retained resources for --purge ----"
    if stack_exists "${STACK_PREFIX}-database"; then
        while IFS= read -r r; do PURGE_TABLES+=("${r}"); done \
            < <(stack_resources "${STACK_PREFIX}-database" "AWS::DynamoDB::Table")
    else
        # No hyphen after the prefix: prefix qg never matches qg-pub-*.
        while IFS= read -r r; do PURGE_TABLES+=("${r}"); done < <(
            aws dynamodb list-tables --region "${REGION}" --profile "${PROFILE}" \
                --query 'TableNames' --output text 2>/dev/null | tr '\t' '\n' \
                | grep -E "^${STACK_PREFIX}-[A-Z][A-Za-z0-9]*\$" || true)
    fi
    if stack_exists "${STACK_PREFIX}-artifacts"; then
        while IFS= read -r r; do PURGE_BUCKETS+=("${r}"); done \
            < <(stack_resources "${STACK_PREFIX}-artifacts" "AWS::S3::Bucket")
    else
        ACCOUNT_ID="$(aws sts get-caller-identity --region "${REGION}" --profile "${PROFILE}" \
            --query Account --output text 2>/dev/null || true)"
        if [[ -n "${ACCOUNT_ID}" ]]; then
            for b in "${STACK_PREFIX}-artifacts-${ACCOUNT_ID}" "${STACK_PREFIX}-access-logs-${ACCOUNT_ID}"; do
                if aws s3api head-bucket --bucket "${b}" --region "${REGION}" --profile "${PROFILE}" &>/dev/null; then
                    PURGE_BUCKETS+=("${b}")
                fi
            done
        fi
    fi
    if stack_exists "${STACK_PREFIX}-lambda-collector"; then
        while IFS= read -r r; do PURGE_QUEUES+=("${r}"); done \
            < <(stack_resources "${STACK_PREFIX}-lambda-collector" "AWS::SQS::Queue")
        while IFS= read -r r; do PURGE_LOG_GROUPS+=("${r}"); done \
            < <(stack_resources "${STACK_PREFIX}-lambda-collector" "AWS::Logs::LogGroup")
    else
        for q in "${STACK_PREFIX}-QuotaCollection" "${STACK_PREFIX}-QuotaCollectionDLQ"; do
            url="$(aws sqs get-queue-url --queue-name "${q}" --region "${REGION}" --profile "${PROFILE}" \
                --query QueueUrl --output text 2>/dev/null || true)"
            if [[ -n "${url}" && "${url}" != "None" ]]; then
                PURGE_QUEUES+=("${url}")
            fi
        done
    fi
    for stack in "${STACKS[@]}"; do
        if stack_exists "${STACK_PREFIX}-${stack}"; then
            while IFS= read -r r; do PURGE_KEYS+=("${r}"); done \
                < <(stack_resources "${STACK_PREFIX}-${stack}" "AWS::KMS::Key")
        fi
    done

    echo ""
    echo "--purge will ALSO PERMANENTLY DELETE, after the stacks are gone:"
    for r in ${PURGE_TABLES[@]+"${PURGE_TABLES[@]}"}; do
        echo "  - DynamoDB table ${r} (deletion protection is turned off first)"
    done
    for r in ${PURGE_BUCKETS[@]+"${PURGE_BUCKETS[@]}"}; do
        echo "  - S3 bucket ${r} (every object version)"
    done
    for r in ${PURGE_QUEUES[@]+"${PURGE_QUEUES[@]}"}; do echo "  - SQS queue ${r}"; done
    for r in ${PURGE_LOG_GROUPS[@]+"${PURGE_LOG_GROUPS[@]}"}; do echo "  - Log group ${r}"; done
    for r in ${PURGE_KEYS[@]+"${PURGE_KEYS[@]}"}; do
        echo "  - KMS key ${r} (scheduled for deletion in 30 days)"
    done
    echo ""
    PURGE_CONFIRM=""
    read -r -p "Type 'purge ${STACK_PREFIX}' to delete them as well: " PURGE_CONFIRM || PURGE_CONFIRM=""
    if [[ "${PURGE_CONFIRM}" != "purge ${STACK_PREFIX}" ]]; then
        echo "  Purge skipped: the retained resources are kept. The stacks are still deleted."
        PURGE=0
    fi
fi

delete_stack() {
    local stack_name="$1"
    echo ""
    echo "---- Deleting ${stack_name} ----"
    if aws cloudformation describe-stacks --stack-name "${stack_name}" \
            --region "${REGION}" --profile "${PROFILE}" \
            --query 'Stacks[0].StackStatus' --output text &>/dev/null; then
        aws cloudformation delete-stack \
            --stack-name "${stack_name}" \
            --region "${REGION}" \
            --profile "${PROFILE}"
        aws cloudformation wait stack-delete-complete \
            --stack-name "${stack_name}" \
            --region "${REGION}" \
            --profile "${PROFILE}" 2>/dev/null || true
        local status
        status="$(aws cloudformation describe-stacks --stack-name "${stack_name}" \
            --region "${REGION}" --profile "${PROFILE}" \
            --query 'Stacks[0].StackStatus' --output text 2>/dev/null || echo "DELETED")"
        if [[ "${status}" == "DELETED" ]]; then
            echo "  Deleted."
        else
            echo "  WARNING: ${stack_name} is ${status}."
            return 1
        fi
    else
        echo "  Stack does not exist, skipping."
    fi
}

# Delete one DynamoDB table. A table that is already gone counts as deleted.
# On any other error, wait and retry once, then print the AWS error message.
delete_table() {
    local table="$1" err attempt
    for attempt in 1 2; do
        if err="$(aws dynamodb delete-table --table-name "${table}" \
                --region "${REGION}" --profile "${PROFILE}" 2>&1 >/dev/null)"; then
            echo "  Deleted table: ${table}"
            return 0
        fi
        if [[ "${err}" == *ResourceNotFoundException* ]]; then
            echo "  Deleted table: ${table} (already gone)"
            return 0
        fi
        if [[ "${attempt}" == "1" ]]; then
            echo "  Could not delete table ${table}, retrying in 5s: ${err}"
            sleep 5
        fi
    done
    echo "  WARNING: could not delete table ${table}: ${err}"
    return 1
}

# 1. Delete images from ECR repo so the ECR stack can be deleted.
echo ""
echo "---- Emptying ECR repository ${REPO_NAME} ----"
if aws ecr describe-repositories --repository-names "${REPO_NAME}" \
        --region "${REGION}" --profile "${PROFILE}" &>/dev/null; then
    IMAGE_IDS="$(aws ecr list-images --repository-name "${REPO_NAME}" \
        --region "${REGION}" --profile "${PROFILE}" \
        --query 'imageIds[]' --output json 2>/dev/null || echo '[]')"
    if [[ "${IMAGE_IDS}" != "[]" && -n "${IMAGE_IDS}" ]]; then
        aws ecr batch-delete-image \
            --repository-name "${REPO_NAME}" \
            --image-ids "${IMAGE_IDS}" \
            --region "${REGION}" \
            --profile "${PROFILE}" >/dev/null
        echo "  Images deleted."
    else
        echo "  No images to delete."
    fi
else
    echo "  Repository does not exist, skipping."
fi

# 2. Delete stacks in reverse order.
delete_stack "${STACK_PREFIX}-tracking" || true
delete_stack "${STACK_PREFIX}-monitoring" || true
delete_stack "${STACK_PREFIX}-service" || true
delete_stack "${STACK_PREFIX}-auth" || true
delete_stack "${STACK_PREFIX}-lambda-collector" || true
delete_stack "${STACK_PREFIX}-artifacts" || true
delete_stack "${STACK_PREFIX}-notifications" || true
delete_stack "${STACK_PREFIX}-secrets" || true
delete_stack "${STACK_PREFIX}-iam" || true
delete_stack "${STACK_PREFIX}-ecr" || true

# 3. Clean up leftover network interfaces (Lambda VPC ENIs) and security
#    groups before deleting networking.
cleanup_vpc() {
echo ""
echo "---- Cleaning up VPC resources (Lambda ENI leftovers) ----"
# shellcheck disable=SC2016  # backticks are JMESPath literals, not shell expansion
VPC_ID="$(aws cloudformation describe-stacks --stack-name "${STACK_PREFIX}-networking" \
    --region "${REGION}" --profile "${PROFILE}" \
    --query 'Stacks[0].Outputs[?OutputKey==`VpcId`].OutputValue' \
    --output text 2>/dev/null || echo "")"

if [[ -n "${VPC_ID}" && "${VPC_ID}" != "None" ]]; then
    echo "  VPC: ${VPC_ID}"
    # Lambda releases the web function's VPC (hyperplane) ENIs up to about
    # 20 minutes after the function is deleted, and the task security group
    # can only be deleted after that. Retry for up to ~10 minutes here; the
    # networking delete below retries once more.
    for attempt in $(seq 1 20); do
        ENIS="$(aws ec2 describe-network-interfaces \
            --filters "Name=vpc-id,Values=${VPC_ID}" \
            --query 'NetworkInterfaces[*].NetworkInterfaceId' \
            --output text --region "${REGION}" --profile "${PROFILE}" 2>/dev/null || echo "")"
        for eni in ${ENIS}; do
            aws ec2 delete-network-interface --network-interface-id "${eni}" \
                --region "${REGION}" --profile "${PROFILE}" 2>/dev/null \
                && echo "  Deleted ENI: ${eni}"
        done
        # shellcheck disable=SC2016  # backticks are JMESPath literals, not shell expansion
        SGS="$(aws ec2 describe-security-groups \
            --filters "Name=vpc-id,Values=${VPC_ID}" \
            --query 'SecurityGroups[?GroupName!=\`default\`].GroupId' \
            --output text --region "${REGION}" --profile "${PROFILE}" 2>/dev/null || echo "")"
        # Drop ingress rules first (the VPC endpoint SG and any rule added by
        # hand) so the groups can be deleted in any order.
        for sg in ${SGS}; do
            # shellcheck disable=SC2016  # backticks are JMESPath literals, not shell expansion
            RULES="$(aws ec2 describe-security-group-rules \
                --filters "Name=group-id,Values=${sg}" \
                --query 'SecurityGroupRules[?IsEgress==`false`].SecurityGroupRuleId' \
                --output text --region "${REGION}" --profile "${PROFILE}" 2>/dev/null || echo "")"
            if [[ -n "${RULES}" && "${RULES}" != "None" ]]; then
                # shellcheck disable=SC2086
                aws ec2 revoke-security-group-ingress --group-id "${sg}" \
                    --security-group-rule-ids ${RULES} \
                    --region "${REGION}" --profile "${PROFILE}" >/dev/null 2>&1 || true
            fi
        done
        for sg in ${SGS}; do
            aws ec2 delete-security-group --group-id "${sg}" \
                --region "${REGION}" --profile "${PROFILE}" >/dev/null 2>&1 \
                && echo "  Deleted SG: ${sg}"
        done
        # shellcheck disable=SC2016  # backticks are JMESPath literals, not shell expansion
        LAMBDA_ENIS="$(aws ec2 describe-network-interfaces \
            --filters "Name=vpc-id,Values=${VPC_ID}" "Name=description,Values=AWS Lambda VPC ENI*" \
            --query 'length(NetworkInterfaces)' \
            --output text --region "${REGION}" --profile "${PROFILE}" 2>/dev/null || echo 0)"
        # shellcheck disable=SC2016  # backticks are JMESPath literals, not shell expansion
        REMAINING="$(aws ec2 describe-security-groups \
            --filters "Name=vpc-id,Values=${VPC_ID}" \
            --query 'length(SecurityGroups[?GroupName!=\`default\`])' \
            --output text --region "${REGION}" --profile "${PROFILE}" 2>/dev/null || echo 0)"
        [[ "${LAMBDA_ENIS}" == "0" && "${REMAINING}" == "0" ]] && break
        echo "  Lambda ENIs still releasing (attempt ${attempt}/20), waiting 30s..."
        sleep 30
    done
    echo "  VPC cleanup done."
else
    echo "  No VPC found, skipping."
fi

}

NETWORKING_FAILED=0
cleanup_vpc
# Lambda can hold its VPC ENIs longer than the first wait.
# If networking fails to delete, clean up again and retry once.
if ! delete_stack "${STACK_PREFIX}-networking"; then
    echo "  Retrying VPC cleanup and the networking stack..."
    cleanup_vpc
    if ! delete_stack "${STACK_PREFIX}-networking"; then
        NETWORKING_FAILED=1
        echo "  Networking still not deleted. Lambda can hold the web function's"
        echo "  VPC ENIs (\"AWS Lambda VPC ENI\") for up to about 20 minutes after the"
        echo "  function is gone. Re-run destroy.sh later, then the"
        echo "  ${STACK_PREFIX}-networking stack is deleted."
    fi
fi
delete_stack "${STACK_PREFIX}-database" || true

# ---------------------------------------------------------------------------
# 4. --purge (confirmed above): delete the retained resources.
# ---------------------------------------------------------------------------
PURGE_FAILED=0
if [[ "${PURGE}" == "1" ]]; then
    echo ""
    echo "---- Purging retained resources ----"
    PURGE_TMP="$(umask 077 && mktemp -d "${TMPDIR:-/tmp}/qw-purge.XXXXXX")"
    trap 'rm -rf "${PURGE_TMP}"' EXIT
    for t in ${PURGE_TABLES[@]+"${PURGE_TABLES[@]}"}; do
        protected="$(aws dynamodb describe-table --table-name "${t}" \
            --region "${REGION}" --profile "${PROFILE}" \
            --query 'Table.DeletionProtectionEnabled' --output text 2>/dev/null || echo "")"
        if [[ "${protected}" == "True" ]]; then
            aws dynamodb update-table --table-name "${t}" --no-deletion-protection-enabled \
                --region "${REGION}" --profile "${PROFILE}" >/dev/null 2>&1 \
                && aws dynamodb wait table-exists --table-name "${t}" \
                    --region "${REGION}" --profile "${PROFILE}" 2>/dev/null || true
        fi
        if ! delete_table "${t}"; then
            PURGE_FAILED=1
        fi
    done
    for b in ${PURGE_BUCKETS[@]+"${PURGE_BUCKETS[@]}"}; do
        # Every object version and delete marker, up to 1000 per batch. The
        # batch goes through a 0600 file:// JSON (no size limit on argv).
        batch="${PURGE_TMP}/delete.json"
        while :; do
            aws s3api list-object-versions --bucket "${b}" --max-items 1000 \
                --region "${REGION}" --profile "${PROFILE}" --output json 2>/dev/null \
                | jq '{Objects: ([(.Versions // [])[], (.DeleteMarkers // [])[]]
                        | map({Key, VersionId}) | .[:1000]), Quiet: true}' > "${batch}" || break
            [[ "$(jq '.Objects | length' "${batch}")" == "0" ]] && break
            aws s3api delete-objects --bucket "${b}" --delete "file://${batch}" \
                --region "${REGION}" --profile "${PROFILE}" >/dev/null || break
        done
        rm -f "${batch}"
        if aws s3api delete-bucket --bucket "${b}" \
                --region "${REGION}" --profile "${PROFILE}" >/dev/null 2>&1; then
            echo "  Deleted bucket: ${b}"
        else
            echo "  WARNING: could not delete bucket ${b}"
            PURGE_FAILED=1
        fi
    done
    for q in ${PURGE_QUEUES[@]+"${PURGE_QUEUES[@]}"}; do
        if aws sqs delete-queue --queue-url "${q}" \
                --region "${REGION}" --profile "${PROFILE}" >/dev/null 2>&1; then
            echo "  Deleted queue: ${q}"
        else
            echo "  WARNING: could not delete queue ${q}"
            PURGE_FAILED=1
        fi
    done
    for g in ${PURGE_LOG_GROUPS[@]+"${PURGE_LOG_GROUPS[@]}"}; do
        # A log group without Retain was already deleted with its stack.
        aws logs delete-log-group --log-group-name "${g}" \
            --region "${REGION}" --profile "${PROFILE}" >/dev/null 2>&1 \
            && echo "  Deleted log group: ${g}" || echo "  Log group ${g}: already gone"
    done
    for k in ${PURGE_KEYS[@]+"${PURGE_KEYS[@]}"}; do
        if when="$(aws kms schedule-key-deletion --key-id "${k}" --pending-window-in-days 30 \
                --region "${REGION}" --profile "${PROFILE}" \
                --query DeletionDate --output text 2>/dev/null)"; then
            echo "  KMS key ${k}: scheduled for deletion on ${when}"
        else
            echo "  KMS key ${k}: already pending deletion or gone"
        fi
    done
fi

echo ""
echo "============================================================"
if [[ "${NETWORKING_FAILED}" == "1" ]]; then
    echo "  Destroy INCOMPLETE: ${STACK_PREFIX}-networking was not deleted (see above)."
else
    echo "  Destroy complete."
fi
if [[ "${PURGE}" == "1" ]]; then
    if [[ "${PURGE_FAILED}" == "1" ]]; then
        echo "  Purge INCOMPLETE: see the warnings above, then re-run with --purge."
    else
        echo "  Purged: the retained tables, buckets, queues, log groups and KMS keys."
    fi
else
    echo "  Retained (DeletionPolicy: Retain): DynamoDB tables, the artifacts and"
    echo "  access-log buckets, the collector queues and KMS keys. Re-run with"
    echo "  --purge to delete them once you no longer need the data."
fi
echo "============================================================"
if [[ "${NETWORKING_FAILED}" == "1" ]]; then
    exit 1
fi
exit 0
