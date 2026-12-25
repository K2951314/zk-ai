#!/usr/bin/env bash
# WorkBuddy panel 旁路安装（幂等，可重跑）——2026-12-25 实测流程固化
# 架构：客户端 -> zk-ai(8318) -> workbuddy provider -> panel(127.0.0.1:7863) -> 腾讯上游
# panel 是第三方项目 linguo2625469/workbuddy2api-panel（MIT），只下二进制，不入库。
set -u
TS=$(date +%Y%m%d-%H%M%S); DIR=/opt/wbpanel; ZK=/opt/zkai
mkdir -p "$DIR/auths" "$DIR/data"; cd "$DIR" || exit 1

# config.json：api_key 留空=不鉴权（用户 2026-12-25 决定，单人使用；
# 若公网暴露 /panel/，任何人可进控制台——要加固把 api_key 填随机串并同步 zk-ai .env 的 ZKAI_WBPROXY_KEY）
if [ ! -f "$DIR/config.json" ]; then
cat > "$DIR/config.json" <<'EOF'
{"listen":"127.0.0.1:7863","api_key":"","auth_dir":"./auths","state_file":"./data/state.json",
 "server":{"read_timeout":"300s"},"logging":{"request_archive_enabled":true,"request_retention_days":7,"request_archive_max_mb":50}}
EOF
chmod 600 "$DIR/config.json"; echo "config.json created (no auth)"
fi

if [ ! -x "$DIR/wb2api" ]; then
  URL=$(curl -s --max-time 30 https://api.github.com/repos/linguo2625469/workbuddy2api-panel/releases/latest \
    | grep -o '"browser_download_url": *"[^"]*"' | cut -d'"' -f4 \
    | grep -iE 'linux' | grep -iE 'amd64|x86_64' | head -1)
  echo "asset: ${URL:-none}"; [ -n "${URL:-}" ] || { echo "FAIL no binary asset"; exit 2; }
  curl -L --max-time 600 -o "$DIR/dl.tmp" "$URL"
  case "$URL" in
    *.tar.gz|*.tgz) tar -xzf "$DIR/dl.tmp" -C "$DIR" ;;
    *.zip) python3 -c "import zipfile;zipfile.ZipFile('$DIR/dl.tmp').extractall('$DIR')" ;;
    *) mv "$DIR/dl.tmp" "$DIR/wb2api" ;;
  esac; rm -f "$DIR/dl.tmp"
  if [ ! -x "$DIR/wb2api" ]; then
    F=$(find "$DIR" -maxdepth 2 -type f -perm -u+x ! -name '*.sh' | head -1)
    [ -n "$F" ] && cp "$F" "$DIR/wb2api"
  fi; chmod +x "$DIR/wb2api"
fi

cat > /etc/systemd/system/wbpanel.service <<EOF
[Unit]
Description=WorkBuddy2API panel (sidecar for zk-ai)
After=network-online.target
[Service]
WorkingDirectory=$DIR
ExecStart=$DIR/wb2api -config $DIR/config.json
Restart=on-failure
RestartSec=5
MemoryMax=350M
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload && systemctl enable --now wbpanel
sleep 3; echo "healthz: $(curl -s --max-time 5 http://127.0.0.1:7863/healthz || echo unreachable)"

# zk-ai 接入（.env + provider；模型不预置，控制台模型市场按需添加，
# 市场页已显示积分倍率：绿色免费 x0.00 / 黄色积分 xN）
for f in "$ZK/.env" "$ZK/config/providers.yaml"; do
  [ -f "$f" ] && cp "$f" "$f.bak-$TS-wbpanel"; done
set_env() { if grep -q "^$1=" "$3"; then sed -i "s|^$1=.*|$1=$2|" "$3"; else echo "$1=$2" >> "$3"; fi; }
set_env ZKAI_WBPROXY_ENABLED true "$ZK/.env"
set_env ZKAI_WBPROXY_BASE_URL http://127.0.0.1:7863/v1 "$ZK/.env"
set_env ZKAI_WBPROXY_KEY "" "$ZK/.env"
grep -q "id: workbuddy" "$ZK/config/providers.yaml" || cat >> "$ZK/config/providers.yaml" <<'EOF'

  - id: workbuddy
    type: openai_compatible
    base_url: ${ZKAI_WBPROXY_BASE_URL:-http://127.0.0.1:7863/v1}
    enabled: ${ZKAI_WBPROXY_ENABLED:-false}
    timeout: 300
    max_retries: 0
    credentials:
      - id: workbuddy-01
        env_var: ZKAI_WBPROXY_KEY
        priority: 100
EOF
systemctl restart zkai; sleep 4
echo "zkai health: $(curl -s --max-time 5 http://127.0.0.1:8318/health | head -c 120)"
echo "NEXT: 1) Caddy 加 caddy.snippet 路由后 reload  2) 打开 https://<host>/panel/ 添加账号(OAuth)"
echo "      3) zk-ai 控制台 模型市场选 workbuddy 按需添加模型（命名 wb-<真实名>，显示名带倍率）"
