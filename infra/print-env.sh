#!/usr/bin/env bash
# Run on your own machine after `sam deploy`. Prints the AWS lines for /etc/dpt/env
# (bucket name and the backup user's access key from Secrets Manager).
set -euo pipefail
STACK=${1:-disclosure-paper-trader}
REGION=${AWS_REGION:-ap-northeast-1}
out() {
  aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
bucket=$(out BackupBucketName)
secret=$(aws secretsmanager get-secret-value --region "$REGION" --secret-id "$(out BackupKeySecretArn)" \
  --query SecretString --output text)
python3 - "$bucket" "$secret" <<'PY'
import json, sys
bucket, secret = sys.argv[1], json.loads(sys.argv[2])
print(f"DPT_S3_BUCKET={bucket}")
print(f"AWS_ACCESS_KEY_ID={secret['AWS_ACCESS_KEY_ID']}")
print(f"AWS_SECRET_ACCESS_KEY={secret['AWS_SECRET_ACCESS_KEY']}")
print("AWS_DEFAULT_REGION=ap-northeast-1")
PY
echo "# SSH: ssh ubuntu@$(out StaticIpAddress)" >&2
