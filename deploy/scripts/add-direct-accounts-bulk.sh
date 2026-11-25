#!/usr/bin/env bash
# =============================================================================
# QuotaWarden: add (or update) many direct-onboarded accounts
# =============================================================================
# Usage:
#   ./deploy/scripts/add-direct-accounts-bulk.sh <parameters-file.json> <accounts.csv|accounts.json> [AWS_PROFILE]
#
# accounts.csv has a header row with the columns account_id (required),
# role_arn, external_id, name and am_mode, in any order. accounts.json is a
# list of objects with the same keys, or the account map format
# {"<account_id>": {...}}. An empty role_arn becomes
# arn:aws:iam::<id>:role/${QW_ROLE_NAME:-QuotaWarden-Direct-Collector}.
# An empty external_id takes QW_EXTERNAL_ID, or one hidden prompt. ExternalIds
# never appear on the command line or in the output.
#
# What it does (no stack update, no restart; about a minute per 1,000 accounts):
#   1. Validates every row. Nothing is written when any row is invalid.
#   2. Writes one account registry item per account (<StackName>-Accounts),
#      16 at a time. Existing accounts are updated; a name or am_mode left
#      empty keeps the registered value.
#   3. Queues a Collect Now for each added or updated account.
#
# QW_DRY_RUN=1 stops after the validation, without any AWS call.
# =============================================================================
set -euo pipefail

PARAMS_FILE="${1:-}"
ROWS_FILE="${2:-}"
PROFILE="${3:-${AWS_PROFILE:-}}"
REGION="${AWS_REGION:-us-east-1}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MERGE="${SCRIPT_DIR}/lib/merge-direct-accounts.py"
# shellcheck source-path=SCRIPTDIR source=lib/direct-accounts.sh
source "${SCRIPT_DIR}/lib/direct-accounts.sh"

[[ -n "${PARAMS_FILE}" && -n "${ROWS_FILE}" ]] \
    || die "usage: $0 <parameters-file.json> <accounts.csv|accounts.json> [AWS_PROFILE]"
[[ -f "${ROWS_FILE}" ]] || die "accounts file not found: ${ROWS_FILE}"
qw_init

START=$(date +%s)
echo "Validating ${ROWS_FILE} for ${STACK} (${REGION})"
rc=0
python3 "${MERGE}" check "${PARAMS_FILE}" "${ROWS_FILE}" 2>/dev/null >/dev/null || rc=$?
if [[ ${rc} -eq 3 && -z "${QW_EXTERNAL_ID:-}" ]]; then
    read -r -s -p "ExternalId for rows without external_id: " QW_EXTERNAL_ID
    echo
    export QW_EXTERNAL_ID
fi
OUT_FILE="$(umask 077; mktemp)"
trap 'rm -f "${OUT_FILE}"' EXIT
python3 "${MERGE}" normalize "${PARAMS_FILE}" "${ROWS_FILE}" "${OUT_FILE}" || die "no change made"
if [[ "${QW_DRY_RUN:-}" == "1" ]]; then
    echo "Dry run: nothing written."
    exit 0
fi

qw_require_registry
qw_registry bulk-add "${OUT_FILE}" || die "some accounts were not registered (see above)"

echo
echo "Done in $(( $(date +%s) - START ))s. The accounts appear on the dashboard"
echo "after the collection. Check the collector log:"
echo "  aws logs tail /aws/lambda/${STACK}-QuotaCollector-logs --since 10m"
