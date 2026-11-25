#!/usr/bin/env bash
# =============================================================================
# QuotaWarden: rotate the ExternalId of direct-onboarded accounts (two phases)
# =============================================================================
# Usage:
#   ./deploy/scripts/rotate-direct-external-id.sh <parameters-file.json> <account-id|--all|accounts-file> [--finish] [AWS_PROFILE]
#
# Phase 1 (without --finish): stores the new ExternalId and keeps the current
# one as the previous ExternalId. QuotaWarden tries the new one first and falls
# back to the previous one when the customer role refuses it, so collection
# continues while the customer updates the ExternalId in their
# quotawarden-direct-trust stack. The new ExternalId is read from
# QW_NEW_EXTERNAL_ID, or prompted for (hidden, twice).
#
# Phase 2 (--finish): after every customer role uses the new ExternalId
# (QW_EXTERNAL_ID_FALLBACK no longer appears in the logs), drops the
# previous ExternalId.
#
# The accounts file is one account ID per line, a CSV file with an
# account_id column, or a JSON list. --all means every registered account.
# =============================================================================
set -euo pipefail

PARAMS_FILE=""
TARGET=""
PROFILE="${AWS_PROFILE:-}"
FINISH=0
n=0
for arg in "$@"; do
    case "${arg}" in
        --finish) FINISH=1 ;;
        *)
            n=$((n + 1))
            case ${n} in
                1) PARAMS_FILE="${arg}" ;;
                2) TARGET="${arg}" ;;
                3) PROFILE="${arg}" ;;
                *) echo "ERROR: unexpected argument ${arg}" >&2; exit 1 ;;
            esac
            ;;
    esac
done
REGION="${AWS_REGION:-us-east-1}"
# shellcheck source-path=SCRIPTDIR source=lib/direct-accounts.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/direct-accounts.sh"

[[ -n "${PARAMS_FILE}" && -n "${TARGET}" ]] \
    || die "usage: $0 <parameters-file.json> <account-id|--all|accounts-file> [--finish] [AWS_PROFILE]"
if [[ "${TARGET}" != "--all" && ! "${TARGET}" =~ ^[0-9]{12}$ ]]; then
    [[ -f "${TARGET}" ]] || die "not an account ID, --all or an accounts file: ${TARGET}"
fi
qw_init

if [[ ${FINISH} -eq 1 ]]; then
    echo "Finishing the ExternalId rotation in ${STACK} (${REGION})"
    qw_require_registry
    qw_registry rotate-finish "${TARGET}" || die "the rotation was not finished for every account"
    exit 0
fi

if [[ -z "${QW_NEW_EXTERNAL_ID:-}" ]]; then
    read -r -s -p "New ExternalId: " QW_NEW_EXTERNAL_ID
    echo
    read -r -s -p "New ExternalId (again): " CONFIRM
    echo
    [[ "${QW_NEW_EXTERNAL_ID}" == "${CONFIRM}" ]] || die "the two values differ"
    unset CONFIRM
fi
[[ ${#QW_NEW_EXTERNAL_ID} -ge 8 ]] || die "ExternalId must be at least 8 characters"
export QW_NEW_EXTERNAL_ID

echo "Starting the ExternalId rotation in ${STACK} (${REGION})"
qw_require_registry
qw_registry rotate "${TARGET}" || die "the rotation was not started for every account"
echo
echo "Next: the customer updates the ExternalId in their quotawarden-direct-trust"
echo "stack. When QW_EXTERNAL_ID_FALLBACK no longer appears in the logs, run:"
echo "  $0 ${PARAMS_FILE} ${TARGET} --finish"
