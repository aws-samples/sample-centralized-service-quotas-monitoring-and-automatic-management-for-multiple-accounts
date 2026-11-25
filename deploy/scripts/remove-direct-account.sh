#!/usr/bin/env bash
# =============================================================================
# QuotaWarden: remove one direct-onboarded account
# =============================================================================
# Usage:
#   ./deploy/scripts/remove-direct-account.sh <parameters-file.json> <account-id> [--purge] [--yes] [AWS_PROFILE]
#
# What it does (seconds, no stack update, no restart):
#   1. Marks the account removed in the account registry and deletes its
#      encrypted ExternalId. The scheduler and the collector refuse the
#      account from then on (the collector within 5 minutes), and the
#      dashboard stops showing it after the next scheduler poll.
#   2. With --purge: deletes the account's stored quota rows and summaries
#      after a confirmation (--yes skips it).
#
# The last registered account can't be removed (use destroy.sh instead).
# It does NOT change Automatic Management in the customer account. Agree it
# with the customer first and follow docs/offboarding.md. Afterwards the
# customer deletes their quotawarden-direct-trust stack.
# =============================================================================
set -euo pipefail

PARAMS_FILE=""
ACCOUNT_ID=""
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
                2) ACCOUNT_ID="${arg}" ;;
                3) PROFILE="${arg}" ;;
                *) echo "ERROR: unexpected argument ${arg}" >&2; exit 1 ;;
            esac
            ;;
    esac
done
REGION="${AWS_REGION:-us-east-1}"
# shellcheck source-path=SCRIPTDIR source=lib/direct-accounts.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/direct-accounts.sh"

[[ -n "${PARAMS_FILE}" && -n "${ACCOUNT_ID}" ]] \
    || die "usage: $0 <parameters-file.json> <account-id> [--purge] [--yes] [AWS_PROFILE]"
[[ "${ACCOUNT_ID}" =~ ^[0-9]{12}$ ]] || die "account ID must be 12 digits"
qw_init

START=$(date +%s)
echo "Removing direct account ${ACCOUNT_ID} from ${STACK} (${REGION})"
qw_require_registry
qw_registry remove "${ACCOUNT_ID}" ${FLAGS[@]+"${FLAGS[@]}"} || die "the account was not removed"

echo
echo "Done in $(( $(date +%s) - START ))s."
echo "Not done by this script (see docs/offboarding.md):"
echo "  - Automatic Management in the customer account is unchanged"
echo "  - without --purge, the account's stored quota and event data is kept"
echo "  - the customer deletes their quotawarden-direct-trust stack"
