#!/usr/bin/env bash
# One-time setup on the Lightsail instance created by infra/template.yaml. Run as root:
#   sudo bash /opt/dpt/deploy/setup.sh
set -euo pipefail

timedatectl set-timezone Asia/Tokyo
apt-get update
apt-get install -y python3-venv python3-pip sqlite3 git unzip curl

# AWS CLI v2 (for S3 backup)
if ! command -v aws >/dev/null; then
  curl -sSL "https://awscli.amazonaws.com/awscli-exe-linux-$(uname -m).zip" -o /tmp/awscliv2.zip
  unzip -q /tmp/awscliv2.zip -d /tmp && /tmp/aws/install && rm -rf /tmp/aws /tmp/awscliv2.zip
fi

id dpt >/dev/null 2>&1 || useradd --system --home /var/lib/dpt --shell /usr/sbin/nologin dpt
install -d -o dpt -g dpt -m 750 /var/lib/dpt /var/log/dpt
install -d -m 750 -g dpt /etc/dpt
if [ ! -f /etc/dpt/env ]; then
  install -m 640 -g dpt /opt/dpt/deploy/env.example /etc/dpt/env
  echo ">>> Fill in /etc/dpt/env (API keys, bucket) before cron starts doing real work."
fi

python3 -m venv /opt/dpt/.venv
/opt/dpt/.venv/bin/pip install -q --upgrade pip
/opt/dpt/.venv/bin/pip install -q /opt/dpt
chmod +x /opt/dpt/deploy/*.sh

install -m 644 /opt/dpt/deploy/crontab /etc/cron.d/dpt
echo "Setup done. Check: sudo -u dpt bash -c 'set -a; source /etc/dpt/env; /opt/dpt/.venv/bin/python -m dpt status'"
