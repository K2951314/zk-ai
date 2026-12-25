# 加密备份（账号/密钥/真实配置）

zk-ai 仓库是公开的，密钥绝不进本仓库。备份存私有仓库 `K2951314/zk-backup`，且文件本身经口令加密（AES-256-CBC + PBKDF2 20 万轮），双层保护。

内容：panel 账号凭据 auths + config.json + data、zk-ai .env + 真实 config/*.yaml、Caddyfile。

## 首次设置
1. 服务器生成部署密钥：`ssh-keygen -t ed25519 -f ~/.ssh/zk_backup -N ''`，公钥 `~/.ssh/zk_backup.pub` 加到 zk-backup 仓库 Settings -> Deploy keys（勾 Allow write access）。
2. 跑 `bash backup.sh`，输入备份口令（牢记，丢了无法还原；口令不落盘）。

## 更新备份
账号/密钥变更后在服务器重跑 `bash backup.sh`。

## 换服务器还原
1. 按 `../workbuddy-panel/README.md` 装好 panel 与 zk-ai。
2. 把 `~/.ssh/zk_backup` 私钥拷到新机（或新生成并加 Deploy key）。
3. `bash restore.sh`，输口令，自动还原并重启、健康检查。
