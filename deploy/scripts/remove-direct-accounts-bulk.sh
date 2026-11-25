#!/usr/bin/env bash
# =============================================================================
# QuotaWarden: remove many direct-onboarded accounts
# =============================================================================
# Usage:
#   ./deploy/scripts/remove-direct-accounts-bulk.sh <parameters-file.json> <accounts.csv|ids.txt> [--purge] [--yes] [AWS_PROFILE]
#
# The accounts file is a text file with one account ID per line, a CSV file
# with an account_id column, or a JSON list. Every ID is checked before any
# change.
#
# What it does (no stack update, no restart):
#   1. Marks each account removed in the account registry and deletes its
#      encrypted ExternalId, 16 at a time.
#   2. With --purge: deletes the accounts' stored quota rows and summaries
#      after one confirmation (--yes skips it).
#
# Refuses a removal that would leave no registered account. Automatic
# Management in the customer accounts is unchanged (see docs/offboarding.md).
# =============================================================================
set -euo pipefail

PARAMS_FILE=""
IDS_FILE=""
PROFILE="${AWS_PROFILE:-}"
FLAGS=()
n=0
for arg in "$@"; do
    case "${arg}" in
        --purge|--yes) FLAGS+=("${arg}") ;;
        *)
            n=$((n + 1))
            case ${n} in
                1) PARAMS_FILE="${arg}" ;;
                2) IDS_FILE="${arg}" ;;
                3) PROFILE="${arg}" ;;
                *) echo "ERROR: unexpected argument ${arg}" >&2; exit 1 ;;
            esac
            ;;
    esac
done
REGION="${AWS_REGION:-us-east-1}"
# shellcheck source-path=SCRIPTDIR source=lib/direct-accounts.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/direct-accounts.sh"

[[ -n "${PARAMS_FILE}" && -n "${IDS_FILE}" ]] \
    || die "usage: $0 <parameters-file.json> <accounts.csv|ids.txt> [--purge] [--yes] [AWS_PROFILE]"
[[ -f "${IDS_FILE}" ]] || die "accounts file not found: ${IDS_FILE}"
qw_init

START=$(date +%s)
echo "Removing the accounts in ${IDS_FILE} from ${STACK} (${REGION})"
qw_require_registry
qw_registry bulk-remove "${IDS_FILE}" ${FLAGS[@]+"${FLAGS[@]}"} || die "some accounts were not removed (see above)"

echo
echo "Done in $(( $(date +%s) - START ))s. Automatic Management in the customer"
echo "accounts is unchanged; see docs/offboarding.md."
