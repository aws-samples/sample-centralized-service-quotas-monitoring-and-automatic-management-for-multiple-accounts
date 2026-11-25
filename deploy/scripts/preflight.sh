#!/usr/bin/env bash
#
# Deployment preflight for QuotaWarden.
#
# This runs BEFORE any Lambda ZIP is built or uploaded. It fails fast with an
# actionable message so a broken configuration never reaches S3 or CFN.
#
# Usage:
#   ./deploy/scripts/preflight.sh [parameters-file.json]
#
# Exit codes:
#   0  all checks passed (warnings allowed)
#   1  one or more checks failed (nothing should be published)
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
PARAMS_FILE="${1:-${REPO_ROOT}/deploy/cloudformation/parameters.json}"

FAILURES=0
pass() { echo "  [ OK ] $1"; }
fail() { echo "  [FAIL] $1" >&2; FAILURES=$((FAILURES + 1)); }
warn() { echo "  [WARN] $1"; }

echo "============================================================"
echo "  QuotaWarden — Deployment Preflight"
echo "============================================================"
echo "  Params file: ${PARAMS_FILE}"
echo ""

# ---------------------------------------------------------------------------
# 1. Parameters file
# ---------------------------------------------------------------------------
echo "1. Parameters file"
if [[ -f "${PARAMS_FILE}" ]]; then
    if jq -e 'type == "object"' "${PARAMS_FILE}" >/dev/null 2>&1; then
        pass "parameters file is a JSON object"
    else
        fail "parameters file is not a JSON object: ${PARAMS_FILE}"
    fi
else
    fail "parameters file not found: ${PARAMS_FILE}"
fi

# ---------------------------------------------------------------------------
# 2. Collection scope and parameter formats (fail-closed settings)
#    An empty region allowlist means "process nothing". Catch that here so a
#    deploy fails loudly instead of succeeding and silently collecting nothing.
#    Values CloudFormation would reject (patterns, allowed values, ranges) are
#    caught here too, before any stack is touched.
# ---------------------------------------------------------------------------
echo "2. Collection scope and parameters"
if [[ -f "${PARAMS_FILE}" ]]; then
    SCOPE_OUTPUT="$(QW_DEPLOY_REGION="${AWS_REGION:-us-east-1}" python3 - "${PARAMS_FILE}" <<'PY' 2>&1
import json, os, re, sys

p = json.load(open(sys.argv[1]))
ok, warnings, errors = [], [], []
region_re = re.compile(r"^[a-z]{2}(-[a-z]+)+-[0-9]$")

def csv(key):
    raw = p.get(key)
    items = raw if isinstance(raw, list) else str(raw or "").split(",")
    return [str(v).strip() for v in items if str(v).strip()]

def text(key):
    return str(p.get(key) if p.get(key) is not None else "").strip()

regions = csv("RegionAllowlist")
if not regions:
    errors.append("RegionAllowlist is empty - no region would be collected")
else:
    bad = [r for r in regions if not region_re.match(r)]
    if bad:
        errors.append("RegionAllowlist has invalid regions: " + ", ".join(bad))
    else:
        ok.append(f"RegionAllowlist: {len(regions)} region(s)")

# Optional alert and admin email addresses.
for _key in ("AlertEmail", "AdminEmail"):
    _val = str(p.get(_key) or "").strip()
    if _val and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", _val):
        errors.append(f"{_key} is not a single email address: {_val!r}")
    elif _val:
        ok.append(f"{_key}: {_val}")

# Organizations scope for the assume-role grant (optional).
org_ids = csv("AllowedOrgIds")
bad = [o for o in org_ids if not re.fullmatch(r"o-[a-z0-9]{10,32}", o)]
if bad:
    errors.append("AllowedOrgIds must be organization IDs (o-xxxxxxxxxx): " + ", ".join(bad))
elif org_ids:
    ok.append(f"AllowedOrgIds: {len(org_ids)} organization(s)")
org_paths = csv("AllowedOrgPaths")
bad = [o for o in org_paths if not re.match(r"^o-[a-z0-9]{10,32}/r-[0-9a-z]{4,32}/", o)]
if bad:
    errors.append("AllowedOrgPaths must start with o-<org>/r-<root>/: " + ", ".join(bad))
elif org_paths:
    ok.append(f"AllowedOrgPaths: {len(org_paths)} path(s)")

kms = text("KmsKeyArn")
if kms and not re.fullmatch(r"arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/[0-9a-f-]+", kms):
    errors.append(f"KmsKeyArn must be a KMS key ARN (arn:<partition>:kms:<region>:<account>:key/<id>): {kms!r}")
elif kms:
    ok.append("KmsKeyArn: customer managed key")
def integer(key, default):
    raw = text(key)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        errors.append(f"{key} must be a whole number: {raw!r}")
        return None

waf = integer("WafRateLimit", 1000)
if waf is not None and waf < 100:
    errors.append(f"WafRateLimit must be at least 100: {waf}")

retention = integer("LogRetentionDays", 30)
if retention is not None and retention not in (1, 3, 7, 14, 30, 60, 90, 180, 365):
    errors.append(f"LogRetentionDays must be one of 1, 3, 7, 14, 30, 60, 90, 180, 365: {retention}")

booleans = {}
for key, default in (("UsePrivateSubnets", "true"), ("UseNatGateway", "true"),
                     ("CreateVpcEndpoints", "true"), ("ReadonlyRootFilesystem", "true")):
    raw = p.get(key)
    value = (str(raw).lower() if isinstance(raw, bool) else text(key)) or default
    if value not in ("true", "false"):
        errors.append(f"{key} must be true or false: {value!r}")
    booleans[key] = value
if booleans.get("UsePrivateSubnets") == "true" and booleans.get("UseNatGateway") == "false":
    warnings.append("UsePrivateSubnets=true with UseNatGateway=false: the tasks have no internet egress, "
                    "so Cognito sign-in, Slack/Jira webhooks and cross-Region collection calls fail "
                    "(see docs/architecture.md)")
elif booleans.get("UsePrivateSubnets") == "true":
    ok.append("Networking: private task subnets with a NAT gateway")

memory = integer("WebFunctionMemory", 1024)
if memory is not None and memory not in (512, 1024, 1769, 2048, 3008):
    errors.append(f"WebFunctionMemory must be one of 512, 1024, 1769, 2048, 3008: {memory}")
provisioned = integer("WebProvisionedConcurrency", 0)
if provisioned is not None and not 0 <= provisioned <= 20:
    errors.append(f"WebProvisionedConcurrency must be 0 to 20: {provisioned}")
elif provisioned:
    warnings.append(f"WebProvisionedConcurrency={provisioned}: billed per hour whether used or not "
                    "(docs/cost-estimates.md)")
web_reserved = integer("WebReservedConcurrency", 120)
if web_reserved is not None and provisioned is not None and web_reserved < max(provisioned, 5):
    errors.append(f"WebReservedConcurrency ({web_reserved}) must be at least 5 and at least "
                  f"WebProvisionedConcurrency ({provisioned})")
# The stage throttle (429) must act before a Lambda throttle (500 from API
# Gateway): burst <= web reserved <= authorizer reserved.
auth_reserved = integer("WebAuthorizerReservedConcurrency", 120)
burst = integer("ApiThrottleBurstLimit", 100)
rate = integer("ApiThrottleRateLimit", 100)
if burst is not None and not 10 <= burst <= 5000:
    errors.append(f"ApiThrottleBurstLimit must be 10 to 5000: {burst}")
if rate is not None and not 1 <= rate <= 10000:
    errors.append(f"ApiThrottleRateLimit must be 1 to 10000: {rate}")
if None not in (web_reserved, auth_reserved, burst):
    if auth_reserved < web_reserved:
        errors.append(f"WebAuthorizerReservedConcurrency ({auth_reserved}) must be at least "
                      f"WebReservedConcurrency ({web_reserved}): the authorizer runs for every request")
    elif burst > web_reserved:
        warnings.append(f"ApiThrottleBurstLimit ({burst}) is above WebReservedConcurrency ({web_reserved}): "
                        "a burst would be throttled by Lambda (HTTP 500) instead of API Gateway (429)")
    else:
        ok.append(f"Web concurrency: stage burst {burst}, web {web_reserved}, authorizer {auth_reserved} reserved")
# An export holds a web instance for minutes; the export cap must leave the
# stage burst room in the web reservation.
exports = integer("WebMaxConcurrentExports", 10)
per_user = integer("WebMaxExportsPerUser", 1)
if exports is not None and not 1 <= exports <= 100:
    errors.append(f"WebMaxConcurrentExports must be 1 to 100: {exports}")
elif per_user is not None and not 1 <= per_user <= 10:
    errors.append(f"WebMaxExportsPerUser must be 1 to 10: {per_user}")
elif None not in (exports, per_user, web_reserved, burst):
    # burst > web reserved is already a warning above; the cap is checked
    # against the room the burst leaves.
    if burst <= web_reserved and exports > web_reserved - burst:
        errors.append(f"WebMaxConcurrentExports ({exports}) must be at most WebReservedConcurrency "
                      f"({web_reserved}) minus ApiThrottleBurstLimit ({burst}) = {web_reserved - burst}: "
                      "running exports plus a burst would be throttled by Lambda (HTTP 500)")
    elif per_user > exports:
        errors.append(f"WebMaxExportsPerUser ({per_user}) must be at most WebMaxConcurrentExports ({exports})")
    else:
        ok.append(f"CSV exports: at most {exports} at once, {per_user} per user")
# SQS concurrency can never exceed the reserved concurrency.
reserved = integer("ReservedConcurrency", 50)
maximum = integer("MaximumConcurrency", 15)
if reserved is not None and maximum is not None:
    if maximum > reserved:
        errors.append(f"MaximumConcurrency ({maximum}) is above ReservedConcurrency ({reserved})")
    elif reserved > 1000:
        errors.append(f"ReservedConcurrency ({reserved}) is above the default account "
                      "Lambda concurrency quota (1000)")
    else:
        ok.append(f"Collector concurrency: {maximum} of {reserved} reserved")
# Lambda keeps 100 of the Regional account concurrency unreserved, so the
# three reservations need a quota of at least their sum + 100 (default 1000).
if None not in (reserved, web_reserved, auth_reserved):
    total = reserved + web_reserved + auth_reserved
    if total + 100 > 1000:
        warnings.append(f"Reserved Lambda concurrency {total} (collector {reserved}, web {web_reserved}, "
                        f"authorizer {auth_reserved}) needs an account concurrency quota of at least "
                        f"{total + 100} in this Region (default 1000; check Service Quotas L-B99A9384)")

for line in ok:
    print("OK " + line)
for line in warnings:
    print("WARN " + line)
for line in errors:
    print("FAIL " + line)
PY
)" || true
    while IFS= read -r line; do
        case "${line}" in
            "OK "*)   pass "${line#OK }" ;;
            "WARN "*) warn "${line#WARN }" ;;
            "FAIL "*) fail "${line#FAIL }" ;;
            "")       ;;
            *)        fail "scope check error: ${line}" ;;
        esac
    done <<< "${SCOPE_OUTPUT}"
else
    echo "  [skip] parameters file missing (see check 1)"
fi

# ---------------------------------------------------------------------------
# 3. Secrets in the parameters file
#    Empty is fine: deploy.sh reuses the stored secret or generates one, and
#    checks whatever it ends up deploying. A set value must not be a
#    placeholder and must be at least 32 characters.
# ---------------------------------------------------------------------------
echo "3. Secrets in the parameters file"
SECRET_POLICY="${REPO_ROOT}/dashboard/app/secret_policy.py"
if [[ -f "${PARAMS_FILE}" ]]; then
    for key in ApiKey FlaskSecretKey; do
        value="$(jq -r --arg k "${key}" '.[$k] // ""' "${PARAMS_FILE}")"
        if [[ -z "${value}" ]]; then
            pass "${key} is empty (deploy.sh reuses or generates it)"
        elif problem="$(printf '%s' "${value}" | python3 "${SECRET_POLICY}" "${key}")"; then
            pass "${key} meets the secret policy"
        else
            fail "${problem}. Leave it empty in ${PARAMS_FILE}, or rotate with deploy/scripts/rotate-secrets.sh"
        fi
    done
else
    echo "  [skip] parameters file missing (see check 1)"
fi

# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------
echo ""
if [[ "${FAILURES}" -eq 0 ]]; then
    echo "============================================================"
    echo "  Preflight PASSED — safe to build and publish artifacts."
    echo "============================================================"
    exit 0
else
    echo "============================================================"
    echo "  Preflight FAILED with ${FAILURES} error(s) — NOT publishing."
    echo "============================================================"
    exit 1
fi
