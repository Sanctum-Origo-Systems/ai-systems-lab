#!/usr/bin/env bash
# Create the Terraform state bucket once, by hand, before the first `terraform init`.
# Usage: AWS_PROFILE=lab deploy/terraform/bootstrap-state.sh <bucket-name> [region]
#
# The account gets, before any bucket is created:
#   - all four account-level S3 Block Public Access settings (s3control), read back and
#     checked; the script exits non-zero if any of them is not true. This lives here,
#     not in the base stack, so `make tf-destroy` never turns it off.
#
# The bucket gets:
#   - all four bucket-level Block Public Access settings
#   - ACLs disabled (BucketOwnerEnforced)
#   - versioning, so a bad apply can be rolled back
#   - default encryption (SSE-S3, AES256)
#   - a bucket policy that denies any request not made over TLS
# Locking uses Terraform's S3 native lockfile (use_lockfile = true), so there's no DynamoDB table.
# Safe to re-run: every step is a put of the desired state.
# Runs under bash 3.2 (the macOS /bin/bash); CI checks that with scripts/check_bash32.sh.
set -euo pipefail

bucket="${1:?usage: bootstrap-state.sh <bucket-name> [region]}"
region="${2:-us-east-1}"

account_id="$(aws sts get-caller-identity --query Account --output text)"

aws s3control put-public-access-block --account-id "$account_id" --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true

settings=(BlockPublicAcls IgnorePublicAcls BlockPublicPolicy RestrictPublicBuckets)
read -r -a values <<<"$(aws s3control get-public-access-block --account-id "$account_id" \
  --query 'PublicAccessBlockConfiguration.[BlockPublicAcls,IgnorePublicAcls,BlockPublicPolicy,RestrictPublicBuckets]' \
  --output text)"
for i in "${!settings[@]}"; do
  value="${values[$i]:-missing}"
  # A case pattern, not ${value,,}: macOS ships bash 3.2, which has no case-conversion expansions.
  case "$value" in
    [Tt][Rr][Uu][Ee]) ;;
    *)
      echo "error: account-level Block Public Access ${settings[$i]} is ${value}, want true" >&2
      exit 1
      ;;
  esac
done
echo "account $account_id: account-level Block Public Access is on"

if aws s3api head-bucket --bucket "$bucket" 2>/dev/null; then
  echo "bucket $bucket exists; re-applying settings"
elif [ "$region" = "us-east-1" ]; then
  aws s3api create-bucket --bucket "$bucket" --region "$region"
else
  aws s3api create-bucket --bucket "$bucket" --region "$region" \
    --create-bucket-configuration "LocationConstraint=$region"
fi

aws s3api put-public-access-block --bucket "$bucket" --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true

aws s3api put-bucket-ownership-controls --bucket "$bucket" \
  --ownership-controls 'Rules=[{ObjectOwnership=BucketOwnerEnforced}]'

aws s3api put-bucket-versioning --bucket "$bucket" --versioning-configuration Status=Enabled

aws s3api put-bucket-encryption --bucket "$bucket" --server-side-encryption-configuration \
  '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"},"BucketKeyEnabled":true}]}'

aws s3api put-bucket-policy --bucket "$bucket" --policy "$(cat <<JSON
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "DenyInsecureTransport",
      "Effect": "Deny",
      "Principal": "*",
      "Action": "s3:*",
      "Resource": ["arn:aws:s3:::${bucket}", "arn:aws:s3:::${bucket}/*"],
      "Condition": {"Bool": {"aws:SecureTransport": "false"}}
    }
  ]
}
JSON
)"

aws s3api put-bucket-tagging --bucket "$bucket" \
  --tagging 'TagSet=[{Key=project,Value=ai-systems-lab},{Key=workstream,Value=base},{Key=ttl,Value=none}]'

echo "state bucket $bucket ready in $region"
