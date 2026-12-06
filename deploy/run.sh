#!/usr/bin/env bash
# Run one dpt command with the environment loaded, one at a time (flock), logging to /var/log/dpt.
set -euo pipefail
set -a; source /etc/dpt/env; set +a
mkdir -p /var/log/dpt
exec flock -n /var/lock/dpt.lock /opt/dpt/.venv/bin/python -m dpt "$@" >> "/var/log/dpt/$1.log" 2>&1
