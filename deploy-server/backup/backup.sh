#!/usr/bin/env bash
# 全服务器加密备份 -> 私有仓库 K2951314/zk-backup
set -e
export GIT_SSH_COMMAND="ssh -i $HOME/.ssh/zk_backup -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
mkdir -p "$T/p/zkai-config" "$T/p/units"
cp -a /opt/wbpanel/auths /opt/wbpanel/config.json "$T/p/" 2>/dev/null || true
[ -d /opt/wbpanel/data ] && cp -a /opt/wbpanel/data "$T/p/wbpanel-data" || true
cp -a /opt/zkai/.env "$T/p/zkai.env"
for f in /opt/zkai/config/*.yaml; do case "$f" in *.example.yaml) ;; *) cp -a "$f" "$T/p/zkai-config/";; esac; done
cp -a /etc/caddy/Caddyfile "$T/p/" 2>/dev/null || true
# sq 智能询价 + tandian
cp -a /etc/sq.env "$T/p/sq.env" 2>/dev/null || true
cp -a /etc/tandian.env "$T/p/tandian.env" 2>/dev/null || true
sudo -u postgres pg_dump -Fc sqdb > "$T/p/sqdb.dump" 2>/dev/null || pg_dump -Fc sqdb > "$T/p/sqdb.dump" || true
mkdir -p "$T/p/tandian-data"
cp -a /opt/tandian/app/输出 /opt/tandian/app/风格库 "$T/p/tandian-data/" 2>/dev/null || true
for u in zkai sq tandian wbpanel; do cp -a /etc/systemd/system/$u.service "$T/p/units/" 2>/dev/null || true; done
crontab -l > "$T/p/crontab.txt" 2>/dev/null || true
tar -czf "$T/b.tgz" -C "$T" p
echo "输入备份口令（牢记，丢了无法还原）："
openssl enc -aes-256-cbc -salt -pbkdf2 -iter 200000 -in "$T/b.tgz" -out "$T/backup.tar.gz.enc"
git clone -q git@github.com:K2951314/zk-backup.git "$T/r" 2>/dev/null || { mkdir -p "$T/r"; cd "$T/r"; git init -q -b main; git remote add origin git@github.com:K2951314/zk-backup.git; }
cd "$T/r"; git config user.email backup@local; git config user.name zk-backup
cp "$T/backup.tar.gz.enc" .; echo "updated: $(date -Is)" > UPDATED.txt
git add -A; git commit -qm "backup $(date +%Y%m%d-%H%M%S)" || true
git push -q origin HEAD:main
echo "BACKUP OK"
