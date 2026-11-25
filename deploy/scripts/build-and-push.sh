#!/usr/bin/env bash
#
# Build the QuotaWarden container image and push it to ECR.
# Usage:
#   ./deploy/scripts/build-and-push.sh deploy/cloudformation/parameters.json [AWS_PROFILE]
#       (recommended; creates the ECR repo on first run, writes ImageUri back)
#   REPO_NAME=<repo> ./deploy/scripts/build-and-push.sh [TAG] [AWS_PROFILE]
# Defaults:
#   TAG         = git short SHA when the image sources are committed, otherwise
#                 "src-<hash>" of the image sources (never "latest")
#   AWS_PROFILE = $AWS_PROFILE env var, falls back to "default"
#
set -euo pipefail

# Repo root = parent of deploy/
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

REGION="${AWS_REGION:-us-east-1}"

# Params-file mode (recommended):
#   ./deploy/scripts/build-and-push.sh deploy/cloudformation/parameters.json [AWS_PROFILE]
# Reads StackName/RepositoryName/KmsKeyArn, creates the database stack (for
# the data key) and the ECR stack if the repository doesn't exist yet (first
# deploy), builds + pushes, and writes ImageUri back to the file.
# A release zip has no .git, and "latest" made every build
# the same ImageUri, so deploy.sh left ECS on the old image after an upgrade.
# The tag is now the git SHA only when the image sources are committed, and
# otherwise a hash of exactly what goes into the image.
IMAGE_SOURCES=(deploy/Dockerfile deploy/wsgi.py deploy/gunicorn.conf.py
    deploy/secret_env.py deploy/scheduler_worker.py dashboard/requirements.txt
    dashboard/run.py dashboard/app THIRD-PARTY-LICENSES)
default_tag() {
    (
        cd "${REPO_ROOT}"
        if git rev-parse --is-inside-work-tree >/dev/null 2>&1 \
            && git diff --quiet HEAD -- "${IMAGE_SOURCES[@]}" 2>/dev/null \
            && [[ -z "$(git ls-files --others --exclude-standard -- "${IMAGE_SOURCES[@]}")" ]]; then
            git rev-parse --short HEAD
            return
        fi
        python3 - "${IMAGE_SOURCES[@]}" <<'PY'
import hashlib, os, sys
h = hashlib.sha256()
files = []
for src in sys.argv[1:]:
    if os.path.isdir(src):
        for root, dirs, names in os.walk(src):
            dirs[:] = sorted(d for d in dirs if d != "__pycache__")
            files += [os.path.join(root, n) for n in names if not n.endswith((".pyc", ".pyo"))]
    elif os.path.isfile(src):
        files.append(src)
for f in sorted(files):
    h.update(f.replace(os.sep, "/").encode() + b"\0")
    with open(f, "rb") as fh:
        h.update(hashlib.sha256(fh.read()).digest())
print("src-" + h.hexdigest()[:12])
PY
    )
}
# Optional stack tags for the ECR stack, same as deploy.sh:
# QW_STACK_TAGS="Key=Value Key2=Value2".
STACK_TAG_ARGS=()
if [[ -n "${QW_STACK_TAGS:-}" ]]; then
    read -r -a QW_STACK_TAG_LIST <<< "${QW_STACK_TAGS}"
    STACK_TAG_ARGS=(--tags "${QW_STACK_TAG_LIST[@]}")
fi
PARAMS_FILE=""
if [[ "${1:-}" == *.json ]]; then
    PARAMS_FILE="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
    [[ -f "${PARAMS_FILE}" ]] || { echo "ERROR: ${PARAMS_FILE} not found" >&2; exit 1; }
    shift
    TAG="$(default_tag)"
    TAG_DEFAULTED=1
    STACK_PREFIX="$(jq -r '.StackName // "quotawarden"' "${PARAMS_FILE}")"
    REPO_NAME="$(jq -r '.RepositoryName // empty' "${PARAMS_FILE}")"
    REPO_NAME="${REPO_NAME:-${STACK_PREFIX}}"
else
    TAG_DEFAULTED=$([[ -z "${1:-}" ]] && echo 1 || echo 0)
    TAG="${1:-$(default_tag)}"
    [[ $# -gt 0 ]] && shift
    REPO_NAME="${REPO_NAME:-quotawarden}"
fi
PROFILE="${1:-${AWS_PROFILE:-default}}"

cd "${REPO_ROOT}"

echo "==> Region:       ${REGION}"
echo "==> Profile:      ${PROFILE}"
echo "==> Repository:   ${REPO_NAME}"
echo "==> Tag:          ${TAG}"

# First deploy: the repository doesn't exist yet. In params-file mode create
# it through the same CloudFormation stack deploy.sh manages (<StackName>-ecr),
# so the later full deploy finds it as "no changes" instead of conflicting.
if ! aws ecr describe-repositories --region "${REGION}" --profile "${PROFILE}" \
        --repository-names "${REPO_NAME}" >/dev/null 2>&1; then
    if [[ -n "${PARAMS_FILE}" ]]; then
        # Order: the repository is encrypted with the data key, which the
        # database stack (<StackName>-database) owns. Deploy that stack first,
        # with the same parameters deploy.sh passes, and read its
        # DataKmsKeyArn output; the later full deploy then finds both stacks
        # unchanged.
        KMS_KEY_ARN="$(jq -r '.KmsKeyArn // empty' "${PARAMS_FILE}")"
        echo "==> ECR repository ${REPO_NAME} not found; creating stack ${STACK_PREFIX}-database for its key..."
        aws cloudformation deploy \
            --region "${REGION}" --profile "${PROFILE}" \
            --template-file "${REPO_ROOT}/deploy/cloudformation/templates/00-database.yaml" \
            --stack-name "${STACK_PREFIX}-database" \
            --parameter-overrides "StackName=${STACK_PREFIX}" "KmsKeyArn=${KMS_KEY_ARN}" \
            ${STACK_TAG_ARGS[@]+"${STACK_TAG_ARGS[@]}"} \
            --no-fail-on-empty-changeset
        DATA_KMS_KEY_ARN="$(aws cloudformation describe-stacks \
            --region "${REGION}" --profile "${PROFILE}" \
            --stack-name "${STACK_PREFIX}-database" \
            --query "Stacks[0].Outputs[?OutputKey=='DataKmsKeyArn'].OutputValue" \
            --output text)"
        if [[ -z "${DATA_KMS_KEY_ARN}" || "${DATA_KMS_KEY_ARN}" == "None" ]]; then
            echo "ERROR: ${STACK_PREFIX}-database has no DataKmsKeyArn output." >&2
            exit 1
        fi
        echo "==> Creating stack ${STACK_PREFIX}-ecr..."
        aws cloudformation deploy \
            --region "${REGION}" --profile "${PROFILE}" \
            --template-file "${REPO_ROOT}/deploy/cloudformation/templates/02-ecr.yaml" \
            --stack-name "${STACK_PREFIX}-ecr" \
            --parameter-overrides "StackName=${STACK_PREFIX}" "RepositoryName=${REPO_NAME}" \
                "KmsKeyArn=${DATA_KMS_KEY_ARN}" \
            ${STACK_TAG_ARGS[@]+"${STACK_TAG_ARGS[@]}"} \
            --no-fail-on-empty-changeset
    else
        echo "ERROR: ECR repository ${REPO_NAME} does not exist." >&2
        echo "       Run with your params file to create it:" >&2
        echo "       ./deploy/scripts/build-and-push.sh deploy/cloudformation/parameters.json" >&2
        exit 1
    fi
fi

# The repository URI comes from ECR itself, so the registry host is right in
# every partition (including the China and GovCloud registry domains).
ECR_URI="$(aws ecr describe-repositories --region "${REGION}" --profile "${PROFILE}" \
    --repository-names "${REPO_NAME}" --query 'repositories[0].repositoryUri' --output text)"
REGISTRY="${ECR_URI%%/*}"
echo "==> ECR URI:      ${ECR_URI}:${TAG}"

# Tags are IMMUTABLE in the repository: an explicit tag that already exists
# can never be pushed again, so stop before building.
if [[ "${TAG_DEFAULTED:-0}" != "1" ]] \
        && aws ecr describe-images --region "${REGION}" --profile "${PROFILE}" \
            --repository-name "${REPO_NAME}" --image-ids "imageTag=${TAG}" >/dev/null 2>&1; then
    echo "ERROR: tag ${TAG} already exists in ${REPO_NAME}, and image tags are immutable." >&2
    echo "       Choose a new tag, or omit it to use the default source-hash tag." >&2
    exit 1
fi

# The default tag identifies the image sources, so an image already
# in ECR under that tag is this exact build. Reuse it instead of rebuilding
# (several minutes). QW_FORCE_BUILD=1 always builds.
if [[ "${TAG_DEFAULTED:-0}" == "1" && "${QW_FORCE_BUILD:-}" != "1" ]] \
        && aws ecr describe-images --region "${REGION}" --profile "${PROFILE}" \
            --repository-name "${REPO_NAME}" --image-ids "imageTag=${TAG}" >/dev/null 2>&1; then
    echo "==> Image ${ECR_URI}:${TAG} is already in ECR (same sources) - not rebuilding."
    if [[ -n "${PARAMS_FILE}" ]]; then
        tmp="$(mktemp)"
        jq --arg u "${ECR_URI}:${TAG}" '.ImageUri = $u' "${PARAMS_FILE}" > "${tmp}" && mv "${tmp}" "${PARAMS_FILE}"
        echo "    ImageUri updated in ${PARAMS_FILE}"
    fi
    exit 0
fi
# Detect container runtime (prefer docker if daemon is responsive, else finch)
if command -v docker &>/dev/null && docker info &>/dev/null; then
    RUNTIME=docker
elif command -v finch &>/dev/null; then
    RUNTIME=finch
else
    echo "ERROR: neither docker (running) nor finch found" >&2
    exit 1
fi
echo "==> Runtime:      ${RUNTIME}"

echo ""
echo "==> Logging in to ECR..."
aws ecr get-login-password --region "${REGION}" --profile "${PROFILE}" | \
    "${RUNTIME}" login --username AWS --password-stdin "${REGISTRY}"

echo ""
echo "==> Building image for linux/amd64 (Lambda web function and Fargate scheduler, x86_64)..."
# Lambda accepts a single-platform image manifest only; docker buildx would
# add a provenance attestation and push an image index.
BUILD_OPTS=()
if [[ "${RUNTIME}" == "docker" ]]; then
    BUILD_OPTS+=(--provenance=false)
fi
"${RUNTIME}" build \
    --platform linux/amd64 \
    ${BUILD_OPTS[@]+"${BUILD_OPTS[@]}"} \
    -f deploy/Dockerfile \
    -t "${REPO_NAME}:${TAG}" \
    -t "${ECR_URI}:${TAG}" \
    .

echo ""
echo "==> Pushing image to ECR..."
"${RUNTIME}" push "${ECR_URI}:${TAG}"

echo ""
echo "==> Done."
echo "    Image: ${ECR_URI}:${TAG}"
echo ""
if [[ -n "${PARAMS_FILE}" ]]; then
    tmp="$(mktemp)"
    jq --arg u "${ECR_URI}:${TAG}" '.ImageUri = $u' "${PARAMS_FILE}" > "${tmp}" && mv "${tmp}" "${PARAMS_FILE}"
    echo "    ImageUri updated in ${PARAMS_FILE}"
else
    echo "    Use this ImageUri in your CloudFormation parameters."
fi
