#!/usr/bin/env bash
# 加密备份账号/密钥/真实配置到私有仓库 K2951314/zk-backup
# 口令交互输入，不落盘、不进仓库。首次使用先跑 setup-key.sh 并把公钥加为该仓库 Deploy key（可写）。
set -e
REPO=git@github.com:K2951314/zk-backup.git
KEY=$HOME/.ssh/zk_backup
export GIT_SSH_COMMAND="ssh -i $KEY -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/payload"
# panel 账号与配置
cp -a /opt/wbpanel/auths /opt/wbpanel/config.json "$TMP/payload/" 2>/dev/null || true
[ -d /opt/wbpanel/data ] && cp -a /opt/wbpanel/data "$TMP/payload/wbpanel-data" || true
# zk-ai 真实配置与密钥
mkdir -p "$TMP/payload/zkai-config"
cp -a /opt/zkai/.env "$TMP/payload/zkai.env"
for f in /opt/zkai/config/*.yaml; do case "$f" in *.example.yaml) ;; *) cp -a "$f" "$TMP/payload/zkai-config/";; esac; done
# Caddy
cp -a /etc/caddy/Caddyfile "$TMP/payload/Caddyfile" 2>/dev/null || true
tar -czf "$TMP/backup.tar.gz" -C "$TMP" payload
echo "输入备份口令（加密用，牢记，丢了无法还原）："
openssl enc -aes-256-cbc -salt -pbkdf2 -iter 200000 -in "$TMP/backup.tar.gz" -out "$TMP/backup.tar.gz.enc"
git clone -q "$REPO" "$TMP/repo" 2>/dev/null || { mkdir -p "$TMP/repo"; cd "$TMP/repo"; git init -q -b main; git remote add origin "$REPO"; }
cd "$TMP/repo"; git config user.email backup@local; git config user.name zk-backup
cp "$TMP/backup.tar.gz.enc" ./backup.tar.gz.enc
echo "updated: $(date -Is)" > UPDATED.txt
git add -A; git commit -qm "backup $(date +%Y%m%d-%H%M%S)" || true
git push -q origin HEAD:main
echo "BACKUP OK -> K2951314/zk-backup (encrypted)"
