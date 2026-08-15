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

aws sts get-caller-identity >/dev/null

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

gh variable set AWS_REGION --repo "${GITHUB_OWNER}/${GITHUB_REPO}" --body "${AWS_REGION}"
gh variable set AWS_STACK_NAME --repo "${GITHUB_OWNER}/${GITHUB_REPO}" --body "${AWS_STACK_NAME}"
gh variable set AWS_DEPLOY_ROLE_ARN \
  --repo "${GITHUB_OWNER}/${GITHUB_REPO}" \
  --body "${deploy_role_arn}"

echo "AWS foundation ready. GitHub Actions role: ${deploy_role_arn}"
