#!/usr/bin/env bash
# 新服务器一键还原：拉私有仓库 -> 输口令解密 -> 还原文件 -> 重启服务
# 前置：zk-ai 与 panel 已按 deploy-server/workbuddy-panel/README 装好；
#       本机 ~/.ssh/zk_backup 私钥已就位（从旧机拷贝或新生成后加 Deploy key）。
set -e
REPO=git@github.com:K2951314/zk-backup.git
KEY=$HOME/.ssh/zk_backup
export GIT_SSH_COMMAND="ssh -i $KEY -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
git clone -q --depth 1 "$REPO" "$TMP/repo"
echo "输入备份口令："
openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -in "$TMP/repo/backup.tar.gz.enc" -out "$TMP/backup.tar.gz"
tar -xzf "$TMP/backup.tar.gz" -C "$TMP"
TS=$(date +%Y%m%d-%H%M%S)
mkdir -p /opt/wbpanel /opt/zkai/config
[ -d /opt/wbpanel/auths ] && mv /opt/wbpanel/auths "/opt/wbpanel/auths.bak-$TS" || true
cp -a "$TMP/payload/auths" /opt/wbpanel/ 2>/dev/null || true
cp -a "$TMP/payload/config.json" /opt/wbpanel/ 2>/dev/null || true
[ -d "$TMP/payload/wbpanel-data" ] && cp -a "$TMP/payload/wbpanel-data" /opt/wbpanel/data || true
cp -a /opt/zkai/.env "/opt/zkai/.env.bak-$TS" 2>/dev/null || true
cp -a "$TMP/payload/zkai.env" /opt/zkai/.env
cp -a "$TMP/payload/zkai-config/." /opt/zkai/config/
[ -f "$TMP/payload/Caddyfile" ] && cp -a /etc/caddy/Caddyfile "/etc/caddy/Caddyfile.bak-$TS" && cp -a "$TMP/payload/Caddyfile" /etc/caddy/Caddyfile || true
chmod 600 /opt/zkai/.env /opt/wbpanel/config.json 2>/dev/null || true
systemctl restart wbpanel zkai 2>/dev/null || true
caddy reload --config /etc/caddy/Caddyfile 2>/dev/null || systemctl reload caddy 2>/dev/null || true
sleep 4; curl -s http://127.0.0.1:7863/healthz; echo; curl -s http://127.0.0.1:8318/health | head -c 120; echo
echo "RESTORE OK"
