# AWS và GitHub deployment runbook

## Trạng thái công cụ local

- GitHub CLI phải đăng nhập bằng `gh auth login`; Git operations dùng SSH.
- AWS CLI v2 dùng `aws login` hoặc profile có quyền bootstrap CloudFormation/IAM.
- Region mặc định của dự án là `ap-southeast-1`.
- Không tạo `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY` trong GitHub Secrets.

## 1. Tạo GitHub repository

Repository chuẩn là `quyendzvaio/mmrag-ingest`, public theo giấy phép Apache-2.0.

```bash
git init -b main
git add .
git commit -m "Initial mmrag ingestion framework"
gh repo create quyendzvaio/mmrag-ingest --public --source . --remote origin --push
```

Trước khi push, luôn chạy secret scan và xác nhận `data/`, `.venv/`, model cache, biometric
vault và native build artifacts không được track.

## 2. Chọn VPC và subnet

Hai EC2 được quản lý bằng SSM và security group không có inbound rule. Với default VPC, dùng
public subnet và `ASSIGN_PUBLIC_IP=true` để có outbound access nhưng không mở SSH. Nếu có private
subnet với NAT/VPC endpoints, đặt `ASSIGN_PUBLIC_IP=false`.

Liệt kê VPC/subnet:

```bash
aws ec2 describe-vpcs --region ap-southeast-1 \
  --query 'Vpcs[].{Id:VpcId,Default:IsDefault,Cidr:CidrBlock}' --output table
aws ec2 describe-subnets --region ap-southeast-1 \
  --query 'Subnets[].{Id:SubnetId,Vpc:VpcId,AZ:AvailabilityZone,Cidr:CidrBlock}' --output table
```

## 3. Bootstrap AWS foundation

CloudFormation tạo:

- S3 bucket versioned/encrypted;
- SQS enrichment jobs/results/DLQ;
- hai ECR repositories;
- hai `t3.medium` EC2 với encrypted EBS;
- IAM instance profiles, SSM access và GitHub OIDC deploy role.

```bash
export AWS_REGION=ap-southeast-1
export VPC_ID=vpc-...
export SUBNET_ID=subnet-...
export ASSIGN_PUBLIC_IP=true
./scripts/bootstrap-aws.sh
```

Nếu account đã có GitHub Actions OIDC provider, thêm:

```bash
export GITHUB_OIDC_PROVIDER_ARN=arn:aws:iam::<account>:oidc-provider/token.actions.githubusercontent.com
```

Script tự ghi ba GitHub Actions variables:

- `AWS_REGION`
- `AWS_STACK_NAME`
- `AWS_DEPLOY_ROLE_ARN`

## 4. CI/CD

`.github/workflows/ci.yml` chạy Rust/Python tests, lint, container builds và kiểm tra
CloudFormation trên pull request/push.

`.github/workflows/deploy.yml` chạy khi main thay đổi hoặc được gọi thủ công:

1. Assume AWS role qua GitHub OIDC.
2. Build `lite` ingestion và `balanced` services image.
3. Push immutable `${GITHUB_SHA}` và moving `main` tag vào ECR.
4. Dùng SSM pull image trên đúng EC2 role.
5. Chạy `--version` smoke test và khởi động Qdrant có memory limit.
6. Ghi staged image URI vào `/opt/mmrag/staged-image`.

Foundation deploy chưa bật daemon S3/SQS. Gate này là chủ ý: runtime chỉ được bật sau milestone
M1 trong [PRD](PRD.md) có integration tests.

## 5. Kiểm tra và rollback

```bash
gh run list --workflow deploy.yml
gh run watch

aws ssm describe-instance-information --region ap-southeast-1 --output table
aws cloudformation describe-stacks --stack-name mmrag-prod \
  --query 'Stacks[0].Outputs' --output table
```

Rollback không rebuild. Chọn image SHA cũ và gửi SSM command pull/smoke; sau khi runtime daemon
được enable, cùng digest đó được dùng để restart role. Không dùng tag `main` làm rollback target.

## 6. Xóa hoặc thay đổi hạ tầng

S3 bucket và ECR repositories giữ dữ liệu khi stack bị xóa. Trước mọi `delete-stack`, xác nhận
snapshot SQLite/Qdrant và image digest rollback đã tồn tại. Framework và automation không format
disk, không xóa bucket và không purge ECR tự động.
