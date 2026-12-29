#!/bin/bash
# One-time install: zk-ai auto-deploy (per-minute cron, health check, rollback)
set -e
export GIT_SSH_COMMAND="ssh -i /root/.ssh/zk_ai -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
[ -x /opt/zkai/.venv/bin/python ] || { echo "FAIL: /opt/zkai/.venv/bin/python not found"; exit 1; }
curl -fsS -m 3 http://127.0.0.1:8318/health >/dev/null || { echo "FAIL: health endpoint not responding"; exit 1; }
command -v rsync >/dev/null || { echo "FAIL: rsync missing"; exit 1; }
rm -rf /tmp/zkai-install && git clone -q --depth 1 git@github.com:K2951314/zk-ai.git /tmp/zkai-install
install -m 755 /tmp/zkai-install/deploy-server/zkai-auto-deploy.sh /usr/local/bin/zkai-auto-deploy.sh
( crontab -l 2>/dev/null | grep -v zkai-auto-deploy ; echo '* * * * * /usr/local/bin/zkai-auto-deploy.sh' ) | crontab -
/usr/local/bin/zkai-auto-deploy.sh || true
sleep 2
echo "AUTO-DEPLOY-INSTALLED marker=$(cat /opt/zkai/.deployed-commit 2>/dev/null | cut -c1-7) health=$(curl -s -m 3 http://127.0.0.1:8318/health | head -c 60)"
