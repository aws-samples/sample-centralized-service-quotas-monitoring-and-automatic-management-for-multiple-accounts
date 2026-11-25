#!/usr/bin/env bash
# =============================================================================
# QuotaWarden: add (or update) one direct-onboarded account
# =============================================================================
# Usage:
#   ./deploy/scripts/add-direct-account.sh <parameters-file.json> <account-id> <role-arn> [AWS_PROFILE]
#
# The ExternalId is read from QW_EXTERNAL_ID, or prompted for (hidden), so it
# never appears on the command line or in shell history. Optional:
# QW_ACCOUNT_NAME (display name) and QW_AM_MODE (observe | notify_only |
# notify_and_adjust). When unset, a name or am_mode already registered is kept.
#
# What it does (seconds, no stack update, no restart):
#   1. Validates the input.
#   2. Writes one item to the account registry (<StackName>-Accounts), with
#      the ExternalId encrypted under the stack's ExternalId KMS key. The
#      scheduler and the collector read the registry at runtime.
#   3. Queues a Collect Now for the account.
#
# The parameters file is read (StackName, DirectRoleNamePrefix), not written.
# To remove an account, use remove-direct-account.sh.
# =============================================================================
set -euo pipefail

PARAMS_FILE="${1:-}"
ACCOUNT_ID="${2:-}"
ROLE_ARN="${3:-}"
PROFILE="${4:-${AWS_PROFILE:-}}"
REGION="${AWS_REGION:-us-east-1}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MERGE="${SCRIPT_DIR}/lib/merge-direct-accounts.py"
# shellcheck source-path=SCRIPTDIR source=lib/direct-accounts.sh
source "${SCRIPT_DIR}/lib/direct-accounts.sh"

[[ -n "${PARAMS_FILE}" && -n "${ACCOUNT_ID}" && -n "${ROLE_ARN}" ]] \
    || die "usage: $0 <parameters-file.json> <account-id> <role-arn> [AWS_PROFILE]"
[[ "${ACCOUNT_ID}" =~ ^[0-9]{12}$ ]] || die "account ID must be 12 digits"
qw_init
[[ "${ROLE_ARN}" =~ ^arn:aws[a-z-]*:iam::${ACCOUNT_ID}:role/(.+)$ ]] \
    || die "role ARN must be an IAM role in account ${ACCOUNT_ID}"

EXTERNAL_ID="${QW_EXTERNAL_ID:-}"
if [[ -z "${EXTERNAL_ID}" ]]; then
    read -r -s -p "ExternalId for ${ACCOUNT_ID}: " EXTERNAL_ID
    echo
fi
[[ ${#EXTERNAL_ID} -ge 8 ]] || die "ExternalId must be at least 8 characters"

# One-row file for the validator. Values go through the environment and
# 0600 files, never argv.
ROW_FILE="$(umask 077; mktemp)"
OUT_FILE="$(umask 077; mktemp)"
trap 'rm -f "${ROW_FILE}" "${OUT_FILE}"' EXIT
QW_ACCOUNT_ID="${ACCOUNT_ID}" QW_ROLE_ARN="${ROLE_ARN}" QW_EXT="${EXTERNAL_ID}" \
QW_ROW_FILE="${ROW_FILE}" python3 - <<'EOF'
import json, os
row = {"account_id": os.environ["QW_ACCOUNT_ID"], "role_arn": os.environ["QW_ROLE_ARN"],
       "external_id": os.environ["QW_EXT"],
       "name": os.environ.get("QW_ACCOUNT_NAME", ""), "am_mode": os.environ.get("QW_AM_MODE", "")}
with open(os.environ["QW_ROW_FILE"], "w") as f:
    json.dump([row], f)
EOF
python3 "${MERGE}" normalize "${PARAMS_FILE}" "${ROW_FILE}" "${OUT_FILE}" >/dev/null || die "no change made"
rm -f "${ROW_FILE}"

START=$(date +%s)
echo "Adding direct account ${ACCOUNT_ID} to ${STACK} (${REGION})"
qw_require_registry
qw_registry add "${OUT_FILE}" || die "the account was not registered"

echo
echo "Done in $(( $(date +%s) - START ))s. The account appears on the dashboard"
echo "after the collection (a few minutes). Check the collector log:"
echo "  aws logs tail /aws/lambda/${STACK}-QuotaCollector-logs --since 10m | grep ${ACCOUNT_ID}"
