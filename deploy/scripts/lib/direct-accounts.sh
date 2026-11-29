# Shared by the *-direct-account*.sh and rotate-direct-external-id.sh
# scripts.
# Expects: PARAMS_FILE, PROFILE, REGION. Defines AWS (array), STACK, PREFIX.
# shellcheck shell=bash

QW_LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

die() { echo "ERROR: $*" >&2; exit 1; }

qw_init() {
    [[ -f "${PARAMS_FILE}" ]] || die "parameters file not found: ${PARAMS_FILE}"
    command -v jq >/dev/null || die "jq is required"
    command -v python3 >/dev/null || die "python3 is required"
    AWS=(aws --region "${REGION}")
    [[ -n "${PROFILE}" ]] && AWS+=(--profile "${PROFILE}")
    STACK="$(jq -r '.StackName // "quotawarden"' "${PARAMS_FILE}")"
    PREFIX="$(jq -r '.DirectRoleNamePrefix // "" | if . == "" then "QuotaWarden-Direct-" else . end' "${PARAMS_FILE}")"
}

# Runs lib/accounts_registry.py for this stack. ExternalIds reach it only
# through the environment or a 0600 rows file, never argv.
qw_registry() {
    python3 -c 'import boto3' 2>/dev/null || die "python3 needs boto3 (pip install boto3)"
    (
        [[ -n "${PROFILE}" ]] && export AWS_PROFILE="${PROFILE}"
        export AWS_REGION="${REGION}"
        python3 "${QW_LIB_DIR}/accounts_registry.py" --stack "${STACK}" --region "${REGION}" \
            --prefix "${PREFIX}" --requested-by "$(basename "$0")" "$@"
    )
}

# Read-only check that the stack has the account registry table.
qw_require_registry() {
    "${AWS[@]}" dynamodb describe-table --table-name "${STACK}-Accounts" \
        --query 'Table.TableStatus' --output text >/dev/null 2>&1 \
        || die "table ${STACK}-Accounts not found or not readable in ${REGION}. Check the aws CLI and the AWS profile (aws sts get-caller-identity must work) and that AWS_REGION is the deployment Region. If they are right, deploy or upgrade the stack with deploy.sh first"
}
