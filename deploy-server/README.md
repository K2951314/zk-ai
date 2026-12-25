# 服务器部署（地址会变，只改一处变量）

把 ZK-AI 的「网关 + 公网入口」稳定跑在云服务器上（现役阿里云，Ubuntu）。
本机（Windows）与服务器**同时**运行，互不影响。

**服务器地址经常变动，全文只用变量，不写死 IP。** 下面所有命令先设：

```bash
# 二选一：SSH 别名（推荐，换机只改 ~/.ssh/config）或直接写当前公网 IP
export SERVER=阿里云             # 等价于 root@47.104.177.79（当前现役）
# export SERVER=root@<新公网IP>  # 换服务器时改成新地址，其它命令不用动
```

现役机器：公网 `47.104.177.79`（阿里云），用户 `root`，PEM key
`C:\Users\zhangkun\OneDrive\服务器\阿里云.pem`（`~/.ssh/config` 已配 `Host 阿里云`）。
因是 root 直连，命令里的 `sudo` 可省。上一台 `115.159.87.18`（别名 `腾讯`）
2026-12-15 时仍在线，是否停用由运营者决定；历史地址 `211.159.174.204`（别名
`tandian211`）与 `120.53.28.29` 均已停用，别连错。

## 现状一览（部署后实测）

| 组件 | 位置 | 状态 |
|---|---|---|
| 网关 `zkai` | `/opt/zkai`，systemd，`127.0.0.1:8318` | active，5/5 provider 可用 |
| 公网入口 `zkai` | Caddy `/zkai/v1/*` + `/zkai/health` | 401/200 鉴权符合预期 |
| 公网控制台 | Caddy `/ui/*`（页面）+ `/admin/*`（按 token 分流） | 页面 200，`/admin` 带正确 token 进网关、否则回落智能询价 |
| 技能仓库 | `/opt/my-skills`，软链到 `~/.agents|.codex|.workbuddy-ai/skills` | 三个技能生效 |
| 其他在跑 | `sq`（智能询价，335MB RSS）/ `tandian` / `postgres` / `caddy` | 未受影响 |

## 同步走 git（2026-10-20 起，不再有一键脚本）

```bash
# 本机：改完提交 → 推
git push origin main

# 服务器（/opt/zkai 是 git 检出）——地址用 $SERVER，换机不用改命令
ssh $SERVER "sudo git -c safe.directory=/opt/zkai -C /opt/zkai fetch origin main"
ssh $SERVER "sudo git -c safe.directory=/opt/zkai -C /opt/zkai reset --hard origin/main"
ssh $SERVER "sudo git -c safe.directory=/opt/zkai -C /opt/zkai ls-files -z | sudo xargs -0 chown www-data:www-data"
ssh $SERVER "sudo systemctl restart zkai"
```

⚠️ 服务器在国内，`git fetch origin` 直连 GitHub 常超时。拉不动时改走
**bundle**（本机打包 → `ssh $SERVER "cat > /tmp/zkai.bundle" < 文件` 传上去 →
服务器 `git fetch /tmp/zkai.bundle HEAD:refs/remotes/bundle/main` +
`reset --hard refs/remotes/bundle/main`）。

`reset --hard` 只动被跟踪的文件，`config/*.yaml` / `.env` / `data/` 都在 `.gitignore`
里 —— **服务器上手工调过的配置不会被覆盖**。需要同步这些不受控文件时单独传
（`ssh $SERVER "cat > /tmp/x" < 文件`，scp 在本机不可用）。

⚠️ 这里**曾经**有一个 `sync-server.sh` 一键脚本，2026-10-20 已删除：它会
`install` 强行覆盖 `/etc/caddy/Caddyfile` 并往 `.env` 追加 Key，把运营者在服务器上改的配置反复冲掉。
**服务器上手工改过的东西，只有靠它不在版本控制里才能保住** —— 这就是为什么
同步必须走 git 而不是全量覆盖脚本。

## 公网怎么调

```bash
curl "https://$SERVER/zkai/v1/chat/completions" \
  -H "Authorization: Bearer <ZKAI_API_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"model":"zk-auto","messages":[{"role":"user","content":"你好"}],"max_tokens":256}'
```

**控制台（浏览器打开）**：

```
https://<服务器地址>/ui/?token=<ZKAI_ADMIN_TOKEN>
```

- `/ui` 控制台（体检是其中内置视图，`/ui/report` 已删除）。
- `?token=` 是网关 `index.html` 原生支持的直登参数，登入后地址栏会被
  `history.replaceState` 抹掉，不会留在浏览器历史里。
- 也可以不带 `?token=` 打开，然后在页面右上角「🔑 令牌」里粘一次，
  凭据只存在这台浏览器的 localStorage。
- 控制台能改的东西：供应商 / 凭据 / 配额 / 模型与别名。
  改 `models.yaml`、`providers.yaml` 支持热加载，不用重启网关。



- base_url 填 `https://<服务器地址>/zkai/v1`（OpenAI SDK 用 `base_url`，路径别带 `/zkai/v1` 之外的前缀）。
- PowerShell：`-TimeoutSec 420`，网关整条链预算 300s，客户端必须比它大。
- token 就是 `/etc/zkai.env` 的 `ZKAI_API_TOKEN`（与本机 `.env` 同一份值）。

### 暴露面（重要）

一共四类，按「要什么凭据」分层，其余一律反代到智能询价：

| 路径 | 内容 | 凭据 |
|---|---|---|
| `/zkai/v1/*` | OpenAI 兼容接口 | `Bearer <ZKAI_API_TOKEN>`，Caddy 精确比对 |
| `/v1/*`、`/health` | 同上（裸路径形式） | 同上 |
| `/ui` | 控制台 HTML 外壳 | 不校验（外壳零数据，见下） |
| `/admin/*` | 管理接口 | 按请求形态分流，见下 |
| `/health` | 探活 | 正确 API token，或 Referer 指向 `/ui`（见下） |

`/zkai/admin/*`、`/zkai/ui/*`、`/zkai/web` **永不暴露**（实测 404）。
智能询价的 `/`、`/apps/*`、`/api/*`、以及不带 token 的 `/admin/*` 行为不变
（实测 `/admin/` 200、`/apps/` 200、`/api/health` 200）。

**为什么控制台 HTML 不校验 token**：`app/web/index.html` 是纯静态外壳，
每个数值都由 `/admin/*` 现取（见 `app/api/ui.py` 的模块 docstring，
原话是 Serving the shell without a token therefore leaks nothing）。
如果给 HTML 也加 token 门槛，浏览器首次打开时没有任何请求能带上 token，
页面会白屏。所以外壳放行、数据层校验。

**`/health` 是特例，不能完全放行也不能完全拦**：`index.html` 的
`loadOverview()` 有 `fetch("/health").then(r => r.json())`，不带任何凭据
（本地网关 `/health` 一直不鉴权，所以这不是服务器引入的问题）。完全拦住会让
它收到 401 纯文本，`.json()` 抛出
`Unexpected token 'U', "Unauthorized" is not valid JSON` —— 这就是外网控制台
打不开的根因。但 `/health` 返回的内容比「探活」多：provider 清单、credential
各状态计数、模型数、别名、配置告警，以及 env gap 里的环境变量名，裸奔等于白送
拓扑。折中方案是「正确 API token **或** Referer 指向 `/ui`」二者其一放行。
Referer 可伪造，但这里只读、无写操作；真正敏感的数据在 `/v1/*` 与 `/admin/*`，
那两层不松。

**为什么 `/admin/*` 要按请求形态分流**：控制台 `index.html` 的 `api()` 用
**绝对路径** `fetch("/admin/providers")`，而 `<base href>` 对 JS 里的
`fetch("/...")` 无效（只影响 HTML 相对链接）。所以访问 `/ui` 时浏览器会去请求
裸 `/admin/*`。但 `/admin/*` 是智能询价自己 `app.mount("/admin", StaticFiles)`
占着的，不能整个抢过来。

分流规则（Caddy C 块）：

| 请求 | 去向 | 结果 |
|---|---|---|
| 带正确 admin token（`Bearer` 或 `X-Admin-Token`） | 网关 | 200，控制台取到数据 |
| 不带/带错 token，且是 XHR（`Sec-Fetch-Mode: cors/no-cors`） | 网关 | **401，`showAuth()` 弹出登录框** |
| 不带 token 且是浏览器导航（`navigate`）或 curl | 智能询价 | 它的 /admin 后台，行为不变 |

**为什么第三列第二个必须是 401**：`index.html` 的 `api()` 有一段约定 ——
`if (resp.status === 401) { showAuth(); throw ... }`。它期待 401 后把登录框弹出来。
第一版我把不带 token 的请求送去智能询价，那边没有 `/admin/providers` 路由，
回 404，登录框永远不触发，现象就是「控制台一片 404、总览空白」。
这是产品代码里的人机交互约定，代理层不能破坏它。

用 `Sec-Fetch-Mode` 区分导航与 XHR：浏览器地址栏/点链接是 `navigate`，
JS `fetch()` 是 `cors`（同源也是）。curl 两个头都不带，归 `navigate` 分支，
运维排查时看到的是智能询价页面而不是 401，符合直觉。

**为什么在 Caddy 层就拦**：网关自身只对 `/v1/chat/completions` 校验 token，
`/v1/models` 和 `/health` 是裸的——本机部署假定，所以无 token 也返回 200。
一旦暴露到公网，「列模型 / 探活 / 拿路由拓扑」就变成免费信息。
`/admin/*` 虽然网关侧有 `require_admin`，但那是唯一一道闸，补一道 Caddy 更稳。
两处都用**精确比对**，不是 `Bearer *` 通配：通配匹配等于任何非空串都能过，
拦不住扫描器（实测 wrong / near-miss token 都是 401）。

## 日常运维命令

```bash
# 状态一条龙
ssh $SERVER 'systemctl is-active zkai caddy sq tandian'

# 网关健康 / provider / credential
ssh $SERVER 'curl -sS http://127.0.0.1:8318/health'

# 资源占用（确认没把整机拖垮）
ssh $SERVER 'systemctl show zkai -p MemoryCurrent -p CPUUsageNSec; free -m'
```

## 换机 / 迁移边界

**谁是现役运行时**：服务器（`/opt/zkai` + `zkai` systemd）是公网入口的现役副本；本地保留一份同等配置，用于开发与离线测试。

### 换服务器

```bash
# 新服务器上先有：git clone + uv sync + .env（含 SENSENOVA_API_KEY_*）
# 代码同步走 git（见「同步走 git」一节），下面的文件按需手工安装
sudo install -o root     -g root     -m 644 deploy-server/zkai.service        /etc/systemd/system/zkai.service
sudo install -o root     -g root     -m 644 deploy-server/50-zkai.rules       /etc/polkit-1/rules.d/50-zkai.rules
sudo systemctl daemon-reload && sudo systemctl restart polkit && sudo systemctl enable --now zkai
```

然后把 `.env` 里的 `ZKAI_PUBLIC_BASE_URL` 改成新前缀（`https://<新IP>/zkai`）——
**这一步不能省**：控制台「🌐 客户端接入」面板与 `/health` 的 `deploy` 块都按它生成
客户端要抄的地址，改错了运营者会把打不开的 base_url 分发出去。验证：

```bash
curl https://<新IP>/zkai/v1/chat/completions \
  -H "Authorization: Bearer $ZKAI_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"model":"zk-auto","messages":[{"role":"user","content":"hi"}]}'
```

### 电脑 ↔ 服务器

迁移包（一键换机 Skill）现在也带 `deploy-server/` 文件，导入任一台新电脑后
都能直接同步回服务器。导入后两件事要手工做（Skill 不碰 `~/.codex` 也不碰用户
环境变量）：

1. 控制台「🌐 客户端接入」→「保存并写入」把 `config/chatgpt.yaml` 写进本机
   `~/.codex/config.toml`（面板会自己判断网关在哪：服务器上时这块整块隐藏，
   改为给公网片段）。
2. `setx ZKAI_API_TOKEN "<与 .env 同值>"`，然后重启桌面版。

### 两个副本各自的独有数据

| 数据 | 本地 | 服务器 |
|---|---|---|
| 网关数据库 | `data/zkai.db` | `/var/lib/zkai/zkai.db` |




- `/opt/my-skills` 是技能仓库的**服务器副本**（git clone 自 GitHub），
  新技能/改 SKILL.md 后本机 `git push`，服务器 `cd /opt/my-skills && git pull` 即可。
  软链已挂在 `~/.agents/skills`、`~/.codex/skills`、`~/.workbuddy-ai/skills` 三处。
- `/etc/caddy/Caddyfile` 改了先 `caddy validate` 再 reload，别跳过校验——
  Caddy 挂了会连带智能询价一起 502。
- `/ui` 这个前缀现在归 ZK-AI 控制台。智能询价原本不占用 `/ui`（实测它的
  `/ui` 是 404），所以没冲突；哪天它要用 `/ui`，改 Caddyfile 把控制台挪去
  `/zkconsole/ui` 之类的专属前缀，同时要处理 `index.html` 的绝对路径问题。
- `/etc/caddy/Caddyfile.sq` 是智能询价独占时的备份，需要还原就
  `sudo cp /etc/caddy/Caddyfile.sq /etc/caddy/Caddyfile && sudo caddy validate ... && sudo systemctl reload caddy`。
- 服务器上**没有任何本机专有的数据库**。`data/zkai.db` 在服务器是独立的
  （`/var/lib/zkai/zkai.db`），只记服务器这边的请求与用量。

## 本目录文件

| 文件 | 作用 |
|---|---|
| `zkai.service` | 网关的 systemd 单元（`NoNewPrivileges=true`，一键重启靠 polkit） |
| `50-zkai.rules` | polkit 规则：让网关（www-data）能 start/stop/restart **网关** |
| `Caddyfile` | Caddy 配置（`/zkai/*` 网关 API + `/ui/*` 控制台 + `/admin/*` 按 token 分流） |

## 控制台为什么能管服务：polkit 而不是 sudo

控制台「重启网关」按钮（`app/services/gateway_restart.py`）底层走
`app/services/systemd_ctl.py` 的 bare systemctl。**2026-10-23 前这套在服务器上
从来没能工作过**，根因是两道锁同时锁死：

1. `/etc/sudoers.d/*` 里授权的是 **`ubuntu`** 用户，但网关以 **`www-data`** 运行
   （`zkai.service` 的 `User=www-data`），根本不在白名单里。
2. `zkai.service` 带 **`NoNewPrivileges=true`**。
   即使 sudoers 配对了，sudo 也会报
   `The "no new privileges" flag is set, which prevents sudo from running as root`——
   sudo 是 setuid，被 no_new_privs 拦死。

**修法是 polkit**（`50-zkai.rules`）：systemctl 通过 D-Bus 请求 systemd 执行，
不经过 sudo、也不需要 setuid，两道锁都绕开了。规则只放行 `www-data` 对
`zkai` 的 start/stop/restart/try-restart，不含其他 unit，也不含
`manage-unit-files`（那会允许改开机自启，属于更宽的权限，控制台用不到）。

⚠️ **从 SSH 会话 `sudo -u www-data systemctl ...` 测能通过是假象**——那个进程带着
`ubuntu` 的登录会话上下文，polkit 按 active session 放行。服务进程没有会话，
必须靠本规则显式放行。验证要模拟服务上下文：

```bash
sudo -u www-data env -i PATH=/usr/bin:/bin HOME=/var/www systemctl restart zkai
# 退出码 0 才算装好；报 Interactive authentication required 就是规则没生效
```

装完必须 `systemctl restart polkit` 才生效。⚠️ 规则文件必须 **UTF-8 无 BOM**
（polkit 的 JS 引擎对 BOM 敏感）。传完先 `head -c 3 50-zkai.rules | xxd` 确认不是 `efbbbf`。

**网关重启自己**（`restart` 作用于 `zkai`）时，代码里用 `--no-block` + 1 秒延迟
分离进程——同步跑会把正在写 HTTP 响应的进程先杀了，前端只看到连接断开。

密钥一律不进这三个文件：SENSENOVA key 走 scp 到服务器 `.env`，
token 从 `/opt/zkai/.env` 现取写进 `/etc/caddy/zkai.env`（root:caddy 640）；
admin token 同样从 `.env` 现取写同一份文件，供控制台管理接口双保险用。