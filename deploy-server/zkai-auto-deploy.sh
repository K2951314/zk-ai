#!/bin/bash
# zk-ai auto-deploy (installed via deploy-server/install-auto-deploy.sh)
# Pattern proven on tandian (per-minute cron + health check + rollback),
# adapted: /opt/zkai is NOT reset -- only app/ is synced from a separate
# clone, so server-only config/*.yaml and .env are never touched.
set -u
SRC=/opt/zkai-deploy-src
APP=/opt/zkai/app
MARKER=/opt/zkai/.deployed-commit
FAILED=/opt/zkai/.failed-commit
LOG=/var/log/zkai-deploy.log
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8318/health}"
PYTHON_BIN="${PYTHON_BIN:-/opt/zkai/.venv/bin/python}"
export GIT_SSH_COMMAND="ssh -i /root/.ssh/zk_ai -o IdentitiesOnly=yes"

exec 9>/tmp/zkai-deploy.lock
flock -n 9 || exit 0
log() { echo "$(date '+%F %T') $*" >>"$LOG"; }

if [ ! -d "$SRC/.git" ]; then
  git clone git@github.com:K2951314/zk-ai.git "$SRC" >>"$LOG" 2>&1 || { log "clone failed"; exit 1; }
fi
cd "$SRC" || exit 1
git fetch origin main >>"$LOG" 2>&1 || { log "fetch failed"; exit 1; }
git reset --hard origin/main >>"$LOG" 2>&1 || { log "reset failed"; exit 1; }
HEAD=$(git rev-parse HEAD)
[ "$HEAD" = "$(cat "$MARKER" 2>/dev/null)" ] && exit 0
[ "$HEAD" = "$(cat "$FAILED" 2>/dev/null)" ] && exit 0  # no restart loop on a bad commit

"$PYTHON_BIN" -m compileall -q "$SRC/app" >>"$LOG" 2>&1 || { log "compile failed $HEAD"; echo "$HEAD" >"$FAILED"; exit 1; }

sync_app() { "$PYTHON_BIN" - "$1" "$2" <<'PYEOF'
import os, shutil, sys
src, dst = sys.argv[1], sys.argv[2]
for root, dirs, files in os.walk(dst):
    dirs[:] = [d for d in dirs if d != '__pycache__']
    rel = os.path.relpath(root, dst)
    for f in files:
        if not os.path.exists(os.path.join(src, rel, f)):
            os.remove(os.path.join(root, f))
for root, dirs, files in os.walk(src):
    dirs[:] = [d for d in dirs if d != '__pycache__']
    rel = os.path.relpath(root, src)
    os.makedirs(os.path.join(dst, rel), exist_ok=True)
    for f in files:
        shutil.copy2(os.path.join(root, f), os.path.join(dst, rel, f))
PYEOF
}
BAK="/opt/zkai/app.bak-$(date +%Y%m%d%H%M%S)-$(cat "$MARKER" 2>/dev/null | cut -c1-7)"
cp -a "$APP" "$BAK" || { log "backup failed"; exit 1; }
sync_app "$SRC/app" "$APP" >>"$LOG" 2>&1
systemctl restart zkai
for i in $(seq 1 30); do
  curl -fsS -m 2 "$HEALTH_URL" >/dev/null 2>&1 && break
  sleep 1
  if [ "$i" = 30 ]; then
    log "health failed $HEAD, rolling back to $BAK"
    sync_app "$BAK" "$APP"
    systemctl restart zkai
    echo "$HEAD" >"$FAILED"
    exit 1
  fi
done
echo "$HEAD" >"$MARKER"
rm -f "$FAILED"
ls -dt /opt/zkai/app.bak-* 2>/dev/null | tail -n +4 | xargs -r rm -rf
log "deployed $HEAD ok"
