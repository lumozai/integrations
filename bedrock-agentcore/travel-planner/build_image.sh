#!/usr/bin/env bash
# Build an agent image natively on ARM64 in CodeBuild and push it to ECR.
# Usage: ./build_image.sh [agent-dir] [image-tag]     (agent-dir defaults to this folder)
# Settings come from the environment or <agent-dir>/.env (see .env.example):
#   ECR_REPOSITORY     default lumoz-travel-planner
#   DEPLOY_PROFILE     AWS CLI profile with the deployer role (default: the standard credential chain)
#   AWS_REGION         default us-east-1
#   AWS_ACCOUNT_ID     default: looked up with sts get-caller-identity
#   BUILD_BUCKET       default lumoz-travel-planner-build-<account>-<region> (from infra/agentcore-travel-planner.yaml)
#   CODEBUILD_PROJECT  default lumoz-travel-planner-build
# Prints the image tag on the last line when the build succeeds.
set -euo pipefail

AGENT_DIR=${1:-$(dirname "$0")}
if [ -f "$AGENT_DIR/.env" ]; then
  set -a; . "$AGENT_DIR/.env"; set +a
fi

TAG=${2:-travel-planner-$(date -u +%Y%m%d-%H%M%S)}
REGION=${AWS_REGION:-us-east-1}
REPO_NAME=${ECR_REPOSITORY:-lumoz-travel-planner}
PROFILE_ARGS=()
if [ -n "${DEPLOY_PROFILE:-}" ]; then PROFILE_ARGS=(--profile "$DEPLOY_PROFILE"); fi
aws_() { aws "${PROFILE_ARGS[@]}" --region "$REGION" "$@"; }

ACCOUNT=${AWS_ACCOUNT_ID:-$(aws_ sts get-caller-identity --query Account --output text)}
BUCKET=${BUILD_BUCKET:-lumoz-travel-planner-build-$ACCOUNT-$REGION}
PROJECT=${CODEBUILD_PROJECT:-lumoz-travel-planner-build}
REPO_URI=$ACCOUNT.dkr.ecr.$REGION.amazonaws.com/$REPO_NAME
KEY=sources/$TAG.zip

ZIP=$(mktemp -d)/src.zip
# The whole agent folder, minus local-only files (secrets, virtualenv, caches, tests, infra).
(cd "$AGENT_DIR" && zip -q -r "$ZIP" . -x '.venv/*' '.env' '.env.example' 'infra/*' 'tests/*' '*__pycache__*' '.pytest_cache/*' '.ruff_cache/*')
aws_ s3 cp "$ZIP" "s3://$BUCKET/$KEY" --only-show-errors

BUILD_ID=$(aws_ codebuild start-build --project-name "$PROJECT" \
  --source-type-override S3 --source-location-override "$BUCKET/$KEY" \
  --environment-variables-override "name=IMAGE_TAG,value=$TAG,type=PLAINTEXT" "name=REPO_URI,value=$REPO_URI,type=PLAINTEXT" \
  --query build.id --output text)
echo "Build $BUILD_ID started for $REPO_NAME:$TAG"

while true; do
  read -r STATUS PHASE < <(aws_ codebuild batch-get-builds --ids "$BUILD_ID" \
    --query 'builds[0].[buildStatus,currentPhase]' --output text)
  [ "$STATUS" != "IN_PROGRESS" ] && break
  echo "  $PHASE"; sleep 15
done

echo "Build finished: $STATUS"
if [ "$STATUS" != "SUCCEEDED" ]; then
  STREAM=$(aws_ codebuild batch-get-builds --ids "$BUILD_ID" --query 'builds[0].logs.streamName' --output text)
  aws_ logs get-log-events --log-group-name /aws/codebuild/$PROJECT \
    --log-stream-name "$STREAM" --query 'events[-40:].message' --output text
  exit 1
fi
echo "$TAG"
