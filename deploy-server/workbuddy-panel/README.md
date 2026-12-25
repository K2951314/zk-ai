# WorkBuddy 反代旁路（迁移手册）

2026-12-25 接入并实测。换服务器时照此重建，不用重新摸索。

## 架构
客户端 -> zk-ai(8318，别名/路由/计量) -> workbuddy provider -> panel(127.0.0.1:7863，OAuth/账号池/积分/客户端指纹) -> 腾讯上游。
panel 是第三方开源项目 [linguo2625469/workbuddy2api-panel](https://github.com/linguo2625469/workbuddy2api-panel)（MIT），只下 release 二进制，不合并代码进 zk-ai（协议易变、封号风险隔离）。

## 重建步骤
1. `bash install.sh`（下二进制、写 config、systemd 服务 wbpanel、MemoryMax=350M、接 zk-ai .env/provider、重启 zk-ai）。
2. Caddy 站点块加入 `caddy.snippet`，reload。入口 `https://<host>/panel/`（前端用绝对路径 /panel/api，必须挂这个路径；/wbpanel* 仅作跳转兼容）。
3. 打开 panel「添加账号」走 OAuth 登录（国际版账号上游模型带 `global:` 前缀）。账号凭据在 /opt/wbpanel/auths，**不入库**；迁移可整目录拷贝或重新登录。
4. zk-ai 控制台「模型市场」选 workbuddy，按需添加模型：命名 `wb-<WorkBuddy真实名>`，显示名自动带积分倍率。**不要预置全量模型**（2026-12-25 用户决定）。
5. 积分查询：把 credits.py/credits.sh 放 /opt/wbpanel 后 `bash /opt/wbpanel/credits.sh`。

## 免费 vs 收费
panel 目录每个模型带 credits 倍率：`x0.00`=免费档，其余收费。模型市场已显示绿色「免费 x0.00」/黄色「积分 xN」（commit efa863d）。
免费档有额度上限，耗尽后可能静默转扣积分或 402 冷却到次日 04:00；用量页 credits>0 即信号。panel `pool.credit_floor=100` 保护余额。
同名变体易混：deepseek-v4.1-flash 免费 / -sg 收费；kimi-k3.2-flash 免费 / -paid 收费；hy4flash-free 免费 / hy4flash 收费。

## 实测（2026-12-25）
wb-deepseek-v4.1-flash 解码约 282 tok/s，wb-kimi-k3.2-flash 约 158-225 tok/s；TTFB 2-5s（上游默认 reasoning high）。
hy 系 only_reasoning 易把输出预算耗在思考上，慎用。ds 别名链首为 wb-deepseek-v4.1-flash，原链兜底。

## 安全现状
panel api_key 为空、Caddy 无 basic_auth（用户单人使用决定）：公网知道 /panel/ 地址者可进控制台、用积分、增删账号。
加固：config.json 填随机 api_key + zk-ai .env 的 ZKAI_WBPROXY_KEY 同步 + 重启两服务；或 Caddy 加 basic_auth/IP 白名单。
上游对非官方客户端有拦截与封号风险，建议非主账号。
