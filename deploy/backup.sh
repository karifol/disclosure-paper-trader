#!/usr/bin/env bash
# Nightly: consistent SQLite copy + PDFs + dashboard to S3, and record the ledger head hash.
set -euo pipefail
set -a; source /etc/dpt/env; set +a
: "${DPT_S3_BUCKET:?DPT_S3_BUCKET is not set}"
stamp=$(date +%Y%m%d)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

sqlite3 "$DPT_DATA_DIR/dpt.sqlite3" ".backup '$tmp/dpt.sqlite3'"
gzip "$tmp/dpt.sqlite3"
aws s3 cp "$tmp/dpt.sqlite3.gz" "s3://$DPT_S3_BUCKET/db/dpt-$stamp.sqlite3.gz" --only-show-errors
aws s3 sync "$DPT_DATA_DIR/pdf" "s3://$DPT_S3_BUCKET/pdf" --only-show-errors
aws s3 sync "$DPT_DATA_DIR/report" "s3://$DPT_S3_BUCKET/report" --only-show-errors

# Ledger head hash: appended to a log and uploaded. Commit ledger-heads.log to Git
# (or post it anywhere public) to prove later that no decision was rewritten.
/opt/dpt/.venv/bin/python -m dpt head >> "$DPT_DATA_DIR/ledger-heads.log"
aws s3 cp "$DPT_DATA_DIR/ledger-heads.log" "s3://$DPT_S3_BUCKET/ledger-heads.log" --only-show-errors
