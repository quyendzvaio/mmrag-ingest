#!/usr/bin/env bash
set -euo pipefail

AWS_REGION="${AWS_REGION:-ap-southeast-1}"
AWS_STACK_NAME="${AWS_STACK_NAME:-mmrag-prod}"
GITHUB_OWNER="${GITHUB_OWNER:-quyendzvaio}"
GITHUB_REPO="${GITHUB_REPO:-mmrag-ingest}"
PROJECT_NAME="${PROJECT_NAME:-mmrag}"
ENVIRONMENT="${ENVIRONMENT:-prod}"
VPC_ID="${VPC_ID:-}"
SUBNET_ID="${SUBNET_ID:-}"
GITHUB_OIDC_PROVIDER_ARN="${GITHUB_OIDC_PROVIDER_ARN:-}"
ASSIGN_PUBLIC_IP="${ASSIGN_PUBLIC_IP:-true}"

if [[ -z "${VPC_ID}" || -z "${SUBNET_ID}" ]]; then
  echo "VPC_ID and SUBNET_ID are required; choose a private subnet with outbound AWS access." >&2
  exit 2
fi

caller_arn="$(aws sts get-caller-identity --query Arn --output text)"
if [[ "${caller_arn}" == arn:aws:iam::*:root ]]; then
  cat >&2 <<'EOF'
Refusing to bootstrap AWS with the account root identity.

Configure an IAM Identity Center profile first:
  aws configure sso --profile mmrag-admin
  aws sso login --profile mmrag-admin
  export AWS_PROFILE=mmrag-admin

Then verify that `aws sts get-caller-identity --query Arn --output text`
returns an assumed-role ARN, not arn:aws:iam::<account>:root.
EOF
  exit 3
fi

aws cloudformation deploy \
  --region "${AWS_REGION}" \
  --stack-name "${AWS_STACK_NAME}" \
  --template-file infra/cloudformation/foundation.yaml \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides \
    ProjectName="${PROJECT_NAME}" \
    Environment="${ENVIRONMENT}" \
    GitHubOwner="${GITHUB_OWNER}" \
    GitHubRepo="${GITHUB_REPO}" \
    ExistingGitHubOidcProviderArn="${GITHUB_OIDC_PROVIDER_ARN}" \
    AssignPublicIp="${ASSIGN_PUBLIC_IP}" \
    VpcId="${VPC_ID}" \
    SubnetId="${SUBNET_ID}" \
  --no-fail-on-empty-changeset

deploy_role_arn="$({
  aws cloudformation describe-stacks \
    --region "${AWS_REGION}" \
    --stack-name "${AWS_STACK_NAME}" \
    --query "Stacks[0].Outputs[?OutputKey=='GitHubDeployRoleArn'].OutputValue | [0]" \
    --output text
})"

set_repo_variable() {
  local name="$1"
  local value="$2"
  local endpoint="repos/${GITHUB_OWNER}/${GITHUB_REPO}/actions/variables"
  if gh api "${endpoint}/${name}" >/dev/null 2>&1; then
    gh api --method PATCH "${endpoint}/${name}" -f name="${name}" -f value="${value}" >/dev/null
  else
    gh api --method POST "${endpoint}" -f name="${name}" -f value="${value}" >/dev/null
  fi
}

set_repo_variable AWS_REGION "${AWS_REGION}"
set_repo_variable AWS_STACK_NAME "${AWS_STACK_NAME}"
set_repo_variable AWS_DEPLOY_ROLE_ARN "${deploy_role_arn}"

echo "AWS foundation ready. GitHub Actions role: ${deploy_role_arn}"
